"""The public entry points of the engine: install, update, switch, uninstall, cleanup, verify and repair.

``update`` of a bare name first asks the package's vendor with its recipe and writes and prepares a newer version
(``gupkg.engine.lookup``), then switches to the newest prepared local version like an install. Each entry point takes
explicit targets, resolves every target once (install mode, root, package, registry entry), runs the targets one after
another, continues past a failure and returns typed results. Nothing here prints: a front end renders the results and the
events, supplies a ``confirm`` callable for the questions the design allows (``uninstall --purge``, several targets, a
download nothing vouches for under ``checksum.missing = "ask"``), and may stop the run
between packages (decision D37: the package that is running finishes cleanly, the rest are reported as skipped).
``plan`` resolves and plans without changing anything and returns the data of ``--plan --json``.

Usage and API
-------------
Build an ``Engine`` and call ``run_batch(engine, requests)`` with ``Request`` objects, or one of the named wrappers
(``install``, ``update``, ``switch``, ``uninstall``, ``cleanup``, ``verify``, ``repair``). The result is a
``BatchResult``; ``plan(engine, requests)`` returns plans (and failures) instead. ``cleanup_root`` prunes what belongs
to a whole root: logs beyond the retention and registry trees that are not the active one.

Implementation Approach
-----------------------
A target is resolved inside the scope of the run by ``gupkg.targets.resolve_target`` (which applies the admission rules of
an elevated run), the catalog decides which local version is chosen (the tracker runs only in the look of ``update``), the
planner turns the choice into data, and the executor runs it. Every exception of one target becomes that target's failed result, so a
batch never stops half way because of one package.
"""

from __future__ import annotations

import os
import shutil
import traceback
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

from ..catalog.catalog import (
    Candidate,
    Catalog,
    CatalogError,
    ListFilter,
    NoValidVersion,
    NoVersionKnown,
    NotFound,
    NotInstalled,
    needs_repair,
    not_installed,
    manifest_modes,
)
from ..catalog.local import DATA_DIR_NAME, GROUP_MARKER, is_inside, scan_package
from ..catalog.record import mark_uninstalled, read_install_record, why_maybe_installed, write_install_record
from ..catalog.registry import cache_state, registry_cache_dir
from ..distcopy import COPIED, DIVERGED, CopyResult, DistributionRefused, copy_distribution
from ..model.checksum import ChecksumError
from ..model.manifest import (
    APP_MISSING_ERROR,
    NEEDS_NEWER_GUPKG,
    Manifest,
    ManifestKind,
    NeedsNewerGupkg,
    invalid_checksum_problem,
    parse_manifest,
    require_gupkg_version,
)
from ..model.plan import (
    EXIT_INPUT,
    EXIT_INTERNAL,
    BatchResult,
    CopyIn,
    InstallPlan,
    PackageResult,
    Phase,
    PlanStep,
    Request,
    effect_key,
)
from ..model.scope import InputNeeded, Scope, check_supported
from ..model.settings import LAYER_ROOT, Settings
from ..system.port import Mode
from ..model.state import InstallRecord, Link, PackageView, Root
from ..core import write_bytes_atomic
from ..model.version import ARCHIVE_NAME, MANIFEST_NAME, TRACKER_DIR_NAME, command_name, compare_versions, is_own_version
from ..targets import ResolvedTarget, TargetRequest, resolve_target
from ..report.events import Diagnostic, Error, Prompt, Step, Warning, emit, package_scope
from ..report.logfile import expired_logs, prune_logs
from ..services.hooks import ScriptFailed
from ..services.safepath import is_reparse_point, remove_tree
from ..services.unpack.sevenzip import DEFAULT_PACK_LEVEL
from ..services.workfolder import WORK_IS_YOUNG, work_rest
from .appbuild import registry_known_hash, with_known_hash
from .backup import backup_versions, plan_backup
from .context import Engine
from .definitions import definition_record, definition_state, refresh_definition
from .discard import replaced_folder
from .lookup import UNUSABLE_COPY, VENDOR_UNREACHABLE, look_one, plan_first_look, plan_one
from .sourcing import find_changed, find_copy, find_raw, prove_raw
from .effects import desired_effects, effect_context, find_unowned, verify_each
from .errors import describe, failure, with_details
from .effects import launchers_find_gupkg
from .executor import (
    ExecutionInput,
    execute_cleanup,
    execute_install,
    execute_uninstall,
    prune_empty_package,
    sync_registry_tracker,
)
from .filelog import LOG_NAME, FileLogError, compare_published, may_have_accepted_files, read_published, scan_app, skipped_paths
from .health import Diagnosis, diagnose, outdated_files, unknown_keys
from .keeping import copy_versions, pack_as, pack_versions, persist_paths, try_levels
from .locks import PackageBusy, package_lock
from .places import Places, find_places
from .planner import (
    ActiveUnknown,
    CannotBeMade,
    Chosen,
    CleanupFacts,
    CleanupPlan,
    InvalidVersion,
    PlanError,
    NameIndex,
    UnownedFile,
    check_names,
    check_names_between,
    check_unowned,
    from_vendor,
    needs_app,
    plan_cleanup,
    plan_install,
    plan_uninstall,
)
from .purging import judge_purge
from .receipts import list_receipts, read_receipt, update_receipt
from .versionfolder import has_recipe, require_free_folder, take_back_version

# A work entry younger than this is never removed by ``cleanup`` (it may belong to a run that is still going).
WORK_MIN_AGE = timedelta(hours=24)
# The newest gupkg that refuses a settings file with ``install.keep_sources``.
_LAST_WITHOUT_KEEP_SOURCES = "1.1.29"


# ---------------------------------------------------------------------------
# Named entry points
# ---------------------------------------------------------------------------


def install(
    engine: Engine, selectors: Sequence[str], *, refresh: bool = False, skip: str | None = None, overwrite: Sequence[str] = (),
    ignore_saved: bool = False,
) -> BatchResult:
    """Install the named packages (a package that is installed is repaired); a tracker is never run.

    Parameters
    ----------
    engine : Engine
        The machine and the callbacks of the run.
    selectors : sequence of str
        The package names, paths or ``name@version`` selectors to act on.
    refresh : bool
        Rebuild a rebuildable ``App`` that is already populated.
    skip : str or None
        The checksum-skip option of the command line.
    overwrite : sequence of str
        The kinds of unowned file that may be replaced (``--overwrite=KINDS``).
    ignore_saved : bool
        Make the ``App`` from the address or the script, and use no ``src``.

    Returns
    -------
    BatchResult
        One ``PackageResult`` per target, in order.
    """
    return run_batch(engine, [
        Request("install", item, refresh=refresh, skip=skip, overwrite=tuple(overwrite), ignore_saved=ignore_saved) for item in selectors
    ])


def update(
    engine: Engine, selectors: Sequence[str], *, skip: str | None = None, check_only: bool = False,
    download_only: bool = False, overwrite: Sequence[str] = (), refresh_recipe: bool = False,
) -> BatchResult:
    """Ask each package's vendor for its newest version, download and verify it, and switch to it (issue 038 §3.1).

    ``name@version`` switches to that local version without asking the vendor.

    Parameters
    ----------
    engine : Engine
        The machine and the callbacks of the run.
    selectors : sequence of str
        The package names, paths or ``name@version`` selectors to act on.
    skip : str or None
        The checksum-skip option of the command line.
    check_only : bool
        Ask the vendor and report what is newer; write nothing.
    download_only : bool
        Write and prepare the newer version without switching to it.
    overwrite : sequence of str
        The kinds of unowned file that may be replaced (``--overwrite=KINDS``).
    refresh_recipe : bool
        Replace each package's own update recipe with the followed registry's, keeping the old one.

    Returns
    -------
    BatchResult
        One ``PackageResult`` per target, in order.
    """
    return run_batch(engine, [
        Request("update", item, skip=skip, check_only=check_only, download_only=download_only, overwrite=tuple(overwrite),
                refresh_recipe=refresh_recipe)
        for item in selectors
    ])


def switch(engine: Engine, selector: str, version: str, *, overwrite: Sequence[str] = ()) -> BatchResult:
    """Activate another known version of an installed package (the explicit way back).

    Parameters
    ----------
    engine : Engine
        The machine and the callbacks of the run.
    selector : str
        The installed package.
    version : str
        The known version to activate.
    overwrite : sequence of str
        The kinds of unowned file that may be replaced (``--overwrite=KINDS``).

    Returns
    -------
    BatchResult
        One ``PackageResult`` per target, in order.
    """
    return run_batch(engine, [Request("switch", selector, version=version, overwrite=tuple(overwrite))])


def uninstall(engine: Engine, selectors: Sequence[str], *, purge: bool = False) -> BatchResult:
    """Remove the integration of the named packages; ``purge`` also deletes the package root and its data.

    Parameters
    ----------
    engine : Engine
        The machine and the callbacks of the run.
    selectors : sequence of str
        The package names, paths or ``name@version`` selectors to act on.
    purge : bool
        Also delete the package root, including its data folder (confirmed first).

    Returns
    -------
    BatchResult
        One ``PackageResult`` per target, in order.
    """
    return run_batch(engine, [Request("uninstall", item, purge=purge) for item in selectors])


def cleanup(
    engine: Engine, selectors: Sequence[str], *, keep: int = 1, bundled: bool = False, sweep: bool = False
) -> BatchResult:
    """Remove old ``App`` folders, receipts and work folders of the named packages (never run automatically, D43).

    A named package that another run holds fails with ``package-busy``; with *sweep* (a pass over every package of a root,
    not a list the user wrote) it is left alone and reported as ``locked``.

    Parameters
    ----------
    engine : Engine
        The machine and the callbacks of the run.
    selectors : sequence of str
        The package names, paths or ``name@version`` selectors to act on.
    keep : int
        How many older versions keep their ``App``.
    bundled : bool
        Also drop bundled gupkg copies inside version directories.
    sweep : bool
        Whether the call is a pass over a whole root.

    Returns
    -------
    BatchResult
        One ``PackageResult`` per target, in order.
    """
    return run_batch(engine, [Request("cleanup", item, keep=keep, bundled=bundled, sweep=sweep) for item in selectors])


def verify(engine: Engine, selectors: Sequence[str], *, fix: bool = False) -> BatchResult:
    """Report the health of the named packages; ``fix`` re-applies integration and rebuilds a missing ``App``.

    Parameters
    ----------
    engine : Engine
        The machine and the callbacks of the run.
    selectors : sequence of str
        The package names, paths or ``name@version`` selectors to act on.
    fix : bool
        Repair what can be repaired, then diagnose again.

    Returns
    -------
    BatchResult
        One ``PackageResult`` per target, in order.
    """
    return run_batch(engine, [Request("verify", item, fix=fix) for item in selectors])


