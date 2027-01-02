"""Copy packed versions to a local source or under a name of their own, and find in a source the files that a version of the root misses.

A local source has the layout of a root: ``<name>\\<version>\\`` with ``pkg.toml``, ``App.files`` and ``src\\App.7z``. So a copy in it is the
folder of the version, and nothing in ``pkg.toml`` changes when it is made.

Usage and API
-------------
``copy_to_source(engine, scope, view, state, source)`` puts one version into a source and says whether it had to.
``copy_archive(engine, view, state, staged)`` copies a packed version into a new folder.
``copy_in_root(...)`` makes a version of the user's own beside the old one. ``find_raw(...)`` and ``prove_raw(...)`` do for the file that
``App`` is made from what ``find_copy(...)`` and ``prove_copy(...)`` do for an archive, and ``find_changed(...)`` and ``prove_own(...)`` for a
version of the user's own that has the changed files. ``find_copy(scope,
name, state)`` returns the folder of a connected source that holds exactly the files of a version. ``list_copies(scope, name, state)`` says
about every source what it has of a version.

Implementation Approach
-----------------------
Two copies are the same when their file lists name the same files with the same SHA-256; no archive is read for that. An archive is
written directly to the source, never through the local disk. ``gupkg.engine.sourcefolder`` has the rule for writing there: nothing in a
source is ever replaced, and an interrupted run leaves nothing that looks like a version.

A version of the user's own (``--as``) has the recipe of the old one without ``[source]`` and ``[[prepare]]``, because its archive is the
finished program. Paths that the package persists in this root are written into it, so that it means the same in another one.

A new copy gets a certificate beside its archive (``gupkg.engine.certificate``), because it was read back completely. Only an explicit check adds
one to a copy that is there already, or takes one away from a copy that turns out to be damaged.
"""

from __future__ import annotations

