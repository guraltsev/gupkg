"""Read and write the two small files that hold a user's decisions about a package: what it persists, and what it went back from.

They live in ``<package>\\.gupkg`` rather than in a ``pkg.toml``, because they belong to the package and not to one version, and an
older gupkg, which does not know them, leaves them alone there.

``persist.toml`` lists paths below ``App`` that hold data. Every version uses them beside the ``persist`` of its own ``pkg.toml``.
``hold.toml`` says which versions ``update`` must not go to by itself: ``left`` is the highest version that the user went back from
(and ``back_to`` the one that a new install then takes), and ``superseded`` names versions with a higher number that are older all the same (a vendor that numbers anew, ``2024.1`` then ``5.0``).

Usage and API
-------------
``read_package_files(package_path)`` returns a ``PackageFiles``; ``write_persist(package_path, paths)`` and
``write_hold(package_path, kept)`` replace one file each.

Implementation Approach
-----------------------
Reading never raises. What is wrong with ``persist.toml`` is the ``problem`` of the result, which stops every operation that would lose
data without the file. What is wrong with ``hold.toml`` is the ``hold_problem``, which is only a warning; the file is then not
overwritten, because a newer gupkg may have written it. A file with nothing to say is deleted.
"""

from __future__ import annotations

import tomllib
from collections.abc import Sequence
from pathlib import Path

from ..model.state import PackageFiles
from ..model.version import is_version_name
from ..services.safepath import UnsafePath, check_member_name, is_reparse_point
from ..tomlio import read_toml, write_toml

# The folder of the package that holds gupkg's own files.
_FOLDER = ".gupkg"
# Paths below App that hold data, for every version.
PERSIST_FILE = "persist.toml"
# The versions that update leaves alone.
HOLD_FILE = "hold.toml"
# The format number of both files.
_FORMAT = 1


def read_package_files(package_path: Path) -> PackageFiles:
    """Return what the two files of a package say.

    Parameters
    ----------
    package_path : Path
        The package root.

    Returns
    -------
    PackageFiles
        Empty when there are no files; ``problem`` and ``hold_problem`` say what is wrong with one that cannot be used.
    """
    folder = package_path / _FOLDER
    persist, hold = folder / PERSIST_FILE, folder / HOLD_FILE
    try:
        paths = _strings(_load(persist), "persist", persist)
        for path in paths:
            check_member_name(path)
    except (OSError, ValueError, UnsafePath) as error:
        return PackageFiles(problem=f"{error}. Nothing is replaced or deleted while it is unknown which files are data. Correct {persist}")
    try:
        data = _load(hold)
        left, superseded = data.get("left"), _strings(data, "superseded", hold)
        back_to = data.get("back_to")
        if any(item is not None and not (isinstance(item, str) and is_version_name(item)) for item in (left, back_to)):
            raise ValueError(f"{hold}: left and back_to must be versions")
    except (OSError, ValueError, UnsafePath) as error:
        return PackageFiles(paths, hold_problem=f"{error}. `gupkg update` may go to a version you went back from; correct or delete {hold}")
    return PackageFiles(paths, left, back_to, superseded)


def write_persist(package_path: Path, paths: Sequence[str]) -> None:
    """Replace the list of paths that every version of the package persists.

    Parameters
    ----------
    package_path : Path
        The package root.
    paths : sequence of str
        The paths, relative to ``App``.
    """
    _save(package_path, PERSIST_FILE, {"persist": list(paths)} if paths else {})


def write_hold(package_path: Path, kept: PackageFiles) -> None:
    """Replace what ``update`` must leave alone.

    Parameters
    ----------
    package_path : Path
        The package root.
    kept : PackageFiles
        ``left``, ``back_to`` and ``superseded`` are written.
    """
    data = {
        **({"left": kept.left, "back_to": kept.back_to} if kept.left and kept.back_to else {}),
        **({"superseded": list(kept.superseded)} if kept.superseded else {}),
    }
    _save(package_path, HOLD_FILE, data)


# --- supporting helpers ---


def _load(path: Path) -> dict:
    """Return the table in *path*, or an empty one without the file; raise ``ValueError`` for a link or an unknown format."""
    if is_reparse_point(path.parent) or is_reparse_point(path):
        raise ValueError(f"{path} is a link and is not followed")
    if not path.is_file():
        return {}
    try:
        data = read_toml(path)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"{path} cannot be read: {error}") from error
    if data.get("format") != _FORMAT:
        raise ValueError(f"{path} has an unsupported format ({data.get('format')!r})")
    return data


def _strings(data: dict, key: str, path: Path) -> tuple[str, ...]:
    """Return the list of texts *key*, empty when it is absent."""
    value = data.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ValueError(f"{path}: {key} must be a list of texts")
    return tuple(value)


def _save(package_path: Path, name: str, data: dict) -> None:
    """Write *data* to the file *name*, or delete the file when there is nothing to say."""
    path = package_path / _FOLDER / name
    if is_reparse_point(path.parent) or is_reparse_point(path):
        raise ValueError(f"{path} is a link; refusing to write through it")
    if not data:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    write_toml(path, {"format": _FORMAT, **data})