def link(engine: Engine, selector: str, entry: str | None = None, *, unlink: bool = False) -> BatchResult:
    """Make a package follow the registry entry *entry* (``registry/name``), its own name's entry again, or none (*unlink*).

    Parameters
    ----------
    engine : Engine
        The machine and the callbacks of the run.
    selector : str
        The package.
    entry : str or None
        The ``registry/name`` entry to follow; ``None`` follows the entry of the package's own name.
    unlink : bool
        Follow no registry entry.

    Returns
    -------
    BatchResult
        One ``PackageResult`` per target, in order.
    """
    return run_batch(engine, [Request("link", selector, link_to=entry, unlink=unlink)])


def repair(engine: Engine, selectors: Sequence[str], *, skip: str | None = None, overwrite: Sequence[str] = ()) -> BatchResult:
    """Re-apply the integration and rebuild a missing ``App`` of installed packages.

    Parameters
    ----------
    engine : Engine
        The machine and the callbacks of the run.
    selectors : sequence of str
        The package names, paths or ``name@version`` selectors to act on.
    skip : str or None
        The checksum-skip option of the command line.
    overwrite : sequence of str
        The kinds of unowned file that may be replaced (``--overwrite=KINDS``).

    Returns
    -------
    BatchResult
        One ``PackageResult`` per target, in order.
    """
    return run_batch(engine, [Request("repair", item, skip=skip, overwrite=tuple(overwrite)) for item in selectors])


# ---------------------------------------------------------------------------
# One call with several targets
# ---------------------------------------------------------------------------


class _Target:
    """One resolved target of a call: its request, the resolved mode and the catalog of its settings; *later* is what a look leaves to be kept."""

    def __init__(self, request: Request, resolved: ResolvedTarget, catalog: Catalog) -> None:
        self.request, self.resolved, self.catalog = request, resolved, catalog
        self.names = _RootNames(catalog)
        self.later: list[Callable[[], tuple[dict[str, Any], tuple[str, ...]]]] = []


class _RootNames:
    """The name ownership of one root, read once per command and kept current while the command's packages are run.

    Every target of a call shares one of these, so a batch of N packages reads the install records once, and a package that was
    just installed, changed or removed is read again alone (``reload``).
    """

    def __init__(self, catalog: Catalog) -> None:
        self.catalog, self._index = catalog, None

    def index(self) -> NameIndex:
        """Return the index, reading the root's install records the first time.

        Returns
        -------
        NameIndex
            Which installed package provides each name.
        """
        if self._index is None:
            self._index = NameIndex(self.catalog.installed_effects())
        return self._index

    def reload(self, scope: Scope, package: str) -> None:
        """Read the install record of *package* again after an operation on it (the rest of the root is not read).

        Parameters
        ----------
        scope : Scope
            The scope that locates the package folder.
        package : str
            The package whose record changed.
        """
        if self._index is None:
            return
        try:
            record = read_install_record(scope.package_dir(package)).record
        except (ValueError, OSError):
            self._index = None  # unknown what changed: read the root again when it is next needed
            return
        if record is not None and record.effects:
            self._index.set(package, record.effects)
        else:
            self._index.drop(package)


class _UpToDate(Exception):
    """Signal that ``update`` found nothing newer than ``current``."""

    def __init__(self, view: PackageView, mode: str | None) -> None:
        super().__init__(f"{view.name} is up to date")
        self.view, self.mode = view, mode


def run_batch(engine: Engine, requests: Sequence[Request]) -> BatchResult:
    """Run the requests one after another and return one result per request.

    The targets are resolved once. The run continues past a failure.
    When ``engine.cancel()`` becomes true the package that is running finishes, and every later one is reported as
    ``skipped`` and left unchanged.

    Parameters
    ----------
    engine : Engine
        The machine and the callbacks of the run.
    requests : sequence of Request
        The targets and their options.

    Returns
    -------
    BatchResult
        One ``PackageResult`` per request, in order.
    """
    # Resolve every target first and refuse name clashes among them before anything is created.
    resolved: list[_Target | PackageResult] = [_resolve(engine, request) for request in requests]
    _share_names(resolved)
    _refuse_shared_names(engine, resolved)

    # One package after another; a stop request is honoured between packages (decision D37).
    results: list[PackageResult] = []
    stopped = False
    for request, item in zip(requests, resolved):
        if isinstance(item, PackageResult):
            results.append(item)
            continue
        stopped = stopped or engine.cancel()
        if stopped:
            results.append(PackageResult(request.selector, request.operation, True, "skipped", exit_code=EXIT_INPUT))
            continue
        # Run the package, then refresh its names in the shared index for the packages that follow.
        results.append(_run_one(engine, item, len(requests) == 1))
        item.names.reload(item.resolved.scope, results[-1].package)
    return BatchResult(tuple(results))


def plan(engine: Engine, requests: Sequence[Request]) -> list[InstallPlan | PackageResult]:
    """Resolve and plan every request without changing anything; a request that cannot be planned is its failure result.

    Parameters
    ----------
    engine : Engine
        The machine and the callbacks of the run.
    requests : sequence of Request
        The targets and their options.

    Returns
    -------
    list
        One ``InstallPlan`` or failed ``PackageResult`` per request, in order.
    """
    # Resolve the targets, refusing name clashes among them, as a real run would.
    found: list[InstallPlan | PackageResult] = []
    targets = [_resolve(engine, request) for request in requests]
    _share_names(targets)
    _refuse_shared_names(engine, targets)
    # Plan each resolved target; "nothing newer" and any other planning failure become that target's result.
    for request, target in zip(requests, targets):
        if isinstance(target, PackageResult):
            found.append(target)
            continue
        try:
            found.append(_plan_one(engine, target))
        except _UpToDate as nothing:
            found.append(PackageResult(nothing.view.name, request.operation, True, "up-to-date", nothing.view.installed.version if nothing.view.installed else None, mode=nothing.mode))
        except (ActiveUnknown if request.sweep else ()) as unknown:
            found.append(_left_alone(request.selector, unknown))
        except Exception as error:  # noqa: BLE001 - a plan that cannot be made is that target's result
            found.append(failure(request.selector, request.operation, error))
    return found


def _resolve(engine: Engine, request: Request) -> _Target | PackageResult:
    """Resolve one request to its mode, root and catalog, or to the failure that stops this target only."""
    try:
        resolved = resolve_target(
            TargetRequest(request.selector, request.operation, engine.no_input),
            scope=engine.scope, system=engine.system, env=engine.env,
        )
        catalog = Catalog(resolved.scope, engine.system)
        target = _Target(request, resolved, catalog)
        _require_supported_mode(target)
        return target
    except Exception as error:  # noqa: BLE001 - every failure of one target is that target's result
        result = failure(request.selector, request.operation, error)
        data = result.error or {}
        emit(Error(f"{request.selector}: {data.get('message', error)}", data.get("hint")))
        return result


def _share_names(targets: list[_Target | PackageResult]) -> None:
    """Make every target of the call share the first one's name index, so the root's records are read once per call."""
    found = [item for item in targets if isinstance(item, _Target)]
    for item in found[1:]:
        item.names = found[0].names


def _refuse_shared_names(engine: Engine, targets: list[_Target | PackageResult]) -> None:
    """Refuse, before anything is created, the targets of one command that would provide the same name.

    Two install-like targets (``install``, ``update``, ``switch``, ``repair``) that put the same shim, wrapper, shortcut or
    environment variable on the machine are both replaced by their failed result, naming both. A target that cannot be planned is
    left to its own run, which reports why.
    """
    # Only install-like targets put names on the machine, and only two or more can clash.
    installing = [
        index for index, item in enumerate(targets)
        if isinstance(item, _Target) and item.request.operation in ("install", "update", "switch", "repair")
    ]
    if len(installing) < 2:
        return
    # Plan each target without side effects to learn the names it would provide.
    wanted: dict[str, tuple[int, Sequence]] = {}
    for index in installing:
        item = targets[index]
        try:
            planned = _prepare_install(engine, item, execute=False).plan
        except Exception:  # noqa: BLE001 - the real run of this target reports whatever stops it
            continue
        wanted.setdefault(planned.package, (index, tuple(change.effect for change in planned.effects if change.action != "remove")))
    # Replace each clashing target by its failed result, naming both packages.
    refused = check_names_between({name: effects for name, (_, effects) in wanted.items()})
    for name, error in refused.items():
        index = wanted[name][0]
        request = targets[index].request
        result = failure(request.selector, request.operation, error)
        emit(Error(f"{request.selector}: {error}", None))
        targets[index] = result


def _require_supported_mode(target: _Target) -> None:
    """Refuse a mode the chosen version does not support, before elevation and before any work (design 6.2).

    ``resolve_target`` can judge a path or a named version; for a bare name the version is chosen here. A request
    that cannot choose a version yet (nothing installed, nothing newer) is left to the operation itself.
    """
    # Only a bare-name install-like request needs its version chosen here.
    request, resolved = target.request, target.resolved
    selection = resolved.resolved
    if request.operation not in ("install", "update", "switch", "repair") or selection is None or resolved.source is not None:
        return
    # Choose the version without side effects and read its manifest; if that is not possible yet, leave the judgment to the operation.
    view = selection.view
    try:
        candidate, _ = _choose(None, target, view, False)
        if candidate.source != "local":
            manifest = parse_manifest((candidate.path / MANIFEST_NAME).read_text(encoding="utf-8-sig"))
        else:
            state = view.local.version(candidate.version) if view.local is not None else None
            manifest = state.manifest if state is not None else None
    except (CatalogError, PlanError, _UpToDate, OSError, ValueError):
        return
    # Refuse the mode when the manifest does not list it.
    if manifest is not None:
        check_supported(
            resolved.scope, manifest.modes, command=request.operation, name=view.name, version=candidate.version,
            installed=view.installed.version if view.installed is not None else None,
        )


