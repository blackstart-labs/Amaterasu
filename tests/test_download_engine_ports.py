"""Staged qBittorrent, Seedr.cc and AllDebrid engines."""

import asyncio
import hashlib
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pyrogram.enums import ChatType

from bot.core.config_manager import Config
from bot.core.tg_client import TgClient
from bot.helper.ext_utils.exceptions import DirectDownloadLinkException
from bot.helper.mirror_leech_utils.download_utils import alldebrid_resolver as ad
from bot.helper.mirror_leech_utils.download_utils.staged_qbit_planner import (
    StagedFile,
    normalize_storage_percent,
    plan_batch,
    preflight_error,
    usable_space,
)

# Importing bot.modules registers a handler on the client.
if TgClient.bot is None:
    TgClient.bot = MagicMock()

GB = 1024**3
MAGNET = f"magnet:?xt=urn:btih:{'a' * 40}"


def run(coro):
    return asyncio.run(coro)


# ── staged planner ─────────────────────────────────────────────────────────


def test_storage_percent_is_clamped_and_defaults_on_bad_input():
    assert normalize_storage_percent(30) == 30
    assert normalize_storage_percent(250) == 100
    assert normalize_storage_percent(0) == 50
    assert normalize_storage_percent("x") == 50
    assert usable_space(10 * GB, 50) == 5 * GB
    assert usable_space(-5, 50) == 0


