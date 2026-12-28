import ast
import asyncio
import io
import sys
import zipfile
from pathlib import Path
from time import monotonic, time
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from bot.helper.ext_utils.stream_links import (
    link_gone,
    merge_blocker,
    merge_parts,
    order_parts,
    parse_stream_args,
    timeline,
    token_of,
    uses_extras,
)
from web.security import make_route_token

ROOT = Path(__file__).parents[1]
WSERVER = ROOT / "web" / "wserver.py"


# FileToLink extras: argument parsing


def test_stream_args_parse_ttl_merge_cover_and_delete():
    args = parse_stream_args(
        ["-m", "-ttl", "1d2h3m", "-t", "https://img.example/cover.jpg", "My", "Show"]
    )
    assert args["merge"] and args["ttl"] == 86400 + 7200 + 180
    assert args["poster"] == "https://img.example/cover.jpg"
    assert args["name"] == "My Show"
    assert uses_extras(args)

    link = parse_stream_args(["https://t.me/c/123/10-12", "-d"])
    assert link["link"] == "https://t.me/c/123/10-12" and link["delete"]
    # A bad ttl value is not swallowed; it stays part of the name.
    assert parse_stream_args(["-ttl", "soon"])["ttl"] == 0
    assert not uses_extras(parse_stream_args(["episode", "one"]))


def test_token_of_takes_only_the_last_path_segment():
    assert token_of("https://x.example/watch/rAbC123?list=pl") == "rAbC123"
    assert token_of("https://x.example/stream/1/2/file.mkv") is None
    assert token_of("../../etc") is None


def test_link_gone_reports_deleted_and_expired_only():
    now = time()
    assert link_gone(None) is None
    assert link_gone({"exp": None, "deleted": False}) is None
    assert link_gone({"exp": now + 60}, now) is None
    assert link_gone({"exp": now - 1}, now) == "expired"
    assert link_gone({"exp": now + 60, "deleted": True}, now) == "deleted"


# Merged playback timeline


def test_split_parts_are_ordered_by_part_number():
    names = ["Show.part003.mkv", "Show.part001.mkv", "Show.part002.mkv"]
    ordered, split = order_parts(names, lambda name: name)
    assert split and ordered == sorted(names)

    gapped = ["Show.part001.mkv", "Show.part003.mkv"]
    assert order_parts(gapped, lambda name: name) == (gapped, False)


def test_merged_timeline_drops_the_split_overlap():
    starts, total = timeline([100, 100, 50], [0, 3, 3])
    assert starts == [0, 100, 197] and total == 244

    items = [{"token": f"r{i}", "name": f"p{i}"} for i in range(3)]
    parts, total = merge_parts(items, [100, 100, 50], [0, 3, 3])
    assert total == 244
    assert [(p["start"], p["span"], p["trim"]) for p in parts] == [
        (0, 100, 0),
        (100, 97, 3),
        (197, 47, 3),
    ]


def test_merge_is_refused_for_gaps_and_documents():
    video = SimpleNamespace(mime_type="video/x-matroska", duration=60)
    document = SimpleNamespace(mime_type="video/x-matroska", duration=0)
    name = lambda item: item[0]  # noqa: E731
    assert "INCOMPLETE" in merge_blocker([("a", video)], 2, name)
    assert "NO DURATION" in merge_blocker([("a", video), ("b", document)], 2, name)
    assert merge_blocker([("a", video), ("b", video)], 2, name) is None


# Expired links on web routes


def _load(names, namespace):
    tree = ast.parse(WSERVER.read_text(encoding="utf-8"))
    wanted = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in names
    ]
    exec(compile(ast.Module(wanted, type_ignores=[]), str(WSERVER), "exec"), namespace)
    return namespace


@pytest.fixture
def links_db(monkeypatch):
    records = {}
    db = ModuleType("bot.helper.ext_utils.db_handler")
    db.database = SimpleNamespace(
        get_filetolink_link=AsyncMock(side_effect=lambda token: records.get(token))
    )
    monkeypatch.setitem(sys.modules, "bot.helper.ext_utils.db_handler", db)
    return records