def _run_one(engine: Engine, target: _Target, sole: bool) -> PackageResult:
    """Run one resolved target inside its package scope and turn anything it raises into its failed result."""
    # Work out the package name and folder that logs and the lock belong to.
    request, context = target.request, target.resolved.scope
    view = target.resolved.resolved.view if target.resolved.resolved is not None else None
    if view is not None:
        name = view.name
    elif target.resolved.source is not None:
        name = target.resolved.source.parent.name
    else:
        name = request.selector
    if target.resolved.source is not None:
        # A distribution folder is only the copy's source (design 21.4): logs, lock and receipt belong to the destination.
        path = context.package_dir(name) if _safe_name(name) else context.root
    else:
        path = view.path if view is not None and view.path is not None else context.package_dir(name) if _safe_name(name) else context.root
    # An operation that cannot create a package leaves a missing folder missing: no package log, no lock (the run log has it all).
    absent = request.operation not in ("install", "repair", "switch") and not Path(path).exists()
    idle = path != context.root and _is_known_idle(engine, path)
    # Run under the package's log scope and lock; every outcome, including failure, becomes the result.
    with package_scope(name, path, root=str(context.root), sole=sole, **({"log": False} if absent else {})) as scope:
        try:
            with nullcontext() if absent else _held(engine, request, context, name, path), _staying_idle(engine, path) if idle else nullcontext():
                result = _dispatch_and_keep(engine, target)
        except PackageBusy as busy:
            # A sweep over a whole root leaves a busy package alone; a package the user named, like every other operation,
            # fails naming the holder.
            if not (request.operation == "cleanup" and request.sweep):
                result = failure(name, request.operation, busy, mode=context.mode, log=engine.log_path(path))
                emit(Error(str(busy), busy.hint))
            else:
                emit(Warning(f"{name} is in use and was left alone: {busy}"))
                result = PackageResult(
                    name, "cleanup", True, "locked", mode=context.mode, warnings=(str(busy),), details={"locked": True},
                )
        # Nor does it stop at a package of which it may not delete anything; after an older gupkg that can be every uninstalled one.
        except (ActiveUnknown if request.sweep else ()) as unknown:
            emit(Step(str(unknown), "detail"))
            result = _left_alone(name, unknown)
        # Nothing newer than ``current`` is a success, not a failure.
        except _UpToDate as nothing:
            emit(Step(f"{nothing.view.name} is up to date", "detail"))
            result = PackageResult(
                name, request.operation, True, "up-to-date", nothing.view.installed.version if nothing.view.installed else None,
                mode=context.mode, log=engine.log_path(path),
            )
        # Any other failure is this package's result; unexpected ones also log their traceback.
        except Exception as error:  # noqa: BLE001 - one package's failure must not stop the batch
            result = failure(name, request.operation, error, mode=context.mode, log=engine.log_path(path))
            data = result.error or {}
            emit(Error(str(data.get("message", error)), data.get("hint")))
            if result.exit_code == EXIT_INTERNAL:
                emit(Diagnostic(traceback.format_exc()))
        # The end of the package says what a person reads on its line: the versions, and a short reason when there is one.
        note = result.details.get("note") if isinstance(result.details.get("note"), str) else None
        if note is None and result.error:
            note = str(result.error.get("message", "")).strip().split("\n")[0] or None
        scope.result.update({"ok": result.ok, "status": result.status, "version": result.version, "previous": result.previous,
                             **({"note": note} if note else {})})
    return result


def _left_alone(name: str, error: ActiveUnknown) -> PackageResult:
    """Return the result of a sweep for a package of which it deletes nothing, because its active version is not known."""
    return PackageResult(name, "cleanup", True, "active-unknown", details={"why": str(error)})


def _is_known_idle(engine: Engine, path: Path) -> bool:
    """Return whether a package is known not to be installed, before the run writes a log that looks like an installation."""
    if not os.path.lexists(path):
        return True
    local, read = scan_package(path, engine.system), read_install_record(path)
    return local.current.status == "absent" and read.problem is None and why_maybe_installed(local, read) is None


@contextmanager
def _staying_idle(engine: Engine, path: Path) -> Iterator[None]:
    """Note afterwards that a package is still not installed, when what the run wrote, such as a record, a receipt or a log, says otherwise."""
    try:
        yield
    finally:
        if os.path.lexists(path) and why_maybe_installed(scan_package(path, engine.system), read_install_record(path)) is not None:
            with suppress(OSError, ValueError):
                mark_uninstalled(path)


def _held(engine: Engine, request: Request, context: Scope, name: str, path: Path):
    """Return the lock one operation holds on one package: every operation that changes it, never a read-only verify."""
    changes = request.operation != "verify" or request.fix
    if not changes or not _safe_name(name) or path == context.root:
        return nullcontext()
    return package_lock(engine.system, path, request.operation, engine.now, scope=context)


def _safe_name(name: str) -> bool:
    """Return whether *name* can name a package folder."""
    return bool(name) and not any(part in ("", ".", "..") for part in name.split("/")) and ":" not in name and "\\" not in name


def _dispatch_and_keep(engine: Engine, target: _Target) -> PackageResult:
    """Run the operation of a target, and then keep what a look downloaded for it, also when the version could not be activated."""
    try:
        result = _dispatch(engine, target)
    except Exception:
        for keep in target.later:
            keep()
        raise
    for keep in target.later:
        kept, warnings = keep()
        # The result of an update has the details of its look apart.
        details = {"look": {**result.details["look"], **kept}} if "look" in result.details else kept
        result = with_details(replace(result, warnings=(*result.warnings, *warnings)), details)
    return result


def _dispatch(engine: Engine, target: _Target) -> PackageResult:
    """Run the operation of the request on its resolved target."""
    # Route the request to the handler of its operation; ``verify`` is the default. An update of a bare name asks the vendor
    # first; ``name@version`` switches to that local version.
    operation = target.request.operation
    view = target.resolved.resolved.view if target.resolved.resolved is not None else None
    if operation in ("install", "update", "switch", "repair") and view is not None and view.path is not None:
        _name_old_work(engine, view.path)
    if operation == "update" and not _names_version(target):
        return _update(engine, target)
    if target.request.refresh_definition:
        return _refresh_definition(engine, target)
    if operation == "install" and target.resolved.scope.only_source is not None and target.resolved.resolved is not None:
        # A bare install of an installed package repairs its active version, which no source is asked for.
        view = target.resolved.resolved.view
        if view.installed is not None and not target.resolved.resolved.named_version:
            only = target.resolved.scope.only_source
            raise PlanError(f"{view.name} is installed; `gupkg update {command_name(view.name)} --from {only}` takes a newer version from {only}")
    if _is_first_install(target):
        return _install_newest(engine, target)
    if operation == "install" and _names_version(target) and target.resolved.source is None:
        failed = _fetch_named(engine, target)
        if failed is not None:
            return failed
        damaged = len(target.catalog.unusable_copies)
        try:
            return _install_like(engine, _reread(target))
        except UNUSABLE_COPY as error:
            # Every copy in the sources was damaged: the vendor may have this version too.
            if len(target.catalog.unusable_copies) == damaged:
                raise
            try:
                failed = _fetch_named(engine, _reread(target))
            except (CatalogError, PlanError, *VENDOR_UNREACHABLE):
                raise error from None
            return failed if failed is not None else _install_like(engine, _reread(target))
    # The remaining operations each have their own handler.
    if operation in ("install", "update", "switch", "repair"):
        return _install_like(engine, target)
    if operation == "uninstall":
        return _uninstall(engine, target)
    if operation == "cleanup":
        return _cleanup(engine, target)
    if operation == "link":
        return _link(engine, target)
    if operation in ("pack", "backup", "persist"):
        # These work on the version that the target names, or on the package.
        selection = target.resolved.resolved
        view, version = _view(target), selection.version if selection.named_version else None
        if operation == "pack":
            if target.request.try_seconds is not None:
                return try_levels(engine, view, version, target.request.try_seconds, target.resolved.scope.mode)
            level = target.request.level or DEFAULT_PACK_LEVEL
            if target.request.output is not None:
                _require_own_folder(target, view)
                return copy_versions(engine, target.resolved.scope, view, version, target.request.output, target.request.as_version, level, target.request.check)
            if target.request.as_version is not None:
                return pack_as(engine, view, version, target.request.as_version, target.resolved.scope, level)
            return pack_versions(engine, view, version, target.resolved.scope, level)
        if operation == "backup":
            _require_own_folder(target, view)
            return backup_versions(engine, target.resolved.scope, view, version, target.request.output, target.request.move)
        return persist_paths(engine, view, target.request.paths, target.resolved.scope.mode)
    return _verify(engine, target)


def _require_own_folder(target: _Target, view: PackageView) -> None:
    """Refuse to write a package into a source when another one of this root has the same last folder name, which is all a source knows."""
    short = view.name.rsplit("/", 1)[-1].casefold()
    other = next((item.name for item in target.catalog.list(ListFilter()).views
                  if item.local is not None and item.name != view.name and item.name.rsplit("/", 1)[-1].casefold() == short), None)
    if other is not None:
        raise PlanError(f"{view.name} and {other} would share the folder {short} in a source; rename one of them first")


def _plan_one(engine: Engine, target: _Target) -> InstallPlan:
    """Plan one resolved target for ``--plan`` (nothing is changed)."""
    # An update of a bare name asks the vendor, which a plan never does: it plans the look; the others plan the install.
    request, context = target.request, target.resolved.scope
    if request.operation == "update" and not _names_version(target):
        _require_updatable(target)
        return plan_one(engine, request, target.resolved, target.catalog)
    if _is_first_install(target):
        return _plan_newest(target)
    if request.operation == "install" and target.resolved.source is None and _is_new(target.resolved.resolved):
        # A version that nobody holds is asked of the vendor, as the run does.
        try:
            target.catalog.pick_version(target.resolved.resolved.view, target.resolved.resolved.version)
        except NotFound:
            return _plan_newest(target)
    if request.operation in ("install", "update", "switch", "repair"):
        return _prepare_install(engine, target, execute=False).plan
    # The remaining operations get a one-phase plan carrying their own details.
    view = _view(target)
    if request.operation == "uninstall":
        uninstall_plan = plan_uninstall(request, view, context)
        if not request.purge:
            return uninstall_plan
        report = judge_purge(context, view)
        extra = {"purge": {**uninstall_plan.extra["purge"], **report.data}}
        return replace(uninstall_plan, phases=(*uninstall_plan.phases, Phase("Other copies", report.steps)), extra=extra)
    # Cleanup and link add their own details to the plan; cleanup also a phase that names everything it would delete.
    extra: dict[str, object] = {}
    phases = (Phase("Resolve", (PlanStep(f"{request.operation} {view.name}"), PlanStep(context.describe()))),)
    if request.operation == "cleanup":
        cleanup_plan, steps = _describe_cleanup(engine, target, view)
        extra = {"cleanup": cleanup_plan.to_data()}
        phases = (*phases, Phase("Cleanup", steps))
    if request.operation == "backup":
        _require_own_folder(target, view)
        selection = target.resolved.resolved
        steps = plan_backup(context, view, selection.version if selection.named_version else None, request.output, request.move)
        phases = (*phases, Phase("Backup", steps))
    if request.operation == "link":
        extra = {"link": {"to": request.link_to, "unlink": request.unlink}}
    return InstallPlan(
        request.operation, view.name, view.path or context.package_dir(view.name), context.root, context.mode, None,
        view.installed.version if view.installed else None, None, None, (), phases, (), False, extra,
    )


