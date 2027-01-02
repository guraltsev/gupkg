"""Say where the files are that the ``App`` of a version can be made from: the folder ``src`` of its version folder.

``App`` is the program. ``src`` holds what it can be made from, and an installation never copies it.

Usage and API
-------------
``archive_of(folder)`` returns the path of the ``App.7z`` of a version folder, ``has_archive(folder)`` whether it is there, and
``certificate_of(folder)`` the path of its certificate.
``drop_empty_src(folder)`` removes a ``src`` that holds nothing any more.
``raw_files(source)`` names the files that a recipe builds ``App`` from, ``extra_files(source)`` those for its steps, ``files_in(folder, raw)`` finds one of them in the ``src`` of one
version folder, and ``read_saved(src)`` reads the notes about downloads that were saved there. ``add_notes(src, notes)`` writes such notes,
``clash(src, notes)`` says whether one that is there contradicts them, and
``name_in_src(raw, name, taken)`` says under which name a download is saved. ``gupkg.engine.places`` puts the folders in order.

Implementation Approach
-----------------------
Up to gupkg 1.1.28 the archive lay beside ``pkg.toml``. It is still read there and never moved, so every caller asks this module and
none builds the path itself. A link is not followed: an archive behind one does not count.

A source may be written by others, so a note is checked like a recipe: a name that could leave ``src`` or that Windows reads otherwise
is refused, and a note never decides more than where a file is and what its vendor called it. No file is hashed here.
"""

from __future__ import annotations

import re
import time
import tomllib
from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .core import write_text_atomic
from .model.manifest import Source, src_name_problem
from .model.version import ARCHIVE_NAME, CERTIFICATE_NAME, SAVED_NAME, SRC_NAME
from .services.safepath import is_reparse_point, safe_file_name
from .tomlio import dumps_tables

# Notes are short; a larger file is none.
_MAX_NOTES_BYTES = 1024 * 1024


@dataclass(frozen=True)
class RawFile:
    """One file that a vendor offers and that a recipe builds ``App`` from.

    Attributes
    ----------
    file : str, optional
        Its path below ``src``, when the recipe names one.
    url : str, optional
        Its address at the vendor.
    sha256 : str, optional
        Its download checksum in the recipe.
    beside : Mapping[str, str]
        The files that have to lie in the same folder, with the SHA-256 of each.
    """

    file: str | None
    url: str | None
    sha256: str | None
    beside: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SavedFile:
    """One note of ``src\\saved.toml``: a download that was saved there.

    Attributes
    ----------
    file : str
        The path below ``src``.
    name : str
        The name that the vendor gave it, by which gupkg decides what kind of file it is.
    url : str
        Where it came from.
    sha256 : str
        The SHA-256 that it had.
    """

    file: str
    name: str
    url: str
    sha256: str


@dataclass(frozen=True)
class SrcFile:
    """A file in a ``src`` that is, or would be, one of the files of a recipe.

    Attributes
    ----------
    path : Path
        The file, or what stands in its way.
    name : str
        Its vendor's name.
    sha256 : str
        The checksum that it must have.
    refused : str
        Why it is not used, naming it; empty when it may be.
    """

    path: Path
    name: str = ""
    sha256: str = ""
    refused: str = ""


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


def raw_files(source: Source) -> tuple[RawFile, ...]:
    """Return the files of a recipe that can lie in a ``src``.

    Parameters
    ----------
    source : Source
        The ``[source]`` of the version.

    Returns
    -------
    tuple of RawFile
        None for a script and for a Git checkout, and for an address that names a file in a source itself.
    """
    url = source.download_url if re.match(r"(https?|file)://", source.download_url or "", re.IGNORECASE) else None
    beside = source.installer.files if source.installer is not None else {}
    if source.kind == "git" or (source.file is None and (url is None or beside)):
        return ()
    return (RawFile(source.file, url, source.sha256, beside),)


