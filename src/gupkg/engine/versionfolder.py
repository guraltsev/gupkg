"""Write a new version folder into the root, and take it back, without touching what the user has there.

A user may put files into the folder ``src`` of a version before that version is in the root. Such a folder gets the recipe beside its
``src``. Any other folder without a ``pkg.toml`` is in the way: it is named and left alone.

Usage and API
-------------
``obstacle(folder)`` says why no version can be written there and ``require_free_folder(folder)`` refuses it. ``put_version(staged, folder)``
writes the version and ``take_back_version(folder)`` removes it again. ``has_recipe(folder)`` tells a version from a folder that is not one yet.

Implementation Approach
-----------------------
``pkg.toml`` makes a folder a version, so it is moved last, and a run that is stopped leaves no half version. ``src`` is never written here
and never deleted, because gupkg copies no ``src`` into a root.
"""

from __future__ import annotations

import os
from pathlib import Path

from ..catalog.local import is_reparse_point
from ..model.version import MANIFEST_NAME
from ..payload import SRC_NAME
from ..services.safepath import remove_tree
from .planner import PlanError


def has_recipe(folder: Path) -> bool:
    """Return whether *folder* has a ``pkg.toml``, valid or not, and so is a version and not only a place for one."""
    return os.path.lexists(folder / MANIFEST_NAME)


def obstacle(folder: Path) -> str | None:
    """Return why no version can be written to *folder*, or ``None`` when it can: it is not there, empty, or has only a ``src``.

    Parameters
    ----------
    folder : Path
        The version folder in the root.

    Returns
    -------
    str or None
        A sentence that names the folder and says what to do. Nothing is said about a folder that has a ``pkg.toml``.
    """
    if not os.path.lexists(folder) or has_recipe(folder):
        return None
    if folder.is_dir() and not is_reparse_point(folder):
        entries = list(folder.iterdir())
        if all(item.name.casefold() == SRC_NAME and item.is_dir() and not is_reparse_point(item) for item in entries):
            return None
    return (f"{folder} is in the way: it has no {MANIFEST_NAME}, so it is no version. Move it away, or delete it if you do not need what is in it, "
            "and run the command again")


def require_free_folder(folder: Path) -> None:
    """Refuse to write a version where something else is; what is in it stays.

    Parameters
    ----------
    folder : Path
        The version folder in the root.

    Raises
    ------
    PlanError
        If ``obstacle`` names one.
    """
    if problem := obstacle(folder):
        raise PlanError(f"{problem}. Nothing was changed.")


def put_version(staged: Path, folder: Path) -> None:
    """Move the finished version folder *staged* to *folder*, beside a ``src`` that the user has there already.

    Parameters
    ----------
    staged : Path
        The complete version, on the same disk.
    folder : Path
        Its place, which ``require_free_folder`` accepts.

    Raises
    ------
    PlanError
        If something else is there.
    OSError
        If a file cannot be moved; what was written is removed again.
    """
    require_free_folder(folder)
    if folder.is_dir() and not any(folder.iterdir()):
        folder.rmdir()
    if not os.path.lexists(folder):
        os.replace(staged, folder)
        return
    try:
        for entry in sorted(staged.iterdir(), key=lambda item: item.name.casefold() == MANIFEST_NAME):
            if entry.name.casefold() != SRC_NAME:
                os.replace(entry, folder / entry.name)
    except BaseException:
        take_back_version(folder)
        raise


def take_back_version(folder: Path) -> None:
    """Delete a version folder that gupkg has written, except for its ``src``, which only the user can have put there.

    Parameters
    ----------
    folder : Path
        The version folder. A missing one is fine.
    """
    if not os.path.lexists(folder / SRC_NAME) or is_reparse_point(folder):
        remove_tree(folder)
        return
    for entry in list(folder.iterdir()):
        if entry.name.casefold() != SRC_NAME:
            remove_tree(entry)
