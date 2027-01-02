"""Look for a newer version of one package at its vendor, write it and prepare it: the first steps of ``update`` (issue 038 §3.1).

The registry is a book of recipes. The package's tracker (``_check_updates``) is the registry's recipe, copied in and
refreshed while it is unedited, or the package's own copy when it was edited locally or the registry has no entry for it; the
run says which. The tracker asks the vendor for its newest version, which is compared with the local version directories only
(every local directory counts, valid or not, so a new one never overwrites one). A newer one is rendered from the tracker
with ``render_pinned`` (every template expanded, ``[track]`` dropped), written to ``<package>\\<version>\\`` atomically with
the support files but without any update-check code, with launchers of its own and the package's bundled gupkg carried
forward where the root has no gupkg-location (decision D32), and then downloaded, verified and unpacked into its ``App``.
Nothing is activated here: ``current``, shortcuts, shims and the environment are unchanged.

Hashes belong to one version (§3.2): the checksum the tracker discovered for the version, the registry's pin of that same
version and the ``sha256`` of a version directory of that name are its known hashes. They must agree, and the download must
match them (``checksum-changed`` otherwise). A version nothing vouches for is left to the setting ``checksum.missing``. When
the vendor cannot be asked and the registry pins a version newer than the local ones, that version is copied in from the
registry with a warning naming the tracker's error (Q1); otherwise the tracker's error is the package's failure.

A package without a recipe has no vendor to ask: the newest version of the registry entry it follows is taken instead, when it is
newer than every local one. The setting ``checksum.missing`` decides about one without a hash, as for ``install``.

The root's stores (``store.paths``) are asked too, with or without a recipe. Between the vendor, the stores and the registry's
pin the highest version wins. For one and the same version the vendor's recipe is taken, because it may have been corrected since; its
files still come from the store when they are the right ones (``gupkg.engine.places``). A version of a store is copied in like a
registry's pin, without its files. Nothing in a ``src`` ever decides which version is chosen.

When the vendor offers nothing newer and the newest local version has no ``App`` (a failed, refused or skipped download), that
version is prepared instead. A run that would leave the package root
with no version directory is a failure, except under ``--check-only``.

Usage and API
-------------
``look_one(engine, request, resolved, catalog, settings)`` returns a ``PackageResult`` of operation ``update``: status
``update-available`` (``--check-only``: a newer version is offered or already prepared; no version directory was written,
though the recipe may be refreshed from the registry and the look is recorded in ``track.toml``),
``prepared`` (a version newer than the active one is ready to switch to; ``version`` names it) or ``up-to-date``. A refused
download is a failed result whose version directory stays written without ``App`` (decision D46); a download the setting
did not allow is ``skipped``. ``plan_look`` is the same run as a plan (``--plan``).

Implementation Approach
-----------------------
The run writes the package's root (even ``--check-only`` refreshes the recipe and records the look): it has one scope and its
own token (decision D49). The
new version directory is validated like any other version directory before it is moved into place, and an existing
directory is never overwritten. The outcome is also kept in ``.gupkg\\state\\track.toml`` for ``list`` and ``info``.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

from ..catalog.catalog import Catalog, CheckPlan, NotInstalled, NoVersionKnown, TrackerSync
from ..catalog.local import DATA_DIR_NAME, is_reparse_point
from ..launchers import LAUNCHERS, write_launchers
from ..model.checksum import ChecksumError, KnownHash
from ..model.manifest import (
    APP_MISSING_ERROR,
    INSTALLER_LABEL,
    Manifest,
    ManifestError,
    ManifestKind,
    manifest_to_toml,
    parse_manifest,
    render_pinned,
    require_gupkg_version,
)
from ..model.plan import PackageResult
from ..model.scope import Scope
from ..model.settings import Settings
from ..model.state import PackageView, VersionState
from ..model.version import MANIFEST_NAME, TRACKER_DIR_NAME, command_name, compare_versions, is_own_version, is_version_name
from ..pkgcheck import check_directory, defines_track
from ..report.events import Step, Warning, emit, phase
from ..services.artifact import ArchiveNotFound
from ..services.hooks import HookError
from ..services.http import HttpError
from ..services.target import TargetError
from ..services.unpack import UnpackError
from ..services.track import ChecksumDiscoveryError, TrackEnvironment, TrackError, run_tracker
from ..services.workfolder import remove_work
from ..targets import ResolvedTarget
from .appbuild import populate_version, registry_known_hash, registry_published_log, with_known_hash
from .context import Engine, require_trusted_tools, require_work_folder, tracker_tools
from .definitions import BY_RECIPE, BY_VERSION, definition_record, offered_definition
from .downloads import keep_downloads
from .effects import LOCATION_FILE, EffectError, desired_effects, effect_context
from .errors import describe
from .executor import cannot_look_for_gupkg, carry_forward, copy_registry_version, emit_skipped, record_registry_tracker, sync_registry_tracker
from .installer import WrongDataFile
from .packed import unpack_app
from .places import DamagedArchive, find_places, make_app
from .planner import CannotBeMade, NameConflict, PlanError, check_names, name_owners, plan_look
from .portable import scratch_name
from .receipts import update_receipt
from .stateio import write_track_state
from .versionfolder import has_recipe, obstacle, put_version, take_back_version

# What a tracker run can fail with when the vendor cannot be asked; the registry's newer, hashed pin is installed instead (Q1).
# A problem with the vendor's checksum (``ChecksumDiscoveryError``) is not one of them: it is the package's failure, never hidden.
VENDOR_UNREACHABLE = (TrackError, HttpError, HookError)
# What a version of a store can fail with when its App cannot be made: the address is dead, or the file is missing, damaged or forbidden.
# The choice is then made again without it. An installer that ran and failed is not one of them.
UNUSABLE_COPY = (ArchiveNotFound, CannotBeMade, ChecksumError, DamagedArchive, HttpError, UnpackError, WrongDataFile)


def plan_one(engine: Engine, request, resolved: ResolvedTarget, catalog: Catalog):
    """Plan the look for one resolved target without running anything (``update --plan``).

    Parameters
    ----------
    engine : Engine
        The machine and settings (unused by planning, kept for a uniform entrypoint signature).
    request : Request
        The ``update`` request (``check_only``, ``download_only``, ``selector``).
    resolved : ResolvedTarget
        The resolved target and install mode.
    catalog : Catalog
        Used to decide what the tracker needs.

    Returns
    -------
    InstallPlan
        The planned phases and steps of the run.

    Raises
    ------
    NotInstalled
        If the target has no package root.
    """
    view = _local_view(request, resolved)
    checking = _checking(catalog, view, request)
    unfinished = catalog.unfinished_version(view)
    return plan_look(
        request, view, resolved.scope, tracker_action=checking.tracker.action, recipe=_recipe(view, checking, resolved.scope),
        has_tracker=checking.action == "run", unfinished=unfinished.name if unfinished is not None else None,
        problems=(*_invalid_versions(view), *_obstacles(view)),
    )


def look_one(
    engine: Engine, request, resolved: ResolvedTarget, catalog: Catalog, settings: Settings, wanted: str | None = None, *, ask_vendor: bool = True,
    later: list[Callable[[], tuple[dict[str, Any], tuple[str, ...]]]],
) -> PackageResult:
    """Ask the vendor of one package for its newest version, write and prepare it when it is newer; activate nothing.

    Parameters
    ----------
    engine : Engine
        The machine, the clock and the HTTP settings.
    request : Request
        The ``update`` request (``check_only``, ``download_only``, ``skip``).
    resolved : ResolvedTarget
        The resolved target and install mode.
    catalog : Catalog
        Used to compare the tracker's result with the local versions.
    settings : Settings
        The effective settings.
    wanted : str, optional
        The one version that the user named. Only the vendor is asked, and what it offers is taken whether it is newer or not.
    ask_vendor : bool
        ``False`` when this run asked already, and the file that the vendor names could not be downloaded.
    later : list of callable
        Gets a call of ``keep_downloads`` for the caller to make after the new version was activated: a slow or missing drive of a source
        must not stand between the program and its use.

    Returns
    -------
    PackageResult
        ``update-available`` (``--check-only``), ``prepared`` (``version`` is ready to switch to) or ``up-to-date``; a refused
        or skipped download is a failed result with the version directory written. Its details say whether the vendor was asked
        (``vendor``) and where the files came from (``files``).

    Raises
    ------
    NotInstalled
        If the target has no package root (hint: ``install``).
    NoVersionKnown
        If the run would end with no version directory in the package root (never under ``--check-only``).
    TrackError, ChecksumDiscoveryError, HookError, HttpError
        If the tracker fails, the registry pins nothing newer, and no version without ``App`` has its files in a ``src``; nothing was written.
    ChecksumChanged
        If the known hashes of the vendor's version disagree; nothing was written.
    """
    # A package without a local root cannot be written to, so there is nothing to look for.
    context = resolved.scope
    view = _local_view(request, resolved)
    package_path = view.local.path
    checking = _checking(catalog, view, request)
    unfinished = catalog.unfinished_version(view)
    recipe = _recipe(view, checking, context)

    # A package that takes its versions from one source is not up to date because that source cannot be asked.
    problem = catalog.only_source_problem(view)
    if problem is not None:
        raise PlanError(problem)

    # Announce the planned steps, so the run reports the same plan that --plan shows, and say which recipe is used.
    planned = plan_look(request, view, context, tracker_action=checking.tracker.action, recipe=recipe,
                        has_tracker=checking.action == "run", unfinished=unfinished.name if unfinished is not None else None)
    for item in planned.phases[0].steps:
        emit(Step(item.text, item.kind))

    # Track: refresh the recipe from the registry, then ask the vendor. A vendor that cannot be asked falls back to a newer
    # registry pin, if there is one.
    result = tracker_manifest = tracker_dir = comparison = None
    fallback = equal = None
    asks = checking.action == "run" and ask_vendor
    vendor_said = "asked" if checking.action == "run" else "no recipe"
    # The stores need no recipe; what is wrong in them is said, because it may hide the version the user expects.
    stored = catalog.store_update(view) if wanted is None else None
    notes: tuple[str, ...] = (*catalog.store_problems(view), *_invalid_versions(view), *([view.kept.hold_problem] if view.kept.hold_problem else ()))
    for problem in notes:
        emit(Warning(problem))
    with phase("Resolve"):
        if asks and checking.tracker.action in ("copy", "refresh"):
            digest = sync_registry_tracker(engine, view, package_path, checking.tracker)
            if digest is not None:
                record_registry_tracker(view, package_path, digest)
        stale = _stale_recipe(view, checking)
        if stale is not None:
            notes = (*notes, stale)
            emit(Warning(stale))
    if asks:
        with phase("Track"):
            tracker_manifest, tracker_dir = _tracker(view, checking.tracker, package_path, engine.version)
            require_gupkg_version(tracker_manifest.requires_gupkg, engine.version, f"the tracker of {view.name}")
            try:
                result = _run_tracker(engine, context, tracker_manifest, tracker_dir, view.name, package_path)
            except VENDOR_UNREACHABLE as error:
                # The fallback is installed "verified by the registry's hash" (issue 038 §3.1), so a pin without one is not used.
                if wanted is not None:
                    raise
                fallback = catalog.registry_update(view)
                if fallback is not None and not registry_known_hash(view, fallback.name):
                    fallback = None
                # A version that is here without its App needs no vendor either when its files were kept.
                kept = fallback is None and stored is None and unfinished is not None and not request.check_only and _has_files(context, view, catalog, unfinished)
                if fallback is None and stored is None and not kept:
                    raise

                # The higher version wins; the registry vouches for its definition, so it wins between equals.
                if kept:
                    offer = f"version {unfinished.name} has no App here, and its files were kept"
                elif fallback is not None and (stored is None or compare_versions(fallback.name, stored.version) >= 0):
                    offer, stored = f"source {view.registry.registry} has {fallback.name}", None
                else:
                    offer, fallback = f"{_source_of(context, stored)} has {stored.version}", None
                warning = (f"the vendor could not be asked ({describe(error)[1]['message']}); {offer}{'' if kept else ', which is newer than the local versions'}, "
                           "so that version is used")
                notes, vendor_said = (*notes, warning), "unreachable"
                emit(Warning(warning))

            except ChecksumDiscoveryError:
                # The vendor's own problem is never hidden (issue 038), but a store may have what the user wants.
                if stored is not None:
                    emit(Warning(f"{_source_of(context, stored)} has version {stored.version}; `gupkg install {command_name(view.name, stored.version)}` takes it"))
                raise

            # What the tracker waived (an optional checksum source that held nothing) was shown by the tracker; it is returned
            # and kept in the receipt. A newer version is said here, where it was found.
            if result is not None:
                notes = (*notes, *result.notes)
                comparison = catalog.compare(view, result)
                if comparison.newer:
                    emit(Step(f"new version {result.version} at the vendor (newest here: {comparison.newest_known or 'none'})", "add"))
    # Without a vendor to ask, the registry's own versions are the update source, the ones that make ``list`` say outdated. A store
    # that has the same version is preferred, because it has the files.
    elif wanted is None:
        fallback = catalog.registry_update(view)
        if fallback is not None and stored is not None:
            if compare_versions(fallback.name, stored.version) > 0:
                stored = None
            else:
                fallback = None

    vendor = result.version if comparison is not None and comparison.newer else None
    if wanted is not None:
        vendor = result.version if result is not None and result.version.casefold() == wanted.casefold() else None
        if vendor is None:
            return PackageResult(view.name, "install", False, "failed", result.version if result is not None else None, mode=context.mode)

    # The higher version wins. Of equal ones the vendor's recipe may have been corrected; the files of the store are used all the same.
    if stored is not None:
        order = compare_versions(vendor, stored.version) if vendor is not None else -1
        if order >= 0:
            equal, stored = stored if order == 0 else None, None
            if equal is not None:
                emit(Step(f"{_source_of(context, equal)} has version {equal.version} too ({equal.path}); its files are used if they fit the vendor's recipe"))
        else:
            vendor = None
            emit(Step(f"new version {stored.version} in {_source_of(context, stored)} ({stored.path.parent.parent})", "add"))

    # The newest local version still needs its App when nothing newer is on offer: it is finished below.
    download = not request.check_only
    finishing = fallback is None and stored is None and vendor is None and unfinished is not None and download
    if fallback is None and stored is None and vendor is None and not finishing:
        return _nothing_new(engine, request, view, context, catalog, result, comparison, unfinished, recipe, notes, vendor_said)

    offered = fallback.name if fallback is not None else stored.version if stored is not None else vendor if vendor is not None else unfinished.name

    # Nothing may be made in a folder that is not a version: no later run could use it. The next best version is taken instead.
    if not finishing and (problem := obstacle(package_path / offered)):
        refused = PlanError(f"{problem}. Nothing was changed.")
        if wanted is not None or fallback is not None:
            raise refused
        if stored is not None:
            catalog.leave_out(view, offered, problem)
        else:
            notes = (*notes, f"the vendor's version {offered} is left out: {problem}")
            emit(Warning(notes[-1]))
        try:
            again = look_one(engine, request, resolved, catalog, settings, ask_vendor=ask_vendor and stored is not None, later=later)
        except TargetError:
            raise
        except Exception:  # noqa: BLE001 - the first failure is the one to report
            raise refused from None
        if again.status == "up-to-date":
            raise refused
        return replace(again, warnings=tuple(dict.fromkeys((*notes, *again.warnings))))

    # --check-only stops here: report what is on offer, write no version and ask nothing.
    if request.check_only:
        place = ("registry" if fallback is not None else "store" if stored is not None else "vendor" if vendor is not None else "local")
        note = f"{offered} is available; nothing was written (--check-only)"
        emit(Step(f"{view.name}: {note}", "detail"))
        write_track_state(package_path, {"checked": engine.now().isoformat(), "found": offered, "outcome": "update-available"})
        return PackageResult(view.name, "update", True, "update-available", offered, _active(view), context.mode,
                             warnings=notes, details={"found": offered, "source": place, "vendor": vendor_said, "recipe": recipe, "notes": list(notes), "note": note})

    # Write: a version in need of its App is already there; a registry version is copied in as it is; the vendor's version is
    # rendered from the tracker, settled with its other known hashes and validated.
    folder = None
    if finishing:
        source, version, version_dir, pinned = "local", unfinished.name, unfinished.path, unfinished.manifest
        require_gupkg_version(pinned.requires_gupkg, engine.version, f"{view.name} {version}")
        # Nothing is written: the step says so under the skipped Write phase, so it reads as part of the package's work.
        with phase("Write") as skipped:
            emit(Step(f"nothing newer is on offer, and version {version} has no App: downloading it", "add"))
            skipped.skip()
    elif fallback is not None or stored is not None:
        # Both hold a finished version folder, which is copied as it is.
        if fallback is not None:
            source, version, folder, origin = "registry", fallback.name, fallback.path, f"source {view.registry.registry}"
        else:
            source, version, folder, origin = "store", stored.version, stored.path, f"{_source_of(context, stored)} ({stored.path.parent.parent})"
        pinned = parse_manifest((folder / MANIFEST_NAME).read_text(encoding="utf-8-sig"))
        require_gupkg_version(pinned.requires_gupkg, engine.version, f"{view.name} {version}")
        fresh = not has_recipe(package_path / version)
        with phase("Write"):
            emit(Step(f"new version {version} from {origin}", "add"))
            version_dir = copy_registry_version(engine, context, package_path, folder, version, from_store=source == "store")
            if not (context.root / DATA_DIR_NAME / LOCATION_FILE).is_file():
                carry_forward(view, version_dir)
            emit(Step(f"wrote {version_dir}", "add"))
    else:
        source, version = "vendor", vendor

        pinned = with_known_hash(render_pinned(tracker_manifest, result), view.name, version, registry_known_hash(view, version))
        with phase("Write"):
            version_dir = _write_version(engine, context, view, package_path, tracker_dir, pinned, version)
            emit(Step(f"wrote {version_dir}", "add"))
    details: dict[str, Any] = {
        "found": version, "source": source, "vendor": vendor_said, "recipe": recipe, "populated": False, "path": str(version_dir), "notes": list(notes),
    }
    try:
        return _prepare(
            engine, request, view, context, catalog, settings, version, version_dir, pinned, source, result, details, notes,
            folder if source == "store" else None, later,
        )
    except UNUSABLE_COPY as error:
        reason = describe(error)[1]["message"]
        if equal is not None and isinstance(error, HttpError):
            # The source has the same version with a recipe of its own, which its own files fit.
            ask_vendor = False
            notes = (*notes, f"the vendor's file of {version} could not be downloaded ({reason}); the recipe of {_source_of(context, equal)} is used")
            emit(Warning(notes[-1]))
        elif source == "store" and fresh:
            # A version that cannot be made must not stay: without its App it would block the vendor's copy for good.
            catalog.leave_out(view, version, reason)
        else:
            raise
        take_back_version(version_dir)

        # Look again without it. When nothing else is newer, the active version is the next best; only what the vendor offers and does not
        # deliver is still an error. When the next one fails too, the first failure is the answer, unless nothing can be written here.
        try:
            again = look_one(engine, request, resolved, catalog, settings, wanted, ask_vendor=ask_vendor, later=later)
        except TargetError:
            raise
        except Exception:  # noqa: BLE001 - the first failure is the one to report
            raise error from None
        if again.status == "up-to-date" and (source != "store" or _active(view) is None):
            raise
        if not again.ok:
            error.add_note(f"{view.name} {again.version}: {again.error['message']}")
            raise
        return replace(again, warnings=tuple(dict.fromkeys((*notes, *again.warnings))))
    except BaseException:
        # A definition from a source is corrected there, so a copy whose build failed must not stay and hide the corrected one.
        if source == "store" and fresh:
            take_back_version(version_dir)
        raise


def _has_files(context: Scope, view: PackageView, catalog: Catalog, state: VersionState) -> bool:
    """Return whether the ``App`` of a version can be made from files that are in a ``src``, as far as their names and notes tell it."""
    places = find_places(
        context, view.name, state.name, state.manifest.source, folder=state.path, without=catalog.unusable_copies, damaged=catalog.damaged_files,
    )
    if places.first is None or places.first.path is None:
        return False
    return places.first.kind == "archive" or all(places.wanted(file).path is not None for file in places.extra)


def _source_of(context: Scope, candidate) -> str:
    """Return the name of the local source that a packed version is in."""
    return context.source_name(candidate.path.parent.parent)


def _prepare(
    engine: Engine, request, view: PackageView, context: Scope, catalog: Catalog, settings: Settings, version: str,
    version_dir: Path, pinned: Manifest, source: str, result, details: dict[str, Any], notes: tuple[str, ...], stored_in: Path | None,
    later: list[Callable[[], tuple[dict[str, Any], tuple[str, ...]]]],
) -> PackageResult:
    """Make the written version's ``App`` from the first good place and record the outcome; a refused download keeps the directory.

    *stored_in* is the version folder in a store that the definition came from.
    """
    package_path = view.local.path
    error: dict[str, Any] | None = None
    exit_code, status = 0, "prepared"
    populated = None
    download = True

    # The tracker's checksum of this version (when it reported this very version) and the registry's pin of it are its other known
    # hashes. A saved file has to have them too; hashes that disagree are refused below, when the files are made.
    known = registry_known_hash(view, version)
    if result is not None and result.checksum is not None and result.version.casefold() == version.casefold():
        known = [KnownHash(result.checksum.sha256, result.checksum.sha256_from, "the tracker"), *known]
    try:
        effective = with_known_hash(pinned, view.name, version, known)
    except ChecksumError:
        effective = pinned
    allow_installer = bool(settings["hooks.allow_vendor_installers"])
    places = find_places(
        context, view.name, version, effective.source, folder=version_dir, without=catalog.unusable_copies,
        damaged=catalog.damaged_files, allow_installer=allow_installer,
    )
    packed = places.first is not None and places.first.kind == "archive"

    # A vendor installer the settings forbid is never run: the version stays written without its App, and the result says it
    # was skipped (nothing was prepared, so a full update must not go on to switch). One of a store gives way to the next version.
    if pinned.source.runs_installer and not allow_installer and not packed:
        if source == "store":
            raise CannotBeMade(f"{view.name} {version} {INSTALLER_LABEL}, and hooks.allow_vendor_installers is false")
        message = (f"{view.name} {version} {INSTALLER_LABEL}, and hooks.allow_vendor_installers is false: "
                   "the version was written without its App.")
        emit(Warning(message))
        exit_code, status, error = 3, "skipped", {"code": "installer-not-allowed", "message": message}
        download = False

    # A name another installed package already provides is refused before any download starts.
    refusal = _name_conflict(engine, context, catalog, view, package_path, pinned) if download else None
    if refusal is not None and source == "store":
        raise refusal
    if refusal is not None:
        # Like a refused checksum: the version stays written and its App is not downloaded.
        exit_code, error = describe(refusal)
        status = "failed"
        emit(Warning(f"{view.name} {version} was written without its App: {refusal}"))
        download = False

    # Make the new version's App; a refused checksum is the result's error, not raised.
    if download:
        if packed:
            for skipped in ("Fetch", "Verify"):
                emit_skipped(skipped)
        state = VersionState(version, version_dir, True, False, manifest=pinned)

        # A ``store:`` address is looked for first beside the folder that the definition came from.
        sources = replace(context, stores=tuple(dict.fromkeys((stored_in.parent.parent, *context.stores)))) if stored_in is not None else context
        try:
            populated = make_app(
                places,
                unpack=lambda place: unpack_app(engine, package_path, view.name, state, view.local.kept, place),
                build=lambda group: populate_version(
                    engine, sources, package_path, version_dir, pinned, name=view.name, version=version,
                    skip=request.skip, persist=view.local.kept.persisted(pinned),
                    allow_installer=allow_installer, known=known, published=registry_published_log(view, version), places=group,
                    found=places,
                ),
            )
        except ChecksumError as refused:
            if source == "store":
                raise
            # The refusal becomes the result's error; the written version directory stays.
            exit_code, error = describe(refused)
            status = "skipped" if getattr(refused, "skipped", False) else "failed"
            emit(Warning(f"{view.name} {version} was written without its App: {refused}"))
        details["populated"] = populated is not None
        if populated is not None:
            details.update(populated.came_from)
        # An unverified download is named in the result too (the console already showed it), so a script sees it.
        if populated is not None and populated.checksum is not None and populated.checksum.note:
            notes = (*notes, f"{view.name} {version}: {populated.checksum.note}")
            details["notes"] = list(notes)

    # No download was allowed: show the four download phases as skipped.
    else:
        for name in ("Fetch", "Verify", "Unpack", "Prepare"):
            emit_skipped(name)

    # Record what was built (receipt) and the outcome of this look (track state) for the next run and for `list`.
    with phase("Finish"):
        sections: dict[str, Any] = {} if populated is None else dict(populated.sections)
        if populated is not None and populated.checksum is not None:
            sections["checksum"] = populated.checksum.to_data()
        if populated is not None:
            sections.update(populated.built(engine))
            place = {"registry": view.registry.registry if view.registry is not None else "", "store": str(stored_in)}.get(source)
            if place is not None:
                sections["origin"] = {"kind": source, **({"copied_from": place} if place else {})}

            # Who wrote pkg.toml: the store that holds the version, or a recipe (the registry's unless the package keeps its own).
            if source == "store":
                sections["definition"] = definition_record(BY_VERSION, context.source_name(stored_in.parent.parent), version_dir)
            elif source != "local":
                follows = view.registry is not None and view.registry.tracker is not None and catalog.tracker_sync(view).action != "keep"
                sections["definition"] = definition_record(BY_RECIPE, view.registry.registry if follows else "", version_dir)
        # The record lives in the version directory beside App and describes the App only: a version without an App gets none.
        receipt = update_receipt(package_path, version, sections) if populated is not None else None
        if populated is not None:
            later.append(partial(keep_downloads, engine, context, view.name, version, version_dir, pinned, populated))
        write_track_state(package_path, {
            "checked": engine.now().isoformat(), "found": version, "outcome": "new-version", "source": source,
            "populated": populated is not None, **({"refused": error["code"]} if error else {}),
        })
    return PackageResult(
        view.name, "update", error is None, status, version, _active(view), context.mode, exit_code, error,
        str(receipt) if receipt is not None else None, engine.log_path(package_path), notes, details,
    )


def _nothing_new(
    engine: Engine, request, view: PackageView, context: Scope, catalog: Catalog, result, comparison, unfinished, recipe: str,
    notes: tuple[str, ...], vendor_said: str,
) -> PackageResult:
    """Return the result of a look that wrote nothing: a newer version already prepared, or up to date."""
    # Say why nothing was written: what the vendor said, or that there is no recipe to ask it with.
    package_path = view.local.path
    reason = comparison.reason if comparison is not None else recipe
    _refuse_an_empty_root(request, view, reason)
    emit(Step(f"{view.name}: {reason}", "detail"))
    # The note a person reads with the outcome says where the package stands, in their words.
    if comparison is None:
        note = "nothing newer in the sources" if context.stores or _registry_versions(view) else "no update source: only the versions here count"
    elif comparison.newest_known and result.version.casefold() != comparison.newest_known.casefold():
        note = f"the vendor's newest is {result.version} (newest here: {comparison.newest_known})"
        # A vendor that withdrew a release or numbers anew offers a lower number, which update never takes by itself.
        if view.kept.left is None and compare_versions(result.version, comparison.newest_known) < 0:
            note += f"; `gupkg install {command_name(view.name, result.version)}` goes to it anyway"
    else:
        note = f"the vendor's newest is {result.version}"
    # "Up to date" alone would hide that a newer version is here or offered, but not taken.
    active = _active(view)
    if view.kept.left is not None and active is not None and compare_versions(view.kept.left, active) > 0:
        note += f"; you went back from version {view.kept.left}, so update waits for a newer one"

    # The user should not have to guess why a version that they know of is not taken.
    absent = catalog.newer_offline(view)
    if absent is not None:
        note = f"{absent[0]} is in {absent[1]}, which is not connected; {note}"
        emit(Warning(f"{view.name}: {absent[0]} is in {absent[1]}, which is not connected"))

    # A changed copy is taken only by its full number, which the user may not know.
    own = next(iter(catalog.store_candidates(view)), None)
    if own is not None and active is not None and is_own_version(own.version) and compare_versions(own.version, active) > 0:
        emit(Step(f"{_source_of(context, own)} has {own.version}, a changed copy; `gupkg install {command_name(view.name, own.version)}` takes it", "info"))

    # A correction of the installed version's definition is never applied by itself: it is named, with its command.
    current = view.local.version(active) if active is not None else None
    try:
        if current is not None and current.manifest is not None and offered_definition(view, current, context) is not None:
            text = (f"the definition of {active} has a correction; `gupkg install {command_name(view.name)} --refresh-definition` takes it "
                    "(add --discard-edits if you edited pkg.toml)")
            notes = (*notes, text)
            emit(Step(f"{view.name}: {text}", "info"))
    except PlanError:
        pass  # a correction for newer versions only is of no interest here

    # A version that may not be downloaded now still has no App: say how to get it.
    if unfinished is not None:
        # A package that is not installed is downloaded by --download-only (a plain update needs it installed) or by install.
        how = (f"`gupkg update {command_name(view.name)}` without --check-only downloads it" if view.installed is not None
               else f"`gupkg update {command_name(view.name)} --download-only` or `gupkg install {command_name(view.name)}` downloads it")
        missing = f"version {unfinished.name} has no App; {how}"
        notes = (*notes, missing)
        emit(Warning(f"{view.name}: {missing}"))

    # A valid, prepared local version newer than the active one is what the switch activates (one left by --download-only,
    # or added by hand). --check-only also reports a newer version that is written but still has no App.
    ready = _ready_version(view)
    if ready is None and request.check_only and unfinished is not None:
        ready = unfinished.name
    # Nobody was asked for a newer gupkg, so "up to date" would be a guess.
    if comparison is None and ready is None and view.name.casefold() == "gupkg" and not _registry_versions(view):
        raise PlanError(cannot_look_for_gupkg(package_path))
    found = result.version if result is not None else ready
    write_track_state(package_path, {"checked": engine.now().isoformat(), "found": found or "",
                                     "outcome": "update-available" if ready else "no-new-version"})
    details = {"found": found, "reason": reason, "vendor": vendor_said, "recipe": recipe, "notes": list(notes), "note": note}
    if ready is not None:
        status = "update-available" if request.check_only else "prepared"
        details["note"] = f"version {ready} is already here and newer than the active one"
        emit(Step(f"{view.name}: {details['note']}", "detail"))
        return PackageResult(view.name, "update", True, status, ready, _active(view), context.mode, warnings=notes, details=details)
    return PackageResult(view.name, "update", True, "up-to-date", _active(view) or found, _active(view), context.mode,
                         warnings=notes, details=details)


def _ready_version(view: PackageView) -> str | None:
    """Return the newest valid local version with its files that ``update`` may go to; ``None`` without one."""
    active = _active(view)
    if active is None:
        return None
    newest = None
    for item in view.local.valid_versions:
        if not (item.populated or item.packed) or view.local.kept.holds(item.name) or is_own_version(item.name):
            continue
        if compare_versions(item.name, active) > 0 and (newest is None or compare_versions(item.name, newest) > 0):
            newest = item.name
    return newest


def _active(view: PackageView) -> str | None:
    """Return the version ``current`` points to, or ``None`` when the package is not installed."""
    return view.installed.version if view.installed is not None else None


def _invalid_versions(view: PackageView) -> tuple[str, ...]:
    """Return what is wrong with the active version and with every newer one, which ``update`` passes over."""
    found, active = [], _active(view) or view.local.current.version
    for state in view.local.versions:
        problems = [problem for problem in state.problems if problem != APP_MISSING_ERROR]
        if not problems or is_own_version(state.name):
            continue
        if active is not None and state.name.casefold() == active.casefold():
            found.append(f"{state.path / MANIFEST_NAME} of the active version is not valid: {'; '.join(problems)}")
        elif active is None or compare_versions(state.name, active) > 0:
            found.append(f"version {state.name} is passed over: {state.path / MANIFEST_NAME} is not valid: {'; '.join(problems)}")
    return tuple(found)


def _obstacles(view: PackageView) -> tuple[str, ...]:
    """Return the folders in which no newer version can be written, for a plan, which does not know yet what is on offer."""
    active = _active(view)
    try:
        names = [item.name for item in view.local.path.iterdir() if is_version_name(item.name)]
    except OSError:
        return ()
    return tuple(f"version {name} is left out, whoever has it: {problem}" for name in names
                 if (active is None or compare_versions(name, active) > 0) and (problem := obstacle(view.local.path / name)))


def _local_view(request, resolved: ResolvedTarget) -> PackageView:
    """Return the local package the target names; a target without a package root is not installed."""
    view = resolved.resolved.view if resolved.resolved is not None else None
    if view is None or view.local is None:
        name = view.name if view is not None else request.selector
        raise NotInstalled(f"'{name}' is not a local package, so there is nothing to update; use `gupkg install {command_name(name)}`")
    return view


def _checking(catalog: Catalog, view: PackageView, request) -> CheckPlan:
    """Return what the look does with the recipe: the catalog's decision, or a replacement asked for with ``--refresh-recipe``."""
    checking = catalog.check_updates_plan(view)
    registry = view.registry.tracker if view.registry is not None else None
    if getattr(request, "refresh_recipe", False) and checking.tracker.action == "keep" and registry is not None:
        reason = "--refresh-recipe replaces the package's own recipe with that of the source"
        return CheckPlan("run", TrackerSync("refresh", reason, registry, replaces_own=True))
    return checking


