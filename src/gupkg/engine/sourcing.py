"""Copy packed versions to a folder source, and find there the files that a version of the root misses (issue 041 sections 3 and 4).

A folder source has the layout of a root: ``<name>\\<version>\\`` with ``pkg.toml``, ``App.files`` and ``src\\App.7z``. So a copy in it is the
folder of the version, and nothing in ``pkg.toml`` changes when it is made.

Usage and API
-------------
``copy_to_source(engine, scope, view, state, source)`` puts one version into a source and says whether it had to. ``find_copy(scope,
name, state)`` returns the folder of a connected source that holds exactly the files of a version. ``list_copies(scope, name, state)`` says
about every source what it has of a version. ``require_outside_roots(target, own)`` refuses a folder that gupkg might clean.

Implementation Approach
-----------------------
Two copies are the same when their file logs name the same files with the same SHA-256; no archive is read for that. A copy is made in
a work folder of the source and renamed when it is complete and its archive was proven against the log, so an interrupted run leaves no
folder that looks like a version. An archive is written directly to the source, never through the local disk. Nothing in a source is
ever overwritten or deleted.

A new copy gets a certificate beside its archive (``gupkg.engine.certificate``), because it was read back completely. Only an explicit check adds
one to a copy that is there already, or takes one away from a copy that turns out to be damaged.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..catalog.local import DATA_DIR_NAME, canonical_path, is_inside, is_reparse_point, manifest_text_hash
from ..catalog.stores import read_index
from ..distcopy import copy_definition
from ..model.scope import Scope
from ..model.state import PackageView, VersionState
from ..model.version import ARCHIVE_NAME, MANIFEST_NAME
from ..payload import archive_of, has_archive
from ..report.events import Step, Warning, emit
from ..selfmgmt.elevation import UntrustedLocationError
from ..services.safepath import is_connected, remove_tree
from ..services.unpack.sevenzip import DEFAULT_PACK_LEVEL, SevenZip, SevenZipError
from .certificate import Certificate, certify, is_intact, read_certificate, revoke
from .context import Engine, require_trusted_tools
from .filelog import LOG_NAME, FileLogError, FileRecord, read_log
from .packed import DamagedArchive, PackError, pack_app, prove
from .portable import scratch_name


def copy_to_source(
    engine: Engine, scope: Scope, view: PackageView, state: VersionState, source: Path, as_version: str | None = None, level: str = DEFAULT_PACK_LEVEL,
    check: bool = False,
) -> bool:
    """Copy one version with its files into the folder *source*; the version in the root stays as it is.

    Parameters
    ----------
    engine : Engine
        The machine and its 7-Zip.
    scope : Scope
        The scope of the run; in system mode the source must be a folder that only administrators can change.
    view : PackageView
        The package.
    state : VersionState
        The version, which has an ``App`` or an ``App.7z``.
    source : Path
        The folder of the source.
    as_version : str, optional
        Another version name for the copy, for files that were changed on purpose.
    level : str
        The name of one of ``PACK_LEVELS``. An ``App.7z`` that is there already is copied as it is.
    check : bool
        Read a copy that is there already completely: its checksum is compared with its certificate, or it is proven and certified.

    Returns
    -------
    bool
        ``False`` when the source has the same files already.

    Raises
    ------
    PackError
        If the source is not connected, inside a root or holds other files under this version, or the version cannot be packed. The
        source is then as it was.
    """
    name, version = view.name.rsplit("/", 1)[-1], as_version or state.name
    package, target = source / name, source / name / version
    if not is_connected(source):
        raise PackError(f"the drive or network share of {source} is not connected")
    require_outside_roots(package, scope.root)
    if is_reparse_point(package):
        raise PackError(f"{package} is a link; refusing to write through it")
    scope.require_trusted(next(folder for folder in (package, *package.parents) if folder.exists()), "the source")

    # The same version with the same files is there already. Other files under one number would make it mean two things.
    if os.path.lexists(target):
        log = _log_of(state.path)
        if _same_files(_log_of(target), log):
            if check:
                _check_copy(engine, target, log)
            else:
                _require_copy(engine, target, log)
            if manifest_text_hash(target / MANIFEST_NAME) != state.pkg_toml_sha256:
                emit(Warning(f"{target} has the same files but another pkg.toml, which stays; move that folder away to copy yours"))
            return False
        raise PackError(
            f"{target} exists and holds other files, or no file log says that they are the same. gupkg never overwrites a packed version; "
            f"`--as {version}.local.1` copies this one under a number of its own"
        )

    # Make the copy beside its final place, so that one rename finishes it.
    created = not package.exists()
    work = package / scratch_name(".pack")
    work.mkdir(parents=True)
    try:
        staged = work / version
        copy_definition(state.path, staged)
        if state.packed:
            log = _log_of(state.path)
            emit(Step(f"copying {ARCHIVE_NAME} of {view.name} {state.name} to {source}"))
            made = archive_of(staged)
            made.parent.mkdir()
            shutil.copyfile(archive_of(state.path), made)
            require_trusted_tools(engine, engine.seven_zip_path())
            if log is not None:
                prove(SevenZip(engine.system, engine.seven_zip_path()), made, log)
        else:
            pack_app(engine, view.path, view.name, state, view.local.kept, into=staged, level=level)
        if (state.path / LOG_NAME).is_file():
            shutil.copyfile(state.path / LOG_NAME, staged / LOG_NAME)
        if not state.packed or log is not None:
            certify(staged, engine.now())
        engine.replace(staged, target)
    except (OSError, SevenZipError, DamagedArchive) as error:
        raise PackError(f"{view.name} {state.name} was not copied to {source}: {error}") from error
    finally:
        remove_tree(work)
        if created and package.is_dir() and not any(package.iterdir()):
            package.rmdir()
    return True


def prove_copy(engine: Engine, folder: Path, state: VersionState) -> None:
    """Read the archive in a source completely and require that it holds the files of a version.

    Parameters
    ----------
    engine : Engine
        The machine and its 7-Zip.
    folder : Path
        The version folder in the source, as ``find_copy`` returned it.
    state : VersionState
        The version in the root.

    Raises
    ------
    PackError
        If it does not, or cannot be read.
    """
    _require_copy(engine, folder, _log_of(state.path) or {}, full=True)


def find_copy(scope: Scope, name: str, state: VersionState, without: Sequence[Path] = ()) -> Path | None:
    """Return the folder of a connected source that has exactly the files of a version, as their file logs say.

    Parameters
    ----------
    scope : Scope
        The scope of the run, with its sources in order.
    name : str
        The package.
    state : VersionState
        The version in the root. Without a file log nothing can be said to be the same.
    without : sequence of Path
        Version folders that turned out to be damaged.

    Returns
    -------
    Path or None
        The version folder in the first source that has it.
    """
    log = _log_of(state.path)
    if log is None:
        return None
    for source in scope.stores:
        folder = source / name.rsplit("/", 1)[-1] / state.name
        if folder in without or not has_archive(folder) or is_reparse_point(folder) or is_reparse_point(folder.parent):
            continue
        try:
            for path in (folder, archive_of(folder).parent, archive_of(folder)):
                scope.require_trusted(path, "the source")
        except UntrustedLocationError:
            continue
        if _same_files(_log_of(folder), log):
            return folder
    return None


@dataclass(frozen=True)
class SourceCopy:
    """What one source has of a version.

    Methods
    -------
    to_data
        Return the facts for ``--json``.

    Attributes
    ----------
    source : str
        The name of the source.
    folder : Path
        The version folder in it.
    kind : str
        ``same`` (the same files), ``other`` (something else under the number, or not known to be the same) or ``offline``.
    certified : str, optional
        When the packing was proven to be correct, by a certificate that fits the archive and its list; ``None`` without one.
    renamed : bool
        Whether the source has the files under another version number.
    why : str
        What is wrong with it, or why it is not certified.
    """

    source: str
    folder: Path
    kind: str
    certified: str | None = None
    renamed: bool = False
    why: str = ""

    def to_data(self) -> dict[str, Any]:
        """Return the facts for ``--json``.

        Returns
        -------
        dict
            The fields, with the folder as text.
        """
        return {"source": self.source, "folder": str(self.folder), "kind": self.kind, "certified": self.certified, "why": self.why or None}


def list_copies(scope: Scope, name: str, state: VersionState) -> tuple[SourceCopy, ...]:
    """Say about every folder source what it has of a version; no archive is read.

    Parameters
    ----------
    scope : Scope
        The scope of the run, with its sources in order.
    name : str
        The package.
    state : VersionState
        The version in the root.

    Returns
    -------
    tuple of SourceCopy
        The copies in the order of the sources. A connected source without the version is left out; one that is not connected never is.
    """
    log, short = _log_of(state.path), name.rsplit("/", 1)[-1]
    found: list[SourceCopy] = []
    for source in scope.stores:
        place, package = scope.source_name(source), source / short
        try:
            folders = sorted(item for item in package.iterdir() if item.is_dir() and not item.name.startswith(".")) if package.is_dir() else []
        except OSError as error:
            found.append(SourceCopy(place, package, "other", why=f"{package} cannot be read: {error}"))
            continue
        for folder in folders:
            own = folder.name.casefold() == state.name.casefold()
            why = _why_no_copy(scope, folder, log)
            if why is None:
                proof = read_certificate(folder)
                known = isinstance(proof, Certificate)
                found.append(SourceCopy(place, folder, "same", proof.time.isoformat() if known else None, not own, "" if known else proof))
            elif own:
                found.append(SourceCopy(place, folder, "other", why=why))

    # Of a drive that is away only the notes of the last look are here.
    notes = read_index(scope) if scope.offline_stores else {}
    for source in scope.offline_stores:
        place = scope.source_name(source)
        held = next((items for package, items in notes.get(place, {}).items() if package.casefold() == short.casefold()), [])
        had = f"it had {state.name} when it was last read" if state.name.casefold() in (item.casefold() for item in held) else f"{state.name} was not seen in it"
        found.append(SourceCopy(place, source / short / state.name, "offline", why=f"not connected, so not checked; {had}"))
    return tuple(found)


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


# --- supporting helpers ---


def _why_no_copy(scope: Scope, folder: Path, log: dict[str, FileRecord] | None) -> str | None:
    """Return why the version folder of a source is no copy of the files of *log*, or ``None`` when it is one."""
    if is_reparse_point(folder) or is_reparse_point(folder.parent):
        return f"{folder} is a link and is not followed"
    if not has_archive(folder):
        return f"{folder} has no {ARCHIVE_NAME}, so whether it has the same files is not known"
    try:
        for path in (folder, archive_of(folder).parent, archive_of(folder)):
            scope.require_trusted(path, "the source")
    except UntrustedLocationError as error:
        return str(error)
    theirs = _log_of(folder)
    if log is None or theirs is None:
        return f"{folder} has this version, but without a list of files on both sides it is not known to be the same"
    return None if _same_files(theirs, log) else f"{folder} has other files under this version number"


def _check_copy(engine: Engine, folder: Path, log: dict[str, FileRecord]) -> None:
    """Read all of a copy: compare its checksum with its certificate, or prove it and write one; a damaged copy loses its certificate."""
    proof = read_certificate(folder)
    try:
        if isinstance(proof, Certificate) and is_intact(folder, proof):
            emit(Step(f"{archive_of(folder)} is unchanged since it was certified", "ok"))
            return
    except OSError as error:
        raise PackError(f"{archive_of(folder)} cannot be read: {error}") from error
    try:
        _require_copy(engine, folder, log, full=True)
    except PackError:
        with suppress(OSError):
            revoke(folder)
        raise
    try:
        certify(folder, engine.now())
    except OSError as error:
        raise PackError(f"{folder} is a good copy, but its certificate could not be written: {error}") from error
    emit(Step(f"{archive_of(folder)} was packed correctly, and is certified now", "ok"))


def _require_copy(engine: Engine, folder: Path, log: dict[str, FileRecord], *, full: bool = False) -> None:
    """Require that the archive in *folder* holds the files of *log*; without *full* only its table of contents is read."""
    archive = archive_of(folder)
    if not has_archive(folder):
        raise PackError(f"{folder} has a list of the files but has no {ARCHIVE_NAME}; move that folder away, and pack again to make the copy")
    require_trusted_tools(engine, engine.seven_zip_path())
    try:
        prove(SevenZip(engine.system, engine.seven_zip_path()), archive, log, listing_only=not full)
    except (OSError, SevenZipError, DamagedArchive) as error:
        raise PackError(f"{archive} is damaged, so it is no copy: {error}. Move {folder} away, and pack again to make a new one") from error


def _log_of(folder: Path) -> dict[str, FileRecord] | None:
    """Return the file log of a version folder, or ``None`` when there is none that can be read."""
    try:
        return read_log(folder)
    except (OSError, FileLogError):
        return None


def _same_files(one: dict[str, FileRecord] | None, other: dict[str, FileRecord] | None) -> bool:
    """Return whether two logs name the same files with the same contents."""
    if one is None or other is None:
        return False
    first, second = ({path.casefold(): item.sha256 for path, item in log.items()} for log in (one, other))
    return first == second