import os
import shutil
import tomllib
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ..catalog.local import DATA_DIR_NAME, is_reparse_point
from ..catalog.stores import read_index
from ..distcopy import copy_definition
from ..model.manifest import parse_manifest
from ..model.scope import Scope
from ..model.state import PackageFiles, PackageView, VersionState, plain_path
from ..model.version import ARCHIVE_NAME, MANIFEST_NAME, command_name
from ..payload import archive_of, has_archive
from ..report.events import Step, emit
from ..selfmgmt.elevation import UntrustedLocationError
from ..services.artifact import hash_file, unchanged
from ..services.http import file_digest
from ..services.safepath import remove_tree
from ..services.target import TargetError
from ..services.unpack import LOCAL_ARCHIVE_LIMITS, UnpackError, UnpackPlan, unpack_artifact
from ..services.unpack.sevenzip import DEFAULT_PACK_LEVEL, SevenZip, SevenZipError
from ..services.workfolder import remove_work
from ..system.diskflush import flush
from ..tomlio import dumps_tables, read_toml
from .certificate import Certificate, certify, is_intact, read_certificate, revoke
from .context import Engine, require_trusted_tools, require_work_folder
from .filelog import LOG_NAME, FileRecord, compare_app, is_disposable, may_have_accepted_files, read_log, same_files, scan_app, settled_log, skipped_paths, write_log
from .ownversions import find_own
from .packed import DamagedArchive, PackError, edited_markers, follow_log, other_files, pack_app, prove, require_installed_files, takes_present_files, warn_about_long_paths
from .places import find_places, log_or_none
from .portable import marker_paths, scratch_name
from .sourcefolder import require_plain, require_same_recipe, require_source, write_version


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
        A version name of its own for the copy: the files are taken as they are now.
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
        If the source is not connected, inside a root or holds other files under this version, the version cannot be packed, or an own version
        has the same files already. The
        source is then as it was. Also if another connected source or the root has an archive of other files under this version.
    """
    package, version = require_source(scope, source, view.name), as_version or state.name
    name, target = package.name, package / version

    # A copy under a name of its own is a new version. Under the old name only the files that the name stands for are copied.
    if as_version is not None:
        _require_free(as_version, target, view.path / version, *(item / name / version for item in scope.stores))
        _require_new(scope, view, state)
    else:
        log, skip = _files_to_copy(view, state, scope.stores), skipped_paths(state.manifest, view.local.kept)

        # The same version with the same files is there already. Other files under one number would make it mean two things.
        require_plain(scope, target)
        theirs = log_or_none(target)
        if has_archive(target) or theirs is not None:
            if not same_files(theirs, log, skip):
                raise other_files(target, view.name, state, view.local.kept, scope.stores)
            require_same_recipe(state.path, target)
        if has_archive(target):
            require_good_copy(engine, target, theirs, full=check)
            return False
        if state.packed and state.populated and not same_files(log_or_none(state.path), log, skip):
            raise other_files(state.path, view.name, state, view.local.kept, scope.stores)
        for other in (item / name / state.name for item in scope.stores):
            if has_archive(other) and None not in (log, theirs := log_or_none(other)) and not same_files(theirs, log, skip):
                raise other_files(other, view.name, state, view.local.kept, scope.stores)

    def _pack(staged: Path) -> str | None:
        """Fill the unfinished folder; the list in the root then names the same files, so that the copy is recognised."""
        sha256 = _fill(engine, view, state, staged, level, own=as_version is not None)
        # A list that was made with an archive in the root stays.
        if as_version is None and (not has_archive(state.path) or log_or_none(state.path) is None):
            follow_log(state.path, read_log(staged), takes_present_files(view.name, state))
        return sha256

    try:
        write_version(engine, scope, source, view.name, state.path, version, archive=_pack)
    except (OSError, SevenZipError, TargetError, UnpackError, DamagedArchive) as error:
        raise PackError(f"{view.name} {state.name} was not copied to {source}: {error}") from error
    return True


def copy_in_root(engine: Engine, scope: Scope, view: PackageView, state: VersionState, version: str, level: str = DEFAULT_PACK_LEVEL) -> Path:
    """Pack the files of a version as they are now into a new version folder of the same package; the old one stays as it is.

    Parameters
    ----------
    engine : Engine
        The machine and its 7-Zip.
    scope : Scope
        The scope of the run, with its sources.
    view : PackageView
        The package.
    state : VersionState
        The version, which has an ``App`` or an ``App.7z``.
    version : str
        The name of the new version.
    level : str
        The name of one of ``PACK_LEVELS``.

    Returns
    -------
    Path
        The new version folder.

    Raises
    ------
    PackError
        If the version exists here or in a connected source, an own version has the same files already, or they cannot be packed. Nothing is
        kept then.
    """
    target, short = view.path / version, view.name.rsplit("/", 1)[-1]
    _require_free(version, target, *(source / short / version for source in scope.stores))
    _require_new(scope, view, state)
    work = require_work_folder(engine, view.path / DATA_DIR_NAME / "work") / scratch_name("pack-as")
    try:
        work.mkdir()
        copy_definition(state.path, work / version)
        _fill(engine, view, state, work / version, level, own=True)
        engine.replace(work / version, target)
    except (OSError, SevenZipError, TargetError, UnpackError, DamagedArchive) as error:
        raise PackError(f"{view.name} {state.name} was not packed as {version}: {error}") from error
    finally:
        remove_work(work)
    return target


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
    _require_copy(engine, folder, log_or_none(state.path) or {}, full=True)


def require_good_copy(engine: Engine, folder: Path, log: dict[str, FileRecord], *, full: bool) -> None:
    """Require that the archive of a version folder in a source holds the files of its list.

    Parameters
    ----------
    engine : Engine
        The machine and its 7-Zip.
    folder : Path
        The version folder in the source.
    log : dict of str to FileRecord
        The list beside the archive.
    full : bool
        Read all of the archive and compare it with its certificate, or prove it and write one. Otherwise only its table of contents is read.

    Raises
    ------
    PackError
        If the archive is damaged or cannot be read. A certificate that turned out to be wrong is removed.
    """
    (_check_copy if full else _require_copy)(engine, folder, log)


def find_copy(scope: Scope, name: str, state: VersionState) -> Path | None:
    """Return the folder of a connected source that has exactly the files of a version, as their file lists say.

    An archive that may be unpacked because its ``pkg.toml`` is the same does not count: it is no reason to delete these files.

    Parameters
    ----------
    scope : Scope
        The scope of the run, with its sources in order.
    name : str
        The package.
    state : VersionState
        The version in the root. Without a file list nothing can be said to be the same.

    Returns
    -------
    Path or None
        The version folder in the first source that has it.
    """
    log = log_or_none(state.path)
    if log is None or state.manifest is None:
        return None
    for place in find_places(scope, name, state.name, state.manifest.source, folder=state.path).items:
        if place.kind == "archive" and place.source is not None and not place.refused and same_files(log_or_none(place.folder), log):
            return place.folder
    return None


def find_changed(scope: Scope, view: PackageView, state: VersionState) -> Path | None:
    """Return the ``VERSION.local.N`` that saves an ``App`` whose files were changed, or may have been.

    Parameters
    ----------
    scope : Scope
        The scope of the run, with its sources in order.
    view : PackageView
        The package.
    state : VersionState
        The version in the root, which has an ``App``.

    Returns
    -------
    Path or None
        The version folder, in the root or in a source, as ``find_own`` found it. ``None`` also when nothing changed: such an ``App`` can come
        back as the version that it is, or it is the only one.
    """
    kept = view.local.kept
    own = find_own(view.name, state, kept, scope.stores)
    if own is None or edited_markers(state, kept):
        return own
    log = log_or_none(state.path)
    suspected = not state.packed and may_have_accepted_files(view.path, view.name, state.name, state.manifest)
    changed = log is None or suspected or not same_files(log, log_or_none(own), skipped_paths(state.manifest, kept))
    return own if changed and not is_disposable(state.name) else None


def prove_own(engine: Engine, folder: Path) -> None:
    """Read the archive of an own version completely and require that it holds the files of its list.

    Parameters
    ----------
    engine : Engine
        The machine and its 7-Zip.
    folder : Path
        The version folder, as ``find_changed`` returned it.

    Raises
    ------
    PackError
        If it does not, cannot be read, or is in a source that an administrator run does not use.
    """
    if why := why_untrusted(engine.scope, folder, archive_of(folder).parent, archive_of(folder), folder / MANIFEST_NAME, folder / LOG_NAME):
        raise PackError(f"{folder} has the same files, but is not used: {why}")
    _require_copy(engine, folder, log_or_none(folder) or {}, full=True)


def why_untrusted(scope: Scope, *paths: Path) -> str | None:
    """Return why an administrator run does not use paths of a source.

    Parameters
    ----------
    scope : Scope
        The scope of the run.
    *paths : Path
        Files and folders.

    Returns
    -------
    str or None
        The reason for the first of them that standard users can change; always ``None`` for a user.
    """
    try:
        for path in paths:
            scope.require_trusted(path, "the source")
    except UntrustedLocationError as error:
        return str(error)
    return None


def find_raw(scope: Scope, name: str, state: VersionState) -> dict[str, list[Path]]:
    """Return where the files of a recipe are in the ``src`` of this version, here and in the connected sources.

    Parameters
    ----------
    scope : Scope
        The scope of the run.
    name : str
        The package.
    state : VersionState
        The version in the root.

    Returns
    -------
    dict of str to list of Path
        The copies of each file that there is, by its name in the recipe (its address when it has no name). A file without a download checksum
        in the recipe is left out, and so is everything for an installer that runs, because what it does may change. No file is read.
    """
    source = state.manifest.source if state.manifest is not None else None
    if source is None or source.runs_installer:
        return {}
    # The main file is looked for without the others: when one of them is missing, nothing but an archive is a place for App.
    main = find_places(scope, name, state.name, replace(source, extra=()), folder=state.path).items if source.populate == "download" and source.sha256 else ()
    extra = find_places(scope, name, state.name, source, folder=state.path).extra if source.extra else {}
    files = {**({source.file or source.download_url: main} if main else {}), **extra}
    found = {file: [item.path for item in items if item.kind == "file" and not item.refused] for file, items in files.items()}
    return {file: paths for file, paths in found.items() if paths}


def prove_raw(scope: Scope, name: str, state: VersionState) -> list[Path]:
    """Read copies of each file that no vendor offers until one, with its data files, has the download checksums of the recipe.

    Parameters
    ----------
    scope : Scope
        The scope of the run.
    name : str
        The package.
    state : VersionState
        The version in the root.

    Returns
    -------
    list of Path
        One good copy of each.

    Raises
    ------
    PackError
        If one of the files has no good copy any more. It names all of those.
    """
    source, found, good, problems = state.manifest.source, find_raw(scope, name, state), [], []
    main = (source.sha256, source.installer.files if source.installer is not None else {})
    wanted = {source.file or source.download_url: main, **{item.file: (item.sha256, {}) for item in source.extra}}
    for file in source.drive_files:
        # A drive that is pulled out in between does not spoil the copy in the next place.
        sha256, beside = wanted[file]
        copy = next((path for path in found.get(file, ()) if _has_checksums(path, sha256, beside)), None)
        if copy is not None:
            good.append(copy)
        elif file in found:
            problems.append(f"{' and '.join(map(str, found[file]))} cannot be read or does not have the download checksum of {MANIFEST_NAME}")
        else:
            problems.append(f"{file}, which it is made from, is not there any more")
    if problems:
        raise PackError("; ".join(problems))
    return good


def _has_checksums(path: Path, sha256: str, beside: Mapping[str, str]) -> bool:
    """Return whether a file and its data files can be read and have their checksums."""
    with suppress(OSError):
        return all(file_digest(file)[0] == digest.lower() for file, digest in {path: sha256, **{path.parent / item: digest for item, digest in beside.items()}}.items())
    return False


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
    """Say about every local source what it has of a version; no archive is read.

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
    log, short = log_or_none(state.path), name.rsplit("/", 1)[-1]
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