def _stale_recipe(view: PackageView, checking: CheckPlan) -> str | None:
    """Return the warning for a kept recipe that differs from a registry recipe newer than the one it was copied from, if any."""
    local = view.local.tracker if view.local is not None else None
    registry = view.registry.tracker if view.registry is not None else None
    if checking.tracker.action != "keep" or local is None or registry is None or local.sha256 == registry.sha256:
        return None
    recorded = view.link.tracker_sha256 if view.link is not None else None
    if recorded is not None and recorded == registry.sha256:
        return None
    # The recipe was edited after a copy of an older registry recipe, or gupkg never recorded where it came from.
    why = "it was edited here" if recorded is not None else "gupkg did not record that it came from the source"
    return (f"the update recipe {local.path} differs from the one of source {view.registry.registry} "
            f"and is kept because {why}; `{_refresh_command(view)}` replaces it (the old one is saved)")


def _refresh_command(view: PackageView) -> str:
    """Return the command that replaces the package's recipe with the registry's."""
    name = f'"{view.name}"' if " " in view.name else view.name
    return f"gupkg update {command_name(name)} --refresh-recipe"


def plan_first_look(request, view: PackageView, context: Scope):
    """Plan the installation of a package that is not here yet: its vendor is asked through the registry's recipe.

    Parameters
    ----------
    request : Request
        The ``install`` request.
    view : PackageView
        The package as the registry describes it.
    context : Scope
        The scope of the run.

    Returns
    -------
    InstallPlan
        The plan of a look that ends with the installation.
    """
    recipe = f"recipe from {view.registry.registry}/{view.registry.name}"
    return replace(plan_look(request, view, context, tracker_action="copy", recipe=recipe, has_tracker=True), operation="install")


