"""Run ``gupkg pkg pack``, ``pkg accept`` and ``pkg persist``: how the files of the versions in a root are kept.

Usage and API
-------------
``pack_versions(engine, view, version, scope)`` packs the old versions of a package, ``copy_versions(...)`` copies them to a source. ``accept_files(...)`` makes the present files of a
version the ones it is compared with. ``persist_paths(...)`` moves data out of ``App`` into ``data``. Each returns a ``PackageResult``.

Implementation Approach
-----------------------
Packing ends in ``settle_copies``, the code of ``cleanup``, which deletes the ``App`` that is not needed any more. Moving data copies and
compares first; the original is renamed away only then, and put back when the link cannot be made.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Sequence
from pathlib import Path

from ..catalog.local import DATA_DIR_NAME, canonical_path
from ..catalog.packagefiles import write_persist
from ..model.plan import EXIT_FAILED, PackageResult
from ..model.state import PackageView, VersionState
from ..model.scope import Scope
from ..model.version import ARCHIVE_NAME, command_name, is_version_name
from ..report.console import format_bytes
from ..report.events import Step, Warning, emit
from ..services.http import file_digest
from ..services.safepath import UnsafePath, check_member_name, is_reparse_point
from ..system.port import Mode
from .context import Engine, require_work_folder
from .discard import delete_leftover, put_aside, require_unused
from .filelog import scan_app, settled_log, skipped_paths, write_log
from .packed import PackError, pack_app, settle_copies
from .planner import PlanError, needs_app
from .portable import PortableError, copy_whole, scratch_name
from .sourcing import copy_to_source


def pack_versions(engine: Engine, view: PackageView, version: str | None, scope: Scope) -> PackageResult:
    """Pack one version of a package, or every old one, and free the space of its ``App``.

    Parameters
    ----------
    engine : Engine
        The machine.
    view : PackageView
        The package.
    version : str, optional
        The version; every one that is neither active nor next in line when omitted.
    scope : Scope
        The scope of the run, for the result and the advice at the end.

    Returns
    -------
    PackageResult
        ``packed``, ``unchanged`` when there was nothing to pack, or a failure that names each version that could not be packed.

    Raises
    ------
    PlanError
        If the named version is active, waiting to be activated or has no files, or the package is gupkg itself.
    """
    # gupkg runs from its own versions, and going back to one must work without gupkg's help.
    if view.name.casefold() == "gupkg":
        raise PlanError("gupkg itself is not packed: its old versions are what a failed update goes back to")
    chosen = [state for state in view.local.valid_versions if state.populated and not needs_app(view, state.name)]
    if version is not None:
        chosen = [_named(view, version)]

    # Each version is packed on its own: one that cannot be packed does not stop the others.
    packed, failed, warnings = [], [], []
    for state in chosen:
        try:
            before = sum(item.stat().st_size for item in (state.path / "App").rglob("*") if item.is_file())
            # An archive that is there already is judged first; a damaged one goes, and a new one is made.
            settled = settle_copies(engine, view.path, view.name, state, view.local.kept, needs_app=False) if state.packed else None
            made = settled is None or settled.removed == ARCHIVE_NAME
            size = pack_app(engine, view.path, view.name, state, view.local.kept) if made else (state.path / ARCHIVE_NAME).stat().st_size
        except (PackError, OSError) as error:
            failed.append(str(error))
            emit(Warning(failed[-1]))
            continue
        packed.append(state.name)
        emit(Step(f"packed {view.name} {state.name}: {format_bytes(before)} -> {format_bytes(size)}", "ok"))

        # Deleting App is the business of cleanup; that it cannot be deleted now does not undo the packing.
        try:
            if made:
                settled = settle_copies(engine, view.path, view.name, state, view.local.kept, needs_app=False)
        except OSError as error:
            settled = None
            warnings.append(f"{view.name} {state.name} is packed, but its App stays: {error}. `gupkg cleanup {command_name(view.name)}` deletes it later")
        if settled is not None and settled.removed != "App":
            warnings.append(f"{view.name} {state.name}: {settled.why}")
        for warning in warnings[-1:]:
            emit(Warning(warning))

    # Say what happened, and where the archives are not safe from.
    if packed:
        folders = [scope.source_name(item) for item in (*scope.stores, *scope.offline_stores)]
        emit(Step("the packed versions are on the same disk as the program. To keep a copy on another drive:", "info"))
        if not folders:
            emit(Step("    gupkg source add backup E:\\gupkg-backup", "info"))
        emit(Step(f"    gupkg pkg pack {command_name(view.name)} -o {folders[0] if folders else 'backup'}", "info"))
    note = f"packed {', '.join(packed)}" if packed else "no old version has an App to pack"
    error = {"code": "not-packed", "message": "; ".join(failed)} if failed else None
    return PackageResult(
        view.name, "pack", not failed, "failed" if failed else "packed" if packed else "unchanged", version, None, scope.mode,
        EXIT_FAILED if failed else 0, error, None, engine.log_path(view.path), tuple(warnings), {"packed": packed, "note": note},
    )


def copy_versions(
    engine: Engine, scope: Scope, view: PackageView, version: str | None, source: Path, as_version: str | None = None,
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
        Another version name for the copy; only with *version*.

    Returns
    -------
    PackageResult
        ``packed``, ``unchanged`` when the source has everything already, or a failure that names each version that was not copied.

    Raises
    ------
    PlanError
        If the named version has no files, the new name cannot name a version, or the package is gupkg itself.
    """
    if view.name.casefold() == "gupkg":
        raise PlanError("gupkg itself is not packed: it takes its versions only from its own recipe")
    if as_version is not None and (version is None or not is_version_name(as_version)):
        raise PlanError("--as takes one version of one package and a name that a version folder can have")
    chosen = [state for state in view.local.valid_versions if state.populated or state.packed]
    if version is not None:
        chosen = [state for state in chosen if state.name.casefold() == version.casefold()]
        if not chosen:
            raise PlanError(f"{view.name} {version} has no files here to copy")

    # Each version is copied on its own: one that cannot be copied does not stop the others.
    copied, there, failed = [], [], []
    for state in chosen:
        try:
            (copied if copy_to_source(engine, scope, view, state, source, as_version) else there).append(state.name)
        except (PackError, OSError, ValueError) as error:
            failed.append(str(error))
            emit(Warning(failed[-1]))
    place = scope.source_name(source)
    note = "; ".join(filter(None, (
        f"copied {', '.join(copied)} to {place}" if copied else "", f"{', '.join(there)} already in {place} (its list of files agrees; the contents were not read again)" if there else "",
    ))) or "no version has files to copy"
    emit(Step(note, "ok"))

    # App is only the program. Whoever restores this elsewhere would otherwise wonder where the settings are.
    if copied and (view.path / "data").is_dir():
        emit(Step(f"the settings and data of {view.name} are not in the copy; they are in {view.path / 'data'}", "info"))
    error = {"code": "not-packed", "message": "; ".join(failed)} if failed else None
    return PackageResult(
        view.name, "pack", not failed, "failed" if failed else "packed" if copied else "unchanged", version, None, scope.mode,
        EXIT_FAILED if failed else 0, error, None, engine.log_path(view.path), (), {"packed": copied, "present": there, "note": note},
    )


