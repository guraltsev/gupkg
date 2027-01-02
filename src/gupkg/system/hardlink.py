"""Delete one name of a read-only file that has several names (hard links), and leave the file as it is.

Usage and API
-------------
``delete_name(path)`` deletes the name *path*.

Implementation Approach
-----------------------
The read-only mark belongs to the file and not to a name. Python deletes a read-only file only after clearing the mark, which would clear it
for the other names too. Windows 10 1809 and later can ignore it (``FILE_DISPOSITION_INFO_EX``). The module is apart from
``gupkg.system.windows``, because the code that checks downloads deletes files and must not import the network and the environment with it.
"""

from __future__ import annotations

import _winapi
import ctypes
from ctypes import wintypes
from pathlib import Path


def delete_name(path: Path) -> None:
    """Delete the name *path* of a file, also of a read-only one, without changing the file.

    Parameters
    ----------
    path : Path
        The name. A link there is deleted itself.

    Raises
    ------
    OSError
        If a program uses the file under this name, or Windows is older than that.
    """
    delete_and_write_attributes, share_all, this_name = 0x10000 | 0x100, 7, 0x02200000
    information_class, delete_posix_ignoring_read_only = 21, 0x1 | 0x2 | 0x10
    handle = _winapi.CreateFile(str(path), delete_and_write_attributes, share_all, 0, _winapi.OPEN_EXISTING, this_name, 0)
    try:
        flags = wintypes.DWORD(delete_posix_ignoring_read_only)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        if not kernel32.SetFileInformationByHandle(wintypes.HANDLE(handle), information_class, ctypes.byref(flags), ctypes.sizeof(flags)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _winapi.CloseHandle(handle)