def copy_archive(engine: Engine, view: PackageView, state: VersionState, staged: Path) -> str:
    """Copy the ``App.7z`` of a version into an unfinished folder, and prove there that it has the files of the list.

    Parameters
    ----------
    engine : Engine
        The machine and its 7-Zip.
    view : PackageView
        The package.
    state : VersionState
        The version, which has an ``App.7z``.
    staged : Path
        The folder, which gets ``src\\App.7z`` and ``App.files``.

    Returns
    -------
    str
        The SHA-256 of the archive.

    Raises
    ------
    OSError, TargetError, SevenZipError, UnpackError, DamagedArchive
        If it cannot be copied, or the copy does not have these files.
    """
    log, original, made = log_or_none(state.path), archive_of(state.path), archive_of(staged)
    emit(Step(f"copying {ARCHIVE_NAME} of {view.name} {state.name}"))
    made.parent.mkdir()
    with unchanged(original):
        sha256, _ = hash_file(original, made)
    flush(made)

    # Reading the whole archive back applies its own checksums to every byte, so that the copy is not read a second time for its SHA-256.
    require_trusted_tools(engine, engine.seven_zip_path())
    if log is not None:
        prove(SevenZip(engine.system, engine.seven_zip_path()), made, log)
        shutil.copyfile(state.path / LOG_NAME, staged / LOG_NAME)
    else:
        # Nothing says what the archive should hold, so its own checksums are the only test. Unpacking applies them to every file.
        emit(Step(f"{state.path} has no file list, so its {ARCHIVE_NAME} is unpacked once to make one"))
        contents = staged.parent / "contents"
        unpack_artifact(
            engine.system, made, contents, UnpackPlan(kind="7z"), seven_zip=engine.seven_zip_path(), limits=LOCAL_ARCHIVE_LIMITS,
        )
        write_log(staged, log := scan_app(contents))
        remove_tree(contents)
    warn_about_long_paths(view.path, log)
    return sha256


