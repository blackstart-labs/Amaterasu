from asyncio import Event, gather
from os import path as ospath
from pathlib import PurePosixPath

from aiofiles.os import path as aiopath
from aiofiles.os import rename
from tenacity import RetryError

from .. import LOGGER, intervals, non_queued_dl, queue_dict_lock
from ..core.config_manager import Config
from ..helper.ext_utils.bot_utils import SetInterval, sync_to_async
from ..helper.ext_utils.db_handler import database
from ..helper.ext_utils.files_utils import clean_download
from ..helper.ext_utils.links_utils import is_gdrive_id
from ..helper.ext_utils.smart_autorename import (
    apply_listener_smart_autorename,
    resolve_listener_media_id,
)
from ..helper.ext_utils.task_manager import start_from_queued
from ..helper.mirror_leech_utils.download_utils.staged_qbit_download import (
    staged_progress_enabled,
    staged_progress_key,
)
from ..helper.mirror_leech_utils.gdrive_utils.helper import (
    gdrive_auth_error_message,
    is_gdrive_auth_error,
)
from ..helper.mirror_leech_utils.gdrive_utils.upload import GoogleDriveUpload
from ..helper.mirror_leech_utils.rclone_utils.transfer import RcloneTransferHelper
from ..helper.mirror_leech_utils.upload_utils.telegram_uploader import TelegramUploader
from ..helper.telegram_helper.message_utils import update_status_message
from .mirror_leech import Mirror, _schedule_task_start


class _StagedDriveUpload(GoogleDriveUpload):
    def create_directory(self, directory_name, dest_id):
        # Drive allows equal names, so a folder split over batches must be reused.
        dirs = self.listener.staged_drive_dirs
        key = (dest_id, directory_name)
        if key not in dirs:
            dirs[key] = super().create_directory(directory_name, dest_id)
        return dirs[key]


