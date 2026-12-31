"""Say where the files are that the ``App`` of a version can be made from: the folder ``src`` of its version folder.

``App`` is the program. ``src`` holds what it can be made from, and an installation never copies it.

Usage and API
-------------
``archive_of(folder)`` returns the path of the ``App.7z`` of a version folder, ``has_archive(folder)`` whether it is there, and
``certificate_of(folder)`` the path of its certificate.
``drop_empty_src(folder)`` removes a ``src`` that holds nothing any more.

Implementation Approach
-----------------------
Up to gupkg 1.1.28 the archive lay beside ``pkg.toml``. It is still read there and never moved, so every caller asks this module and
none builds the path itself. A link is not followed: an archive behind one does not count.
"""

from __future__ import annotations

from contextlib import suppress
from pathlib import Path

from .model.version import ARCHIVE_NAME, CERTIFICATE_NAME, SRC_NAME
from .services.safepath import is_reparse_point


def archive_of(folder: Path) -> Path:
    """Return where the packed files of a version are, or where they belong when it is not packed.

    Parameters
    ----------
    folder : Path
        The version folder, in a root or in a source.

    Returns
    -------
    Path
        ``src\\App.7z``; the ``App.7z`` beside ``pkg.toml`` only when that is the one that exists.
    """
    archive, old = folder / SRC_NAME / ARCHIVE_NAME, folder / ARCHIVE_NAME
    if not _is_real_file(archive) and _is_real_file(old):
        return old
    return archive


def has_archive(folder: Path) -> bool:
    """Return whether a version folder has its packed files, in a real file that no link leads to.

    Parameters
    ----------
    folder : Path
        The version folder.

    Returns
    -------
    bool
        ``False`` also for an archive behind a link: it may be the one that it would be taken for a copy of.
    """
    return _is_real_file(archive_of(folder))


def certificate_of(folder: Path) -> Path:
    """Return where the certificate of a version's archive is or belongs: beside that archive.

    Parameters
    ----------
    folder : Path
        The version folder.

    Returns
    -------
    Path
        The path of ``App.certificate``.
    """
    return archive_of(folder).with_name(CERTIFICATE_NAME)


def drop_empty_src(folder: Path) -> None:
    """Remove the ``src`` of a version folder when nothing is in it; anything else stays.

    Parameters
    ----------
    folder : Path
        The version folder.
    """
    src = folder / SRC_NAME
    if not is_reparse_point(src):
        with suppress(OSError):
            src.rmdir()


# --- supporting helpers ---


def _is_real_file(path: Path) -> bool:
    """Return whether *path* is a file, and neither it nor its folder is a link."""
    return path.is_file() and not is_reparse_point(path) and not is_reparse_point(path.parent)
