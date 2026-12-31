"""Keep the files of a version as ``App.7z``: pack them, unpack them, and decide which of two copies is deleted.

A version folder holds its files as ``App`` (ready), as ``App.7z`` (packed), or not at all. Packing changes that form and nothing else;
``pkg.toml`` stays as it is.

Usage and API
-------------
``pack_app(...)`` writes ``src\\App.7z`` and deletes nothing. ``unpack_app(...)`` makes ``App`` from it and deletes nothing.
``settle_copies(...)`` and ``drop_app(...)`` are the only code that deletes a version's files while gupkg keeps the version: the first
deletes the copy that is not needed of two good ones, the second an ``App`` that the vendor still has. ``dictionary_size`` and ``list_app`` are shared with ``gupkg.packing``.

Implementation Approach
-----------------------
Both copies are judged against one log (``gupkg.engine.filelog``). An archive is *proven* when 7-Zip has read all of it without an
error and the sizes and CRC-32 it lists are those of the log; ``App`` is not read for that. The receipt keeps the proof with the
archive's size and time and the hash of the log, so that it lapses when either file changes. An unpacked ``App`` is compared with the
log by SHA-256 before it gets its name.
"""

from __future__ import annotations

import _winapi
import hashlib
import os
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..catalog.local import DATA_DIR_NAME
from ..model.state import PackageFiles, VersionState, path_matcher
from ..model.version import ARCHIVE_NAME, SRC_NAME, command_name
from ..payload import archive_of, drop_empty_src
from ..report.events import Progress, Step, Warning, emit, phase
from ..services.safepath import UnsafePath, check_member_set, is_reparse_point, remove_tree
from ..services.unpack import LOCAL_ARCHIVE_LIMITS, UnpackPlan, unpack_artifact
from ..services.unpack.sevenzip import DEFAULT_PACK_LEVEL, PACK_LEVELS, SevenZip, SevenZipError
from .appbuild import Populated, move_into_place
from .context import Engine, require_trusted_tools, require_work_folder
from .discard import discard, put_aside
from .filelog import (
    LOG_NAME,
    NO_LOG,
    FileRecord,
    compare_app,
    is_disposable,
    is_self_updating,
    read_log,
    scan_app,
    settled_log,
    skipped_paths,
    write_log,
)
from .portable import create_markers, hand_back, named_items, scratch_name
from .receipts import read_receipt, update_receipt

# What 7-Zip needs to compress, as a multiple of the dictionary (its own dialog shows 21 GB for 2048 MB).
_MEMORY_PER_DICTIONARY = 10.5
# The part of the physical memory that compressing may use.
_MEMORY_SHARE = 0.8


class PackError(ValueError):
    """Report that a version cannot be packed, or what went wrong, and what state things are in."""


class DamagedArchive(ValueError):
    """Report an ``App.7z`` that does not hold the files of its log."""


@dataclass(frozen=True)
class Settled:
    """What ``settle_copies`` did with a version that has both ``App`` and ``App.7z``.

    Attributes
    ----------
    removed : str or None
        ``App``, ``App.7z``, or ``None`` when both stay.
    why : str
        The reason, in words.
    """

    removed: str | None
    why: str


# ---------------------------------------------------------------------------
# Packing and unpacking
# ---------------------------------------------------------------------------