def extra_files(source: Source) -> tuple[RawFile, ...]:
    """Return the files of ``[[source.extra]]``, which are looked for like those of ``raw_files``, each by itself.

    Parameters
    ----------
    source : Source
        The ``[source]`` of the version.

    Returns
    -------
    tuple of RawFile
        Each has a name and a checksum.
    """
    return tuple(RawFile(item.file, item.download_url, item.sha256) for item in source.extra)


def files_in(folder: Path, raw: RawFile) -> tuple[SrcFile, ...]:
    """Return the files in the ``src`` of one version folder that are this file of a recipe, best first.

    The file that the recipe names comes before those that a note names, and of those the one that was noted last.

    Parameters
    ----------
    folder : Path
        The version folder, in a root or in a source.
    raw : RawFile
        The file of the recipe.

    Returns
    -------
    tuple of SrcFile
        Files that exist, and the reasons why others are refused. What they hold was not compared with their checksums.
    """
    src, found = folder / SRC_NAME, []
    if not src.is_dir():
        return ()
    if is_reparse_point(src):
        return (SrcFile(src, refused=f"{src} is a link and is not followed"),)
    if raw.file is not None and raw.sha256 is not None and (src / raw.file).is_file():
        beside = [(Path(raw.file).parent / name).as_posix() for name in raw.beside]
        lacks = [name for name in beside if not (src / name).is_file()]
        reason = _link_in(src, (raw.file, *beside)) or (f"{src / raw.file} is there, but beside it is no {', no '.join(lacks)}" if lacks else "")
        found.append(SrcFile(src / raw.file, Path(raw.file).name, raw.sha256, reason))

    # A note counts for the same address and, when the recipe has one, the same checksum.
    if raw.url is not None and (src / SAVED_NAME).is_file():
        saved, problems = read_saved(src)
        found += [SrcFile(src / SAVED_NAME, refused=problem) for problem in problems]
        for note in reversed(saved):
            if note.url == raw.url and raw.sha256 in (None, note.sha256) and note.file != raw.file and (src / note.file).is_file():
                found.append(SrcFile(src / note.file, note.name, note.sha256, _link_in(src, (note.file,))))
    return tuple(found)


def read_saved(src: Path) -> tuple[tuple[SavedFile, ...], tuple[str, ...]]:
    """Read ``saved.toml``, which others may have written.

    Parameters
    ----------
    src : Path
        The ``src`` of a version folder.

    Returns
    -------
    tuple
        The notes, and a message for the file or for each note that cannot be used.
    """
    path = src / SAVED_NAME
    try:
        if is_reparse_point(path):
            return (), (f"{path} is a link and is not followed",)
        if path.stat().st_size > _MAX_NOTES_BYTES:
            return (), (f"{path} is too large for notes about saved files, so it is ignored",)
        rows = tomllib.loads(path.read_text(encoding="utf-8-sig")).get("file", [])
    except (OSError, ValueError, RecursionError) as error:
        return (), (f"{path} cannot be read, so the files that it names are not used: {error}",)
    if not isinstance(rows, list):
        return (), (f"{path} has no [[file]] tables, so it is ignored",)

    # One bad note does not spoil the others.
    notes, problems = [], []
    for number, row in enumerate(rows, 1):
        texts = [row.get(key) if isinstance(row, dict) else None for key in ("file", "name", "url", "sha256")]
        if not all(isinstance(text, str) for text in texts) or not re.fullmatch(r"[0-9A-Fa-f]{64}", texts[3]):
            problems.append(f"{path}: entry {number} is ignored: it needs file, name, url and a sha256 of 64 digits")
        elif problem := src_name_problem(texts[0]):
            problems.append(f"{path}: entry {number} is ignored: {problem}")
        else:
            notes.append(SavedFile(texts[0], safe_file_name(texts[1]), texts[2], texts[3].lower()))
    return tuple(notes), tuple(problems)