@pytest.mark.asyncio
async def test_expired_and_deleted_links_answer_410(links_db):
    ns = _load(
        {"_link_record", "_require_live_link"},
        {
            "HTTPException": HTTPException,
            "make_route_token": make_route_token,
            "monotonic": monotonic,
            "_web_secret": lambda: "secret",
            "_link_record_cache": {},
            "_LINK_RECORD_TTL": 0,
        },
    )
    token = make_route_token("secret", "stream", -1001, 7)
    assert await ns["_require_live_link"](-1001, 7) is None

    links_db[token] = {"exp": int(time()) - 5}
    with pytest.raises(HTTPException) as gone:
        await ns["_require_live_link"](-1001, 7)
    assert gone.value.status_code == 410

    links_db[token] = {"exp": None, "deleted": True}
    with pytest.raises(HTTPException) as gone:
        await ns["_require_live_link"](-1001, 7)
    assert gone.value.status_code == 410 and "deleted" in gone.value.detail


def test_every_route_serving_a_link_checks_its_lifetime():
    tree = ast.parse(WSERVER.read_text(encoding="utf-8"))
    routes = {
        "_token_tracks",
        "media_poster",
        "companion_subtitle",
        "embedded_subtitle",
        "watch_media",
        "stream_media",
    }
    # These two validate their token through the shared helper.
    through_helper = {"media_tracks", "remux_media"}
    checked = set()
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name in routes | through_helper:
            calls = {
                call.func.id
                for call in ast.walk(node)
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
            }
            if "_require_live_link" in calls:
                checked.add(node.name)
            if node.name in through_helper:
                assert "_token_tracks" in calls
    assert checked == routes


@pytest.mark.asyncio
async def test_expired_playlist_archive_answers_410(monkeypatch):
    import web
    from web import filetolink_routes as routes

    playlist = {"items": [], "exp": int(time()) - 1}
    db = ModuleType("bot.helper.ext_utils.db_handler")
    db.database = SimpleNamespace(get_filetolink_playlist=AsyncMock(return_value=playlist))
    monkeypatch.setitem(sys.modules, "bot.helper.ext_utils.db_handler", db)
    server = SimpleNamespace(_web_secret=lambda: "secret")
    monkeypatch.setitem(sys.modules, "web.wserver", server)
    monkeypatch.setattr(web, "wserver", server, raising=False)
    with pytest.raises(HTTPException) as gone:
        await routes._playlist("abcdefgh12")
    assert gone.value.status_code == 410


# mem_guard


@pytest.mark.asyncio
async def test_budget_blocks_until_memory_is_released():
    from bot.helper.ext_utils.mem_guard import Budget

    budget = Budget()
    budget.resize(100)
    assert await budget.reserve(80) == 80
    waiter = asyncio.create_task(budget.reserve(40))
    await asyncio.sleep(0.01)
    assert not waiter.done()
    await budget.release(80)
    assert await asyncio.wait_for(waiter, 1) == 40
    assert budget.stats()["waits"] == 1 and budget.peak == 80
    # One oversized request still runs alone instead of deadlocking.
    await budget.release(40)
    assert await budget.reserve(500) == 500


def test_trim_caches_reports_freed_bytes(monkeypatch):
    from bot.helper.ext_utils import mem_guard

    monkeypatch.setattr(mem_guard, "_caches", {})
    cache = {"a": b"x" * 10, "b": b"y" * 30}

    def trim(aggressive):
        cache.clear() if aggressive else cache.pop("a", None)

    mem_guard.register_cache("test", lambda: sum(map(len, cache.values())), trim)
    mem_guard.register_cache("broken", lambda: 1 / 0, lambda aggressive: 1 / 0)
    assert mem_guard.trim_caches() == 10
    assert mem_guard.trim_caches(aggressive=True) == 30
    assert mem_guard.cache_sizes() == {"test": 0, "broken": 0}


# Plugin installer and manifest


def _zip(path, members):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, data in members.items():
            bundle.writestr(name, data)
    path.write_bytes(buffer.getvalue())
    return path


