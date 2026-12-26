"""Read the stores of a root: the folders that keep packed versions (``gupkg pkg pack``), in the order of ``store.paths``.

A store holds ``<name>\\<version>\\pkg.toml`` beside the archive that the definition names. It is a source of versions like a
registry, but one the user owns: ``install`` and ``update`` choose from it, and an ``App`` is unpacked from its archives.

Usage and API
-------------
``connect_stores(scope)`` returns the scope with the folders that cannot be reached set apart; call it once per run.
``read_stores(scope, package, system)`` returns the usable versions of one package and the reasons why others are not.
``stored_archives(scope, archive, version)`` finds the files that may be the archive of a version.

Implementation Approach
-----------------------
A drive that is not connected may take seconds to say so, and a run may act on many packages, so the folders are probed once.
A version counts when its definition is valid for this run (its mode, this gupkg), names an archive, and one of the stores has
it. The first store that offers a version wins; an unusable copy does not hide a good one in a later store. An elevated run takes a definition
only from a folder that standard users cannot change, because it decides what is installed and which scripts run.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path

from .._version import __version__
from ..model.manifest import NeedsNewerGupkg, parse_manifest, require_gupkg_version
from ..model.scope import ModeRefused, Scope, check_supported
from ..model.state import VersionState
from ..model.version import MANIFEST_NAME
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


def read_stores(scope: Scope, package: str, system: System) -> StoreReading:
    """Return the usable versions of *package* in the stores of *scope*.

    Parameters
    ----------
    scope : Scope
        The scope of the run, with its stores in order.
    package : str
        The package name; for a package in grouping folders only its own folder name counts.
    system : System
        The machine boundary.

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
            problems.append(f"the store {store} cannot be read: {error}")
            continue
        if name is None:
            continue
        folder = store / name
        if is_reparse_point(folder):
            problems.append(f"{folder} is a link and is not followed; name the folder it leads to in store.paths")
            continue
        scan = scan_package(folder, system)
        if scan.current.status == "dangling":
            problems.append(scan.current.problem or f"{folder} cannot be read")

        # Judge every version folder; the first usable one of a name is kept.
        for state in scan.versions:
            if state.name.casefold() in found:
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


# --- supporting helpers ---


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
    archive = state.manifest.source.store_archive
    if archive is None:
        return "it names no archive of a store; make it with `gupkg pkg pack`"
    if not any((store / archive).is_file() for store in scope.stores):
        return f"no connected store has its archive {archive}"
    return None
