"""Tests for the Jackett search and rclone library modules.

The modules run against stubbed bot packages, so no Telegram client or config is
loaded. rclone is faked and the only HTTP server is on localhost.
"""

import asyncio
import json
import sys
import threading
import types
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).parents[1]


class FakeMessage(SimpleNamespace):
    pass


class FakeButtons:
    def __init__(self):
        self.data = []

    def data_button(self, _label, data, *_args):
        self.data.append(data)

    def build_menu(self, *_args):
        return self.data


def _readable(size):
    if not size:
        return "0B"
    return "Unknown" if size < 0 else f"{size}B"


async def _sync_to_async(func, *args):
    return func(*args)


async def _is_sudo(_client, query):
    return query.from_user.id == 1


SENT = []


async def _send(_message, text, buttons=None):
    msg = FakeMessage(id=1000 + len(SENT), text=text, buttons=buttons, reply_to_message=_message)
    SENT.append(msg)
    return msg


async def _edit(message, text, buttons=None):
    message.text, message.buttons = text, buttons
    SENT.append(message)


async def _delete(*_messages):
    pass


def _import(name):
    """Execute bot/modules/<name>.py with the packages it imports stubbed out."""
    config = SimpleNamespace(
        RCLONE_REMOTE="gd:",
        REMOTE_BASE_PATH="",
        RCLONE_SERVE_URL="",
        RCLONE_USE_REMOTE_PREFIX=True,
        OWNER_ID=1,
        DISABLE_TORRENTS=False,
        JACKETT_URL="http://jackett:9117",
        JACKETT_API_KEY="SECRET",
        JACKETT_SEARCH_LIMIT=10,
        JACKETT_SERIES_COOLDOWN=0,
        SEARCH_LIMIT=0,
    )
    log = SimpleNamespace(**dict.fromkeys(("info", "error", "warning"), lambda *a, **k: None))
    stubs = {
        "bot": {"LOGGER": log, "sudo_users": [], "DOWNLOAD_DIR": "", "__path__": []},
        "bot.core.config_manager": {
            "Config": config,
            "BinConfig": SimpleNamespace(RCLONE_NAME="rclone"),
        },
        "bot.core.torrent_manager": {"TorrentManager": SimpleNamespace(qbittorrent=None)},
        "bot.helper.ext_utils.bot_utils": {
            "new_task": lambda func: func,
            "sync_to_async": _sync_to_async,
            "create_tracked_task": lambda coro: asyncio.get_running_loop().create_task(coro),
        },
        "bot.helper.ext_utils.links_utils": {
            "is_url": lambda url: url.startswith("http") and "." in url.split("/")[2]
        },
        "bot.helper.ext_utils.status_utils": {"get_readable_file_size": _readable},
        "bot.helper.ext_utils.telegraph_helper": {"telegraph": None},
        "bot.helper.telegram_helper.bot_commands": {
            "BotCommands": SimpleNamespace(
                QbMirrorCommand=["qbmirror"], QbLeechCommand=["qbleech"]
            )
        },
        "bot.helper.telegram_helper.button_build": {"ButtonMaker": FakeButtons},
        "bot.helper.telegram_helper.filters": {
            "CustomFilters": SimpleNamespace(sudo=_is_sudo)
        },
        "bot.helper.telegram_helper.message_utils": {
            "send_message": _send,
            "edit_message": _edit,
            "delete_message": _delete,
        },
        "pyrogram.enums": {"ButtonStyle": SimpleNamespace(PRIMARY=1)},
        "pyrogram.types": {"Message": FakeMessage},
    }
    for package in ("bot.core", "bot.modules", "bot.helper", "bot.helper.ext_utils",
                    "bot.helper.telegram_helper", "pyrogram"):
        stubs[package] = {"__path__": []}
    saved = {key: sys.modules.get(key) for key in stubs}
    module = types.ModuleType(f"bot.modules.{name}")
    module.__package__ = "bot.modules"
    try:
        for key, values in stubs.items():
            sys.modules[key] = types.ModuleType(key)
            vars(sys.modules[key]).update(values)
        source = (ROOT / f"bot/modules/{name}.py").read_text(encoding="utf-8")
        exec(compile(source, f"{name}.py", "exec"), vars(module))
    finally:
        for key, value in saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value
    return vars(module)