@pytest.mark.parametrize("name", ["../evil.py", "a/../../evil.py", "/abs.py", "C:/x.py", "~/x"])
def test_installer_rejects_paths_outside_the_target(tmp_path, name):
    from bot.core.plugin_installer import InstallError, safe_target

    with pytest.raises(InstallError):
        safe_target(tmp_path.resolve(), name)


def test_zip_with_traversal_extracts_nothing(tmp_path):
    from bot.core.plugin_installer import InstallError, extract_archive

    archive = _zip(tmp_path / "p.zip", {"ok/a.py": "x", "../escape.py": "boom"})
    with pytest.raises(InstallError):
        extract_archive(archive, tmp_path / "out")
    assert not (tmp_path / "escape.py").exists()
    assert not (tmp_path / "out" / "ok" / "a.py").exists()


def test_zip_over_the_unpacked_limit_is_refused(tmp_path, monkeypatch):
    from bot.core import plugin_installer

    monkeypatch.setattr(plugin_installer, "MAX_UNPACKED", 10)
    archive = _zip(tmp_path / "big.zip", {"a.py": "x" * 64})
    with pytest.raises(plugin_installer.InstallError):
        plugin_installer.extract_archive(archive, tmp_path / "out")
    ok = _zip(tmp_path / "small.zip", {"pkg/a.py": "x"})
    monkeypatch.setattr(plugin_installer, "MAX_UNPACKED", 1024)
    assert (plugin_installer.extract_archive(ok, tmp_path / "ok") / "pkg" / "a.py").is_file()


def test_github_specs_and_index_shapes():
    from bot.core.plugin_installer import InstallError, github_archive_url, index_problem

    assert github_archive_url("https://github.com/o/r/tree/dev") == (
        "https://codeload.github.com/o/r/tar.gz/dev"
    )
    assert github_archive_url("o/r@v2").endswith("/o/r/tar.gz/v2")
    # No ref means the default branch, whatever it is called.
    assert github_archive_url("GitHub.com/o/r.git").endswith("/o/r/tar.gz/HEAD")
    assert github_archive_url("https://www.github.com/o/r/tree/feat/x?tab=readme").endswith(
        "/o/r/tar.gz/feat/x"
    )
    with pytest.raises(InstallError):
        github_archive_url("just-a-name")
    assert index_problem({"plugins": []}) == ""
    assert "SCHEMA" in index_problem({"$schema": "x", "properties": {}})
    assert index_problem("nope")


def test_bundled_index_lists_valid_plugin_folders():
    import json

    index = json.loads((ROOT / "plugins" / "index.json").read_text(encoding="utf-8"))
    names = {item["id"] for item in index["plugins"]}
    assert names == {"anilist", "mydramalist"}
    from bot.core.plugin_manager import read_manifest

    for item in index["plugins"]:
        manifest = read_manifest(ROOT / "plugins" / item["id"])
        assert manifest.version == item["version"]
        assert manifest.min_bot_version == item["min_bot_version"]


def test_manifest_validation():
    from bot.core.plugin_manager import PluginManifest

    manifest = PluginManifest.from_dict(
        {"name": "demo", "version": "1.0", "commands": ["hello", {"bad": 1}]}
    )
    assert manifest.entry == "demo.py"
    assert [(c.name, c.handler) for c in manifest.commands] == [("hello", "hello_command")]
    for bad in ({"name": "Bad-Name", "version": "1"}, {"name": "demo"}, ["demo"]):
        with pytest.raises(ValueError):
            PluginManifest.from_dict(bad)