def _recipe(view: PackageView, checking: CheckPlan, context: Scope) -> str:
    """Return the words that say which recipe the run uses (issue 038 §3.1 step 1)."""
    if checking.action != "run":
        others = [f"those of source {view.registry.registry}"] if _registry_versions(view) else []
        others += ["the local sources"] if context.stores else []
        return f"no recipe: only {' and '.join(['local versions', *others])} are considered"
    local = f"{view.name}\\{TRACKER_DIR_NAME}"
    if checking.tracker.action == "keep":
        return f"recipe from {local} ({checking.tracker.reason})"
    if view.registry is not None and view.registry.tracker is not None:
        return f"recipe from {view.registry.registry}/{view.registry.name}"
    if view.registry is not None:
        return f"recipe from {local} ({view.registry.registry}/{view.registry.name} has no recipe)"
    return f"recipe from {local} (no source has one for this package)"


def _registry_versions(view: PackageView) -> bool:
    """Return whether the registry entry that the package follows has versions of its own."""
    return view.registry is not None and bool(view.registry.versions)


def _refuse_an_empty_root(request, view: PackageView, reason: str) -> None:
    """Raise ``NoVersionKnown`` when the run would leave the package root without a version directory, unless it only checks."""
    if request.check_only or view.local.versions:
        return
    raise NoVersionKnown(
        view.name,
        f"'{view.name}' has no version directory and none was written: {reason}. "
        f"Try `gupkg update {command_name(view.name)} --check-only` to see what the vendor offers",
    )


