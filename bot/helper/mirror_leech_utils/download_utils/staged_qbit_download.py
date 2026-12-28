from asyncio import Event, create_task, gather, sleep
from contextlib import suppress
from shutil import disk_usage
from time import time

from aiofiles import open as aiopen
from aiofiles.os import makedirs, remove, replace
from aiofiles.os import path as aiopath
from aioqbt.api import AddFormBuilder, StopCondition

from .... import (
    DOWNLOAD_DIR,
    LOGGER,
    intervals,
    non_queued_up,
    queue_dict_lock,
    task_dict,
    task_dict_lock,
)
from ....core.config_manager import Config
from ....core.torrent_manager import TorrentManager
from ...ext_utils.bot_utils import bt_selection_buttons, sync_to_async
from ...ext_utils.db_handler import database
from ...ext_utils.files_utils import clean_download
from ...ext_utils.status_utils import get_readable_file_size
from ...ext_utils.task_manager import (
    check_blacklisted_keywords,
    check_running_tasks,
    limit_checker,
    start_from_queued,
    stop_duplicate_check,
)
from ...telegram_helper.message_utils import send_message, send_status_message
from ..qbit_compat import PAUSED_STATES, is_metadata_state
from ..status_utils.qbit_status import QbittorrentStatus
from ..status_utils.staged_qbit_status import StagedQbitStatus
from .qbit_download import _cleanup_tasks, _discard_torrents
from .staged_qbit_planner import StagedFile, plan_batch, preflight_error, usable_space

FILE_PRIORITY_SKIP = 0
FILE_PRIORITY_NORMAL = 1


class _LimitExceeded(ValueError):
    pass


async def get_qbit():
    await TorrentManager.ensure_qbit()
    if TorrentManager.qbittorrent is None:
        raise RuntimeError("qBittorrent client is unavailable.")
    return TorrentManager.qbittorrent


def staged_progress_enabled():
    return bool(
        Config.DATABASE_URL
        and (Config.INCOMPLETE_TASK_NOTIFIER or Config.INC_TASK_RESUME)
    )


def staged_progress_key(listener):
    # Resumed tasks are re-sent as a new message, so the message link cannot be
    # the key. Commands replying to a .torrent all share one text: add the hash.
    return (
        f"{listener.message.chat.id}:{listener.user_id}:"
        f"{listener.staged_hash}:{listener.message.text or ''}"
    )


async def _torrent_form(qbt, listener, path):
    form = AddFormBuilder.with_client(qbt)
    if await aiopath.exists(listener.link):
        async with aiopen(listener.link, "rb") as torrent_file:
            form = form.include_file(await torrent_file.read())
    else:
        form = form.include_url(listener.link)
    # Stop at metadata, so nothing outside the first batch is ever downloaded.
    return (
        form.savepath(path)
        .tags([f"{listener.mid}"])
        .stop_condition(StopCondition.METADATA_RECEIVED)
    )