@pytest.mark.asyncio
async def test_legacy_single_file_plugin_still_loads(tmp_path, monkeypatch):
    from bot.core import plugin_manager as pm

    (tmp_path / "hello_plugin.py").write_text(
        "from bot.core.plugin_manager import PluginBase, PluginInfo\n"
        "class Hello(PluginBase):\n"
        "    PLUGIN_INFO = PluginInfo(name='hello_plugin', version='1', author='a',\n"
        "        description='d', commands=['hello'])\n"
        "async def hello_command(client, message):\n"
        "    return 'hi'\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pm.PluginManager, "_resolve_dir", staticmethod(lambda: tmp_path))
    manager = pm.PluginManager()
    monkeypatch.setattr(manager, "_attach", lambda rec: True)
    monkeypatch.setattr(manager, "_refresh_commands", lambda: None)
    assert "hello_plugin" in manager.legacy_names()
    ok, err = await manager.load("hello_plugin", enabled=True)
    assert ok, err
    record = manager.records["hello_plugin"]
    assert record.legacy and [c.name for c in record.manifest.commands] == ["hello"]
    assert (await manager.unload("hello_plugin"))[0]


# Uptime Kuma heartbeat


@pytest.mark.asyncio
async def test_kuma_heartbeat_pings_and_cancels_cleanly(monkeypatch):
    from bot.helper.ext_utils import kuma_heartbeat as kuma

    pinged = asyncio.Event()

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, timeout):
            assert url == "https://kuma.example/push"
            pinged.set()
            return SimpleNamespace(status_code=200)

    monkeypatch.setattr(kuma.Config, "KUMA_URL", "https://kuma.example/push", raising=False)
    monkeypatch.setattr(kuma.httpx, "AsyncClient", FakeClient)
    task = asyncio.create_task(kuma.kuma_heartbeat())
    await asyncio.wait_for(pinged.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    monkeypatch.setattr(kuma.Config, "KUMA_URL", "", raising=False)
    assert await kuma.kuma_heartbeat() is None


# Fixes found while reviewing v1.8.0


@pytest.fixture(scope="module")
def modules():
    """bot.modules registers handlers on import, so it needs a client."""
    from unittest.mock import MagicMock

    from bot.core.tg_client import TgClient

    before = TgClient.bot
    TgClient.bot = before or MagicMock()
    from bot.modules import bot_settings, filetolink, plugin_manager

    yield SimpleNamespace(
        settings=bot_settings, links=filetolink, plugins=plugin_manager
    )
    TgClient.bot = before


@pytest.fixture
def plugins(tmp_path, monkeypatch):
    from bot.core import plugin_installer as pi
    from bot.core import plugin_manager as pm

    folder = tmp_path / "plugins"
    folder.mkdir()
    monkeypatch.setattr(pm.PluginManager, "_resolve_dir", staticmethod(lambda: folder))
    db = ModuleType("bot.helper.ext_utils.db_handler")
    db.database = SimpleNamespace(
        save_plugin=AsyncMock(),
        save_plugin_config=AsyncMock(),
        rm_plugin=AsyncMock(),
        get_plugins=AsyncMock(return_value={}),
    )
    monkeypatch.setitem(sys.modules, "bot.helper.ext_utils.db_handler", db)
    manager = pm.PluginManager(
        SimpleNamespace(add_handler=lambda *a: None, remove_handler=lambda *a: None)
    )
    monkeypatch.setattr(manager, "_refresh_commands", lambda: None)
    return SimpleNamespace(
        pm=pm, pi=pi, folder=folder, manager=manager, installer=pi.PluginInstaller(manager)
    )


def _write_plugin(folder, version="1", body="", command="demo_cmd", extra=""):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "plugin.yml").write_text(
        f"name: demo\nversion: '{version}'\ncommands: [{command}]\n{extra}", encoding="utf-8"
    )
    (folder / "demo.py").write_text(
        f"async def {command}_command(c, m):\n    pass\n{body}", encoding="utf-8"
    )
    return folder


def test_plugins_shipping_the_old_manifest_name_still_load(tmp_path):
    from bot.core.plugin_manager import read_manifest

    root = _write_plugin(tmp_path / "demo", version="2")
    old = root / "wzml_plugin.yml"
    old.write_text("name: demo\nversion: '1'\nmin_wzml_version: '1.8.0'\n", encoding="utf-8")
    assert read_manifest(root).version == "1"  # both present: unchanged priority
    (root / "plugin.yml").unlink()
    assert read_manifest(root).min_bot_version == "1.8.0"


