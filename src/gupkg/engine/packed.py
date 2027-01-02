"""Keep the files of a version as ``App.7z``: pack them, unpack them, and delete an ``App`` that can be had again.

A version folder holds its files as ``App`` (ready), as ``App.7z`` (packed), as both, or not at all. ``pkg.toml`` stays as it is.

Usage and API
-------------
``pack_app(...)`` writes ``src\\App.7z`` and ``unpack_app(...)`` makes ``App`` from it; neither deletes the other copy. ``drop_app(...)``
is the only code that deletes the files of a version that gupkg keeps. ``require_installed_files(...)`` refuses what is not the
vendor's, and ``advice(...)`` names the ways out. ``warn_about_markers(...)`` says what an archive of the version lacks.

Implementation Approach
-----------------------
One version name means one set of files. So an archive is made only of files that the name stands for, and one with other files is never
replaced. Both copies are judged against one log (``gupkg.engine.filelog``), which is written only when a new archive was read back: until
then the old log still fits the old archive. An archive is *proven* when 7-Zip has read all of it without an error and every file it
lists has the name, size and CRC-32 that the log has. An unpacked ``App`` is compared with the log by SHA-256 before it gets its name.

7-Zip's listing is text, in which a few names do not survive (``_listed_name``). Such files are compared as far as the listing shows them;
whether an archive has them under the right names is then known only from the log that was made with it.
"""

from __future__ import annotations

import _winapi
import hashlib
import os
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from ..catalog.local import DATA_DIR_NAME, real_path
from ..distcopy import DistributionRefused, copy_archive
from ..model.state import PackageFiles, VersionState, path_matcher, plain_path
from ..model.version import ARCHIVE_NAME, MANIFEST_NAME, SRC_NAME, command_name
from ..payload import archive_of, drop_empty_src, has_archive
from ..report.events import Progress, Step, Warning, emit, phase
from ..selfmgmt.elevation import UntrustedLocationError
from ..services.safepath import UnsafePath, check_member_set, is_reparse_point, remove_tree
from ..services.unpack import LOCAL_ARCHIVE_LIMITS, UnpackPlan, unpack_artifact
from ..services.unpack.sevenzip import DEFAULT_PACK_LEVEL, PACK_LEVELS, SevenZip, SevenZipError
from ..services.workfolder import remove_work
from ..system.diskflush import flush
from .appbuild import Populated, move_into_place
from .context import Engine, require_trusted_tools, require_work_folder
from .discard import discard, put_archive_aside, put_aside
from .filelog import (
    LOG_NAME,
    FileLogError,
    FileRecord,
    compare_app,
    compare_published,
    compare_records,
    is_disposable,
    is_self_updating,
    may_have_accepted_files,
    name_key,
    read_log,
    same_files,
    scan_app,
    settled_log,
    skipped_paths,
    write_log,
)
from .holding import holding
from .ownversions import find_own, has_same_files, own_name, own_words, package_folders, writes_markers
from .places import DamagedArchive, Place, log_or_none
from .portable import changed_markers, create_markers, hand_back, marker_paths, named_items, scratch_name
from .receipts import ReceiptRead, read_receipt

# What 7-Zip needs to compress, as a multiple of the dictionary (its own dialog shows 21 GB for 2048 MB).
_MEMORY_PER_DICTIONARY = 10.5
# The part of the physical memory that compressing may use.
_MEMORY_SHARE = 0.8


class PackError(ValueError):
    """Report that a version cannot be packed, or what went wrong, and what state things are in."""


@dataclass(frozen=True)
class Packed:
    """What ``pack_app`` did.

    Attributes
    ----------
    size : int
        The bytes of the archive.
    made : bool
        ``False`` when an archive with the same files was there already and stays.
    """

    size: int
    made: bool


# ---------------------------------------------------------------------------
# Packing and unpacking
# ---------------------------------------------------------------------------


