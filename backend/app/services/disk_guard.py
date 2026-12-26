"""Protect shared temporary media storage without deleting active/user files."""
import errno
import os
from pathlib import Path
import shutil

from app.services.download_access import DownloadAccessError

MIB = 1024**2
CODE = "media_disk_busy"


class DiskPressure(DownloadAccessError):
    code = CODE
    status_code = 503

    def __init__(self):
        super().__init__(CODE)


def _reserve_mib():
    try:
        # Keep a nonzero floor even if the environment value is malformed.
        return min(16384, max(512, int(os.getenv("MEDIAHUB_DISK_RESERVE_MIB", "2048"))))
    except ValueError:
        return 2048


def status(path=None):
    """Use the actual filesystem hosting the media, even before mkdir."""
    try:
        path = Path(path or os.getenv("DOWNLOAD_DIR", "/app/downloads")).resolve()
        while not path.exists() and path != path.parent:
            path = path.parent
        usage = shutil.disk_usage(path)
        reserve = max(_reserve_mib()*MIB, (usage.total+9)//10)
        return {"available": True, "free_bytes": usage.free, "reserve_bytes": reserve,
                "accepting": usage.free > reserve}
    except OSError:
        return {"available": False, "accepting": False}


def require_space(path=None, *, needed=0):
    state = status(path)
    if not state["accepting"] or state["free_bytes"] - max(0, int(needed)) <= state["reserve_bytes"]:
        raise DiskPressure()


def is_pressure(exc):
    """Include wrapped yt-dlp errors and OS out-of-space errors."""
    return isinstance(exc, DiskPressure) or getattr(exc, "errno", None) in (errno.ENOSPC, errno.EDQUOT) or (
        CODE in str(exc) or "no space left on device" in str(exc).casefold())
