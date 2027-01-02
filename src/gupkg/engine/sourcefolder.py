"""Write a version into a local source under the one rule for it: nothing that is there is ever replaced.

``pkg pack -o``, ``pkg backup`` and ``install.keep_sources`` all write through this module, so that a source never gets two meanings for one
version, whoever writes.

Usage and API
-------------
``require_source(scope, source, name)`` returns the folder of a package in a source that may be written. ``require_plain(scope, folder)`` refuses
a version folder that may not be written, and ``require_same_recipe(mine, theirs)`` one with another recipe. ``write_version(engine, scope, source, name, recipe, version, files, archive=...)`` makes the
version folder there, or adds to it what it lacks. ``add_files(folder, files, work, now=...)`` adds files to the ``src`` of any version folder.
``find_present(folder, files)`` compares those that are there already.

Implementation Approach
-----------------------
Every file is written into a work folder beside the version, flushed to the disk, read back and compared, and only then renamed. On a local
drive it is read back from the disk (``gupkg.system.diskflush``); what a network share answers may come from memory. A new
version folder is finished there and appears with one rename. So a run that is stopped, or a drive that is pulled out, leaves nothing that
looks like a file of a version, and the next run for the same package deletes the work folder of the stopped one. Another computer may be
writing for the same package. So a run keeps one file in its work folder open, which Windows lets nobody delete, and a work folder whose
file cannot be deleted stays.

A large file is read once where it is and written once; the hash of both comes from that one pass. It is read back once. That is also the
comparison that ``pkg backup --move`` needs before it deletes the original. What is there already is not written. It is read once, or not
at all when nothing will be deleted and both sides have the same checksum on record.
"""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from ..catalog.local import DATA_DIR_NAME, canonical_path, is_inside, is_reparse_point
from ..distcopy import copy_definition
from ..model.manifest import LOCAL_DIR, ManifestError, parse_manifest
from ..model.scope import Scope
from ..model.version import ARCHIVE_NAME, MANIFEST_NAME, SAVED_NAME, SRC_NAME, command_name, split_version
from ..payload import SavedFile, add_notes, archive_of, clash, has_archive, read_saved
from ..report.events import Step, emit
from ..selfmgmt.elevation import UntrustedLocationError
from ..services.artifact import hash_file, unchanged
from ..services.safepath import is_connected
from ..services.target import no_room
from ..services.workfolder import remove_work
from ..system.diskflush import flush
from .certificate import certify
from .context import Engine
from .filelog import LOG_NAME, same_files
from .packed import PackError
from .places import log_or_none
from .portable import scratch_name

# The work folders of a run that writes into a source; ``.pack`` is how gupkg 1.1.29 and older call them.
_WORK = ".copying"
_IN_USE = "in-use"
_LEFT = re.compile(r"\.(copying|pack)-[0-9a-f]{12}")
# Nothing in a folder without that file says whether its run still goes on. One that is as old as this has been stopped.
_STOPPED_AFTER = 24 * 60 * 60


@dataclass(frozen=True)
class NewFile:
    """A file that belongs into a ``src``.

    Attributes
    ----------
    file : str
        Its path below ``src``, with ``/``.
    path : Path
        Where it is now.
    sha256 : str, optional
        The checksum that it must have, when one is recorded.
    note : SavedFile, optional
        The entry of ``saved.toml`` that goes with it.
    """

    file: str
    path: Path
    sha256: str | None = None
    note: SavedFile | None = None


@dataclass(frozen=True)
class Written:
    """What a version folder got.

    Attributes
    ----------
    folder : Path
        The version folder.
    copied : tuple of str
        The files that were added, by their paths below ``src``.
    present : tuple of str
        The files that were there already with the same contents.
    unread : tuple of str
        Those of them that were not read, because their name, size and recorded checksum are the same.
    """

    folder: Path
    copied: tuple[str, ...]
    present: tuple[str, ...]
    unread: tuple[str, ...] = ()


def require_source(scope: Scope, source: Path, name: str) -> Path:
    """Return the folder of a package in a source, after checking that this run may write there.

    Parameters
    ----------
    scope : Scope
        The scope of the run. In system mode only administrators may be able to change the folder.
    source : Path
        The folder of the source.
    name : str
        The package; a source knows it by its last folder name only.

    Returns
    -------
    Path
        The package folder, which may not exist yet.

    Raises
    ------
    PackError
        If the source is not connected, is in a root once links are followed, is behind a link, or standard users can change it.
    """
    package = source / name.rsplit("/", 1)[-1]
    # Of a source that is configured the folder must be there: the drive under its letter may be another one.
    if not is_connected(source) or source in scope.offline_stores:
        raise PackError(f"the drive or network share of {source} is not connected, or that folder is not there")
    require_outside_roots(package, scope.root)
    if is_reparse_point(package):
        raise PackError(f"{package} is a link; refusing to write through it")
    _require_trusted(scope, next(folder for folder in (package, *package.parents) if folder.exists()))
    return package