def pack_app(
    engine: Engine, package_path: Path, name: str, state: VersionState, kept: PackageFiles, *, into: Path | None = None,
    level: str = DEFAULT_PACK_LEVEL, as_is: bool = False, sources: Sequence[Path] = (),
) -> Packed:
    """Compress the ``App`` of a version into its ``src\\App.7z``, or into that of another folder; ``App`` stays.

    Persisted data is not packed, because it lives in ``data``, and neither are markers, which are created again.

    Parameters
    ----------
    engine : Engine
        The machine and its 7-Zip.
    package_path : Path
        The package root.
    name : str
        The package.
    state : VersionState
        The version, which has an ``App``.
    kept : PackageFiles
        The files of the package.
    into : Path, optional
        An unfinished version folder that gets the archive and its log, without a copy on the disk of the root.
    level : str
        The name of one of ``PACK_LEVELS``.
    as_is : bool
        The archive gets a version name of its own (``--as``), so the files are taken as they are.
    sources : sequence of Path
        The connected sources. One with an archive of other files under this version is a reason to refuse.

    Returns
    -------
    Packed
        The size of the archive, and whether it is new.

    Raises
    ------
    PackError
        If ``App`` is not what the version name stands for, there is an archive with other files, ``App`` holds what could not be
        unpacked again or changes meanwhile, or 7-Zip fails. Nothing is kept then, and what was there is as it was.
    """
    version, version_dir, app, skip = state.name, state.path, state.path / "App", skipped_paths(state.manifest, kept)
    require_trusted_tools(engine, engine.seven_zip_path())
    work = require_work_folder(engine, package_path / DATA_DIR_NAME / "work") / scratch_name("pack")
    tool = SevenZip(engine.system, engine.seven_zip_path())

    # This finds links, names and files in use that would only fail after hours.
    before = list_app(app, skip)
    warn_about_long_paths(package_path, before)
    try:
        # Read every file once. A vendor's version must have the vendor's files; any other is what its files are now.
        emit(Step(f"reading the {len(before)} files of {name} {version}"))
        files = scan_app(app, skip)
        present = as_is or takes_present_files(name, state)
        if present:
            emit(Step(f"{name} {version}: the files are taken as they are now", "info"))
        else:
            require_installed_files(package_path, name, state, kept, files, sources)
        for other in () if as_is else (folder / version for folder in package_folders(sources, name)):
            if has_archive(other) and (theirs := log_or_none(other)) is not None and not same_files(theirs, files, skip):
                raise other_files(other, name, state, kept, sources)

        # An archive with the same files stays, and one with other files too: only a damaged one is replaced, at the very end.
        damaged = False
        if into is None and has_archive(version_dir):
            damaged = _is_damaged(tool, name, state, kept, files, skip, sources)
            if not damaged:
                if log_or_none(version_dir) is None:
                    write_log(version_dir, files)
                return Packed(archive_of(version_dir).stat().st_size, False)

        # Compress in the work folder, so that a file named App.7z is always complete, and prove the result against the files.
        work.mkdir()
        made = archive_of(into or work)
        made.parent.mkdir()
        unpacked = sum(item.size for item in files.values())
        dictionary = dictionary_size(unpacked, engine.system.physical_memory(), PACK_LEVELS[level].dictionary_mb)
        emit(Step(f"compressing {len(files)} files ({describe_level(level, dictionary)})"))
        with progress_bar("compressing", unpacked) as show:
            tool.pack(app, made, dictionary, show, exclude=skip, level=PACK_LEVELS[level])
        if into is not None:
            flush(made)
        prove(tool, made, files)
        if list_app(app, skip) != before:
            raise PackError(f"files of {name} {version} changed while it was being packed; close the program and pack again. Nothing was kept")
        if into is not None:
            write_log(into, files)
            return Packed(made.stat().st_size, True)
        place = version_dir / SRC_NAME
        if is_reparse_point(place):
            raise PackError(f"{place} is a link; refusing to write through it")

        # A damaged archive of the same files has nothing that App lacks. Of other files it may still be the only trace.
        old = archive_of(version_dir) if damaged else None
        if old is not None and not same_files(log_or_none(version_dir), files, skip):
            emit(Warning(f"the damaged {old} was of other files; it is kept in {put_archive_aside(version_dir, engine.replace)}"))
            old = None
        follow_log(version_dir, files, present)
        place.mkdir(exist_ok=True)
        engine.replace(made, place / ARCHIVE_NAME)
        if old is not None and old != place / ARCHIVE_NAME:
            remove_tree(old)
    except (OSError, FileLogError, SevenZipError, DamagedArchive) as error:
        raise PackError(f"{name} {version} was not packed: {error}") from error
    finally:
        remove_work(work)
        drop_empty_src(version_dir)
    return Packed(archive_of(version_dir).stat().st_size, True)


def follow_log(version_dir: Path, files: Mapping[str, FileRecord], present: bool) -> None:
    """Make the log of the root name the files that were just packed.

    Parameters
    ----------
    version_dir : Path
        The version folder in the root.
    files : mapping of str to FileRecord
        What was packed.
    present : bool
        The version is what its files are now. Otherwise they are those of the log, which at most names more: what is data since then. The
        new log is no younger than the old one, or it would look like one that the user changed.
    """
    old = log_or_none(version_dir)
    if present:
        write_log(version_dir, files)
    elif old is not None and not same_files(old, files):
        times = os.stat(version_dir / LOG_NAME)
        write_log(version_dir, files)
        os.utime(version_dir / LOG_NAME, ns=(times.st_atime_ns, times.st_mtime_ns))


def takes_present_files(name: str, state: VersionState) -> bool:
    """Return whether a version is packed as its files are now: it has no upstream, or its program replaces its own files.

    Parameters
    ----------
    name : str
        The package.
    state : VersionState
        The version.

    Returns
    -------
    bool
        ``False`` for a version whose name promises the files of a vendor.
    """
    return state.manifest is None or not state.manifest.source.recoverable or is_self_updating(name, state.name)


