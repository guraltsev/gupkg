"""Keep the log of a version's files, ``App.files``, and compare an ``App`` with it.

``App`` holds the program and nothing else, so a difference from the log is a fault: damage, a change by hand, or a program that
keeps data in its own folder. The log lies beside ``App`` (or beside ``App.7z``, whose files it describes just as well). It is written
when gupkg finishes an ``App``. Of a version without an upstream, whose ``App`` is all there is, it is also made from the files that are
there: when the version is installed, and when it is packed. Messages call the log the *file list*.

Usage and API
-------------
``scan_app(app, skip)`` reads every file; ``write_log(version_dir, files)`` and ``read_log(version_dir)`` store and load the result.
``compare_app(app, log, skip, full=...)`` returns a ``Difference``. ``read_published(path)`` reads a log that somebody gave out and
``compare_published(files, published, skip)`` compares with it. ``skipped_paths(manifest, kept)`` names what is no part of the
program, ``is_self_updating(package, version)`` the programs that replace their own files. ``settled_log(...)`` returns the log of a
version, and makes one from the receipt of an older gupkg when that still matches. ``name_key(path)`` is equal for two names of one file. ``may_have_accepted_files(...)`` says whether an older
gupkg may have put changed files into the log.

Implementation Approach
-----------------------
One line per file: SHA-256, CRC-32, size, modification time and path. The CRC-32 is there because it is what a 7z archive lists: an
archive can so be compared with the log without unpacking it. The quick comparison reads the content of a file only when its size
or time differs, so it is fast even for a large game; it does not see a change that keeps both, which is why the full one
exists. Paths are compared without regard to letter case, as Windows does. Links are recorded by name and never followed.
"""

from __future__ import annotations

import _winapi
import hashlib
import os
import zlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from ..core import write_bytes_atomic
from ..model.checksum import ChecksumInvalid, normalize_sha256
from ..model.manifest import Manifest
from ..model.state import PackageFiles, path_matcher, plain_path
from ..model.version import LOG_NAME
from ..services.safepath import is_reparse_point
from .fingerprint import LINK_MARK, WorkProgress, aggregate_digest, diff_app
from .receipts import built_at, read_receipt

# The first line of a log.
_HEADER = "gupkg-files 1"
# The end of a version name whose program updates itself inside App, as the official recipes write it.
_SELF_UPDATING_SUFFIX = "-autoupdate"
# Packages that change their own App and do not say so in their version name: they have a package manager inside them.
_SELF_UPDATING = frozenset({"msys2", "latex-toolkit"})
# The bytes read at once.
_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class FileRecord:
    """What the log knows about one file.

    Attributes
    ----------
    sha256 : str
        The SHA-256 of the content, or ``LINK_MARK`` for a link.
    crc32 : int
        The CRC-32 of the content.
    size : int
        The size in bytes.
    mtime_ns : int
        The modification time in nanoseconds.
    """

    sha256: str
    crc32: int
    size: int
    mtime_ns: int


@dataclass(frozen=True)
class Difference:
    """How an ``App`` differs from its log; it is true when there is any difference.

    Attributes
    ----------
    modified : tuple of str
        Files with another content.
    missing : tuple of str
        Files that are gone.
    extra : tuple of str
        Files that the log does not have.
    """

    modified: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    extra: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        """Return whether there is any difference."""
        return bool(self.modified or self.missing or self.extra)

    def __str__(self) -> str:
        """Return the difference in words, with at most ten names of each kind."""
        parts = []
        for names, word in ((self.modified, "changed"), (self.missing, "deleted"), (self.extra, "added")):
            if names:
                parts.append(f"{word}: {', '.join(names[:10])}{f' and {len(names) - 10} more' if len(names) > 10 else ''}")
        return "; ".join(parts)


class FileLogError(ValueError):
    """Report a file list that cannot be used."""


def skipped_paths(manifest: Manifest | None, kept: PackageFiles) -> tuple[str, ...]:
    """Return the paths below ``App`` that are no part of the program: persisted data and the markers gupkg creates.

    Parameters
    ----------
    manifest : Manifest or None
        The definition of the version.
    kept : PackageFiles
        The files of the package, which may name more persisted paths.

    Returns
    -------
    tuple of str
        Relative paths of files and folders.
    """
    markers = manifest.portable.markers if manifest is not None and manifest.portable is not None else ()
    return (*kept.persisted(manifest), *(plain_path(marker.path) for marker in markers))