def add_notes(src: Path, notes: Iterable[SavedFile]) -> None:
    """Add notes at the end of ``saved.toml``; the text that is there stays as it is, and a note that it has already is written again only when
    another file was noted for its address since: the last one counts.

    Parameters
    ----------
    src : Path
        The ``src`` of a version folder, which exists.
    notes : iterable of SavedFile
        What to note.

    Raises
    ------
    ValueError
        If the file that is there cannot be read or added to, or has an entry for the same file and address with another checksum. It stays as it is.
    OSError
        If it cannot be written.
    """
    path = src / SAVED_NAME
    if is_reparse_point(path):
        raise ValueError(f"{path} is a link; refusing to write through it")
    text = path.read_bytes().decode("utf-8-sig") if path.exists() else ""
    notes = list(notes)
    if problem := clash(src, notes):
        raise ValueError(problem)
    saved = read_saved(src)[0] if text else ()
    known = {(note.file.casefold(), note.url) for note in saved}
    last, wanted = ({note.url: note.file.casefold() for note in items} for items in (saved, notes))
    new = [
        asdict(note) for note in notes
        if (note.file.casefold(), note.url) not in known or wanted[note.url] == note.file.casefold() != last[note.url]
    ]
    if not new:
        return

    # The old text may have comments and entries that this gupkg does not understand.
    text += ("" if not text or text.endswith("\n") else "\n") + ("\n" if text else "") + dumps_tables({"file": new})
    try:
        complete = tomllib.loads(text)["file"][-len(new):] == new
    except (tomllib.TOMLDecodeError, TypeError, KeyError):
        complete = False
    if not complete:
        raise ValueError(f"{path} cannot be added to, because it is no list of saved files; move it away")
    write_text_atomic(path, text)

    # What a run that was stopped while it wrote the notes left behind; a young one may belong to another machine that writes now.
    for left in src.glob(f".{SAVED_NAME}.*.tmp"):
        with suppress(OSError):
            if time.time() - left.stat().st_mtime > 24 * 60 * 60:
                left.unlink()


def clash(src: Path, notes: Iterable[SavedFile]) -> str:
    """Return the message about an entry of ``saved.toml`` that gives a file and address of *notes* another checksum, or an empty text.

    Parameters
    ----------
    src : Path
        The ``src`` of a version folder.
    notes : iterable of SavedFile
        What should be noted.

    Returns
    -------
    str
        The message. With both entries nobody could say which one the file is.
    """
    wanted = {(note.file.casefold(), note.url): note.sha256 for note in notes}
    for note in read_saved(src)[0] if (src / SAVED_NAME).is_file() else ():
        if wanted.get((note.file.casefold(), note.url), note.sha256) != note.sha256:
            return f"{src / SAVED_NAME} says that {note.file} has the SHA-256 {note.sha256}, which is another file; delete that entry if it is wrong"
    return ""


def name_in_src(raw: RawFile, name: str, taken: Iterable[str]) -> str:
    """Return the path below ``src`` under which a download is saved.

    Parameters
    ----------
    raw : RawFile
        The file of the recipe.
    name : str
        The name that the vendor gave it.
    taken : iterable of str
        The paths that other files of the recipe have.

    Returns
    -------
    str
        The name in the recipe if it has one, otherwise the vendor's, with ``vendor-`` before it while gupkg or another file has that name.

    Examples
    --------
    >>> address = RawFile(None, "https://example.org/stable", None)
    >>> name_in_src(address, "app.7Z", ()), name_in_src(address, "a.zip", ["A.zip", "vendor-a.zip"])
    ('vendor-app.7Z', 'vendor-vendor-a.zip')
    """
    if raw.file is not None:
        return raw.file
    used, name = {item.casefold() for item in taken}, safe_file_name(name)
    if src_name_problem(name) is not None:
        name = f"vendor-{name}"
    while name.casefold() in used:
        name = f"vendor-{name}"
    return name


# --- supporting helpers ---


def _link_in(src: Path, names: tuple[str, ...]) -> str:
    """Return the message about the first link on the way from *src* to one of the files, or an empty text."""
    for name in names:
        path = src / name
        while path != src:
            if is_reparse_point(path):
                return f"{path} is a link and is not followed"
            path = path.parent
    return ""


def _is_real_file(path: Path) -> bool:
    """Return whether *path* is a file, and neither it nor its folder is a link."""
    return path.is_file() and not is_reparse_point(path) and not is_reparse_point(path.parent)