def require_installed_files(
    package_path: Path, name: str, state: VersionState, kept: PackageFiles, files: Mapping[str, FileRecord] | None = None,
    sources: Sequence[Path] = (),
) -> None:
    """Refuse to pack a vendor's version whose files are not known to be the ones that gupkg installed.

    Parameters
    ----------
    package_path : Path
        The package root.
    name : str
        The package.
    state : VersionState
        The version.
    kept : PackageFiles
        The files of the package.
    files : mapping of str to FileRecord, optional
        What ``scan_app`` read. Without it ``App``, when there is one, is compared quickly.
    sources : sequence of Path
        The connected sources, in which a suggested name must be free.

    Raises
    ------
    PackError
        Naming the files and the ways out.
    """
    start, skip = f"{name} {state.name} is not packed", skipped_paths(state.manifest, kept)
    if may_have_accepted_files(package_path, name, state.name, state.manifest):
        raise PackError(f"{start}: {ACCEPTED}. {ways_without_list(name, state, kept, sources)}")
    log, why = settled_log(package_path, state.name, skip) if state.populated else (log_or_none(state.path), f"{ARCHIVE_NAME} has no file list")
    if log is None:
        raise PackError(f"{start}: {why}. {ways_without_list(name, state, kept, sources)}")
    if files is not None:
        changed = compare_published(files, {path: item.sha256 for path, item in log.items()}, skip)
    else:
        changed = compare_app(state.path / "App", log, skip) if state.populated else None
    if changed:
        raise PackError(f"{start}, because its files differ from the installed ones. {advice(name, state, kept, sources)} ({changed})")


def other_files(folder: Path, name: str, state: VersionState, kept: PackageFiles, sources: Sequence[Path]) -> PackError:
    """Return the refusal to pack a version while *folder* has an archive of other files under the same name.

    Parameters
    ----------
    folder : Path
        The version folder with that archive.
    name : str
        The package.
    state : VersionState
        The version.
    kept : PackageFiles
        The files of the package.
    sources : sequence of Path
        The connected sources, which may have these files as an own version already, and in which the suggested name must be free.

    Returns
    -------
    PackError
        The error to raise.
    """
    own = find_own(name, state, kept, sources)
    way = (f"{_sentence(own_words(name, state, own))} " if own is not None else
           f"To pack the files of today under a version of their own: {command_name(name, state.name)} with `--as {own_name(name, state, sources)}`. ")
    return PackError(
        f"{name} {state.name} is not packed: there are other files under this version already, or no file list says that they are the same. {way}"
        f"The others are in {folder}; gupkg never replaces an {ARCHIVE_NAME} of other files"
    )


def unpack_app(
    engine: Engine, package_path: Path, name: str, state: VersionState, kept: PackageFiles, place: Place,
    connect: Callable[[Path], None] | None = None,
) -> Populated:
    """Make ``App`` from the ``App.7z`` of a version; the archive stays.

    Parameters
    ----------
    engine : Engine
        The machine and its 7-Zip.
    package_path : Path
        The package root.
    name : str
        The package.
    state : VersionState
        The version that gets the ``App``.
    kept : PackageFiles
        The files of the package.
    place : Place
        The archive. One outside the version folder in the root is unpacked from where it is, unless an administrator run has to copy it first
        (``gupkg.engine.holding``), and compared with the list of its own version folder, which becomes that of the version.
    connect : callable, optional
        Called with the finished ``App`` before it takes the place of an old one (see ``populate_version``).

    Returns
    -------
    Populated
        No receipt sections: where the files came from in the first place stays true. ``doubtful`` when the archive was made of a version
        whose log may name files that the user changed.

    Raises
    ------
    DamagedArchive
        If the archive or its log cannot be read, or the unpacked files are not those of the log. Nothing is kept.
    gupkg.services.unpack.UnpackError
        If 7-Zip cannot unpack the archive or the disk has too little space.
    """
    version, version_dir, skip = state.name, state.path, skipped_paths(state.manifest, kept)
    archive, folder = place.path, place.folder

    # Files accepted in the past stay suspect when they are unpacked. A folder that was just copied here has no receipt and no past.
    doubtful = may_have_accepted_files(package_path, name, version, state.manifest) and (
        archive.is_relative_to(version_dir) or read_receipt(package_path, version) != ReceiptRead()
    )
    require_trusted_tools(engine, engine.seven_zip_path())
    work_root = require_work_folder(engine, package_path / DATA_DIR_NAME / "work")
    work = work_root / scratch_name("unpack")
    work.mkdir()
    staged, held = work / "App", ExitStack()
    try:
        with held, phase("Unpack"):
            emit(Step(f"unpacking {archive}"))
            try:
                old_log, used = log_or_none(version_dir), archive
                if folder != version_dir:
                    used = _take_archive(engine, place, work, held)
                log = read_log(Place("archive", used).folder if used.parent != work else folder)
                unpack_artifact(
                    engine.system, used, staged, UnpackPlan(kind="7z"), seven_zip=engine.seven_zip_path(), limits=LOCAL_ARCHIVE_LIMITS,
                )
            except (OSError, FileLogError, DistributionRefused, UntrustedLocationError) as error:
                raise DamagedArchive(f"{archive} cannot be used: {error}") from error

            # Every file is compared by its SHA-256. Without a log only 7-Zip's own checksums vouch for the files.
            files = scan_app(staged, skip)
            if log is None:
                emit(Warning(f"{name} {version} has no file list, so only 7-Zip's own checksums were checked"))
            elif changed := compare_records(files, log, skip):
                raise DamagedArchive(f"{archive} does not hold the files of its {LOG_NAME} ({changed})")
        with phase("Prepare"):
            # An archive from before `persist` may hold data that is not that of today.
            data = package_path / "data"
            put_aside(staged, [item for item in kept.persisted(state.manifest) if os.path.lexists(data / item)], {}, data, package_path, version)
            for line in create_markers(staged, state.manifest):
                emit(Step(line, "info"))
            # The times decide what the quick comparison reads. The archive may also have files that became data; the log goes on naming them.
            # The first list of an archive of the root fits it, so it is there before the App, and no reason to move the archive away.
            timed = with_times(log, files) if log is not None else files
            if log is None and folder == version_dir:
                write_log(version_dir, files)
            if connect is not None:
                connect(staged)
            move_into_place(staged, version_dir / "App", work_root, engine.replace, package_path=package_path, version=version,
                            log=None if doubtful else old_log, skip=skip, replace=True, new_log=timed if timed != old_log else None,
                            markers=changed_markers(version_dir / "App", staged, state.manifest, kept.persisted(state.manifest)))
        return Populated({}, None, doubtful)
    finally:
        remove_work(work)