class StagedMirror(Mirror):
    def __init__(self, client, message, is_leech=False, **kwargs):
        kwargs["is_qbit"] = True
        super().__init__(client, message, is_leech=is_leech, **kwargs)
        self.is_staged_qbit = True
        self.staged_coordinator = None
        self.staged_hash = ""
        self.staged_upload_error = ""
        self.staged_results = []
        self.staged_links = {}
        self.staged_drive_root = ""
        self.staged_drive_dirs = {}
        self.staged_corrupted = 0
        self._staged_upload_event = None

    async def on_upload_complete(
        self, link, files, folders, mime_type, rclone_path="", dir_id=""
    ):
        if self.staged_coordinator is None:
            return await super().on_upload_complete(
                link, files, folders, mime_type, rclone_path, dir_id
            )
        self.staged_results.append(
            (link, files, folders, mime_type, rclone_path, dir_id)
            if not self.is_leech
            else (None, len(files), folders, "", "", "")
        )
        if self.is_leech:
            self.staged_links.update(files)
            self.staged_corrupted += mime_type
        if dir_id and not self.staged_drive_root:
            self.staged_drive_root = dir_id
        if self._staged_upload_event:
            self._staged_upload_event.set()

    async def on_upload_error(self, error, *args, **kwargs):
        if self.staged_coordinator is None:
            return await super().on_upload_error(error, *args, **kwargs)
        self.staged_upload_error = str(error)
        if self._staged_upload_event:
            self._staged_upload_event.set()

    async def on_download_error(self, *args, **kwargs):
        # Release the startup coroutine when the task ends during file selection.
        if event := getattr(self, "staged_selection_event", None):
            event.set()
        await super().on_download_error(*args, **kwargs)

    def _upload_drive_batch(self, drive, stage_root):
        # user_setting() strips the token prefix (mtp:, sa:) that later batches need.
        up_dest = self.up_dest
        drive.user_setting()
        dest_id, self.up_dest = self.up_dest, up_dest
        try:
            drive.service = drive.authorize()
            if not self.staged_drive_root:
                self.staged_drive_root = drive.create_directory(
                    ospath.basename(self.name), dest_id
                )
                if Config.DRIVE_CATEGORY_SA and dest_id != Config.GDRIVE_ID:
                    try:
                        drive.add_permission_user(
                            self.staged_drive_root, Config.DRIVE_CATEGORY_SA
                        )
                    except Exception as error:
                        LOGGER.error(
                            f"Failed to add DRIVE_CATEGORY_SA permission: {error}"
                        )
            drive._upload_dir(stage_root, self.staged_drive_root)
        except Exception as error:
            if isinstance(error, RetryError):
                error = error.last_attempt.exception()
            if is_gdrive_auth_error(error):
                error = gdrive_auth_error_message(drive.token_path)
            raise RuntimeError(str(error)) from None

    async def _drive_batch(self, stage_root):
        drive = _StagedDriveUpload(self, stage_root)
        self.staged_coordinator.active_uploader = drive
        if self.is_file:
            await sync_to_async(drive.upload)
            return
        drive._updater = SetInterval(drive.update_interval, drive.progress)
        try:
            await sync_to_async(self._upload_drive_batch, drive, stage_root)
        finally:
            drive._updater.cancel()
        await self.on_upload_complete(
            drive.G_DRIVE_DIR_BASE_DOWNLOAD_URL.format(self.staged_drive_root),
            drive.total_files,
            drive.total_folders,
            "Folder",
            dir_id=self.staged_drive_root,
        )

    async def _rename_batch(self, stage_root):
        """Apply the renaming that on_download_complete does for other tasks."""
        self.is_file = await aiopath.isfile(stage_root)
        if self.is_file:
            folder, name = ospath.split(stage_root)
            if custom_name := ospath.basename(self.custom_name):
                ext = ospath.splitext(name)[1]
                name = custom_name.removesuffix(ext) + ext
                await rename(stage_root, f"{folder}/{name}")
                stage_root = f"{folder}/{name}"
        if self.name_swap:
            stage_root = await self.substitute(stage_root)
        elif self.is_leech and self.smart_autorename and not self.custom_name:
            await resolve_listener_media_id(self, stage_root)
            stage_root = await apply_listener_smart_autorename(
                self,
                stage_root,
                self.user_dict.get("LEECH_PREFIX") or Config.LEECH_PREFIX or "",
                self.user_dict.get("LEECH_SUFFIX") or Config.LEECH_SUFFIX or "",
            )
        if self.is_file:
            self.name = ospath.basename(stage_root)
        return stage_root

    async def upload_staged_batch(self, stage_root, coordinator):
        self.staged_upload_error = ""
        self._staged_upload_event = Event()
        stage_root = await self._rename_batch(stage_root)
        if self.is_leech:
            # The uploader walks a directory; a lone file would yield nothing.
            uploader = TelegramUploader(self, coordinator.stage_dir)
            upload = uploader.upload()
        elif is_gdrive_id(self.up_dest):
            uploader = None
            upload = self._drive_batch(stage_root)
        else:
            uploader = RcloneTransferHelper(self)
            upload = uploader.upload(stage_root)
        coordinator.active_uploader = uploader
        await gather(update_status_message(self.message.chat.id), upload)
        if not self._staged_upload_event.is_set():
            self.staged_upload_error = "The upload ended without a result."

    async def staged_complete(self):
        files = self.staged_coordinator.files
        self.size = self.staged_coordinator.total_bytes
        if self.is_leech:
            await super().on_upload_complete(
                None, self.staged_links, len(files), self.staged_corrupted
            )
        else:
            link, _, _, mime_type, rclone_path, dir_id = self.staged_results[0]
            folders = {
                parent
                for item in files
                for parent in PurePosixPath(item.name).parents
                if len(parent.parts) > 1
            }
            await super().on_upload_complete(
                link, len(files), len(folders), mime_type, rclone_path, dir_id
            )
        await self._finish_staged_cleanup()

    async def staged_error(self, error, is_limit=False):
        if uploaded := self.staged_coordinator.completed_files:
            error = f"{error} ({uploaded} file(s) were already uploaded)"
        await self.on_download_error(error, is_limit=is_limit)
        await self._finish_staged_cleanup()

    async def _finish_staged_cleanup(self):
        await clean_download(f"{self.dir}-stage")
        # A restart interrupts the task; its progress is needed to resume.
        if staged_progress_enabled() and not intervals["stopAll"]:
            await database.rm_staged_task_progress(staged_progress_key(self))
        async with queue_dict_lock:
            non_queued_dl.discard(self.mid)
        await start_from_queued()


async def qb_stream_mirror(client, message):
    _schedule_task_start(StagedMirror(client, message))


async def qb_stream_leech(client, message):
    _schedule_task_start(StagedMirror(client, message, is_leech=True))
