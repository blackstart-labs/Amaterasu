"""Limits for users without sudo, and the small helpers added with them."""

import ast
import asyncio
import importlib.util
import io
import os
import pickle
import sys
from collections import OrderedDict
from pathlib import Path
from time import monotonic
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_module(monkeypatch, dotted):
    """Import one real module without starting the bot."""
    for name in ("bot", "bot.core", "bot.helper", "bot.helper.ext_utils"):
        package = ModuleType(name)
        package.__path__ = [str(ROOT.joinpath(*name.split(".")))]
        monkeypatch.setitem(sys.modules, name, package)
    sys.modules["bot"].sudo_users = [2]
    sys.modules["bot"].user_data = {3: {"SUDO": True}}
    config = ModuleType("bot.core.config_manager")
    config.Config = SimpleNamespace(OWNER_ID=1)
    monkeypatch.setitem(sys.modules, config.__name__, config)
    spec = importlib.util.spec_from_file_location(
        dotted, ROOT.joinpath(*dotted.split(".")).with_suffix(".py")
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, dotted, module)
    spec.loader.exec_module(module)
    return module


def load_function(path, name, **namespace):
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    node = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    )
    node.decorator_list = []
    exec(compile(ast.Module([node], []), path, "exec"), namespace)
    return namespace[name]


@pytest.fixture
def guard(monkeypatch):
    return load_module(monkeypatch, "bot.helper.ext_utils.task_guard")


def test_sudo_users(guard):
    assert [guard.is_sudo_user(i) for i in (1, 2, 3, 4)] == [True, True, True, False]


def test_ytdlp_options_that_run_programs_or_read_files_are_refused(guard):
    exec_step = [{"key": "Exec", "exec_cmd": "id"}]
    audio_step = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3"}]
    safe, refused = guard.safe_ytdlp_options(
        {
            "format": "best",
            "postprocessors": exec_step,
            "external_downloader": "sh",
            "cookiefile": "/etc/passwd",
            "outtmpl": "/x",
        }
    )
    assert safe == {"format": "best"}
    assert refused == ["cookiefile", "external_downloader", "outtmpl", "postprocessors"]
    assert guard.safe_ytdlp_options({"postprocessors": audio_step}) == (
        {"postprocessors": audio_step},
        [],
    )


@pytest.mark.parametrize(
    "flags, refused",
    [
        ("--transfers:4|--fast-list", []),
        ("--password-command:id", ["--password-command"]),
        ("--config=/etc/x", ["--config=/etc/x"]),
        ("--transfers:--config", ["--transfers"]),
    ],
)
def test_rclone_flags(guard, flags, refused):
    assert guard.refused_rclone_flags(flags) == refused


@pytest.mark.parametrize(
    "text",
    [
        "[a]\ntype = local\n",
        "[a]\ntoken = x\n",
        "[a]\ntype = sftp\nssh = sh -c id\n",
        "[a]\ntype = webdav\nbearer_token_command = id\n",
        "[a]\ntype = drive\nservice_account_file = /etc/passwd\n",
        "[a]\ntype = drive\ntoken = x\n  type = local\n",
        "[a]\ntype = alias\nremote = /etc\n",
        "[a]\ntype = alias\nremote = :local:/etc\n",
        "[a]\ntype = union\nupstreams = /etc b:\n[b]\ntype = drive\n",
        "not a config",
    ],
)
def test_rclone_config_cannot_reach_the_server(guard, text):
    with pytest.raises(ValueError):
        guard.check_rclone_config(text)


def test_normal_rclone_config_is_accepted(guard):
    guard.check_rclone_config(
        "[g]\ntype = drive\ntoken = {\"a\":\"b\"}\nservice_account_file =\n"
        "[c]\ntype = crypt\nremote = g:secret\npassword = x\n"
    )


@pytest.mark.parametrize(
    "url, private",
    [
        ("http://127.0.0.1:6800/jsonrpc", True),
        ("http://10.0.0.4/", True),
        ("http://169.254.169.254/latest", True),
        ("http://[::1]/", True),
        ("http://8.8.8.8/", False),
    ],
)
def test_private_links_are_refused(guard, url, private):
    if private:
        with pytest.raises(ValueError):
            asyncio.run(guard.ensure_public_url(url))
    else:
        asyncio.run(guard.ensure_public_url(url))


def test_uploaded_token_pickle_cannot_run_code(monkeypatch):
    from google.oauth2.credentials import Credentials

    module = load_module(monkeypatch, "bot.helper.ext_utils.google_token")

    class Evil:
        def __reduce__(self):
            return os.system, ("echo no",)

    with pytest.raises(pickle.UnpicklingError):
        module.load_google_credentials(io.BytesIO(pickle.dumps(Evil())))
    saved = Credentials("tok", refresh_token="ref", client_id="id", scopes=["s"])
    loaded = module.load_google_credentials(io.BytesIO(pickle.dumps(saved)))
    assert (loaded.token, loaded.refresh_token) == ("tok", "ref")


