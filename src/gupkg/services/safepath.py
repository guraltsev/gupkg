"""Decide which names and paths from untrusted input may touch the file system.

Archive member names, response file names and package-supplied relative paths all
pass through these checks before any file is created. A name is accepted only when it
is relative, has no drive, stream (``:``), parent (``..``) or reserved device
segment, cannot alias another name on Windows (trailing dot or space, letter case),
and stays inside its root once joined, with no link or junction on the way.

Usage and API
-------------
``check_member_name(name)`` normalises one archive member name and raises
``UnsafePath``. ``check_member_set(names)`` additionally rejects duplicates and
names that collide when Windows folds letter case. ``confine(root, relative)``
joins a relative path to a root and proves that the result is inside the root
without crossing a link. ``safe_file_name(name)`` turns an untrusted file name (a
``Content-Disposition`` value, the last URL segment) into a harmless one.
``is_reparse_point(path)`` and ``remove_tree(path)`` handle links without following
them. ``is_connected(path)`` tells a folder that does not exist yet from one on a
drive that is unplugged.

Implementation Approach
-----------------------
Names are judged as text first, with Windows rules applied on every platform, so a
hostile archive is refused the same way wherever the tests run. Paths already on
disk are judged by ``lstat`` component by component, never by resolving links, so a
planted junction cannot redirect a later write.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
from collections.abc import Iterable
from pathlib import Path

from ..system.hardlink import delete_name

# Windows device names; a file called ``con.txt`` is still the console device.
RESERVED_DEVICE_NAMES = frozenset(
    {"con", "prn", "aux", "nul", "conin$", "conout$"}
    | {f"com{number}" for number in range(1, 10)}
    | {f"lpt{number}" for number in range(1, 10)}
)

# Longest single path segment accepted, in characters.
_MAX_SEGMENT = 255
# Longest whole member name accepted, in characters.
_MAX_PATH_TEXT = 1024
# The Windows file attribute flag that marks links and junctions.
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
# Characters Windows refuses in a file name (and control characters and separators).
_FORBIDDEN_IN_FILE_NAME = re.compile(r'[<>:"|?*\x00-\x1f\\/]')
_LONGEST_FILE_NAME, _EXTENSION = 120, re.compile(r"(\.tar)?\.[^. ]{1,16}$", re.IGNORECASE)


class UnsafePath(ValueError):
    """Report a name or path that must not be used for a file."""


def check_member_name(name: str) -> str:
    """Return the normalised, relative, ``/``-separated form of an archive member name.

    Parameters
    ----------
    name : str
        The member name as stored in the archive. A trailing separator, which marks
        a directory, is allowed and removed.

    Returns
    -------
    str
        The name with ``/`` separators, no empty or ``.`` segments and no trailing
        separator.

    Raises
    ------
    UnsafePath
        If the name is empty, absolute, has a drive or ``:``, a ``..`` segment, a
        control character, a Windows device name, a segment ending in a dot or space,
        or is longer than the supported limits.

    Examples
    --------
    Basic usage:

    >>> check_member_name('bin\\\\tool.exe')
    'bin/tool.exe'
    >>> check_member_name('docs/')
    'docs'
    >>> check_member_name('./a//b')
    'a/b'

    Edge cases:

    >>> check_member_name('../evil')
    Traceback (most recent call last):
        ...
    gupkg.services.safepath.UnsafePath: unsafe member name '../evil': it leaves the destination
    >>> check_member_name('C:/evil')
    Traceback (most recent call last):
        ...
    gupkg.services.safepath.UnsafePath: unsafe member name 'C:/evil': a drive letter or stream marker ':' is not allowed
    >>> check_member_name('NUL.txt')
    Traceback (most recent call last):
        ...
    gupkg.services.safepath.UnsafePath: unsafe member name 'NUL.txt': it uses the reserved device name 'NUL.txt'
    """
    # Reject what no member name may contain before looking at its structure.
    if not name or any(ord(character) < 32 for character in name):
        raise UnsafePath(f"unsafe member name {name!r}: empty or has a control character")
    if len(name) > _MAX_PATH_TEXT:
        raise UnsafePath(f"unsafe member name {name[:40]!r}...: longer than {_MAX_PATH_TEXT} characters")
    if ":" in name:
        raise UnsafePath(f"unsafe member name {name!r}: a drive letter or stream marker ':' is not allowed")
    normal = name.replace("\\", "/")
    if normal.startswith("/"):
        raise UnsafePath(f"unsafe member name {name!r}: it is absolute")

    # Judge every segment on its own: parent steps, device names and names that
    # Windows would silently rewrite.
    segments = [segment for segment in normal.split("/") if segment not in ("", ".")]
    if not segments:
        raise UnsafePath(f"unsafe member name {name!r}: it names no file")
    # Each rule below refuses one way a segment can escape, alias another file or be rewritten.
    for segment in segments:
        if segment == "..":
            raise UnsafePath(f"unsafe member name {name!r}: it leaves the destination")
        if segment.endswith((".", " ")):
            raise UnsafePath(f"unsafe member name {name!r}: a segment ends in a dot or space")
        # Device names are reserved whatever the extension (``nul.txt`` is ``nul``); also bound the length.
        if segment.split(".")[0].rstrip().casefold() in RESERVED_DEVICE_NAMES:
            raise UnsafePath(f"unsafe member name {name!r}: it uses the reserved device name {segment!r}")
        if len(segment) > _MAX_SEGMENT:
            raise UnsafePath(f"unsafe member name {name[:40]!r}...: a segment is longer than {_MAX_SEGMENT}")
        if any(character in segment for character in '<>"|?*'):
            raise UnsafePath(f"unsafe member name {name!r}: a segment has a character Windows refuses")
    return "/".join(segments)


def check_member_set(names: Iterable[str], repeats: bool = True) -> list[str]:
    """Normalise every member name and reject case collisions, and duplicates when *repeats* is false.

    Parameters
    ----------
    names : iterable of str
        Member names of one archive. With ``repeats=True`` an identical name may appear more than
        once (a zip may list a directory entry twice); the zip extractor then creates each file
        exclusively, so a repeated file still fails. With ``repeats=False`` an identical name twice
        is refused here: use it for the file entries of a 7-Zip listing, where nothing else would.

    Returns
    -------
    list of str
        The normalised names in the given order.

    Raises
    ------
    UnsafePath
        If any name is unsafe, two different names fold to the same path on a
        case-insensitive file system, or (with ``repeats=False``) a name repeats.
    """
    # Normalise each name and compare case-folded keys, which is how Windows aliases names.
    seen: dict[str, str] = {}
    result: list[str] = []
    for raw in names:
        normal = check_member_name(raw)
        key = normal.casefold()
        previous = seen.get(key)
        # Different spellings of one folded name collide; an identical repeat is allowed only on request.
        if previous is not None and previous != normal:
            raise UnsafePath(f"unsafe archive: {previous!r} and {normal!r} are the same name on Windows")
        if previous is not None and not repeats:
            raise UnsafePath(f"unsafe archive: {normal!r} appears more than once")
        seen[key] = normal
        result.append(normal)
    return result


def is_reparse_point(path: Path) -> bool:
    """Return whether *path* is a symbolic link, junction or other reparse point (it is not followed).

    Parameters
    ----------
    path : Path
        The path to examine; a missing path is not a reparse point.

    Returns
    -------
    bool
        ``True`` when *path* itself is a link, junction or other reparse point.
    """
    try:
        status = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(status.st_mode):
        return True
    return bool(getattr(status, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)


def is_connected(path: Path) -> bool:
    """Return whether the drive or network share that holds *path* is there; *path* itself need not exist.

    Parameters
    ----------
    path : Path
        An absolute path.

    Returns
    -------
    bool
        ``False`` when the drive letter or share is missing, or when a folder on the way is a link to nothing. A drive that is
        mounted in a folder leaves such a link behind when it is unplugged.
    """
    # The nearest thing that is there decides: a folder can be used, a link to nothing cannot.
    nearest = next((folder for folder in (path, *path.parents) if os.path.lexists(folder)), None)
    return nearest is not None and nearest.exists()


def confine(root: Path, relative: str, *, allow_link_leaf: bool = False) -> Path:
    """Join *relative* to *root* and prove the result stays inside it, crossing no link.

    Parameters
    ----------
    root : Path
        An existing directory that confines the result.
    relative : str
        A path from a manifest or archive; ``/`` and ``\\`` both separate segments.
    allow_link_leaf : bool
        Accept a link or junction as the last segment (to remove or rename the link
        itself); a link in any earlier segment is always refused.

    Returns
    -------
    Path
        ``root`` joined with the normalised segments. The path need not exist.

    Raises
    ------
    UnsafePath
        If *relative* is unsafe (see ``check_member_name``), or an existing part of
        the path, below *root*, is a link or junction.
    """
    normal = check_member_name(relative)
    current = Path(root)

    # Walk down one segment at a time with ``lstat`` so a link planted below the
    # root is detected, not followed.
    segments = normal.split("/")
    for position, segment in enumerate(segments):
        current = current / segment
        if is_reparse_point(current) and not (allow_link_leaf and position == len(segments) - 1):
            raise UnsafePath(f"{relative!r} passes through a link or junction at {segment!r}")
    return Path(root).joinpath(*normal.split("/"))


def safe_file_name(name: str, default: str = "download") -> str:
    """Return a harmless file name derived from untrusted text.

    Parameters
    ----------
    name : str
        A name from a header or URL. Directory parts are dropped.
    default : str
        The result when nothing usable remains.

    Returns
    -------
    str
        A single file name without separators, ``:`` or other characters Windows
        refuses, never a reserved device name, never ending in a dot or space, and of
        at most 120 characters. A longer one loses the end of its stem and keeps its extension.

    Examples
    --------
    Basic usage:

    >>> safe_file_name('dir/app-1.0.zip')
    'app-1.0.zip'
    >>> safe_file_name('a:b?.txt')
    'a_b_.txt'

    Edge cases:

    >>> safe_file_name('')
    'download'
    >>> safe_file_name('CON')
    '_CON'
    >>> safe_file_name('..', 'fallback')
    'fallback'
    """
    last = re.split(r"[\\/]", name)[-1]
    cleaned = _FORBIDDEN_IN_FILE_NAME.sub("_", last).strip().rstrip(". ")
    if not cleaned or cleaned in (".", ".."):
        return default
    if cleaned.split(".")[0].rstrip().casefold() in RESERVED_DEVICE_NAMES:
        cleaned = "_" + cleaned
    if len(cleaned) > _LONGEST_FILE_NAME:
        end = _EXTENSION.search(cleaned)
        extension = end[0] if end else ""
        cleaned = cleaned[: _LONGEST_FILE_NAME - len(extension)].rstrip(". ") + extension
    return cleaned


def remove_tree(path: Path) -> None:
    """Delete *path* and everything below it without following any link.

    A link or junction is removed itself and its target is left alone. Read-only
    files are deleted too. Of a file with several names (hard links) only this one goes, and the
    file stays as it is. A missing path is not an error.

    Parameters
    ----------
    path : Path
        The file, folder or link to delete.
    """
    # A link is removed itself, never its target.
    target = Path(path)
    if is_reparse_point(target):
        try:
            os.rmdir(target)
        except OSError:
            os.unlink(target)
        return
    # A missing path is done.
    if not target.exists():
        return
    if target.is_file():
        _delete_file(target)
        return

    # Error handler for ``shutil.rmtree`` that copes with read-only entries and links.
    def _clear_and_retry(function, failed, _error) -> None:
        """Make the failing entry writable and retry the removal ``function`` once."""
        # A link met on the way is removed itself; anything else is made writable and retried.
        if is_reparse_point(Path(failed)):
            try:
                os.rmdir(failed)
            except OSError:
                os.unlink(failed)
            return
        if Path(failed).is_file():
            _delete_file(Path(failed))
            return
        os.chmod(failed, stat.S_IWRITE)
        function(failed)

    # ``shutil.rmtree`` does not recurse into junctions on Windows; the handler
    # covers read-only entries and links met on the way.
    shutil.rmtree(target, onexc=_clear_and_retry)


def _delete_file(path: Path) -> None:
    """Delete a file, also a read-only one. The mark belongs to the file and not to its name, so it stays when the file has another name."""
    try:
        os.unlink(path)
        return
    except PermissionError:
        facts = os.lstat(path)
        if not facts.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY:
            raise
    if facts.st_nlink == 1:
        os.chmod(path, stat.S_IWRITE)
        os.unlink(path)
        return
    delete_name(path)