rc = _import("rc_search")
js = _import("search")


@pytest.fixture(autouse=True)
def _reset():
    SENT.clear()
    rc["_index"].update(remote="", files=None, loaded=0, attempt=-1, failed=False)
    rc["_index_lock"] = asyncio.Lock()
    rc["pending_deletions"].clear()
    rc["get_folder_size"].cache_clear()
    vars(rc["Config"]).update(
        RCLONE_REMOTE="gd:", REMOTE_BASE_PATH="", RCLONE_SERVE_URL="", RCLONE_USE_REMOTE_PREFIX=True
    )
    js["JACKETT_CACHE"].clear()
    js["SERIES_QUEUE_LOCK"] = asyncio.Lock()
    js["Config"].JACKETT_SERIES_COOLDOWN = 0


def _files(*paths):
    """Index entries; a trailing slash marks a folder."""
    return [
        {
            "Path": p.rstrip("/"),
            "Name": p.rstrip("/").rsplit("/", 1)[-1],
            "Size": 1,
            "IsDir": p.endswith("/"),
        }
        for p in paths
    ]


@pytest.fixture
def rclone(monkeypatch):
    """Fake the rclone process: lsjson lists ``files``; every command is recorded."""
    state = SimpleNamespace(files=[], cmds=[], code=0)

    def run(cmd, **_kwargs):
        state.cmds.append(cmd[3:])
        # rclone writes notices to stderr, which must not break the JSON.
        return SimpleNamespace(
            returncode=state.code, stdout=json.dumps(state.files).encode(), stderr=b"NOTICE: x"
        )

    monkeypatch.setattr(rc["subprocess"], "run", run)
    return state


# ---------------- rclone library ---------------- #
def test_parse_size_units_and_invalid():
    assert rc["parse_size"]("1GB") == 1024**3
    assert rc["parse_size"]("500 mb") == 500 * 1024**2
    assert rc["parse_size"]("1.5KB") == 1536
    assert rc["parse_size"]("10") is None
    assert rc["parse_size"]("1.2.3GB") is None


def test_parse_date_filter_is_timezone_aware():
    now = datetime.now(UTC)
    week = rc["parse_date_filter"]("1w")
    assert week.tzinfo is not None
    assert abs((now - week) - timedelta(days=7)) < timedelta(seconds=5)
    assert abs((now - rc["parse_date_filter"]("2m")) - timedelta(days=60)) < timedelta(seconds=5)
    assert rc["parse_date_filter"]("7x") is None


def test_parse_search_args_extracts_filters():
    query, ftype, mn, mx, date = rc["parse_search_args"](
        ["the", "movie", "--type", ".MKV", "--min", "1GB", "--max", "10GB", "--date", "7d"]
    )
    assert query == "the movie"
    assert ftype == "mkv"
    assert (mn, mx) == (1024**3, 10 * 1024**3)
    assert date is not None
    # A dangling flag stays part of the query.
    assert rc["parse_search_args"](["x", "--type"])[0] == "x --type"


def test_match_file_substring_and_strict_fuzzy():
    assert rc["match_file"]("the.office", "The Office S01E01.mkv")
    assert rc["match_file"]("ofice", "office")
    assert not rc["match_file"]("forza", "formant samples.zip")


def test_apply_filters_type_size_and_date():
    recent = (datetime.now(UTC) - timedelta(days=1)).isoformat().replace("+00:00", "Z")
    old = "2001-01-01T00:00:00.123456789Z"
    files = [
        {"Name": "Movie.2020.mkv", "Size": 2 * 1024**3, "ModTime": recent},
        {"Name": "Movie.2019.mkv", "Size": 2 * 1024**3, "ModTime": old},
        {"Name": "Movie.sample.mkv", "Size": 10 * 1024**2, "ModTime": recent},
        {"Name": "Movie.zip", "Size": 2 * 1024**3, "ModTime": recent},
        {"Name": "Movie", "IsDir": True, "Size": -1, "ModTime": recent},
    ]
    names = lambda result: [f["Name"] for f in result]  # noqa: E731
    assert len(rc["apply_filters"](files, "movie")) == 5
    assert names(rc["apply_filters"](files, "movie", file_type="mkv", min_size=1024**3)) == [
        "Movie.2020.mkv",
        "Movie.2019.mkv",
    ]
    assert names(
        rc["apply_filters"](files, "", file_type="mkv", date_filter=rc["parse_date_filter"]("7d"))
    ) == ["Movie.2020.mkv", "Movie.sample.mkv"]
    # Directories ignore size limits.
    assert "Movie" in names(rc["apply_filters"](files, "movie", max_size=1))