def test_path_size(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "a").write_bytes(b"123")
    (tmp_path / "sub" / "b").write_bytes(b"4567")
    size = load_function(
        "bot/helper/ext_utils/files_utils.py", "_path_size", ospath=os.path, walk=os.walk
    )
    assert size(str(tmp_path)) == 7
    assert size(str(tmp_path / "a")) == 3


def test_unstarted_items_no_longer_block_the_group():
    release = load_function(
        "bot/helper/common.py", "_release_unstarted_siblings", task_dict_lock=asyncio.Lock()
    )
    task = SimpleNamespace(same_dir={"f": {"total": 5, "tasks": {1}}}, is_merge=False)
    asyncio.run(release(task, 3))
    assert task.same_dir["f"]["total"] == 2
    asyncio.run(release(task, 0))
    assert task.same_dir["f"]["total"] == 2


def test_stream_message_is_fetched_once_per_client():
    get_message = AsyncMock(return_value="message")
    cached = load_function(
        "web/wserver.py",
        "_cached_message",
        monotonic=monotonic,
        get_message=get_message,
        _message_cache=OrderedDict(),
        _MESSAGE_CACHE_TTL=300,
    )

    async def seek():
        for client_id in (0, 0, 1):
            assert await cached(client_id, None, -100, 7) == "message"

    asyncio.run(seek())
    assert get_message.await_count == 2


def test_status_edit_does_not_hold_the_task_lock():
    async def main():
        lock = asyncio.Lock()
        held = []

        async def edit_message(message, *_args, **_kwargs):
            held.append(lock.locked())
            return message

        message = SimpleNamespace(id=1, text="old")
        update = load_function(
            "bot/helper/telegram_helper/message_utils.py",
            "update_status_message",
            Config=SimpleNamespace(STATUS_UPDATE_INTERVAL=1),
            _status_locks={5: asyncio.Lock()},
            edit_message=edit_message,
            get_idle_status_message=lambda _sid: ("idle", None),
            intervals={"stopAll": False, "status": {}},
            status_dict={5: {"message": message, "time": 0, "is_user": False}},
            task_dict={},
            task_dict_lock=lock,
            time=lambda: 100.0,
        )
        await update(5)
        assert held == [False]
        assert message.text == "idle"

    asyncio.run(main())


@pytest.mark.parametrize("switched_off", [False, True])
def test_daily_restart_waits_for_running_tasks(monkeypatch, switched_off):
    tasks = {1: "running"}
    config = SimpleNamespace(AUTO_RESTART=True)
    restart = ModuleType("bot.modules.restart")
    restart.scheduled_restart = AsyncMock()
    for name in ("bot", "bot.core", "bot.modules"):
        package = ModuleType(name)
        package.__path__ = []
        monkeypatch.setitem(sys.modules, name, package)
    monkeypatch.setitem(sys.modules, restart.__name__, restart)

    async def sleep(_seconds):
        restart.scheduled_restart.assert_not_awaited()
        if switched_off:
            config.AUTO_RESTART = False
        else:
            tasks.clear()

    run = load_function(
        "bot/core/auto_restart.py",
        "_run_scheduled_restart",
        __package__="bot.core",
        __name__="bot.core.auto_restart",
        Config=config,
        LOGGER=SimpleNamespace(info=lambda *_: None),
        _shutdown_requested=False,
        sleep=sleep,
        task_dict=tasks,
    )
    asyncio.run(run())
    assert restart.scheduled_restart.await_count == (0 if switched_off else 1)


def test_login_stops_after_five_wrong_passwords():
    pytest.importorskip("fastapi")
    attempts = {}
    shared = {"_pin_attempts": attempts, "_PIN_RATE_WINDOW": 60, "_PIN_RATE_LIMIT": 5}
    login = load_function(
        "web/wserver.py",
        "login_submit",
        Request=object,
        _PIN_RATE_WINDOW=60,
        _login_pass_configured=lambda: True,
        _get_config=lambda: SimpleNamespace(LOGIN_PASS="pässword"),
        _login_response=lambda _request, _error, status_code=200: status_code,
        _pin_rate_limited=load_function("web/wserver.py", "_pin_rate_limited", **shared),
        _record_pin_attempt=load_function("web/wserver.py", "_record_pin_attempt", **shared),
    )
    request = SimpleNamespace(
        client=SimpleNamespace(host="1.2.3.4"),
        form=AsyncMock(return_value={"password": "wröng"}),
    )

    async def main():
        return [await login(request) for _ in range(6)]

    assert asyncio.run(main()) == [401] * 5 + [429]


