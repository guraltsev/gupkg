"""Get the files of ``[[source.extra]]`` for the steps of a package, and unpack one of them when a step asks for it.

Usage and API
-------------
``gather_extra(engine, client, source, found, folder, held, name=..., version=..., started=...)`` finds and checks every extra file and returns their
paths, places and downloads; it raises ``AppNotMade``, which names every file that cannot be had.
``warn_if_no_room(engine, files, work, name, version)`` says when the disk is too small for everything that is in them.
``unpacker_for(engine, paths, name, version)`` returns what ``ctx.unpack(file, folder)`` of a hook does.

Implementation Approach
-----------------------
The files may be as large as a game, so a step uses them where they are (``gupkg.engine.holding``), and nobody can change one until the caller
closes *held*, after the last step. A download has another name in the download cache, and a saved one may have another name in ``src``, so
each gets a hard link with the name in the recipe. That is a second name of the same file, and is held too, or a step could move it into
``App`` and change the original through it later. A download was hashed when it was complete, and is not read again for that.
An administrator run uses such a link too for a file that a step could start from a folder that standard users can change.

A file is copied only where such a link is needed and not possible, and when an administrator run finds it on no local NTFS drive. All files are there before the first step runs, because a step may change the machine and is never run a second time.

A file is unpacked aside on the same disk and then moved into its place. So nothing of it can be written through a link, and a file that
is there already is replaced, as an installer of a DLC does.
"""

from __future__ import annotations

import os
import shutil
import zipfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, suppress
from pathlib import Path

from ..core import format_bytes
from ..model.checksum import ChecksumError, check_before_download
from ..model.manifest import ExtraFile, Source
from ..model.version import SRC_NAME
from ..report.events import Step, Warning, emit, phase
from ..selfmgmt.elevation import UntrustedLocationError
from ..services.artifact import ArchiveNotFound, fetch_artifact, fetch_held, take_file, unchanged
from ..services.hooks import HookError, HookPaths
from ..services.http import Download, HttpClient
from ..services.safepath import UnsafePath, confine, is_reparse_point, remove_tree
from ..services.target import no_room
from ..services.unpack import LOCAL_ARCHIVE_LIMITS, UnpackError, UnpackPlan, unpack_artifact
from ..services.unpack.detect import detect_kind
from ..services.unpack.sevenzip import SevenZip, SevenZipError
from ..services.workfolder import remove_work
from .context import Engine, require_trusted_tools
from .holding import holding, on_same_drive, second_name
from .installerextract import unpack_inno
from .places import AppNotMade, Place, Places, name_file
from .portable import scratch_name

# What Windows says about a file that cannot be held because a program has it open for writing.
_SHARING_VIOLATION = 32


def gather_extra(
    engine: Engine, client: HttpClient, source: Source, found: Places | None, folder: Path, held: ExitStack, *, name: str, version: str,
    started: bool,
) -> dict[str, tuple[Path, Place, Download | None]]:
    """Find every extra file of a recipe in the first place where it has the checksum of the recipe, and keep it from being changed.

    Parameters
    ----------
    engine : Engine
        Its scope says from where an administrator run has to copy.
    client : HttpClient
        Downloads what is in no ``src``, into the download cache.
    source : Source
        The ``[source]`` of the recipe.
    found : Places, optional
        Where the files can be had; what turns out to be bad is noted there. Without it only the addresses are used.
    folder : Path
        The folder for links and copies, in the work folder of the package. It is created when there is one.
    held : ExitStack
        Gets what releases the files. Close it after the last step and before *folder* is deleted.
    name, version : str
        Package name and version, used in messages.
    started : bool
        Whether a step may start one of the files (``may_start_files``).

    Returns
    -------
    dict of str to tuple of Path, Place and Download
        The file to use by the name in the recipe, each with the place that it came from and, if that is an address, the download.

    Raises
    ------
    AppNotMade
        If a file cannot be had. All the others were tried too, so the message names every one.
    gupkg.services.target.TargetError
        If the disk has too little space for the files that are copied.
    """
    if not source.extra:
        return {}
    found = found or Places(extra={item.file: (Place("address"),) if item.download_url is not None else () for item in source.extra})
    with phase("Fetch"):
        # Nothing is copied when it is clear that the disk is too small.
        first = {item.file: next((place for place in found.extra[item.file] if not place.refused), None) for item in source.extra}
        needed = sum(place.path.stat().st_size for file, place in first.items()
                     if place is not None and place.path is not None and place.path.is_file() and _must_copy(engine, file, place.path, folder.parent, started))
        if needed > shutil.disk_usage(folder.parent).free:
            raise no_room(folder.parent, f"a copy of the extra files of {name} {version}", needed)

        # Downloads come first: when one fails, no large file was read for nothing.
        files: dict[str, tuple[Path, Place, Download | None]] = {}
        problems: dict[str, list[str]] = {}
        for item in sorted(source.extra, key=lambda item: first[item.file] is None or first[item.file].kind != "address"):
            problems[item.file] = []
            if taken := _take_first(engine, client, item, found, folder, held, problems[item.file], started):
                files[item.file] = taken
    if lacking := [item.file for item in source.extra if item.file not in files]:
        reasons = "; ".join(dict.fromkeys(reason for file in lacking for reason in problems[file]))
        message = f"{name} {version} cannot be made without {', '.join(lacking)}: {reasons or 'there is no such file in any src, and it has no download_url'}"
        raise AppNotMade(message, (message,), ArchiveNotFound(message))
    return {item.file: files[item.file] for item in source.extra}


