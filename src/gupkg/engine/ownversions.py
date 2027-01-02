"""Find out whether the files that ``App`` has now are packed as a version of the user's own (``VERSION.local.N``) already.

Usage and API
-------------
``find_own(name, state, kept, sources)`` returns the folder of such a version in the root or a source, ``own_name(...)`` the next free name for
a new one, and ``own_words(...)`` what a message says about the one that there is. ``has_same_files(...)`` compares with one folder, and with
``full`` it reads every file.

Implementation Approach
-----------------------
No archive is read: the files of ``App`` are compared with the file list beside the archive, first their names and sizes, then the contents of
those whose time differs. Persisted data and markers are in no archive. Data is saved by whoever deletes an ``App``; a marker counts as saved only
when the recipe of the own version writes what ``App`` has there now.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path

from ..catalog.local import is_reparse_point
from ..model.manifest import parse_manifest
from ..model.state import PackageFiles, VersionState, plain_path
from ..model.version import MANIFEST_NAME, command_name, is_own_version, split_version
from ..payload import has_archive
from .filelog import compare_app, has_shape_of, name_key, same_files, skipped_paths
from .places import log_or_none
from .portable import marker_paths


def find_own(name: str, state: VersionState, kept: PackageFiles, sources: Sequence[Path], *, root: bool = True, full: bool = False) -> Path | None:
    """Return the packed ``VERSION.local.N`` that has the files of a version as they are now.

    Parameters
    ----------
    name : str
        The package.
    state : VersionState
        The version. Without an ``App`` its file list says what it has.
    kept : PackageFiles
        The files of the package.
    sources : sequence of Path
        The connected sources, which are asked after the root.
    root : bool
        Whether a version in the root counts.
    full : bool
        Read every file of ``App`` before a version is returned, because a change can keep the size and the time.

    Returns
    -------
    Path or None
        The version folder. Whether its archive is good was not looked at, nor who can change that folder.
    """
    if name.casefold() == "gupkg":
        return None
    base, found = split_version(state.name)[0].casefold(), []
    for package in (*([state.path.parent] if root else []), *package_folders(sources, name)):
        try:
            folders = [item for item in package.iterdir() if is_own_version(item.name)] if not is_reparse_point(package) else []
        except OSError:
            continue
        numbered = [(int(number), folder) for folder in folders for start, number in [split_version(folder.name)]
                    if start.casefold() == base and number.isdecimal() and folder.name.casefold() != state.name.casefold()]
        found += [folder for _, folder in sorted(numbered) if not is_reparse_point(folder) and has_archive(folder) and has_same_files(folder, state, kept)]

    # Sizes and times can fit two versions with different files. Then only reading App tells which of them it is.
    if full or any(not same_files(log_or_none(folder), log_or_none(found[0])) for folder in found[1:]):
        found = [folder for folder in found if has_same_files(folder, state, kept, full=True)]
    return next(iter(found), None)


def has_same_files(folder: Path, state: VersionState, kept: PackageFiles, *, full: bool = False) -> bool:
    """Return whether an own version has exactly the files of a version as they are now, as its file list and its recipe say.

    Parameters
    ----------
    folder : Path
        The folder of the own version.
    state : VersionState
        The version.
    kept : PackageFiles
        The files of the package.
    full : bool
        Read every file of ``App``, also one with the size and time of the list.

    Returns
    -------
    bool
        ``False`` also when something cannot be read.
    """
    log, app = log_or_none(folder), state.path / "App"
    if log is None:
        return False
    try:
        skip = skipped_paths(state.manifest, kept)
        if not state.populated:
            return same_files(log_or_none(state.path), log, skip)
        return has_shape_of(app, log, skip) and not compare_app(app, log, skip, full=full) and writes_markers(folder, state, kept)
    except (OSError, ValueError):
        return False


def own_name(name: str, state: VersionState, sources: Sequence[Path]) -> str:
    """Return the next ``VERSION.local.N`` for a changed copy of a version that is free in the root and in the connected sources.

    Parameters
    ----------
    name : str
        The package.
    state : VersionState
        The version.
    sources : sequence of Path
        The connected sources.

    Returns
    -------
    str
        For example ``2.0.local.1`` for ``2.0``, and ``2.0.local.2`` when that is there.
    """
    base, local = split_version(state.name)
    number = int(local) + 1 if local.isdecimal() else 1
    while any(os.path.lexists(folder / f"{base}.local.{number}") for folder in (state.path.parent, *package_folders(sources, name))):
        number += 1
    return f"{base}.local.{number}"


def own_words(name: str, state: VersionState, own: Path) -> str:
    """Return what a message says instead of how to pack the files of a version: that they are packed.

    Parameters
    ----------
    name : str
        The package.
    state : VersionState
        The version.
    own : Path
        What ``find_own`` returned.

    Returns
    -------
    str
        The words, without a full stop.
    """
    there = f"the files of today are version {own.name} already ({own})"
    keep = "" if own.parent == state.path.parent else " --keep 0"
    return f"{there}; `gupkg cleanup {command_name(name)}{keep}` deletes this App when {state.name} is not active" if state.populated else there


def writes_markers(folder: Path, state: VersionState, kept: PackageFiles) -> bool:
    """Return whether the recipe of an own version writes every marker that the ``App`` of a version has as it is now.

    Parameters
    ----------
    folder : Path
        The folder of the own version.
    state : VersionState
        The version.
    kept : PackageFiles
        The files of the package.

    Returns
    -------
    bool
        ``True`` also when ``App`` has no markers.

    Raises
    ------
    OSError
        If a file cannot be read.
    ValueError
        If the recipe is not valid.
    """
    recipe = parse_manifest((folder / MANIFEST_NAME).read_text(encoding="utf-8"))
    names = {name_key(path) for path in marker_paths(recipe, kept.persisted(recipe))}
    texts = {name_key(plain_path(marker.path)): (marker.content or "").encode("utf-8") for marker in recipe.portable.markers} if names else {}
    for name in marker_paths(state.manifest, kept.persisted(state.manifest)):
        path, key = state.path / "App" / name, name_key(name)
        if os.path.lexists(path) and (is_reparse_point(path) or not path.is_file() or key not in names or path.read_bytes() != texts[key]):
            return False
    return True


def package_folders(sources: Sequence[Path], name: str) -> list[Path]:
    """Return the folders that a package has, or would have, in the sources.

    Parameters
    ----------
    sources : sequence of Path
        The folders of the sources.
    name : str
        The package; of one in grouping folders only its own folder name counts.

    Returns
    -------
    list of Path
        One for each source.
    """
    return [source / name.rsplit("/", 1)[-1] for source in sources]
