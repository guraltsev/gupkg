"""Remove the work folders of a run without letting a file that is still open decide how the run ends.

Usage and API
-------------
``remove_work(folder)`` deletes a scratch folder and warns about what it cannot delete. ``folder_size(folder)`` says how much is in one,
and ``work_rest(folder)`` names it with its size.

Implementation Approach
-----------------------
A work folder is removed when its work has ended, mostly in a ``finally`` block. An error there would hide the error that ended the work, or
make a finished install fail. So an ``OSError`` becomes a warning; the user's Ctrl-C still ends the run.
"""

from __future__ import annotations

import os
from contextlib import suppress
from pathlib import Path

from ..core import format_bytes
from ..report.events import Warning, emit
from .safepath import is_reparse_point, remove_tree

# Why ``cleanup`` leaves a work folder that no run may need any more.
WORK_IS_YOUNG = "it changed less than a day ago; a later `gupkg cleanup` deletes it"


def remove_work(folder: Path, hint: str = "a later `gupkg cleanup` deletes it") -> None:
    """Delete a work folder as far as possible; what stays is named in a warning with its size.

    Parameters
    ----------
    folder : Path
        The folder. No link in it is followed, and a missing one is fine.
    hint : str
        What becomes of the rest, for the warning.
    """
    try:
        remove_tree(folder)
    except OSError as error:
        _remove_what_goes(folder)
        if os.path.lexists(folder):
            emit(Warning(f"{folder} could not be deleted and still has {format_bytes(folder_size(folder))}: {error}; {hint}"))


def work_rest(folder: Path) -> str:
    """Return the words that name an entry of a work folder and its size."""
    return f"the work folder {folder} ({format_bytes(folder_size(folder))})"


def folder_size(folder: Path) -> int:
    """Return the bytes that deleting *folder*, a folder or a file, gives back.

    Links are not followed. What cannot be read counts nothing, and neither does a file that has another name, as a linked download has.

    Parameters
    ----------
    folder : Path
        The folder or file.

    Returns
    -------
    int
        The sum of the sizes.
    """
    total = 0
    with suppress(OSError):
        if is_reparse_point(folder):
            return 0
        if not folder.is_dir():
            facts = folder.stat()
            return facts.st_size if facts.st_nlink == 1 else 0
        for entry in folder.iterdir():
            total += folder_size(entry)
    return total


# --- supporting helpers ---


def _remove_what_goes(folder: Path) -> None:
    """Delete everything in *folder* that can be deleted, and then the folder if it is empty."""
    with suppress(OSError):
        for entry in list(folder.iterdir()):
            if entry.is_dir() and not is_reparse_point(entry):
                _remove_what_goes(entry)
            else:
                with suppress(OSError):
                    remove_tree(entry)
        folder.rmdir()