def is_self_updating(package: str, version: str) -> bool:
    """Return whether the program replaces its own files, so that no comparison with a log means anything.

    Parameters
    ----------
    package, version : str
        The names of the package and the version.

    Returns
    -------
    bool
        ``True`` for a version whose name ends in ``-autoupdate`` and for the packages with a package manager inside.

    Examples
    --------
    >>> is_self_updating("firefox", "145.0-autoupdate"), is_self_updating("gimp", "3.2")
    (True, False)
    """
    return is_disposable(version) or package.casefold() in _SELF_UPDATING


def is_disposable(version: str) -> bool:
    """Return whether the ``App`` of a self-updating version holds nothing of the user's: a browser, not a system like msys2.

    Parameters
    ----------
    version : str
        The name of the version.

    Returns
    -------
    bool
        ``True`` for a version whose name ends in ``-autoupdate``.
    """
    return version.casefold().endswith(_SELF_UPDATING_SUFFIX)


def name_key(path: str) -> str:
    """Return *path* in a form that is equal for two names of the same file, as NTFS compares them.

    It compares the upper case of each UTF-16 unit, which is always one unit. ``str.casefold`` takes more names for the same.

    Parameters
    ----------
    path : str
        A relative path.

    Returns
    -------
    str
        The key, for comparisons only.

    Examples
    --------
    >>> name_key("\u00e4.txt") == name_key("\u00c4.TXT"), name_key("stra\u00dfe") == name_key("strasse")
    (True, False)
    """
    return path.upper() if path.isascii() else path.translate(_upper_case())


def scan_app(app: Path, skip: Sequence[str] = (), *, task: str = "reading files") -> dict[str, FileRecord]:
    """Read every file of *app* and return its record by relative path.

    Parameters
    ----------
    app : Path
        The ``App`` folder.
    skip : sequence of str
        Paths that are left out, with everything below them.
    task : str
        What the progress of a long reading is called.

    Returns
    -------
    dict of str to FileRecord
        The records, sorted by path.

    Raises
    ------
    OSError
        If a folder cannot be listed or a file cannot be read.
    """
    listed = list(_walk(app, skip))
    progress = WorkProgress(task, sum(size for *_, size in listed))
    found = {relative: _read(path, is_link, progress) for relative, path, is_link, _ in listed}
    progress.finish()
    return dict(sorted(found.items(), key=lambda item: item[0].casefold()))


def compare_app(app: Path, log: Mapping[str, FileRecord], skip: Sequence[str] = (), *, full: bool = False) -> Difference:
    """Compare the files of *app* with *log*.

    Parameters
    ----------
    app : Path
        The ``App`` folder.
    log : mapping of str to FileRecord
        The log.
    skip : sequence of str
        Paths that are left out on both sides, with everything below them.
    full : bool
        Read every file; otherwise only those whose size or time differs.

    Returns
    -------
    Difference
        Empty when the files are those of the log.

    Raises
    ------
    OSError
        If a folder cannot be listed or a file cannot be read.
    """
    is_skipped = _skipper(skip)
    expected = {name_key(path): (path, record) for path, record in log.items() if not is_skipped(path)}
    modified, extra, unread = [], [], []
    for relative, path, is_link, size in _walk(app, skip):
        known = expected.pop(name_key(relative), None)
        if known is None:
            extra.append(relative)
            continue

        # A file with the size and time of the log is taken as unchanged by the quick comparison.
        record = known[1]
        if not full and not is_link and record.sha256 != LINK_MARK:
            status = os.stat(path)
            if (status.st_size, status.st_mtime_ns) == (record.size, record.mtime_ns):
                continue
        unread.append((relative, path, is_link, size, record.sha256))

    # Only these files have to be read, so their size is the whole work.
    progress = WorkProgress("checking files", sum(item[3] for item in unread))
    for relative, path, is_link, _, sha256 in unread:
        if _read(path, is_link, progress).sha256 != sha256:
            modified.append(relative)
    progress.finish()
    missing = [path for path, _ in expected.values()]
    return Difference(*(tuple(sorted(names, key=str.casefold)) for names in (modified, missing, extra)))