class StagedQbitCoordinator:
    def __init__(self, listener, torrent_hash: str, content_root: str):
        self.listener = listener
        self.hash = torrent_hash
        self.content_root = content_root
        self.files: list[StagedFile] = []
        self._file_ids: list[int] = []
        self.pending: list[StagedFile] = []
        self.current_batch: list[StagedFile] = []
        self.completed_bytes = 0
        self.completed_files = 0
        self.total_bytes = 0
        self.phase = "Preparing"
        self.speed = 0
        self.num_seeds = 0
        self.num_leechs = 0
        self.current_bytes = 0
        self.cancelled = False
        self._queue_event = None
        self.active_uploader = None
        self.stage_dir = f"{self.listener.dir}-stage"

    async def _qbit(self):
        return await get_qbit()

    def _raise_if_cancelled(self):
        if self.cancelled or self.listener.is_cancelled:
            raise RuntimeError("Staged torrent was cancelled.")

    async def _ensure_torrent_added(self):
        qbt = await self._qbit()
        if await qbt.torrents.info(hashes=[self.hash]):
            return
        self._raise_if_cancelled()
        LOGGER.info(f"Re-adding missing torrent {self.hash} to qBittorrent...")
        form = await _torrent_form(qbt, self.listener, self.content_root)
        await qbt.torrents.add(form.build())

    async def cancel(self):
        self.cancelled = True
        if self._queue_event is not None:
            self._queue_event.set()
        # Cancel the uploader before flagging the listener: uploaders return
        # early without reporting back when the listener is already cancelled.
        if self.active_uploader is not None and hasattr(
            self.active_uploader, "cancel_task"
        ):
            with suppress(Exception):
                await self.active_uploader.cancel_task()
        self.listener.is_cancelled = True
        if event := getattr(self.listener, "_staged_upload_event", None):
            event.set()
        with suppress(Exception):
            qbt = await self._qbit()
            await qbt.torrents.stop([self.hash])
            await qbt.torrents.delete([self.hash], True)
            await qbt.torrents.delete_tags([f"{self.listener.mid}"])

    async def _free(self):
        return (await sync_to_async(disk_usage, DOWNLOAD_DIR)).free

    async def _budget(self):
        reserved = (Config.STORAGE_LIMIT or 0) * 1024**3
        return usable_space(
            int(await self._free() - reserved), Config.STAGED_TORRENT_STORAGE_PERCENT
        )

    async def _wait_for_slot(self, state):
        queued, event = await check_running_tasks(self.listener, state)
        if state == "up":
            await start_from_queued()
        if queued:
            self.phase = (
                "Queued for upload" if state == "up" else "Queued for next batch"
            )
            self._queue_event = event
            if not self.cancelled:
                await event.wait()
            self._queue_event = None
        self._raise_if_cancelled()

    async def _restore_progress(self, selected):
        if not staged_progress_enabled():
            return selected
        saved = await database.get_staged_task_progress(
            staged_progress_key(self.listener)
        )
        if not saved:
            return selected
        completed_indices = set(saved.get("staged_completed_indices", []))
        completed = [f for f in selected if f.index in completed_indices]
        if saved_root := saved.get("staged_drive_root"):
            self.listener.staged_drive_root = saved_root
        if saved_links := saved.get("staged_links"):
            self.listener.staged_links.update(saved_links)
        if saved_results := saved.get("staged_results"):
            self.listener.staged_results = saved_results
        self.listener.staged_drive_dirs = {
            (parent, name): folder
            for parent, name, folder in saved.get("staged_drive_dirs", [])
        }
        self.completed_bytes = sum(f.size for f in completed)
        self.completed_files = len(completed)
        if completed:
            LOGGER.info(
                f"Resuming staged torrent {self.hash}: "
                f"{len(completed)} file(s) already uploaded"
            )
            selected = [f for f in selected if f.index not in completed_indices]
        return selected

    async def load_manifest(self):
        qbt = await self._qbit()
        raw_files = []
        for _ in range(15):
            self._raise_if_cancelled()
            with suppress(Exception):
                raw_files = await qbt.torrents.files(self.hash)
                if raw_files:
                    break
            await sleep(1)
        if not raw_files:
            raise RuntimeError("Could not retrieve file list from qBittorrent.")
        self._file_ids = [f.index for f in raw_files]
        excluded = tuple(self.listener.excluded_extensions)
        # Telegram rejects empty files.
        selected = [
            StagedFile(f.index, f.name, f.size)
            for f in raw_files
            if f.priority != 0
            and not f.name.strip().lower().endswith(excluded)
            and (f.size or not self.listener.is_leech)
        ]
        self.pending = await self._restore_progress(selected)
        budget = await self._budget()
        max_upload_size = self.listener.max_split_size if self.listener.is_leech else 0
        # Files uploaded before a restart need no space any more.
        error = ""
        if self.pending or not selected:
            error = preflight_error(self.pending, budget, max_upload_size)
        if error:
            if "safe free storage" in error:
                largest = max(self.pending, key=lambda item: item.size)
                error = (
                    f"File '{largest.name}' ({get_readable_file_size(largest.size)}) "
                    f"is larger than safe free storage ({get_readable_file_size(budget)})."
                )
            elif "upload destination" in error:
                error += " Staged mode cannot split files because splitting needs extra storage."
            raise ValueError(error)
        self.files = selected
        self.total_bytes = sum(item.size for item in selected)
        self.listener.size = self.total_bytes
        if limit_message := await limit_checker(self.listener):
            raise _LimitExceeded(limit_message)

    async def _set_batch_priorities(self, batch: list[StagedFile]):
        qbt = await self._qbit()
        ids = [item.index for item in batch]
        # Batch first: a torrent that wants no file at all counts as finished.
        await qbt.torrents.file_prio(self.hash, ids, FILE_PRIORITY_NORMAL)
        if others := [index for index in self._file_ids if index not in ids]:
            await qbt.torrents.file_prio(self.hash, others, FILE_PRIORITY_SKIP)

    async def _start_batch(self):
        await self._set_batch_priorities(self.current_batch)
        qbt = await self._qbit()
        await qbt.torrents.start([self.hash])

    async def _wait_for_batch(self):
        ids = [item.index for item in self.current_batch]
        stalled_since = time()
        while True:
            self._raise_if_cancelled()
            if intervals["stopAll"]:
                # A restart empties qBittorrent; do not re-add or fail the task.
                await sleep(3)
                continue
            state = ""
            try:
                await self._ensure_torrent_added()
                qbt = await self._qbit()
                files = await qbt.torrents.files(self.hash, ids)
                tor = (await qbt.torrents.info(hashes=[self.hash]))[0]
                self.speed = tor.dlspeed
                self.num_seeds = tor.num_seeds
                self.num_leechs = tor.num_leechs
                self.current_bytes = sum(
                    int(item.size * item.progress) for item in files
                )
                if files and all(item.progress >= 1 for item in files):
                    return
                state = tor.state
                if state in PAUSED_STATES:
                    await self._start_batch()
                elif state == "missingFiles":
                    await qbt.torrents.recheck([self.hash])
            except Exception as e:
                LOGGER.warning(f"Staged batch poll error: {e}")
            if state == "error":
                raise RuntimeError("No enough space for this torrent on device")
            if state != "stalledDL":
                stalled_since = time()
            elif (
                Config.TORRENT_TIMEOUT
                and time() - stalled_since >= Config.TORRENT_TIMEOUT
            ):
                raise RuntimeError("Dead Torrent!")
            await sleep(3)

    async def _make_stage_tree(self):
        await clean_download(self.stage_dir)
        for item in self.current_batch:
            source = f"{self.content_root}/{item.name}"
            target = f"{self.stage_dir}/{item.name}"
            await makedirs(target.rsplit("/", 1)[0], exist_ok=True)
            if not item.size:
                # qBittorrent may never have created an empty file.
                async with aiopen(target, "wb"):
                    continue
            await replace(source, target)
        roots = {item.name.split("/", 1)[0] for item in self.files}
        return f"{self.stage_dir}/{roots.pop()}" if len(roots) == 1 else self.stage_dir

    async def _delete_batch(self):
        failures = []
        for item in self.current_batch:
            path = f"{self.content_root}/{item.name}"
            if await aiopath.exists(path):
                try:
                    await remove(path)
                except Exception as error:
                    failures.append(f"{item.name}: {error}")
        await clean_download(self.stage_dir)
        if failures:
            raise RuntimeError(
                "Could not delete uploaded files: " + "; ".join(failures)
            )

    async def _save_progress(self):
        if not staged_progress_enabled():
            return
        all_completed = {f.index for f in self.files if f not in self.pending}
        try:
            await database.update_staged_task_progress(
                staged_progress_key(self.listener),
                completed_indices=all_completed,
                staged_drive_root=self.listener.staged_drive_root,
                staged_drive_dirs=self.listener.staged_drive_dirs,
                staged_links=self.listener.staged_links,
                staged_results=self.listener.staged_results,
            )
        except Exception as error:
            LOGGER.error(f"Could not save staged torrent progress: {error}")

    async def run(self):
        try:
            await self.load_manifest()
            async with task_dict_lock:
                task_dict[self.listener.mid] = StagedQbitStatus(self.listener, self)
            if self.listener.multi <= 1:
                await send_status_message(self.listener.message)
            while self.pending:
                self._raise_if_cancelled()
                self.current_batch = plan_batch(self.pending, await self._budget())
                if not self.current_batch:
                    raise RuntimeError(
                        "Available storage dropped below the size of every pending file."
                    )
                self.phase = "Downloading batch"
                self.current_bytes = 0
                await self._start_batch()
                await self._wait_for_batch()
                qbt = await self._qbit()
                await qbt.torrents.stop([self.hash])
                await self._wait_for_slot("up")
                self.phase = "Uploading batch"
                stage_root = await self._make_stage_tree()
                await self.listener.upload_staged_batch(stage_root, self)
                self._raise_if_cancelled()
                if self.listener.staged_upload_error:
                    raise RuntimeError(self.listener.staged_upload_error)
                await self._delete_batch()
                batch_bytes = sum(item.size for item in self.current_batch)
                self.completed_bytes += batch_bytes
                self.completed_files += len(self.current_batch)
                self.active_uploader = None
                batch_ids = {item.index for item in self.current_batch}
                self.pending = [
                    item for item in self.pending if item.index not in batch_ids
                ]
                self.current_batch = []
                await self._save_progress()
                async with queue_dict_lock:
                    non_queued_up.discard(self.listener.mid)
                await start_from_queued()
                if self.pending:
                    await self._wait_for_slot("dl")
            self._raise_if_cancelled()
            self.phase = "Finalizing"
            with suppress(Exception):
                qbt = await self._qbit()
                await qbt.torrents.delete([self.hash], True)
                await qbt.torrents.delete_tags([f"{self.listener.mid}"])
            await self.listener.staged_complete()
        except Exception as error:
            LOGGER.error(f"Staged torrent failed: {error}")
            with suppress(Exception):
                qbt = await self._qbit()
                await gather(
                    qbt.torrents.stop([self.hash]),
                    qbt.torrents.delete([self.hash], True),
                    qbt.torrents.delete_tags([f"{self.listener.mid}"]),
                    return_exceptions=True,
                )
            await self.listener.staged_error(
                "Stopped by user!" if self.listener.is_cancelled else str(error),
                is_limit=isinstance(error, _LimitExceeded),
            )


