"""Turn a ``PackageView`` into the plain data that ``list``, ``info`` and ``--json`` show.

The data is the public machine shape of a package (decision D44, ``"api": 3``): the manager and other tools consume
the same keys that the human output prints. Details add what only the disk knows: the versions in the package root
with their problems and labels, the tracker, the link, the last look of ``update`` and how the active version was
verified. A stored ``verified`` is reported as the install's own report (``self_reported``) in user
mode, because a user-mode receipt can be edited by the user.

Usage and API
-------------
``list_row(view)`` and ``info_row(view)`` return the typed rows of ``gupkg.report.documents``; ``package_data(view, details=False)`` returns one
package as plain data and ``info_data(view)`` is ``package_data`` with every detail. ``list_document(catalog, scope, chosen)``,
``info_document(catalog, scope, targets)`` and ``registry_status(scope)`` return the typed documents that ``gupkg list``, ``info`` and
``registry status`` write with ``--json``; the CLI and the UI programs (which run in-process) both call them. They only inspect state and never change it.

Implementation Approach
-----------------------
The summary comes from the view alone (no disk access), and each detail loads one small file through the same readers
the engine uses (receipts, the last track state), so what ``info`` shows is what ``verify`` and ``update`` act on. The documents are built
from the dataclasses that the reader (``gupkg.report.documents``) returns, so writer and reader cannot drift.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .catalog.catalog import Catalog, ListFilter
from .catalog.registry import cache_state, load_registry, registry_cache_dir
from .catalog.stores import read_index
from .engine.definitions import definition_state
from .engine.errors import describe
from .engine.health import install_notes
from .engine.receipts import list_receipts
from .engine.stateio import read_track_state
from .model.manifest import INSTALLER_LABEL
from .model.plan import EXIT_OK
from .model.scope import Scope
from .model.state import PackageView, known_candidates
from .report.documents import (
    InfoDocument, InfoRow, LinkRow, ListDocument, ListRow, NoteRow, RegistryRow, RegistryStatusDocument, TrackerRow, VersionRow,
)
from .report.logfile import list_run_logs


def list_row(view: PackageView) -> ListRow:
    """Return the typed row of one package: name, status, active and newest known version.

    Parameters
    ----------
    view : PackageView
        The package as the catalog describes it; nothing is checked over the network.

    Returns
    -------
    ListRow
        The summary row that ``gupkg list`` shows.
    """
    # Build the row from the view alone, without touching the disk.
    candidates = known_candidates(view)
    return ListRow(
        view.name, view.status, view.installed.version if view.installed is not None else None, candidates[0].version if candidates else None,
        str(view.path) if view.path is not None else None, view.following, tuple(view.warnings), view.restriction, view.restriction_reason,
        tuple(view.broken_reasons), view.undecided, view.way_back if view.needs_choice else None,
    )


def info_row(view: PackageView, held: Mapping[str, Mapping[str, Sequence[str]]] | None = None) -> InfoRow:
    """Return the typed details of one package: the row, the versions, tracker, link, last check, receipts and verification notes.

    Parameters
    ----------
    view : PackageView
        The package as the catalog describes it.
    held : mapping, optional
        The packages and versions of each local source (``read_index``).

    Returns
    -------
    InfoRow
        The detail row that ``gupkg info`` shows; it loads small files from the package folder.
    """
    # Summarize the versions, tracker and registry link that the view already holds.
    local = view.local
    versions = tuple(
        VersionRow(
            state.name, state.status, tuple(state.problems),
            None if state.manifest is None else INSTALLER_LABEL if state.manifest.source.runs_installer
            else state.manifest.source.app_kind if state.manifest.source.shipped else None,
        )
        for state in (local.versions if local is not None else ())
    )
    tracker = None if local is None or local.tracker is None else TrackerRow(local.tracker.valid, tuple(local.tracker.problems))
    link = None if view.link is None else LinkRow(view.link.registry, view.link.name, view.link.unlinked)

    # How the active version was verified, and the install's own log.
    notes, receipt = install_notes(view)
    checksum = receipt.get("checksum") if receipt is not None else None
    logs = list_run_logs(view.path) if view.path is not None else []

    # Where pkg.toml of the active version came from, and which local sources have versions of the package.
    active = local.version(view.installed.version) if local is not None and view.installed is not None else None
    folder = view.name.rsplit("/", 1)[-1].casefold()
    sources = {
        source: list(versions) for source, packages in (held or {}).items() for name, versions in packages.items() if name.casefold() == folder
    }
    return InfoRow(
        list_row(view), versions, tuple(item.name for item in (view.registry.versions if view.registry is not None else ())), tracker, link,
        view.note, tuple(view.diverged), tuple(NoteRow(item.kind, item.message) for item in notes),
        dict(checksum) if isinstance(checksum, dict) else None, any(item.kind == "self-reported" for item in notes),
        str(logs[0]) if logs else None, tuple(list_receipts(view.path)) if view.path is not None else (),
        read_track_state(view.path) if view.path is not None else None,
        definition_state(view.path, active) if active is not None else None, sources,
    )


def package_data(view: PackageView, *, details: bool = False) -> dict[str, Any]:
    """Return the data of one package: name, status, active and newest known version, with details when asked.

    Parameters
    ----------
    view : PackageView
        The package as the catalog describes it.
    details : bool, default=False
        Add the versions, tracker, link, last check, receipts and verification notes (reads small files).

    Returns
    -------
    dict
        JSON-ready data (``ListRow.to_data`` or ``InfoRow.to_data``); ``version`` is the active version, ``newest_known`` the newest version
        an update would activate.
    """
    return info_row(view).to_data() if details else list_row(view).to_data()


def info_data(view: PackageView) -> dict[str, Any]:
    """Return the full data of one package, as ``gupkg info`` shows it.

    Parameters
    ----------
    view : PackageView
        The package as the catalog describes it.

    Returns
    -------
    dict
        JSON-ready data with every detail (see ``package_data``).
    """
    return package_data(view, details=True)


# ---------------------------------------------------------------------------
# The reads of list, info and registry status (the CLI and the UI programs call these)
# ---------------------------------------------------------------------------


def list_views(catalog: Catalog, chosen: str | None = None) -> tuple[list[PackageView], tuple[str, ...]]:
    """Return the views ``gupkg list`` shows for the filter word *chosen*, and the listing's warnings.

    Parameters
    ----------
    catalog : Catalog
        The catalog of the run's scope.
    chosen : str, optional
        ``installed``, ``available``, ``outdated``, ``broken``, ``local`` or ``None`` for the default listing.

    Returns
    -------
    tuple
        The matching package views and the listing's warnings.
    """
    # Translate the filter word into a catalog filter; ``installed`` is applied afterwards.
    filters = ListFilter(
        statuses=frozenset({chosen}) if chosen in ("outdated", "broken", "local", "available") else None,
        include_available=chosen == "available",
    )
    listing = catalog.list(filters)
    # An empty list of what the sources offer would read as if they offered nothing.
    unpulled = [
        f"source {item.name} was not pulled yet, so its packages are not listed; run `gupkg source pull`"
        for item in (catalog.scope.settings.registries if chosen == "available" else ())
        if cache_state(registry_cache_dir(catalog.scope.root, item.name), catalog.scope).revision is None
    ]
    return [view for view in listing.views if chosen != "installed" or view.installed is not None], (*listing.warnings, *unpulled)


def list_document(catalog: Catalog, scope: Scope, chosen: str | None = None) -> ListDocument:
    """Return the typed ``list`` document of the run's scope, as ``gupkg list --json`` writes it.

    Parameters
    ----------
    catalog : Catalog
        The catalog of the run's scope.
    scope : Scope
        The scope of the run.
    chosen : str, optional
        The filter word (see ``list_views``).

    Returns
    -------
    ListDocument
        The mode, root, rows and warnings of the listing.
    """
    views, warnings = list_views(catalog, chosen)
    return ListDocument(str(scope.mode), str(scope.root), tuple(list_row(view) for view in views), warnings)


def info_document(catalog: Catalog, scope: Scope, targets: Sequence[str]) -> InfoDocument:
    """Return the typed ``info`` document for *targets*, as ``gupkg info --json`` writes it.

    Parameters
    ----------
    catalog : Catalog
        The catalog of the run's scope.
    scope : Scope
        The scope of the run.
    targets : Sequence[str]
        Package selectors to describe.

    Returns
    -------
    InfoDocument
        The packages found and one error entry per target that could not be described, with the worst exit code.
    """
    # Describe each target independently so that one unknown target does not hide the others.
    held = read_index(scope)
    rows: list[InfoRow] = []
    errors: list[dict[str, Any]] = []
    code = EXIT_OK
    for target in targets:
        try:
            rows.append(info_row(catalog.resolve(target).view, held))
        except Exception as error:  # noqa: BLE001 - one unknown target must not hide the others
            exit_code, data = describe(error)
            code = max(code, exit_code)
            errors.append({"target": target, **data})
    return InfoDocument(str(scope.mode), str(scope.root), tuple(rows), tuple(errors), code == EXIT_OK, code)


def registry_status(scope: Scope) -> RegistryStatusDocument:
    """Return the typed state of every registry configured for the run's scope, as ``gupkg registry status --json`` writes it.

    Parameters
    ----------
    scope : Scope
        The scope of the run.

    Returns
    -------
    RegistryStatusDocument
        One row per configured registry: its cache state, revision and problems.
    """
    # Read each registry's cache state and loaded snapshot.
    rows = []
    for registry in scope.settings.registries:
        cache = registry_cache_dir(scope.root, registry.name)
        state = cache_state(cache, scope)
        snapshot = load_registry(registry.name, cache, scope)
        rows.append(RegistryRow(
            registry.name, registry.source, state.revision, state.synchronized_at, state.last_failure, str(cache), len(snapshot.entries), tuple(snapshot.problems),
        ))
    return RegistryStatusDocument(str(scope.mode), tuple(rows))
