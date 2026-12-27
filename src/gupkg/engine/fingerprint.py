"""Fingerprint an ``App`` folder and compare it with what was recorded (decision D41).

Every install records the SHA-256 of every file of its ``App``, so ``gupkg verify`` can say which files were modified,
deleted or added. The walk follows no link or junction: a link is hashed by name and never entered, so a persisted
portable folder or a planted junction cannot lead the walk out of the tree.

The fingerprint of a *version directory* (what a registry publishes and what verifies a package installed without a
download, decision D29) is not computed here: there is one implementation, ``gupkg.services.fingerprint``
(``fingerprint_directory``, ``file_digests``, ``differing_files``, ``verify_directory``), whose byte-exact contract is in
design section 17.

Usage and API
-------------
``app_files(app)`` returns ``{relative path: sha256}`` for an ``App``; ``aggregate_digest(files)`` folds such a record into
one digest; ``diff_app(app, recorded, skip=...)`` returns the modified, missing and extra paths against a record.

Implementation Approach
-----------------------
Paths are recorded with ``/`` separators and compared without regard to letter case, as Windows does.
"""

from __future__ import annotations

import hashlib
import os
import time
from collections.abc import Collection, Mapping
from pathlib import Path

from ..catalog.local import is_reparse_point
from ..model.state import path_matcher
from ..report.events import Progress, emit

# What a link or junction is recorded as: its name only, never its target or its contents.
LINK_MARK = "<link>"

# The chunk size used to hash large files.
_CHUNK = 1024 * 1024
# Work that ends within this many seconds shows no progress; longer work reports it this often.
SILENT_SECONDS = 0.5
INTERVAL_SECONDS = 0.2


class WorkProgress:
    """Report how far a long walk over files is, so that reading a large ``App`` never looks like a program that hangs.

    Parameters
    ----------
    task : str
        What is being done, as it is shown.
    total : int, optional
        The whole amount; ``None`` while it is unknown.
    unit : str
        ``B`` for bytes, otherwise the name of the counted unit.

    Methods
    -------
    add
        Count an amount as done, and report it now and then.
    finish
        End the report.
    """

    def __init__(self, task: str, total: int | None = None, unit: str = "B") -> None:
        self._task, self._total, self._unit = task, total, unit
        self._done, self._shown = 0, False
        self._next = time.monotonic() + SILENT_SECONDS

    def add(self, amount: int) -> None:
        """Count an amount as done, and report it when the last report is old enough.

        Parameters
        ----------
        amount : int
            How much was done since the last call.
        """
        self._done += amount
        now = time.monotonic()
        if now < self._next:
            return
        # A file may have grown since it was listed; only ``finish`` reports the total, because that ends the report.
        done = self._done if self._total is None else min(self._done, max(self._total - 1, 0))
        emit(Progress(self._task, done, self._total, self._unit))
        self._shown, self._next = True, now + INTERVAL_SECONDS

    def finish(self) -> None:
        """End the report; work that was never reported stays silent."""
        if self._shown:
            total = max(self._done if self._total is None else self._total, 1)
            emit(Progress(self._task, total, total, self._unit))


def app_files(app: Path) -> dict[str, str]:
    """Return the SHA-256 of every file of *app*, keyed by its relative path; links are marked, not followed.

    Parameters
    ----------
    app : Path
        The ``App`` folder to fingerprint.

    Returns
    -------
    dict[str, str]
        Relative ``/`` path to SHA-256 (or ``LINK_MARK`` for a link), sorted without regard to case.

    Raises
    ------
    OSError
        If a file cannot be read.
    """
    found: dict[str, str] = {}
    listed = list(_walk(app))
    progress = WorkProgress("checking files", sum(size for *_, size in listed))
    for relative, path, is_link, _ in listed:
        found[relative] = LINK_MARK if is_link else _file_digest(path, progress)
    progress.finish()
    return dict(sorted(found.items(), key=lambda item: item[0].casefold()))


def aggregate_digest(files: Mapping[str, str]) -> str:
    """Return one SHA-256 over a ``{path: digest}`` record (paths with letter case folded, sorted).

    Parameters
    ----------
    files : Mapping[str, str]
        ``{relative path: sha256}`` as returned by ``app_files``.

    Returns
    -------
    str
        The hex digest of the whole record.

    Examples
    --------
    Basic usage:

    >>> aggregate_digest({})
    'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855'

    The digest ignores order and letter case of the paths:

    >>> aggregate_digest({"a": "1", "b": "2"}) == aggregate_digest({"B": "2", "A": "1"})
    True
    >>> aggregate_digest({"a": "1"}) == aggregate_digest({"a": "2"})
    False
    """
    digest = hashlib.sha256()
    for path, value in sorted((key.casefold(), val) for key, val in files.items()):
        digest.update(f"{path}\0{value}\n".encode("utf-8"))
    return digest.hexdigest()


def diff_app(app: Path, recorded: Mapping[str, str], skip: Collection[str] = ()) -> tuple[list[str], list[str], list[str]]:
    """Compare *app* with a recorded fingerprint.

    Parameters
    ----------
    app : Path
        The ``App`` folder.
    recorded : mapping
        ``{relative path: sha256}`` as recorded at install time.
    skip : collection of str
        Relative paths (folders or files) that are state, not code: a portable package's persisted items.
        Neither they nor anything below them is compared.

    Returns
    -------
    tuple of list
        ``(modified, missing, extra)`` relative paths, sorted.
    """
    _is_skipped = path_matcher(tuple(skip))

    # Compare by case-folded name, as Windows does, after dropping the skipped state paths from both sides.
    now = {key: value for key, value in app_files(app).items() if not _is_skipped(key)}
    before = {key: value for key, value in recorded.items() if not _is_skipped(key)}
    now_by_name = {key.casefold(): (key, value) for key, value in now.items()}
    before_by_name = {key.casefold(): (key, value) for key, value in before.items()}

    # Modified: in both with a different digest; missing: only recorded; extra: only present now.
    modified = sorted(before_by_name[name][0] for name in before_by_name if name in now_by_name and now_by_name[name][1] != before_by_name[name][1])
    missing = sorted(before_by_name[name][0] for name in before_by_name if name not in now_by_name)
    extra = sorted(now_by_name[name][0] for name in now_by_name if name not in before_by_name)
    return modified, missing, extra


# --- supporting helpers ---


def _file_digest(path: Path, progress: WorkProgress) -> str:
    """Return the SHA-256 of the file *path*, read in chunks."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
            progress.add(len(chunk))
    return digest.hexdigest()


def _walk(root: Path):
    """Yield ``(relative posix path, absolute path, is_link, size)`` for every file and link below *root*, links not entered."""
    # Depth-first walk with an explicit stack; an unreadable folder is passed over rather than failing the whole walk.
    stack = [Path(root)]
    progress = WorkProgress("listing files", unit="files")
    while stack:
        folder = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue

        # Links are yielded by name and never entered; real folders are queued, everything else is a file.
        for entry in entries:
            path = Path(entry.path)
            relative = path.relative_to(root).as_posix()
            progress.add(1)
            if is_reparse_point(path):
                yield relative, path, True, 0
            elif entry.is_dir(follow_symlinks=False):
                stack.append(path)
            else:
                yield relative, path, False, entry.stat(follow_symlinks=False).st_size
    progress.finish()
