"""Tell an error of the folder that gupkg writes to from an error of the file that it reads (issue 044).

A damaged or missing file is a reason to try another copy or another version. A full disk, or a work folder that may not be written, is not:
every other copy would fail in the same way, or a version would be installed that the user did not ask for.

Usage and API
-------------
Wrap what reads a file and writes the result below a folder in ``with writes_to(folder):``. An error that lies with the folder comes out as
``TargetError``, every other one as it is. Code that knows the needed size beforehand raises ``no_room(...)``.

Implementation Approach
-----------------------
``TargetError`` is no ``OSError`` and no ``UnpackError``, so that no handler takes it for a bad file. The error and its causes are examined:
Python's by their numbers, 7-Zip's and git's by their text. 7-Zip prints the message of Windows in the language of the system, so it is
compared with what Windows gives for the same number.
"""

from __future__ import annotations

import _overlapped
import errno
import re
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

# ERROR_DISK_FULL and ERROR_HANDLE_DISK_FULL, and ERROR_ACCESS_DENIED.
_FULL, _DENIED = (112, 39), 5
# What 7-Zip says before the message of Windows when the trouble is with what it writes.
_OUTPUT = re.compile(r"cannot (open output|create output|create folder|delete output|set length for output|rename existing)", re.IGNORECASE)


class TargetError(RuntimeError):
    """Report that the folder gupkg writes to is full or may not be written; another copy of the file would not help."""


def no_room(folder: Path, what: str = "", needed: int | None = None) -> TargetError:
    """Return the error for a disk that is full, or too small for what comes.

    Parameters
    ----------
    folder : Path
        The folder that is written to.
    what : str
        What needs the space.
    needed : int, optional
        How many bytes it needs, when that is known.

    Returns
    -------
    TargetError
        The error, which names the drive and its free space.
    """
    drive, free = folder.anchor, shutil.disk_usage(next(item for item in (folder, *folder.parents) if item.exists())).free
    text = f"{drive} has {free / 1024**3:.1f} GiB free"
    text = f"{what} needs {needed / 1024**3:.1f} GiB, but {text}" if needed is not None else f"the disk is full while writing to {folder}: {text}"
    return TargetError(f"{text}. Free some space on {drive} and run the command again")


def target_problem(error: BaseException, folder: Path) -> TargetError | None:
    """Return the ``TargetError`` that *error* stands for, or ``None`` when it has nothing to do with the folder.

    Parameters
    ----------
    error : BaseException
        What was raised. Its causes are examined too.
    folder : Path
        The folder that was written to.

    Returns
    -------
    TargetError or None
        The error to raise instead.
    """
    seen: BaseException | None = error
    while seen is not None:
        if isinstance(seen, TargetError):
            return seen
        if isinstance(seen, OSError):
            if seen.errno == errno.ENOSPC or getattr(seen, "winerror", None) in _FULL:
                return no_room(folder)
            if (isinstance(seen, PermissionError) or seen.errno == errno.EROFS) and _is_below(seen.filename, folder):
                return _not_writable(folder, str(seen))

        # A program only prints its reason, and 7-Zip not always in the last line, which is all that its error shows.
        lines = (getattr(seen, "output", "") or str(seen)).splitlines()
        if any(text.casefold() in line.casefold() for line in lines for text in ("No space left on device", *map(_windows_text, _FULL))):
            return no_room(folder)
        denied = next((line for line in lines if _OUTPUT.search(line) and _windows_text(_DENIED).casefold() in line.casefold()), None)
        if denied is not None:
            return _not_writable(folder, denied.strip())
        seen = seen.__cause__
    return None


@contextmanager
def writes_to(folder: Path) -> Iterator[None]:
    """Raise an error of the folder that is written to as ``TargetError``, and leave every other error as it is.

    Parameters
    ----------
    folder : Path
        The folder below which the block writes.

    Raises
    ------
    TargetError
        If the disk is full or the folder may not be written.
    """
    try:
        yield
    except Exception as error:
        problem = target_problem(error, folder)
        if problem is None or problem is error:
            raise
        raise problem from error


# --- supporting helpers ---


def _not_writable(folder: Path, reason: str) -> TargetError:
    """Return the error for a folder that may not be written."""
    return TargetError(f"gupkg cannot write to {folder}: {reason}. Close programs that use this folder, check who may write to it, and run the command again")


def _windows_text(number: int) -> str:
    """Return the message of Windows for an error, in the language of the system and without the full stop."""
    return _overlapped.FormatMessage(number).strip().rstrip(".")


def _is_below(name: object, folder: Path) -> bool:
    """Return whether the file that an error names is in *folder*."""
    return isinstance(name, str) and Path(name.removeprefix("\\\\?\\")).is_relative_to(folder)