def test_plan_batch_keeps_torrent_order_and_skips_files_that_do_not_fit():
    files = [
        StagedFile(0, "a", 4 * GB),
        StagedFile(1, "b", 3 * GB),
        StagedFile(2, "c", 2 * GB),
        StagedFile(3, "d", 1 * GB),
    ]
    batch = plan_batch(files, 6 * GB)
    assert [f.index for f in batch] == [0, 2]
    assert plan_batch(files, GB // 2) == []


def test_preflight_rejects_unselected_oversized_and_unsplittable_files():
    files = [StagedFile(0, "small", GB), StagedFile(1, "big", 5 * GB)]
    assert preflight_error([], 10 * GB) == "No torrent files are selected."
    assert "big" in preflight_error(files, 4 * GB)
    assert "upload destination" in preflight_error(files, 10 * GB, 2 * GB)
    assert preflight_error(files, 10 * GB, 8 * GB) == ""


def test_staged_status_merges_completed_and_active_bytes():
    from bot.helper.mirror_leech_utils.status_utils.staged_qbit_status import (
        StagedQbitStatus,
    )

    coordinator = SimpleNamespace(
        phase="Downloading batch",
        completed_bytes=2 * GB,
        current_bytes=GB,
        total_bytes=4 * GB,
        active_uploader=None,
        files=[1, 2, 3, 4],
        completed_files=2,
        speed=0,
        hash="abcdef0123456789",
    )
    listener = SimpleNamespace(name="Show", is_leech=True, staged_drive_root="")
    status = StagedQbitStatus(listener, coordinator)
    assert status.progress() == "75.0%"
    assert status.name() == "[Downloading batch | Files: 2/4] Show"
    assert status.gid() == "abcdef012345"
    assert status.eta() == "-"
    coordinator.phase = "Uploading batch"
    assert status.progress() == "50.0%"


def _coordinator(tmp_path, files, **listener):
    from bot.helper.mirror_leech_utils.download_utils.staged_qbit_download import (
        StagedQbitCoordinator,
    )

    listener = SimpleNamespace(dir=str(tmp_path / "dl"), is_cancelled=False, **listener)
    coordinator = StagedQbitCoordinator(listener, "h" * 40, str(tmp_path / "dl"))
    coordinator.files = coordinator.current_batch = files
    return coordinator


def test_staged_progress_is_separate_for_each_replied_torrent_file():
    from bot.helper.mirror_leech_utils.download_utils.staged_qbit_download import (
        staged_progress_key,
    )

    message = SimpleNamespace(chat=SimpleNamespace(id=1), text="/qbstreamleech")
    keys = {
        staged_progress_key(
            SimpleNamespace(message=message, user_id=2, staged_hash=torrent)
        )
        for torrent in ("aaa", "bbb")
    }
    assert len(keys) == 2


def test_staged_single_file_is_found_by_the_leech_uploader_walk(tmp_path):
    import os

    (tmp_path / "dl").mkdir()
    (tmp_path / "dl" / "movie.mkv").write_bytes(b"data")
    coordinator = _coordinator(tmp_path, [StagedFile(0, "movie.mkv", 4)])
    root = run(coordinator._make_stage_tree())
    assert os.path.isfile(root)
    walked = [name for _, _, names in os.walk(coordinator.stage_dir) for name in names]
    assert walked == ["movie.mkv"]


def test_staged_batch_skips_every_other_file_including_excluded_ones(
    tmp_path, monkeypatch
):
    calls = []

    async def file_prio(_hash, ids, prio):
        calls.append((ids, prio))

    coordinator = _coordinator(tmp_path, [StagedFile(1, "b", 1)])
    coordinator._file_ids = [0, 1, 2]

    async def qbit():
        return SimpleNamespace(torrents=SimpleNamespace(file_prio=file_prio))

    monkeypatch.setattr(coordinator, "_qbit", qbit)
    run(coordinator._set_batch_priorities(coordinator.current_batch))
    assert calls == [([1], 1), ([0, 2], 0)]


def test_staged_run_uploads_every_batch_and_cleans_up(tmp_path, monkeypatch):
    from bot.helper.mirror_leech_utils.download_utils import staged_qbit_download as sq

    files = [StagedFile(0, "Show/a.mkv", 3), StagedFile(1, "Show/b.mkv", 3)]
    coordinator = _coordinator(
        tmp_path,
        [],
        mid=1,
        multi=0,
        message=None,
        is_leech=True,
        max_split_size=100,
        excluded_extensions=[],
        staged_upload_error="",
    )
    wanted = set()
    torrent = SimpleNamespace(
        dlspeed=0, num_seeds=0, num_leechs=0, state="downloading"
    )
    uploaded = []
    finished = []

    class Torrents:
        async def info(self, **_):
            return [torrent]

        async def files(self, _hash, ids=None):
            return [
                SimpleNamespace(
                    index=f.index, name=f.name, size=f.size, priority=1, progress=1
                )
                for f in files
                if ids is None or f.index in ids
            ]

        async def file_prio(self, _hash, ids, prio):
            (wanted.update if prio else wanted.difference_update)(ids)

        async def start(self, _hashes):
            for f in files:
                if f.index in wanted:
                    path = tmp_path / "dl" / f.name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"abc")

        async def nothing(self, *_):
            return None

        stop = delete = delete_tags = nothing

    async def qbit():
        return SimpleNamespace(torrents=Torrents())

    async def budget():
        return 4

    async def nothing(*_, **__):
        return None

    async def not_queued(*_):
        return False, None

    async def upload(stage_root, _coordinator):
        uploaded.append(sorted(p.name for p in (tmp_path / "dl-stage" / "Show").iterdir()))

    async def complete():
        finished.append(coordinator.completed_files)

    async def failed(error, **_):
        raise AssertionError(error)

    coordinator.listener.upload_staged_batch = upload
    coordinator.listener.staged_complete = complete
    coordinator.listener.staged_error = failed
    monkeypatch.setattr(coordinator, "_qbit", qbit)
    monkeypatch.setattr(coordinator, "_budget", budget)
    monkeypatch.setattr(sq, "staged_progress_enabled", lambda: False)
    monkeypatch.setattr(sq, "limit_checker", nothing)
    monkeypatch.setattr(sq, "send_status_message", nothing)
    monkeypatch.setattr(sq, "check_running_tasks", not_queued)
    monkeypatch.setattr(sq, "start_from_queued", nothing)
    monkeypatch.setattr(sq, "task_dict", {})
    monkeypatch.setattr(sq, "task_dict_lock", asyncio.Lock())
    monkeypatch.setattr(sq, "queue_dict_lock", asyncio.Lock())
    run(coordinator.run())
    assert uploaded == [["a.mkv"], ["b.mkv"]]
    assert finished == [2]
    assert not list((tmp_path / "dl").rglob("*.mkv"))
    assert not (tmp_path / "dl-stage").exists()