@pytest.mark.asyncio
async def test_updating_a_plugin_keeps_it_disabled_and_rolls_back(plugins, tmp_path):
    manager, installer = plugins.manager, plugins.installer
    _write_plugin(plugins.folder / "demo", "1")
    assert (await manager.load("demo"))[0] and (await manager.disable("demo"))[0]

    async def update(version, body=""):
        staged = _write_plugin(installer.staging_dir / "x" / "demo", version, body)
        await installer.finalize(staged, plugins.pm.read_manifest(staged))

    await update("2")
    assert manager.get("demo").version == "2" and not manager.get("demo").enabled
    with pytest.raises(plugins.pi.InstallError):
        await update("3", "raise RuntimeError('broken')\n")
    assert manager.get("demo").version == "2" and not manager.get("demo").enabled


@pytest.mark.asyncio
async def test_uninstalling_a_shipped_plugin_keeps_its_files_and_stays_off(plugins):
    manager = plugins.manager
    _write_plugin(plugins.folder / "demo")
    (plugins.folder / "index.json").write_text('{"plugins": [{"id": "demo"}]}')
    await manager.boot()
    assert manager.get("demo")
    assert (await plugins.installer.uninstall("demo"))[0]
    assert (plugins.folder / "demo").is_dir() and not manager.get("demo")
    await manager.boot()
    assert not manager.get("demo")


@pytest.mark.asyncio
async def test_single_file_plugins_obey_clashes_and_return_after_restart(plugins):
    source = (
        "from bot.core.plugin_manager import PluginBase, PluginInfo\n"
        "class P(PluginBase):\n"
        "    PLUGIN_INFO = PluginInfo(name='solo', version='1', author='a',\n"
        "        description='d', commands=['{}'])\n"
        "async def {}_command(c, m):\n    pass\n"
    )
    manager, file = plugins.manager, plugins.folder / "solo.py"
    file.write_text(source.format("start", "start"))
    ok, err = await manager.enable("solo")
    assert not ok and "/start" in err
    file.write_text(source.format("solo_cmd", "solo_cmd"))
    assert (await manager.enable("solo"))[0]
    await manager.unload_all()
    await manager.boot()
    assert manager.get("solo")


@pytest.mark.asyncio
async def test_plugin_settings_fall_back_to_schema_defaults(plugins):
    _write_plugin(
        plugins.folder / "demo",
        body=(
            "from bot.core.plugin_manager import PluginBase\n"
            "class P(PluginBase):\n"
            "    async def on_configure(self, config):\n"
            "        self.seen = config\n"
        ),
        extra="config_schema:\n  timeout: {type: integer, default: 60}\n  loud: {type: boolean}\n",
    )
    manager = plugins.manager
    assert (await manager.load("demo"))[0]
    instance = manager.get("demo").instance
    assert instance.get_config("timeout") == 60
    await manager.set_config("demo", "loud", True)
    assert instance.seen == {"timeout": 60, "loud": True}
    await manager.reset_config("demo")
    assert instance.seen == {"timeout": 60, "loud": None}


def test_tar_bomb_stops_before_it_is_fully_read(tmp_path, monkeypatch):
    import tarfile

    from bot.core import plugin_installer as pi

    archive = tmp_path / "bomb.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        for index in range(5):
            info = tarfile.TarInfo(f"p/{index}")
            info.size = 100
            bundle.addfile(info, io.BytesIO(b"x" * 100))
    monkeypatch.setattr(pi, "MAX_UNPACKED", 150)
    read = []
    real = tarfile.TarFile.next
    monkeypatch.setattr(
        tarfile.TarFile, "next", lambda self: read.append(1) or real(self)
    )
    with pytest.raises(pi.InstallError):
        pi.extract_archive(archive, tmp_path / "out")
    assert len(read) < 5