# --- supporting helpers ---


def _require_free(version: str, *folders: Path) -> None:
    """Refuse a name for ``--as`` that the root or a connected source has already: it would mean two sets of files."""
    for folder in folders:
        if os.path.lexists(folder):
            raise PackError(f"{folder} exists already, so --as {version} is refused; choose another number")


def _require_new(scope: Scope, view: PackageView, state: VersionState) -> None:
    """Refuse a second archive of the same files under another number. A source that standard users can change does not count."""
    own = find_own(view.name, state, view.local.kept, [source for source in scope.stores if why_untrusted(scope, source) is None], full=True)
    if own is not None:
        name = command_name(view.name)
        raise PackError(
            f"the files of {view.name} {state.name} are version {own.name} already ({own}), so no second archive is made. To use it: "
            f"`gupkg switch {name} {own.name}`. To copy it to a source: `gupkg pkg pack {command_name(view.name, own.name)} -o SOURCE`. "
            f"If its {ARCHIVE_NAME} is damaged, move {own} away and run this command again"
        )


def _files_to_copy(view: PackageView, state: VersionState, sources: Sequence[Path]) -> dict[str, FileRecord] | None:
    """Return the log of the files that a version stands for, ``None`` when there is none; refuse a vendor's version with changed files."""
    if not takes_present_files(view.name, state):
        require_installed_files(view.path, view.name, state, view.local.kept, sources=sources)
    elif state.populated:
        # The version is what its files are now, so a change since the last list counts.
        skip = skipped_paths(state.manifest, view.local.kept)
        log = settled_log(view.path, state.name, skip)[0]
        return scan_app(state.path / "App", skip) if log is None or compare_app(state.path / "App", log, skip) else log
    return log_or_none(state.path)