async def add_staged_qb_torrent(listener, path):
    try:
        await _run_staged(listener, path)
    except Exception as error:
        LOGGER.error(f"Staged torrent could not start: {error}")
        await _discard_torrents(f"{listener.mid}")
        if not listener.is_cancelled:
            await listener.on_download_error(f"Unable to start staged torrent: {error}")
    finally:
        # Kept until now because a lost torrent is re-added from this file.
        if listener.link.endswith(".torrent") and await aiopath.isfile(listener.link):
            await remove(listener.link)


async def _run_staged(listener, path):
    if Config.DISABLE_TORRENTS:
        await listener.on_download_error("Torrents are disabled in the configuration.")
        return
    is_bl, bl_kw = await check_blacklisted_keywords(listener)
    if is_bl:
        await listener.on_download_error(
            f"Task cancelled! Name/Link contains blacklisted keyword: {bl_kw}"
        )
        return
    custom_name = listener.name
    tag = f"{listener.mid}"
    qbt = await get_qbit()
    form = await _torrent_form(qbt, listener, path)
    add_to_queue, event = await check_running_tasks(listener)
    try:
        await qbt.torrents.add(form.stopped(add_to_queue).build())
    except Exception as error:
        await listener.on_download_error(
            f"Already added torrent or unsupported link/file type! {error}"
        )
        return
    for _ in range(60):
        info = await (await get_qbit()).torrents.info(tag=tag)
        if info:
            break
        await sleep(1)
    else:
        task = create_task(_discard_torrents(tag, sweep=300))
        _cleanup_tasks.add(task)
        task.add_done_callback(_cleanup_tasks.discard)
        await listener.on_download_error(
            "qBittorrent did not register the torrent within 60 seconds."
        )
        return
    torrent = info[0]
    listener.name = custom_name or torrent.name
    listener.staged_hash = torrent.hash
    status = QbittorrentStatus(listener, queued=add_to_queue)
    async with task_dict_lock:
        task_dict[listener.mid] = status
    await listener.on_download_start()
    if listener.multi <= 1:
        await send_status_message(listener.message)
    if add_to_queue:
        await event.wait()
        if listener.is_cancelled:
            return
        status.queued = False
        await (await get_qbit()).torrents.start([torrent.hash])
    metadata_started = time()
    while True:
        qbt = await get_qbit()
        info = await qbt.torrents.info(hashes=[torrent.hash])
        if listener.is_cancelled:
            return
        if not info:
            raise RuntimeError("The torrent was removed from qBittorrent.")
        torrent = info[0]
        # A magnet that has just been started still reports a stopped state, so
        # the state alone does not prove that the metadata arrived.
        if torrent.total_size > 0 and not is_metadata_state(torrent.state):
            break
        if (
            Config.TORRENT_TIMEOUT
            and time() - metadata_started >= Config.TORRENT_TIMEOUT
        ):
            await _discard_torrents(tag)
            await listener.on_download_error("Torrent metadata timed out.")
            return
        await sleep(1)
    await qbt.torrents.stop([torrent.hash])
    listener.name = custom_name or torrent.name
    listener.size = torrent.total_size
    is_bl, bl_kw = await check_blacklisted_keywords(listener, torrent.name)
    if is_bl:
        msg, button = (
            f"Task cancelled! Name contains blacklisted keyword: {bl_kw}",
            None,
        )
    else:
        msg, button = await stop_duplicate_check(listener)
    if msg:
        await _discard_torrents(tag)
        await listener.on_download_error(msg, button)
        return
    if listener.select and Config.BASE_URL:
        listener.staged_selection_event = Event()
        await send_message(
            listener.message,
            "<b>Download Paused!</b>\n\n<i>Select your files &amp; press "
            "<b>Done Selecting</b> to start staged downloading.</i>",
            bt_selection_buttons(torrent.hash),
        )
        await listener.staged_selection_event.wait()
    if listener.is_cancelled:
        return
    coordinator = StagedQbitCoordinator(listener, torrent.hash, path)
    listener.staged_coordinator = coordinator
    await coordinator.run()