def has_shape_of(app: Path, log: Mapping[str, FileRecord], skip: Sequence[str] = ()) -> bool:
    """Return whether the files of *app* have the names and sizes of *log*; no file is read.

    Parameters
    ----------
    app : Path
        The ``App`` folder.
    log : mapping of str to FileRecord
        The log.
    skip : sequence of str
        Paths that are left out on both sides, with everything below them.

    Returns
    -------
    bool
        ``False`` means that the contents need no comparison.

    Raises
    ------
    OSError
        If a folder cannot be listed.
    """
    is_skipped = _skipper(skip)
    sizes = {name_key(path): item.size for path, item in log.items() if not is_skipped(path)}
    return {name_key(relative): size for relative, _, _, size in _walk(app, skip)} == sizes


def write_log(version_dir: Path, files: Mapping[str, FileRecord]) -> None:
    """Write ``App.files`` of a version.

    Parameters
    ----------
    version_dir : Path
        The version folder.
    files : mapping of str to FileRecord
        What ``scan_app`` returned.

    Raises
    ------
    FileLogError
        If the version folder or the log is a link.
    """
    path = version_dir / LOG_NAME
    if is_reparse_point(version_dir) or is_reparse_point(path):
        raise FileLogError(f"{path} is a link; refusing to write through it")
    lines = [_HEADER, *(f"{item.sha256} {item.crc32:08x} {item.size} {item.mtime_ns} {name}" for name, item in files.items())]
    # Windows allows names that are no valid Unicode text; they must survive the round trip.
    write_bytes_atomic(path, ("\n".join(lines) + "\n").encode("utf-8", "surrogatepass"))


def read_log(version_dir: Path) -> dict[str, FileRecord] | None:
    """Return the log of a version, or ``None`` when it has none.

    Parameters
    ----------
    version_dir : Path
        The version folder.

    Returns
    -------
    dict of str to FileRecord or None
        The records by relative path.

    Raises
    ------
    FileLogError
        If the log is a link or damaged.
    """
    path = version_dir / LOG_NAME
    if is_reparse_point(path):
        raise FileLogError(f"{path} is a link and is not followed")
    if not path.is_file():
        return None
    try:
        return _parse(path.read_bytes().decode("utf-8", "surrogatepass"))
    except (OSError, ValueError) as error:
        raise FileLogError(f"{path} cannot be read: {error}") from error


def read_published(path: Path) -> dict[str, str]:
    """Return the SHA-256 by relative path of a published log: an ``App.files``, or a list in the format of ``sha256sum``.

    Parameters
    ----------
    path : Path
        The file.

    Returns
    -------
    dict of str to str
        The hashes by path with ``/``; a link has ``LINK_MARK``.

    Raises
    ------
    FileLogError
        If the file is missing, a link, empty, or has a line that is neither.
    """
    if is_reparse_point(path) or not path.is_file():
        raise FileLogError(f"{path} is not a file")
    try:
        text = path.read_bytes().decode("utf-8-sig", "surrogatepass")
        if text.startswith(_HEADER):
            return {name: record.sha256 for name, record in _parse(text).items()}

        # sha256sum: the hash, a space, a space or a star, and the path.
        found: dict[str, str] = {}
        for line in filter(None, (item.rstrip("\r") for item in text.split("\n"))):
            digest, name = normalize_sha256(line[:64]), line[66:].replace("\\", "/").removeprefix("./")
            if line[64:65] != " " or line[65:66] not in (" ", "*") or not name:
                raise ValueError(f"this line is not of the form of sha256sum: {line[:100]}")
            found[name] = digest
    except (OSError, ValueError, ChecksumInvalid) as error:
        raise FileLogError(f"{path} cannot be read as a list of files: {error}") from error
    if not found:
        raise FileLogError(f"{path} names no file")
    return found