def accept_files(engine: Engine, view: PackageView, version: str | None, mode: Mode) -> PackageResult:
    """Make the present files of a version the ones that ``verify`` compares with.

    Parameters
    ----------
    engine : Engine
        The machine.
    view : PackageView
        The package.
    version : str, optional
        The version; the active one when omitted.
    mode : Mode
        The mode of the run, for the result.

    Returns
    -------
    PackageResult
        ``accepted``.

    Raises
    ------
    PlanError
        If the version has no ``App``, or none is named and none is active.
    """
    state = _with_app(view, version)
    files = scan_app(state.path / "App", skipped_paths(state.manifest, view.local.kept))
    write_log(state.path, files)
    note = f"the {len(files)} files of {state.name} are now the reference"
    emit(Step(note, "ok"))
    return PackageResult(view.name, "accept", True, "accepted", state.name, None, mode, log=engine.log_path(view.path),
                         details={"files": len(files), "note": note})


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
        The mode of the run; only the user root is supported.

    Returns
    -------
    PackageResult
        ``persisted``.

    Raises
    ------
    PlanError
        If the run is in system mode or the package is not installed.
    PortableError
        If a path does not exist, leaves ``App``, or ``data`` already holds something else there. What was done for the paths before it stays.
    AppInUse
        If a program uses a file below a path.
    """
    # In the system root every user would write into one folder that only an administrator may change.
    if mode is Mode.SYSTEM:
        raise PlanError("persisted data in the system root would be shared by all users, who may not write there; install the package in the user root")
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
        if any(folded == item or folded.startswith(item + "/") for item in others):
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


def _named(view: PackageView, version: str) -> VersionState:
    """Return the version *version* when it may be packed."""
    state = _with_app(view, version)
    if needs_app(view, state.name):
        raise PlanError(f"{view.name} {state.name} is active or waits to be activated, so it is not packed")
    return state


def _with_app(view: PackageView, version: str | None) -> VersionState:
    """Return the version *version*, or the active one, which must be valid and have an ``App``."""
    if version is None and view.installed is None:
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
        return {name.casefold(): item.sha256 for name, item in scan_app(path).items()}
    return file_digest(path)[0]
