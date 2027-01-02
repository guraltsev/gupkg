"""Know where the ``pkg.toml`` of a version came from, whether it was edited here, and take a correction of it (issue 041 section 5).

Usage and API
-------------
``definition_record(by, source, version_dir)`` is the receipt section that is written with a new version. ``definition_state(package_path,
state)`` compares it with the file. ``offered_definition(view, state, scope)`` returns what the origin says today for the same version,
and ``refresh_definition(engine, view, scope, discard_edits=...)`` writes that.

Implementation Approach
-----------------------
A definition has two halves. What concerns the files (``[source]``, ``[[prepare]]``, ``[portable]``, ``pkg.local``) describes how the
present ``App`` was made, so it is never changed in place. The rest (shortcuts, ``PATH``, shims, variables, descriptions) can be corrected
for an installed version: those parts are taken from the recipe, rendered for this version, or from the source's own copy of the version.
The recipe describes the vendor's newest version, so a program that it names must exist in the installed ``App``.
"""

from __future__ import annotations

import shutil
import tomllib
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..catalog.local import manifest_text_hash
from ..core import write_bytes_atomic
from .._version import __version__
from ..model.manifest import Manifest, ManifestKind, TrackResult, manifest_to_toml, parse_manifest, render_pinned, require_gupkg_version
from ..model.scope import Scope
from ..model.state import PackageView, VersionState
from ..model.version import MANIFEST_NAME, TRACKER_DIR_NAME
from ..report.events import Step, emit
from ..selfmgmt.elevation import UntrustedLocationError
from .discard import replaced_folder
from .planner import PlanError
from .receipts import read_receipt, update_receipt

# Who wrote a definition: the recipe of a source, for a version of the vendor, or a source that holds the version itself.
BY_RECIPE, BY_VERSION = "recipe", "version"
# The parts that do not concern the files of ``App``.
CORRECTABLE = ("description", "project_url", "requires", "shortcuts", "envs", "paths", "shims")


def definition_record(by: str, source: str, version_dir: Path) -> dict[str, str]:
    """Return the receipt section that says where the definition of a new version came from.

    Parameters
    ----------
    by : str
        ``BY_RECIPE`` or ``BY_VERSION``.
    source : str
        The name of the source; empty for the package's own recipe.
    version_dir : Path
        The version folder.

    Returns
    -------
    dict
        The origin and the hash of ``pkg.toml`` as it was written.
    """
    return {"by": by, "source": source, "sha256": manifest_text_hash(version_dir / MANIFEST_NAME) or ""}


def definition_state(package_path: Path, state: VersionState) -> dict[str, Any] | None:
    """Return where the definition of a version came from and whether it was edited here.

    Parameters
    ----------
    package_path : Path
        The package root.
    state : VersionState
        The version.

    Returns
    -------
    dict or None
        ``by``, ``source`` and ``edited``; ``None`` when nothing was recorded (an older gupkg, or a definition made here).
    """
    recorded = (read_receipt(package_path, state.name).data or {}).get("definition")
    if not isinstance(recorded, dict) or not recorded.get("sha256"):
        return None
    return {"by": str(recorded.get("by")), "source": str(recorded.get("source") or ""), "edited": recorded["sha256"] != state.pkg_toml_sha256}