@pytest.mark.asyncio
async def test_download_stops_at_the_size_limit_and_wraps_network_errors(tmp_path, monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from bot.core import plugin_installer as pi

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()  # no Content-Length, like codeload
            self.wfile.write(b"z" * (64 if self.path == "/ok" else 200_000))

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(pi, "MAX_ARCHIVE", 1000)
    try:
        saved = await pi.download(f"{base}/ok", tmp_path / "ok")
        assert saved.stat().st_size == 64
        with pytest.raises(pi.InstallError, match="larger"):
            await pi.download(f"{base}/big", tmp_path / "big")
    finally:
        server.shutdown()
        server.server_close()
    with pytest.raises(pi.InstallError, match="download failed"):
        await pi.download(f"{base}/ok", tmp_path / "gone")


@pytest.mark.asyncio
async def test_index_is_read_again_when_the_urls_change_and_skips_bad_ids(plugins, monkeypatch):
    installer = plugins.installer
    reads = []

    async def read(factory, seen):
        reads.append(installer.index_urls())
        return [{"id": "demo", "repo": "o/r"}], []

    monkeypatch.setattr(installer, "_read_indexes", read)
    monkeypatch.setattr(plugins.pi.Config, "PLUGIN_INDEXES", [])
    await installer.fetch_index()
    await installer.fetch_index()
    assert len(reads) == 1
    monkeypatch.setattr(plugins.pi.Config, "PLUGIN_INDEXES", ["https://e.example/i.json"])
    await installer.fetch_index()
    assert len(reads) == 2
    monkeypatch.undo()

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, **kwargs):
            body = b'{"plugins": [{"id": "Too Long Name", "repo": "o/r"}, {"id": "good", "repo": "o/r"}]}'
            return SimpleNamespace(status_code=200, content=body)

    entries, _ = await plugins.pi.PluginInstaller._read_indexes(installer, Session, set())
    assert [item["id"] for item in entries] == ["good"]


@pytest.mark.asyncio
async def test_sudo_installs_new_plugins_but_cannot_replace_one(plugins, modules, monkeypatch):
    ui = modules.plugins
    monkeypatch.setattr(ui.Config, "OWNER_ID", 1)
    monkeypatch.setattr(ui, "sudo_users", [2])
    assert ui._may(2, "get") and not ui._may(2, "update") and not ui._may(3, "get")
    monkeypatch.setattr(ui, "get_installer", lambda: plugins.installer)
    monkeypatch.setattr(ui, "get_plugin_manager", lambda: plugins.manager)
    edits, finish = AsyncMock(), AsyncMock()
    monkeypatch.setattr(ui, "edit_message", edits)
    monkeypatch.setattr(ui, "_finish", finish)
    query = SimpleNamespace(from_user=SimpleNamespace(id=2), message=None)
    manifest = plugins.pm.PluginManifest(name="demo", version="1")
    await ui._stage_done(query, "x", manifest, "github", "o/r")
    assert finish.await_count == 1
    _write_plugin(plugins.folder / "demo")
    await ui._stage_done(query, "x", manifest, "github", "o/r")
    assert finish.await_count == 1 and "only the owner" in edits.await_args.args[1]


@pytest.mark.asyncio
async def test_plugin_command_descriptions_reach_the_help(plugins, monkeypatch):
    from bot.core import plugin_manager as pm
    from bot.helper.ext_utils import help_messages

    _write_plugin(plugins.folder / "demo")
    assert (await plugins.manager.load("demo"))[0]
    plugins.manager.get("demo").manifest.commands[0].description = "Does a demo"
    monkeypatch.setattr(pm, "plugin_manager", plugins.manager)
    assert help_messages.get_bot_commands()["Demo_cmd"] == "Does a demo"


def test_budget_follows_the_setting_and_caches_leave_with_their_module(monkeypatch):
    from bot.helper.ext_utils import mem_guard

    budget = mem_guard.Budget()
    monkeypatch.setattr(mem_guard.Config, "MEM_BUDGET", 10, raising=False)
    assert budget.limit == 10 * mem_guard.MB
    monkeypatch.setattr(mem_guard.Config, "MEM_BUDGET", 20, raising=False)
    assert budget.limit == 20 * mem_guard.MB

    monkeypatch.setattr(mem_guard, "_caches", {})

    def size():
        return 1

    size.__module__ = "wzplugins.demo.api"
    mem_guard.register_cache("demo", size)
    mem_guard.forget_caches("wzplugins.dem")
    assert "demo" in mem_guard._caches
    mem_guard.forget_caches("wzplugins.demo")
    assert not mem_guard._caches


