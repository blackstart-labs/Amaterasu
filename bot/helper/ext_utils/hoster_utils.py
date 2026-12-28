from asyncio import CancelledError, create_task, gather
from contextlib import contextmanager
from functools import wraps

from aiohttp import ClientTimeout

# aiohttp stops a request after five minutes by default, too short for a large file.
HOSTER_TIMEOUT = ClientTimeout(total=3600)


class HostUploadUncertain(RuntimeError):
    pass


def retry_hoster_error(error):
    return isinstance(error, Exception) and not isinstance(error, HostUploadUncertain)


@contextmanager
def hoster_receipt(status):
    try:
        yield
    except Exception as error:
        if 200 <= status < 300:
            raise HostUploadUncertain(
                f"Hoster accepted the upload (HTTP {status}), but its result could not be confirmed"
            ) from error
        raise


def cancellable_hoster(send):
    """Run one file upload as a task that cancel_hoster can stop at once."""

    @wraps(send)
    async def run(uploader, *args, **kwargs):
        if uploader.listener.is_cancelled:
            raise CancelledError()
        task = uploader._hoster_task = create_task(send(uploader, *args, **kwargs))
        try:
            return await task
        finally:
            uploader._hoster_task = None

    return run


async def cancel_hoster(uploader):
    if task := getattr(uploader, "_hoster_task", None):
        task.cancel()
        await gather(task, return_exceptions=True)