def test_staged_status_reads_rclone_progress():
    from bot.helper.mirror_leech_utils.status_utils.staged_qbit_status import (
        StagedQbitStatus,
    )

    coordinator = SimpleNamespace(
        phase="Uploading batch",
        completed_bytes=0,
        total_bytes=4 * GB,
        current_batch=[StagedFile(0, "a", 2 * GB)],
        active_uploader=SimpleNamespace(percentage="50%", speed="1 MiB/s"),
    )
    assert StagedQbitStatus(SimpleNamespace(), coordinator).progress() == "25.0%"


def test_staged_startup_failure_is_reported_and_torrent_file_removed(
    tmp_path, monkeypatch
):
    from bot.helper.mirror_leech_utils.download_utils import staged_qbit_download as sq

    torrent = tmp_path / "a.torrent"
    torrent.write_bytes(b"x")
    errors = []

    async def fail(*_):
        raise RuntimeError("qBittorrent is down")

    async def discard(_tag):
        return None

    async def on_download_error(error):
        errors.append(error)

    monkeypatch.setattr(sq, "_run_staged", fail)
    monkeypatch.setattr(sq, "_discard_torrents", discard)
    listener = SimpleNamespace(
        mid=1,
        link=str(torrent),
        is_cancelled=False,
        on_download_error=on_download_error,
    )
    run(sq.add_staged_qb_torrent(listener, str(tmp_path)))
    assert errors == ["Unable to start staged torrent: qBittorrent is down"]
    assert not torrent.exists()


def test_staged_drive_batches_reuse_one_subfolder(monkeypatch):
    from bot.helper.mirror_leech_utils.gdrive_utils.upload import GoogleDriveUpload
    from bot.modules.staged_torrent import _StagedDriveUpload

    created = []

    def create_directory(_self, name, dest):
        created.append((dest, name))
        return f"id{len(created)}"

    monkeypatch.setattr(GoogleDriveUpload, "create_directory", create_directory)
    listener = SimpleNamespace(staged_drive_dirs={})
    folders = set()
    for _ in range(2):
        drive = object.__new__(_StagedDriveUpload)
        drive.listener = listener
        folders.add(drive.create_directory("S01", "root"))
    assert folders == {"id1"}
    assert created == [("root", "S01")]


def test_staged_batch_uses_smart_autorename_result(tmp_path, monkeypatch):
    from bot.modules import staged_torrent as st

    source = tmp_path / "a.mkv"
    source.write_bytes(b"x")

    async def media_id(*_):
        return None

    async def renamed(_listener, path, *_):
        return path.replace("a.mkv", "Movie.mkv")

    monkeypatch.setattr(st, "resolve_listener_media_id", media_id)
    monkeypatch.setattr(st, "apply_listener_smart_autorename", renamed)
    task = object.__new__(st.StagedMirror)
    task.custom_name = ""
    task.name_swap = ""
    task.is_leech = task.smart_autorename = True
    task.user_dict = {}
    assert run(task._rename_batch(str(source))).endswith("Movie.mkv")
    assert task.name == "Movie.mkv"


# ── AllDebrid ──────────────────────────────────────────────────────────────


def test_alldebrid_key_falls_back_to_debrid_link_ad_prefix(monkeypatch):
    monkeypatch.setattr(Config, "ALLDEBRID_API_KEY", "", raising=False)
    monkeypatch.setattr(Config, "DEBRID_LINK_API", "ad: shared ")
    assert ad._ensure_api_key() == "shared"
    monkeypatch.setattr(Config, "ALLDEBRID_API_KEY", "own", raising=False)
    assert ad._ensure_api_key() == "own"
    monkeypatch.setattr(Config, "ALLDEBRID_API_KEY", "", raising=False)
    monkeypatch.setattr(Config, "DEBRID_LINK_API", "rd:other")
    with pytest.raises(DirectDownloadLinkException, match="not configured"):
        ad._ensure_api_key()


