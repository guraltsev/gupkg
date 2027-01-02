"""Run a plan through ``System``: copy in, populate, activate, integrate, and write the receipt and install record last.

``execute_install`` serves ``install``, ``update``, ``switch`` and repairs. Population is atomic (``App`` is staged
in ``<package>\\.gupkg\\work`` and renamed); ``current`` moves only after population and the portable data hand-over;
integration applies the effects that are new or changed and removes the stale ones, then broadcasts the environment
change once; the receipt and the install record are written last, and the install record always lists exactly the
effects that are on the machine, even when integration failed half way, so a re-run or ``verify --fix`` converges. A
failure before Activate leaves no trace outside the version directory and ``.gupkg\\work``. ``execute_uninstall`` and
``execute_cleanup`` do the same for removal (decision D43: nothing here runs automatically).

Usage and API
-------------
The lifecycle entry points build an ``ExecutionInput`` and call ``execute_install(engine, run)``,
``execute_uninstall(engine, run)`` or ``execute_cleanup(engine, view, plan, ...)``; each returns a ``PackageResult``
and raises for failures that the caller turns into one (``gupkg.engine.errors.failure``). ``copy_registry_version`` and
``sync_registry_tracker`` copy a registry's pinned version or tracker into a package root (copy-in rules of design 5.3).

Implementation Approach
-----------------------
Each phase is a short function that emits its events and does one kind of work. Every removal of something gupkg wrote
checks that the path lies inside the folder the mode owns (``gupkg.engine.effects``), and every folder gupkg deletes
is removed without following links. Elevated runs use admin-only scratch folders only.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any

from ..catalog.catalog import TrackerSync
from ..catalog.local import DATA_DIR_NAME, canonical_path, is_inside, is_reparse_point, tree_hash
from ..catalog.packagefiles import write_hold
from ..catalog.record import clear_uninstalled, mark_uninstalled, write_install_record
from ..distcopy import COPIED, DIVERGED, CopyResult, DistributionRefused, copy_definition, copy_distribution
from ..model.checksum import ORIGIN_NOT_VERIFIED, REGISTRY_FINGERPRINT, ChecksumMismatch, ChecksumRecord
from ..model.manifest import parse_manifest
from ..model.scope import Scope
from ..model.plan import OVERWRITE_SHORTCUTS, InstallPlan, PackageResult, Request, effect_label
from ..model.settings import Settings
from ..model.state import Effect, InstallRecord, Link, PackageView, VersionState
from ..model.version import ARCHIVE_NAME, MANIFEST_NAME, SRC_NAME, TRACKER_DIR_NAME, command_name, compare_versions, is_own_version, split_version
from ..payload import archive_of, has_archive
from ..report.events import Step, Warning, emit, phase, release_package_log
from ..services.safepath import remove_tree
from .appbuild import Populated, populate_version, registry_known_hash, registry_published_log
from .context import Engine, require_work_folder
from .definitions import BY_RECIPE, BY_VERSION, definition_record
from .downloads import keep_downloads
from .effects import LOCATION_FILE, EffectError, apply_effect, changes_environment, effect_context, find_unowned, remove_effect
from ..launchers import VERSION_LAUNCHERS
from ..services.fingerprint import FingerprintError, differences, verify_directory
from ..services.workfolder import WORK_IS_YOUNG, remove_work, work_rest
from .filelog import NO_LOG, scan_app, settled_log, skipped_paths, write_log
from .packed import PackError, drop_app, unpack_app
from .places import Places, make_app
from .planner import Chosen, CleanupPlan, UnownedFile, check_unowned, from_vendor, name_key, provided_names
from .portable import hand_back, hand_over, scratch_name
from .receipts import read_receipt, update_receipt
from .sourcing import prove_copy, prove_own
from .stateio import read_track_state
from .versionfolder import has_recipe, put_version, take_back_version


class FingerprintMismatch(ChecksumMismatch):
    """Report that a version directory is not the one the registry fingerprints (design 9.2, D29); nothing overrides it."""

    code = "registry-fingerprint-mismatch"


@dataclass
class ExecutionInput:
    """Everything the executor needs to run one install-like plan.

    Attributes
    ----------
    plan : InstallPlan
        What to do.
    context : Scope
        The resolved install mode.
    view : PackageView
        The package as it was when it was planned.
    chosen : Chosen
        The version to activate and its manifest.
    request : Request
        The request (``skip``, ``refresh``).
    settings : Settings
        The effective settings (``install.record_manifest``).
    tracker : TrackerSync, optional
        What to do with the followed registry's tracker.
    distribution : Path, optional
        A distribution folder to copy into the root first.
    registry_fingerprint, registry_name, registry_path : optional
        What the followed registry publishes for this version: its fingerprint, its name and the version folder.
    precopied : CopyResult, optional
        The result of a distribution copy that the caller already made (an elevated run copies the folder before it
        can read the manifest it plans from); ``distribution`` names the source folder.
    replacing : tuple of UnownedFile
        The files that no installed package owned and that ``--overwrite`` lets this run replace; each is reported when written.
    places : Places
        Where ``App`` can be made from, when the plan says that it has to be.
    """

    plan: InstallPlan
    context: Scope
    view: PackageView
    chosen: Chosen
    request: Request
    settings: Settings
    tracker: TrackerSync | None = None
    distribution: Path | None = None
    registry_fingerprint: str | None = None
    registry_name: str | None = None
    registry_path: Path | None = None
    precopied: CopyResult | None = None
    warnings: list[str] = field(default_factory=list)
    replacing: tuple[UnownedFile, ...] = ()
    places: Places = Places()


# The launchers gupkg writes into every new version directory (the look of ``update``), from the one template of ``gupkg.launchers``.
WRITTEN_LAUNCHERS = tuple(VERSION_LAUNCHERS)


@dataclass
class _Origin:
    """Where the version directory came from and how far that is vouched for."""

    kind: str = "local"
    copied_from: str | None = None
    source_marked: bool | None = None
    record: ChecksumRecord | None = None
    app_covered: bool | None = None
    """``False`` when a registry fingerprint matched a version that comes with its ``App``: the fingerprint ignores that ``App``."""


# ---------------------------------------------------------------------------
# Install, update, switch and repair
# ---------------------------------------------------------------------------


def execute_install(engine: Engine, run: ExecutionInput) -> PackageResult:
    """Run an install-like plan and return its result.

    Parameters
    ----------
    engine : Engine
        The machine boundary, the clock, the HTTP client factory and the log lookup.
    run : ExecutionInput
        The plan with everything it was made from (the view, the chosen version, the settings, the registry's facts).

    Returns
    -------
    PackageResult
        ``installed``, ``repaired``, ``updated``, ``switched`` or ``prepared`` when it succeeded; a failed result with
        the code ``integrate-failed`` when some effects could not be applied (the others are applied and recorded).

    Raises
    ------
    ChecksumError, UnpackError, PrepareError, HookError, HttpError, AppBuildError
        If population fails; nothing outside the version directory and ``.gupkg\\work`` has changed.
    DistributionRefused, FingerprintMismatch
        If a distribution folder is refused or does not match the registry's fingerprint (the copy is removed).
    """
    plan, context, manifest = run.plan, run.context, run.chosen.manifest
    package_path, version = plan.package_path, plan.version
    version_dir = package_path / version

    # Resolve: show what was decided, then copy in whatever the choice needs.
    with phase("Resolve"):
        for step in plan.phases[0].steps:
            emit(Step(step.text, step.kind))
        created = not has_recipe(version_dir)
        origin = _copy_in(engine, run)
        copied = run.precopied.status == COPIED if run.precopied is not None else created
        if run.tracker is not None and run.tracker.action in ("copy", "refresh"):
            sync_registry_tracker(engine, run.view, package_path, run.tracker)
        if origin.kind == "local":
            origin = _label_local(engine, run, version_dir, origin)

    # Fetch, Verify, Unpack, Prepare: populate App unless it is already there.
    populated: Populated | None = None
    populate = plan.populate
    connect = partial(_hand_over_data, engine, run) if _rebuilds_active_data(run) else None
    if populate is not None and populate.needed:
        # An archive that comes first has the finished files: nothing is fetched and nothing of the vendor runs.
        if populate.kind == "packed":
            for name in ("Fetch", "Verify"):
                emit_skipped(name)

        # Make the App now; any failure here leaves nothing outside the version directory and the work folder. The
        # registry's pin of this version is a known hash of it, and a file the vendor has replaced since says what to run.
        installed = run.view.installed is not None
        stale = (
            f"This version can no longer be downloaded; run `gupkg update {plan.package}` to get the vendor's current version."
            if installed else
            f"This version can no longer be downloaded; run `gupkg update {plan.package} --download-only` to get the vendor's "
            f"current version, then `gupkg install {plan.package}`."
        )
        # A ``store:`` address is looked for first beside the folder that the definition came from; named by its path, it need not be a source.
        given = run.distribution or (plan.copy_in.source if plan.copy_in is not None and plan.copy_in.origin in ("distribution", "store") else None)
        sources = replace(context, stores=(given.parent.parent, *context.stores)) if given is not None else context
        state = VersionState(version, version_dir, True, False, manifest=manifest)
        try:
            populated = make_app(
                run.places,
                unpack=lambda place: unpack_app(engine, package_path, plan.package, state, run.view.kept, place, connect),
                build=lambda group: populate_version(
                    engine, sources, package_path, version_dir, manifest, name=plan.package, version=version,
                    skip=run.request.skip, persist=_persisted(run), replace=run.request.refresh,
                    allow_installer=bool(run.settings["hooks.allow_vendor_installers"]),
                    known=registry_known_hash(run.view, version), stale_hint=stale,
                    connect=connect, published=registry_published_log(run.view, version), places=group,
                    found=run.places,
                ),
            )
        except BaseException:
            # A definition from a source, or one whose files are on a drive, goes again: the user corrects it there and installs it once
            # more, and without its files it would be taken for the user's choice.
            if copied and (origin.kind == "store" or manifest.source.on_drive or populate.kind == "packed"):
                take_back_version(version_dir)
                prune_empty_package(package_path)
            raise
        place = populated.place
        if run.request.operation == "install" and run.request.refresh and place is not None and place.kind == "file" and manifest.source.sha256 is None:
            emit(Step(
                f"made from {place.path}, which was saved earlier; whether the vendor offers another file by now was not asked. To take the vendor's: "
                f"gupkg install {command_name(plan.package, version)} --refresh --ignore-saved", "info",
            ))
    else:
        # The App is already in place, so the four population phases are reported as skipped.
        for name in ("Fetch", "Verify", "Unpack", "Prepare"):
            emit_skipped(name)

    # Fetching and unpacking take time: a file that no package owns may have appeared since the plan checked the disk. Look again
    # before anything is activated, so a refusal leaves ``current`` and the integration as they were.
    if not run.request.download_only:
        # The files granted by ``--overwrite`` are carried in ``run`` so the integrate step can report them as replaced.
        run = replace(run, replacing=_recheck_unowned(engine, run, [item.effect for item in plan.effects if item.action in ("add", "update")], (
            f" {plan.package} {version} was unpacked but not activated: `current`, the shims, shortcuts and the install record are unchanged."
        )))

    # Activate: hand the portable data over, then switch current.
    activated = _activate(engine, run, version_dir)

    # Integrate: diff the effects against the install record; the record lists what is really applied.
    with _after_switch(run, activated, "Integrate"):
        applied, failures, broadcast_warning = _integrate(engine, run)

    # Finish: the receipt and the install record come last.
    with _after_switch(run, activated, "Finish"), phase("Finish") as finishing:
        # A download-only update changes no integration, so the install record is left as it is.
        if not run.request.download_only:
            record = InstallRecord(context.mode, _link_after(run), tuple(applied))
            write_install_record(package_path, record)
        receipt = _write_receipt(engine, run, populated, origin)
        kept, not_kept = keep_downloads(engine, context, plan.package, version, version_dir, manifest, populated) if populated is not None else ({}, ())
        blind = _bring_own_tracker(engine, run)
        if failures:
            finishing.fail()

    # Unpacking is no reason to delete the archive: it may be the only copy of these files besides App, which a program can change.
    # The result says where the files came from, and that no vendor was asked for a version; a look before this says more.
    place = populated.place if populated is not None else None
    details: dict[str, Any] = {"vendor": "not asked", **(populated.came_from if populated is not None else {}), **kept}
    if place is not None and place.kind == "archive":
        details["note"] = f"unpacked; {ARCHIVE_NAME} stays as it is"

    # Collect every warning of the run, then build the result: a failed one names the effects that were not applied.
    # An unverified download is named in the result too (the console already showed it), so a script sees it.
    unverified = populated.checksum.note if populated is not None and populated.checksum is not None else None
    warnings = [*run.warnings, *([f"{plan.package} {version}: {unverified}"] if unverified else []), *([broadcast_warning] if broadcast_warning else []), *not_kept, *blind]
    if failures:
        return PackageResult(
            plan.package, plan.operation, False, "failed", version, plan.previous, context.mode, 3,
            {"code": "integrate-failed", "message": "These effects were not applied: " + "; ".join(failures)
             + f". The ones that were applied are recorded; `gupkg install {plan.package}` applies the others."},
            str(receipt), engine.log_path(package_path), tuple(warnings), {"applied": _describe(applied), "failed": failures, **kept},
        )

    # Success: the result carries the origin of the version directory and whether an App was built.
    return PackageResult(
        plan.package, plan.operation, True, _status(plan), version, plan.previous, context.mode, 0, None,
        str(receipt), engine.log_path(package_path), tuple(warnings),
        {**details, "origin": origin.kind, "populated": populated is not None, **({"label": origin.record.decision} if origin.record else {})},
    )


def _recheck_unowned(engine: Engine, run: ExecutionInput, effects: Sequence[Effect], state: str) -> tuple[UnownedFile, ...]:
    """Look at the disk again for *effects* about to be written; refuse an unowned file that ``--overwrite`` does not grant.

    The names of the package's own install record are its own. Returns the files that ``run.replacing`` already granted and
    those that appeared since, which ``--overwrite`` grants too (they are reported as replaced when written).

    Raises
    ------
    FileExists
        With *state* appended, naming the paths and the ``--overwrite`` value that lifts it; nothing has been written.
    """
    record = run.view.record.effects if run.view.record is not None else ()
    own = {key: run.plan.package for key in provided_names(record)}
    verb = "installed" if run.plan.operation != "repair" else "repaired"
    now = check_unowned(run.plan.package, find_unowned(engine.system, effects, own), run.request.overwrite, verb=verb, state=state)
    return tuple({name_key("file", item.path): item for item in (*run.replacing, *now)}.values())


@contextmanager
def _after_switch(run: ExecutionInput, activated: bool, step: str) -> Iterator[None]:
    """Say, when a step that runs after ``current`` moved fails with an ``OSError``, which step failed and where ``current`` points now.

    ``current`` is not moved back: the integration and the install record may already describe the new version, so a rollback
    would have to undo those too. The message states the real state and the command that returns to the old version.
    The exception type stays ``OSError``, so the exit code does not change.
    """
    try:
        yield
    except OSError as error:
        # Before ``current`` moved nothing has changed, so the error passes through unchanged.
        if not activated:
            raise

        # After the switch, build a message that states the real state and how to return to the old version.
        plan = run.plan
        old = plan.previous if plan.previous and plan.previous.casefold() != (plan.version or "").casefold() else None
        back = (
            f"; version {old} is kept. `gupkg verify {plan.package}` shows its state, `gupkg switch {plan.package} {old}` returns to the old version"
            if old else f". `gupkg verify {plan.package}` shows its state"
        )
        raise OSError(
            f"the {step} step failed: {error}. The package is now on {plan.version}: `current` points to "
            f"{plan.version}{back}."
        ) from error


def emit_skipped(name: str) -> None:
    """Report a phase that did not run: a start event and an end event with the status ``skipped``.

    Parameters
    ----------
    name : str
        The phase name (``Fetch``, ``Verify``, ``Unpack``, ``Prepare``...).
    """
    with phase(name) as skipped:
        skipped.skip()


def _status(plan: InstallPlan) -> str:
    """Return the status word of a successful install-like plan."""
    if plan.extra.get("download_only"):
        return "prepared"
    if plan.operation == "switch":
        return "switched"
    if plan.operation == "update":
        return "updated"
    if plan.previous is not None and plan.previous.casefold() == (plan.version or "").casefold():
        return "repaired"
    return "installed"


def _describe(effects: Sequence[Effect]) -> list[str]:
    """Return one readable line per effect."""
    lines = []
    for effect in effects:
        fields = effect.fields
        lines.append(f"{effect.kind} {fields.get('path') or fields.get('entry') or fields.get('name')}")
    return lines


# ---------------------------------------------------------------------------
# Copy in
# ---------------------------------------------------------------------------


def _copy_in(engine: Engine, run: ExecutionInput) -> _Origin:
    """Copy the chosen version into the package root (a registry version or a distribution folder), if the plan says so."""
    plan, context = run.plan, run.context
    copy = plan.copy_in
    origin = _Origin()

    # Nothing to copy: the version directory is already in the root.
    if copy is None and run.precopied is None:
        return origin
    version_dir = plan.package_path / (plan.version or "")

    # A distribution folder is copied (or was copied already by an elevated caller); a divergent existing copy is refused.
    if run.precopied is not None or copy.origin == "distribution":
        source = run.distribution if run.precopied is not None else copy.source
        outcome = run.precopied or copy_distribution(source, context.root, required=context)
        if outcome.status == DIVERGED:
            raise DistributionRefused(
                f"{outcome.destination} exists and differs from {source}; it was left alone. Install the local copy "
                f"with `gupkg install {plan.package}@{plan.version}`, or remove it first."
            )

        # Report the copy, then prove that the copy is the planned manifest and matches the registry's fingerprint.
        origin = _Origin("distribution", str(source), outcome.source_marked)
        emit(Step(f"Copied {outcome.files} files into {outcome.destination}"
                  + (" (the source carried the Mark of the Web; the copies do not)" if outcome.source_marked else ""), "add"))
        created = outcome.status == COPIED
        _require_same_manifest(run, version_dir, created=created)
        _verify_distribution(run, version_dir, origin, created=created)
        return origin

    # A packed version is copied like a registry's; no registry publishes it, so nothing vouches for its definition.
    if copy.origin == "store":
        created = not has_recipe(version_dir)
        copy_registry_version(engine, run.context, plan.package_path, copy.source, plan.version or "", from_store=True)
        emit(Step(f"Copied {plan.version} from {run.context.source_name(copy.source.parent.parent)} ({copy.source.parent.parent})", "add"))
        _require_same_manifest(run, version_dir, created=created)
        if created and not (context.root / DATA_DIR_NAME / LOCATION_FILE).is_file():
            carry_forward(run.view, version_dir)
        return _Origin("store", str(copy.source), None, ChecksumRecord(ORIGIN_NOT_VERIFIED))

    # A registry version is copied by the staged, never-overwriting copy and verified the same way.
    if copy.origin == "registry":
        created = not has_recipe(version_dir)
        copy_registry_version(engine, run.context, plan.package_path, copy.source, plan.version or "")
        origin = _Origin("registry", f"{copy.registry}", None)
        emit(Step(f"Copied {plan.version} from source {copy.registry}", "add"))
        _require_same_manifest(run, version_dir, created=created)
        _verify_distribution(run, version_dir, origin, created=created)

        # A bundled install (no gupkg-location in the root) keeps its own gupkg: it is carried in after the copy was verified,
        # because the launchers it adds are part of the fingerprint.
        if created and not (context.root / DATA_DIR_NAME / LOCATION_FILE).is_file():
            carry_forward(run.view, version_dir)
    return origin


def _require_same_manifest(run: ExecutionInput, version_dir: Path, *, created: bool) -> None:
    """Require the copied ``pkg.toml`` to be the manifest that was planned; a source that changed while it was copied is refused.

    The plan was made from the source folder; the copy is what gets installed, so it is read again and compared.
    A copy that this run created is removed when it differs.
    """
    # Read the copy back; an unreadable or invalid manifest counts as different from the plan.
    try:
        copied = parse_manifest((version_dir / MANIFEST_NAME).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        copied, problem = None, str(error)
    else:
        problem = "it is not the pkg.toml that was planned"

    # A different manifest is refused; a copy this run created is removed so nothing half-installed remains.
    if copied != run.chosen.manifest:
        if created:
            take_back_version(version_dir)
            prune_empty_package(run.plan.package_path)
        raise DistributionRefused(f"{version_dir / MANIFEST_NAME} changed while it was being copied ({problem}); nothing was installed.")


def _verify_distribution(run: ExecutionInput, version_dir: Path, origin: _Origin, *, created: bool) -> None:
    """Judge the copied version directory against the registry's fingerprint and set its origin label (design 9.2, D29).

    A match labels it ``registry-fingerprint``; no published fingerprint labels it ``origin-not-verified``; a mismatch
    refuses the install, naming the files that differ, and removes the copy this run created.
    """
    # Without a published fingerprint the copy cannot be verified, and the label says so.
    if run.registry_fingerprint is None:
        origin.record = ChecksumRecord(ORIGIN_NOT_VERIFIED)
        return

    # Compare the copy with the fingerprint; a match labels the origin.
    problems = verify_directory(version_dir, run.registry_fingerprint.lower(), run.registry_path)
    if not problems:
        origin.record = ChecksumRecord(REGISTRY_FINGERPRINT, registry=run.registry_name)
        emit(Step(f"Verified against source {run.registry_name}: the fingerprint matches", "ok"))
        _note_uncovered_app(run, origin)
        return

    # A mismatch refuses the install and removes the copy this run created.
    if created:
        take_back_version(version_dir)
        prune_empty_package(run.plan.package_path)
    raise FingerprintMismatch(
        f"{run.plan.package} {run.plan.version} is not what source {run.registry_name} publishes: "
        + "; ".join(problems[:21]) + ". Nothing was installed.",
    )


def _note_uncovered_app(run: ExecutionInput, origin: _Origin) -> None:
    """Say, when the version comes with its ``App``, that the registry fingerprint (which ignores ``App``) does not vouch for it."""
    if run.chosen.manifest.source.shipped:
        origin.app_covered = False
        run.warnings.append(f"{run.plan.package} {run.plan.version}: verified (App not covered): the App comes with the version, and the fingerprint of the source ignores it")
        emit(Warning(run.warnings[-1]))


def _label_local(engine: Engine, run: ExecutionInput, version_dir: Path, origin: _Origin) -> _Origin:
    """Label a version directory that was already in the root: compare it with the registry's fingerprint when one exists.

    A mismatch here is the user's own edit of a local version, so it is reported, not refused (the local copy wins, design 5.3).
    """
    # Without a published fingerprint there is nothing to compare with.
    if run.registry_fingerprint is None:
        return origin

    # A match (allowing the launchers ``update`` adds) vouches for the copy; a difference is only reported.
    expected = run.registry_fingerprint.lower()
    if not verify_directory(version_dir, expected, run.registry_path) or _differs_only_by_launchers(version_dir, run.registry_path):
        origin.record = ChecksumRecord(REGISTRY_FINGERPRINT, registry=run.registry_name)
        _note_uncovered_app(run, origin)
    else:
        origin.record = ChecksumRecord(ORIGIN_NOT_VERIFIED)
        run.warnings.append(f"{run.plan.package} {run.plan.version} differs from the fingerprint of source {run.registry_name}")
        emit(Warning(run.warnings[-1]))
    return origin


def _differs_only_by_launchers(version_dir: Path, registry_copy: Path | None) -> bool:
    """Return whether the only difference from the registry's copy is launchers that this version has and the copy lacks.

    ``update`` writes ``install.cmd`` and ``manage.cmd`` into every new version directory; the fingerprint covers
    them, so a version written next to a registry copy that has none would otherwise look edited. Compared without them, it is
    the registry's copy. A launcher that the registry copy also has and that differs is a real difference.
    """
    if registry_copy is None:
        return False
    try:
        found = differences(registry_copy, version_dir)
    except FingerprintError:
        return False
    return bool(found) and all(line in {f"{name} (extra)" for name in WRITTEN_LAUNCHERS} for line in found)


def copy_registry_version(engine: Engine, context: Scope, package_path: Path, source: Path, version: str, *, from_store: bool = False) -> Path:
    """Copy one version folder of a registry or a store into ``<package>\\<version>``, never overwriting.

    Parameters
    ----------
    engine : Engine
        Supplies the work-folder trust check.
    context : Scope
        The resolved install mode (unused by the copy itself).
    package_path : Path
        The package root.
    source : Path
        The version folder of the registry or the store.
    version : str
        The version directory name to create.
    from_store : bool
        The folder is in a local source. Its files are never copied: ``App`` is made from them, or from the address of the recipe.

    Returns
    -------
    Path
        The version directory. One that is a version already is kept as it is, and a ``src`` of the user stays beside the copy.

    Raises
    ------
    OSError
        If the copy fails; the staging folder is removed and nothing is left in the package root.
    DistributionRefused
        If the registry's folder contains a link.
    """
    # An existing directory of that name wins; it is never overwritten.
    destination = package_path / version
    if has_recipe(destination):
        return destination

    # Stage the copy in the package's work folder, refuse links, and publish it with one rename.
    package_path.mkdir(parents=True, exist_ok=True)
    work = require_work_folder(engine, package_path / DATA_DIR_NAME / "work") / scratch_name("copy")
    try:
        staged = work / version
        # A packed version is unpacked from where it is, so its archive stays behind, and so does what was noted about it there.
        # What App is made from is read where it is, whatever the version is made from.
        # An App beside such files was made by nobody knows whom, and is made again from them.
        recipe = parse_manifest((source / MANIFEST_NAME).read_text(encoding="utf-8-sig")).source
        built = from_store or has_archive(source) or recipe.payload is not None or recipe.file is not None
        left = {SRC_NAME, *(("app", "app.7z", "app.info", "app.certificate") if built else ())}
        shutil.copytree(source, staged, symlinks=True, ignore=lambda folder, names: {
            name for name in names if Path(folder) == source and name.casefold() in left
        })
        _refuse_links(staged)
        put_version(staged, destination)
    finally:
        remove_work(work)
    return destination


def carry_forward(view: PackageView, target: Path) -> None:
    """Copy the package's own bundled ``gupkg`` folder from its active (else newest) version into *target*.

    A root with no gupkg-location has no installed gupkg to manage the package, so every new version directory of a
    bundled install carries the package's own copy (design 5.3 rule 1, 21.4, decision D32), whichever gupkg runs the
    operation. The launchers are not copied: every gupkg writes them from the template. A folder that *target* already
    has is left alone.

    Parameters
    ----------
    view : PackageView
        The package whose active (else newest valid) version provides the ``gupkg`` folder.
    target : Path
        The new version directory that receives the copy.
    """
    # Prefer the active version as the source, else the newest valid one.
    source: Path | None = None
    if view.installed is not None:
        source = view.installed.path
    elif view.local is not None and view.local.valid_versions:
        source = view.local.valid_versions[-1].path
    if source is None or canonical_path(source) == canonical_path(target):
        return

    # Copy the folder without following links, and never over one that is already there.
    item = source / "gupkg"
    if os.path.lexists(item) and not is_reparse_point(item) and item.is_dir() and not os.path.lexists(target / "gupkg"):
        shutil.copytree(item, target / "gupkg", symlinks=True)


def _bring_own_tracker(engine: Engine, run: ExecutionInput) -> tuple[str, ...]:
    """Copy the ``_check_updates`` beside gupkg's own distribution folder into the package that has none; return the warnings.

    gupkg looks for its own releases with that folder. The package works without it, so a failure is a warning and stops nothing.
    """
    destination = run.plan.package_path / TRACKER_DIR_NAME
    if run.distribution is None or run.plan.package.casefold() != "gupkg" or os.path.lexists(destination):
        return ()
    source = run.distribution.parent / TRACKER_DIR_NAME
    if not os.path.lexists(source):
        return ()

    # The folder appears complete or not at all.
    try:
        work = require_work_folder(engine, run.plan.package_path / DATA_DIR_NAME / "work") / scratch_name("tracker")
        try:
            work.mkdir()
            copy_definition(source, work / TRACKER_DIR_NAME)
            os.replace(work / TRACKER_DIR_NAME, destination)
        finally:
            remove_work(work)
    except (OSError, ValueError, RuntimeError) as error:
        text = f"{source} was not copied: {error}. {cannot_look_for_gupkg(run.plan.package_path)}"
        emit(Warning(text))
        return (text,)
    emit(Step(f"Copied {TRACKER_DIR_NAME}, with which gupkg looks for its own updates", "add"))
    return ()


def cannot_look_for_gupkg(package_path: Path) -> str:
    """Return the words for a gupkg that has nothing to look for its own updates with.

    Parameters
    ----------
    package_path : Path
        The package folder of gupkg.

    Returns
    -------
    str
        What is missing, and what puts it back.
    """
    return (f"gupkg cannot look for updates of itself, because {package_path / TRACKER_DIR_NAME} is missing. "
            f"Copy the folder gupkg\\{TRACKER_DIR_NAME} from the release ZIP (https://github.com/guraltsev/gupkg/releases) into {package_path}. "
            "When there is a newer release, gupkg-bootstrap.cmd does it too")


def sync_registry_tracker(engine: Engine, view: PackageView, package_path: Path, sync: TrackerSync) -> str | None:
    """Copy (or refresh) the followed registry's tracker into ``<package>\\_check_updates``; return the new content hash.

    ``keep`` and ``none`` do nothing. A refresh replaces the unedited local copy: the old folder is moved aside first and
    restored if the new one cannot be put in place.

    Parameters
    ----------
    engine : Engine
        Supplies the work-folder trust check.
    view : PackageView
        The package (unused by the copy itself).
    package_path : Path
        The package root.
    sync : TrackerSync
        What to do with the registry's tracker (``copy``, ``refresh``, ``keep`` or ``none``).

    Returns
    -------
    str or None
        The content hash of the new tracker folder, or ``None`` when nothing was copied.

    Raises
    ------
    DistributionRefused
        If the registry's tracker contains a link.
    OSError
        If the new folder cannot be put in place (the old one is restored).
    """
    if sync.action not in ("copy", "refresh") or sync.registry_tracker is None:
        return None
    destination = package_path / "_check_updates"
    package_path.mkdir(parents=True, exist_ok=True)
    work = require_work_folder(engine, package_path / DATA_DIR_NAME / "work") / scratch_name("tracker")
    try:
        # Stage a link-free copy of the registry's tracker away from the package.
        staged = work / "_check_updates"
        shutil.copytree(sync.registry_tracker.path, staged, symlinks=True)
        _refuse_links(staged)

        # Move the old tracker aside, put the new one in place, and restore the old one if that fails. A recipe that gupkg
        # would keep (the package's own) is saved in the package's .gupkg folder, never deleted.
        old = _saved_recipe_folder(engine, package_path) if sync.replaces_own or sync.action == "copy" else work / "old"
        if os.path.lexists(destination):
            old.parent.mkdir(parents=True, exist_ok=True)
            os.replace(destination, old)
        try:
            os.replace(staged, destination)
        except OSError:
            # Put the old tracker back so the package never ends up without one.
            if old.exists():
                os.replace(old, destination)
            raise
    finally:
        remove_work(work)

    # Report the sync and return the hash that the install record keeps for the tracker.
    if sync.replaces_own:
        emit(Step(f"replaced the package's update recipe with the one of source {view.registry.registry}", "add"))
        if old.exists():
            emit(Step(f"the old recipe is saved in {old}", "info"))
    else:
        emit(Step(f"{'refreshed' if sync.action == 'refresh' else 'copied'} the update recipe of source {view.registry.registry} into the package", "add"))
    return tree_hash(destination)


def _saved_recipe_folder(engine: Engine, package_path: Path) -> Path:
    """Return a new folder name below ``<package>\\.gupkg\\recipes`` for a replaced update recipe, named by the time."""
    base = package_path / DATA_DIR_NAME / "recipes" / f"{engine.now().strftime('%Y%m%dT%H%M%SZ')}-_check_updates"
    folder, number = base, 1
    while os.path.lexists(folder):
        number += 1
        folder = base.with_name(f"{base.name}-{number}")
    return folder


def record_registry_tracker(view: PackageView, package_path: Path, digest: str) -> None:
    """Record in the install record the hash of the registry's recipe just copied into an installed package.

    The hash is what later tells an unedited copy (refreshed when the registry's changes) from one the person edited (kept).
    A package with no install record is not installed; its install records the hash.

    Parameters
    ----------
    view : PackageView
        The package, as described before the copy.
    package_path : Path
        The package root.
    digest : str
        The content hash of the copied recipe (``sync_registry_tracker``).
    """
    if view.record is None:
        return
    link = view.record.link or Link()
    revision = view.registry.revision if view.registry is not None else link.revision
    write_install_record(package_path, replace(view.record, link=replace(link, revision=revision, tracker_sha256=digest)))


def _refuse_links(folder: Path) -> None:
    """Raise ``DistributionRefused`` when a copy contains a link or junction."""
    for current, folders, files in os.walk(folder):
        for name in (*folders, *files):
            if is_reparse_point(Path(current) / name):
                raise DistributionRefused(f"{Path(current) / name} is a link; links are never copied into a package")


def prune_empty_package(package_path: Path) -> None:
    """Remove a package root that this run created and that holds nothing but empty gupkg folders.

    Parameters
    ----------
    package_path : Path
        The package root to remove when it holds only empty folders.
    """
    # Empty the data folder bottom-up first, so the package root itself can then be removed if it is empty.
    try:
        data = package_path / DATA_DIR_NAME
        if data.is_dir() and not is_reparse_point(data):
            for item in sorted(data.rglob("*"), key=lambda path: len(path.parts), reverse=True):
                if item.is_dir() and not any(item.iterdir()):
                    item.rmdir()
            if not any(data.iterdir()):
                data.rmdir()

        # Remove the package root only when nothing at all is left in it.
        if not any(package_path.iterdir()):
            package_path.rmdir()
    except OSError:
        return


# ---------------------------------------------------------------------------
# Activate and integrate
# ---------------------------------------------------------------------------


def _activate(engine: Engine, run: ExecutionInput, version_dir: Path) -> bool:
    """Hand the portable data over and switch ``current`` to *version_dir*; return whether ``current`` moved."""
    plan, context = run.plan, run.context

    # A plan that does not move ``current`` only reports the phase as skipped.
    if next(item for item in plan.phases if item.name == "Activate").skipped:
        emit_skipped("Activate")
        return False
    with phase("Activate"):
        # Persisted state is handed over before ``current`` moves, also when only the version that is left persists any.
        system, package_path = engine.system, plan.package_path
        _hand_over_data(engine, run, version_dir / "App")

        # Switch the junction; if that fails after the old one was removed, put the previous version back.
        emit(Step(f"current -> {plan.version}", "add"))
        current = package_path / "current"
        clear_uninstalled(package_path)
        try:
            system.create_junction(current, version_dir)
        except (OSError, RuntimeError) as error:
            # Replacing a junction removes the old one first: put the previous version back so the package stays installed.
            previous = run.view.installed.path if run.view.installed is not None else None
            if previous is not None and not os.path.lexists(current):
                try:
                    system.create_junction(current, previous)
                except (OSError, RuntimeError):
                    pass
            raise OSError(f"current could not be switched to {plan.version}: {error}") from error
    _note_going_back(run)
    return True


def _note_going_back(run: ExecutionInput) -> None:
    """Remember the version that was left for an older one, so that ``update`` waits for something newer; forget it once it is passed.

    An older number that the vendor itself offers as its newest is no step back: the vendor numbers anew. Then the versions here with a
    higher number are the old ones. A version of the user's own counts as the one that it was made from.
    """
    plan, kept = run.plan, run.view.kept
    left, superseded = kept.left, kept.superseded
    previous = split_version(plan.previous)[0] if plan.previous is not None and is_own_version(plan.previous) else plan.previous
    if plan.version.casefold() in map(str.casefold, superseded):
        superseded = ()
    if previous is not None and compare_versions(plan.version, previous) < 0:
        offered = (read_track_state(plan.package_path) or {}).get("found")
        if isinstance(offered, str) and offered.casefold() == plan.version.casefold():
            higher = [item.name for item in run.view.local.versions if compare_versions(item.name, plan.version) > 0]
            left, superseded = None, tuple(dict.fromkeys((*superseded, *higher)))
        elif left is None or compare_versions(previous, left) > 0:
            left = previous
    if left is not None and compare_versions(plan.version, left) >= 0:
        left = None

    # The switch itself is done: a failure here only means that ``update`` will offer the newer version again.
    after = replace(kept, left=left, back_to=plan.version if left is not None else None, superseded=superseded)
    if kept.hold_problem is None and after != kept:
        try:
            write_hold(plan.package_path, after)
        except (OSError, ValueError) as error:
            run.warnings.append(f"it could not be noted that you went back from {plan.previous}, so `gupkg update` will offer it again: {error}")
            emit(Warning(run.warnings[-1]))
            return
        if left is not None:
            emit(Step(f"`gupkg update` waits for a version newer than {left}", "info"))


def _persisted(run: ExecutionInput) -> tuple[str, ...]:
    """Return the paths below ``App`` that hold data in the version of this run."""
    return run.view.kept.persisted(run.chosen.manifest)


def _rebuilds_active_data(run: ExecutionInput) -> bool:
    """Tell whether the run makes the ``App`` of the active version again and it persists data; ``_activate`` does nothing then."""
    skipped = next(item for item in run.plan.phases if item.name == "Activate").skipped
    return bool(skipped) and run.plan.previous == run.plan.version and bool(_persisted(run))


def _hand_over_data(engine: Engine, run: ExecutionInput, incoming: Path) -> None:
    """Save the outgoing version's persisted state into ``data`` and link it into the *incoming* ``App`` (design 6.3).

    When the active version is rebuilt, the outgoing and the incoming ``App`` are the old and the new one of that version.
    """
    _save_data(engine, run)

    # Link the saved items into the incoming App.
    data = run.plan.package_path / "data"
    wanted = _persisted(run)
    if wanted:
        if is_reparse_point(data):
            raise DistributionRefused(f"{data} is a link; refusing to keep portable state through it")
        data.mkdir(parents=True, exist_ok=True)
        for item in hand_over(engine.system, incoming, data, wanted, run.view.kept.persist):
            emit(Step(f"persisted {item} (data\\)", "info"))


def _save_data(engine: Engine, run: ExecutionInput) -> None:
    """Copy what the active version persists from its ``App`` into ``data``: a persisted file is a copy there, not a link."""
    # Only a populated version that persists something has state to save.
    plan, view = run.plan, run.view
    previous = view.local.version(plan.previous) if view.local and plan.previous else None
    if previous is None or previous.manifest is None or not previous.populated:
        return
    persist = view.kept.persisted(previous.manifest)
    if not persist:
        return

    # The shared ``data`` folder must be a real folder, never a link that would redirect the state elsewhere.
    data = plan.package_path / "data"
    if is_reparse_point(data):
        raise DistributionRefused(f"{data} is a link; refusing to keep portable state through it")
    for item in hand_back(engine.system, previous.path / "App", data, persist):
        emit(Step(f"saved {item} to data\\", "info"))


def _integrate(engine: Engine, run: ExecutionInput) -> tuple[list[Effect], list[str], str | None]:
    """Apply the plan's effect diff; return the effects now on the machine, the failures and a broadcast warning.

    New and changed effects are applied first, stale ones removed afterwards. A failure of one effect never
    stops the others, and a failed removal stays in the record so that the next run retries it.
    """
    plan = run.plan

    # With every effect already right there is nothing to apply; the record stays as planned.
    if not any(item.action != "keep" for item in plan.effects):
        emit_skipped("Integrate")
        return [item.effect for item in plan.effects], [], None

    # Names of files that ``--overwrite`` lets this run replace, so each replacement can be reported when it is written.
    effect_ctx = effect_context(run.context, plan.package_path, engine.effect_env)
    replacing = {name_key("shortcut" if item.kind == OVERWRITE_SHORTCUTS else "file", item.path) for item in run.replacing}
    applied: list[Effect] = []
    failures: list[str] = []
    changed_environment = False
    with phase("Integrate") as integrating:
        # Apply new and changed effects first; one failing effect never stops the others.
        for item in (item for item in plan.effects if item.action != "remove"):
            if item.action == "keep":
                applied.append(item.effect)
                continue
            try:
                # Once more right before the write (``current`` has moved): a file that appeared since is never replaced silently.
                granted = _recheck_unowned(engine, run, [item.effect], (
                    f" {plan.package} {plan.version} is already active; this effect was not applied and is not in the install record."
                ))
                replacing.update(name_key("shortcut" if found.kind == OVERWRITE_SHORTCUTS else "file", found.path) for found in granted)
                result = apply_effect(engine.system, item.effect, effect_ctx, item.previous)
            except (OSError, ValueError) as error:
                # A failed effect is reported; the previous version of it, if any, stays in the record.
                failures.append(f"{effect_label(item.effect)}: {error}")
                if item.previous is not None:
                    applied.append(item.previous)
                emit(Warning(failures[-1]))
                continue

            # Record the applied effect and report it; a file written over an unowned one is named as replaced.
            applied.append(result)
            changed_environment = changed_environment or changes_environment(result)
            # The step's kind draws the + mark; an update says so in words, as the plan does.
            emit(Step(f"{effect_label(result)}" + ("" if item.action == "add" else "  updated"), "add"))
            for path in (item.effect.fields.get("path"), item.effect.fields.get("config")):
                if path and name_key("shortcut" if item.effect.kind == "shortcut" else "file", str(path)) in replacing:
                    emit(Step(f"replaced {path} (no installed package owned it)", "info"))

        # Remove stale effects afterwards; a failed removal stays in the record so the next run retries it.
        for item in (item for item in plan.effects if item.action == "remove"):
            try:
                removed = remove_effect(engine.system, item.effect, effect_ctx)
            except EffectError as error:
                # The record names something outside the mode's folders: it is ignored and dropped, never acted on.
                run.warnings.append(f"Ignored a recorded effect: {error}")
                emit(Warning(run.warnings[-1]))
                continue
            except (OSError, ValueError) as error:
                failures.append(f"{effect_label(item.effect)}: {error}")
                applied.append(item.effect)
                emit(Warning(failures[-1]))
                continue
            changed_environment = changed_environment or (removed and changes_environment(item.effect))
            emit(Step(f"{effect_label(item.effect)}  stale" + (", removed" if removed else ", left in place"), "remove"))

        # One broadcast for the whole change of the environment.
        warning = None
        if changed_environment:
            try:
                engine.system.broadcast_environment_change()
            except OSError as error:
                warning = f"The environment change could not be broadcast: {error}. New programs see it after a sign-in."
                emit(Warning(warning))
        if failures:
            integrating.fail()
    return applied, failures, warning


def _link_after(run: ExecutionInput) -> Link | None:
    """Return the link of the install record after this run (the tracker sync updates its hash and revision)."""
    link = run.view.link
    sync = run.tracker
    if sync is None or sync.action not in ("copy", "refresh") or sync.registry_tracker is None:
        return link
    base = link or Link()
    revision = run.view.registry.revision if run.view.registry is not None else base.revision
    return replace(base, revision=revision, tracker_sha256=sync.registry_tracker.sha256)


def _write_receipt(
    engine: Engine, run: ExecutionInput, populated: Populated | None, origin: _Origin
) -> Path:
    """Write the receipt of this version: what it came from, the checksum facts, the ``App`` fingerprint and the log."""
    plan = run.plan
    sections: dict[str, Any] = dict(populated.sections) if populated is not None else {}

    # An App that was already there is logged once: a log is never replaced here, so a later repair cannot bless a file that was changed
    # since. Of a version with an upstream the log would pass off files that gupkg did not install as the vendor's, and beside an
    # archive without a log it would describe files that nobody compared with the archive.
    version_dir, upstream = plan.package_path / (plan.version or ""), run.chosen.manifest.source.recoverable
    if populated is None and not upstream and (version_dir / "App").is_dir() and not has_archive(version_dir):
        skip = skipped_paths(run.chosen.manifest, run.view.kept)
        log, why = settled_log(plan.package_path, plan.version or "", skip)
        if log is None and why == NO_LOG and "app" not in (read_receipt(plan.package_path, plan.version or "").data or {}):
            write_log(version_dir, scan_app(version_dir / "App", skip, task="writing the file list"))

    # The checksum facts come from the population, else from the verification of the copied version.
    checksum = populated.checksum if populated is not None and populated.checksum is not None else origin.record
    if checksum is not None:
        sections["checksum"] = checksum.to_data()
    elif populated is not None:
        sections.pop("checksum", None)

    # Where the version directory came from is recorded only when it was not simply local.
    if origin.kind != "local" or origin.source_marked is not None or origin.app_covered is not None:
        sections["origin"] = {
            "kind": origin.kind,
            **({"app_covered": origin.app_covered} if origin.app_covered is not None else {}),
            **({"copied_from": origin.copied_from} if origin.copied_from else {}),
            **({"source_marked": origin.source_marked} if origin.source_marked is not None else {}),
        }
    # Who wrote pkg.toml, for a version that this run copied from a store, or from a registry, whose recipe corrects it later.
    copied = plan.copy_in
    if copied is not None and copied.origin in ("store", "registry") and origin.kind == copied.origin:
        by, name = (BY_VERSION, run.context.source_name(copied.source.parent.parent)) if copied.origin == "store" else (BY_RECIPE, copied.registry or "")
        sections["definition"] = definition_record(by, name, version_dir)
    # When the App was built, and by which gupkg. Only facts about the App: what a run did lives in the run's log. Of a version with an
    # upstream a missing time stays missing: it says that the file list may have been changed since.
    if populated is not None:
        sections.update(populated.built(engine))
    elif not upstream and "built" not in (read_receipt(plan.package_path, plan.version or "").data or {}):
        sections.update(Populated({}).built(engine))
    return update_receipt(plan.package_path, plan.version or "", sections)


# ---------------------------------------------------------------------------
# Uninstall
# ---------------------------------------------------------------------------


def execute_uninstall(engine: Engine, run: ExecutionInput) -> PackageResult:
    """Remove every recorded effect, then ``current``; with ``--purge`` delete the package root too.

    A failed removal stays in the install record so that the next run retries it. Version directories (and every
    ``App``) stay unless ``--purge`` was given and confirmed by the caller.

    Parameters
    ----------
    engine : Engine
        The machine boundary and the log lookup.
    run : ExecutionInput
        The uninstall plan (``plan_uninstall``) and its package view.

    Returns
    -------
    PackageResult
        ``uninstalled`` or ``purged``; a failed result with the code ``integrate-failed`` when an effect could not be removed.

    Raises
    ------
    OSError
        If ``--purge`` cannot delete the package root; the message says what is already done and how to finish.
    PortableError
        If the persisted state cannot be saved into ``data``; nothing was removed.
    """
    plan, context = run.plan, run.context
    package_path = plan.package_path

    effect_ctx = effect_context(context, package_path, engine.effect_env)
    remaining: list[Effect] = []
    failures: list[str] = []
    changed_environment = False

    # Save the settings first: when that fails nothing has been removed yet. A purge deletes them with the rest.
    if not run.request.purge:
        _save_data(engine, run)

    # Integrate: remove what the install record says was applied.
    if not plan.effects:
        emit_skipped("Integrate")
    else:
        with phase("Integrate") as integrating:
            # Remove every recorded effect; a failure is kept in the record and never stops the others.
            for item in plan.effects:
                try:
                    removed = remove_effect(engine.system, item.effect, effect_ctx)
                except EffectError as error:
                    # The record names something outside the mode's folders: it is ignored and dropped, never acted on.
                    run.warnings.append(f"Ignored a recorded effect: {error}")
                    emit(Warning(run.warnings[-1]))
                    continue
                except (OSError, ValueError) as error:
                    failures.append(f"{effect_label(item.effect)}: {error}")
                    remaining.append(item.effect)
                    emit(Warning(failures[-1]))
                    continue
                changed_environment = changed_environment or (removed and changes_environment(item.effect))
                emit(Step(f"{effect_label(item.effect)}" + ("" if removed else "  (left in place)"), "remove"))

            # One broadcast for the whole change of the environment.
            if changed_environment:
                try:
                    engine.system.broadcast_environment_change()
                except OSError as error:
                    emit(Warning(f"The environment change could not be broadcast: {error}"))
            if failures:
                integrating.fail()

    # Activate: remove the current junction.
    current = package_path / "current"
    if plan.previous is None and not os.path.lexists(current):
        emit_skipped("Activate")
    else:
        with phase("Activate"):
            if engine.system.is_link(current):
                emit(Step("current removed", "remove"))
                engine.system.remove_link(current)

    # Finish: the record keeps the mode and link; a purge deletes the package root.
    with phase("Finish"):
        # A confirmed purge deletes the package root; its log is released first so the file can go too.
        if run.request.purge and not failures:
            emit(Step(f"Deleting {package_path} (including data\\)", "remove"))
            release_package_log(package_path)

            # A folder that cannot be deleted gets a message that says what is done and how to finish.
            try:
                remove_tree(package_path)
            except OSError as error:
                raise OSError(_purge_failure_text(plan.package, package_path, error)) from error
            return PackageResult(
                plan.package, "uninstall", True, "purged", plan.previous, plan.previous, context.mode, 0, None, None,
                engine.log_path(package_path), tuple(run.warnings), {"purged": str(package_path)},
            )

        # Without a purge the record keeps the mode and link, and lists only the effects that could not be removed.
        base = run.view.record or InstallRecord(context.mode, run.view.link)
        write_install_record(package_path, InstallRecord(base.mode or context.mode, base.link, tuple(remaining)))
        if not remaining and not os.path.lexists(current):
            try:
                mark_uninstalled(package_path)
            except (OSError, ValueError) as error:
                run.warnings.append(f"{plan.package} is uninstalled, but that could not be noted, so `gupkg cleanup` leaves it alone: {error}")
                emit(Warning(run.warnings[-1]))

    # Build the result: a failed one tells the user the leftovers stay recorded.
    if failures:
        return PackageResult(
            plan.package, "uninstall", False, "failed", plan.previous, plan.previous, context.mode, 3,
            {"code": "integrate-failed", "message": "These effects were not removed: " + "; ".join(failures)
             + ". They stay in the install record; run the command again."},
            None, engine.log_path(package_path), tuple(run.warnings), {"failed": failures},
        )

    # Success: the version directories stay and are listed as kept.
    return PackageResult(
        plan.package, "uninstall", True, "uninstalled", plan.previous, plan.previous, context.mode, 0, None, None,
        engine.log_path(package_path), tuple(run.warnings), {"kept_versions": [item.name for item in run.view.local.versions]},
    )


def _purge_failure_text(name: str, package_path: Path, error: OSError) -> str:
    """Say what a failed ``--purge`` could not delete and why, what is already done, and the command that finishes it.

    By the time the folder is deleted the integration and ``current`` are already removed, so the package is uninstalled; only
    its folder is left. A file that another program holds open (Windows errors 32 and 33) is named as in use.
    """
    where = str(getattr(error, "filename", None) or package_path)
    why = "is in use by another program" if getattr(error, "winerror", None) in (32, 33) else f"could not be deleted ({error.strerror or error})"
    advice = "close the program" if getattr(error, "winerror", None) in (32, 33) else "remove the cause"
    return (
        f"{where} {why}. The package is uninstalled: its integration and `current` are removed; its folder {package_path} is "
        f"still there. To finish, {advice}, then run `gupkg uninstall {command_name(name)} --purge` again."
    )


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------


def execute_cleanup(
    engine: Engine, view: PackageView, plan: CleanupPlan, gupkg_found: bool, copies: Mapping[str, Path] | None = None,
    raw: Callable[[VersionState], Sequence[Path]] | None = None, sources: Sequence[Path] = (), saved: Mapping[str, str] | None = None,
    unasked: str = "",
) -> PackageResult:
    """Remove what a ``CleanupPlan`` names: ``App`` folders, receipts, work entries and (with ``--bundled``) bundled copies.

    Nothing in the ``src`` of a version is deleted.

    Parameters
    ----------
    engine : Engine
        The machine boundary and run settings.
    view : PackageView
        The package.
    plan : CleanupPlan
        What to remove. What the disk shows only now, such as a changed or running ``App``, still keeps it.
    gupkg_found : bool
        Whether a launcher of this root would find a gupkg through ``gupkg-location`` or ``PATH`` (steps 2 and 3 of the
        launcher order); ``False`` keeps every bundled copy (design 21.8).
    copies : mapping of str to Path, optional
        The folder in a source that has the same files, by version. It is read completely before the ``App`` goes.
    raw : callable, optional
        Returns the files in a ``src`` that an ``App`` can be made from again, after comparing each with its download checksum.
    sources : sequence of Path
        The connected sources, in which a version name that a message suggests must be free.
    saved : mapping of str to str, optional
        The saved downloads of a version that can be downloaded again too, by version. They are only named, and not read.
    unasked : str
        The end of the line about an ``App`` that depends on its vendor: which sources are not connected.

    Returns
    -------
    PackageResult
        ``cleaned`` with the lists of what was removed in ``details``, or ``nothing-to-remove``.
    """
    package_path, local = view.path, view.local
    removed: dict[str, list[str]] = {"apps": [], "receipts": [], "work": [], "bundled": []}
    kept, warnings, made_from = list(plan.kept_apps), [], []

    # The other copy of the files is read right before App goes: the archive here, the one in a source, or the file that App is made from.
    for version in (*plan.settle, *plan.drop_apps):
        state, copy = local.version(version), (copies or {}).get(version)
        place, file, packed = "from now on this version depends on the vendor still having it", None, version in plan.settle
        own = Path(plan.saved_as[version]) if version in plan.saved_as else None
        try:
            if own is not None:
                place = f"its files as they were are in {own}. To use them: gupkg switch {command_name(plan.package)} {own.name}"
            elif packed or copy is not None:
                place = f"its files are in {archive_of(state.path) if packed else copy}"
            elif version in plan.only_in_source:
                raise PackError("its copy in a source, without which it cannot be had again, is not there any more")
            elif state.manifest.source.on_drive and raw is not None:
                place, file = "", lambda state=state: made_from.append(" and ".join(map(str, raw(state))))
            elif version in (saved or {}):
                place += f", or on {saved[version]}"
            if place.startswith("from now on"):
                place += unasked
            why = drop_app(
                engine, package_path, plan.package, state, local.kept, packed=packed, sources=sources,
                copy=partial(prove_own, engine, own) if own is not None else partial(prove_copy, engine, copy, state) if copy is not None else None,
                raw=file, own=own,
            )
        except (OSError, ValueError, PackError) as error:
            why = str(error)
        if why is not None:
            kept.append((version, why))
            warnings.append(f"{plan.package} {version}: nothing was deleted: {why}")
            emit(Warning(warnings[-1]))
        else:
            removed["apps"].append(version)
            again = f"it can be made again from {made_from[-1]}{from_vendor(state.manifest.source)}" if not place else place
            emit(Step(f"removed the App of {version}: {again}", "remove"))
    for version, why in plan.kept_apps:
        if version in plan.told:
            emit(Step(f"kept the App of {version}: {why}", "info"))

    # Remove the receipts of versions whose App is gone.
    for version in plan.drop_receipts:
        (package_path / DATA_DIR_NAME / "receipts" / f"{version}.toml").unlink(missing_ok=True)
        removed["receipts"].append(version)
        emit(Step(f"removed the receipt of {version}", "remove"))

    # Remove leftover work entries, never the work folder itself nor anything outside it.
    work = package_path / DATA_DIR_NAME / "work"
    for name in plan.drop_work:
        entry = work / name
        if is_inside(entry, work) and canonical_path(entry) != canonical_path(work):
            rest = work_rest(entry)
            remove_work(entry, "close the program that uses it and run `gupkg cleanup` again")
            if os.path.lexists(entry):
                warnings.append(f"{work_rest(entry)} could not be deleted")
                continue
            removed["work"].append(name)
            emit(Step(f"removed {rest}", "remove"))
    for name in plan.kept_work:
        emit(Step(f"kept {work_rest(work / name)}: {WORK_IS_YOUNG}", "info"))

    # Bundled gupkg copies go only when a launcher of this root would find another gupkg, and never from gupkg itself.
    if plan.drop_bundled and plan.package.casefold() == "gupkg":
        emit(Step("kept the bundled gupkg of gupkg itself: it is the populate script's input", "info"))
    elif plan.drop_bundled and not gupkg_found:
        emit(Warning(
            "kept the bundled gupkg copies: no launcher of this root would find another gupkg (no usable gupkg-location in "
            "the root's data folder, and no gupkg on PATH); install gupkg into this root first"
        ))

    # With another gupkg available, the bundled copies named by the plan are removed.
    if gupkg_found and plan.package.casefold() != "gupkg":
        for version in plan.drop_bundled:
            bundled = package_path / version / "gupkg"
            if is_inside(bundled, package_path):
                remove_tree(bundled)
                removed["bundled"].append(version)
                emit(Step(f"removed the bundled gupkg of {version}", "remove"))

    # Report what was removed and what was kept.
    return PackageResult(
        plan.package, "cleanup", True, "cleaned" if any(removed.values()) else "nothing-to-remove", None, None, None, 0, None, None,
        engine.log_path(package_path), tuple(warnings),
        {**removed, "kept": [{"version": version, "why": why} for version, why in kept], "kept_work": list(plan.kept_work),
         **({"bundled_kept": "no launcher of this root would find another gupkg (gupkg-location or PATH)"} if plan.drop_bundled and not gupkg_found else {})},
    )