def _take_archive(engine: Engine, place: Place, work: Path, held: ExitStack) -> Path:
    """Keep an archive outside the root, and its file list, from being changed until *held* is closed; return it, or a copy in *work*."""
    archive, folder = place.path, place.folder
    there = held.enter_context(holding(engine, *(item for item in (folder / LOG_NAME, archive) if item != folder / LOG_NAME or item.is_file()), started=False))
    if not there.why_copy:
        # No checksum vouches for an archive of a source but its list, so it was judged by its folder; that must be the folder of this file.
        for item in {path.parent for path in there.paths} if place.source is not None else ():
            engine.scope.require_trusted(item, "the source")
        return there.paths[-1]
    emit(Step(f"copying {archive}: {there.why_copy}", "info"))
    copy_archive(archive, folder, work / ARCHIVE_NAME)
    return work / ARCHIVE_NAME


# ---------------------------------------------------------------------------
# Files that can be had again
# ---------------------------------------------------------------------------


def drop_app(
    engine: Engine, package_path: Path, name: str, state: VersionState, kept: PackageFiles, *, packed: bool = False, sources: Sequence[Path] = (),
    copy: Callable[[], object] | None = None, raw: Callable[[], object] | None = None, own: Path | None = None,
) -> str | None:
    """Delete the ``App`` of a version whose files can be had again, unless they are not the installed ones.

    Parameters
    ----------
    engine : Engine
        The machine and its 7-Zip.
    package_path : Path
        The package root.
    name : str
        The package.
    state : VersionState
        The version; ``plan_cleanup`` decided that it does not need its ``App``.
    kept : PackageFiles
        The files of the package.
    packed : bool
        The other copy is the ``App.7z`` of the root, which is read completely first.
    sources : sequence of Path
        The connected sources, in which a suggested name must be free.
    copy, raw : callable, optional
        Reads the other copy completely and raises when it is none: the archive in a source, or the file that ``App`` is made from.
    own : Path, optional
        The ``VERSION.local.N`` that has the files of ``App`` as they are now, though they are not the installed ones. *copy* reads its archive.

    Returns
    -------
    str or None
        ``None`` when ``App`` is gone, otherwise why it stays.

    Raises
    ------
    OSError
        If a file cannot be read or is in use; ``App`` is unchanged.
    ValueError
        Whatever *copy* or *raw* raises; ``App`` is unchanged.
    """
    skip, log = skipped_paths(state.manifest, kept), None
    if own is not None:
        # The list and the recipe of that version say what it has; its archive is read below.
        log = log_or_none(own)
        if log is None or not has_same_files(own, state, kept, full=True):
            again = f"`gupkg pkg pack {command_name(name, state.name)} --as {own_name(name, state, sources)}`"
            return f"its files are not those of {own} any more. Changed on purpose, to keep: {again}"
    elif packed or not is_disposable(state.name):
        # This may be the last look at these files, so all of them are read: a change can keep the size and the time.
        log, why = settled_log(package_path, state.name, skip)
        if log is None:
            return why
        if changed := compare_app(state.path / "App", log, skip, full=True):
            return f"its files differ from the installed ones. {advice(name, state, kept, sources, full=True)} ({changed})"
    if own is None and (why := _why_markers_stay(package_path, state, kept, from_archive=packed or copy is not None)):
        return f"{why}. {_way_to_keep_markers(name, state, kept, sources)}"

    # The other copy is read last, because a drive can be pulled out at any time. Meanwhile a program may have changed App.
    if packed and own is None:
        require_trusted_tools(engine, engine.seven_zip_path())
        try:
            prove(SevenZip(engine.system, engine.seven_zip_path()), archive_of(state.path), log)
        except (DamagedArchive, SevenZipError) as error:
            return f"{ARCHIVE_NAME} is no copy of it ({error}). `gupkg pkg pack {command_name(name, state.name)}` makes a new one of a damaged archive"
    elif prove_other := copy or raw:
        prove_other()
    if log is not None and (changed := compare_app(state.path / "App", log, skip)):
        return f"its files changed while the other copy was read ({changed}). Close the program and run the command again"
    # No list has the markers, so they are compared by themselves; only what was written since the look above is found here.
    if not writes_markers(own, state, kept) if own is not None else _why_markers_stay(package_path, state, kept, from_archive=packed or copy is not None):
        return "a file that marks the program as portable changed while the other copy was read. Close the program and run the command again"
    _delete_app(engine, package_path, state, kept, require_work_folder(engine, package_path / DATA_DIR_NAME / "work"))
    return None


