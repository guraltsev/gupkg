"""Keep a portable package's own settings and state outside ``App`` so they survive updates (design 6.3, D7).

A portable application writes its settings inside its folder. Every version has a fresh ``App``, so the
files the package declares in ``[portable] persist`` live in ``<package>\\data`` and are linked into each
version's ``App``: a persisted folder becomes a junction to ``data\\<item>``; a persisted file is copied in
when a version is activated and copied back when it is switched away from. The first population of a
portable package migrates the vendor's default configuration into ``data``. Markers the application needs in
order to enter portable mode are created in a freshly populated ``App`` of a portable package.

Usage and API
-------------
``hand_back(system, app, data_dir, persist)`` copies persisted state out of the outgoing ``App`` into ``data``;
``hand_over(system, app, data_dir, persist)`` links or copies it into the incoming ``App``;
``copy_whole(source, target)`` copies a file or folder so that *target* is complete or absent;
``named_items(persist, *folders)`` replaces patterns such as ``*.dcp`` by the names that match;
``create_markers(app, manifest)`` creates the ``[portable] markers`` of a portable package in a staged ``App``;
``changed_markers(old, new, manifest, persist)`` names what the files there hold that another ``App`` does not have. ``PortableError`` reports a persisted path that would leave ``App`` or ``data``.

Implementation Approach
-----------------------
Every persisted path is confined: it must stay inside ``App`` and inside ``data`` after resolving links, and no
step follows a link out of either folder. State always wins over the vendor's defaults: a persisted item that
exists in ``data`` replaces the one in ``App``. Directories are linked, files are copied, so the application never
holds a link where it expects a file.
"""

from __future__ import annotations

import os
import shutil
import stat
import uuid
from collections.abc import Sequence
from pathlib import Path

from ..catalog.local import canonical_path, is_inside, is_reparse_point
from ..core import write_bytes_atomic
from ..model.manifest import Manifest
from ..model.state import is_pattern, path_matcher, plain_path
from ..services.http import file_digest
from ..services.safepath import remove_tree
from ..system.port import System


class PortableError(ValueError):
    """Report a persisted path or marker that would leave ``App`` or ``data``."""


def hand_back(system: System, app: Path, data_dir: Path, persist: Sequence[str]) -> list[str]:
    """Copy persisted state from the outgoing *app* into *data_dir*, and return what was saved.

    A persisted file is copied (replacing the saved one). A persisted folder that is a real folder (the application
    replaced the junction) is copied into ``data`` when ``data`` has none, and otherwise merged: a file is copied when
    ``data`` lacks it or the application's is newer, and nothing in ``data`` is deleted. A junction needs nothing: it
    already is the saved state.

    Parameters
    ----------
    system : System
        The system port (unused here; kept for symmetry with ``hand_over``).
    app : Path
        The outgoing ``App`` folder.
    data_dir : Path
        The package ``data`` folder that holds the saved state.
    persist : sequence of str
        The ``[portable] persist`` items, relative to ``App``.

    Returns
    -------
    list of str
        A description of each item that was saved.

    Raises
    ------
    PortableError
        If an item would leave ``App`` or ``data``, or is a file on one side and a folder on the other.
    """
    # Handle each persisted item: skip what is absent or already a junction, otherwise save it.
    saved: list[str] = []
    for item in named_items(persist, app):
        source = _confined(app, item)
        target = _confined(data_dir, item)
        if not os.path.lexists(source) or is_reparse_point(source):
            continue
        # A file is replaced atomically; a new folder is copied whole; an existing folder is merged by age.
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_file():
            if os.path.lexists(target) and (target.is_dir() or is_reparse_point(target)):
                raise PortableError(f"'{item}' is a file in the application but a folder in {data_dir}; nothing was changed")
            _replace_file(target, source.read_bytes())
            saved.append(item)
        # A folder the data folder lacks is copied whole.
        elif source.is_dir() and not target.exists():
            copy_whole(source, target)
            saved.append(item)
        # An existing folder is merged, refusing a type clash first.
        elif source.is_dir():
            if not target.is_dir() or is_reparse_point(target):
                raise PortableError(f"'{item}' is a folder in the application but not a folder in {data_dir}; nothing was changed")
            merged = _merge_newer(source, target)
            if merged:
                saved.append(f"{item} ({merged} newer file{'s' if merged != 1 else ''} merged)")
    return saved