def compare_published(files: Mapping[str, FileRecord], published: Mapping[str, str], skip: Sequence[str] = ()) -> Difference:
    """Compare what ``scan_app`` read with a published log.

    Parameters
    ----------
    files : mapping of str to FileRecord
        The files as they are.
    published : mapping of str to str
        What ``read_published`` returned.
    skip : sequence of str
        Paths of the log that are left out, with everything below them.

    Returns
    -------
    Difference
        ``extra`` holds the files that the log does not name.
    """
    is_skipped = _skipper(skip)
    wanted = {name_key(path): (path, digest) for path, digest in published.items() if not is_skipped(path)}
    present = {name_key(path): record for path, record in files.items()}
    return Difference(
        tuple(path for key, (path, digest) in wanted.items() if key in present and present[key].sha256 != digest),
        tuple(path for key, (path, _) in wanted.items() if key not in present),
        tuple(path for path in files if name_key(path) not in wanted),
    )


def compare_records(files: Mapping[str, FileRecord], log: Mapping[str, FileRecord], skip: Sequence[str] = ()) -> Difference:
    """Compare what ``scan_app`` read with a log, without reading the files again.

    Parameters
    ----------
    files : mapping of str to FileRecord
        The files as they are.
    log : mapping of str to FileRecord
        The log.
    skip : sequence of str
        Paths of the log that are left out, with everything below them.

    Returns
    -------
    Difference
        Empty when the files are those of the log.
    """
    return compare_published(files, {path: record.sha256 for path, record in log.items()}, skip)


def settled_log(package_path: Path, version: str, skip: Sequence[str]) -> tuple[dict[str, FileRecord] | None, str]:
    """Return the log of a version, made from the receipt of an older gupkg when there is none yet.

    Older versions recorded hashes in ``App.info``. When ``App`` still agrees with them the log is written, and used from then on.

    Parameters
    ----------
    package_path : Path
        The package root.
    version : str
        The version.
    skip : sequence of str
        The paths that are no part of the program.

    Returns
    -------
    tuple
        The log and an empty text; or ``None`` and the reason.

    Raises
    ------
    OSError
        If ``App`` cannot be read or the log cannot be written for another reason than missing rights.
    """
    version_dir, app = package_path / version, package_path / version / "App"
    try:
        log = read_log(version_dir)
    except FileLogError as error:
        return None, str(error)
    if log is not None:
        return log, ""

    # Compare once with the receipt: by its list, or by its one digest, which cannot leave anything out.
    recorded = (read_receipt(package_path, version).data or {}).get("app")
    listed = recorded.get("files") if isinstance(recorded, dict) else None
    if not app.is_dir() or not isinstance(recorded, dict) or not (isinstance(listed, dict) or recorded.get("fingerprint")):
        return None, NO_LOG
    if isinstance(listed, dict):
        changed = Difference(*map(tuple, diff_app(app, {str(key): str(value) for key, value in listed.items()}, skip)))
        if changed:
            return None, f"its files differ from the installed ones ({changed})"
        files = scan_app(app, skip)
    else:
        everything = scan_app(app)
        if aggregate_digest({name: item.sha256 for name, item in everything.items()}) != str(recorded["fingerprint"]).lower():
            # Persisted data changes the digest by right, so nothing follows from a difference then.
            return None, NO_LOG if skip else "its files differ from the installed ones (an older gupkg did not record which)"
        is_skipped = _skipper(skip)
        files = {name: item for name, item in everything.items() if not is_skipped(name)}
    # A user who may only read a system root still gets the comparison; the log is then written by the next run that may.
    with suppress(PermissionError):
        write_log(version_dir, files)
        # It says what was there when App was built, and a younger one would be taken for one with accepted files.
        built = built_at(package_path, version)
        if built is not None:
            os.utime(version_dir / LOG_NAME, (built, built))
    return files, ""


# Why nothing can be said about the files of a version that no gupkg recorded.
NO_LOG = "it has no file list, so gupkg cannot tell whether its files are the installed ones"