def _take_first(
    engine: Engine, client: HttpClient, item: ExtraFile, found: Places, folder: Path, held: ExitStack, problems: list[str], started: bool,
) -> tuple[Path, Place, Download | None] | None:
    """Return the first good file for *item*, its place and its download; each that is passed over gets a warning and goes into *problems*."""
    for place in found.extra[item.file]:
        key = (place.path or item.download_url, item.sha256)
        problem = place.refused or found.damaged.get(key)
        if not problem:
            try:
                if place.path is not None:
                    return _take(engine, item, place, place.path, folder, held, started), place, None
                with ExitStack() as first:
                    download = fetch_held(first, lambda: fetch_artifact(client, item.download_url, expected_sha256=item.sha256)).download
                    return _take(engine, item, place, download.path, folder, held, started), place, download
            except (ChecksumError, OSError) as error:
                remove_tree(folder / item.file)
                if place.path is not None and getattr(error, "winerror", None) == _SHARING_VIOLATION:
                    problem = f"{place.path} is not used: a program has it open for writing. Wait until it is copied, or close the program"
                else:
                    problem = f"{place.path} cannot be used: {error}" if place.path is not None and str(place.path) not in str(error) else str(error)
                found.damaged[key] = problem
        emit(Warning(problem))
        problems.append(problem)
    return None


def _take(engine: Engine, item: ExtraFile, place: Place, path: Path, folder: Path, held: ExitStack, started: bool) -> Path:
    """Check the file at *path*, hold it and return the path to use: its own, or one in *folder* for a link or a copy."""
    here = folder / item.file
    with ExitStack() as holds:
        # From here on the file stays what it is, so it is read only once. The cache of an administrator run belongs to administrators.
        there = holds.enter_context(holding(engine, path, started=started and place.path is not None, work=folder.parent))
        if place.path is not None and (linked := _link_on_the_way(path)):
            raise OSError(f"{linked} is a link and is not followed")
        (path,), why, renamed = there.paths, there.why_copy, not _has_name(path, item.file)
        linked = renamed or bool(there.why_link)
        used = here if why or linked else path
        if used != path:
            here.parent.mkdir(parents=True, exist_ok=True)
        if linked and not why:
            try:
                second_name(path, here, holds)
            except OSError as error:
                why = f"{there.why_link or f'it is called {path.name} in {path.parent}'}, and no hard link in the work folder is possible ({error})"
        if why:
            emit(Step(f"copying {item.file} ({format_bytes(path.stat().st_size)}): {why}", "info"))
        if why or place.path is not None:
            take_file(
                path, name=here.name, sha256=item.sha256, url=item.download_url, sha256_from=None, copy_to=here if why else None,
                verification=check_before_download(item.download_url or "", item.sha256, None),
            )
        # Of a copied file the original is not needed any more.
        if why:
            holds.close()
            holds.enter_context(unchanged(here))
        held.push(holds.pop_all())
    return used


def warn_if_no_room(engine: Engine, files: Sequence[Path], work: Path, name: str, version: str) -> None:
    """Warn before the first step runs when the disk has no room for everything in the extra files, as far as the archives list it.

    Only a step knows what it unpacks, and each unpacking checks its own need. A file whose size when unpacked is not known counts nothing.

    Parameters
    ----------
    engine : Engine
        The tools that list an archive.
    files : sequence of Path
        The checked files.
    work : Path
        The folder in which they are unpacked.
    name, version : str
        Package name and version, used in the message.
    """
    needed, free = sum(_unpacked_size(engine, path) for path in files), shutil.disk_usage(work).free
    if needed > free:
        emit(Warning(
            f"the extra files of {name} {version} hold {format_bytes(needed)}, and {work.anchor} has {format_bytes(free)} free: "
            "if its steps unpack all of them, the disk is too small"
        ))