def test_alldebrid_file_tree_paths_are_folders_for_the_direct_listener():
    tree = [
        {"n": "Show", "e": [{"n": "S01", "e": [{"n": "ep1.mkv", "s": 5, "l": "L1"}]}]},
        {"n": "readme.txt", "s": "2", "l": "L2"},
        "junk",
    ]
    assert ad._flatten_files(tree) == [
        {"filename": "ep1.mkv", "path": "Show/S01", "size": 5, "link": "L1"},
        {"filename": "readme.txt", "path": "", "size": 2, "link": "L2"},
    ]


def test_alldebrid_magnet_canonicalisation_and_errors():
    magnet = "magnet:?xt=urn:btih:ABCDEF&dn=My%20Show&tr=udp://x"
    assert ad._extract_infohash(magnet) == "abcdef"
    assert ad._canonicalize_magnet(magnet) == "magnet:?xt=urn:btih:abcdef&dn=My%20Show"
    assert ad._canonicalize_magnet("not a magnet") == "not a magnet"
    assert ad._api_error_message({"code": "LINK_DOWN"}, "u") == (
        "AllDebrid: the file is no longer available (LINK_DOWN) for u"
    )


def _patch_magnet_api(monkeypatch, statuses, files=None):
    calls = {"deleted": [], "status": 0}

    async def get_magnet_status(magnet_id):
        status = statuses[min(calls["status"], len(statuses) - 1)]
        calls["status"] += 1
        return status

    async def get_magnet_files(magnet_id):
        return files or []

    async def unlock(link):
        return {"link": f"https://cdn/{link}"}

    async def delete_magnet(magnet_id):
        calls["deleted"].append(magnet_id)
        return True

    async def no_sleep(_):
        return None

    monkeypatch.setattr(ad, "get_magnet_status", get_magnet_status)
    monkeypatch.setattr(ad, "get_magnet_files", get_magnet_files)
    monkeypatch.setattr(ad, "_unlock_alldebrid_link", unlock)
    monkeypatch.setattr(ad, "delete_magnet", delete_magnet)
    monkeypatch.setattr(ad, "sleep", no_sleep)
    return calls


def test_alldebrid_magnet_resolves_to_direct_download_contents(monkeypatch):
    files = [
        {"filename": "a.mkv", "path": "Show", "size": 10, "link": "f1"},
        {"filename": "b.mkv", "path": "Show", "size": 20, "link": ""},
    ]
    calls = _patch_magnet_api(
        monkeypatch, [{"statusCode": 1}, {"statusCode": 4}], files=files
    )
    result = run(ad._wait_and_resolve(7, "Show", 99, no_seed_timeout=0))
    assert result == {
        "magnet_id": 7,
        "title": "Show",
        "total_size": 10,
        "contents": [
            {
                "filename": "a.mkv",
                "path": "Show",
                "url": "https://cdn/f1",
                "size": 10,
                "headers": {},
            }
        ],
    }
    assert calls["deleted"] == []


def test_alldebrid_dead_magnet_is_reported_and_removed(monkeypatch):
    calls = _patch_magnet_api(monkeypatch, [{"statusCode": 15}])
    with pytest.raises(DirectDownloadLinkException, match="dead"):
        run(ad._wait_and_resolve(9, "x", 0, no_seed_timeout=0))
    assert calls["deleted"] == [9]


def test_alldebrid_cancel_stops_polling_and_removes_magnet(monkeypatch):
    calls = _patch_magnet_api(monkeypatch, [{"statusCode": 1}])
    with pytest.raises(DirectDownloadLinkException, match="cancelled"):
        run(ad._wait_and_resolve(3, "x", 0, is_cancelled=lambda: True))
    assert calls["deleted"] == [3]


class _FakeSession:
    """Replays AllDebrid answers and records every request."""

    answers = []
    requests = []

    def __init__(self, headers=None):
        self.headers = headers

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def request(self, method, url, **kwargs):
        self.requests.append((url, self.headers, kwargs))
        answer = self.answers.pop(0)
        return SimpleNamespace(status_code=200, json=lambda: answer)