def _name_conflict(
    engine: Engine, context: Scope, catalog: Catalog, view: PackageView, package_path: Path, pinned: Manifest
) -> NameConflict | None:
    """Return the refusal when the new version would provide a name that another installed package provides, else ``None``."""
    try:
        desired, _ = desired_effects(pinned, effect_context(context, package_path, engine.effect_env))
        check_names(view.name, desired, name_owners(catalog.installed_effects(), exclude=view.name))
    except NameConflict as conflict:
        return conflict
    except EffectError:
        return None  # a declaration that cannot be expanded is the install's to report
    return None


# ---------------------------------------------------------------------------
# The tracker
# ---------------------------------------------------------------------------


def _tracker(view: PackageView, sync, package_path: Path, gupkg_version: str) -> tuple[Manifest, Path]:
    """Return the manifest and folder of the tracker to run: the local one, or the registry's when none was copied in."""
    local = view.local.tracker if view.local is not None else None
    fresh = sync.action in ("copy", "refresh") and sync.registry_tracker is not None

    # The registry's tracker, already copied into the package.
    if fresh:
        folder = package_path / TRACKER_DIR_NAME
        text = (folder / MANIFEST_NAME).read_text(encoding="utf-8-sig")
        return parse_manifest(text, ManifestKind.TRACKER), folder
    if local is None:
        raise PlanError(f"'{view.name}' has no tracker to run")
    # An invalid recipe names its file and the way out; deleting it is offered only when the registry's recipe would replace it.
    if not local.valid:
        error = ManifestError([
            f"the update recipe {local.path / MANIFEST_NAME} is not valid for gupkg {gupkg_version}:",
            *(f"  {problem}" for problem in local.problems),
        ])
        error.args = ("\n".join(error.problems),)
        replaceable = view.registry is not None and view.registry.tracker is not None and sync.action == "keep"
        # The hint never guesses who wrote the recipe: the replaced one is saved, not deleted.
        check = f'`gupkg pkg check "{local.path}"` lists its problems'
        error.hint = (
            f"fix {local.path / MANIFEST_NAME} ({check}); or replace it with the recipe of source {view.registry.registry}: "
            f"`{_refresh_command(view)}` (the old one is saved in {package_path / DATA_DIR_NAME / 'recipes'})" if replaceable else
            f"fix {local.path / MANIFEST_NAME}; {check}"
        )
        raise error
    return local.manifest, local.path