def test_highlight_escapes_html_and_bolds_matches():
    assert rc["highlight_match"]("A<b>&Office.mkv", "office") == "A&lt;b&gt;&amp;<b>Office</b>.mkv"
    assert rc["highlight_match"]("x<y", "") == "x&lt;y"


def test_is_valid_query():
    assert rc["is_valid_query"]("movie")
    assert not rc["is_valid_query"]("  ")
    assert not rc["is_valid_query"]("*?")


def test_pagination_bounds():
    assert rc["RESULTS_PER_PAGE"] == 4
    assert rc["page_bounds"](10, 0) == (0, 4, 3)
    assert rc["page_bounds"](10, 2) == (8, 10, 3)
    assert rc["page_bounds"](10, 9) == (8, 10, 3)
    assert rc["page_bounds"](0, 0) == (0, 0, 1)


def test_match_file_words_in_any_order():
    assert rc["match_file"]("office 2019", "Office.US.2019.mkv")
    assert not rc["match_file"]("office 2020", "Office.US.2019.mkv")


def test_bad_filter_values_are_reported_and_dashes_accepted():
    for args in (["x", "--min", "big"], ["x", "--date", "9" * 12 + "y"]):
        with pytest.raises(ValueError, match="Invalid value for --"):
            rc["parse_search_args"](args)
    assert rc["parse_search_args"](["x", "—min", "1KB"])[2] == 1024


def test_size_filter_alone_skips_folders():
    files = [{"Name": "a", "IsDir": True}, {"Name": "b", "Size": 9}]
    assert [f["Name"] for f in rc["apply_filters"](files, "", min_size=5)] == ["b"]


def test_index_survives_notices_and_is_shared_by_waiting_callers(rclone):
    rclone.files = [{**_files("a.mkv")[0], "MimeType": "video/x", "ID": "1"}]

    async def go():
        return await asyncio.gather(*(rc["search_files"]() for _ in range(5)))

    assert all(r == _files("a.mkv") for r in asyncio.run(go()))
    assert len(rclone.cmds) == 1


def test_failed_refresh_and_changed_remote(rclone):
    rclone.files = _files("a.mkv")

    async def go():
        assert await rc["search_files"]()
        rclone.code = 1
        assert await rc["search_files"](force=True) is None
        assert await rc["search_files"]()  # the old index still serves
        rc["Config"].RCLONE_REMOTE = "other:"
        assert await rc["search_files"]() is None  # never another remote's files
        rclone.code, rclone.files = 0, []
        assert await rc["search_files"](force=True) == []
        rclone.cmds.clear()
        rc["Config"].RCLONE_REMOTE = "local_folder"
        assert await rc["search_files"](force=True) is None
        assert rclone.cmds == []

    asyncio.run(go())


def test_remote_and_serve_paths():
    cfg = rc["Config"]
    cfg.RCLONE_REMOTE = "gd:Media"
    assert rc["remote_path"]("x y") == "gd:Media/x y"
    assert rc["remote_path"]("x", "gd:") == "gd:x"
    assert rc["serve_link"]("x") == ""
    cfg.RCLONE_SERVE_URL = "https://s"
    assert rc["serve_link"]("x #1", True) == "https://s/gd/Media/x%20%231/"
    cfg.RCLONE_REMOTE, cfg.REMOTE_BASE_PATH = "gd:", "Media"
    assert rc["serve_link"]("Media/x") == rc["serve_link"]("x") == "https://s/gd/Media/x"
    cfg.RCLONE_USE_REMOTE_PREFIX = False
    assert rc["serve_link"]("x") == "https://s/Media/x"


