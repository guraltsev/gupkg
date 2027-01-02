"""Keep the files of the user as they are while ``App`` is made from them, and say which an administrator run may not use where they are.

Usage and API
-------------
``holding(engine, *paths, started=..., work=...)`` is a context manager that yields an ``InPlace``: the paths to use, and why they have to be
linked or copied. ``may_start_files(manifest)`` says whether a recipe may start a file, ``second_name(path, target, held)`` gives a held file
another name without copying it, and ``on_same_drive(path, folder)`` says whether that can work.

Implementation Approach
-----------------------
The files may be as large as a game, so they are used where they are. They are held open from before they are hashed until they are not
needed any more: meanwhile Windows lets everybody read them, and nobody write, rename or delete them.

A normal run uses the paths that it was given: whoever could redirect one can change the package too. An administrator run judges and uses
only the path that belongs to the open file, because a junction or a drive letter above it can be pointed elsewhere after the check. It works
on a copy when the file is not on a local NTFS drive, where nobody promises that it stays as it is.

Windows loads libraries from beside a program. So what may be started, and is in a folder that standard users can change, is used under a
second name in the work folder, where only administrators can put anything. The contents cannot change, because the file is held under both
names; Windows refuses to hold a file that a program can still write to, also through memory. Across drives there are no second names, so
there it is copied. A file that is only read needs neither. What gupkg, 7-Zip and the unpacker of Inno Setup do is reading. What a script of
the package does nobody knows, so it counts as starting, except for a ZIP or 7z archive: Windows cannot start one.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..model.manifest import Manifest
from ..selfmgmt.elevation import UntrustedLocationError
from ..services.artifact import unchanged
from ..system.heldfile import locate
from ..system.port import Mode
from .context import Engine


@dataclass(frozen=True)
class InPlace:
    """Files that nobody can change at the moment.

    Attributes
    ----------
    paths : tuple of Path
        Where to read each file, in the order in which they were given.
    why_copy : str
        Why this run must work on copies, or an empty text.
    why_link : str
        Why it must use second names in its work folder, which are possible, or an empty text. If one fails all the same, a copy does.
    """

    paths: tuple[Path, ...]
    why_copy: str = ""
    why_link: str = ""


def may_start_files(manifest: Manifest) -> bool:
    """Return whether making ``App`` may start one of the files that it is made from.

    Parameters
    ----------
    manifest : Manifest
        The recipe.

    Returns
    -------
    bool
        True when the vendor's installer runs, or code of the package gets the files, which could start them.
    """
    return manifest.source.runs_installer or bool(manifest.referenced_hooks())


@contextmanager
def holding(engine: Engine, *paths: Path, started: bool, work: Path | None = None) -> Iterator[InPlace]:
    """Keep files from being changed while the block runs.

    Parameters
    ----------
    engine : Engine
        Its scope says whether the run has administrator rights, and judges the folders.
    *paths : Path
        The files. The first is the main one, and the others are read from beside it.
    started : bool
        Whether a file may be started as a program, or is given to code of the package that could do so.
    work : Path, optional
        The work folder of the run, which exists and which only administrators can change; needed with *started*.

    Yields
    ------
    InPlace
        The files to use.

    Raises
    ------
    OSError
        If a file is not there, or a program has it open for writing.
    """
    with unchanged(*paths) as handles:
        if engine.scope.mode is not Mode.SYSTEM:
            yield InPlace(paths)
            return
        located = [locate(handle) for handle in handles]
        real = tuple(path for path, _ in located)
        why = next((f"{path} is not on a local NTFS drive" for path, local in located if not local), "")

        # The others are looked for beside the first one, so they have to be there without the links too.
        folder = paths[0].parent
        if not why and any(path != real[0].parent / given.relative_to(folder) for path, given in zip(real, paths, strict=True)):
            why = f"there is a link below {folder}"
        link = ""
        if not why and started and not all(map(_is_archive, real)):
            link = next((text for path in real if (text := _why_untrusted(engine, path))), "")
            if link and not all(on_same_drive(path, work) for path in real):
                why, link = link, ""
        yield InPlace(real, why, link)


def second_name(path: Path, target: Path, held: ExitStack) -> None:
    """Give a file that is held a second name by a hard link, and hold that name too.

    Parameters
    ----------
    path : Path
        The file.
    target : Path
        The new name. It is held, or a program could move it into ``App`` and change the original through it later.
    held : ExitStack
        Gets what releases the new name.

    Raises
    ------
    OSError
        If no hard link is possible: the folder is on another drive, or its file system has none.
    """
    os.link(path, target)
    held.enter_context(unchanged(target))


def on_same_drive(path: Path, folder: Path) -> bool:
    """Return whether a file and a folder are on one drive, so that the file can get a second name there.

    Parameters
    ----------
    path : Path
        The file.
    folder : Path
        The folder, which exists.

    Returns
    -------
    bool
        The answer of Windows, whatever the paths look like.
    """
    return path.stat().st_dev == folder.stat().st_dev


def _is_archive(path: Path) -> bool:
    """Return whether a file is a ZIP or 7z archive by its first bytes; an installer that unpacks itself is none."""
    with open(path, "rb") as handle:
        return handle.read(6).startswith((b"PK\x03\x04", b"7z\xbc\xaf\x27\x1c"))


def _why_untrusted(engine: Engine, path: Path) -> str:
    """Return why a program must not be started from the folder of *path* in an administrator run, or an empty text."""
    try:
        engine.scope.require_trusted(path.parent, "the folder of a file that may be started")
    except UntrustedLocationError:
        return f"standard users can change {path.parent}"
    return ""