def require_outside_roots(target: Path, own: Path) -> None:
    """Refuse a folder inside a gupkg root: ``uninstall --purge`` deletes package folders, and a root is gupkg's to clean.

    Parameters
    ----------
    target : Path
        The folder that will be written.
    own : Path
        The root of the run, which may not have been used yet; any other root is recognised by its data folder.

    Raises
    ------
    PackError
        If the folder is inside a root.
    """
    real = Path(canonical_path(target))
    root = next((folder for folder in (target, *target.parents, real, *real.parents) if (folder / DATA_DIR_NAME).is_dir()), None)
    if root is None and (canonical_path(own) == canonical_path(target) or is_inside(target, own)):
        root = own
    if root is not None:
        raise PackError(f"{target} is inside the root {root}, where gupkg may delete it; choose a folder outside every gupkg root")


def require_plain(scope: Scope, folder: Path) -> None:
    """Refuse a version folder of a source that is or has a link, or that standard users can change in an administrator run.

    Parameters
    ----------
    scope : Scope
        The scope of the run.
    folder : Path
        The version folder.

    Raises
    ------
    PackError
        If this run may not write there.
    """
    for item in (folder, folder / SRC_NAME):
        if is_reparse_point(item):
            raise PackError(f"{item} is a link; refusing to write through it")
        if item.exists():
            _require_trusted(scope, item)


def require_same_recipe(mine: Path, theirs: Path) -> None:
    """Refuse a version folder of a source whose recipe is another one; comments and the order in ``pkg.toml`` do not count.

    Parameters
    ----------
    mine : Path
        The version folder in the root.
    theirs : Path
        The one in the source.

    Raises
    ------
    PackError
        If they differ, or one cannot be read.
    """
    why = _recipe_difference(mine, theirs)
    if why:
        raise PackError(
            f"{theirs} has another recipe than {mine} ({why}), and nothing there is replaced. Move that folder away to copy yours. If the files "
            f"in App are your own, give them a name of their own: gupkg pkg pack {command_name(mine.parent.name, mine.name)} --as {split_version(mine.name)[0]}.local.1"
        )


def write_version(
    engine: Engine, scope: Scope, source: Path, name: str, recipe: Path, version: str, files: Sequence[NewFile] = (),
    archive: Callable[[Path], str | None] | None = None, compare: bool = True,
) -> Written:
    """Put a version into a source, or add to the one that is there what it lacks.

    Parameters
    ----------
    engine : Engine
        The machine.
    scope : Scope
        The scope of the run.
    source : Path
        The folder of the source.
    name : str
        The package.
    recipe : Path
        The version folder in the root, whose ``pkg.toml`` and ``pkg.local`` are copied or compared.
    version : str
        The name of the version in the source.
    files : sequence of NewFile
        What belongs into its ``src`` beside an archive.
    archive : callable, optional
        Writes a proven ``src\\App.7z`` and its ``App.files`` into the folder that it is given, which has the recipe if the version is
        new, and may return the SHA-256 of the archive. Pass it only when the version folder has no archive yet.
    compare : bool
        Read a file that is there already. Otherwise the same name, size and recorded checksum are enough.

    Returns
    -------
    Written
        The version folder, and which files were copied.

    Raises
    ------
    PackError
        If the rule refuses it, or another file is there under one of the names. Nothing was written then.
    OSError, TargetError
        If something cannot be read, written or read back. What was finished before stays and is complete.
    """
    package = require_source(scope, source, name)
    target = package / version
    _clear_leftovers(package, engine.now().timestamp())
    exists = os.path.lexists(target)
    if exists:
        require_plain(scope, target)
        require_same_recipe(recipe, target)
    present, unread = find_present(target, files, compare=compare)

    created = not package.exists()
    work = package / scratch_name(_WORK)
    work.mkdir(parents=True)
    try:
        with open(work / _IN_USE, "wb"):
            staged = work / version
            if exists:
                staged.mkdir()
            else:
                copy_definition(recipe, staged)
            sha256 = None
            if archive is not None:
                sha256 = archive(staged)
                flush(staged / LOG_NAME)
            if exists:
                copied = add_files(target, files, work, present=present)
                if archive is not None:
                    _add_archive(staged, target)
            else:
                copied = add_files(staged, files, work)
            if archive is not None:
                certify(target if exists else staged, engine.now(), sha256)
            if not exists:
                engine.replace(staged, target)
    finally:
        remove_work(work, "delete it yourself")
        if created and package.is_dir() and not any(package.iterdir()):
            package.rmdir()
    return Written(target, (*((ARCHIVE_NAME,) if archive is not None else ()), *copied), present, unread)