def _fake_alldebrid(monkeypatch, *answers):
    async def no_sleep(_):
        return None

    monkeypatch.setattr(Config, "ALLDEBRID_API_KEY", "sekret", raising=False)
    monkeypatch.setattr(_FakeSession, "answers", list(answers))
    monkeypatch.setattr(_FakeSession, "requests", [])
    monkeypatch.setattr(ad, "AsyncSession", _FakeSession)
    monkeypatch.setattr(ad, "sleep", no_sleep)
    return _FakeSession.requests


def test_alldebrid_delete_uses_id_and_key_stays_out_of_the_url(monkeypatch):
    requests = _fake_alldebrid(monkeypatch, {"status": "success", "data": {}})
    assert run(ad.delete_magnet(5)) is True
    url, headers, kwargs = requests[0]
    assert kwargs["data"] == [("id", "5")]
    assert headers["Authorization"] == "Bearer sekret"
    assert "sekret" not in url and "sekret" not in str(kwargs)


def test_alldebrid_waits_for_delayed_links(monkeypatch):
    _fake_alldebrid(
        monkeypatch,
        {"status": "success", "data": {"link": "", "delayed": 9}},
        {"status": "success", "data": {"status": 1}},
        {"status": "success", "data": {"status": 2, "link": "https://cdn/x"}},
    )
    assert run(ad.alldebrid_resolve("https://host/x")) == "https://cdn/x"


def test_alldebrid_picks_the_largest_stream_when_there_is_no_link(monkeypatch):
    streams = [{"id": "s", "filesize": 1}, {"id": "b", "filesize": 2}]
    requests = _fake_alldebrid(
        monkeypatch,
        {"status": "success", "data": {"id": "u", "link": "", "streams": streams}},
        {"status": "success", "data": {"link": "https://cdn/b"}},
    )
    assert run(ad.alldebrid_resolve("https://host/x")) == "https://cdn/b"
    assert ("stream", "b") in requests[1][2]["data"]


def test_alldebrid_survives_one_failed_status_request(monkeypatch):
    files = [{"filename": "a", "path": "", "size": 1, "link": "f"}]
    calls = _patch_magnet_api(monkeypatch, [{"statusCode": 4}], files=files)
    working = ad.get_magnet_status
    failures = [1]

    async def flaky(magnet_id):
        if failures:
            failures.pop()
            raise DirectDownloadLinkException("ERROR: AllDebrid network error: x")
        return await working(magnet_id)

    monkeypatch.setattr(ad, "get_magnet_status", flaky)
    assert run(ad._wait_and_resolve(1, "x", 0, no_seed_timeout=0))["contents"]
    assert calls["deleted"] == []


def test_alldebrid_status_shows_progress_and_can_be_cancelled():
    from bot.helper.mirror_leech_utils.status_utils.alldebrid_status import (
        AllDebridStatus,
    )

    errors = []

    async def on_download_error(error):
        errors.append(error)

    listener = SimpleNamespace(
        name="", is_cancelled=False, on_download_error=on_download_error
    )
    status = AllDebridStatus(listener, "abcdefghij")
    info = {"phase": "torrent", "filename": "Show", "size": 4 * GB, "downloaded": GB}
    run(status.update_info(info))
    assert (status.name(), status.progress(), status.gid()) == (
        "Show",
        "25.0%",
        "abcdefghij",
    )
    run(status.cancel_task())
    assert listener.is_cancelled and errors == ["Cancelled by user!"]


# ── Seedr ──────────────────────────────────────────────────────────────────