def edited_markers(state: VersionState, kept: PackageFiles, built: Mapping[str, str] | None = None) -> list[Path]:
    """Return the marker files of ``App`` that are not what the recipe writes; neither an archive nor the log has anything about them.

    Parameters
    ----------
    state : VersionState
        The version.
    kept : PackageFiles
        The files of the package. What it persists is in ``data`` and not meant here.
    built : mapping of str to str, optional
        The SHA-256 of the markers that the vendor's files had already, by path; empty when they had none. Such a file is left out while
        it is as it was.

    Returns
    -------
    list of Path
        The files, below the ``App`` of the version.
    """
    names = marker_paths(state.manifest, kept.persisted(state.manifest))
    texts = {plain_path(marker.path): (marker.content or "").encode("utf-8") for marker in state.manifest.portable.markers} if names else {}
    found = []
    for name in names:
        path = state.path / "App" / name
        if not os.path.lexists(path):
            continue
        if not is_reparse_point(path) and path.is_file():
            content = path.read_bytes()
            if content == texts[name] or (built or {}).get(name) == hashlib.sha256(content).hexdigest():
                continue
        found.append(path)
    return found


def warn_about_markers(package_path: Path, name: str, state: VersionState, kept: PackageFiles, sources: Sequence[Path] = ()) -> str | None:
    """Warn when something in the place of a marker of ``App`` is not what the recipe writes: the archive of the version does not have it.

    Parameters
    ----------
    package_path : Path
        The package root.
    name : str
        The package.
    state : VersionState
        The version, which was packed or copied under its own name.
    kept : PackageFiles
        The files of the package.
    sources : sequence of Path
        The connected sources, in which the suggested name must be free.

    Returns
    -------
    str or None
        The warning, which was emitted; ``None`` when nothing is missing.
    """
    try:
        why = _why_markers_stay(package_path, state, kept, from_archive=True)
        text = f"{why}. {_way_to_keep_markers(name, state, kept, sources)}" if why else None
    except OSError as error:
        text = f"a marker of {name} {state.name} cannot be read, so whether {ARCHIVE_NAME} lacks a change of yours is not known: {error}"
    if text is not None:
        emit(Warning(text))
    return text


# Why the log of a version is not trusted (``may_have_accepted_files``).
ACCEPTED = "its file list may name files that were changed and then accepted with `pkg accept` of an older gupkg"


def and_back(name: str, state: VersionState) -> str:
    """Return what to add to an advice to install a version again that is not the active one: an installation goes to that version.

    Parameters
    ----------
    name : str
        The package.
    state : VersionState
        The version that is to be installed again.

    Returns
    -------
    str
        The words in brackets after a space, with the command that goes back; empty for the active version and without an active one.
    """
    link = state.path.parent / "current"
    active = Path(real_path(link))
    if active.parent != Path(real_path(state.path.parent)) or not is_reparse_point(link) or active.name.casefold() == state.name.casefold():
        return ""
    return f" (that makes {state.name} the active version; `gupkg switch {command_name(name)} {active.name}` goes back to {active.name})"


