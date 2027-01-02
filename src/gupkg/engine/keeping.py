"""Run ``gupkg pkg pack`` and ``pkg persist``: how the files of the versions in a root are kept.

Usage and API
-------------
``pack_versions(engine, view, version, scope)`` packs the old versions of a package, or the named one, ``pack_as(...)`` one under a name of
its own, and ``copy_versions(...)`` copies them to a source. ``try_levels(...)`` tries the compression levels on a sample of one.
``persist_paths(...)`` moves data out of ``App`` into ``data``. Each returns a ``PackageResult``.

Implementation Approach
-----------------------
Packing deletes nothing; ``cleanup`` deletes the ``App`` that is not needed any more. Moving data copies and compares first; the original is renamed away only then, and put back when the link cannot be made.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Sequence
from pathlib import Path

from ..core import format_bytes
from ..catalog.catalog import not_installed
from ..catalog.local import DATA_DIR_NAME, canonical_path
from ..catalog.packagefiles import write_persist
from ..model.plan import EXIT_FAILED, PackageResult
from ..model.state import PackageView, VersionState, path_matcher
from ..model.scope import Scope
from ..model.version import ARCHIVE_NAME, command_name, is_own_version, is_version_name, split_version
from ..report.events import Step, Warning, emit
from ..services.http import file_digest
from ..services.safepath import UnsafePath, check_member_name, is_reparse_point
from ..services.unpack.sevenzip import DEFAULT_PACK_LEVEL
from ..system.port import Mode
from .context import Engine, require_work_folder
from .discard import delete_leftover, put_aside, require_unused
from .filelog import name_key, scan_app, settled_log
from .packed import PackError, pack_app, warn_about_markers
from .packtrial import Trial, run_trials, suggest
from .planner import PlanError, needs_app
from .portable import PortableError, copy_whole, scratch_name
from .sourcing import copy_in_root, copy_to_source


def pack_versions(engine: Engine, view: PackageView, version: str | None, scope: Scope, level: str = DEFAULT_PACK_LEVEL) -> PackageResult:
    """Pack one version of a package, or every old one; no ``App`` is deleted.

    Parameters
    ----------
    engine : Engine
        The machine.
    view : PackageView
        The package.
    version : str, optional
        The version, which may be the active one; every one that is neither active nor next in line when omitted.
    scope : Scope
        The scope of the run, for the result and the advice at the end.
    level : str
        The name of one of ``PACK_LEVELS``. An archive that is there already stays as it is.

    Returns
    -------
    PackageResult
        ``packed``, ``unchanged`` when there was nothing to pack, or a failure that names each version that could not be packed. Its
        warnings name the markers that were changed, which no archive has.

    Raises
    ------
    PlanError
        If the named version has no ``App``, or the package is gupkg itself.
    """
    # gupkg runs from its own versions, and going back to one must work without gupkg's help.
    if view.name.casefold() == "gupkg":
        raise PlanError("gupkg itself is not packed: its old versions are what a failed update goes back to")
    chosen = [state for state in view.local.valid_versions if state.populated and not needs_app(view, state.name)]
    if version is not None:
        chosen = [_with_app(view, version)]

    # Each version is packed on its own: one that cannot be packed does not stop the others.
    packed, present, failed, warnings = [], [], [], []
    for state in chosen:
        try:
            before = sum(item.stat().st_size for item in (state.path / "App").rglob("*") if item.is_file())
            done = pack_app(engine, view.path, view.name, state, view.local.kept, level=level, sources=scope.stores)
        except (PackError, OSError) as error:
            failed.append(str(error))
            emit(Warning(failed[-1]))
            continue
        (packed if done.made else present).append(state.name)
        emit(Step(f"packed {view.name} {state.name}: {format_bytes(before)} -> {format_bytes(done.size)}" if done.made
                  else f"{view.name} {state.name} has an {ARCHIVE_NAME} with the same files already ({format_bytes(done.size)})", "ok"))
        warnings.append(warn_about_markers(view.path, view.name, state, view.local.kept, scope.stores))

    # Say what frees the space, and where the archives are not safe from.
    if ready := [*packed, *present]:
        if any(not needs_app(view, item) for item in ready):
            emit(Step(f"every App is still there. To delete those of old versions that are packed: gupkg cleanup {command_name(view.name)}", "info"))
        folders = [scope.source_name(item) for item in (*scope.stores, *scope.offline_stores)]
        emit(Step("the packed versions are on the same disk as the program. To keep a copy on another drive:", "info"))
        if not folders:
            emit(Step("    gupkg source add backup E:\\gupkg-backup", "info"))
        emit(Step(f"    gupkg pkg pack {command_name(view.name)} -o {folders[0] if folders else 'backup'}", "info"))
    note = "; ".join(filter(None, (
        f"packed {', '.join(packed)}" if packed else "", f"{', '.join(present)} packed already" if present else "",
    )))
    if not note:
        active = f"; to pack the active one: gupkg pkg pack {command_name(view.name, view.installed.version)}" if view.installed is not None else ""
        note = f"no old version has an App to pack{active}"
    return _pack_result(engine, view, scope.mode, version, failed, packed, {"packed": packed, "present": present, "note": note}, warnings)


def pack_as(engine: Engine, view: PackageView, version: str | None, as_version: str, scope: Scope, level: str = DEFAULT_PACK_LEVEL) -> PackageResult:
    """Pack the files of a version as they are now as a new version of the package; the old one and the active one stay as they are.

    Parameters
    ----------
    engine : Engine
        The machine.
    view : PackageView
        The package.
    version : str, optional
        The version that is packed; it must be named.
    as_version : str
        The name of the new version, ``VERSION.local.N``.
    scope : Scope
        The scope of the run.
    level : str
        The name of one of ``PACK_LEVELS``.

    Returns
    -------
    PackageResult
        ``packed``, or a failure that says why not.

    Raises
    ------
    PlanError
        If the version is not named or has no files, the new name does not fit, or the package is gupkg itself.
    """
    state = _named_for_copy(view, version, as_version)
    failed = []
    try:
        folder = copy_in_root(engine, scope, view, state, as_version, level)
    except (PackError, OSError, ValueError) as error:
        failed.append(str(error))
        emit(Warning(failed[-1]))
    else:
        emit(Step(f"packed the files of {view.name} {state.name} as version {as_version} ({folder})", "ok"))
        emit(Step(f"{state.name} and the active version are as they were. To use the new one: gupkg switch {command_name(view.name)} {as_version}", "info"))
        _say_where_data_is(view)
    return _pack_result(engine, view, scope.mode, as_version if not failed else state.name, failed, [as_version] * (not failed), {
        "packed": [as_version] * (not failed), "from": state.name, "note": f"packed {state.name} as {as_version}",
    })


def copy_versions(
    engine: Engine, scope: Scope, view: PackageView, version: str | None, source: Path, as_version: str | None = None,
    level: str = DEFAULT_PACK_LEVEL, check: bool = False,
) -> PackageResult:
    """Copy one version of a package, or every one that has files, into a source; the root stays as it is.

    Parameters
    ----------
    engine : Engine
        The machine.
    scope : Scope
        The scope of the run.
    view : PackageView
        The package.
    version : str, optional
        The version; all with files, the active one included, when omitted.
    source : Path
        The folder of the source.
    as_version : str, optional
        A version name of its own for the copy (``VERSION.local.N``); only with *version*.
    level : str
        The name of one of ``PACK_LEVELS``.
    check : bool
        Read the copies that are there already completely: compare their checksums, or prove and certify them.

    Returns
    -------
    PackageResult
        ``packed``, ``unchanged`` when the source has everything already, or a failure that names each version that was not copied. Its
        warnings name the markers that were changed, which no copy has.

    Raises
    ------
    PlanError
        If the named version has no files, the new name cannot name a version, or the package is gupkg itself.
    """
    if view.name.casefold() == "gupkg":
        raise PlanError("gupkg itself is not packed: it takes its versions only from its own recipe")
    if as_version is not None:
        _named_for_copy(view, version, as_version)
    chosen = [state for state in view.local.valid_versions if state.populated or state.packed]
    if version is not None:
        chosen = [state for state in chosen if state.name.casefold() == version.casefold()]
        if not chosen:
            raise PlanError(f"{view.name} {version} has no files here to copy")

    # Each version is copied on its own: one that cannot be copied does not stop the others.
    copied, there, failed, warnings = [], [], [], []
    for state in chosen:
        try:
            (copied if copy_to_source(engine, scope, view, state, source, as_version, level, check) else there).append(state.name)
        except (PackError, OSError, ValueError) as error:
            failed.append(str(error))
            emit(Warning(failed[-1]))
            continue
        if as_version is None and state.populated:
            warnings.append(warn_about_markers(view.path, view.name, state, view.local.kept, scope.stores))
    place = scope.source_name(source)
    read = "read completely now, and certified" if check else "its list of files agrees; the contents were not read again"
    note = "; ".join(filter(None, (
        f"copied {', '.join(copied)} to {place}" if copied else "", f"{', '.join(there)} already in {place} ({read})" if there else "",
    ))) or "no version has files to copy"
    if copied or there or not failed:
        emit(Step(note, "ok"))
    if copied and as_version is not None:
        emit(Step(f"it is version {as_version} there. To use it: gupkg switch {command_name(view.name)} {as_version}", "info"))
    if copied:
        _say_where_data_is(view)
    if (copied or there) and source not in (*scope.stores, *scope.offline_stores):
        free = "NAME" if any(scope.source_name(item).casefold() == "backup" for item in (*scope.stores, *scope.offline_stores)) else "backup"
        emit(Step(f"{source} is no source, so gupkg does not look there. To add it:", "info"))
        emit(Step(f'    gupkg source add {free} "{source}"', "info"))
    return _pack_result(engine, view, scope.mode, version, failed, copied, {"packed": copied, "present": there, "note": note}, warnings)


def try_levels(engine: Engine, view: PackageView, version: str | None, seconds: int, mode: Mode) -> PackageResult:
    """Compress a sample of one version with every level, and say what each would give and which one to take.

    Parameters
    ----------
    engine : Engine
        The machine.
    view : PackageView
        The package.
    version : str, optional
        The version; the active one, or else the newest with files, when omitted.
    seconds : int
        The longest time for each level.
    mode : Mode
        The mode of the run, for the result.

    Returns
    -------
    PackageResult
        ``tested``, with one entry for each level and the suggested one, or a failure. The package is as it was.

    Raises
    ------
    PlanError
        If the version has no ``App`` to take a sample of.
    """
    # The files of the versions of one program are alike, so one version answers for all.
    ready = [state for state in view.local.valid_versions if state.populated]
    wanted = version or (view.installed.version if view.installed is not None else None)
    state = next((item for item in ready if wanted is not None and item.name.casefold() == wanted.casefold()), None)
    if state is None and version is None and ready:
        state = ready[-1]
    if state is None:
        raise PlanError(f"{view.name} {version or ''}".rstrip() + " has no App here to try the levels on")

    try:
        unpacked, sampled, trials = run_trials(engine, view.path, state, view.local.kept, seconds)
    except (PackError, OSError) as error:
        failure = {"code": "not-tested", "message": str(error)}
        return PackageResult(view.name, "pack", False, "failed", state.name, None, mode, EXIT_FAILED, failure, None, engine.log_path(view.path))
    best, reason = suggest(trials, unpacked)

    # The table, then what its numbers cannot know, then the advice.
    emit(Step(f"{view.name} {state.name}: {format_bytes(unpacked)}, judged by a sample of {format_bytes(sampled)}", "ok"))
    emit(Step("\n".join((
        f"{'level':<8}{'archive':>12}{'of App':>9}{'saves':>12}{'speed':>13}{'time':>12}", *(_trial_row(item, unpacked) for item in trials),
    ))))
    emit(Step("estimates: the disks may be slower than the fast levels, max gets slower on much data, and reading the archive back comes on top", "info"))
    emit(Step("a sample cannot show repeated data that is far apart, which high (256 MB) and max (2048 MB) find: their archive may be smaller", "info"))
    note = f"suggestion: --level {best} ({reason})" if best else reason
    emit(Step(note, "ok"))
    rows = [{
        "level": item.level, "ratio": item.ratio, "bytes_per_second": round(item.speed), "seconds": round(unpacked / item.speed) if item.speed else None,
        "size": None if item.ratio is None else round(unpacked * item.ratio),
    } for item in trials]
    return PackageResult(
        view.name, "pack", True, "tested", state.name, None, mode, 0, None, None, engine.log_path(view.path), (),
        {"levels": rows, "suggested": best, "unpacked_size": unpacked, "sample_size": sampled, "note": note},
    )


def _trial_row(trial: Trial, unpacked: int) -> str:
    """Return the line of the table for one level; a level that did not finish has a speed but no size."""
    cost = f"{format_bytes(round(trial.speed)) + '/s':>13}{_duration(unpacked / trial.speed):>12}" if trial.speed else f"{'?':>13}{'?':>12}"
    if trial.ratio is None:
        return f"{trial.level:<8}{'?':>12}{'?':>9}{'?':>12}{cost}  not finished in time"
    size = min(round(unpacked * trial.ratio), unpacked)
    return f"{trial.level:<8}{format_bytes(size):>12}{size / unpacked:>9.1%}{format_bytes(unpacked - size):>12}{cost}"


def _duration(seconds: float) -> str:
    """Return a time in hours or minutes, as exact as an estimate is."""
    minutes = seconds / 60
    return "under 1 min" if minutes < 1 else f"{minutes:.0f} min" if minutes < 90 else f"{minutes / 60:.1f} h"


def persist_paths(engine: Engine, view: PackageView, paths: Sequence[str], mode: Mode) -> PackageResult:
    """Move data that the active version keeps in ``App`` into ``data``, now and for every version.

    A folder becomes a link to ``data``. A file is copied there, and again whenever the version is left.

    Parameters
    ----------
    engine : Engine
        The machine.
    view : PackageView
        The package.
    paths : sequence of str
        Files or folders below ``App``.
    mode : Mode
        The mode of the run. In the system root ``data`` can be changed only by administrators, like the program itself.

    Returns
    -------
    PackageResult
        ``persisted``.

    Raises
    ------
    PlanError
        If the package is not installed.
    PortableError
        If a path does not exist, leaves ``App``, or ``data`` already holds something else there. What was done for the paths before it stays.
    AppInUse
        If a program uses a file below a path.
    """
    state, kept = _with_app(view, None), view.local.kept
    known = kept.persisted(state.manifest)
    done = list(kept.persist)
    for given in paths:
        # Accept the path as verify prints it and as a person writes it.
        try:
            path = check_member_name(given)
        except UnsafePath as error:
            raise PortableError(f"'{given}' must be a file or folder below App: {error}") from error
        folded = path.casefold()
        others = [item.replace("\\", "/").casefold() for item in (*known, *done)]
        if path_matcher(others)(path):
            emit(Step(f"{path} is persisted already", "info"))
            continue
        if inner := [item for item in others if item.startswith(folded + "/")]:
            raise PortableError(f"'{path}' contains {', '.join(inner)}, which is persisted already; name the other folders in it instead")

        # Another version will use the data of this one under the path, so what the user has there leaves its App first.
        for other in view.local.versions:
            own = kept.persisted(other.manifest)
            if other.populated and other.name != state.name and not any(f"{folded}/".startswith(f"{item.casefold()}/") for item in own):
                log = settled_log(view.path, other.name, own)[0] or {}
                put_aside(other.path / "App", [path], log, state.path / "App", view.path, other.name)
        _move_out(engine, view.path, state, path)

        # The list is written after each path, so a later failure forgets nothing that was moved.
        done.append(path)
        write_persist(view.path, done)
        emit(Step(f"{path} is kept in {view.path / 'data' / path}", "ok"))
    return PackageResult(view.name, "persist", True, "persisted", state.name, None, mode, log=engine.log_path(view.path), details={"persist": done})


# --- supporting helpers ---


def _named_for_copy(view: PackageView, version: str | None, as_version: str) -> VersionState:
    """Return the version that ``--as`` packs, with its files; refuse a new name that would sort wrong or hide a version of the vendor."""
    if view.name.casefold() == "gupkg":
        raise PlanError("gupkg itself is not packed: it takes its versions only from its own recipe")
    if version is None:
        raise PlanError(f"--as packs one version: name it, as in {view.name}@VERSION")
    state = view.local.version(version)
    if state is None or not state.valid:
        raise PlanError(f"{view.name} has no valid version {version}{': ' + '; '.join(state.problems) if state is not None else ''}")
    if not (state.populated or state.packed):
        raise PlanError(f"{view.name} {version} has no files here to pack")
    base, number = split_version(as_version)
    wanted = split_version(state.name)[0]
    if not (is_version_name(as_version) and is_own_version(as_version) and number.isdecimal() and base.casefold() == wanted.casefold()):
        raise PlanError(f"--as {as_version} is refused: a copy of {state.name} is called {wanted}.local.N, with a number for N, as in {wanted}.local.1")
    return state


def _say_where_data_is(view: PackageView) -> None:
    """Say that an archive has only the program: whoever restores it elsewhere would otherwise wonder where the settings are."""
    if (view.path / "data").is_dir():
        emit(Step(f"the settings and data of {view.name} are not in the archive; they are in {view.path / 'data'}", "info"))


def _pack_result(
    engine: Engine, view: PackageView, mode: Mode, version: str | None, failed: Sequence[str], packed: Sequence[str], details: dict,
    warnings: Sequence[str | None] = (),
) -> PackageResult:
    """Return the result of a run that packed, with the text of everything that *failed* and the *warnings* that there are."""
    error = {"code": "not-packed", "message": "; ".join(failed)} if failed else None
    if failed:
        details = {key: value for key, value in details.items() if key != "note"}  # the summary shows a note instead of the reason
    return PackageResult(
        view.name, "pack", not failed, "failed" if failed else "packed" if packed else "unchanged", version, None, mode,
        EXIT_FAILED if failed else 0, error, None, engine.log_path(view.path), tuple(filter(None, warnings)), details,
    )


def _with_app(view: PackageView, version: str | None) -> VersionState:
    """Return the version *version*, or the active one, which must be valid and have an ``App``."""
    if version is None and view.installed is None:
        if view.unknown_active is not None:
            raise not_installed(view)
        raise PlanError(f"'{view.name}' is not installed; name a version: {view.name}@VERSION")
    state = view.local.version(version or view.installed.version)
    if state is None or not state.valid:
        raise PlanError(f"{view.name} has no valid version {version or view.installed.version}")
    if not state.populated:
        raise PlanError(f"{view.name} {state.name} is packed already" if state.packed else f"{view.name} {state.name} has no App")
    return state


def _move_out(engine: Engine, package_path: Path, state: VersionState, path: str) -> None:
    """Copy *path* of the active ``App`` to ``data``, compare the copy, and put a link in the place of a folder."""
    source, target = state.path / "App" / path, package_path / "data" / path
    for folder in (package_path / "data", *source.parents[: len(Path(path).parts)]):
        if is_reparse_point(folder):
            raise PortableError(f"{folder} is a link; nothing is moved through it")

    # An earlier run may have been stopped between the steps: go on where it ended.
    if is_reparse_point(source):
        if target.is_dir() and canonical_path(engine.system.read_link(source) or source) == canonical_path(target):
            return
        raise PortableError(f"{source} is a link to another place; nothing was changed")
    if not source.exists():
        if not target.exists():
            raise PortableError(f"{source} does not exist")
        source.parent.mkdir(parents=True, exist_ok=True)
        if target.is_dir():
            engine.system.create_junction(source, target)
        else:
            shutil.copy2(target, source)
        return

    # A folder is copied below a scratch name, so a file in ``data`` under its own name is always complete.
    if source.is_dir():
        for folder, folders, files in os.walk(source):
            if links := [Path(folder, name) for name in (*folders, *files) if is_reparse_point(Path(folder, name))]:
                raise PortableError(f"{links[0]} is a link; a folder with links is not moved. Nothing was changed")
        require_unused(source)
    if not target.exists():
        copy_whole(source, target)
    if _contents(source) != _contents(target):
        raise PortableError(f"{target} already holds something else than {source}; nothing was changed in App. Decide which one is right and delete the other")
    if not source.is_dir():
        return

    # The original leaves App only now; it comes back when the link cannot be made.
    old = require_work_folder(engine, package_path / DATA_DIR_NAME / "work") / scratch_name("persisted")
    engine.replace(source, old)
    try:
        engine.system.create_junction(source, target)
    except (OSError, RuntimeError):
        engine.replace(old, source)
        raise
    delete_leftover(old)


def _contents(path: Path) -> dict[str, str] | str:
    """Return the SHA-256 of a file, or of every file of a folder by path."""
    if path.is_dir():
        return {name_key(name): item.sha256 for name, item in scan_app(path).items()}
    return file_digest(path)[0]