def test_seedr_folder_matching_and_progress_scales():
    from bot.helper.mirror_leech_utils.download_utils.seedr_download import (
        _match_folder,
        _torrent_progress,
    )

    folders = [{"id": 1, "name": "Old"}, {"id": 2, "name": "New"}]
    assert _match_folder(folders, {"New"}, {1}, False)["id"] == 2
    assert _match_folder(folders, set(), {1}, True)["id"] == 2
    assert _match_folder(folders, set(), {1}, False) is None
    assert _torrent_progress({"progress": 0.5}) == 50.0
    assert _torrent_progress({"progress": 40}) == 40.0
    assert _torrent_progress({"progress": 0, "size": 100, "downloaded": 75}) == 75.0


@pytest.mark.parametrize(
    ("response", "message"),
    [
        ({"result": "queue_full_added_to_wishlist"}, "queue is full"),
        ({"error": "invalid magnet"}, "Invalid magnet"),
        ({"result": False, "code": 500}, "add torrent failed"),
    ],
)
def test_seedr_add_torrent_maps_api_errors(monkeypatch, response, message):
    from bot.core.seedr_client import SeedrClient

    client = SeedrClient("e", "p")

    async def fake_api(func, payload):
        return response

    monkeypatch.setattr(client, "_api", fake_api)
    with pytest.raises(ValueError, match=message):
        run(client.add_torrent("magnet:?xt=urn:btih:abc"))


def test_seedr_add_torrent_returns_id_on_success(monkeypatch):
    from bot.core.seedr_client import SeedrClient

    client = SeedrClient("e", "p")

    async def fake_api(func, payload):
        assert func == "add_torrent"
        return {"result": True, "user_torrent_id": 12, "title": "T"}

    monkeypatch.setattr(client, "_api", fake_api)
    assert run(client.add_torrent("magnet:?xt=urn:btih:abc"))["user_torrent_id"] == 12


def test_seedr_credentials_are_never_mixed_between_accounts(monkeypatch):
    from bot.core import seedr_client as sc

    monkeypatch.setattr(Config, "SEEDR_EMAIL", "owner", raising=False)
    monkeypatch.setattr(Config, "SEEDR_PASSWORD", "owner-pw", raising=False)
    users = {1: {"SEEDR_EMAIL": "me"}, 2: {"SEEDR_EMAIL": "me", "SEEDR_PASSWORD": "pw"}}
    monkeypatch.setattr(sc, "user_data", users)
    assert sc.seedr_creds(1) == ("owner", "owner-pw")
    assert sc.seedr_creds(2) == ("me", "pw")


def test_seedr_delete_reports_a_failure(monkeypatch):
    from bot.core.seedr_client import SeedrClient

    client = SeedrClient("e", "p")

    async def fake_api(_func, _payload):
        return {"result": False}

    monkeypatch.setattr(client, "_api", fake_api)
    with pytest.raises(ValueError, match="delete failed"):
        run(client.delete("folder", "3"))


def _fake_seedr(monkeypatch, module, **methods):
    class Client:
        def __init__(self, *_):
            pass

        async def login(self):
            return None

        async def add_torrent(self, _link):
            return {"torrent_id": 7, "title": "T"}

        async def list_contents(self, _folder="0"):
            return {}

        async def delete(self, *_):
            return {}

    for name, method in methods.items():
        setattr(Client, name, method)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(module, "SeedrClient", Client)
    monkeypatch.setattr(module, "sleep", no_sleep)
    return Client