@pytest.mark.parametrize("version", (1, 2))
def test_free_memory_respects_the_container_limit(monkeypatch, version):
    from bot.helper.ext_utils import mem_guard

    files = {
        2: {"memory.current": "700", "memory.stat": "anon 5\ninactive_file 200"},
        1: {
            "memory/memory.usage_in_bytes": "700",
            "memory/memory.stat": "inactive_file 1\ntotal_inactive_file 200",
        },
    }[version]
    monkeypatch.setattr(
        mem_guard, "_read_cgroup_file",
        lambda path: files.get(path.removeprefix("/sys/fs/cgroup/")),
    )
    monkeypatch.setattr(mem_guard, "limit_bytes", lambda: 1000)
    assert mem_guard.available_bytes() == 500


@pytest.mark.asyncio
async def test_kuma_reports_an_outage_once_without_the_url(monkeypatch, caplog):
    from bot.helper.ext_utils import kuma_heartbeat as kuma

    answers = [500, OSError("https://kuma.example/push/SECRET"), 200]

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, timeout):
            if not answers:
                raise asyncio.CancelledError
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return SimpleNamespace(status_code=answer)

    monkeypatch.setattr(kuma.Config, "KUMA_URL", "https://kuma.example/push/SECRET", raising=False)
    monkeypatch.setattr(kuma.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(kuma, "KUMA_INTERVAL", 0)
    with caplog.at_level("INFO", logger=kuma.LOGGER.name), pytest.raises(asyncio.CancelledError):
        await kuma.kuma_heartbeat()
    logged = [record.getMessage() for record in caplog.records if record.name == kuma.LOGGER.name]
    assert len(logged) == 2 and "HTTP 500" in logged[0] and "again" in logged[1]
    assert "SECRET" not in "".join(logged)


@pytest.mark.asyncio
async def test_links_stay_deletable_while_streaming_is_off(modules, monkeypatch):
    links = modules.links
    monkeypatch.setattr(links.Config, "DISABLE_STREAM", True)
    delete, send = AsyncMock(), AsyncMock()
    monkeypatch.setattr(links, "_delete_link", delete)
    monkeypatch.setattr(links, "send_message", send)
    await links.link_command_handler(None, SimpleNamespace(text="/link https://x/watch/abc -d"))
    assert delete.await_count == 1 and send.await_count == 0
    await links.link_command_handler(None, SimpleNamespace(text="/link https://t.me/c/1/2"))
    assert send.await_args.args[1] == links.STREAM_OFF


@pytest.mark.asyncio
async def test_a_link_range_past_the_batch_limit_is_not_merged_short(modules, monkeypatch):
    links = modules.links
    video = SimpleNamespace(mime_type="video/mp4", duration=5, file_name="a.mp4", file_size=1)
    found = [f"https://t.me/c/1/{i}" for i in range(3)]

    async def get_messages(_chat_id, ids):
        return [media_message() for _ in ids]

    def media_message():
        return SimpleNamespace(
            empty=False, chat=SimpleNamespace(id=1),
            _client=SimpleNamespace(get_messages=get_messages),
        )

    async def fetch(link, _user_id):
        return (found, "bot") if link == "range" else (media_message(), "bot")

    monkeypatch.setattr(links, "get_tg_link_message", fetch)
    monkeypatch.setattr(links, "get_media", lambda message: video)
    monkeypatch.setattr(links.Config, "MAX_BATCH_FILES", 2)
    monkeypatch.setattr(links, "database", SimpleNamespace(db=object()))
    edits = AsyncMock()
    monkeypatch.setattr(links, "edit_message", edits)
    monkeypatch.setattr(links, "send_message", AsyncMock())
    args = {**parse_stream_args(["-m"]), "link": "range"}
    message = SimpleNamespace(
        text="/link -m", reply_to_message=None, from_user=SimpleNamespace(id=5)
    )
    await links._extras_links(None, message, args)
    assert "Only 2 of 3" in edits.await_args.args[1]


@pytest.mark.asyncio
async def test_a_fresh_link_record_skips_the_short_cache(links_db):
    ns = _load(
        {"_link_record"},
        {"monotonic": monotonic, "_link_record_cache": {}, "_LINK_RECORD_TTL": 60},
    )
    assert await ns["_link_record"]("tok") is None
    links_db["tok"] = {"deleted": True}
    assert await ns["_link_record"]("tok") is None
    assert (await ns["_link_record"]("tok", True))["deleted"]


def test_covers_are_not_cached_past_the_link_expiry():
    from time import time as wall_time

    cache_for = _load({"_day_cache_control"}, {"wall_time": wall_time})["_day_cache_control"]
    assert cache_for(None) == "private, max-age=86400"
    assert int(cache_for({"exp": time() + 60}).rsplit("=", 1)[1]) <= 60


@pytest.mark.asyncio
async def test_settings_editor_keeps_text_and_rejects_wrong_types(modules, monkeypatch):
    bs = modules.settings
    saved, sent = AsyncMock(), AsyncMock()
    monkeypatch.setattr(bs, "database", SimpleNamespace(update_config=saved))
    for name in ("update_buttons", "delete_message", "_refresh_go_tokens"):
        monkeypatch.setattr(bs, name, AsyncMock())
    monkeypatch.setattr(bs, "send_message", sent)
    for key in ("AUTO_LEECH_CHATS", "MEM_BUDGET", "CLONE_FILTERS"):
        monkeypatch.setattr(bs.Config, key, bs.DEFAULT_CONFIG[key])

    async def edit(key, text):
        message = SimpleNamespace(text=text, chat=SimpleNamespace(id=5))
        await bs.edit_variable.__wrapped__(None, message, None, key)

    await edit("AUTO_LEECH_CHATS", "123456")
    assert bs.Config.AUTO_LEECH_CHATS == "123456"
    await edit("MEM_BUDGET", "256")
    assert bs.Config.MEM_BUDGET == 256 and saved.await_count == 2
    await edit("MEM_BUDGET", "lots")
    await edit("CLONE_FILTERS", "mkv")
    assert bs.Config.MEM_BUDGET == 256 and bs.Config.CLONE_FILTERS == {}
    assert saved.await_count == 2 and sent.await_count == 2


@pytest.mark.asyncio
async def test_bundled_lookup_plugins_fit_telegram_limits(monkeypatch):
    from bot.core import plugin_manager as pm

    manager = pm.PluginManager(
        SimpleNamespace(add_handler=lambda *a: None, remove_handler=lambda *a: None)
    )
    monkeypatch.setattr(manager, "_refresh_commands", lambda: None)
    for name in ("anilist", "mydramalist"):
        ok, err = await manager.load(name)
        assert ok, err
    mdl, anime = (manager.get(n).module for n in ("mydramalist", "anilist"))

    drama = {"title": "A <b", "year": None, "slug": "18452-" + "long-" * 20}
    monkeypatch.setattr(mdl, "search_dramas", AsyncMock(return_value=[drama]))
    monkeypatch.setattr(mdl, "send_message", AsyncMock())
    edits = AsyncMock()
    monkeypatch.setattr(mdl, "edit_message", edits)
    message = SimpleNamespace(text="/mdl x", from_user=SimpleNamespace(id=1234567890))
    await mdl.mydramalist_command.__wrapped__(None, message)
    button = edits.await_args.args[2].inline_keyboard[0][0]
    assert button.callback_data == "mdl 1234567890 drama 18452"
    assert "None" not in button.text

    asked = []

    async def fetch(**variables):
        asked.append(variables)

    monkeypatch.setattr(anime, "fetch_anime", fetch)
    monkeypatch.setattr(anime, "send_message", AsyncMock())
    await anime.anime_command.__wrapped__(None, SimpleNamespace(text="/anime 5114"))
    assert asked == [{"id": 5114}, {"idMal": 5114}]
    tags = {"tags": [{"name": f"Tag number {i}", "rank": 5} for i in range(200)]}
    body = anime._tags(tags)
    assert "Tag number 0<" in body and "Tag number 199<" in body
    await manager.unload_all()


def test_help_pages_carry_every_command(modules):
    from bot.modules import help as help_module

    text = help_module.help_string
    pages = help_module._help_pages(text)
    assert all(len(page) <= 4096 for page in pages)
    assert "".join(pages).strip() == text.strip() and "/plugins" in pages[-1]