def advice(name: str, state: VersionState, kept: PackageFiles, sources: Sequence[Path] = (), *, full: bool = False) -> str:
    """Return the ways out when the files of a version differ from the installed ones, short enough for the closing summary.

    Parameters
    ----------
    name : str
        The package.
    state : VersionState
        The version.
    kept : PackageFiles
        The files of the package.
    sources : sequence of Path
        The connected sources, which may have these files as an own version already, and in which the suggested name must be free.
    full : bool
        Read every file before one of them is said to have these files: the difference was found in a file whose size and time are the same.

    Returns
    -------
    str
        One sentence for each cause. gupkg itself is never packed, so that way is not named for it.
    """
    version = command_name(name, state.name)
    again = state.manifest is None or state.manifest.source.recoverable or state.packed
    original = (f"`gupkg install {version} --refresh`{and_back(name, state)}" if again
                else f"`gupkg install {version} --refresh` needs its {ARCHIVE_NAME}, which is not here")
    if name.casefold() == "gupkg":
        return f"Damaged: {original}. Changed on purpose: nothing is needed, `cleanup` does not delete changed files."
    if (own := find_own(name, state, kept, sources, full=full)) is not None:
        return f"Damaged: {original}. Changed on purpose: {own_words(name, state, own)}."
    return (
        f"Data: `gupkg pkg persist {command_name(name)} PATH`. Damaged: {original}. Changed on purpose, to keep: "
        f"`gupkg pkg pack {version} --as {own_name(name, state, sources)}`; until then `cleanup` does not delete them."
    )


def ways_without_list(name: str, state: VersionState, kept: PackageFiles, sources: Sequence[Path] = ()) -> str:
    """Return the ways out when nobody can tell whether the files of a vendor's version are the vendor's.

    Parameters
    ----------
    name : str
        The package.
    state : VersionState
        The version.
    kept : PackageFiles
        The files of the package.
    sources : sequence of Path
        The connected sources, which may have these files as an own version already, and in which the suggested name must be free.

    Returns
    -------
    str
        The commands. Nothing in a ``src`` is used for the original: an archive may have the same doubtful files.
    """
    version = command_name(name, state.name)
    there = find_own(name, state, kept, sources)
    own = "" if name.casefold() == "gupkg" else f"{_sentence(own_words(name, state, there))} " if there is not None else (
        f"`gupkg pkg pack {version} --as {own_name(name, state, sources)}` packs the files of today under a version of their own. "
    )

    # A file in a src is no address to go to, so an archive there would come first again.
    folders = (state.path, *(store / name.rsplit("/", 1)[-1] / state.name for store in sources))
    archives = [archive_of(folder) for folder in folders if has_archive(folder)]
    source = state.manifest.source
    offered = source.download_url is not None or source.script is not None
    first = "" if offered or not archives else f"To get the original, move {ARCHIVE_NAME} out of {' and '.join(str(item.parent) for item in archives)} first. "
    again = "--refresh" + (" --ignore-saved" if offered and archives else "")
    return own + first + f"`gupkg install {version} {again}`{and_back(name, state)} installs the original with a new list and keeps the files of today in .gupkg\\replaced"


def with_times(log: Mapping[str, FileRecord], files: Mapping[str, FileRecord]) -> dict[str, FileRecord]:
    """Return a log with the modification times that its files have now.

    Parameters
    ----------
    log, files : mapping of str to FileRecord
        The log and the files on the disk, which have the same contents.

    Returns
    -------
    dict of str to FileRecord
        Every record of the log; one without a file is unchanged.
    """
    times = {name_key(path): item.mtime_ns for path, item in files.items()}
    return {path: replace(item, mtime_ns=times.get(name_key(path), item.mtime_ns)) for path, item in log.items()}


# ---------------------------------------------------------------------------
# What is compressed, and how
# ---------------------------------------------------------------------------


def describe_level(level: str, dictionary: int) -> str:
    """Return the settings of a level in words, for the line that announces the compression.

    Parameters
    ----------
    level : str
        The name of one of ``PACK_LEVELS``.
    dictionary : int
        The dictionary in MiB that this machine and this program get.

    Returns
    -------
    str
        For example ``level normal: LZMA2, up to 8 threads, dictionary 32 MB``.
    """
    return f"level {level}: {PACK_LEVELS[level].summary}" + (f", dictionary {dictionary} MB" if dictionary else "")


def warn_about_long_paths(package_path: Path, paths: Iterable[str]) -> None:
    """Warn when a file of a pack has a path that is longer than Windows allows by default in the folder where it will be unpacked.

    Parameters
    ----------
    package_path : Path
        The package root.
    paths : iterable of str
        The files of the ``App``, relative to it.
    """
    staged = package_path / DATA_DIR_NAME / "work" / scratch_name("unpack") / ".unpack-0123456789" / "raw"
    longest = max(paths, key=len, default="")
    length = len(str(staged / longest))
    if length > 259:
        emit(Warning(
            f"{longest} has a path of {length} characters while it is unpacked in this root. On a machine where Windows long paths are "
            "not enabled, more than 259 fail: enable them there, or use a root with a shorter path"
        ))