def test_upload_is_added_to_the_index_once(rclone):
    rc["Config"].RCLONE_REMOTE = "gd:Media"
    asyncio.run(rc["search_files"]())
    for _ in range(2):
        rc["note_upload"]("gd:Media/new.mkv", 5, False)
    rc["note_upload"]("gd:Media2/other.mkv", 5, False)
    assert [f["Path"] for f in rc["_index"]["files"]] == ["new.mkv"]


def test_delete_targets_prefer_exact_name_and_collapse_folders():
    files = _files("Show/", "Show/Show.S01.mkv", "Showtime/", "x/Show/", "Other.mkv")
    find = lambda target: [f["Path"] for f in rc["find_delete_targets"](files, target)]  # noqa: E731
    assert find("show") == ["Show", "x/Show"]
    assert find("x/Show/") == ["x/Show"]
    assert find("showt") == ["Showtime"]
    assert find("othr") == []  # no fuzzy guesses


def _delete_flow(target, presser=1, change_remote=None):
    user = SimpleNamespace(id=5, username="u")
    message = FakeMessage(text=f"/rcldelete {target}", from_user=user)

    async def answer(*_args, **_kwargs):
        pass

    async def go():
        await rc["rcldelete_command"](None, message)
        request = SENT[-1]
        if not getattr(request, "buttons", None):
            return
        if change_remote:
            rc["Config"].RCLONE_REMOTE = change_remote
        await rc["rcl_delete_callback"](
            None,
            SimpleNamespace(
                data=request.buttons[0],
                from_user=SimpleNamespace(id=presser),
                message=request,
                answer=answer,
            ),
        )

    asyncio.run(go())


def test_delete_uses_the_requested_remote_and_updates_the_index(rclone):
    rc["Config"].RCLONE_REMOTE = "gd:Media"
    rclone.files = _files("A [1]/", "A [1]/b.mkv", "A [1].mkv")
    _delete_flow("A [1]", change_remote="other:")
    assert rclone.cmds[1:] == [["purge", "gd:Media/A [1]"]]
    assert [f["Path"] for f in rc["_index"]["files"]] == ["A [1].mkv"]
    rclone.cmds.clear()
    rc["Config"].RCLONE_REMOTE = "gd:Media"
    _delete_flow("A [1].mkv")
    assert ["deletefile", "gd:Media/A [1].mkv"] in rclone.cmds


def test_delete_needs_sudo_and_refuses_unlisted_matches(rclone):
    rclone.files = _files("a.mkv", *(f"many/{i}.mkv" for i in range(30)))
    _delete_flow("a.mkv", presser=5)
    _delete_flow("mkv")
    assert "TOO MANY" in SENT[-1].text
    _delete_flow(".")
    assert all(cmd[0] == "lsjson" for cmd in rclone.cmds)


# ---------------- Jackett ---------------- #
TORZNAB = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed">
<channel>
  <item><title>Show.S01.1080p</title><size>100</size><link>http://x/1.torrent</link>
    <torznab:attr name="seeders" value="5"/></item>
  <item><title>Show.S02E03.720p</title><size>50</size><link>http://x/2.torrent</link>
    <torznab:attr name="seeders" value="40"/>
    <torznab:attr name="magneturl" value="magnet:?xt=urn:btih:abc&amp;dn=x"/></item>
  <item><title>No Link</title><size>1</size></item>
  <item><title>Movie.2020</title><size>bad</size><link>http://x/3.torrent</link>
    <torznab:attr name="seeders" value="n/a"/></item>