def _plan_newest(target: _Target) -> InstallPlan:
    """Plan a first install through the recipe; a package for the other mode is refused, as the run refuses it."""
    view, scope = target.resolved.resolved.view, target.resolved.scope
    modes = manifest_modes(view.registry.tracker.path / MANIFEST_NAME)
    if modes is not None:
        check_supported(scope, modes, command="install", name=view.name)
    return plan_first_look(target.request, view, scope)


def _view(target: _Target) -> PackageView:
    """Return the local package view the target resolved to; a target that is not a local package is an error."""
    resolved = target.resolved.resolved
    if resolved is None or resolved.view.local is None:
        name = resolved.view.name if resolved is not None else target.request.selector
        raise NotInstalled(f"'{name}' is not installed or local; use `gupkg install {command_name(name)}`")
    return resolved.view


# ---------------------------------------------------------------------------
# Install, update, switch, repair
# ---------------------------------------------------------------------------


def _name_old_work(engine: Engine, package_path: Path) -> None:
    """Warn about the work folders of runs that were stopped; only ``cleanup`` deletes them."""
    work = package_path / DATA_DIR_NAME / "work"
    for name in sorted(_old_entries(engine, work)):
        emit(Warning(f"{work_rest(work / name)} was left by a run that was stopped; `gupkg cleanup {command_name(package_path.name)}` deletes it"))


def _install_like(engine: Engine, target: _Target) -> PackageResult:
    """Plan and run ``install``, ``update``, ``switch`` or ``repair`` for one target."""
    undo: list[Callable[[], None]] = []
    prepared: ExecutionInput | None = None
    fresh = False
    try:
        prepared = _prepare_install(engine, target, execute=True, undo=undo)
        fresh = not has_recipe(prepared.plan.package_path / prepared.chosen.candidate.version)
        return execute_install(engine, prepared)
    except BaseException as error:
        # A distribution that an elevated run copied before it could plan is removed again when nothing was installed.
        for step in reversed(undo):
            step()

        # A version whose App cannot be made was only just copied in: take it out again, or it would be chosen for good.
        copied = prepared.plan.copy_in if prepared is not None else None
        if not fresh or copied is None or copied.origin != "store" or not isinstance(error, UNUSABLE_COPY):
            raise
        take_back_version(prepared.plan.package_path / prepared.chosen.candidate.version)
        prune_empty_package(prepared.plan.package_path)

        # A version that was named is only taken from the next source; otherwise the next best is taken, if there is any.
        if target.request.operation == "switch":
            raise
        _leave_out(target, prepared.view, prepared.chosen.candidate.version, copied, error)
        try:
            return _install_like(engine, target)
        except (CatalogError, *UNUSABLE_COPY):
            raise error from None


def _leave_out(target: _Target, view: PackageView, version: str, copied: CopyIn, error: BaseException) -> None:
    """Stop offering the version of a source that cannot be made; the next choice says which was left out and why."""
    reason = describe(error)[1]["message"]
    if _names_version(target):
        emit(Warning(f"the copy in {copied.source} cannot be used: {reason}"))
    target.catalog.leave_out(view, version, reason)


def _refresh_definition(engine: Engine, target: _Target) -> PackageResult:
    """Take the correction of the active version's ``pkg.toml`` and apply it; nothing is downloaded."""
    view, selection = _view(target), target.resolved.resolved
    active = view.installed.version if view.installed is not None else None
    if selection.named_version and (active is None or selection.version.casefold() != active.casefold()):
        raise PlanError(f"--refresh-definition corrects the active version ({active or 'none'}), not {selection.version}; switch to it first")
    before = (view.local.version(active).path / MANIFEST_NAME).read_bytes() if active is not None and view.local.version(active) is not None else b""
    recorded = (read_receipt(view.path, active).data or {}).get("definition") if active is not None else None
    if refresh_definition(view, target.resolved.scope, discard_edits=target.request.discard_edits):
        target = _reread(target)
    try:
        return _install_like(engine, target)
    except BaseException:
        # Refused or broken off, for example because of a name that another package has: the old definition stays, so that the
        # correction is offered again.
        write_bytes_atomic(view.path / active / MANIFEST_NAME, before)
        update_receipt(view.path, active, {"definition": recorded})
        raise


def _is_first_install(target: _Target) -> bool:
    """Return whether the target is a package that is not here yet, named without a version, that a registry has a recipe for."""
    selection = target.resolved.resolved
    if target.request.operation != "install" or target.resolved.source is not None or selection is None or selection.named_version:
        return False
    return _is_new(selection)


def _is_new(selection) -> bool:
    """Return whether a package has no version here and a registry has a recipe for it.

    Data and a recipe alone do not count: an uninstalled package, or a first install that failed, leaves them.
    """
    if selection is None or selection.view.registry is None or selection.view.registry.tracker is None:
        return False
    return selection.view.local is None or not selection.view.local.versions


def _install_newest(engine: Engine, target: _Target, wanted: str | None = None) -> PackageResult:
    """Install a package for the first time (issue 041 section 4): its vendor's newest version, or a newer packed one of a store.

    When the vendor cannot be asked, a version that a registry or a store holds is installed instead, with a warning. *wanted* is
    the one version that the user named: then only the vendor is asked, and nothing else is taken.
    """
    # Copy the recipe in: with it the package is a local one, which the look of ``update`` can work on.
    request, view, scope = target.request, target.resolved.resolved.view, target.resolved.scope
    modes = manifest_modes(view.registry.tracker.path / MANIFEST_NAME)
    if modes is not None:
        check_supported(scope, modes, command="install", name=view.name)
    package_path = scope.package_dir(view.name)
    own_recipe = view.local is not None and view.local.tracker is not None
    sync_registry_tracker(engine, view, package_path, target.catalog.tracker_sync(view))

    def take_back() -> None:
        """Remove what this install wrote. A version without its files would be taken for the user's choice by the next install."""
        # A failure here must not hide the one that is being handled.
        try:
            local = _reread(target).resolved.resolved.view.local
        except (CatalogError, OSError):
            return
        for state in local.versions if local is not None else ():
            if not state.populated and not state.packed:
                take_back_version(state.path)
        if not own_recipe and package_path.is_dir() and not any(item.name not in (TRACKER_DIR_NAME, DATA_DIR_NAME) for item in package_path.iterdir()):
            remove_tree(package_path / TRACKER_DIR_NAME)
            prune_empty_package(package_path)

    # Look: write and prepare the newest version. A vendor that cannot be asked is no reason to install nothing.
    try:
        looked = look_one(engine, request, _reread(target).resolved, target.catalog, target.resolved.settings, wanted=wanted, later=target.later)
    except ScriptFailed:
        # A failed script of the package is no vendor that cannot be asked, and it may have changed the machine.
        take_back()
        raise
    except VENDOR_UNREACHABLE as error:
        take_back()
        if wanted is not None or not (view.registry.versions or target.catalog.store_candidates(view)):
            raise
        message = f"the vendor could not be asked ({describe(error)[1]['message']}); the newest version that is known without it is installed"
        emit(Warning(message))
        try:
            result = _install_like(engine, _reread(target))
        except BaseException:
            take_back()
            raise
        return with_details(replace(result, warnings=(message, *result.warnings)), {"vendor": "unreachable"})
    except BaseException:
        take_back()
        raise
    if not looked.ok or looked.status != "prepared":
        take_back()
        return replace(looked, operation="install")

    # Install what was prepared, as any version that is in the package already.
    fresh = _reread(target)
    _require_supported_mode(fresh)
    installed = _install_like(engine, fresh)
    return with_details(
        replace(installed, warnings=(*looked.warnings, *installed.warnings)),
        {"look": {key: value for key, value in looked.details.items() if key != "notes"}, "vendor": looked.details.get("vendor")},
    )


def _reread(target: _Target) -> _Target:
    """Return the target with its package read again, after versions or a recipe were written."""
    fresh = _Target(target.request, replace(target.resolved, resolved=target.catalog.resolve(target.request.selector)), target.catalog)
    fresh.names = target.names
    return fresh


def _fetch_named(engine: Engine, target: _Target) -> PackageResult | None:
    """Write and prepare the version that ``NAME@VERSION`` names when only the vendor has it, which must be its newest.

    Returns ``None`` when the version is there to be installed, else the failed result of its download.

    Raises
    ------
    NotFound
        If neither the root, a source nor the vendor offers the version.
    """
    selection, catalog = target.resolved.resolved, target.catalog
    view, version = selection.view, selection.version
    known = view.local.version(version) if view.local is not None else None
    if known is not None:
        return None
    try:
        catalog.pick_version(view, version)
        return None
    except NotFound as error:
        # A new package is asked for through the recipe of its registry.
        if _is_new(selection):
            result = _install_newest(engine, target, version)
            if result.error is None and not result.ok:
                raise NotFound(f"{error}; the vendor offers {result.version or 'nothing'}") from None
            return result
        if view.local is None or catalog.check_updates_plan(view).action != "run":
            raise
        missing = error
    looked = look_one(engine, target.request, target.resolved, catalog, target.resolved.settings, wanted=version, later=target.later)
    if looked.version is None or looked.version.casefold() != version.casefold():
        raise NotFound(f"{missing}; the vendor offers {looked.version or 'nothing'}")
    return None if looked.ok else replace(looked, operation="install")


def _update(engine: Engine, target: _Target) -> PackageResult:
    """Run ``update`` of one package: ask its vendor, write and prepare a newer version, then switch to it (issue 038 §3.1).

    ``--check-only`` and ``--download-only`` stop after the look; they also work on a local package that is not installed. The
    switch is the install-like update of the newest prepared local version, so it keeps the old version and ``switch`` rolls back.
    """
    request = target.request
    view = _require_updatable(target)

    # Look: the vendor's newest version is written and prepared; a refusal, --check-only and --download-only stop here.
    looked = look_one(engine, request, target.resolved, target.catalog, target.resolved.settings, later=target.later)
    if not looked.ok or looked.status != "prepared" or request.check_only or request.download_only:
        return looked

    # Switch: read the package again (it has a new version now), check its mode, and activate the newest prepared version.
    fresh = _Target(request, replace(target.resolved, resolved=target.catalog.resolve(view.name)), target.catalog)
    fresh.names = target.names
    _require_supported_mode(fresh)
    switched = _install_like(engine, fresh)
    return with_details(
        replace(switched, warnings=(*looked.warnings, *switched.warnings)),
        {"look": {key: value for key, value in looked.details.items() if key != "notes"}, "vendor": looked.details.get("vendor")},
    )