def pack_app(
    engine: Engine, package_path: Path, name: str, state: VersionState, kept: PackageFiles, *, into: Path | None = None,
    level: str = DEFAULT_PACK_LEVEL,
) -> int:
    """Compress the ``App`` of a version into its ``src\\App.7z``, or into that of another folder, and return the size of the archive.

    Nothing is deleted. Persisted data is not packed, because it lives in ``data``, and neither are markers, which are created again.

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
        An unfinished folder of a source that gets the archive directly, without a copy on the disk of the root.
    level : str
        The name of one of ``PACK_LEVELS``.

    Returns
    -------
    int
        The bytes of the archive.

    Raises
    ------
    PackError
        If ``App`` differs from its log, holds what could not be unpacked again, or changes meanwhile, or 7-Zip fails. Nothing is kept.
    """
    version, version_dir, app, skip = state.name, state.path, state.path / "App", skipped_paths(state.manifest, kept)
    require_trusted_tools(engine, engine.seven_zip_path())
    work = require_work_folder(engine, package_path / DATA_DIR_NAME / "work") / scratch_name("pack")

    # This finds links, names and files in use that would only fail after hours.
    before = list_app(app, skip)
    try:
        # Read every file once. A difference from the log is a fault that must not be made permanent.
        emit(Step(f"reading the {len(before)} files of {name} {version}"))
        log, why = settled_log(package_path, version, skip)
        files = scan_app(app, skip)
        if is_self_updating(name, version) or (log is None and why == NO_LOG):
            emit(Step(f"{name} {version}: the files are taken as they are now", "info"))
        elif log is None:
            raise PackError(f"{name} {version} is not packed: {why}. {advice(name, version)}")
        elif changed := compare_app(app, log, skip, full=True):
            raise PackError(f"{name} {version} is not packed, because its files differ from the installed ones ({changed}). {advice(name, version)}")
        write_log(version_dir, files)

        # Compress in the work folder, so that a file named App.7z is always complete, and prove the result against the log.
        work.mkdir()
        made = archive_of(into or work)
        made.parent.mkdir()
        unpacked = sum(item.size for item in files.values())
        dictionary = dictionary_size(unpacked, engine.system.physical_memory(), PACK_LEVELS[level].dictionary_mb)
        emit(Step(f"compressing {len(files)} files ({describe_level(level, dictionary)})"))
        tool = SevenZip(engine.system, engine.seven_zip_path())
        with progress_bar("compressing", unpacked) as show:
            tool.pack(app, made, dictionary, show, exclude=skip, level=PACK_LEVELS[level])
        prove(tool, made, files)
        if list_app(app, skip) != before:
            raise PackError(f"files of {name} {version} changed while it was being packed; close the program and pack again. Nothing was kept")
        if into is not None:
            return made.stat().st_size
        place = version_dir / SRC_NAME
        if is_reparse_point(place):
            raise PackError(f"{place} is a link; refusing to write through it")
        place.mkdir(exist_ok=True)
        engine.replace(made, place / ARCHIVE_NAME)
    except (OSError, SevenZipError, DamagedArchive) as error:
        raise PackError(f"{name} {version} was not packed: {error}") from error
    finally:
        remove_tree(work)
        drop_empty_src(version_dir)
    _note_proof(package_path, version)
    return archive_of(version_dir).stat().st_size