def test_seedr_cancel_while_listing_files_does_not_start_a_download(monkeypatch):
    from bot.helper.mirror_leech_utils.download_utils import seedr_download as sd

    deleted = []
    added = []

    async def add_torrent(_self, _link):
        added.append(1)
        return {"torrent_id": 7, "title": "T"}

    async def list_contents(_self, folder="0"):
        if folder != "0":
            return {"files": [{"name": "a"}]}
        return {"folders": [{"id": 5, "name": "T"}]} if added else {}

    async def delete(_self, kind, item):
        deleted.append((kind, item))

    async def build(*_):
        listener.is_cancelled = True
        return [{"filename": "a", "size": 1}], 1

    async def nothing(*_, **__):
        return None

    async def allowed(*_):
        return False, ""

    async def unexpected(*_, **__):
        raise AssertionError("a cancelled task went on")

    _fake_seedr(
        monkeypatch,
        sd,
        add_torrent=add_torrent,
        list_contents=list_contents,
        delete=delete,
    )
    monkeypatch.setattr(sd, "_build_contents", build)
    monkeypatch.setattr(sd, "check_blacklisted_keywords", allowed)
    monkeypatch.setattr(sd, "send_status_message", nothing)
    monkeypatch.setattr(sd, "stop_duplicate_check", unexpected)
    monkeypatch.setattr(sd, "check_running_tasks", unexpected)
    monkeypatch.setattr(sd, "task_dict", {})
    monkeypatch.setattr(sd, "task_dict_lock", asyncio.Lock())
    listener = SimpleNamespace(
        link=MAGNET,
        name="",
        user_id=1,
        mid=1,
        multi=0,
        message=None,
        is_cancelled=False,
        on_download_start=nothing,
        on_download_error=unexpected,
    )
    run(sd.add_seedr_download(listener, "x"))
    assert deleted == [("folder", 5)]


def _run_seedrlink(monkeypatch, **methods):
    from bot.modules import seedr

    _fake_seedr(monkeypatch, seedr, **methods)
    edits = []

    async def guard(*_):
        return True

    async def send(*_):
        return "msg"

    async def edit(_msg, text, *_):
        edits.append(text)

    monkeypatch.setattr(seedr, "seedr_guard", guard)
    monkeypatch.setattr(seedr, "send_message", send)
    monkeypatch.setattr(seedr, "edit_message", edit)
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=1, mention="me"),
        text=f"/seedrlink {MAGNET}",
        reply_to_message=None,
        document=None,
        date=SimpleNamespace(timestamp=lambda: 0),
    )
    run(seedr.seedr_link.__wrapped__(None, message))
    return edits


def test_seedrlink_gives_up_when_the_torrent_vanishes(monkeypatch):
    edits = _run_seedrlink(monkeypatch)
    assert "not found" in edits[-1]


def test_seedrlink_cancel_stops_the_loop(monkeypatch):
    from bot.modules import seedr

    async def list_contents(_self, _folder="0"):
        # The Cancel button is pressed while the first poll runs.
        seedr._cancelled_links.add("7")
        return {"torrents": []}

    assert _run_seedrlink(monkeypatch, list_contents=list_contents) == []
    assert not seedr._cancelled_links


def test_seedr_clean_menu_lists_every_item(monkeypatch):
    from bot.modules import seedr

    async def list_contents(_self, _folder="0"):
        items = [{"id": i, "name": "n" * 200, "size": 1} for i in range(150)]
        return {"torrents": items, "folders": items}

    async def details(*_):
        return "e", "p", False

    _fake_seedr(monkeypatch, seedr, list_contents=list_contents)
    monkeypatch.setattr(seedr, "_get_seedr_clean_details", details)
    text, markup = run(seedr.get_seedr_clean_menu(1, None))
    assert text.count("n" * 200) == 300 and "300. " in text
    assert sum(len(row) for row in markup.inline_keyboard) <= 100


def test_torrent_file_converts_to_magnet_with_trackers():
    from bot.helper.ext_utils.links_utils import get_magnet_from_torrent

    info = b"d6:lengthi5e4:name4:test12:piece lengthi16e6:pieces0:e"
    data = (
        b"d8:announce11:udp://t/ann13:announce-listll11:udp://t/ann"
        b"el9:udp://t2eee4:info" + info + b"e"
    )
    magnet = get_magnet_from_torrent(data)
    assert magnet.startswith(
        f"magnet:?xt=urn:btih:{hashlib.sha1(info, usedforsecurity=False).hexdigest()}&dn=test"
    )
    assert magnet.count("&tr=") == 2
    with pytest.raises(ValueError):
        get_magnet_from_torrent(b"not bencode")