def _require_updatable(target: _Target) -> PackageView:
    """Return the package view of an update of a bare name, after checking what a full update needs (the run and ``--plan`` agree).

    A full update needs a healthy installed package before anything is downloaded; ``--check-only`` and ``--download-only`` need only
    a package root.

    Raises
    ------
    NotInstalled
        If the target is not a local package, or a full update names a package that is not installed.
    NeedsRepair
        If a full update names a broken package.
    """
    request = target.request
    view = _view(target)
    if not (request.check_only or request.download_only):
        if view.broken_reasons:
            raise needs_repair(view)
        if view.installed is None:
            raise not_installed(view)
    return view


def _names_version(target: _Target) -> bool:
    """Return whether the target names one version (``name@version``): an update then switches to it without asking the vendor.

    Raises
    ------
    PlanError
        For ``update name@version --check-only``: a named version is never looked up at the vendor.
    """
    selection = target.resolved.resolved
    named = selection is not None and selection.named_version
    if named and target.request.operation == "update" and target.request.check_only:
        raise PlanError(f"--check-only asks the vendor for the newest version, so it takes a name, not {target.request.selector}")
    return named


def _drop_copy(catalog: Catalog, name: str, context: Scope, copied: CopyResult) -> None:
    """Remove a distribution copy that this call made, unless the package turned out to be installed already."""
    if copied.status == COPIED and _describe_destination(catalog, name, context).installed is None:
        remove_tree(copied.destination)
        prune_empty_package(copied.destination.parent)


def _prepare_install(
    engine: Engine, target: _Target, *, execute: bool, undo: list[Callable[[], None]] | None = None
) -> ExecutionInput:
    """Choose the version, build the effects and the plan, and return what the executor needs.

    *undo* receives what has to be done to take back a change made while preparing (an elevated run copies a
    distribution folder before it can plan from it).

    Raises
    ------
    _UpToDate
        If ``update`` found nothing newer than ``current``.
    """
    # Start with no registry facts and no copy; the branches below fill them in.
    request, resolved = target.request, target.resolved
    context, catalog = resolved.scope, target.catalog
    selection = resolved.resolved
    registry = _Registry()
    precopied: CopyResult | None = None
    copy_in: CopyIn | None = None
    store_notes: tuple[str, ...] = ()
    distribution: Path | None = resolved.source

    if distribution is not None:
        # A distribution folder outside every root (design 21.4): it is copied into the mode's root, and the install
        # proceeds from the copy.
        name, version = distribution.parent.name, distribution.name
        entry = catalog.registry_entry(name)
        published = entry.version(version) if entry is not None else None
        if entry is not None and published is not None:
            registry = _Registry(entry.registry, published.fingerprint, published.path)
        # A distribution folder inside a root is validated and copied by the executor.
        source_view = selection.view if selection is not None else None
        if source_view is not None and source_view.local is not None:
            state = source_view.local.version(version)
            if state is None or not state.valid or state.manifest is None:
                problems = "; ".join(state.problems) if state is not None else "not a version directory"
                raise InvalidVersion(
                    f"{distribution} is not a valid version directory: {problems}", version=version,
                    problems=state.problems if state is not None else (),
                )
            # The source folder is valid: copy it in as it is.
            candidate, manifest = Candidate(version, "local", state.path), state.manifest
            copy_in = CopyIn("distribution", distribution, entry.registry if entry else None, published.fingerprint if published else None)
        else:
            # An elevated run reads the folder only while it copies it, so it plans from the admin-only copy.
            if not execute:
                raise PlanError("an elevated run reads a distribution folder only while it copies it into the root")
            # Copy now, remembering how to take the copy back if the install does not happen.
            precopied = copy_distribution(distribution, context.root, required=resolved.scope)
            if undo is not None:
                undo.append(lambda copied=precopied: _drop_copy(catalog, name, context, copied))
            # A different copy that already exists is never overwritten.
            if precopied.status == DIVERGED:
                raise DistributionRefused(f"{precopied.destination} exists and differs from {distribution}; it was left alone.")
            candidate = Candidate(version, "local", precopied.destination)
            manifest = parse_manifest((precopied.destination / MANIFEST_NAME).read_text(encoding="utf-8-sig"))
            state = None
        # Continue from the destination package, whatever it looks like now.
        view = _describe_destination(catalog, name, context)
        here = view.local.version(version) if view.local is not None else None
        if state is None or (not state.populated and here is not None):
            # The root's own files of the version come before an archive elsewhere.
            state = here
        chosen = Chosen(candidate, manifest, state)
        package_path = context.package_dir(name)
    else:
        # An ordinary request: choose the version, then read its manifest from the registry or the local directory.
        view = selection.view
        try:
            candidate, copy_in = _choose(engine, target, view, execute)
        except NoValidVersion as error:
            # Every version is invalid because its pkg.toml is for a newer gupkg: that is exit code 6, not a mistake (21.3).
            if NEEDS_NEWER_GUPKG in str(error):
                raise NeedsNewerGupkg(str(error)) from error
            raise
        # A new package or a named version may have been looked for in the stores: say what was passed over there.
        if execute and request.operation in ("install", "switch"):
            store_notes = catalog.store_notes(view)
            for note in store_notes:
                emit(Warning(note))
        # A registry or store version is parsed from the folder it comes from; a local one from its validated version state.
        if candidate.source != "local":
            manifest = parse_manifest((candidate.path / MANIFEST_NAME).read_text(encoding="utf-8-sig"))
            registry = _Registry(candidate.registry, candidate.fingerprint, candidate.path) if candidate.source == "registry" else registry
            state = None
        else:
            state = view.local.version(candidate.version) if view.local is not None else None
            # A version for a newer gupkg is exit code 6; any other invalid version is refused with its problems.
            if state is not None and any(NEEDS_NEWER_GUPKG in problem for problem in state.problems):
                raise NeedsNewerGupkg(f"{view.name} {candidate.version} {NEEDS_NEWER_GUPKG}: {'; '.join(state.problems)}")
            if state is None or state.manifest is None:
                problems = "; ".join(state.problems) if state is not None else "there is no such version directory"
                raise InvalidVersion(
                    f"{view.name} {candidate.version} is not a valid version directory: {problems}", version=candidate.version,
                    problems=state.problems if state is not None else (),
                )

            # Every version directory is validated again before it is installed (design 7.4); a missing App is the planner's to judge.
            other = [problem for problem in state.problems if problem != APP_MISSING_ERROR]
            if other:
                raise InvalidVersion(f"{view.name} {candidate.version} is not valid: {'; '.join(other)}", version=candidate.version, problems=other)
            # Remember what the followed registry publishes for this version, for the fingerprint check.
            manifest = state.manifest
            published = view.registry.version(candidate.version) if view.registry is not None else None
            if published is not None:
                registry = _Registry(view.registry.registry, published.fingerprint, published.path)
        chosen = Chosen(candidate, manifest, state)
        package_path = view.path if view.path is not None else context.package_dir(view.name)

    # Nothing may be made in a folder that is not a version: no later run could use it.
    if copy_in is not None:
        try:
            require_free_folder(package_path / candidate.version)
        except PlanError as error:
            if copy_in.origin != "store" or _names_version(target) or request.operation == "switch":
                raise
            _leave_out(target, view, candidate.version, copy_in, error)
            try:
                return _prepare_install(engine, target, execute=execute, undo=undo)
            except (CannotBeMade, CatalogError):
                raise error from None

    # A package for a newer gupkg is refused with exit code 6, before any effect is planned (design 21.3).
    require_gupkg_version(manifest.requires_gupkg, engine.version, f"{view.name} {candidate.version}")

    # Effects the version declares for this mode, and what a repair found missing on the machine.
    desired, notes = desired_effects(manifest, effect_context(context, package_path, engine.effect_env))
    refused_setting = _setting_that_a_gupkg_refuses(context, view.name, candidate.version) if not request.download_only else []
    notes = (*notes, *resolved.warnings, *(refused_setting if not execute else ()))

    # A name another installed package provides refuses the version before any question is asked (plan_install holds the same check).
    # Then a file that no installed package owns is refused too, unless --overwrite names its kind.
    owners = target.names.index().owners(view.name)
    replacing: tuple[UnownedFile, ...] = ()
    if not request.download_only:
        check_names(view.name, desired, owners)
        replacing = check_unowned(view.name, find_unowned(engine.system, desired, target.names.index().owners("")), request.overwrite)
    if execute:
        _ask_about_other_versions(engine, request, view, candidate.version, context.mode)
    # A repair of the active version finds which recorded effects are missing or changed on the machine.
    drifted: frozenset[tuple[str, ...]] = frozenset()
    repairing = (
        request.operation in ("install", "repair") and view.installed is not None and view.record is not None
        and view.installed.version.casefold() == candidate.version.casefold()
    )
    if repairing and execute:
        rows = verify_each(engine.system, view.record.effects, mode=context.mode)
        drifted = frozenset(effect_key(effect) for effect, drift, _ in rows if drift)
    # Say where the download URL comes from, then plan.
    url_from = "pkg.toml"
    if copy_in is not None:
        url_from = {"registry": f"registry {copy_in.registry}", "store": "store"}.get(copy_in.origin, "distribution folder")
    places = _find_places(
        target, view, chosen, package_path / candidate.version,
        recipe=distribution or (candidate.path if candidate.source != "local" else None), given=distribution,
    )
    try:
        install_plan = plan_install(
            request, view, context, chosen, desired, places=places, notes=notes, copy_in=copy_in, package_path=package_path,
            url_from=url_from, drifted=drifted, allow_installer=bool(resolved.settings["hooks.allow_vendor_installers"]),
            owners=owners,
        )
    except CannotBeMade as error:
        # What a source offers and nobody can make here gives way to the next version.
        if copy_in is None or copy_in.origin != "store" or request.operation == "switch":
            raise
        _leave_out(target, view, candidate.version, copy_in, error)
        try:
            return _prepare_install(engine, target, execute=execute, undo=undo)
        except (CannotBeMade, CatalogError):
            raise error from None
    ignored = [unknown_keys(view.name, candidate.version, manifest)] if manifest.unknown else []
    if not install_plan.populate.needed:
        ignored += install_plan.populate.refused
    ignored += refused_setting
    if execute:
        for text in ignored:
            emit(Warning(text))
    # Hand the executor the plan, the facts it needs and the tracker action.
    tracker = catalog.tracker_sync(view) if view.registry is not None else None
    return ExecutionInput(
        install_plan, context, view, chosen, request, resolved.settings, tracker, distribution, registry.fingerprint,
        registry.name, registry.path, precopied=precopied,
        warnings=[*resolved.warnings, *store_notes, *ignored], replacing=replacing, places=places,
    )