</channel></rss>"""


def test_parse_torznab_prefers_magnet_and_sorts_by_seeders():
    results = js["parse_torznab"](TORZNAB, 10)
    assert [r["title"] for r in results] == ["Show.S02E03.720p", "Show.S01.1080p", "Movie.2020"]
    assert results[0]["url"] == "magnet:?xt=urn:btih:abc&dn=x"
    assert results[1]["url"] == "http://x/1.torrent"
    # The best seeded results survive the limit, not the first ones.
    assert js["parse_torznab"](TORZNAB, 1)[0]["title"] == "Show.S02E03.720p"
    # Glued SxxEyy episode tags are not detected as a season.
    assert results[0]["season"] is None
    assert (results[1]["season"], results[1]["is_pack"]) == (1, True)
    assert results[2]["size"] == 0 and results[2]["seeders"] == 0
    assert len(js["parse_torznab"](TORZNAB, 1)) == 1


def test_parse_torznab_without_channel():
    assert js["parse_torznab"]("<rss/>", 10) == []
    with pytest.raises(ValueError, match="Invalid API Key"):
        js["parse_torznab"]('<error code="100" description="Invalid API Key"/>', 10)


def test_jackett_api_url_variants():
    url = js["jackett_api_url"]
    assert url("http://h:9117/") == "http://h:9117/api/v2.0/indexers/all/results/torznab/api"
    assert url("https://api.h.com") == "https://api.h.com/api/v2.0/indexers/all/results/torznab/api"
    assert url("http://h:9696") == "http://h:9696/api/v1/search"
    assert url("http://h:9696/1/api") == "http://h:9696/1/api"
    assert url("http://h/torznab/all") == "http://h/torznab/all"


def test_season_detection_and_distinct_seasons():
    season = js["parse_season_info"]
    assert season("Show Complete Series 1080p") == (True, None, True)
    assert season("Show.Season 3.1080p") == (True, 3, True)
    assert season("Movie.2020.1080p") == (False, None, False)
    assert season("Show.S01-S05.1080p") == (True, None, True)
    assert season("Show.S02.E03.1080p") == (True, 2, False)
    assert 4 not in js["_distinct_seasons"]([{"season": 4, "is_pack": False}])
    results = [{"season": 2, "t": "a"}, {"season": 1}, {"season": 2, "t": "b"}, {"season": None}]
    seasons = js["_distinct_seasons"](results)
    assert sorted(seasons) == [1, 2] and seasons[2]["t"] == "a"
    assert js["jackett_total_pages"]([0] * 17) == 3
    assert js["jackett_total_pages"]([]) == 1


class _Indexer(BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):
        self.seen.append((self.path, self.headers.get("X-Api-Key")))
        body = b"<html>"
        if self.path.startswith("/api/v1/search"):
            body = json.dumps(
                [
                    {"title": "A", "size": 1, "seeders": 1, "protocol": "torrent", "downloadUrl": "http://p/1"},
                    {"title": "B", "size": 1, "seeders": 9, "protocol": "torrent", "magnetUrl": "http://p/2"},
                    {"title": "N", "size": 1, "protocol": "usenet", "downloadUrl": "http://p/3"},
                ]
            ).encode()
        elif self.path == "/torrent":
            body = b"d4:infode"
        elif self.path in ("/hop", "/magnet"):
            self.send_response(302)
            self.send_header("Location", "/magnet" if self.path == "/hop" else f"{MAGNET} -z")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


MAGNET = "magnet:?xt=urn:btih:" + "a" * 40


@pytest.fixture
def indexer():
    server = HTTPServer(("127.0.0.1", 0), _Indexer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _Indexer.seen.clear()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def test_prowlarr_base_url_uses_its_json_search(indexer, monkeypatch):
    monkeypatch.setattr(js["Config"], "JACKETT_URL", f"{indexer}/prowlarr/..")
    monkeypatch.setitem(js, "jackett_api_url", lambda _url: f"{indexer}/api/v1/search")
    results = asyncio.run(js["query_jackett"]("x y"))
    assert [r["title"] for r in results] == ["B", "A"]
    assert _Indexer.seen == [("/api/v1/search?query=x+y&type=search", "SECRET")]


def test_indexer_links_become_a_magnet_or_torrent_file(indexer, monkeypatch, tmp_path):
    monkeypatch.setitem(js, "DOWNLOAD_DIR", f"{tmp_path.as_posix()}/")
    resolve = js["resolve_torrent_link"]
    # A space must not turn the rest of a magnet into command flags.
    assert asyncio.run(resolve(f"{indexer}/hop")) == f"{MAGNET}%20-z"
    assert Path(asyncio.run(resolve(f"{indexer}/torrent"))).read_bytes() == b"d4:infode"
    with pytest.raises(ValueError, match="did not return a torrent"):
        asyncio.run(resolve(f"{indexer}/page"))


def _press(data, user_id=5, message=None):
    answers = []

    async def answer(text="", **_kwargs):
        answers.append(text)

    query = SimpleNamespace(
        data=data, from_user=SimpleNamespace(id=user_id), message=message, answer=answer
    )
    return js["jackett_search_update"](None, query), answers


def _session(count=3):
    command = FakeMessage(id=7, text="/search x", from_user=SimpleNamespace(id=5))
    session = {
        "results": [js["_result_entry"](f"Show.S0{i}", 1, 1, f"{MAGNET}&dn={i}") for i in range(1, count + 1)],
        "user_id": 5,
        "message": command,
        "query": "x",
        "engine": "Jackett",
        "is_indexer": True,
        "page_no": 1,
    }
    return session, js["_remember_search"](session)


@pytest.fixture
def started(monkeypatch):
    tasks = []

    class Mirror:
        def __init__(self, _client, message, is_qbit, is_leech):
            tasks.append((message.id, message.from_user.id, message.text, is_qbit, is_leech))

        async def new_event(self):
            pass

    module = types.ModuleType("bot.modules.mirror_leech")
    module.Mirror = Mirror
    for name in ("bot", "bot.modules"):
        package = types.ModuleType(name)
        package.__path__ = []
        monkeypatch.setitem(sys.modules, name, package)
    monkeypatch.setitem(sys.modules, "bot.modules.mirror_leech", module)
    return tasks


def test_result_button_starts_the_task_as_the_searching_user(started):
    async def go():
        _, search_id = _session()
        # The menu's own message belongs to the bot and may have lost its reply.
        menu = FakeMessage(id=8, from_user=SimpleNamespace(id=99), reply_to_message=None)
        await _press(f"torser {search_id} run leech 0", user_id=6, message=menu)[0]
        assert started == []
        await _press(f"torser {search_id} run leech 0", message=menu)[0]
        await asyncio.sleep(0)

    asyncio.run(go())
    assert started == [(7, 5, f"/qbleech {MAGNET}&dn=1", True, True)]
    assert not js["JACKETT_CACHE"]


def test_all_seasons_use_separate_messages_and_can_be_cancelled(started):
    async def go(cooldown):
        started.clear()
        js["Config"].JACKETT_SERIES_COOLDOWN = cooldown
        session, search_id = _session()
        menu = FakeMessage(id=8)
        await _press(f"torser {search_id} run_all mirror", message=menu)[0]
        for _ in range(20):
            await asyncio.sleep(0)
        if cooldown:
            stranger, answers = _press(f"torser {search_id} cancel", user_id=6, message=menu)
            await stranger
            assert "not yours" in answers[0] and not session["queue"].cancelled()
            await _press(f"torser {search_id} cancel", message=menu)[0]
            await asyncio.gather(session["queue"], return_exceptions=True)
            assert session["queue"].cancelled() and "CANCELLED" in menu.text
        assert not js["JACKETT_CACHE"]
        return list(started)

    done = asyncio.run(go(0))
    assert len({task[0] for task in done}) == 3 and {task[1] for task in done} == {5}
    js["SERIES_QUEUE_LOCK"] = asyncio.Lock()
    assert len(asyncio.run(go(60))) == 1


def test_details_hide_indexer_links_with_the_api_key():
    session, _ = _session()
    item = js["_result_entry"]("A", 1, 1, "http://jackett:9117/dl/?jackett_apikey=SECRET")
    assert "SECRET" not in js["_release_details"]("T", item, session, "Choose")
    item["url"] = MAGNET + "&tr=udp://x" * 500
    details = js["_release_details"]("T", item, session, "Choose")
    assert details.count("tr=udp://x") == 500


def test_search_sessions_are_bounded():
    for _ in range(js["JACKETT_CACHE_LIMIT"] + 5):
        _session()
    assert len(js["JACKETT_CACHE"]) == js["JACKETT_CACHE_LIMIT"]
