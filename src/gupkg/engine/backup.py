"""Run ``gupkg pkg backup``: copy versions and what their ``App`` is made from to a source, and with ``--move`` free the space in the root.

Usage and API
-------------
``backup_versions(engine, scope, view, version, source, move)`` copies one version of a package, or every one that has something, and returns
a ``PackageResult``. ``plan_backup(scope, view, version, source, move)`` says what that would do as the steps of a plan. ``read_src(state)``
lists the files in the ``src`` of a version with their recorded checksums.

Implementation Approach
-----------------------
What is copied is the recipe and everything in ``src``. Raw files that are missing there are fetched first and go to the source only.
``gupkg.engine.sourcefolder`` does the writing, so nothing in the source is ever replaced.

``--move`` holds every original from before it is read until all copies are known to be the same, so nobody can change one meanwhile. Only
then is the first one deleted. Before that the same questions are asked that an installation asks later: a file that is in the source and would
not be found or not be used there is no copy. Nothing else in the root is touched: its recipe, its file list and ``App`` stay. Only a packed
version without a file list gets the one that was made from its archive.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path

from ..catalog.local import is_reparse_point
from ..core import format_bytes, write_bytes_atomic
from ..model.checksum import ChecksumError
from ..model.manifest import Source
from ..model.plan import EXIT_FAILED, PackageResult, PlanStep
from ..model.scope import Scope
from ..model.state import PackageView, VersionState
from ..model.version import ARCHIVE_NAME, CERTIFICATE_NAME, MANIFEST_NAME, SAVED_NAME, SRC_NAME, command_name
from ..payload import RawFile, SavedFile, SrcFile, archive_of, clash, drop_empty_src, extra_files, files_in, has_archive, name_in_src, raw_files, read_saved
from ..redact import redact_url
from ..report.events import Step, Warning, emit
from ..services.artifact import fetch_artifact, hash_file, unchanged
from ..services.http import HttpError
from ..services.safepath import remove_tree
from ..services.target import TargetError
from ..services.unpack import UnpackError
from ..services.unpack.sevenzip import SevenZipError
from .context import Engine
from .filelog import LOG_NAME, same_files
from .packed import DamagedArchive, PackError, and_back
from .places import Place, find_places, log_or_none, why_foreign
from .planner import PlanError, needs_app, require_known_active
from .receipts import read_receipt, receipt_checksum
from .sourcefolder import NewFile, Written, require_plain, require_same_recipe, require_source, write_version
from .sourcing import copy_archive, require_good_copy

# What can go wrong with one version while the others are still copied.
_FAILURES = (ChecksumError, DamagedArchive, HttpError, OSError, PackError, SevenZipError, TargetError, UnpackError)


@dataclass(frozen=True)
class SrcContent:
    """What a version has in its ``src``.

    Attributes
    ----------
    files : tuple of NewFile
        Every file but those of gupkg, with the checksum that the recipe or a note records for it.
    absent : tuple of RawFile
        The files of the recipe that are not there.
    notes : tuple of SavedFile
        The notes of ``saved.toml``.
    unread_notes : bool
        Whether ``saved.toml`` has something that is no note.
    """

    files: tuple[NewFile, ...]
    absent: tuple[RawFile, ...]
    notes: tuple[SavedFile, ...] = ()
    unread_notes: bool = False


def backup_versions(engine: Engine, scope: Scope, view: PackageView, version: str | None, source: Path, move: bool) -> PackageResult:
    """Copy one version of a package, or every one that has something to copy, into a source.

    Parameters
    ----------
    engine : Engine
        The machine.
    scope : Scope
        The scope of the run.
    view : PackageView
        The package.
    version : str, optional
        The version; with *move* and without a name, those that are neither active nor waiting to be activated.
    source : Path
        The folder of the source.
    move : bool
        Delete from ``src`` in the root what is in the source then.

    Returns
    -------
    PackageResult
        ``moved``, ``copied``, ``unchanged`` when the source had everything, or a failure that names each version that was not copied.

    Raises
    ------
    PlanError
        If the package is gupkg itself, or the named version does not exist or may not be moved.
    """
    place, done, failed, warnings = scope.source_name(source), [], [], []
    chosen, left = _choose(view, version, move)
    if left and not chosen:
        # Somebody who asked for a copy must not take this for one.
        failed.append(_only_left(view, left, place))
        emit(Warning(failed[-1]))
    for state in chosen:
        try:
            done.append(_back_up(engine, scope, view, state, source, move))
        except _FAILURES as error:
            failed.append(f"{view.name} {state.name} was not {'moved' if move else 'copied'} to {place}: {error}")
            emit(Warning(failed[-1]))
    for state, written, deleted in done:
        name = command_name(view.name, state.name)
        if not (has_archive(written.folder) or _raw(state)):
            warnings.append(f"what {place} has of {view.name} {state.name} is no program and nothing to make it from; to copy the program: gupkg pkg pack {name} -o {place}")
            emit(Warning(warnings[-1]))
        if deleted and not state.populated:
            emit(Step(f"{view.name} {state.name} has no App here, so it needs {place} now: connect that before `gupkg switch {command_name(view.name)} {state.name}`", "info"))

    copied = [state.name for state, written, _ in done if written.copied]
    moved = [state.name for state, _, deleted in done if deleted]
    there = [state.name for state, written, deleted in done if not written.copied and not deleted]
    note = "; ".join(filter(None, (
        f"copied {', '.join(copied)} to {place}" if copied else "",
        f"{', '.join(there)} already in {place}, {'not read' if any(written.unread for _, written, _ in done) else 'compared now'}" if there else "",
        f"deleted from src here: {', '.join(name for _, _, deleted in done for name in deleted)}" if moved else "",
        f"left here, not copied: {_in_use(left)}" if left else "",
    ))) or "no version has anything to copy"
    if done or not failed:
        emit(Step(note, "ok"))
    details = {"source": place, "copied": copied, "moved": moved, "present": there, "left": left, "versions": [{
        "version": state.name, "folder": str(written.folder), "copied": list(written.copied), "present": list(written.present), "unread": list(written.unread), "deleted": list(deleted),
    } for state, written, deleted in done], **({} if failed else {"note": note})}
    return PackageResult(
        view.name, "backup", not failed, "failed" if failed else "moved" if moved else "copied" if copied else "unchanged", version, None, scope.mode,
        EXIT_FAILED if failed else 0, {"code": "not-copied", "message": "; ".join(failed)} if failed else None, None, engine.log_path(view.path),
        tuple(warnings), details,
    )


def plan_backup(scope: Scope, view: PackageView, version: str | None, source: Path, move: bool) -> tuple[PlanStep, ...]:
    """Say what a backup would copy, fetch, read and delete; no file is read for that.

    Parameters
    ----------
    scope, view, version, source, move
        As for ``backup_versions``.

    Returns
    -------
    tuple of PlanStep
        The steps, with a line for each version that would be refused.

    Raises
    ------
    PlanError
        As for ``backup_versions``.
    """
    steps: list[PlanStep] = []
    chosen, left = _choose(view, version, move)
    if left:
        steps.append(PlanStep(f"left here, not copied: {_in_use(left)}" if chosen else _only_left(view, left, scope.source_name(source)), "info"))
    for state in chosen:
        try:
            target = require_source(scope, source, view.name) / state.name
            content = read_src(state)
            _require_something(view, state, content)
            if move:
                _require_first(scope, view, state, source)
            if os.path.lexists(target):
                require_plain(scope, target)
                require_same_recipe(state.path, target)
                _require_same_downloads(state, content, target)
        except (OSError, PackError) as error:
            steps.append(PlanStep(f"{state.name} is refused: {error}", "info"))
            continue
        if has_archive(state.path):
            size = format_bytes(archive_of(state.path).stat().st_size)
            steps.append(PlanStep(f"{state.name}: {ARCHIVE_NAME} ({size}) is there already; " + ("all of it is read" if move else "its list of files is compared")
                                  if has_archive(target) else f"{state.name}: copy {ARCHIVE_NAME} ({size}) to {target / SRC_NAME} and read it back"))
        known = "it is read and compared" if move else "it is not read while its size and recorded download checksum are the same"
        for item in content.files:
            there, size = target / SRC_NAME / item.file, format_bytes(item.path.stat().st_size)
            steps.append(PlanStep(f"{state.name}: {item.file} ({size}) is there already; {known if item.sha256 else 'it is read and compared'}" if there.is_file()
                                  else f"{state.name}: copy {item.file} ({size}) to {there.parent} and read it back"))
        for raw in content.absent if not has_archive(state.path) else ():
            there = any(not found.refused for found in files_in(target, raw))
            steps.append(PlanStep(f"{state.name}: {raw.file or redact_url(raw.url or '')} " + (
                f"is there already; {known}" if there else "is not in src: take it from the download cache or its vendor" if raw.url else "is nowhere: refused")))
        if move:
            names = ", ".join((*((ARCHIVE_NAME,) if _packed_in_src(state) else ()), *(item.file for item in content.files)))
            if names:
                steps.append(PlanStep(f"{state.name}: when all of them are known to be the same, delete from {state.path / SRC_NAME}: {names}", "remove"))
    return tuple(steps) or (PlanStep("no version has anything to copy"),)


def read_src(state: VersionState) -> SrcContent:
    """List everything in the ``src`` of a version, without reading it.

    Parameters
    ----------
    state : VersionState
        The version.

    Returns
    -------
    SrcContent
        What is there and what is not.

    Raises
    ------
    PackError
        If there is a link in ``src``: what it leads to is not in the version folder.
    """
    src, recorded = state.path / SRC_NAME, {}
    notes, problems = read_saved(src) if (src / SAVED_NAME).is_file() else ((), ())
    own = {note.file.casefold(): note for note in notes}
    recorded |= {file: note.sha256 for file, note in own.items()}
    absent, raws = [], _raw(state)
    for raw in raws:
        found = [item for item in files_in(state.path, raw) if not item.refused]
        recorded |= {item.path.relative_to(src).as_posix().casefold(): item.sha256 for item in found}
        if found and raw.beside:
            recorded |= {(found[0].path.parent / name).relative_to(src).as_posix().casefold(): digest.lower() for name, digest in raw.beside.items()}
        if not found:
            absent.append(raw)
    files = []
    for path in _walk(src):
        name = path.relative_to(src).as_posix()
        if name.casefold() not in (ARCHIVE_NAME.casefold(), CERTIFICATE_NAME.casefold(), SAVED_NAME.casefold()):
            files.append(NewFile(name, path, recorded.get(name.casefold()), own.get(name.casefold())))
    # Of two downloads from one address the one that was noted last counts, so the notes keep their order.
    files.sort(key=lambda item: notes.index(item.note) if item.note is not None else -1)
    return SrcContent(tuple(files), tuple(absent), notes, bool(problems))


# --- supporting helpers ---


def _choose(view: PackageView, version: str | None, move: bool) -> tuple[list[VersionState], list[str]]:
    """Return the versions to copy, and the names of those that must keep their files; refuse such a one when it is named."""
    if view.name.casefold() == "gupkg":
        raise PlanError("gupkg itself is not copied: it takes its versions only from its own recipe")
    if move:
        require_known_active(view)
    active = view.installed.version.casefold() if view.installed is not None else None
    if version is None:
        ready = [state for state in view.local.valid_versions if state.populated or has_archive(state.path) or _has_files(state.path / SRC_NAME)]
        left = [state.name for state in ready if move and needs_app(view, state.name)]
        return [state for state in ready if state.name not in left], left
    state = view.local.version(version)
    if state is None or not state.valid:
        raise PlanError(f"{view.name} has no valid version {version}{': ' + '; '.join(state.problems) if state is not None else ''}")
    if move and state.name.casefold() == active:
        raise PlanError(f"{view.name} {version} is active, so its files are not moved away; copy them without --move, or switch to another version first")
    if move and needs_app(view, state.name) and not state.populated:
        raise PlanError(f"{view.name} {version} waits to be activated and has no App yet, so its files are not moved away; copy them without --move")
    return [state], []


def _in_use(left: Sequence[str]) -> str:
    """Return why these versions are not moved."""
    return f"{', '.join(left)} {'are' if len(left) > 1 else 'is'} active or next in line"


def _only_left(view: PackageView, left: Sequence[str], place: str) -> str:
    """Return the message for a move that had no version to move."""
    to = f'"{place}"' if " " in place else place
    return f"{view.name}: nothing was copied: {_in_use(left)}, and --move takes only the other versions. To copy: `gupkg pkg backup {command_name(view.name)} --to {to}`"


def _back_up(engine: Engine, scope: Scope, view: PackageView, state: VersionState, source: Path, move: bool) -> tuple[VersionState, Written, tuple[str, ...]]:
    """Copy one version, and delete what was moved; return what was written and which files were deleted."""
    target, packed = require_source(scope, source, view.name) / state.name, has_archive(state.path)
    content = read_src(state)
    _require_something(view, state, content)
    if move:
        _require_first(scope, view, state, source)
    if os.path.lexists(target):
        # Nothing is fetched or read for a folder that refuses it.
        require_plain(scope, target)
        require_same_recipe(state.path, target)
        _require_same_downloads(state, content, target)
    there = packed and _has_same_archive(engine, state, target, full=move)
    with ExitStack() as held:
        if move:
            held.enter_context(unchanged(*(item.path for item in content.files), *((archive_of(state.path),) if packed else ())))
        fetched = () if packed else _fetch(engine, scope, view, state, content, target, compare=move)
        written = write_version(
            engine, scope, source, view.name, state.path, state.name, (*content.files, *fetched),
            archive=(lambda staged: copy_archive(engine, view, state, staged)) if packed and not there else None, compare=move,
        )
        if move:
            _require_first(scope, view, state, source)
            _require_found(state, content, written, source, archived=packed and not there)
        # A file that was copied was read on the way. One that was there was only compared with the recorded checksum.
        for item in content.files if move else ():
            if item.file in written.present and item.sha256 is not None and hash_file(item.path, task=f"comparing {item.path.name}")[0] != item.sha256:
                raise PackError(f"{item.path} is not the file that is recorded and in {written.folder}; nothing was deleted. Move it away if you still need it")
    emit(Step(f"{view.name} {state.name}: {', '.join(written.copied) or 'nothing'} copied to {written.folder}" + (
        f"; there already: {', '.join((*written.present, *((ARCHIVE_NAME,) if there else ())))}" if written.present or there else "") + (
        f" ({', '.join(written.unread)} not read: size and recorded download checksum are the same)" if written.unread else ""), "ok"))
    return state, written, _delete(state, content, written.folder) if move else ()


def _raw(state: VersionState) -> tuple[RawFile, ...]:
    """Return the files that the recipe of a version names."""
    source = state.manifest.source if state.manifest is not None else Source()
    return (*raw_files(source), *extra_files(source))


def _walk(src: Path) -> list[Path]:
    """Return every file below a ``src``; a link in it is refused, because what it leads to is not in the version folder."""
    if is_reparse_point(src):
        raise PackError(f"{src} is a link and is not followed")
    found = []
    for base, folders, names in os.walk(src):
        for name in (*folders, *names):
            if is_reparse_point(Path(base, name)):
                raise PackError(f"{Path(base, name)} is a link and is not followed; move it away")
        found += [Path(base, name) for name in names]
    return sorted(found)


def _has_files(folder: Path) -> bool:
    """Return whether there is anything in a folder."""
    return folder.is_dir() and any(folder.iterdir())


def _packed_in_src(state: VersionState) -> bool:
    """Return whether the archive of a version is in its ``src``; that of an old version folder beside ``pkg.toml`` is not."""
    return has_archive(state.path) and archive_of(state.path).parent.name.casefold() == SRC_NAME


def _require_something(view: PackageView, state: VersionState, content: SrcContent) -> None:
    """Refuse a version that has nothing to copy: no file in ``src``, and a recipe that names none."""
    if not (content.files or has_archive(state.path) or content.absent):
        raise PackError(
            f"there is nothing in {state.path / SRC_NAME}, and {view.name} {state.name} is made from no file that could be saved. To keep the program "
            f"itself: gupkg pkg pack {command_name(view.name, state.name)}"
        )


def _has_same_archive(engine: Engine, state: VersionState, target: Path, *, full: bool) -> bool:
    """Return whether the source has an ``App.7z`` of this version; refuse one of other files, and with *full* read all of it."""
    mine, theirs = log_or_none(state.path), log_or_none(target) if target.is_dir() else None
    if theirs is not None and mine is not None and not same_files(theirs, mine):
        raise PackError(
            f"{target} names other files ({LOG_NAME}) than {state.path}, and nothing there is replaced. Move that folder away to copy yours"
        )
    if not has_archive(target):
        return False
    if theirs is None or mine is None:
        # Without a list on both sides only the archives themselves can say that they are the same.
        if hash_file(archive_of(target))[0] != hash_file(archive_of(state.path))[0]:
            raise PackError(f"{archive_of(target)} is another archive than {archive_of(state.path)}, and nothing there is replaced; move one of them away")
        return True
    require_good_copy(engine, target, theirs, full=full)
    return True


def _require_same_downloads(state: VersionState, content: SrcContent, target: Path) -> None:
    """Refuse a version folder of a source that has another download than the root for a file of the recipe, which would be used instead."""
    if problem := clash(target / SRC_NAME, [item.note for item in content.files if item.note is not None]):
        raise PackError(f"{problem}. Nothing there is replaced")
    for raw in _raw(state):
        mine, theirs = _first_in(state.path, raw), _first_in(target, raw)
        if mine is not None and theirs is not None and mine.sha256 != theirs.sha256:
            raise PackError(
                f"{theirs.path} is another download of {redact_url(raw.url or '')} than {mine.path}, and {MANIFEST_NAME} has no sha256 that says which one "
                f"is meant. Nothing there is replaced; move one of them away"
            )


def _require_first(scope: Scope, view: PackageView, state: VersionState, source: Path) -> None:
    """Refuse a move when a source that is asked before *source* has other files for this version: an installation would take those.

    The files of ``[[source.extra]]`` always have a checksum in the recipe, so another one is never taken for them.
    """
    earlier = scope.stores[: scope.stores.index(source)] if source in scope.stores else scope.stores
    wanted, log = replace(state.manifest.source, extra=()), log_or_none(state.path)

    def _first(stores: Sequence[Path], without: Sequence[Path]) -> Place | None:
        """Return what an installation would take first."""
        places = find_places(replace(scope, stores=tuple(stores), offline_stores=()), view.name, state.name, wanted, folder=state.path, without=without)
        return next((item for item in places.items if item.kind in ("archive", "file") and not item.refused), None)

    mine, theirs = _first((), ()), _first(earlier, (state.path,))
    if mine is None or theirs is None or (mine.kind == "archive" and not _packed_in_src(state)):
        return
    if mine.kind == theirs.kind == "file":
        same = mine.sha256 is not None and mine.sha256 == theirs.sha256
    else:
        # The download that the recipe means gives the version as it was; of an archive only the lists can say that it has the same files.
        pinned = wanted.sha256 is not None and not wanted.runs_installer
        same = pinned if theirs.kind == "file" else same_files(log_or_none(theirs.folder), log) or (log is None and pinned)
    if not same:
        first, place = theirs.source, scope.source_name(source)
        raise PackError(
            f"{theirs.path} is not known to be the same as {mine.path}, and {first} is asked before {place}, so an installation would take that one. "
            f"Nothing was deleted here. Move it away, or ask {place} first: `gupkg source move {place} --before {first}`"
        )


def _require_found(state: VersionState, content: SrcContent, written: Written, source: Path, *, archived: bool) -> None:
    """Refuse to delete anything when this version would not be made from the files in the source afterwards; *archived*: its archive was just copied."""
    for raw in _raw(state):
        mine, theirs = _first_in(state.path, raw), _first_in(written.folder, raw)
        if mine is not None and (theirs is None or theirs.sha256 != mine.sha256):
            what = theirs.path if theirs is not None else next((item.refused for item in files_in(written.folder, raw)), f"no entry in {written.folder / SRC_NAME / SAVED_NAME}")
            raise PackError(f"{mine.path} is in {written.folder} now, but gupkg would not find it there ({what}), so nothing was deleted")
    if not _packed_in_src(state):
        return
    # The list was made by reading the copy of this very archive. It says in the root which files these are.
    if archived and not state.populated and not os.path.lexists(state.path / LOG_NAME):
        write_bytes_atomic(state.path / LOG_NAME, (written.folder / LOG_NAME).read_bytes())
    if why := why_foreign(written.folder, str(source), state.manifest.source, state.path, state.path):
        raise PackError(f"{ARCHIVE_NAME} is in {written.folder} now, but gupkg would not use it from there, so nothing was deleted: {why}")


def _first_in(folder: Path, raw: RawFile) -> SrcFile | None:
    """Return the file that stands for one of the recipe in the ``src`` of a version folder."""
    return next((item for item in files_in(folder, raw) if not item.refused), None)


def _fetch(
    engine: Engine, scope: Scope, view: PackageView, state: VersionState, content: SrcContent, target: Path, *, compare: bool,
) -> tuple[NewFile, ...]:
    """Get the raw files that ``src`` lacks, and that are not in the source either, from the download cache or their vendor."""
    lacking, taken = [], [*(item.file for item in content.files), *(raw.file for raw in _raw(state) if raw.file is not None)]
    for raw in content.absent:
        there = _first_in(target, raw)
        if there is not None:
            if compare and hash_file(there.path, task=f"comparing {there.path.name}")[0] != there.sha256:
                raise PackError(f"{there.path} does not have its recorded download checksum {there.sha256}, and nothing there is replaced; move it away")
            continue
        reason = next((item.refused for item in files_in(state.path, raw)), f"{raw.file} is not in {state.path / SRC_NAME}")
        if raw.url is None:
            raise PackError(f"{reason}, and the recipe has no address for it; put it there first")
        if (sha256 := raw.sha256 or _downloaded(view, state, raw)) is None:
            raise PackError(
                f"no download checksum is recorded for {redact_url(raw.url)}, so a new download would prove nothing. Install the version again with "
                f"`gupkg install {command_name(view.name, state.name)} --refresh`, which records one{and_back(view.name, state)}"
            )
        lacking.append((raw, sha256))

    files = []
    client = engine.http_client(scope, state.manifest.source.headers) if lacking else None
    for raw, sha256 in lacking:
        emit(Step(f"{raw.file or redact_url(raw.url)} is not in {state.path / SRC_NAME}; taking it from the download cache or its vendor", "info"))
        download = fetch_artifact(client, raw.url, expected_sha256=sha256).download
        name = name_in_src(raw, download.filename, taken)
        taken.append(name)
        files.append(NewFile(name, download.path, sha256, SavedFile(name, download.filename, raw.url, sha256)))
    return tuple(files)


def _downloaded(view: PackageView, state: VersionState, raw: RawFile) -> str | None:
    """Return the checksum that this address had when the version was installed, for a recipe without one."""
    record = receipt_checksum(read_receipt(view.path, state.name).data or {})
    return record.observed_sha256 if record is not None and record.url in (raw.url, redact_url(raw.url or "")) else None


def _delete(state: VersionState, content: SrcContent, folder: Path) -> tuple[str, ...]:
    """Delete from the ``src`` of a version the files that were compared with those in *folder*, and return their names."""
    src, there, archive = state.path / SRC_NAME, folder / SRC_NAME, archive_of(state.path)
    originals = [(item.path, there / item.file) for item in content.files] + ([(archive, archive_of(folder))] if _packed_in_src(state) else [])
    for path, copy in originals:
        # The drive may have been pulled out since it was read.
        if not copy.is_file() or (path != archive and copy.stat().st_size != path.stat().st_size):
            raise PackError(f"{copy} is not there any more, so nothing was deleted")
    if has_archive(state.path) and not _packed_in_src(state):
        emit(Step(f"{archive} is not in src and stays; delete it yourself when you do not need it", "info"))

    deleted: list[str] = []
    for path, _ in originals:
        try:
            remove_tree(path)
        except OSError as error:
            raise PackError(f"{path} could not be deleted: {error}. It is in {there} too, like every file that was deleted ({', '.join(deleted) or 'none'})") from error
        deleted.append(path.relative_to(src).as_posix())

    # The notes go when the source has every one. One that gupkg could not read stays with its file.
    known = {(note.file.casefold(), note.url) for note in read_saved(there)[0]} if (there / SAVED_NAME).is_file() else set()
    gone = {name.casefold() for name in deleted}
    if (src / SAVED_NAME).is_file() and not content.unread_notes and all(
        (note.file.casefold(), note.url) in known or note.file.casefold() not in gone for note in content.notes
    ):
        remove_tree(src / SAVED_NAME)
    for base, _, _ in sorted(os.walk(src), reverse=True):
        if Path(base) != src and not any(Path(base).iterdir()):
            Path(base).rmdir()
    drop_empty_src(state.path)
    return tuple(deleted)