def _fill(engine: Engine, view: PackageView, state: VersionState, staged: Path, level: str, *, own: bool) -> str | None:
    """Add to the folder *staged* a complete archive, which was read back, and the list of its files; return the SHA-256 when it is known.

    A version of the user's *own* gets the files of ``App`` as they are now, and a recipe that says so.
    """
    if state.packed and not (own and state.populated):
        sha256 = copy_archive(engine, view, state, staged)
    else:
        sha256 = None
        pack_app(engine, view.path, view.name, state, view.local.kept, into=staged, level=level, as_is=own)
    if own:
        _write_own_recipe(staged / MANIFEST_NAME, view.local.kept, _changed_markers(state, view.local.kept) if state.populated else {})
    return sha256


def _changed_markers(state: VersionState, kept: PackageFiles) -> dict[str, str | None]:
    """Return the text of every marker of ``App`` that is not what the recipe writes, ``None`` for a deleted one; refuse what a recipe cannot hold."""
    names = marker_paths(state.manifest, kept.persisted(state.manifest))
    found: dict[str, str | None] = {name: None for name in names if not os.path.lexists(state.path / "App" / name)}
    for path in edited_markers(state, kept):
        if path.is_dir() and not is_reparse_point(path):
            raise PackError(
                f"{path} is a folder, but {state.path / MANIFEST_NAME} names it in `[portable] markers`, so its files would not be packed. "
                f"Take it out of that list and pack again"
            )
        try:
            if is_reparse_point(path):
                raise ValueError("it is a link")
            text = path.read_bytes().decode("utf-8")
            if tomllib.loads(dumps_tables({"text": text})) != {"text": text}:
                raise ValueError("it holds characters that cannot be written there")
        except (OSError, ValueError) as error:
            raise PackError(
                f"{path} is a marker of the portable program, which an archive does not hold, and its text cannot be written into the new "
                f"{MANIFEST_NAME}: {error}. Move that file away or make it a UTF-8 text, and pack again"
            ) from error
        found[plain_path(path.relative_to(state.path / "App").as_posix())] = text
    return found


def _write_own_recipe(path: Path, kept: PackageFiles, markers: Mapping[str, str | None]) -> None:
    """Take ``[source]`` and ``[[prepare]]`` out of a copied ``pkg.toml``; add the paths that the package persists, and *markers* as they are now."""
    data = {key: value for key, value in read_toml(path).items() if key not in ("source", "prepare")}
    persist = list(data.get("portable", {}).get("persist", []))
    known = {plain_path(item).casefold() for item in persist}
    persist += [item for item in kept.persist if plain_path(item).casefold() not in known]
    if persist:
        data["portable"] = {**data.get("portable", {}), "persist": persist}
    if markers:
        named = [item if isinstance(item, dict) else {"path": item} for item in data["portable"]["markers"]]
        named = [{**item, "content": markers[plain]} if (plain := plain_path(item["path"])) in markers else item for item in named]
        named = [item for item in named if item.get("content", "") is not None]
        data["portable"] = {**{key: value for key, value in data["portable"].items() if key != "markers"}, **({"markers": named} if named else {})}

    # Nobody could install a version with a recipe that gupkg cannot read, so that is noticed here.
    text = dumps_tables(data)
    parse_manifest(text)
    path.write_bytes(text.encode("utf-8"))


def _why_no_copy(scope: Scope, folder: Path, log: dict[str, FileRecord] | None) -> str | None:
    """Return why the version folder of a source is no copy of the files of *log*, or ``None`` when it is one."""
    if is_reparse_point(folder) or is_reparse_point(folder.parent):
        return f"{folder} is a link and is not followed"
    if not has_archive(folder):
        return f"{folder} has no {ARCHIVE_NAME}, so whether it has the same files is not known"
    if why := why_untrusted(scope, folder, archive_of(folder).parent, archive_of(folder)):
        return why
    theirs = log_or_none(folder)
    if log is None or theirs is None:
        return f"{folder} has this version, but without a list of files on both sides it is not known to be the same"
    return None if same_files(theirs, log) else f"{folder} has other files under this version number"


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