def _setting_that_a_gupkg_refuses(context: Scope, name: str, version: str) -> list[str]:
    """Return a warning when the gupkg that becomes active is too old for a key in the settings file of the root, else nothing."""
    if name.casefold() != "gupkg" or compare_versions(version, _LAST_WITHOUT_KEEP_SOURCES) > 0 or context.settings.source_of("install.keep_sources") != LAYER_ROOT:
        return []
    return [f"gupkg {version} refuses the setting install.keep_sources, so none of its commands will work. "
            f"Delete the line with keep_sources from {context.root / DATA_DIR_NAME / 'settings.toml'}; what was kept stays where it is"]


def _find_places(
    target: _Target, view: PackageView, chosen: Chosen, version_dir: Path, *, recipe: Path | None = None, given: Path | None = None,
) -> Places:
    """Return where the run makes ``App`` from, or no places when it stays as it is, so that no slow drive is asked for nothing."""
    request, version = target.request, chosen.candidate.version
    if chosen.state is not None and chosen.state.populated and not request.refresh:
        return Places()

    # A saved file must have the checksum that the run will ask for. Checksums that disagree are the run's to report.
    try:
        manifest = with_known_hash(chosen.manifest, view.name, version, registry_known_hash(view, version))
    except ChecksumError:
        manifest = chosen.manifest

    # What `shipped = true` protects an App from is the vendor, who may have other files by now.
    protected = chosen.state is not None and chosen.state.populated and manifest.source.shipped and manifest.source.recoverable
    return find_places(
        target.resolved.scope, view.name, version, manifest.source, folder=version_dir, recipe=recipe, given=given,
        ignore_saved=request.ignore_saved, without=target.catalog.unusable_copies, damaged=target.catalog.damaged_files, only_archives=protected,
        allow_installer=bool(target.resolved.settings["hooks.allow_vendor_installers"]),
    )


class _Registry:
    """What the followed registry publishes for the chosen version: its name, fingerprint and folder."""

    def __init__(self, name: str | None = None, fingerprint: str | None = None, path: Path | None = None) -> None:
        self.name, self.fingerprint, self.path = name, fingerprint, path


def _describe_destination(catalog: Catalog, name: str, context: Scope) -> PackageView:
    """Return the view of package *name* in the mode's root, or an empty view when it is not installed there yet."""
    try:
        return catalog.describe(name)
    except NotFound:
        return PackageView(name, Root(context.root), None)


def _choose(engine: Engine | None, target: _Target, view: PackageView, execute: bool) -> tuple[Candidate, CopyIn | None]:
    """Choose the version an install-like request activates, and the copy-in it needs when it comes from a registry.

    *engine* is needed only when *execute* is true (a tracker-only registry entry is copied in before the refusal).
    """
    # Each operation chooses differently: switch and a named version are explicit, update takes the newest, repair the active one.
    request, catalog = target.request, target.catalog
    selection = target.resolved.resolved
    named = selection.version if selection is not None and selection.named_version else None
    if request.operation == "switch":
        # switch: an installed package and an explicit version.
        if view.installed is None:
            raise not_installed(view)
        if not request.version:
            raise PlanError("switch needs the version to activate")
        candidate = _pick_named(catalog, view, request.version)
    # An update takes the named version or the newest one, and stops when there is nothing newer.
    elif request.operation == "update":
        if named:
            candidate = _pick_named(catalog, view, named)
        else:
            newest = catalog.update_candidate(view)
            if newest is None:
                raise _UpToDate(view, target.resolved.scope.mode)
            candidate = newest
    # A repair re-applies the active version.
    elif request.operation == "repair":
        if view.installed is None:
            raise not_installed(view)
        candidate = Candidate(view.installed.version, "local", view.installed.path)
    # A bare install takes the best known version; a tracker-only registry entry is copied in before stopping.
    elif named:
        candidate = _pick_named(catalog, view, named)
    else:
        # A tracker-only entry has no version yet; the copy of its tracker is handled in the except clause.
        try:
            candidate = catalog.install_candidate(view)
            _warn_about_newer_invalid_versions(view, candidate)
        except NoVersionKnown:
            # A registry entry with only a tracker: copy the tracker, then stop (design 5.3, case R).
            if execute and view.registry is not None and view.registry.tracker is not None and view.local is None:
                sync = catalog.tracker_sync(view)
                if sync.action == "copy":
                    sync_registry_tracker(engine, view, target.resolved.scope.package_dir(view.name), sync)
            raise
    # A registry or store version also needs to be copied into the package root.
    if candidate.source == "registry":
        return candidate, CopyIn("registry", candidate.path, candidate.registry, candidate.fingerprint)
    if candidate.source == "store":
        return candidate, CopyIn("store", candidate.path)
    return candidate, None


def _ask_about_other_versions(engine: Engine, request: Request, view: PackageView, version: str, mode: str) -> None:
    """Ask before ``install`` or ``update`` goes on when the choice has a catch: an older version, or other versions that are unusable.

    Two questions, each answered by ``--yes`` or by its own option: installing *version* when it is older than the active one
    (``--allow-downgrade``), and installing it while other version directories of the package are broken or not supported by this mode
    or this gupkg (``--allow-other-broken-versions``). ``switch`` (the explicit way back) and a repair of the active version ask nothing.
    """
    # Only install and update ask; a downgrade needs confirmation.
    if request.operation not in ("install", "update"):
        return
    active = view.installed.version if view.installed is not None else None
    if active is not None and compare_versions(version, active) < 0:
        _confirm(
            engine, f"{view.name} {version} is older than the active version {active}. Install it anyway?",
            allowed=engine.allow_downgrade, flag="--allow-downgrade",
        )
    # Collect the other version directories that are broken or do not support this mode.
    unusable = []
    for state in view.local.versions if view.local is not None else ():
        if state.name.casefold() == version.casefold():
            continue
        problems = [problem for problem in state.problems if problem != APP_MISSING_ERROR]
        if problems:
            unusable.append(f"{state.name} ({problems[0]})")
        elif state.manifest is not None and not state.manifest.supports(mode):
            unusable.append(f"{state.name} (does not support {mode} mode)")
    # Installing beside unusable versions needs confirmation too.
    if unusable:
        _confirm(
            engine, f"{view.name} has other version directories that are broken or not supported: {'; '.join(unusable)}. Install {version} anyway?",
            allowed=engine.allow_other_broken_versions, flag="--allow-other-broken-versions",
        )


def _warn_about_newer_invalid_versions(view: PackageView, chosen: Candidate) -> None:
    """Say so when a bare install fell back to *chosen* because a newer version directory is not valid."""
    if view.installed is not None or view.local is None:
        return
    for state in view.local.versions:
        if not state.valid and state.problems and not is_own_version(state.name) and compare_versions(state.name, chosen.version) > 0:
            reason = "its declared sha256 is malformed" if invalid_checksum_problem(state.problems) else "; ".join(state.problems)
            emit(Warning(f"{view.name} {state.name} is newer than {chosen.version} but not valid ({reason}), so {chosen.version} is installed instead."))


def _pick_named(catalog: Catalog, view: PackageView, version: str) -> Candidate:
    """Return the candidate of ``name@version``; a local version directory that is invalid is refused with its problems."""
    if view.local is not None:
        state = view.local.version(version)
        # A version that only misses its files is as good as any when a source has them, which the plan finds out.
        if state is not None and state.problems == (APP_MISSING_ERROR,):
            return Candidate(state.name, "local", state.path)
        if state is not None and not state.valid:
            raise InvalidVersion(f"{view.name} {state.name} is not valid: {'; '.join(state.problems)}", version=state.name, problems=state.problems)
    return catalog.pick_version(view, version)


# ---------------------------------------------------------------------------
# Link
# ---------------------------------------------------------------------------


def _link(engine: Engine, target: _Target) -> PackageResult:
    """Record in the install record which registry entry the package follows (decision D2); nothing else changes."""
    # Link needs a local package.
    request, context = target.request, target.resolved.scope
    view = _view(target)

    # The entry to follow must exist in a configured registry; no entry means the same-name entry again.
    follow: Link | None = None
    # Decide the new link: none, a named entry, or the same-name entry.
    if request.unlink:
        follow = Link(unlinked=True)
        status = "unlinked"
    # A source alone means the entry of the same name; a folder has no entries, so its name is all there is to note.
    elif request.link_to and target.catalog.is_folder_source(request.link_to):
        follow = Link(registry=next(name for _, name in context.store_names if name.casefold() == request.link_to.casefold()), name=view.name)
        status = "linked"
    # A named entry must exist in a configured registry.
    elif request.link_to:
        known = {item.name.casefold() for item in context.settings.registries}
        request = replace(request, link_to=f"{request.link_to}/{view.name}") if request.link_to.casefold() in known else request
        wanted = target.catalog.resolve(request.link_to)
        if wanted.view.registry is None:
            raise NotFound(f"'{request.link_to}' was not found in any source")
        follow = Link(registry=wanted.view.registry.registry, name=wanted.view.registry.name)
        status = "linked"
    else:
        status = "following"

    # Only the link changes: the mode and the recorded effects stay as the install wrote them.
    record = view.record or InstallRecord()
    write_install_record(view.path, InstallRecord(record.mode, follow, record.effects))
    # Report the new link on screen and in the result.
    where = "no source" if request.unlink else (request.link_to or "the first source that has it")
    emit(Step(f"{view.name} follows {where}", "ok"))
    return PackageResult(
        view.name, "link", True, status, view.installed.version if view.installed else None, None, context.mode,
        log=engine.log_path(view.path), details={"following": request.link_to, "unlinked": request.unlink},
    )


# ---------------------------------------------------------------------------
# Uninstall
# ---------------------------------------------------------------------------