def find_present(folder: Path, files: Iterable[NewFile], *, compare: bool = True) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return which files the ``src`` of a version folder has already.

    Parameters
    ----------
    folder : Path
        The version folder.
    files : iterable of NewFile
        The files that it should have.
    compare : bool
        Read them completely. Otherwise one with the same size, for which the recipe or a note there has the same checksum, is not read.

    Returns
    -------
    tuple of two tuples of str
        Those that are there with the same contents, by their paths below ``src``, and which of them were not read.

    Raises
    ------
    PackError
        If another file, a folder or a link has one of the names, or ``saved.toml`` there says that one of them is another file.
    OSError
        If a file cannot be read.
    """
    present, unread, src = [], [], folder / SRC_NAME
    files = list(files)
    if problem := clash(src, [item.note for item in files if item.note is not None]):
        raise PackError(f"{problem}. Nothing was copied")
    noted = {(note.file.casefold(), note.sha256) for note in read_saved(src)[0]} if not compare and (src / SAVED_NAME).is_file() else ()
    for item in files:
        there = src / item.file
        if not os.path.lexists(there):
            ways = [part for part in there.parents if part.is_relative_to(src) and os.path.lexists(part)]
            if blocked := next((part for part in ways if is_reparse_point(part) or not part.is_dir()), None):
                raise PackError(f"{blocked} is in the way of {there}; move it away")
            continue
        if any(is_reparse_point(part) for part in (there, *there.parents) if part.is_relative_to(src)) or not there.is_file():
            raise PackError(f"{there} is a link or a folder, so {item.path.name} cannot be saved there; move it away")

        # The recorded checksum says what both have to be; without one the original is read too. The size tells most others at once.
        same_size = there.stat().st_size == item.path.stat().st_size
        if not compare and same_size and item.sha256 is not None and (item.note is None or (item.file.casefold(), item.sha256) in noted):
            present.append(item.file)
            unread.append(item.file)
            continue
        wanted = item.sha256 or hash_file(item.path)[0]
        found = hash_file(there, task=f"comparing {there.name}")[0] if same_size else "another size"
        if found != wanted:
            raise PackError(
                f"{there} is another file ({found if ' ' in found else 'SHA-256 ' + found}) than {item.path}, and nothing there is replaced. "
                f"Find out which one is right, and move the other away"
            )
        present.append(item.file)
    return tuple(present), tuple(unread)


def add_files(folder: Path, files: Sequence[NewFile], work: Path, *, present: Sequence[str] = ()) -> tuple[str, ...]:
    """Copy files into the ``src`` of a version folder, each finished in *work* and then renamed, and note the downloads in ``saved.toml``.

    Parameters
    ----------
    folder : Path
        The version folder.
    files : sequence of NewFile
        The files.
    work : Path
        A folder on the same disk for what is not finished yet.
    present : sequence of str
        The files that ``find_present`` found: only their notes are added.

    Returns
    -------
    tuple of str
        The files that were copied, by their paths below ``src``.

    Raises
    ------
    PackError
        If a file does not have its recorded checksum, or its copy reads back differently. It is not there then. Also if ``saved.toml``
        cannot be added to.
    OSError, TargetError
        If a file cannot be read or written, or the disk is too small.
    """
    missing = [item for item in files if item.file not in present]
    needed = sum(item.path.stat().st_size for item in missing)
    if needed > shutil.disk_usage(work).free:
        raise no_room(work, f"a copy of {', '.join(item.file for item in missing)}", needed)
    for item in missing:
        half, target = work / scratch_name("file"), folder / SRC_NAME / item.file
        copy_proven(item.path, half, item.sha256, name=item.file)
        target.parent.mkdir(parents=True, exist_ok=True)
        os.rename(half, target)  # On Windows this never replaces a file.

    # A note goes in after its file, so that none names a file that is not there.
    if notes := [item.note for item in files if item.note is not None]:
        try:
            add_notes(folder / SRC_NAME, notes)
        except ValueError as error:
            raise PackError(f"{error}") from error
    return tuple(item.file for item in missing)


def copy_proven(original: Path, copy: Path, sha256: str | None = None, *, name: str | None = None) -> str:
    """Copy a file of any size, flush the copy to the disk, read it back and compare it; nobody can change the original meanwhile.

    On a local drive it is read back from the disk. What a network share returns may come from a memory on the way.

    Parameters
    ----------
    original : Path
        The file.
    copy : Path
        The new file; it is deleted again when it is not the same.
    sha256 : str, optional
        What the original must have.
    name : str, optional
        What the progress calls it; a file in the download cache has no name of its own.

    Returns
    -------
    str
        The SHA-256 of both.

    Raises
    ------
    PackError
        If the original is another file than is recorded, or the copy is not the same.
    OSError, TargetError
        If one cannot be read or written.
    """
    name = name or original.name
    with unchanged(original):
        digest, _ = hash_file(original, copy, task=f"copying {name}")
        if sha256 is not None and digest != sha256:
            copy.unlink()
            raise PackError(
                f"{original} is not the file that is meant: its SHA-256 is {digest}, recorded is {sha256}. It is not copied; move it away or replace it"
            )
        flush(copy)
        if (read := hash_file(copy, task=f"reading {name} back")[0]) != digest:
            copy.unlink()
            raise PackError(
                f"the copy of {original} reads back differently (SHA-256 {read}, written was {digest}), so it was deleted; check the drive of {copy.parent}"
            )
    return digest


# --- supporting helpers ---


def _require_trusted(scope: Scope, folder: Path) -> None:
    """Refuse, in an administrator run, a folder that standard users can change, and say how the files get to an ordinary drive."""
    try:
        scope.require_trusted(folder, "the source")
    except UntrustedLocationError as error:
        raise PackError(
            f"{error}. An administrator run writes only where standard users cannot. For an ordinary external drive keep the downloads in the root "
            f"(gupkg settings set install.keep_sources root), and copy the version folder from a normal shell"
        ) from error


def _recipe_difference(mine: Path, theirs: Path) -> str:
    """Return in what two recipes differ, or an empty text."""
    try:
        one, other = (parse_manifest((folder / MANIFEST_NAME).read_text(encoding="utf-8-sig")) for folder in (mine, theirs))
        if one.unknown or other.unknown:
            same = (mine / MANIFEST_NAME).read_bytes() == (theirs / MANIFEST_NAME).read_bytes()
        else:
            same = one == other
        if not same:
            return f"{MANIFEST_NAME} says something else"
        ours, its = (_local_files(folder / LOCAL_DIR) for folder in (mine, theirs))
    except (OSError, ValueError, ManifestError) as error:
        return f"they cannot be compared: {error}"
    different = sorted(name for name in ours.keys() | its.keys() if ours.get(name) != its.get(name))
    return f"{LOCAL_DIR} differs: {', '.join(different)}" if different else ""


def _local_files(folder: Path) -> dict[str, bytes]:
    """Return the contents of every script of a recipe by its path; what Python compiled beside them does not count."""
    found = {}
    for base, folders, names in os.walk(folder):
        folders[:] = [item for item in folders if item != "__pycache__"]
        found |= {(Path(base) / name).relative_to(folder).as_posix().casefold(): (Path(base) / name).read_bytes() for name in names}
    return found


def _add_archive(staged: Path, target: Path) -> None:
    """Move a proven archive into a version folder that has none, its list first: a list without an archive says nothing false."""
    made, place = archive_of(staged), target / SRC_NAME / ARCHIVE_NAME
    if (theirs := target / LOG_NAME).exists() or is_reparse_point(theirs):
        # A run that was stopped here left the list. Another list belongs to files that somebody else packed.
        if is_reparse_point(theirs) or not same_files(log_or_none(target), log_or_none(staged)):
            raise PackError(f"{theirs} names other files than {ARCHIVE_NAME} has, and nothing there is replaced; move that folder away")
    else:
        os.rename(staged / LOG_NAME, theirs)
    place.parent.mkdir(exist_ok=True)
    if has_archive(target):
        raise PackError(f"{archive_of(target)} appeared meanwhile, and nothing there is replaced")
    os.rename(made, place)


def _clear_leftovers(package: Path, now: float) -> None:
    """Delete the work folders of runs that were stopped while they wrote for this package: they hold only unfinished copies."""
    for entry in package.iterdir() if package.is_dir() else ():
        if _LEFT.fullmatch(entry.name) and entry.is_dir() and not is_reparse_point(entry):
            # While its run goes on, on this computer or on another one, this file cannot be deleted.
            try:
                (entry / _IN_USE).unlink()
                stopped = True
            except FileNotFoundError:
                stopped = now - entry.stat().st_mtime > _STOPPED_AFTER
            except OSError:
                stopped = False
            if not stopped:
                emit(Step(f"{entry} stays, because another run may be writing there", "info"))
                continue
            emit(Step(f"deleting {entry}, which a stopped run left unfinished", "info"))
            remove_work(entry, "delete it yourself")
