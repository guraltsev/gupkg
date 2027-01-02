"""Delete an ``App`` or an ``App.7z`` so that no half-deleted one is ever left under its name.

Usage and API
-------------
``require_unused(app)`` refuses an ``App`` of which a file is in use. ``discard(path, work_root, move)`` deletes a folder or a file.
``keep_changed(...)`` deletes a replaced ``App`` except for the files that nobody else has; ``put_aside(...)`` does the like for
paths that hold data. Both keep the files in ``.gupkg\\replaced``, which nothing deletes.

Implementation Approach
-----------------------
Windows lets a program's folder be read, and most of its files be deleted, while the program runs; only opening a file for writing
shows reliably that it is in use. So every file is opened that way first, then the folder is renamed into the package's work
folder, and only there deleted. Whatever stops the deletion leaves a rest in the work folder, which a later ``cleanup`` removes.
"""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from ..model.version import ARCHIVE_NAME
from ..payload import archive_of
from ..report.events import Step, Warning, emit
from ..services.http import file_digest
from ..services.safepath import is_reparse_point, remove_tree
from .filelog import LOG_NAME, Difference, FileRecord, compare_app, name_key
from .portable import scratch_name

# Where the files go that a rebuild would lose, below the package's data folder.
REPLACED_DIR = "replaced"


class AppInUse(OSError):
    """Report an ``App`` that cannot be deleted because a program uses one of its files."""


def require_unused(app: Path) -> None:
    """Require that every file of *app* can be deleted.

    Parameters
    ----------
    app : Path
        The ``App`` folder. Links in it are not followed.

    Raises
    ------
    AppInUse
        If a file cannot be opened for writing; nothing has changed.
    """
    for folder, folders, files in os.walk(app):
        folders[:] = [name for name in folders if not is_reparse_point(Path(folder, name))]
        for name in files:
            path = Path(folder, name)
            if is_reparse_point(path):
                continue
            try:
                if not os.stat(path).st_mode & stat.S_IWRITE:
                    os.chmod(path, stat.S_IWRITE)
                with open(path, "r+b"):
                    pass
            except OSError as error:
                raise AppInUse(f"{path} is in use or cannot be changed; close the program and run the command again ({error})") from error


def discard(path: Path, work_root: Path, move: Callable[[Path, Path], None]) -> None:
    """Delete the folder or file *path*, completely or not at all as far as its own name is concerned.

    Parameters
    ----------
    path : Path
        An ``App`` folder or an ``App.7z``.
    work_root : Path
        The existing work folder of the package, on the same disk.
    move : callable
        Renames a folder.

    Raises
    ------
    AppInUse
        If a file of the folder is in use; nothing has changed.
    OSError
        If the folder cannot be renamed or the file cannot be deleted; it is unchanged.
    """
    if not path.is_dir():
        return remove_tree(path)
    require_unused(path)
    gone = work_root / scratch_name("old-App")
    move(path, gone)
    delete_leftover(gone)


def delete_leftover(folder: Path) -> None:
    """Delete a folder of the work folder; what cannot be deleted is a nuisance that a later ``cleanup`` ends, not a failure.

    Parameters
    ----------
    folder : Path
        An ``App`` that already lost its name.
    """
    try:
        remove_tree(folder)
    except OSError as error:
        emit(Warning(f"a rest of the old App is left in {folder} ({error}); a later `gupkg cleanup` deletes it"))


def replaced_folder(package_path: Path, version: str) -> Path:
    """Return a new name below ``.gupkg\\replaced`` for files of *version*.

    Parameters
    ----------
    package_path : Path
        The package root.
    version : str
        The version.

    Returns
    -------
    Path
        A folder that does not exist yet.
    """
    return package_path / ".gupkg" / REPLACED_DIR / scratch_name(version)


