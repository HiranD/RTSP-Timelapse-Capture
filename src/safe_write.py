"""
Crash-safe file writes for the app's settings files.

open(path, "w") empties the file on disk straight away, and Windows can keep the
new content in its write cache for a few seconds after that. A power cut in that
gap leaves the file empty or full of NUL bytes, which is how a sudden power loss
made the app forget all its settings.

Here the new content goes to "<name>.tmp" first and is forced to disk; only then
is it swapped into place. A crash at any point leaves either the old file or the
new one, never a half-written mix.
"""

import json
import os
import time
from pathlib import Path

# A virus scanner or the search indexer can hold the target open for a moment,
# and the swap then fails with "Access is denied". Retry briefly before giving up.
_REPLACE_ATTEMPTS = 10
_REPLACE_RETRY_SECONDS = 0.05


def write_bytes_atomic(path, data: bytes) -> None:
    """Replace `path` with `data` so that a crash leaves the old or the new file.

    Raises OSError if the write fails; `path` is then left as it was.
    """
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        _replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def write_json_atomic(path, data) -> None:
    """write_bytes_atomic for a JSON document, in the app's usual layout.

    The text is UTF-8. json.dumps escapes non-ASCII by default, so the bytes are
    the same as the old json.dump(data, f, indent=2) wrote.
    """
    write_bytes_atomic(path, json.dumps(data, indent=2).encode("utf-8"))


def _replace(src: Path, dst: Path) -> None:
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == _REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(_REPLACE_RETRY_SECONDS)
