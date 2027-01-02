"""Write a file to the disk now, and let the next reader get it from there and not from memory.

Usage and API
-------------
``flush(*paths)`` is called between writing a copy and reading it back.

Implementation Approach
-----------------------
``FlushFileBuffers`` writes what Windows still has in memory, and keeps it there too, so a file that is read right afterwards comes from
memory and says nothing about the disk. Windows forgets what it has of a file when somebody opens it once without buffering. That was measured
on a local NTFS drive. A network share may answer from the memory of its server, and a drive may have a memory of its own.
"""

from __future__ import annotations

import os
from _winapi import OPEN_EXISTING, CloseHandle, CreateFile
from contextlib import suppress
from pathlib import Path


def flush(*paths: Path) -> None:
    """Write files to the disk; on a local drive the next read then comes from the disk.

    Parameters
    ----------
    *paths : Path
        The files, which are not changed. No other program has them open.

    Raises
    ------
    OSError
        If a file cannot be written. That Windows keeps it in memory is no error.
    """
    read, share_all, no_buffering = 0x80000000, 7, 0x20000000
    for path in paths:
        with open(path, "r+b") as handle:
            os.fsync(handle.fileno())
        with suppress(OSError):
            CloseHandle(CreateFile(str(path), read, share_all, 0, OPEN_EXISTING, no_buffering, 0))