def _start_leech(monkeypatch, flags, **patches):
    """Run a real /qbleech start with everything outside the routing stubbed."""
    from bot.modules import mirror_leech as ml

    errors = []

    async def nothing(*_, **__):
        return None

    async def no_check(*_):
        return None, None

    async def yes(*_):
        return True

    async def on_download_error(error, *_, **__):
        errors.append(error)

    user = SimpleNamespace(id=1, mention="me", username="me", title="")
    chat = SimpleNamespace(id=1, type=ChatType.PRIVATE)
    message = SimpleNamespace(
        id=5,
        text=f"/qbleech {flags}",
        from_user=user,
        sender_chat=None,
        chat=chat,
        link="",
        reply_to_message=None,
        reply_to_message_id=None,
    )
    monkeypatch.setattr(ml, "pre_task_check", no_check)
    for name in ("delete_links", "send_message", "send_status_message"):
        monkeypatch.setattr(ml, name, nothing, raising=False)
    for name in ("task_dict", "task_dict_lock"):
        monkeypatch.setattr(ml, name, {} if name == "task_dict" else asyncio.Lock(), raising=False)
    task = ml.Mirror(None, message, is_qbit=True, is_leech=True)
    for name in (
        "before_start",
        "get_tag",
        "send_processing",
        "prepare_merge_plan",
        "remove_processing",
        "run_multi",
    ):
        monkeypatch.setattr(task, name, nothing)
    monkeypatch.setattr(task, "_set_mode_engine", lambda: None)
    monkeypatch.setattr(task, "resolve_merge_encode_profile", yes)
    monkeypatch.setattr(task, "on_download_error", on_download_error)
    for name, patch in patches.items():
        monkeypatch.setattr(ml, name, patch, raising=False)
    run(task.new_event())
    return task, errors


def test_seedr_flag_is_used_by_qbleech(monkeypatch):
    from bot.modules import seedr

    started = []

    async def guard(*_):
        return True

    async def add_seedr(listener, _path):
        started.append(listener.link)

    monkeypatch.setattr(seedr, "seedr_guard", guard)
    _start_leech(monkeypatch, f"{MAGNET} -seedr", add_seedr_download=add_seedr)
    assert started == [MAGNET]


def test_alldebrid_torrent_url_becomes_a_magnet_and_failure_ends_the_task(monkeypatch):
    seen = []

    async def to_magnet(_url):
        return MAGNET

    async def resolve(link, **_):
        seen.append(link)
        raise DirectDownloadLinkException("ERROR: dead")

    _, errors = _start_leech(
        monkeypatch,
        "https://host.example/a.torrent -ad",
        get_magnet_from_url=to_magnet,
        alldebrid_resolve_magnet=resolve,
    )
    assert seen == [MAGNET]
    assert errors == ["ERROR: dead"]


# ── wiring ─────────────────────────────────────────────────────────────────


def test_new_flags_are_switches_and_commands_are_registered():
    from bot.helper.ext_utils.bot_utils import arg_parser
    from bot.helper.ext_utils.help_messages import MIRROR_HELP_DICT, get_bot_commands
    from bot.helper.telegram_helper.bot_commands import BotCommands

    args = {"-ad": False, "-seedr": False, "-n": "", "link": ""}
    arg_parser(["magnet:?xt=urn:btih:abc", "-ad", "-seedr", "-n", "x"], args)
    assert args["-ad"] is True and args["-seedr"] is True and args["-n"] == "x"
    assert args["link"] == "magnet:?xt=urn:btih:abc"

    described = get_bot_commands()
    for key in ("QbStreamMirror", "QbStreamLeech", "SeedrLink", "SeedrClean"):
        assert getattr(BotCommands, f"{key}Command")
        assert key in described
    assert "AllDebrid" in MIRROR_HELP_DICT and "Seedr" in MIRROR_HELP_DICT


def test_new_config_defaults():
    from bot.core.config_manager import DEFAULT_CONFIG

    assert DEFAULT_CONFIG["STAGED_TORRENT_STORAGE_PERCENT"] == 50
    assert DEFAULT_CONFIG["ALLDEBRID_NO_SEED_TIMEOUT"] == 180
    assert DEFAULT_CONFIG["SEEDR_LIMIT"] == 0
    assert DEFAULT_CONFIG["DISABLE_SEEDR"] is False