def offered_definition(view: PackageView, state: VersionState, scope: Scope) -> Manifest | None:
    """Return the definition of an installed version with the corrections that its origin has today.

    Parameters
    ----------
    view : PackageView
        The package.
    state : VersionState
        The version, whose manifest is valid.
    scope : Scope
        The scope of the run, with its sources.

    Returns
    -------
    Manifest or None
        The corrected definition; ``None`` when the origin says the same, or nothing says which origin that is.

    Raises
    ------
    PlanError
        If the origin cannot be asked, or has a correction that cannot be used for this version; the message says why.
    """
    # Find what the origin says: its own copy of this version, or its recipe (newer there than the copy in the package).
    known = definition_state(view.path, state)
    if known is None:
        return None
    if known["by"] == BY_VERSION:
        folder = next((store for store in scope.stores if scope.source_name(store) == known["source"]), None)
        path = folder / view.name.rsplit("/", 1)[-1] / state.name / MANIFEST_NAME if folder is not None else None
        kind = ManifestKind.VERSION
    else:
        tracker = view.registry.tracker if view.registry is not None and view.registry.registry == known["source"] else None
        path = (tracker.path if tracker is not None else view.path / TRACKER_DIR_NAME) / MANIFEST_NAME
        kind = ManifestKind.TRACKER
    if path is None or not path.is_file():
        raise PlanError(f"the definition came from {known['source'] or 'the recipe of the package'}, which is gone, not connected or no longer has it")
    try:
        # What an elevated run writes into the machine's environment must come from a folder that only administrators can change.
        for item in (path.parent, path):
            scope.require_trusted(item, "the source")
        theirs = parse_manifest(path.read_text(encoding="utf-8-sig"), kind)
        require_gupkg_version(theirs.requires_gupkg, __version__, f"the definition in {path}")
        if kind is ManifestKind.TRACKER:
            theirs = render_pinned(theirs, TrackResult(state.name))
    except (OSError, ValueError, UntrustedLocationError) as error:
        raise PlanError(f"the definition in {path} cannot be used for version {state.name}: {error}") from error

    # Take over what does not concern the files, and require that the programs it names are in this App.
    corrected = replace(state.manifest, **{name: getattr(theirs, name) for name in CORRECTABLE})
    if corrected == state.manifest:
        return None
    for item in (*corrected.shortcuts, *corrected.shims):
        target = str(item.target).replace("\\", "/")
        if not target.casefold().startswith("$app/") or "$" in target[1:] or not state.populated:
            continue
        if ".." in target.split("/"):
            raise PlanError(f"the correction names {item.target}, which is outside App")
        if not (state.path / "App" / target[5:]).exists():
            raise PlanError(f"the correction names {item.target}, which version {state.name} does not have; it is for a newer version")
    return corrected


def refresh_definition(view: PackageView, scope: Scope, *, discard_edits: bool = False) -> bool:
    """Write the correction that the origin of the active version's definition has; the old ``pkg.toml`` is kept.

    Parameters
    ----------
    view : PackageView
        The package, which is installed.
    scope : Scope
        The scope of the run.
    discard_edits : bool
        Replace a definition that was edited here.

    Returns
    -------
    bool
        Whether ``pkg.toml`` was changed.

    Raises
    ------
    PlanError
        If the definition was edited here, nothing says where it came from, or the correction cannot be used.
    """
    state = view.local.version(view.installed.version) if view.installed is not None else None
    if state is None or state.manifest is None:
        raise PlanError(f"{view.name} has no active version with a valid definition")
    known = definition_state(view.path, state)
    if known is None:
        raise PlanError(f"nothing says where the definition of {view.name} {state.name} came from, so there is nothing to refresh it from")
    if known["edited"] and not discard_edits:
        raise PlanError(f"{state.path / MANIFEST_NAME} was edited here; --discard-edits replaces it (the old one is kept)")
    corrected = offered_definition(view, state, scope)
    if corrected is None:
        emit(Step(f"the definition of {view.name} {state.name} is up to date", "ok"))
        return False

    # Keep the old file, write the new one, and note its hash, so that it does not count as an edit.
    kept = replaced_folder(view.path, state.name)
    kept.mkdir(parents=True)
    shutil.copyfile(state.path / MANIFEST_NAME, kept / MANIFEST_NAME)
    write_bytes_atomic(state.path / MANIFEST_NAME, manifest_to_toml(corrected, explicit_modes=True).encode("utf-8"))
    update_receipt(view.path, state.name, {"definition": definition_record(known["by"], known["source"], state.path)})
    emit(Step(f"corrected {state.path / MANIFEST_NAME}; the old one is in {kept}", "add"))
    before = tomllib.loads((kept / MANIFEST_NAME).read_text(encoding="utf-8-sig")).get("source", {})
    if corrected.source.file is not None and "file" not in before and "download_url" in before:
        emit(Step(f'{before["download_url"]} is now written file = "{corrected.source.file}", which gupkg 1.1.29 and older cannot read', "info"))
    return True