def put_aside(
    app: Path, items: Sequence[str], log: Mapping[str, FileRecord], current: Path, package_path: Path, version: str,
) -> None:
    """Move the files below *items* out of *app* that are neither the vendor's nor the data of today.

    An item that a version persists is replaced by the shared data and not compared with the log. So what the user has there from before
    must leave ``App`` first.

    Parameters
    ----------
    app : Path
        The ``App`` of a version.
    items : sequence of str
        Paths below ``App`` that hold data from now on.
    log : mapping of str to FileRecord
        The vendor's files, as far as they are known.
    current : Path
        The folder that has the data of today under the same paths.
    package_path : Path
        The package root.
    version : str
        The version, for the name of the folder.

    Raises
    ------
    OSError
        If a file cannot be read or moved.
    """
    records = {path.casefold(): item.sha256 for path, item in log.items()}
    moved, target = 0, replaced_folder(package_path, version)
    try:
        for item in items:
            top = app / item
            if is_reparse_point(top):
                continue
            # A link below the item holds nothing of its own.
            files = [Path(folder, name) for folder, _, names in os.walk(top) for name in names] if top.is_dir() else [top] if top.exists() else []
            for path in files:
                name = path.relative_to(app)
                if is_reparse_point(path) or (digest := file_digest(path)[0]) == records.get(name.as_posix().casefold()):
                    continue
                if (current / name).is_file() and file_digest(current / name)[0] == digest:
                    continue
                (target / name).parent.mkdir(parents=True, exist_ok=True)
                os.rename(path, target / name)
                moved += 1
    finally:
        if moved:
            emit(Warning(f"{moved} files of version {version} under {', '.join(items)} are not in the data of today; they are kept in {target}"))


def put_archive_aside(version_dir: Path, move: Callable[[Path, Path], None]) -> Path:
    """Move the ``App.7z`` of a version to ``.gupkg\\replaced``, with the file list that was made with it.

    The list goes first and is a copy, so a stopped run leaves the archive with its list in one of the two places.

    Parameters
    ----------
    version_dir : Path
        The version folder in the root.
    move : callable
        Renames a file.

    Returns
    -------
    Path
        The folder that has both now.

    Raises
    ------
    OSError
        If a file is in use or cannot be moved.
    """
    target = replaced_folder(version_dir.parent, version_dir.name)
    target.mkdir(parents=True)
    if (version_dir / LOG_NAME).is_file():
        shutil.copyfile(version_dir / LOG_NAME, target / LOG_NAME)
    move(archive_of(version_dir), target / ARCHIVE_NAME)
    return target


def keep_changed(
    old: Path, log: Mapping[str, FileRecord] | None, now: Mapping[str, FileRecord] | None, skip: Sequence[str], work_root: Path,
    markers: Sequence[str] = (),
) -> None:
    """Delete an ``App`` that waits in ``.gupkg\\replaced``, except for the files that the new ``App`` does not have and the changed *markers*.

    That a file was installed does not mean that it can be had again: the vendor may have other files under the same version by now.

    Without a log nobody can tell which files those are, so everything stays. A failure or an interruption leaves too much, never too little.

    Parameters
    ----------
    old : Path
        The ``App`` that a rebuild replaced, below a name from ``replaced_folder``.
    log : mapping of str to FileRecord, optional
        Its log; ``None`` also for one that may name files that the user changed. With an empty one only *markers* are kept.
    now : mapping of str to FileRecord, optional
        The log of the ``App`` that replaced it.
    skip : sequence of str
        The paths that are no part of the program; persisted data is saved elsewhere.
    work_root : Path
        The existing work folder of the package.
    markers : sequence of str
        The files of ``changed_markers``, which are in *skip* and in no log.
    """
    if log is None:
        emit(Warning(f"gupkg cannot tell which files of the old App were changed, so all of it is kept in {old}"))
        return
    target = old.with_name(f"{old.name}-files")
    try:
        # Links are left out: a link holds nothing of its own.
        again = {name_key(path): item.sha256 for path, item in (now or {}).items()}
        same = {path: item for path, item in (log or {}).items() if again.get(name_key(path)) == item.sha256}
        changed = compare_app(old, same, skip, full=True) if log else Difference()
        names = [name for name in (*changed.modified, *changed.extra, *markers) if not is_reparse_point(old / name)]
        for name in names:
            (target / name).parent.mkdir(parents=True, exist_ok=True)
            os.rename(old / name, target / name)
        gone = work_root / scratch_name("old-App")
        os.rename(old, gone)
    except OSError as error:
        emit(Warning(f"the old App could not be deleted ({error}); what is left of it is in {old.parent}"))
        return
    delete_leftover(gone)
    if names:
        shown = ", ".join(names[:10]) + (f" and {len(names) - 10} more" if len(names) > 10 else "")
        emit(Step(f"{len(names)} files of the old App are not in the new one; they are kept in {target}: {shown}", "info"))
