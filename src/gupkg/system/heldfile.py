"""Ask Windows where an open file really is, so that a run that trusts only some folders judges the file that it holds and no other.

Usage and API
-------------
``locate(handle)`` returns the path of an open file without any link or ``subst`` letter on the way, and whether it is on a local NTFS drive.

Implementation Approach
-----------------------
A file that is open without the right to share writing and deleting keeps its contents and its place, but a junction or a drive letter above
it can be pointed elsewhere. So the path is asked from the handle (``GetFinalPathNameByHandleW``) and not from the folder tree. A server may
change a file of a network share whatever Windows promises here, and other file systems promise less; the caller copies those.
"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from pathlib import Path


def locate(handle: int) -> tuple[Path, bool]:
    """Return where an open file is.

    Parameters
    ----------
    handle : int
        The handle of the file.

    Returns
    -------
    tuple of Path and bool
        The path with no link in it, and whether the file is on a local drive with NTFS. A drive that is mounted in a folder does not count:
        that folder is a link, which can be changed.

    Raises
    ------
    OSError
        If Windows does not know a path for the file.
    """
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    path, system = ctypes.create_unicode_buffer(32768), ctypes.create_unicode_buffer(64)
    if not kernel32.GetFinalPathNameByHandleW(wintypes.HANDLE(handle), path, len(path), 0):
        raise ctypes.WinError(ctypes.get_last_error())
    if not kernel32.GetVolumeInformationByHandleW(wintypes.HANDLE(handle), None, 0, None, None, None, system, len(system)):
        raise ctypes.WinError(ctypes.get_last_error())

    # A network share is called \\?\UNC\server\share, also when it has a drive letter.
    name = path.value.removeprefix("\\\\?\\")
    if name.startswith("UNC\\"):
        return Path("\\\\" + name.removeprefix("UNC\\")), False
    found = Path(name)
    return found, system.value == "NTFS" and not any(os.path.isjunction(item) for item in found.parents)