def dictionary_size(unpacked: int, memory: int, largest: int) -> int:
    """Return the dictionary size in MiB: the largest of the level, halved until compressing fits in 80% of the memory.

    Parameters
    ----------
    unpacked : int
        The bytes to compress; 7-Zip never uses a dictionary larger than its data.
    memory : int
        The physical memory of the machine in bytes.
    largest : int
        The dictionary of the level in MiB: the bigger it is, the farther apart repeated data is still found.

    Returns
    -------
    int
        The size to ask for.

    Examples
    --------
    The largest level for a large game on a machine with 32 GiB and on one with 16 GiB, and for a small program on the latter:

    >>> gib = 1024**3
    >>> dictionary_size(60 * gib, 32 * gib, 2048), dictionary_size(60 * gib, 16 * gib, 2048), dictionary_size(gib, 16 * gib, 2048)
    (2048, 1024, 2048)
    """
    size = largest
    while size > 64 and min(size * 1024**2, unpacked) * _MEMORY_PER_DICTIONARY > memory * _MEMORY_SHARE:
        size //= 2
    return size


def list_app(app: Path, skip: Sequence[str] = ()) -> dict[str, tuple[int, int]]:
    """Return the size and modification time of every file of *app*; refuse what could not be packed and unpacked.

    Parameters
    ----------
    app : Path
        The ``App`` folder.
    skip : sequence of str
        Paths that are not packed.

    Returns
    -------
    dict of str to tuple of int
        ``(size, modification time in ns)`` by relative path.

    Raises
    ------
    PackError
        If there is a link, a file that a program writes to, a name that cannot be unpacked, too many files, or none at all.
    """
    if is_reparse_point(app):
        raise PackError(f"{app} is a link; only a real folder is packed")
    is_left_out = path_matcher(skip)
    files: dict[str, tuple[int, int]] = {}
    names: list[str] = []

    # Walk without following links; a folder that cannot be listed is an error, not an empty folder.
    def _fail(error: OSError) -> None:
        """Stop at a folder that cannot be listed."""
        raise error

    try:
        for current, folders, found in os.walk(app, onerror=_fail):
            folders[:] = [item for item in folders if not is_left_out(Path(current, item).relative_to(app).as_posix())]
            found = [item for item in found if not is_left_out(Path(current, item).relative_to(app).as_posix())]
            for item in [*folders, *found]:
                path = Path(current, item)
                if is_reparse_point(path):
                    raise PackError(f"{path} is a link; an archive never holds links (the App of an installed portable package has them)")
                names.append(str(path.relative_to(app)))
            # Open each file once as 7-Zip does, which tolerates other readers but no writer: a file that a running program holds
            # open would otherwise fail the archive at its end.
            for item in found:
                path = Path(current, item)
                share_read = 1
                _winapi.CloseHandle(_winapi.CreateFile(str(path), _winapi.GENERIC_READ, share_read, 0, _winapi.OPEN_EXISTING, 0, 0))
                status = os.stat(path)
                files[str(path.relative_to(app))] = (status.st_size, status.st_mtime_ns)
    except OSError as error:
        raise PackError(f"{app} cannot be read completely (is the program running?): {error}") from error

    # Judge the names and the count as the unpacker will.
    if not files:
        raise PackError(f"{app} holds no files")
    if len(names) > LOCAL_ARCHIVE_LIMITS.max_entries:
        raise PackError(f"{app} has more than {LOCAL_ARCHIVE_LIMITS.max_entries} files and folders")
    try:
        check_member_set(names)
    except UnsafePath as error:
        raise PackError(f"{app} holds a name that could not be unpacked again: {error}") from error
    return files