def _uninstall(engine: Engine, target: _Target) -> PackageResult:
    """Plan and run ``uninstall`` for one target; ``--purge`` is confirmed first (nothing is deleted without it)."""
    # Plan the uninstall first; the plan knows what a purge would destroy.
    request, resolved = target.request, target.resolved
    view = _view(target)
    context = resolved.scope
    uninstall_plan = plan_uninstall(request, view, context)

    # Deleting the package root and its data always needs an explicit confirmation.
    if request.purge:
        report = judge_purge(context, view, compare=not engine.yes and not engine.no_input and engine.confirm is not None)
        for step in report.steps:
            emit(Step(step.text, step.kind))
        _confirm(engine, report.question)
    # Hand the executor the plan; an uninstall has no chosen manifest, so an empty one stands in.
    chosen = Chosen(Candidate(view.installed.version if view.installed else "", "local", view.path), Manifest(ManifestKind.VERSION))
    run = ExecutionInput(
        uninstall_plan, context, view, chosen, request, resolved.settings,
        warnings=list(resolved.warnings),
    )
    return execute_uninstall(engine, run)


def _confirm(engine: Engine, question: str, *, allowed: bool = False, flag: str | None = None) -> None:
    """Ask a consequential question (design 10.1, decision D25): ``--yes`` (or the question's own *flag*, when it is *allowed*) answers it,
    ``--no-input`` or no way to ask is exit 5.

    Raises
    ------
    InputNeeded
        If the question was declined or cannot be asked; nothing was changed.
    """
    if engine.yes or allowed:
        return
    if engine.no_input or engine.confirm is None:
        how = f"--yes or {flag}" if flag else "--yes"
        raise InputNeeded(f"{question} Pass {how} to confirm. Nothing was changed.")
    emit(Prompt(question))
    if not engine.confirm(question):
        raise InputNeeded("Declined. Nothing was changed.")


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------


def _cleanup(engine: Engine, target: _Target) -> PackageResult:
    """Plan and run ``cleanup`` for one package (never automatically, decision D43)."""
    view = _view(target)
    cleanup_plan, scope = _cleanup_plan(engine, target, view), target.resolved.scope
    return execute_cleanup(
        engine, view, cleanup_plan, _another_gupkg_found(engine, scope), _copies_in_sources(target, view, cleanup_plan),
        lambda state: prove_raw(scope, view.name, state), scope.stores,
        {version: _first_copies(found) for version in cleanup_plan.drop_apps if (found := find_raw(scope, view.name, view.local.version(version)))},
        _unasked(scope),
    )


def _another_gupkg_found(engine: Engine, context: Scope) -> bool:
    """Return whether a launcher of the root would find a gupkg other than the bundled one, so that bundled copies may go."""
    path_value = next((value for name, value in engine.env.items() if name.upper() == "PATH"), None)
    judge = None
    if context.mode is Mode.SYSTEM:
        # An elevated launcher refuses a gupkg that standard users can change, so it would not find it (design 21.3, 21.8).
        judge = context.system.directory_untrusted_reason if context.system is not None else (lambda folder: "cannot be judged")
    return launchers_find_gupkg(context.root, path_value, judge)


def _copies_in_sources(target: _Target, view: PackageView, cleanup_plan: CleanupPlan) -> dict[str, Path]:
    """Return, for every version that loses its ``App``, the folder in a source that has the same files, when there is one."""
    return {state.name: copy for state in view.local.versions
            if state.name in cleanup_plan.drop_apps and (copy := find_copy(target.resolved.scope, view.name, state)) is not None}


def _unasked(scope: Scope) -> str:
    """Return the end of a line about an ``App`` that no connected source has: which sources may have it, and were not there."""
    names = [scope.source_name(store) for store in scope.offline_stores]
    return f"; {', '.join(names)} {'are' if len(names) > 1 else 'is'} not connected, so not asked" if names else ""


def _first_copies(found: Mapping[str, Sequence[Path]]) -> str:
    """Return the first copy of each file that ``find_raw`` found, for a message."""
    return " and ".join(str(paths[0]) for paths in found.values())


def _describe_cleanup(engine: Engine, target: _Target, view: PackageView) -> tuple[CleanupPlan, tuple[PlanStep, ...]]:
    """Return what ``cleanup --plan`` shows for one package: the plan, and a line for everything that goes or stays."""
    cleanup_plan = _cleanup_plan(engine, target, view)
    copies = _copies_in_sources(target, view, cleanup_plan)
    steps: list[PlanStep] = []

    # Each App that can come back: from the archive beside it, from a source, from the file that it is made from, or from the vendor.
    for version, own in cleanup_plan.saved_as.items():
        steps.append(PlanStep(f"remove the App of {version}, once {own} is known to have its files as they are now", "remove"))
    for version in (item for item in cleanup_plan.settle if item not in cleanup_plan.saved_as):
        steps.append(PlanStep(f"remove the App of {version}, once {ARCHIVE_NAME} is known to have the same files", "remove"))
    for version in (item for item in cleanup_plan.drop_apps if item not in cleanup_plan.saved_as):
        state = view.local.version(version)
        raw, source = find_raw(target.resolved.scope, view.name, state), state.manifest.source
        on_drive = _first_copies({file: paths for file, paths in raw.items() if file in source.drive_files})
        why = (f"its files are in {copies[version]}" if version in copies
               else f"it can be made again from {on_drive}, once that has the download checksum,{from_vendor(source)}".rstrip(",") if on_drive else "from then on this version depends on the vendor still having it" + (f", or on {_first_copies(raw)}" if raw else "") + _unasked(target.resolved.scope))
        steps.append(PlanStep(f"remove the App of {version}: {why}", "remove"))
    if steps:
        steps.append(PlanStep("(the run keeps an App that is in use, or whose files differ from the installed ones)"))

    # What gupkg itself left behind, and the bundled copies, which go only when a launcher would find another gupkg.
    steps += [PlanStep(f"remove the receipt of {version}", "remove") for version in cleanup_plan.drop_receipts]
    work = view.path / DATA_DIR_NAME / "work"
    steps += [PlanStep(f"remove {work_rest(work / name)}", "remove") for name in cleanup_plan.drop_work]
    if cleanup_plan.drop_bundled:
        own = view.name.casefold() == "gupkg"
        if own or not _another_gupkg_found(engine, target.resolved.scope):
            why = "it is the populate script's input" if own else "no launcher of this root would find another gupkg"
            steps.append(PlanStep(f"keep the bundled gupkg of {', '.join(cleanup_plan.drop_bundled)}: {why}"))
            cleanup_plan = replace(cleanup_plan, drop_bundled=())
        steps += [PlanStep(f"remove the bundled gupkg of {version}", "remove") for version in cleanup_plan.drop_bundled]

    # Say so when nothing goes, then why the other Apps stay.
    if cleanup_plan.empty:
        steps.append(PlanStep("nothing to remove"))
    steps += [PlanStep(f"keep the App of {version}: {why}") for version, why in cleanup_plan.kept_apps]
    steps += [PlanStep(f"keep {work_rest(work / name)}: {WORK_IS_YOUNG}") for name in cleanup_plan.kept_work]
    return cleanup_plan, tuple(steps)


def _old_entries(engine: Engine, folder: Path) -> list[str]:
    """Return the names in *folder* last changed more than ``WORK_MIN_AGE`` ago."""
    if not folder.is_dir():
        return []
    # Compare each entry's modification time with the minimum age; unreadable entries are skipped.
    now = engine.now().timestamp()
    old = []
    for item in folder.iterdir():
        try:
            if now - item.lstat().st_mtime > WORK_MIN_AGE.total_seconds():
                old.append(item.name)
        except OSError:
            continue
    return old


def _cleanup_plan(engine: Engine, target: _Target, view: PackageView) -> CleanupPlan:
    """Gather what only the disk can say about a package and plan its cleanup.

    Only work entries older than ``WORK_MIN_AGE`` are offered for removal: a run that is still going (or has just
    died) keeps its staging folder.
    """
    # Collect the disk facts the planner cannot learn: receipts, old work entries, script inputs and bundled copies.
    path = view.path
    work = path / DATA_DIR_NAME / "work"
    old = sorted(_old_entries(engine, work))
    facts = CleanupFacts(
        tuple(list_receipts(path)), tuple(old),
        {state.name: _inputs_present(path, state) for state in view.local.versions},
        tuple(state.name for state in view.local.versions if (state.path / "gupkg").exists()),
        {state.name: target.resolved.scope.source_name(copy.parent.parent) for state in view.local.versions
         if state.populated and (copy := find_copy(target.resolved.scope, view.name, state)) is not None},
        {state.name: tuple(file for file in state.manifest.source.drive_files if file not in raw) for state in view.local.versions
         if state.populated and state.manifest is not None and (raw := find_raw(target.resolved.scope, view.name, state)) is not None},
        frozenset(state.name for state in view.local.versions if may_have_accepted_files(path, view.name, state.name, state.manifest)),
        tuple(sorted(item.name for item in work.iterdir() if item.name not in old)) if work.is_dir() else (),
        _unasked(target.resolved.scope),
        {state.name: str(own) for state in view.local.versions if state.populated and not needs_app(view, state.name)
         and (own := find_changed(target.resolved.scope, view, state)) is not None},
    )
    return plan_cleanup(target.request, view, facts)


def _inputs_present(package_path: Path, state) -> bool:
    """Return whether every recorded input of a script-populated version still exists (no record counts as gone)."""
    # No receipt or no recorded inputs counts as gone; otherwise every input must still be inside the version directory.
    data = read_receipt(package_path, state.name).data or {}
    inputs = data.get("inputs")
    if not isinstance(inputs, list) or not inputs:
        return False
    return all(
        isinstance(item, str) and os.path.lexists(state.path / item) and is_inside(state.path / item, state.path)
        for item in inputs
    )


def cleanup_root(engine: Engine, context: Scope, settings: Settings) -> dict[str, list[str]]:
    """Prune what belongs to a whole root: logs beyond ``[logs]`` retention and registry trees that are not the active one.

    Parameters
    ----------
    engine : Engine
        The machine and the callbacks of the run.
    context : Scope
        The root to prune.
    settings : Settings
        The settings that give the log retention and the configured registries.

    Returns
    -------
    dict
        ``{"logs": [...], "registry_trees": [...]}``: the folders that were pruned or removed.
    """
    done: dict[str, list[str]] = {"logs": [], "registry_trees": []}
    # Prune every log folder. The cleanup run already has its own log in the root's folder, and pruning keeps one run less
    # than it is told so that a run that is about to start fits: telling it one more leaves `keep_runs` runs.
    for folder in _log_folders(context):
        prune_logs(folder, settings["logs.keep_runs"] + 1, settings["logs.keep_days"], engine.now())
        done["logs"].append(str(folder))
    # Remove the registry trees that nothing reads any more.
    for tree in _old_registry_trees(engine, context, settings):
        remove_tree(tree)
        done["registry_trees"].append(str(tree))
    return done