def _run_tracker(
    engine: Engine, context: Scope, manifest: Manifest, directory: Path, name: str, package_path: Path
):
    """Run the tracker's provider with the root's download cache and a scratch folder in the package's work folder."""
    # An elevated run starts the regex worker with its own interpreter: judge both before anything is launched.
    require_trusted_tools(engine, *tracker_tools())
    client = engine.http_client(context, manifest.source.headers)
    work = require_work_folder(engine, package_path / DATA_DIR_NAME / "work") / scratch_name("track")
    work.mkdir()
    try:
        return run_tracker(manifest, TrackEnvironment(engine.system, context, client, work, directory, name))
    finally:
        remove_work(work)


# ---------------------------------------------------------------------------
# Writing the version directory
# ---------------------------------------------------------------------------


def _write_version(
    engine: Engine, context: Scope, view: PackageView, package_path: Path, tracker_dir: Path, pinned: Manifest, version: str
) -> Path:
    """Write ``<package>\\<version>`` from the tracker: support files without update-check code, the pinned ``pkg.toml``.

    The directory is built in the package's work folder, validated like any version directory, and moved into place
    with one rename; an existing directory is never overwritten.

    Raises
    ------
    ManifestError
        If the rendered version directory is not valid; nothing is written.
    FileExistsError
        If a directory of that name appeared meanwhile.
    """
    destination = package_path / version
    work = require_work_folder(engine, package_path / DATA_DIR_NAME / "work") / scratch_name("version")
    staged = work / version
    try:
        # Stage the support files and the pinned manifest in the work folder, away from the package.
        staged.mkdir(parents=True)
        _copy_support_files(tracker_dir, staged)
        (staged / MANIFEST_NAME).write_text(manifest_to_toml(pinned, explicit_modes=True), encoding="utf-8", newline="\n")

        # Every version directory carries its own launchers, in every root: this gupkg writes them from the one template, so a
        # double-click on the new version's install.cmd installs exactly that version.
        write_launchers(staged)

        # In a root with no gupkg-location (a bundled install) the package's own gupkg is carried forward as well.
        if not (context.root / DATA_DIR_NAME / LOCATION_FILE).is_file():
            carry_forward(view, staged)

        # Validate the staged directory like any version directory, then publish it with one rename.
        report = check_directory(staged, package=package_path.name)
        if not report.ok:
            raise ManifestError([f"the new version directory is not valid: {problem}" for problem in report.errors])
        if has_recipe(destination):
            raise FileExistsError(f"{destination} already exists")
        put_version(staged, destination)
    finally:
        remove_work(work)
    return destination


