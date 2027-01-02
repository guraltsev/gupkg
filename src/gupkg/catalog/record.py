"""Load and save the install record ``<package>\\.gupkg\\package.toml``.

The install record holds a package's mode, its link to a registry entry (or the opt-out
written by ``gupkg link --unlink``, decision D2) and the integration effects last applied.
Loading never changes anything and never follows a link: a ``.gupkg`` folder or a
``package.toml`` that is a link is reported as a problem and not opened, so an elevated run
cannot be led out of a package root by a record. Writing is the one mutation of this
package; the engine (issue 028) calls it, and the catalog's ``describe``, ``list`` and
``resolve`` never do.

Usage and API
-------------
``read_install_record(package_path)`` returns a ``RecordRead`` with the record or the
reason it could not be used. ``write_install_record(package_path, record)`` replaces the
file atomically. ``why_maybe_installed(local, read)`` says why a package without ``current`` may be in use all the same;
``mark_uninstalled(package_path)`` and ``clear_uninstalled(package_path)`` write and delete the file that says it is not.

Implementation Approach
-----------------------
The text-to-data conversion lives in ``gupkg.model.state`` (pure); this module adds the
file access and the link checks, and writes through the single TOML writer of
``gupkg.tomlio``.

An uninstalled package keeps its record, and a package whose ``current`` was lost has the same one when nothing was integrated.
The empty file ``.gupkg\\state\\uninstalled`` tells them apart. It counts only while it is not older than the record: a gupkg that
does not know it may have installed the package again. The record gets no key for it, because 1.1.29 refuses a key that it does not know.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from contextlib import suppress
from pathlib import Path

from ..model.state import InstallRecord, LocalState, RecordError, install_record_to_data, parse_install_record
from ..tomlio import read_toml, write_toml
from .local import DATA_DIR_NAME, is_reparse_point

# File name of the install record inside a package's ``.gupkg`` folder.
RECORD_FILE_NAME = "package.toml"


@dataclass(frozen=True)
class RecordRead:
    """The outcome of reading an install record: the record, or why it cannot be used.

    Attributes
    ----------
    record : InstallRecord | None
        The parsed install record, or ``None`` when it cannot be used.
    problem : str | None
        Why the record cannot be used, or ``None``.
    """

    record: InstallRecord | None = None
    problem: str | None = None


def record_path(package_path: Path) -> Path:
    """Return where the install record of *package_path* lives.

    Parameters
    ----------
    package_path : Path
        The package root.

    Returns
    -------
    Path
        ``<package>\\.gupkg\\package.toml``, whether or not it exists.
    """
    return Path(package_path) / DATA_DIR_NAME / RECORD_FILE_NAME


def read_install_record(package_path: Path) -> RecordRead:
    """Read the install record of a package.

    Parameters
    ----------
    package_path : Path
        The package root.

    Returns
    -------
    RecordRead
        ``record`` is ``None`` and ``problem`` is ``None`` when the package has no record;
        ``problem`` names the reason when the record is a link, unreadable or invalid.
    """
    path = record_path(package_path)

    # Never follow a link out of the package root.
    for entry in (path.parent, path):
        if is_reparse_point(entry):
            return RecordRead(problem=f"{entry} is a link and is not followed")
    if not path.is_file():
        return RecordRead()
    try:
        return RecordRead(record=parse_install_record(read_toml(path)))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, RecordError) as exc:
        return RecordRead(problem=f"Cannot use the install record {path}: {exc}")


def write_install_record(package_path: Path, record: InstallRecord) -> Path:
    """Replace the install record of a package atomically.

    Parameters
    ----------
    package_path : Path
        The package root; its ``.gupkg`` folder is created when needed.
    record : InstallRecord
        The record to write.

    Returns
    -------
    Path
        The file written.

    Raises
    ------
    ValueError
        If ``.gupkg`` or ``package.toml`` is a link, so nothing is written through it.
    OSError
        If the file cannot be written.
    """
    path = record_path(package_path)

    # Refuse to write through a link: the record must stay inside the package.
    for entry in (path.parent, path):
        if is_reparse_point(entry):
            raise ValueError(f"{entry} is a link; refusing to write the install record through it")
    write_toml(path, install_record_to_data(record))
    return path


def uninstalled_path(package_path: Path) -> Path:
    """Return the file that says that a package is not installed.

    Parameters
    ----------
    package_path : Path
        The package root.

    Returns
    -------
    Path
        ``<package>\\.gupkg\\state\\uninstalled``, whether or not it exists.
    """
    return Path(package_path) / DATA_DIR_NAME / "state" / "uninstalled"


def mark_uninstalled(package_path: Path) -> None:
    """Note that a package is not installed. Call it after the install record was written.

    Parameters
    ----------
    package_path : Path
        The package root, in which ``current`` is missing.

    Raises
    ------
    ValueError
        If the file or a folder above it is a link, so nothing is written through it.
    OSError
        If the file cannot be written.
    """
    path = uninstalled_path(package_path)
    for entry in (path.parent.parent, path.parent, path):
        if is_reparse_point(entry):
            raise ValueError(f"{entry} is a link; refusing to write through it")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")


def clear_uninstalled(package_path: Path) -> None:
    """Take the note back, before ``current`` is made. That it cannot be deleted is no reason to stop: the new install record outdates it.

    Parameters
    ----------
    package_path : Path
        The package root.
    """
    path = uninstalled_path(package_path)
    with suppress(OSError):
        if not is_reparse_point(path.parent.parent) and not is_reparse_point(path.parent):
            path.unlink(missing_ok=True)


def why_maybe_installed(local: LocalState, read: RecordRead) -> str | None:
    """Return why a package without ``current`` may be in use all the same.

    Parameters
    ----------
    local : LocalState
        What is in the package root.
    read : RecordRead
        Its install record.

    Returns
    -------
    str or None
        The reason, or ``None`` when ``current`` is there, when the package was uninstalled, and when it was never installed.
    """
    if local.current.status != "absent" or read.problem is not None:
        return None
    record, lost = read.record, '"current" is missing'
    if record is not None and record.effects:
        return f"{lost}, although the install record says that the package is installed"
    if _is_uninstalled(local.path):
        return None
    if record is not None:
        return f"{lost}, and nothing says that the package was uninstalled"

    # What an installation leaves besides the record: a receipt in the version folder, and its log.
    used = any(state.populated for state in local.versions) and (
        any((state.path / "App.info").is_file() for state in local.versions)
        or any(True for word in ("install", "update", "switch") for _ in (local.path / DATA_DIR_NAME / "logs").glob(f"*-{word}.log"))
    )
    return f"{lost}, and so is the install record, but the package was installed once" if used else None


# --- supporting helpers ---


def _is_uninstalled(package_path: Path) -> bool:
    """Return whether the note is there and no record was written after it."""
    try:
        marked = uninstalled_path(package_path).stat().st_mtime_ns
        path = record_path(package_path)
        return not path.exists() or path.stat().st_mtime_ns <= marked
    except OSError:
        return False
