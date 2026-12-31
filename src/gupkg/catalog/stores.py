"""Read the folder sources of a root, here called stores: folders that keep packed versions, in their configured order.

A store has the layout of a root: ``<name>\\<version>\\`` with ``pkg.toml``, ``App.files`` and ``src\\App.7z``. One made by gupkg 1.1.21 has the
archive one level up, and the definition names it (``store:``). A store is a source of versions that the user owns: ``install`` and
``update`` choose from it, and an ``App`` is unpacked from its archives. A version without files counts only when ``src`` or a
source has the file that it is built from.

Usage and API
-------------
``connect_stores(scope)`` returns the scope with the folders that cannot be reached set apart; call it once per run.
``read_stores(scope, package, system)`` returns the usable versions of one package and the reasons why others are not.
``stored_archives(scope, archive, version)`` finds the files that may be the archive of a version. ``payload_files(...)`` finds the file that a
``$Src/`` or ``source:`` address names, and ``payload_places(...)`` says where it would be. ``write_index(scope)`` notes what the
stores hold, and ``read_index(scope)`` returns the notes, also for a store that is not connected.

Implementation Approach
-----------------------
A drive that is not connected may take seconds to say so, and a run may act on many packages, so the folders are probed once.
A version counts when its definition is valid for this run (its mode, this gupkg), names an archive or another file, and it is
there. The first store that offers a version wins; an unusable copy does not hide a good one in a later store. An elevated run takes a definition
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
from ..model.version import ARCHIVE_NAME, MANIFEST_NAME, SRC_NAME, is_version_name
from ..payload import archive_of, has_archive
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
        if scan.current.status == "dangling":
            problems.append(scan.current.problem or f"{folder} cannot be read")

        # Judge every version folder; the first usable one of a name is kept.
        for state in scan.versions:
            if state.name.casefold() in found or state.path in without:
                continue
            reason = _unusable(scope, state)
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


def payload_files(scope: Scope, source: Source, name: str, version: str, version_dir: Path) -> list[Path]:
    """Return the files that a ``$Src/`` or ``source:`` address may mean, nearest first.

    Parameters
    ----------
    scope : Scope
        The scope of the run, after ``connect_stores``.
    source : Source
        The ``[source]`` of the version, whose ``payload`` is not ``None``.
    name, version : str
        The package and the version.
    version_dir : Path
        The version folder, which is asked first for ``$Src/``.

    Returns
    -------
    list of Path
        The files that exist. An installer that lacks a data file is left out, because another folder may have all of them.
    """
    beside = source.installer.files if source.installer is not None else {}
    return [file for file in payload_places(scope, source, name, version, version_dir)
            if file.is_file() and all((file.parent / item).is_file() for item in beside)]


def payload_places(scope: Scope, source: Source, name: str, version: str, version_dir: Path) -> list[Path]:
    """Return where the file of a ``$Src/`` or ``source:`` address can be, nearest first, whether it is there or not.

    Parameters
    ----------
    scope, source, name, version, version_dir
        As for ``payload_files``.

    Returns
    -------
    list of Path
        The paths, without those behind a ``src`` that is a link.
    """
    place, path = source.payload
    if place is None:
        short = name.rsplit("/", 1)[-1]
        folders = [folder / SRC_NAME for folder in (version_dir, *(store / short / version for store in scope.stores))
                   if not is_reparse_point(folder / SRC_NAME)]
    else:
        # A run with --from looks for versions in one source only, but an address may name any of them.
        folders = [store for store, known in scope.store_names if known.casefold() == place.casefold()]
    return [folder / path for folder in dict.fromkeys(folders)]


def write_index(scope: Scope) -> dict[str, dict[str, list[str]]]:
    """Note which packed versions the connected stores hold, so that they can be shown while a drive is unplugged.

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
                versions = [item.name for item in sorted(folder.iterdir()) if is_version_name(item.name) and (item / MANIFEST_NAME).is_file()
                            and (has_archive(item) or (item / SRC_NAME).is_dir() or any(folder.glob(f"{folder.name}-{item.name}.*")))]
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
    scope.require_trusted(folder, "the store")
    scope.require_trusted(folder / MANIFEST_NAME, "the store")


def _unusable(scope: Scope, state: VersionState) -> str | None:
    """Return why this run cannot install the version folder *state* of a store, or ``None`` when it can."""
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
    # An archive beside pkg.toml is the version's own, also when the definition names one in a store of gupkg 1.1.21.
    archive = state.manifest.source.store_archive
    if archive is None or state.packed:
        if not state.packed and state.manifest.source.payload is not None:
            found = payload_files(scope, state.manifest.source, state.path.parent.name, state.name, state.path)
            return None if found else f"{state.manifest.source.download_url}, or a data file beside it, is not there"
        if not state.packed:
            return f"it has no {ARCHIVE_NAME}; make it with `gupkg pkg pack NAME -o SOURCE`"
        try:
            for path in (archive_of(state.path).parent, archive_of(state.path)):
                scope.require_trusted(path, "the store")
        except UntrustedLocationError as error:
            return str(error)
        return None
    if not any((store / archive).is_file() for store in scope.stores):
        return f"no connected source has its archive {archive}"
    return None