def _copy_support_files(tracker_dir: Path, staged: Path) -> None:
    """Copy the tracker's support files into *staged*, leaving out ``pkg.toml``, the tracker's launcher and every module that defines ``track``.

    A ``track`` hook is never copied into a version directory (design 9.3); links are refused. The version directory gets
    launchers of its own from ``write_launchers``, never the tracker's ``check-updates.cmd``.
    """
    # Walk the whole tracker folder, refusing links and skipping what must not reach a version directory.
    for current, folders, files in os.walk(tracker_dir):
        here = Path(current)
        relative = here.relative_to(tracker_dir)
        for name in list(folders):
            if is_reparse_point(here / name):
                raise ManifestError([f"{here / name} is a link; links are not copied into a version directory"])
        for name in files:
            source = here / name

            # The tracker's own manifest and launchers are replaced by freshly written ones.
            if relative == Path(".") and (name == MANIFEST_NAME or name in LAUNCHERS):
                continue
            if is_reparse_point(source):
                raise ManifestError([f"{source} is a link; links are not copied into a version directory"])

            # Update-check code stays behind: a module that defines ``track`` is not copied.
            if source.suffix.lower() == ".py" and _defines_track(source):
                continue

            # Copy the file with its metadata, creating the folder it lives in.
            target = staged / relative / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)


def _defines_track(path: Path) -> bool:
    """Return whether the Python file defines ``track``; a file that cannot be read or parsed counts as defining it."""
    try:
        return defines_track(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
        return True