def copy_whole(source: Path, target: Path) -> None:
    """Copy a file or folder to *target*, which does not exist, under another name first: a half copy never has the name of the data.

    Parameters
    ----------
    source : Path
        The file or folder. Links in it are copied as links.
    target : Path
        Its new place.

    Raises
    ------
    OSError
        If something cannot be copied; *target* does not exist then.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    copy = target.with_name(scratch_name(target.name))
    try:
        if source.is_dir():
            shutil.copytree(source, copy, symlinks=True)
        else:
            shutil.copy2(source, copy)
        os.rename(copy, target)
    except BaseException:
        if os.path.lexists(copy):
            remove_tree(copy)
        raise


def hand_over(system: System, app: Path, data_dir: Path, persist: Sequence[str], inner: Sequence[str] = ()) -> list[str]:
    """Make *app* use the saved state in *data_dir*, and return what was linked or copied in.

    The first population migrates the vendor's default: an item that exists in ``app`` and not in ``data`` moves
    into ``data``. An item that exists in both keeps the saved state (the one in ``app`` is replaced). A saved
    folder becomes a junction inside ``app``, a saved file is copied in. A folder of which only parts were persisted until now first gets
    the files of ``app`` that it lacks.

    Parameters
    ----------
    system : System
        The system port used to read, create and remove junctions.
    app : Path
        The incoming ``App`` folder.
    data_dir : Path
        The package ``data`` folder that holds the saved state.
    persist : sequence of str
        The ``[portable] persist`` items, relative to ``App``.
    inner : sequence of str
        Paths that other versions persist, which may lie below an item.

    Returns
    -------
    list of str
        The items that are now linked or copied into ``app``.

    Raises
    ------
    PortableError
        If an item would leave ``App`` or ``data``.
    """
    handled: list[str] = []
    for item in named_items(persist, app, data_dir):
        link = _confined(app, item)
        saved = _confined(data_dir, item)

        # First population: the vendor's default configuration becomes the saved state.
        if os.path.lexists(link) and not is_reparse_point(link) and not os.path.lexists(saved):
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(link), str(saved))
        if not os.path.lexists(saved):
            continue

        # Saved state wins over whatever the new App brought: an already correct junction stays, anything else goes.
        if os.path.lexists(link):
            if is_reparse_point(link):
                if saved.is_dir() and canonical_path(system.read_link(link) or link) == canonical_path(saved):
                    handled.append(item)
                    continue
                system.remove_link(link)
            else:
                if link.is_dir() and saved.is_dir() and _has_only(saved, data_dir, [part for part in inner if part.startswith(item + "/")]):
                    _add_missing(link, saved)
                remove_tree(link)
        # Link a saved folder, or copy a saved file, into the incoming App.
        link.parent.mkdir(parents=True, exist_ok=True)
        if saved.is_dir():
            system.create_junction(link, saved)
        else:
            write_bytes_atomic(link, saved.read_bytes())
        handled.append(item)
    return handled


def named_items(persist: Sequence[str], *folders: Path) -> list[str]:
    """Return *persist* with every pattern replaced by the files and folders in *folders* that it matches.

    Parameters
    ----------
    persist : sequence of str
        The ``[portable] persist`` items; the last part of one may have ``*`` and ``?``.
    *folders : Path
        ``App``, ``data`` or both.

    Returns
    -------
    list of str
        Relative paths, each once. An item that is no pattern stays, whether it exists or not.

    Raises
    ------
    PortableError
        If a pattern would leave a folder.
    """
    found = {item.casefold(): item for item in persist if not is_pattern(item)}
    for item in filter(is_pattern, persist):
        matches, parent = path_matcher([item]), plain_path(item).rpartition("/")[0]
        for base in folders:
            folder = _confined(base, item).parent
            for name in sorted(os.listdir(folder)) if folder.is_dir() else ():
                path = f"{parent}/{name}" if parent else name
                if matches(path):
                    found.setdefault(path.casefold(), path)
    return list(found.values())


def create_markers(app: Path, manifest: Manifest) -> list[str]:
    """Create the ``[portable] markers`` of a portable package in the staged *app*, and return what was created.

    A package that is not portable has none. A marker that already exists is kept.

    Parameters
    ----------
    app : Path
        The staged ``App`` folder.
    manifest : Manifest
        The package manifest whose ``[portable] markers`` are created.

    Returns
    -------
    list of str
        One ``marker <path>`` entry per marker created.

    Raises
    ------
    PortableError
        If a marker path would leave ``App``.
    """
    # Create each missing marker file with its declared content.
    done: list[str] = []
    for marker in manifest.portable.markers if manifest.portable else ():
        path = _confined(app, marker.path)
        if os.path.lexists(path):
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(marker.content or "", encoding="utf-8", newline="")
        done.append(f"marker {marker.path}")
    return done


def marker_paths(manifest: Manifest | None, persist: Sequence[str]) -> list[str]:
    """Return the paths of the ``[portable] markers`` that are no persisted data.

    Parameters
    ----------
    manifest : Manifest or None
        The definition of the version.
    persist : sequence of str
        What the version persists; such a file is in ``data``.

    Returns
    -------
    list of str
        Relative paths with ``/``.
    """
    if manifest is None or manifest.portable is None:
        return []
    is_data = path_matcher(persist)
    return [path for marker in manifest.portable.markers if not is_data(path := plain_path(marker.path))]


def changed_markers(old: Path, new: Path, manifest: Manifest | None, persist: Sequence[str]) -> list[str]:
    """Return the files in the place of a marker of *old* that *new* does not have with the same content.

    No file list and no archive has them, so they would be lost with *old*.

    Parameters
    ----------
    old, new : Path
        An ``App`` and the one that replaces it.
    manifest : Manifest or None
        The definition of the version.
    persist : sequence of str
        What the version persists.

    Returns
    -------
    list of str
        Relative paths with ``/``. A folder in the place of a marker gives the files in it; links hold nothing and are left out.

    Raises
    ------
    OSError
        If a file cannot be read.
    """
    found: list[str] = []
    is_data = path_matcher(persist)
    for item in marker_paths(manifest, persist):
        top = old / item
        if is_reparse_point(top):
            continue
        files = [Path(folder, name) for folder, _, names in os.walk(top) for name in names] if top.is_dir() else [top] if top.exists() else []
        for path in files:
            name = path.relative_to(old).as_posix()
            if is_reparse_point(path) or is_data(name):
                continue
            if not (new / name).is_file() or file_digest(new / name)[0] != file_digest(path)[0]:
                found.append(name)
    return found


def scratch_name(prefix: str) -> str:
    """Return a unique folder name for a staging or backup folder.

    Parameters
    ----------
    prefix : str
        The leading part of the name.

    Returns
    -------
    str
        ``<prefix>-<12 hex digits>``.
    """
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


# --- supporting helpers ---


def _confined(base: Path, relative: str) -> Path:
    """Return ``base\\relative`` after requiring it to stay inside *base* (no ``..``, no drive, no link in between)."""
    parts = [part for part in relative.replace("\\", "/").split("/") if part not in ("", ".")]
    if not parts or any(part == ".." or ":" in part for part in parts):
        raise PortableError(f"'{relative}' must be a relative path inside {base}")
    path = Path(base).joinpath(*parts)
    folder = Path(base)

    # A link above the leaf would let a path leave the folder; the leaf itself may be a link (it is never followed).
    for part in parts[:-1]:
        folder = folder / part
        if is_reparse_point(folder):
            raise PortableError(f"'{relative}' passes through the link {folder}")
    parent = path.parent
    if canonical_path(parent) != canonical_path(base) and not is_inside(parent, base):
        raise PortableError(f"'{relative}' would leave {base}")
    return path


def _replace_file(target: Path, content: bytes) -> None:
    """Write *target* atomically, also over a read-only file."""
    if target.is_file():
        os.chmod(target, stat.S_IWRITE)
    write_bytes_atomic(target, content)


def _has_only(folder: Path, data_dir: Path, parts: Sequence[str]) -> bool:
    """Tell whether every file of *folder* lies below one of *parts*, which are relative to *data_dir*."""
    files = (Path(where, name).relative_to(data_dir).as_posix().casefold() for where, _, names in os.walk(folder) for name in names)
    return bool(parts) and all(any(f"{file}/".startswith(f"{part.casefold()}/") for part in parts) for file in files)


def _add_missing(source: Path, target: Path) -> None:
    """Copy the files of *source* to *target* that are not there."""
    shutil.copytree(source, target, symlinks=True, dirs_exist_ok=True, ignore=lambda folder, names: [
        name for name in names if (target / Path(folder).relative_to(source) / name).is_file()
    ])


def _merge_newer(source: Path, target: Path) -> int:
    """Copy the files of *source* into *target* when they are missing there or newer; return how many were copied.

    Nothing in *target* is deleted or replaced by an older file, so state that only *target* has stays. A link in
    *source* is skipped, and a name that is a folder on one side and a file on the other stops the merge before it writes.
    """
    # Plan every copy first and check every file/folder conflict, so a refusal leaves *target* untouched.
    plan: list[tuple[Path, Path]] = []
    for folder, directories, files in os.walk(source):
        relative = Path(folder).relative_to(source)
        directories[:] = [name for name in directories if not is_reparse_point(Path(folder) / name)]
        # A folder in the application must not collide with a file in the data.
        for name in directories:
            other = target / relative / name
            if os.path.lexists(other) and (not other.is_dir() or is_reparse_point(other)):
                raise PortableError(f"'{relative / name}' is a folder in the application but a file in {target}; nothing was changed")
        # A file is planned when it is missing in the data or newer; links are skipped.
        for name in files:
            origin, other = Path(folder) / name, target / relative / name
            if is_reparse_point(origin):
                continue
            if os.path.lexists(other) and (other.is_dir() or is_reparse_point(other)):
                raise PortableError(f"'{relative / name}' is a file in the application but a folder in {target}; nothing was changed")
            if not os.path.lexists(other) or origin.stat().st_mtime > other.stat().st_mtime:
                plan.append((origin, other))
    # Write the planned copies, keeping the original timestamps so later merges compare correctly.
    for origin, other in plan:
        other.parent.mkdir(parents=True, exist_ok=True)
        _replace_file(other, origin.read_bytes())
        os.utime(other, ns=(origin.stat().st_atime_ns, origin.stat().st_mtime_ns))
    return len(plan)