def unpack_app(
    engine: Engine, package_path: Path, name: str, state: VersionState, kept: PackageFiles, connect: Callable[[Path], None] | None = None,
    *, archive: Path | None = None,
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
    connect : callable, optional
        Called with the finished ``App`` before it takes the place of an old one (see ``populate_version``).
    archive : Path, optional
        The archive, when it is not the one beside the version's ``pkg.toml``. It is unpacked from where it is, without a copy.

    Returns
    -------
    Populated
        No receipt sections: where the files came from in the first place stays true.

    Raises
    ------
    DamagedArchive
        If the unpacked files are not those of the log. Nothing is kept.
    gupkg.services.unpack.UnpackError
        If 7-Zip cannot unpack the archive or the disk has too little space.
    """
    version, version_dir, skip = state.name, state.path, skipped_paths(state.manifest, kept)
    archive = archive or archive_of(version_dir)
    require_trusted_tools(engine, engine.seven_zip_path())
    work_root = require_work_folder(engine, package_path / DATA_DIR_NAME / "work")
    work = work_root / scratch_name("unpack")
    work.mkdir()
    staged = work / "App"
    try:
        with phase("Unpack"):
            unpack_artifact(
                engine.system, archive, staged, UnpackPlan(kind="7z"), seven_zip=engine.seven_zip_path(), limits=LOCAL_ARCHIVE_LIMITS,
            )

            # Every file is compared by its SHA-256. Without a log only 7-Zip's own checksums vouch for the files.
            log = read_log(version_dir)
            files = scan_app(staged, skip)
            if log is None:
                emit(Warning(f"{name} {version} has no file log, so only 7-Zip's own checksums were checked"))
            elif changed := compare_app(staged, log, skip, full=True):
                raise DamagedArchive(
                    f"{archive} does not hold the files that were packed ({changed}). Nothing was changed. If the version can be "
                    f"downloaded, delete {archive} and run the command again"
                )
        with phase("Prepare"):
            # An archive from before `persist` may hold data that is not that of today.
            data = package_path / "data"
            put_aside(staged, [item for item in kept.persisted(state.manifest) if os.path.lexists(data / item)], {}, data, package_path, version)
            for line in create_markers(staged, state.manifest):
                emit(Step(line, "info"))
            # The times decide what the quick comparison reads; they are written only when needed, because a new log ends the proof.
            if log is None or compare_times(files, log):
                write_log(version_dir, files)
            if connect is not None:
                connect(staged)
            move_into_place(staged, version_dir / "App", work_root, engine.replace, package_path=package_path, version=version,
                            log=log, skip=skip, replace=True)
        return Populated({}, None)
    finally:
        remove_tree(work)


# ---------------------------------------------------------------------------
# Two copies
# ---------------------------------------------------------------------------


def settle_copies(
    engine: Engine, package_path: Path, name: str, state: VersionState, kept: PackageFiles, *, needs_app: bool, just_unpacked: bool = False,
) -> Settled:
    """Delete one of the two copies of a version's files: ``App.7z`` when the version needs its ``App``, else ``App``.

    A copy that does not have the files of the log is no copy. So nothing is deleted unless the other one is good, and of a good and a
    damaged one the damaged one goes only when it is the archive: a changed ``App`` may hold something the user wants.

    Parameters
    ----------
    engine : Engine
        The machine and its 7-Zip.
    package_path : Path
        The package root.
    name : str
        The package.
    state : VersionState
        The version.
    kept : PackageFiles
        The files of the package.
    needs_app : bool
        Whether the version is active, or waits to be activated.
    just_unpacked : bool
        Whether this run has compared all of ``App`` with the log already.

    Returns
    -------
    Settled
        What was deleted, and why; or why both stay.

    Raises
    ------
    OSError
        If a file cannot be read, or the copy cannot be deleted (it is then unchanged).
    """
    version, skip = state.name, skipped_paths(state.manifest, kept)
    app, archive = state.path / "App", archive_of(state.path)
    work_root = require_work_folder(engine, package_path / DATA_DIR_NAME / "work")
    log, why = settled_log(package_path, version, skip)
    if log is None:
        return Settled(None, f"both App and {ARCHIVE_NAME} are kept: {why}")

    # Judge the archive, by its proof or by reading it now, unless App was just made from it.
    damage = None
    if not just_unpacked and not _is_proven(package_path, version):
        require_trusted_tools(engine, engine.seven_zip_path())
        try:
            prove(SevenZip(engine.system, engine.seven_zip_path()), archive, log)
            _note_proof(package_path, version)
        except (DamagedArchive, SevenZipError) as error:
            damage = str(error)

    # Judge App: when the archive goes, App is the last copy, so all of it is read.
    changed = None if just_unpacked else compare_app(app, log, skip, full=needs_app or damage is not None)
    if changed:
        hint = f"`gupkg verify {command_name(name)} --fix` restores them from {ARCHIVE_NAME}" if needs_app and damage is None else advice(name, version)
        return Settled(None, f"both App and {ARCHIVE_NAME} are kept, because files of App differ from the installed ones ({changed}); {hint}")
    if damage is not None or needs_app:
        discard(archive, work_root, engine.replace)

        # A second archive, in the place that gupkg used before, is as redundant: every file of App was compared with the log.
        if needs_app and state.path / ARCHIVE_NAME != archive and (state.path / ARCHIVE_NAME).is_file():
            discard(state.path / ARCHIVE_NAME, work_root, engine.replace)
        drop_empty_src(state.path)
        return Settled(ARCHIVE_NAME, f"it was damaged ({damage})" if damage is not None else "the version is unpacked")
    _delete_app(engine, package_path, state, kept, work_root)
    return Settled("App", f"its files are in {ARCHIVE_NAME}")


def drop_app(engine: Engine, package_path: Path, name: str, state: VersionState, kept: PackageFiles) -> str | None:
    """Delete the ``App`` of a version whose files the vendor still has, unless they are not the installed ones.

    Parameters
    ----------
    engine : Engine
        The machine.
    package_path : Path
        The package root.
    name : str
        The package.
    state : VersionState
        The version; ``plan_cleanup`` decided that it can be built again.
    kept : PackageFiles
        The files of the package.

    Returns
    -------
    str or None
        ``None`` when ``App`` is gone, otherwise why it stays.

    Raises
    ------
    OSError
        If a file cannot be read or is in use; ``App`` is unchanged.
    """
    skip = skipped_paths(state.manifest, kept)
    if not is_disposable(state.name):
        log, why = settled_log(package_path, state.name, skip)
        if log is None:
            return why
        if changed := compare_app(state.path / "App", log, skip):
            return f"its files differ from the installed ones ({changed}). {advice(name, state.name)}"
    _delete_app(engine, package_path, state, kept, require_work_folder(engine, package_path / DATA_DIR_NAME / "work"))
    return None


def advice(name: str, version: str) -> str:
    """Return the three ways out when the files of a version differ from the installed ones.

    Parameters
    ----------
    name, version : str
        The package and the version.

    Returns
    -------
    str
        One sentence for each cause.
    """
    return (
        f"If the program keeps data there: `gupkg pkg persist {command_name(name)} PATH`. If you changed it on purpose: `gupkg pkg accept {command_name(name, version)}`. "
        f"If it is damaged: `gupkg install {command_name(name, version)} --refresh`"
    )


def compare_times(files: Mapping[str, FileRecord], log: Mapping[str, FileRecord]) -> bool:
    """Return whether a file has another modification time than its record in the log.

    Parameters
    ----------
    files, log : mapping of str to FileRecord
        The files on the disk and the log, which have the same contents.

    Returns
    -------
    bool
        Whether any time differs.
    """
    times = {path.casefold(): item.mtime_ns for path, item in log.items()}
    return any(times.get(path.casefold()) != item.mtime_ns for path, item in files.items())


# ---------------------------------------------------------------------------
# Shared with gupkg.packing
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


def _delete_app(engine: Engine, package_path: Path, state: VersionState, kept: PackageFiles, work_root: Path) -> None:
    """Delete the ``App`` of an old version, after saving persisted data in it that ``data`` does not have.

    What ``data`` has is newer: it was saved when the version was left.
    """
    app, data = state.path / "App", package_path / "data"
    items = named_items(kept.persisted(state.manifest), app)
    hand_back(engine.system, app, data, [item for item in items if not os.path.lexists(data / item)])
    discard(app, work_root, engine.replace)


def prove(tool: SevenZip, archive: Path, files: Mapping[str, FileRecord], *, listing_only: bool = False) -> None:
    """Read *archive* back and require that it holds the files of the log.

    Sizes and CRC-32 are compared, not names: the listing is text, in which an unusual name may not survive. Unpacking compares each
    file under its name. With *listing_only* the contents are not read: an archive that was cut off is noticed, flipped bits are not.
    """
    emit(Step(f"reading {archive.name} back"))
    entries = [entry for entry in tool.listing(archive).entries if not entry.is_dir]
    if Counter((entry.size, entry.crc32) for entry in entries) != Counter((item.size, item.crc32) for item in files.values()):
        raise DamagedArchive(f"{archive} does not hold the files of {LOG_NAME}")
    try:
        check_member_set((entry.path for entry in entries), repeats=False)
    except UnsafePath as error:
        raise DamagedArchive(f"{archive} could not be unpacked by gupkg: {error}; rename that file") from error
    if listing_only:
        return
    with progress_bar("verifying", sum(item.size for item in files.values())) as show:
        tool.test(archive, show)


def _state_of_copies(version_dir: Path) -> dict[str, object]:
    """Return what a proof holds for: the size and time of the archive, and the hash of the log."""
    status = archive_of(version_dir).stat()
    return {
        "size": status.st_size, "mtime_ns": status.st_mtime_ns,
        "log_sha256": hashlib.sha256((version_dir / LOG_NAME).read_bytes()).hexdigest(),
    }


def _note_proof(package_path: Path, version: str) -> None:
    """Write into the receipt that the archive holds the files of the log as both are now."""
    update_receipt(package_path, version, {"packed": _state_of_copies(package_path / version)})


def _is_proven(package_path: Path, version: str) -> bool:
    """Return whether the proof in the receipt is still about these two files."""
    proof = (read_receipt(package_path, version).data or {}).get("packed")
    return proof is not None and proof == _state_of_copies(package_path / version)
