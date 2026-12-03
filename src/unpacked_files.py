"""
Keep the one-file exe's unpacked files from being deleted while the app runs.

At start the exe unpacks itself to %TEMP%\\_MEIxxxxx, about 1,600 files. Many of
them are only opened when first needed. OpenCV's FFmpeg plugin, for example, is
loaded on the first camera connection, and Tk's dialog scripts when a dialog
first opens. Windows Storage Sense ("delete temporary files that my apps aren't
using") and other temp cleaners delete every file in %TEMP% that isn't open.

On 2026-11-28 that removed the FFmpeg plugin from an app that had been running
for 11 days. From then on every camera connection failed instantly and was
reported as "Camera unreachable".

protect_unpacked_files() opens every unpacked file and keeps it open until the
app exits. The files are shared for reading and writing but not for deleting, so
OpenCV and Tk can still open them, but a cleaner's delete fails. When the app
exits Windows closes the handles, and PyInstaller deletes the folder as usual.
"""

import os
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional, Tuple

from app_logging import get_logger

LOG = get_logger("unpacked")

_GENERIC_READ = 0x80000000
# No FILE_SHARE_DELETE (0x4): that is what makes a delete fail while we hold it.
_FILE_SHARE_READ_WRITE = 0x1 | 0x2
_OPEN_EXISTING = 3

# Raw Win32 handles, not Python file objects: ~1,600 of those would use up most of
# the C runtime's file-descriptor table, which the rest of the app shares.
_handles: List[int] = []
_lock = threading.Lock()


def unpacked_dir() -> Optional[Path]:
    """The folder the one-file exe unpacked itself to, or None when run from source."""
    meipass = getattr(sys, "_MEIPASS", None)
    if not getattr(sys, "frozen", False) or not meipass or os.name != "nt":
        return None
    return Path(meipass)


def hold_open(folder: Path) -> Tuple[int, List[str]]:
    """Open every file under `folder` and keep it open (see the module docstring).

    Returns (number of files held, "path: error" for each file that couldn't be).
    """
    import _winapi  # Windows only; imported here so the module loads anywhere

    held = 0
    failed = []
    for root, _dirs, files in os.walk(folder):
        for name in files:
            path = os.path.join(root, name)
            try:
                handle = _winapi.CreateFile(path, _GENERIC_READ, _FILE_SHARE_READ_WRITE,
                                            0, _OPEN_EXISTING, 0, 0)
            except OSError as e:
                failed.append(f"{path}: {e}")
                continue
            with _lock:
                _handles.append(handle)
            held += 1
    return held, failed


def release_all() -> None:
    """Close every held handle. The app never needs this, because exiting closes them."""
    import _winapi

    with _lock:
        handles = list(_handles)
        _handles.clear()
    for handle in handles:
        try:
            _winapi.CloseHandle(handle)
        except OSError:
            pass


def protect_unpacked_files() -> Optional[threading.Thread]:
    """Start holding the exe's unpacked files open, in the background.

    Does nothing when running from source. Returns the worker thread, or None.
    """
    folder = unpacked_dir()
    if folder is None:
        return None

    def worker():
        started = time.time()
        try:
            held, failed = hold_open(folder)
        except Exception as e:  # never let this take the app down
            LOG.warning("could not protect the unpacked files in %s: %s", folder, e)
            return
        LOG.debug("holding %d unpacked file(s) in %s open so temp cleaners can't "
                  "delete them (%.1fs)", held, folder, time.time() - started)
        if failed:
            LOG.warning("%d unpacked file(s) in %s couldn't be held open and could be "
                        "deleted by a temp cleaner, e.g. %s",
                        len(failed), folder, failed[0])

    thread = threading.Thread(target=worker, daemon=True, name="protect-unpacked")
    thread.start()
    return thread
