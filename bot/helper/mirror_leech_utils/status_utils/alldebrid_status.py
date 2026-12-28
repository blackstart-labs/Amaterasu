from ...ext_utils.status_utils import MirrorStatus
from .seedr_status import SeedrStatus


class AllDebridStatus(SeedrStatus):
    """Cloud phase of -ad magnets and .torrent files."""

    def __init__(self, listener, gid):
        super().__init__(listener, 0, None, gid)
        self.engine = "AllDebrid"

    async def update_info(self, info):
        if info.get("phase") != "torrent":
            return
        size = int(info.get("size", 0) or 0)
        downloaded = int(info.get("downloaded", 0) or 0)
        self._info = {
            "name": info.get("filename"),
            "size": size,
            "progress": downloaded / size * 100 if size else 0,
            "speed": int(info.get("downloadSpeed", 0) or 0),
        }

    async def status(self):
        return MirrorStatus.STATUS_DOWNLOAD

    async def cancel_task(self):
        # The resolver polls is_cancelled and removes the magnet itself.
        self.listener.is_cancelled = True
        await self.listener.on_download_error("Cancelled by user!")