def unpacker_for(engine: Engine, paths: HookPaths, name: str, version: str) -> Callable[[str | Path, str | Path], Path]:
    """Return the function behind ``ctx.unpack(file, folder)``: it unpacks an archive or an Inno Setup installer, and runs neither.

    Parameters
    ----------
    engine : Engine
        The tools and the limits of gupkg.
    paths : HookPaths
        The paths of the hook: its extra files, and the work folder that *folder* has to be in.
    name, version : str
        Package name and version, used in messages.

    Returns
    -------
    callable
        Takes the name of an extra file or the path of any file, and a folder in ``App`` or in the work folder; a relative one is meant
        below ``App``. It returns the folder. A file that is there already is replaced.
    """
    def unpack(file: str | Path, folder: str | Path) -> Path:
        """Unpack *file* into *folder*; see ``unpacker_for``."""
        source, title = _file_of(paths.files, file)
        target = Path(os.path.abspath(paths.app / folder))
        root = next((item for item in (paths.app, paths.work) if target.is_relative_to(item)), None)
        if root is None:
            raise HookError(f"ctx.unpack writes only into App or the work folder, and {target} is in neither")
        try:
            if target != root:
                confine(root, target.relative_to(root).as_posix())
        except UnsafePath as error:
            raise HookError(f"ctx.unpack cannot write to {target}: {error}") from error

        # Nobody knows the length of a path in a file that no checksum vouches for, so only the files of the recipe get the wide limits.
        scratch, tool = paths.work / scratch_name("unpack"), engine.seven_zip_path()
        limits = LOCAL_ARCHIVE_LIMITS if source in paths.files.values() else engine.limits
        require_trusted_tools(engine, tool)
        scratch.mkdir()
        try:
            result, kind = scratch / "result", detect_kind(engine.system, source, title, tool)
            if kind == "exe":
                result.mkdir()
                emit(Step(f"unpacking {title} without running it", "info"))
                seconds = limits.extract_seconds if limits is LOCAL_ARCHIVE_LIMITS else engine.installer_timeout
                unpack_inno(engine, source, result, scratch, f"{title} of {name} {version}", seconds)
            elif kind == "file":
                raise HookError(f"{title} is neither an archive nor an installer that gupkg can unpack; copy it from ctx.files instead")
            else:
                unpack_artifact(engine.system, source, result, UnpackPlan(), filename=title, seven_zip=tool, limits=limits)
            target.mkdir(parents=True, exist_ok=True)
            replaced = _move_over(result, target)
        except UnpackError as error:
            name_file(error, source)
            raise
        finally:
            remove_work(scratch)
        emit(Step(f"unpacked {title} into {target.relative_to(paths.work)}" + (f"; it replaced {replaced} file(s)" if replaced else ""), "ok"))
        return target

    return unpack


# --- supporting helpers ---


def _has_name(path: Path, file: str) -> bool:
    """Return whether a file already has the name that the recipe gives it."""
    return path.name.casefold() == Path(file).name.casefold()


def _must_copy(engine: Engine, file: str, path: Path, work: Path, started: bool) -> bool:
    """Return whether a file in a ``src`` is known to need a copy: this run may not use it there, or it needs a link and is on another disk."""
    # A file that cannot be held now is not used either; the reason is said when its turn comes.
    with suppress(OSError), holding(engine, path, started=started, work=work) as there:
        return bool(there.why_copy) or (not _has_name(path, file) and not on_same_drive(path, work))
    return False


def _link_on_the_way(path: Path) -> Path | None:
    """Return the first link between a file and the ``src`` that it is in, which appeared after the file was found."""
    for item in (path, *path.parents):
        if is_reparse_point(item):
            return item
        if item.name.casefold() == SRC_NAME:
            break
    return None


def _unpacked_size(engine: Engine, path: Path) -> int:
    """Return the size that the listing of a ZIP or 7z archive gives for its files, or 0 when there is none."""
    with suppress(OSError, SevenZipError, UnpackError, UntrustedLocationError, ValueError, zipfile.BadZipFile):
        kind = detect_kind(engine.system, path)
        if kind == "zip":
            with zipfile.ZipFile(path) as archive:
                return sum(item.file_size for item in archive.infolist())
        if kind == "7z":
            require_trusted_tools(engine, engine.seven_zip_path())
            return sum(entry.size for entry in SevenZip(engine.system, engine.seven_zip_path()).listing(path, "7z").entries)
    return 0


def _file_of(files: Mapping[str, Path], file: str | Path) -> tuple[Path, str]:
    """Return the path of an extra file that is given by its name, or the path that is given, and its name, which a saved file lacks."""
    if str(file) in files:
        return files[str(file)], Path(file).name
    path = Path(file)
    if not path.is_absolute():
        raise HookError(f"{file} is no extra file of this version; there is {', '.join(files) or 'none'} ([[source.extra]])")
    if not path.is_file():
        raise HookError(f"{path} does not exist")
    return path, next((Path(name).name for name, item in files.items() if item == path), path.name)


def _move_over(source: Path, target: Path) -> int:
    """Move everything in *source* into *target*, and return how many files that were there it replaced."""
    replaced = 0
    for entry in sorted(source.iterdir()):
        there = target / entry.name
        if not os.path.lexists(there):
            os.replace(entry, there)
        elif is_reparse_point(there) or there.is_dir() != entry.is_dir():
            raise HookError(f"{entry.name} cannot be unpacked to {there}: what is there is a link, or a folder in the place of a file")
        elif entry.is_dir():
            replaced += _move_over(entry, there)
        else:
            # Windows replaces no file that is marked read-only.
            remove_tree(there)
            os.replace(entry, there)
            replaced += 1
    return replaced
