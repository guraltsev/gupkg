"""Read the local sources of a root, here called stores: folders that keep packed versions, in their configured order.

A store has the layout of a root: ``<name>\\<version>\\`` with ``pkg.toml``, ``App.files`` and ``src\\App.7z``. One made by gupkg 1.1.21 has the
archive one level up, and the definition names it (``store:``). A store is a source of versions that the user owns: ``install`` and
``update`` choose from it. A version counts when its ``App`` can be made: from a ``src``, or from the address or the script of its recipe.

Usage and API
-------------
``connect_stores(scope)`` returns the scope with the folders that cannot be reached set apart; call it once per run.
``read_stores(scope, package, system)`` returns the usable versions of one package and the reasons why others are not.
``stored_archives(scope, archive, version)`` finds the files that may be the archive of a version, and ``payload_files(...)`` the file that a
``source:`` address names. ``write_index(scope)`` notes what the stores hold, and ``read_index(scope)`` returns the notes, also for
a store that is not connected. Where the files of a chosen version come from is decided by ``gupkg.engine.places``.

Implementation Approach
-----------------------
A drive that is not connected may take seconds to say so, and a run may act on many packages, so the folders are probed once.
A version counts when its definition is valid for this run (its mode, this gupkg) and a file that only a drive can have is
there; whether it is the right file is seen when it is used. The first store that offers a version wins; an unusable copy does not hide a good one in a later store. An elevated run takes a definition
only from a folder that standard users cannot change, because it decides what is installed and which scripts run.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Collection
from dataclasses import dataclass, replace
from pathlib import Path

from .._version import __version__
from ..core import write_text_atomic
from ..model.manifest import NeedsNewerGupkg, Source, parse_manifest, require_gupkg_version
from ..model.scope import ModeRefused, Scope, check_supported
from ..model.state import VersionState
from ..model.version import ARCHIVE_NAME, LOG_NAME, MANIFEST_NAME, SRC_NAME, is_version_name
from ..payload import archive_of, extra_files, files_in, raw_files
from ..selfmgmt.elevation import UntrustedLocationError
from ..system.port import System
from .local import is_reparse_point, scan_package


@dataclass(frozen=True)
class StoreReading:
    """What the stores hold of one package.

    Attributes
    ----------
    versions : tuple of VersionState
        The usable versions, each from the first store that offers it.
    problems : tuple of str
        Why other version folders were left out.
    """

    versions: tuple[VersionState, ...] = ()
    problems: tuple[str, ...] = ()


def connect_stores(scope: Scope) -> Scope:
    """Return *scope* with the stores that cannot be reached now moved to ``offline_stores``.

    Parameters
    ----------
    scope : Scope
        The scope of the run.

    Returns
    -------
    Scope
        The same scope; the order of the stores is kept.
    """
    # Probe each folder once: an offline network drive answers slowly.
    known = (*scope.stores, *scope.offline_stores)
    connected = {store for store in known if store.is_dir()}
    return replace(
        scope, stores=tuple(store for store in known if store in connected),
        offline_stores=tuple(store for store in known if store not in connected),
    )


def read_stores(scope: Scope, package: str, system: System, without: Collection[Path] = ()) -> StoreReading:
    """Return the usable versions of *package* in the stores of *scope*.

    Parameters
    ----------
    scope : Scope
        The scope of the run, with its stores in order.
    package : str
        The package name; for a package in grouping folders only its own folder name counts.
    system : System
        The machine boundary.
    without : collection of Path
        Version folders that turned out to be unusable; the next store that has the version is asked.

    Returns
    -------
    StoreReading
        The versions and the problems of the folders that were left out.
    """
    found: dict[str, VersionState] = {}
    problems: list[str] = []
    for store in scope.stores:
        # Find the package's folder by its real spelling, which becomes the name of a new package.
        try:
            name = next((item for item in os.listdir(store) if item.casefold() == package.rsplit("/", 1)[-1].casefold()), None)
        except OSError as error:
            problems.append(f"the source {scope.source_name(store)} ({store}) cannot be read: {error}")
            continue
        if name is None:
            continue
        folder = store / name
        if is_reparse_point(folder):
            problems.append(f"{folder} is a link and is not followed; name the folder it leads to as the source")
            continue
        scan = scan_package(folder, system)
        if scan.current.status in ("dangling", "unreadable"):
            problems.append(scan.current.problem or f"{folder} cannot be read")

        # Judge every version folder; the first usable one of a name is kept.
        for state in scan.versions:
            if state.name.casefold() in found or state.path in without:
                continue
            reason = _unusable(scope, state, scope.root / package / state.name)
            if reason is None:
                found[state.name.casefold()] = state
            else:
                problems.append(f"{state.path} is left out: {reason}")
    return StoreReading(tuple(found.values()), tuple(problems))


def stored_archives(scope: Scope, archive: str, version: str) -> list[tuple[Path, str | None]]:
    """Return the files that may be the archive of a version, in store order, each with the hash its own store vouches for.

    Two stores may hold the same version packed at different times, so each archive has another hash. The definition beside an
    archive names the right one.

    Parameters
    ----------
    scope : Scope
        The scope of the run, with its stores in order.
    archive : str
        The path of the archive below a store.
    version : str
        The version it holds.

    Returns
    -------
    list of (Path, str or None)
        The files that exist; the hash is ``None`` when the store has no trusted definition of that version for that archive.
    """
    found: list[tuple[Path, str | None]] = []
    for store in scope.stores:
        path = store / archive
        if not path.is_file():
            continue
        folder = path.parent / version
        try:
            _require_trusted(scope, folder)
            source = parse_manifest((folder / MANIFEST_NAME).read_text(encoding="utf-8-sig")).source
            found.append((path, source.sha256 if source.store_archive == archive else None))
        except (OSError, ValueError):
            found.append((path, None))
    return found


def payload_files(scope: Scope, source: Source) -> list[Path]:
    """Return the files that a ``source:`` address may mean, in the order of the sources.

    Parameters
    ----------
    scope : Scope
        The scope of the run, after ``connect_stores``.
    source : Source
        The ``[source]`` of the version, whose ``payload`` is not ``None``.

    Returns
    -------
    list of Path
        The files that exist. An installer that lacks a data file is left out.
    """
    # A run with --from looks for versions in one source only, but an address may name any of them.
    place, path = source.payload
    beside = source.installer.files if source.installer is not None else {}
    found = [store / path for store, known in scope.store_names if known.casefold() == place.casefold()]
    return [file for file in found if file.is_file() and all((file.parent / item).is_file() for item in beside)]


def write_index(scope: Scope) -> dict[str, dict[str, list[str]]]:
    """Note which versions the connected stores hold, so that they can be shown while a drive is unplugged.

    Only names are looked at, no definition is read: the notes are for showing, never for choosing.

    Parameters
    ----------
    scope : Scope
        The scope of the run, after ``connect_stores``.

    Returns
    -------
    dict
        For each store that was read, by its name, the versions of each package.

    Raises
    ------
    OSError
        If the notes cannot be written.
    """
    written = {}
    for store in scope.stores:
        packages: dict[str, list[str]] = {}
        try:
            for folder in sorted(store.iterdir()):
                if folder.name.startswith((".", "_")) or is_reparse_point(folder) or not folder.is_dir():
                    continue
                versions = [item.name for item in sorted(folder.iterdir()) if is_version_name(item.name) and (item / MANIFEST_NAME).is_file()]
                if versions:
                    packages[folder.name] = versions
        except OSError:
            continue  # a store that fails while it is read keeps its last notes
        name = scope.source_name(store)
        written[name] = packages
        write_text_atomic(_index_file(scope, store), json.dumps({"folder": str(store), "packages": packages}, indent=1) + "\n")
    return written


def read_index(scope: Scope) -> dict[str, dict[str, list[str]]]:
    """Return the notes of ``write_index`` for every configured store, connected or not.

    Parameters
    ----------
    scope : Scope
        The scope of the run.

    Returns
    -------
    dict
        By the name of the store, the versions of each package. Notes of another folder, or that cannot be read, are left out.
    """
    found = {}
    for store in (*scope.stores, *scope.offline_stores):
        try:
            data = json.loads(_index_file(scope, store).read_text(encoding="utf-8"))
            if data["folder"] == str(store):
                found[scope.source_name(store)] = {str(name): [str(item) for item in items] for name, items in data["packages"].items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return found


# --- supporting helpers ---


def _index_file(scope: Scope, store: Path) -> Path:
    """Return the file with the notes about *store*, named by the source."""
    return scope.data_dir / "sources" / f"{re.sub(r'[^A-Za-z0-9._-]+', '-', scope.source_name(store))}.json"


def _require_trusted(scope: Scope, folder: Path) -> None:
    """Refuse, in an elevated run, a version folder or a ``pkg.toml`` that standard users can change."""
    scope.require_trusted(folder, "the source")
    scope.require_trusted(folder / MANIFEST_NAME, "the source")


def _unusable(scope: Scope, state: VersionState, here: Path) -> str | None:
    """Return why this run cannot install the version folder *state* of a store, or ``None``; *here* is the folder of that version in the root."""
    try:
        _require_trusted(scope, state.path)
    except UntrustedLocationError as error:
        return str(error)
    if not state.valid or state.manifest is None:
        return "; ".join(state.problems)

    # A version for another mode or a newer gupkg must not hide one that works here.
    try:
        check_supported(scope, state.manifest.modes, command="install", name=state.path.parent.name)
        require_gupkg_version(state.manifest.requires_gupkg, __version__, state.name)
    except (ModeRefused, NeedsNewerGupkg) as error:
        return str(error)
    # An archive in its src is the version's own, also when the definition names one in a store of gupkg 1.1.21.
    source, reason = state.manifest.source, f"it has no {ARCHIVE_NAME}; make it with `gupkg pkg pack NAME -o SOURCE`"
    if state.packed:
        reason = f"there is no {LOG_NAME} beside its {MANIFEST_NAME}, so nothing says what its {ARCHIVE_NAME} should hold"
        if (state.path / LOG_NAME).is_file():
            try:
                for path in (archive_of(state.path).parent, archive_of(state.path)):
                    scope.require_trusted(path, "the source")
                return None
            except UntrustedLocationError as error:
                reason = str(error)

    # A file of the vendor may be in any source, or in the src of this version in the root. An address on the web is tried when the version is taken.
    if source.store_archive is not None:
        return None if any((store / source.store_archive).is_file() for store in scope.stores) else f"no connected source has its archive {source.store_archive}"
    if source.payload is not None:
        return None if payload_files(scope, source) else f"{source.download_url}, or a data file beside it, is not there"
    if not source.recoverable:
        return reason
    problems = []
    for raw in (*raw_files(source), *extra_files(source)):
        folders = (here, *(store / state.path.parent.name / state.name for store in scope.stores)) if raw.url is None else ()
        found = [item for folder in folders for item in files_in(folder, raw)]
        if raw.url is None and all(item.refused for item in found):
            problems += [item.refused for item in found] or [f"{state.path / SRC_NAME / raw.file} is not there"]
    return "; ".join(problems) or None