def may_have_accepted_files(package_path: Path, package: str, version: str, manifest: Manifest | None) -> bool:
    """Return whether the log of a version may name files that the user changed: ``pkg accept`` of an older gupkg wrote them into it.

    It changed only the log, so the log is then younger than the build that ``App.info`` records. An older ``pkg pack`` wrote the log again
    too, so a version is sometimes suspected without reason; it noted that in ``App.info``, and the note outlives a later unpacking.

    Parameters
    ----------
    package_path : Path
        The package root.
    package, version : str
        The names of the package and the version.
    manifest : Manifest or None
        The definition of the version.

    Returns
    -------
    bool
        ``False`` without a log, without an upstream (then the version is what its files are), for a browser that replaces its own files
        and for gupkg itself.
    """
    if manifest is None or not manifest.source.recoverable or is_disposable(version) or package.casefold() == "gupkg":
        return False
    try:
        listed = os.stat(package_path / version / LOG_NAME).st_mtime
    except FileNotFoundError:
        return False
    built = built_at(package_path, version)
    return built is None or listed > built or "packed" in (read_receipt(package_path, version).data or {})


def same_files(one: Mapping[str, FileRecord] | None, other: Mapping[str, FileRecord] | None, skip: Sequence[str] = ()) -> bool:
    """Return whether two logs name the same files with the same contents; file times do not count.

    Parameters
    ----------
    one, other : mapping of str to FileRecord, optional
        The logs.
    skip : sequence of str
        Paths that are left out on both sides: a log from before ``pkg persist`` still names what is data now.

    Returns
    -------
    bool
        ``False`` when one is missing: then nothing can be said.
    """
    if one is None or other is None:
        return False
    is_skipped = _skipper(skip)
    first, second = ({name_key(path): item.sha256 for path, item in log.items() if not is_skipped(path)} for log in (one, other))
    return first == second


# --- supporting helpers ---


@lru_cache(maxsize=1)
def _upper_case() -> dict[int, str]:
    """Return the characters that have another upper case for NTFS, asked from Windows once; those beyond 16 bits have none."""
    plain = "".join(chr(number) for number in range(0x10000) if not 0xD800 <= number < 0xE000)
    upper = _winapi.LCMapStringEx(_winapi.LOCALE_NAME_INVARIANT, _winapi.LCMAP_UPPERCASE, plain)
    return {ord(one): other for one, other in zip(plain, upper, strict=True) if one != other}


def _parse(text: str) -> dict[str, FileRecord]:
    """Return the records of the text of an ``App.files``; raise ``ValueError`` for another text."""
    # Only a line feed ends a line: a file name may hold the other characters that ``splitlines`` splits at.
    header, *lines, last = text.split("\n")
    if header != _HEADER or last:
        raise ValueError("it is cut off or has an unknown format")
    found = {}
    for line in lines:
        sha256, crc32, size, mtime, name = line.split(" ", 4)
        found[name] = FileRecord(sha256, int(crc32, 16), int(size), int(mtime))
    return found


def _read(path: Path, is_link: bool, progress: WorkProgress) -> FileRecord:
    """Return the record of one file; both checksums come from one reading."""
    if is_link:
        return FileRecord(LINK_MARK, 0, 0, 0)
    digest, crc, size = hashlib.sha256(), 0, 0
    with open(path, "rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
            crc, size = zlib.crc32(chunk, crc), size + len(chunk)
            progress.add(len(chunk))
        mtime = os.fstat(handle.fileno()).st_mtime_ns
    return FileRecord(digest.hexdigest(), crc, size, mtime)


def _skipper(skip: Sequence[str]) -> Callable[[str], bool]:
    """Return a function that tells whether a relative path is one of *skip* or lies below one."""
    return path_matcher(skip)


def _walk(app: Path, skip: Sequence[str]) -> Iterator[tuple[str, Path, bool, int]]:
    """Yield ``(relative path with /, path, is a link, size)`` of every file and link below *app* that *skip* does not name."""
    is_skipped = _skipper(skip)
    stack = [Path(app)]
    progress = WorkProgress("listing files", unit="files")
    while stack:
        for entry in list(os.scandir(stack.pop())):
            path = Path(entry.path)
            relative = path.relative_to(app).as_posix()
            progress.add(1)
            if is_skipped(relative):
                continue
            is_link = is_reparse_point(path)
            if not is_link and entry.is_dir(follow_symlinks=False):
                stack.append(path)
            else:
                yield relative, path, is_link, 0 if is_link else entry.stat(follow_symlinks=False).st_size
    progress.finish()