@contextmanager
def progress_bar(task: str, total: int) -> Iterator[Callable[[int], None]]:
    """Give a callback that shows a percentage as a bar in bytes, and end the bar when the work in the ``with`` block succeeded.

    Parameters
    ----------
    task : str
        What is being done.
    total : int
        The bytes of the whole work.

    Yields
    ------
    callable
        Takes the percentage. The bar stays below *total* until the work is done, also when 7-Zip says 100% early.
    """
    total, shown = max(total, 1), False

    def _show(percent: int) -> None:
        """Report the percentage."""
        nonlocal shown
        shown = True
        emit(Progress(task, total * min(percent, 99) // 100, total))

    # A failure leaves the bar where it was, so the log says how far the work got.
    yield _show
    if shown:
        emit(Progress(task, total, total))


# --- supporting helpers ---


def _sentence(words: str) -> str:
    """Return *words* as a sentence; names of files in them stay as they are."""
    return f"{words[:1].upper()}{words[1:]}."


def _why_markers_stay(package_path: Path, state: VersionState, kept: PackageFiles, *, from_archive: bool) -> str | None:
    """Return which marker files would not come back with the other copy, or ``None`` when all of them would.

    An archive has none of them, so unpacking writes the text of the recipe. A build brings those of the vendor, which ``App.info`` names
    unless an older gupkg made it. Without that note nobody can say whether the user changed a file.
    """
    noted = (read_receipt(package_path, state.name).data or {}).get("markers")
    built = noted if isinstance(noted, dict) and not from_archive else None
    if not (found := edited_markers(state, kept, built)):
        return None
    names = " and ".join(map(str, found))
    if from_archive:
        return f"{names} is not what {MANIFEST_NAME} writes there, and no archive has it"
    if built is not None and all(path.is_file() and path.relative_to(state.path / "App").as_posix() in built for path in found):
        return f"{names} was changed, and no copy has it"
    return f"{names} is not what {MANIFEST_NAME} writes there, and whether the download has it is not known"


def _way_to_keep_markers(name: str, state: VersionState, kept: PackageFiles, sources: Sequence[Path]) -> str:
    """Return the command that keeps the changed markers with the program; what is no file has to leave the list of markers first."""
    if (own := find_own(name, state, kept, sources)) is not None:
        return _sentence(own_words(name, state, own))
    others = [path for path in edited_markers(state, kept) if is_reparse_point(path) or not path.is_file()]
    first = f"take {' and '.join(map(str, others))} out of `[portable] markers` in {state.path / MANIFEST_NAME}; then " if others else ""
    return f"To keep it with the program, {first}run `gupkg pkg pack {command_name(name, state.name)} --as {own_name(name, state, sources)}`"


def _delete_app(engine: Engine, package_path: Path, state: VersionState, kept: PackageFiles, work_root: Path) -> None:
    """Delete the ``App`` of an old version, after saving persisted data in it that ``data`` does not have.

    What ``data`` has is newer: it was saved when the version was left.
    """
    app, data = state.path / "App", package_path / "data"
    items = named_items(kept.persisted(state.manifest), app)
    hand_back(engine.system, app, data, [item for item in items if not os.path.lexists(data / item)])
    discard(app, work_root, engine.replace)


def prove(tool: SevenZip, archive: Path, files: Mapping[str, FileRecord], *, listing_only: bool = False) -> None:
    """Read *archive* back and require that it holds the files of the log, each under its own name.

    With *listing_only* the contents are not read: an archive that was cut off is noticed, flipped bits are not.
    """
    emit(Step(f"reading {archive.name} back"))
    entries = [entry for entry in tool.listing(archive).entries if not entry.is_dir]
    left = Counter((name_key(entry.path.replace("/", "\\")), entry.size, entry.crc32) for entry in entries)
    wanted = Counter((_listed_name(path), item.size, item.crc32) for path, item in files.items())
    unnamed = Counter({key[1:]: 0 for key in wanted})
    for (name, *content), count in wanted.items():
        if name is None:
            unnamed[tuple(content)] += count
        elif left[name, *content] < count:
            raise DamagedArchive(f"{archive} does not hold the files of {LOG_NAME}")
        else:
            left[name, *content] -= count
    rest: Counter[tuple[int, int]] = Counter()
    for (_, *content), count in left.items():
        rest[tuple(content)] += count
    if rest != unnamed:
        raise DamagedArchive(f"{archive} does not hold the files of {LOG_NAME}")
    try:
        check_member_set((entry.path for entry in entries), repeats=False)
    except UnsafePath as error:
        raise DamagedArchive(f"{archive} could not be unpacked by gupkg: {error}; rename that file") from error
    if listing_only:
        return
    with progress_bar("verifying", sum(item.size for item in files.values())) as show:
        tool.test(archive, show)


def _listed_name(path: str) -> str | None:
    """Return a file name as 7-Zip's listing shows it, for a comparison without upper and lower case; ``None`` when that cannot be told.

    The listing is read by lines, without the blanks at their ends. So a name is cut at the characters that end a line for Python, such as
    U+2028, and loses blanks at its ends. Half of a surrogate pair, which Windows allows in a name, has no form in UTF-8.
    """
    if any("\ud800" <= character <= "\udfff" for character in path):
        return None
    return name_key(path.replace("/", "\\").splitlines()[0].strip())


def _is_damaged(
    tool: SevenZip, name: str, state: VersionState, kept: PackageFiles, files: Mapping[str, FileRecord], skip: Sequence[str], sources: Sequence[Path],
) -> bool:
    """Return whether 7-Zip cannot read all of the version's archive; refuse an intact one that does not hold *files*."""
    # The log was made with the archive, so it says what is in it: perhaps also files that became data since. Without one the archive is
    # asked, and a name that its listing does not show as it is leaves the question open.
    archive, log = archive_of(state.path), log_or_none(state.path)
    same = (all(_listed_name(path) == name_key(path.replace("/", "\\")) for path in files) if log is None else same_files(log, files, skip))
    try:
        prove(tool, archive, files if log is None else log)
    except SevenZipError:
        return True
    except DamagedArchive:
        same = False
        try:
            tool.test(archive)
        except SevenZipError:
            return True
    if same:
        return False
    raise other_files(state.path, name, state, kept, sources)