def plan_cleanup_root(engine: Engine, context: Scope, settings: Settings) -> dict[str, list[str]]:
    """Return what ``cleanup_root`` would delete, without deleting anything.

    Parameters
    ----------
    engine : Engine
        The machine and the callbacks of the run.
    context : Scope
        The root to look at.
    settings : Settings
        The settings that give the log retention and the configured registries.

    Returns
    -------
    dict
        ``{"log_files": [...], "registry_trees": [...]}``: the files and folders that would go.
    """
    keep_runs, keep_days = settings["logs.keep_runs"], settings["logs.keep_days"]
    return {
        "log_files": [str(item) for folder in _log_folders(context) for item in expired_logs(folder, keep_runs + 1, keep_days, engine.now())],
        "registry_trees": [str(tree) for tree in _old_registry_trees(engine, context, settings)],
    }


def _log_folders(context: Scope) -> list[Path]:
    """Return the log folders that exist in a root: its own and those of its packages, also inside grouping folders."""
    folders = [context.log_dir]
    groups = [context.root] if context.root.is_dir() else []
    while groups:
        for item in groups.pop().iterdir():
            if item.is_dir() and not item.name.startswith("."):
                folders.append(item / DATA_DIR_NAME / "logs")
                if (item / GROUP_MARKER).is_file() and not is_reparse_point(item):
                    groups.append(item)
    return [folder for folder in folders if folder.is_dir()]


def _old_registry_trees(engine: Engine, context: Scope, settings: Settings) -> list[Path]:
    """Return the cached trees of the configured registries that are not the active revision."""
    old: list[Path] = []
    for registry in settings.registries:
        cache = registry_cache_dir(context.root, registry.name)
        if (cache / "trees").is_dir():
            active = cache_state(cache, engine.scope).revision
            old += [tree for tree in (cache / "trees").iterdir() if tree.name != active]
    return old


# ---------------------------------------------------------------------------
# Verify
# ---------------------------------------------------------------------------


def _verify(engine: Engine, target: _Target) -> PackageResult:
    """Diagnose one package; with ``--fix`` run the repair plan for what can be repaired, then diagnose again."""
    # A verify needs a package to diagnose.
    request, resolved = target.request, target.resolved
    context = resolved.scope
    selection = resolved.resolved
    if selection is None:
        raise NotFound(f"{request.selector} was not found")
    view = selection.view
    if request.against is not None:
        return _verify_against(view, context, request.against)
    owners = target.names.index().owners(view.name)
    places = effect_context(context, view.path, engine.effect_env) if view.path is not None else None

    def _look(view: PackageView) -> Diagnosis:
        """Diagnose the package as it is now."""
        return diagnose(
            engine.system, view, mode=context.mode, full=request.full, owners=owners, context=places, sources=context.stores,
            places=_places_of_active(target, view),
        )

    diagnosis = _look(view)
    # With ``--fix``, run the repair plan for the fixable problems, then diagnose the repaired package again.
    fixed: list[str] = []
    if request.fix and diagnosis.installed and diagnosis.fixable:
        fixed = [item.message for item in (*diagnosis.problems, *diagnosis.notes) if item.fixable]
        # The registry's launchers and definition come first: the repair below applies what the new definition declares.
        if _take_registry_files(view, context):
            target = _reread(target)
            resolved, view = target.resolved, target.resolved.resolved.view
            diagnosis = _look(view)
        # The repair runs as a "repair" request sharing the name index; a failed repair is the result.
        if any(item.fixable for item in diagnosis.problems):
            # Files that differ are taken from an App.7z, here or in a source, which is the only reason they can be fixable.
            damaged = any(item.fixable and item.kind.startswith("app-") for item in diagnosis.problems)
            fixing = _Target(replace(request, operation="repair", fix=False, refresh=damaged), resolved, target.catalog)
            fixing.names = target.names
            outcome = _repair(engine, fixing, diagnosis)
            if not outcome.ok:
                return outcome
        # Diagnose the repaired package again so the result shows what is left.
        view = target.catalog.describe(view.name)
        diagnosis = _look(view)
    return _verify_result(view, context, diagnosis, fixed)


def _places_of_active(target: _Target, view: PackageView) -> Places:
    """Return where the ``App`` of the active version could be made from again."""
    state = view.local.version(view.installed.version) if view.local is not None and view.installed is not None else None
    if state is None or state.manifest is None:
        return Places()
    return find_places(
        target.resolved.scope, view.name, state.name, state.manifest.source, folder=state.path,
        allow_installer=bool(target.resolved.settings["hooks.allow_vendor_installers"]),
    )


def _verify_against(view: PackageView, context: Scope, against: str) -> PackageResult:
    """Read every file of the active ``App`` and compare it with a published log; nothing is changed."""
    state = view.local.version(view.installed.version) if view.installed is not None else None
    if state is None or not state.populated:
        raise NotFound(f"{view.name} has no active version with files to compare")

    # The log that was named, or the first one that a source gives out for this version, in the order of the sources.
    path = Path(against) if against else None
    if path is None:
        places = [store / view.name.rsplit("/", 1)[-1] for store in context.stores]
        places += [view.registry.path] if view.registry is not None else []
        path = next((place / state.name / LOG_NAME for place in places if (place / state.name / LOG_NAME).is_file()), None)
    if path is None:
        raise NotFound(f"no connected source has a file list of {view.name} {state.name}; name a file: --against FILE")

    # Changed and missing files are a fault; files that the log does not name are only mentioned, since a log may be partial.
    skip = skipped_paths(state.manifest, view.local.kept)
    try:
        published = read_published(path)
    except FileLogError as error:
        raise PlanError(str(error)) from error
    files = scan_app(state.path / "App", skip)
    differs = compare_published(files, published, skip)
    good = not differs.modified and not differs.missing
    text = (f"{len(files) - len(differs.modified) - len(differs.extra)} files correct, {len(differs.modified)} differ, "
            f"{len(differs.missing)} missing, {len(differs.extra)} not in the log ({path})")
    emit(Step(f"{view.name} {state.name}: {text}", "ok") if good else Warning(f"{view.name} {state.name}: {text}"))
    if differs:
        emit(Step(str(differs), "info"))
    details = {"log": str(path), "modified": list(differs.modified), "missing": list(differs.missing), "extra": list(differs.extra)}
    return PackageResult(
        view.name, "verify", good, "healthy" if good else "unhealthy", state.name, None, context.mode, 0 if good else 3,
        None if good else {"code": "unhealthy", "message": f"{text}: {differs}"}, None, None, (), details,
    )


def _take_registry_files(view: PackageView, context: Scope) -> bool:
    """Replace what ``outdated_files`` names in the active version by the registry's copy, keep the old files, and return whether any was."""
    state = view.local.version(view.installed.version)
    names = outdated_files(view, state) if state is not None else ()
    if not names:
        return False
    # An elevated run takes only a definition that no standard user could have changed.
    reference = view.registry.version(state.name).path
    context.require_trusted(reference, "the cache of the source")
    known = definition_state(view.path, state)

    # Keep every old file, then write the new one; a launcher that no longer exists is only taken away.
    kept = replaced_folder(view.path, state.name)
    kept.mkdir(parents=True)
    for name in names:
        old, new = state.path / name, reference / name
        if old.is_file():
            shutil.copyfile(old, kept / name)
        if new.is_file():
            write_bytes_atomic(old, new.read_bytes())
        else:
            old.unlink()
    if known is not None and MANIFEST_NAME in names:
        update_receipt(view.path, state.name, {"definition": definition_record(known["by"], known["source"], state.path)})
    emit(Step(f"{view.name} {state.name}: took {', '.join(names)} from source {view.registry.registry}; the old files are in {kept}", "ok"))
    return True


def _repair(engine: Engine, target: _Target, diagnosis: Diagnosis) -> PackageResult:
    """Run the install repair plan for ``verify --fix``: it writes every effect the package owns again, the drifted ones among them."""
    # The active version must be a valid version directory to be repaired.
    view = target.resolved.resolved.view
    context = target.resolved.scope
    state = view.local.version(view.installed.version)
    if state is None or state.manifest is None:
        raise PlanError(f"{view.name} {view.installed.version} is not a valid version directory, so it cannot be repaired")
    chosen = Chosen(Candidate(view.installed.version, "local", view.installed.path), state.manifest, state)
    desired, notes = desired_effects(state.manifest, effect_context(context, view.path, engine.effect_env))

    # --fix never replaces a file that no installed package owns: it reports it and names the command that does.
    check_unowned(
        view.name, find_unowned(engine.system, desired, target.names.index().owners("")),
        command=f"gupkg install {command_name(view.name)} --overwrite=", verb="repaired",
    )
    # Plan the repair of the active version, explaining the one error that a version without an upstream can produce.
    places = _find_places(target, view, chosen, state.path)
    try:
        repair_plan = plan_install(
            target.request, view, context, chosen, desired, places=places, notes=notes, package_path=view.path, drifted=diagnosis.drifted,
            allow_installer=bool(target.resolved.settings["hooks.allow_vendor_installers"]),
        )
    except PlanError as error:
        if not str(error).startswith(APP_MISSING_ERROR) or state.manifest.source.recoverable:
            raise
        # `install` plans the same way and fails the same, so it is not offered.
        raise PlanError(f"{error} Copy the App folder or the {ARCHIVE_NAME} of {view.installed.version} back, or install another version.") from error
    # Execute the repair plan like an install.
    run = ExecutionInput(
        repair_plan, context, view, chosen, target.request, target.resolved.settings,
        warnings=list(target.resolved.warnings), places=places,
    )
    return execute_install(engine, run)


def _verify_result(view: PackageView, context: Scope, diagnosis: Diagnosis, fixed: Sequence[str]) -> PackageResult:
    """Build the result of ``verify``: healthy or not, with every problem and note."""
    # Describe the findings in the result and show each one on screen.
    healthy = diagnosis.healthy
    details = {
        "installed": diagnosis.installed,
        "problems": [item.to_data() for item in diagnosis.problems],
        "notes": [item.to_data() for item in diagnosis.notes],
        "fixed": list(fixed),
    }
    # Show every problem and note on screen.
    for item in diagnosis.problems:
        emit(Warning(item.message))
    for item in diagnosis.notes:
        emit(Step(item.message, "info"))
    # An unhealthy package exits with status 3; a package that is not installed is reported as such.
    status = "healthy" if healthy else "unhealthy"
    if not diagnosis.installed and healthy:
        status = "not-installed"
    return PackageResult(
        view.name, "verify", healthy, status, view.installed.version if view.installed else None, None, context.mode,
        0 if healthy else 3,
        None if healthy else {"code": "unhealthy", "message": "; ".join(item.message for item in diagnosis.problems)},
        None, None, (), details,
    )
