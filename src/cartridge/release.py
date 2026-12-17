"""The commit the running code was built from, for the LAN app's ``/healthz`` (spec 9.5).

Both install layouts put a ``COMMIT`` file beside the venv: ``deploy/alpine/install.sh`` writes
``/opt/cartridge/COMMIT`` (through ``deploy/alpine/commit.sh``), and ha-deploy's release mode writes
``/opt/cartridge/releases/<sha>/COMMIT``. Its first line is the full SHA; the second, ``owner/name``,
isn't reported. The file is found from the running interpreter (``sys.prefix`` is the venv), never
from a fixed ``/opt`` path, so the simulator and the tests can point at a temporary tree.
"""

from __future__ import annotations

import os
import re
import stat
import sys
from pathlib import Path

COMMIT_FILE_MAX = 512  # bytes: a SHA and a repo name are well under; anything bigger is the wrong file
_SHA_RE = re.compile(r"[0-9a-f]{40}")


def commit_file() -> Path:
    """Where this process's ``COMMIT`` is: beside the venv it runs from.

    Resolved, so a process started through ``/opt/cartridge/current`` keeps naming the release it
    started from after ``current`` moves on: the file is read per request, its place is not.
    """
    return Path(sys.prefix).resolve().parent / "COMMIT"


def read_commit(path: Path) -> str | None:
    """The full 40-character SHA on the first line of ``path``, or None if it is missing or malformed.

    Never raises. Opened non-blocking and only as a regular file, since this runs on the event loop.
    """
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with open(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            raw = f.read(COMMIT_FILE_MAX + 1)
    except OSError:
        return None
    if len(raw) > COMMIT_FILE_MAX:
        return None
    first = raw.split(b"\n", 1)[0].decode("ascii", "replace")
    return first if _SHA_RE.fullmatch(first) else None