def help_examples():
    tree = ast.parse((ROOT / "bot/helper/ext_utils/help_messages.py").read_text("utf-8"))
    text = next(
        node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign) and node.targets[0].id == "ffmpeg_cmds"
    )
    line = next(x for x in text.splitlines() if x.startswith("Examples: "))
    return ast.literal_eval(line.removeprefix("Examples: "))


def test_normal_ffmpeg_commands_need_no_sudo(guard):
    guard.check_ffmpeg_commands(
        help_examples()
        + [
            "-i mltb.mkv -map 0 -c:v libx265 -crf 24 -preset fast "
            "-x265-params log-level=error:keyint=240 -c:a copy mltb.mkv -del",
            "-ss 10 -i mltb.video -t 60 -vf \"scale=-2:720,fps=30000/1001\" mltb.mp4",
            "-i mltb.video -vf \"drawtext=text='Hi, you':fontsize=24:x=(w-tw)/2\" mltb",
            "-i mltb.video -vf \"select='between(t,1,2)',setpts=N/FRAME_RATE/TB\" mltb",
            "-i mltb.video -filter_complex \"[0:v]split[a][b];[a][b]overlay=10:10[v]\" -map [v] mltb",
            "-i mltb.video -metadata title=\"A/B: C\" -c copy mltb.mkv",
        ]
    )


@pytest.mark.parametrize(
    "command",
    [
        "-i mltb -i /etc/passwd -c copy mltb.mkv",
        "-i mltb -i http://127.0.0.1/ mltb.mkv",
        "-i mltb -c copy config.py",
        "-i mltb -c copy mltb/../../config.py",
        "-i mltb -metadata mltb/../../config.py mltb.mkv",
        "-metadata -i -i /etc/passwd mltb.mkv",
        "-i mltb -an /etc/x",
        "-f lavfi -i mltb mltb.mkv",
        "-i mltb -f tee mltb",
        "-i mltb -vf movie=/etc/passwd mltb.mkv",
        "-i mltb -vf \"null,mo\\\\vie=x\" mltb.mkv",
        "-i mltb -filter:v \"[in]null[a];movie=x[b]\" mltb.mkv",
        "-i mltb -vf \"drawtext=text\\\\file=x\" mltb.mkv",
        "-i mltb -vf drawtext=/text=x mltb.mkv",
        "-i mltb -vf \"null'\" mltb.mkv",
        "-i mltb -/filter_complex x mltb.mkv",
        "-i mltb -filter_complex_script x mltb.mkv",
        "-i mltb -attach config.py mltb.mkv",
        "-i mltb -x265-params csv=config.py mltb.mkv",
        "-i mltb -passlogfile x mltb.mkv",
        "-i 'mltb",
    ],
)
def test_ffmpeg_commands_that_open_other_files_are_refused(guard, command):
    with pytest.raises(ValueError):
        guard.check_ffmpeg_commands([command])


@pytest.mark.parametrize("text", ["-i mltb mltb", [["-i"]]])
def test_ffmpeg_commands_must_be_a_list_of_strings(guard, text):
    with pytest.raises(ValueError):
        guard.check_ffmpeg_commands(text)


def test_the_examples_shown_in_user_settings_can_be_saved(guard):
    source = (ROOT / "bot/modules/users_settings.py").read_text("utf-8")
    line = next(x for x in source.splitlines() if x.startswith('Example: {"format"'))
    options = ast.literal_eval(
        line.removeprefix("Example: ").replace('float("inf")', "10")
    )
    guard.check_user_setting("YT_DLP_OPTIONS", options)
    guard.check_user_setting("RCLONE_FLAGS", "--buffer-size:8M|--drive-starred-only")
    guard.check_user_setting("FFMPEG_CMDS", {"subtitle": help_examples()})
    guard.check_user_setting("LEECH_PREFIX", "anything")


@pytest.mark.parametrize(
    "option, value",
    [
        ("RCLONE_FLAGS", "--password-command:id"),
        ("FFMPEG_CMDS", {"x": ["-i /etc/passwd mltb"]}),
        ("YT_DLP_OPTIONS", {"cookiefile": "x"}),
        ("YT_DLP_OPTIONS", {"postprocessor_args": {"ffmpeg": ["-i", "/etc/passwd"]}}),
        ("YT_DLP_OPTIONS", {"postprocessor_args": ["x"]}),
    ],
)
def test_refused_settings_are_reported_when_saved(guard, option, value):
    with pytest.raises(ValueError, match="can't be used"):
        guard.check_user_setting(option, value)
