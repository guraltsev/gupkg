"""Copy a distribution folder into a root, without its Mark of the Web and without overwriting (design 21.4, D17, D40).

A version directory that lies outside every root (an unzipped distribution in Downloads, shaped
``<name>\\<version>``) is installed from a copy inside the mode's root. The source is only data that a
standard user may be changing while it is read: the copy refuses a source that contains a link or
junction, re-checks every directory and file at the moment it is opened (a swap for a link between the
check and the use is detected and refused), refuses hostile names (reserved device names, trailing dots
and spaces, stream syntax) up front, writes only the data stream of each file (every alternate stream, the
Mark of the Web included, stays behind), builds the copy in the root's work folder and moves it into place
in one step. An existing ``<root>\\<name>\\<version>`` is never changed: when it holds the same files the
result is ``identical``, otherwise ``diverged``. The result says whether any source file carried a Mark of
the Web, which the engine records in the receipt (D40). A failed or refused copy leaves the root as it was.

Usage and API
-------------
Call ``copy_distribution(source, root, required=...)``; it returns a ``CopyResult`` (destination, status,
whether the source was marked). ``required`` is the ``Scope`` the install will use: the staged
``pkg.toml``'s ``modes`` are checked before anything is moved into place. ``copy_definition(source, target)`` copies a
version directory without its ``App`` and ``src`` under the same rules (``gupkg pkg pack``). ``DistributionRefused`` (exit
code 2) reports a source that must not be copied.

Implementation Approach
-----------------------
The source tree is walked once. A directory is listed only after it is shown to be a plain directory, and
the listing is accepted only if the directory is still the same one afterwards. A file is opened first, and
the open handle must be the very file that the path names (same identity, not a link) and must still lie
inside the source. The copy lives below ``<root>\\.gupkg\\work`` and the folder is renamed to its final
place, so an interrupted copy never leaves a half-written version directory.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path

from .catalog.local import DATA_DIR_NAME, canonical_path, is_inside, is_reparse_point
from .model.manifest import ManifestError, parse_manifest
from .model.scope import ModeRefused, Scope, check_supported
from .model.version import MANIFEST_NAME, SRC_NAME, is_version_name
from .services.target import no_room, writes_to

# Name of the alternate data stream Windows uses for the Mark of the Web.
MARK_STREAM = "Zone.Identifier"

# Values of ``CopyResult.status``: a new copy was moved into place.
COPIED = "copied"
# (continued) the destination already holds every file of the source.
IDENTICAL = "identical"
# (continued) the destination differs from the source and is left alone.
DIVERGED = "diverged"

# Windows device names are reserved with or without an extension; the superscript digits count too.
_DEVICE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"{device}{digit}" for device in ("COM", "LPT") for digit in "123456789¹²³"}
)
# Characters (and control codes) that Windows forbids in a file name; ``:`` also marks stream syntax.
_ILLEGAL_CHARACTERS = re.compile(r'[<>:"/\\|?*]|[\x00-\x1f]')


class DistributionRefused(ModeRefused):
    """Refuse to copy a source folder (exit code 2); the message says why."""


@dataclass(frozen=True)
class CopyLimits:
    """Bounds on what one copy may read, because a standard user may have written the source of an elevated copy.

    Attributes
    ----------
    entries : int
        Files and folders together (the unpack limit is the same).
    bytes : int
        Total size of the files.
    depth : int
        Folder nesting below the source.
    manifest_bytes : int
        Size of ``pkg.toml``, which is parsed before anything else is trusted.
    """

    entries: int = 200_000
    bytes: int = 8 * 1024**3
    depth: int = 64
    manifest_bytes: int = 1024 * 1024


@dataclass(frozen=True)
class CopyResult:
    """The outcome of a copy: where it went, what happened to an existing copy, and whether the source was marked.

    Attributes
    ----------
    destination : Path
        The folder the source was copied to.
    status : str
        What happened to an existing copy at the destination.
    source_marked : bool
        Whether the source folder was marked as distributed.
    files : int
        The number of files copied.
    """

    destination: Path
    status: str
    source_marked: bool
    files: int


def copy_distribution(
    source: Path, root: Path, *, required: Scope | None = None, limits: CopyLimits = CopyLimits(),
) -> CopyResult:
    """Copy the version directory *source* to ``<root>\\<name>\\<version>``, never overwriting; an ``App.7z`` and ``src`` stay behind.

    Parameters
    ----------
    source : Path
        A folder shaped ``<name>\\<version>`` that holds ``pkg.toml``; the parent folder's name is the package name.
    root : Path
        The root of the mode that installs it.
    required : Scope, optional
        The mode the install will use. The staged ``pkg.toml`` must list it in ``modes``; otherwise the copy is
        refused (``ModeRefused``) before anything is moved into the root.
    limits : CopyLimits
        Bounds on entries, bytes, depth and the size of ``pkg.toml``; a source beyond them is refused.

    Returns
    -------
    CopyResult
        ``copied``, ``identical`` (the destination already holds every file of the source) or ``diverged``
        (the destination differs and is left alone); ``source_marked`` is true when any source file had a
        Mark of the Web.

    Raises
    ------
    DistributionRefused
        If a name is unsafe, ``pkg.toml`` is missing, too large or invalid, the source holds (or is swapped for) a link or
        junction, the source is larger than *limits* allow or changes while it is read, or the root, its data or work
        folder, the package folder or the destination is a link.
    ModeRefused
        If *required* is not in the package's ``modes``.
    OSError
        If a file cannot be read or written.
    """
    # Normalize the inputs and take the package identity from the source's folder names.
    source, root = Path(source), Path(root)
    name, version = source.parent.name, source.name

    # Validate the identity of the copy before anything is read or written.
    for part in (name, version):
        problem = _name_problem(part)
        if problem is not None or not is_version_name(part):
            raise DistributionRefused(
                f"{source} is not shaped <name>\\<version>: '{part}' is not a safe folder name"
                + (f" ({problem})" if problem else "")
            )
    # The source must be a real folder with a readable, reasonably small manifest.
    if is_reparse_point(source) or not source.is_dir() or not (source / MANIFEST_NAME).is_file():
        raise DistributionRefused(f"{source} must be a real folder with a {MANIFEST_NAME}")
    try:
        manifest_size = (source / MANIFEST_NAME).stat().st_size
    except OSError as error:
        raise DistributionRefused(f"{source / MANIFEST_NAME} cannot be read: {error}") from error
    if manifest_size > limits.manifest_bytes:
        raise DistributionRefused(f"{source / MANIFEST_NAME} is {manifest_size} bytes; a pkg.toml over {limits.manifest_bytes} is refused")

    # Nothing is written through a link: not the root, its data and work folders, the package folder or the destination.
    for folder in (root, root / DATA_DIR_NAME, root / DATA_DIR_NAME / "work", root / name, root / name / version):
        if is_reparse_point(folder):
            raise DistributionRefused(f"{folder} is a link; refusing to write through it")

    # Remember what did not exist, so a refused or failed copy leaves the root as it was.
    created = [folder for folder in (root, root / DATA_DIR_NAME, root / DATA_DIR_NAME / "work") if not folder.exists()]

    # Build the copy under a unique work folder so nothing half-written appears at the destination.
    work = root / DATA_DIR_NAME / "work" / f"copy-{uuid.uuid4().hex}"
    staged = work / version
    try:
        # Copy the source tree into the staging folder, translating a mid-copy change into a refusal.
        staged.mkdir(parents=True)
        try:
            # What App is made from is read from where it is.
            marked, count = _copy_tree(source, staged, limits, skip=frozenset({"app.certificate", "app.7z", SRC_NAME}))
        except (FileNotFoundError, NotADirectoryError) as error:
            # Something that was listed is gone or is not what it was: the source changed while it was being read.
            raise DistributionRefused(f"{source} changed while it was being read ({error}); refusing the copy") from error

        # Check the package's own modes on the staged copy, before anything reaches the root.
        if required is not None:
            try:
                modes = parse_manifest((staged / MANIFEST_NAME).read_text(encoding="utf-8-sig")).modes
            except (OSError, UnicodeDecodeError, ManifestError, ValueError) as exc:
                raise DistributionRefused(f"{source / MANIFEST_NAME} is not a valid pkg.toml: {exc}") from exc
            check_supported(required, modes, command="install", name=name)

        # An existing copy is never overwritten: report whether it already holds this content.
        destination = root / name / version
        if destination.exists():
            same = _contains(destination, staged)
            return CopyResult(destination, IDENTICAL if same else DIVERGED, marked, count)

        # Move the finished copy into place in one step; remove a package folder this call created if that fails.
        parent_existed = destination.parent.exists()
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(staged, destination)
        except OSError:
            if not parent_existed:
                shutil.rmtree(destination.parent, ignore_errors=True)
            raise
        return CopyResult(destination, COPIED, marked, count)
    finally:
        # Always discard the staging folder, then undo whatever this call created.
        shutil.rmtree(work, ignore_errors=True)

        # Remove the folders this call created, innermost first, but only while they are empty.
        for folder in reversed(created):
            try:
                folder.rmdir()
            except OSError:
                break


def copy_definition(source: Path, target: Path, *, limits: CopyLimits = CopyLimits()) -> int:
    """Copy a version directory without its files (``App``, ``App.7z``, ``src`` and what describes them) to the new folder *target*, under the rules of an install.

    What this function accepts, ``copy_distribution`` accepts later, so a folder stored with it can be installed.

    Parameters
    ----------
    source : Path
        The version directory.
    target : Path
        The folder to create; its parent must exist.
    limits : CopyLimits
        Bounds on entries, bytes and depth.

    Returns
    -------
    int
        The number of files copied.

    Raises
    ------
    DistributionRefused
        If the folder holds a link or an unsafe name, or is larger than *limits* allow.
    OSError
        If a file cannot be read or written.
    """
    target.mkdir()
    return _copy_tree(source, target, limits, skip=frozenset({"app", "app.7z", "app.files", "app.info", "app.certificate", SRC_NAME}))[1]


def _name_problem(name: str) -> str | None:
    """Return why *name* cannot be a file or folder name on Windows, or ``None`` when it can."""
    if name != name.rstrip(" .") or name != name.lstrip(" "):
        return "it starts with a space or ends with a space or a dot"
    if _ILLEGAL_CHARACTERS.search(name):
        return "it has a character Windows does not allow, or stream syntax"
    if name.split(".", 1)[0].rstrip(" ").upper() in _DEVICE_NAMES:
        return "it is a reserved device name"
    return None


def copy_archive(archive: Path, source: Path, target: Path) -> None:
    """Copy one file of any size out of the version directory *source*, under the rules of an install: never through a link.

    Parameters
    ----------
    archive : Path
        The file, which lies inside *source*.
    source : Path
        The version directory.
    target : Path
        The new file.

    Raises
    ------
    DistributionRefused
        If the file or a folder on the way to it is a link or junction, or the file is exchanged while it is read.
    TargetError
        If the copy does not fit on the disk or cannot be written.
    OSError
        If the file cannot be read.
    """
    for folder in (source, archive.parent):
        _require_plain(folder, source)
    size, free = archive.stat().st_size, shutil.disk_usage(target.parent).free
    if size > free:
        raise no_room(target.parent, f"a copy of {archive}", size)

    # No more than the size that fits is read, also when somebody lets the file grow.
    with writes_to(target.parent):
        _copy_file(archive, target, source, CopyLimits(bytes=size), [0])


def _copy_tree(source: Path, target: Path, limits: CopyLimits, skip: frozenset[str] = frozenset()) -> tuple[bool, int]:
    """Copy *source* into the existing folder *target*; return whether any file was marked and the file count.

    The entries of *source* itself whose folded names are in *skip* are left out. The walk stops with ``DistributionRefused``
    as soon as the entries, the bytes or the depth pass *limits*.
    """
    # Running totals for the limits, and the work stack of folders still to copy.
    marked = False
    count = 0
    entries_seen = 0
    total = [0]
    stack = [(source, target, 0)]
    while stack:
        folder, mirror, depth = stack.pop()
        if depth > limits.depth:
            raise DistributionRefused(f"{folder} is nested deeper than {limits.depth} folders; refusing the copy")

        # List a directory only when it is a plain directory inside the source, and accept the listing only
        # if it is still the same directory afterwards: a swap for a junction in between is refused.
        _require_plain(folder, source)
        before = os.lstat(folder)
        entries = list(os.scandir(folder))
        after = os.lstat(folder)
        if not os.path.samestat(before, after):
            raise DistributionRefused(f"{folder} changed while it was being read; refusing the copy")
        _require_plain(folder, source)

        if folder == source:
            entries = [entry for entry in entries if entry.name.casefold() not in skip]

        # Enforce the entry limit, then check and copy every entry of this folder.
        entries_seen += len(entries)
        if entries_seen > limits.entries:
            raise DistributionRefused(f"{source} holds more than {limits.entries} files and folders; refusing the copy")
        for entry in entries:
            path = Path(entry.path)
            problem = _name_problem(entry.name)
            if problem is not None:
                raise DistributionRefused(f"{path} cannot be copied: {problem}")

            # A link or junction in the source could point anywhere the copying account can read.
            if is_reparse_point(path):
                raise DistributionRefused(f"{path} is a link or junction; a distribution folder must contain only real files")
            # Folders are mirrored and queued; files are copied and counted.
            destination = mirror / entry.name
            _require_inside(mirror, target)
            if entry.is_dir(follow_symlinks=False):
                destination.mkdir()
                stack.append((path, destination, depth + 1))
                continue
            marked = _copy_file(path, destination, source, limits, total) or marked
            count += 1
    return marked, count


def _copy_file(path: Path, destination: Path, source: Path, limits: CopyLimits, total: list[int]) -> bool:
    """Copy the data stream of one source file; return whether it carried a Mark of the Web.

    The file is opened first. The handle must be the very file that the path names (so the path was not
    swapped for a link after the check) and the path must still lead inside the source. The bytes copied are
    counted as they are read, so a file that grows while it is copied cannot pass the byte limit.
    """
    # Read the Mark of the Web first, then open the file and verify the handle is the checked file.
    marked = _is_marked(path)
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        opened = os.fstat(descriptor)
        named = os.lstat(path)
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(opened, named) or is_reparse_point(path):
            raise DistributionRefused(f"{path} changed while it was being copied (it is not the file that was checked)")
        _require_inside(path, source)

        # Stream only the data stream, into a file that this call creates inside the staging folder.
        with os.fdopen(descriptor, "rb", closefd=False) as reader, open(destination, "xb") as writer:
            while chunk := reader.read(1024 * 1024):
                total[0] += len(chunk)
                if total[0] > limits.bytes:
                    raise DistributionRefused(f"{source} holds more than {limits.bytes} bytes; refusing the copy")
                writer.write(chunk)
    finally:
        os.close(descriptor)
    # Keep the source's timestamps on the copy.
    os.utime(destination, ns=(named.st_atime_ns, named.st_mtime_ns))
    return marked


def _require_plain(folder: Path, source: Path) -> None:
    """Require *folder* to be a real directory (not a link) that lies inside, or is, the source."""
    if is_reparse_point(folder):
        raise DistributionRefused(f"{folder} is a link or junction; a distribution folder must contain only real files")
    if folder != source:
        _require_inside(folder, source)


def _require_inside(path: Path, root: Path) -> None:
    """Require the real path of *path* to lie inside *root* (or be it), however it is reached."""
    if canonical_path(path) != canonical_path(root) and not is_inside(path, root):
        raise DistributionRefused(f"{path} leads outside {root}; refusing the copy")


def _is_marked(path: Path) -> bool:
    """Return whether the file carries a ``Zone.Identifier`` stream (it was downloaded and marked by Windows)."""
    try:
        with open(f"{path}:{MARK_STREAM}", "rb"):
            return True
    except OSError:
        return False


def _contains(existing: Path, copy: Path) -> bool:
    """Return whether *existing* holds every file of *copy* with the same content (it may hold more).

    What gupkg writes about ``App`` differs between two installs of one version, so ``App.files`` and ``App.info`` do not count,
    and neither does the certificate of an archive in a source.
    """
    for folder, _, files in os.walk(copy):
        relative = Path(folder).relative_to(copy)
        for name in files:
            if Path(folder) == copy and name.casefold() in ("app.files", "app.info", "app.certificate"):
                continue
            other = existing / relative / name
            if not other.is_file() or other.read_bytes() != (Path(folder) / name).read_bytes():
                return False
    return True
