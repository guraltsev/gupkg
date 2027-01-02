"""Say where the ``App`` of a version can be made from, in the order in which the places are tried, and try them.

Usage and API
-------------
``find_places(scope, name, version, source, folder=...)`` returns the ``Places`` of one version: first ``src`` of its version folder in the
root, then ``src`` of the same version folder in each local source, then the address or the script of the recipe. In one ``src``,
``App.7z`` comes before a file of the vendor. ``make_app(places, unpack=..., build=...)`` makes ``App`` from the first place that
turns out to be good. Everybody who installs, rebuilds, plans, repairs or cleans asks this module.

Implementation Approach
-----------------------
Finding reads only small files: definitions, file lists and notes. So a plan costs nothing, and what an archive or a download really
holds is known only when a run reads it. A place that is refused stays in the list with its reason: a run warns when it gets there,
a plan shows it, and the failure at the end names it. The files of a vendor are looked for one by one (``gupkg.payload.raw_files``), and so
are those of ``[[source.extra]]``: each may come from another place. When one of them is nowhere, only an archive is left.

An ``App.7z`` has no checksum in the recipe. The one in the root was put there by the owner of the root. Any other counts only with its own
file list, and one in a source only when it belongs to this package, because a source knows a package by its folder name alone. A version without
an upstream, or with ``shipped = true``, is what its files are: once the root has their list, only an archive with that list counts. An
elevated run takes an archive of a source only from where standard users cannot write; a file of the vendor is compared with the download
checksum instead, and nobody can change it meanwhile (``gupkg.engine.holding``).

The package gupkg takes no part in this: whoever can write to a folder must not replace the installer.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import takewhile
from pathlib import Path
from typing import TYPE_CHECKING

from ..catalog.local import canonical_path, manifest_text_hash
from ..model.manifest import Source
from ..model.scope import Scope
from ..model.version import ARCHIVE_NAME, MANIFEST_NAME, SRC_NAME
from ..payload import RawFile, archive_of, extra_files, files_in, has_archive, raw_files
from ..report.events import Warning, emit
from ..selfmgmt.elevation import UntrustedLocationError
from ..services.artifact import ArchiveNotFound
from ..services.safepath import is_reparse_point
from ..services.unpack import UnpackError
from ..system.port import Mode
from .filelog import LOG_NAME, FileLogError, FileRecord, read_log, same_files

if TYPE_CHECKING:
    from .appbuild import Populated


# The kinds of places that are tried one by one and not together with their neighbours.
_ALONE = ("archive", "missing")


@dataclass(frozen=True)
class Place:
    """One place that ``App`` can be made from, or that is refused.

    Methods
    -------
    to_data
        Return the facts for ``--json``.

    Attributes
    ----------
    kind : str
        ``archive`` (an ``App.7z``), ``file`` (a file of the vendor in a ``src``), ``address`` or ``script``; ``missing`` stands for
        everything but the archives when a file that the steps need is nowhere, and is always refused.
    path : Path, optional
        The file; ``None`` for an address and a script.
    source : str, optional
        The name of the source that has the file; ``None`` for the root, an address and a script.
    name : str
        The vendor's name of the file, which tells its kind.
    sha256 : str, optional
        The checksum that a ``file`` must have: that of the recipe, or of the note that was made when it was saved.
    refused : str
        Why it cannot be used, naming it; empty when it is tried.
    folder : Path
        Return the version folder of an ``archive``.
    """

    kind: str
    path: Path | None = None
    source: str | None = None
    name: str = ""
    sha256: str | None = None
    refused: str = ""

    @property
    def folder(self) -> Path:
        """Return the version folder of an ``archive``."""
        return self.path.parent.parent if self.path.parent.name == SRC_NAME else self.path.parent

    def to_data(self) -> dict[str, str | None]:
        """Return the facts for ``--json``.

        Returns
        -------
        dict
            The kind, the path as text and the source.
        """
        return {"kind": self.kind, "path": str(self.path) if self.path is not None else None, "source": self.source}


@dataclass(frozen=True)
class Places:
    """The places of one version, in order.

    Methods
    -------
    wanted
        Return the place that an extra file is taken from.
    why_none
        Return why ``App`` cannot be made.

    Attributes
    ----------
    items : tuple of Place
        The places, those that are refused too.
    looked_for : str
        What was looked for in ``src``, for the message when it is nowhere.
    offline : tuple of str
        The sources that are not connected, so that nobody knows what they have.
    extra : dict of str to tuple of Place
        Where each file of ``[[source.extra]]`` can be had, in order. An ``App.7z`` needs none of them.
    damaged : dict of tuple to str
        What could not be used in this run, by its path or address and its download checksum (none for an archive), with the reason. Those
        who read a file add to it, so that nothing large is read twice.
    first : Place or None
        Return the first place that is not refused.
    refusals : tuple of str
        Return why places before the first usable one are passed over.
    """

    items: tuple[Place, ...] = ()
    looked_for: str = ""
    offline: tuple[str, ...] = ()
    extra: dict[str, tuple[Place, ...]] = field(default_factory=dict)
    damaged: dict[tuple[Path | str, str | None], str] = field(default_factory=dict)

    @property
    def first(self) -> Place | None:
        """Return the first place that is not refused."""
        return next((item for item in self.items if not item.refused), None)

    @property
    def refusals(self) -> tuple[str, ...]:
        """Return why places before the first usable one are passed over, also those of the extra files."""
        end = self.items.index(self.first) if self.first is not None else len(self.items)
        extra = self.extra.values() if self.first is not None and self.first.kind != "archive" else ()
        return (*(item.refused for item in self.items[:end]), *(item.refused for found in extra for item in takewhile(lambda item: item.refused, found)))

    def wanted(self, file: str) -> Place:
        """Return the first place of an extra file that is not refused; there is one whenever ``first`` is not an archive.

        Parameters
        ----------
        file : str
            Its name in the recipe.

        Returns
        -------
        Place
            The place.
        """
        return next(item for item in self.extra[file] if not item.refused)

    def why_none(self) -> str:
        """Return why ``App`` cannot be made, naming what is refused and what is not connected.

        Returns
        -------
        str
            Sentences, each with its full stop.
        """
        found = "; ".join(dict.fromkeys(item.refused for item in self.items if item.refused)) or self.looked_for
        return " ".join(f"{text}." for text in (found, self.not_connected) if text)

    @property
    def not_connected(self) -> str:
        """Return the sentence about the sources that are not connected, without its full stop; empty when all are."""
        return f"Not connected, so not asked: {', '.join(self.offline)}" if self.offline else ""


class DamagedArchive(ValueError):
    """Report an ``App.7z`` that cannot be read or does not hold the files of its log."""


class AppNotMade(ArchiveNotFound):
    """Report that no place had what ``App`` is made from; nothing was changed.

    Attributes
    ----------
    reasons : tuple of str
        Why each place was refused.
    first : Exception, optional
        What was wrong with the first place that could be read.
    """

    def __init__(self, message: str, reasons: Sequence[str] = (), first: Exception | None = None) -> None:
        super().__init__(message)
        self.reasons, self.first = tuple(reasons), first


def find_places(
    scope: Scope, name: str, version: str, source: Source, *, folder: Path, recipe: Path | None = None, given: Path | None = None,
    ignore_saved: bool = False, without: Collection[Path] = (), damaged: dict[tuple[Path | str, str | None], str] | None = None, allow_installer: bool = True, only_archives: bool = False,
) -> Places:
    """Return where the ``App`` of a version can be made from, in the order in which the places are tried.

    Parameters
    ----------
    scope : Scope
        The scope of the run, after ``connect_stores``.
    name, version : str
        The package and the version.
    source : Source
        The ``[source]`` of its recipe.
    folder : Path
        The version folder in the root, which need not exist yet.
    recipe : Path, optional
        The folder with the definition and the file list of this version; *folder* when omitted.
    given : Path, optional
        A version folder that the user named by its path. It is asked after the root, and need not be in a source.
    ignore_saved : bool
        Leave out every ``src`` (``--ignore-saved``).
    without : collection of Path
        Version folders that turned out to be unusable in this run.
    damaged : dict of tuple to str, optional
        What could not be used in this run (``Places.damaged``) and is not read again.
    allow_installer : bool
        Whether the settings allow to run a vendor installer; otherwise one in a ``src`` is refused.
    only_archives : bool
        Leave out what the vendor offers, because ``shipped = true`` protects the ``App`` that is there from it.

    Returns
    -------
    Places
        The places. Nothing large was read, so a file may still turn out to be another one.
    """
    # What the recipe itself offers comes last, and is all there is for gupkg itself.
    last = (Place("address"),) if source.download_url is not None else (Place("script"),) if source.script is not None else ()
    last, damaged = () if only_archives else last, damaged if damaged is not None else {}
    if name.casefold() == "gupkg" or ignore_saved:
        extra = {raw.file: _usable((), raw, damaged) for raw in extra_files(source)}
        lacks = [raw.file for raw in extra_files(source) if raw.url is None]
        if lacks:
            # All that is missing is named at once, the main file first.
            lacks = [*([source.file] if source.file is not None and source.download_url is None and source.script is None else []), *lacks]
            last = (Place("missing", refused=f"{name} {version} needs {', '.join(lacks)}, without a download_url, and nothing else may be used here"),)
        return Places(last, f"{name} {version} has no download_url and no script, and nothing else may be used here", extra=extra, damaged=damaged)

    # Each version folder once: a source can be the root itself, or the folder that the user named.
    short, recipe = name.rsplit("/", 1)[-1], recipe or folder
    folders = [(folder, None), *([(given, None)] if given is not None else []), *((store / short / version, scope.source_name(store)) for store in scope.stores)]
    items: list[Place] = []
    extra: dict[str, list[Place]] = {raw.file: [] for raw in extra_files(source)}
    seen: set[str] = set()
    for place, origin in folders:
        if place in without or not place.is_dir() or (known := canonical_path(place)) in seen:
            continue
        seen.add(known)
        if linked := next((item for item in (place.parent, place) if origin is not None and is_reparse_point(item)), None):
            items.append(Place("archive", linked, origin, refused=f"{linked} is a link and is not followed"))
            continue
        items += [replace(item, refused=item.refused or damaged.get((item.path, None), "")) for item in _archives(scope, place, origin, source, recipe, folder)]
        items += _raw(scope, place, origin, source, allow_installer) if not only_archives else []
        for raw in extra_files(source):
            extra[raw.file] += [Place("file", item.path, origin, item.name, item.sha256, item.refused) for item in files_in(place, raw)]
    names = " or ".join((ARCHIVE_NAME, *(raw.file for raw in raw_files(source) if raw.file is not None)))
    stores = ", ".join(str(store) for store in scope.stores)
    where = f"in {folder / SRC_NAME}" + (f", nor for this version in {stores}" if stores else "")

    # Without one of the files for its steps, App can come only from an archive. All that is missing is named at once.
    found = {raw.file: _usable(extra[raw.file], raw, damaged) for raw in extra_files(source)}
    lacks = [file for file, known in found.items() if all(item.refused for item in known)]
    if lacks and not only_archives:
        own = [item for item in items if item.kind == "file"]
        if source.file is not None and not last and all(item.refused for item in own):
            lacks.insert(0, source.file)
        refused = [item.refused for known in (own, *(found[file] for file in found if file in lacks)) for item in known if item.refused]
        absent = [file for file in lacks if not (found[file] if file in found else own)]
        refused += [f"There is no {', no '.join(absent)} {where}"] if absent else []
        items = [*(item for item in items if item.kind == "archive"), *(Place("missing", refused=reason) for reason in refused)]
        last = ()
    offline = tuple(f"{scope.source_name(store)} ({store})" for store in scope.offline_stores)
    return Places((*items, *last), f"There is no {names} {where}", offline, found, damaged)


def make_app(places: Places, *, unpack: Callable[[Place], Populated], build: Callable[[Sequence[Place]], Populated]) -> Populated:
    """Make ``App`` from the first place that turns out to be good; each one that is refused before it gets a warning.

    Parameters
    ----------
    places : Places
        Where to look, in order.
    unpack : callable
        Makes ``App`` from an ``App.7z``. For one that is not good it raises ``DamagedArchive`` or ``UnpackError`` and changes nothing.
    build : callable
        Makes ``App`` from the first good one of the places that it gets, of which only the last can be the address or the script. It raises
        ``AppNotMade`` when there is none (``gupkg.engine.appbuild.populate_version``).

    Returns
    -------
    Populated
        What was made, and from which place.

    Raises
    ------
    AppNotMade
        If no place is left, and none had anything that could be read.
    Exception
        What the address or the script raised, or the first bad file. Notes on it name what else was refused and what is not connected.
    """
    left, refused, first = list(places.items), [], None
    while left:
        # The files up to the next archive are tried in one go, because they share the steps of a download.
        group = [left.pop(0)]
        while group[0].kind not in _ALONE and left and left[0].kind not in _ALONE:
            group.append(left.pop(0))
        item = group[0]
        try:
            if item.kind not in _ALONE:
                return build(group)
            if not item.refused:
                return replace(unpack(item), place=item)
            reasons, error = (item.refused,), None
            emit(Warning(item.refused))
        except AppNotMade as nothing:
            reasons, error = nothing.reasons, nothing.first
        except Exception as bad:
            if item.kind != "archive" or not isinstance(bad, (DamagedArchive, UnpackError)):
                _add_notes(bad, refused, places)
                raise
            name_file(bad, item.path)
            places.damaged[item.path, None] = str(bad)
            reasons, error = (str(bad),), bad
            emit(Warning(reasons[0]))
        refused += reasons
        first = first or error

    # The first thing that went wrong is the answer, with the rest as its notes.
    if first is not None:
        _add_notes(first, [reason for reason in refused if str(first) not in reason], places)
        raise first
    raise AppNotMade(places.why_none(), refused)


def name_file(error: Exception, path: Path) -> None:
    """Put the path of a file into the message of its error when it is not there: 7-Zip names a file without its folder, or not at all.

    Parameters
    ----------
    error : Exception
        An error whose text is its first argument, such as ``UnpackError``.
    path : Path
        The file.
    """
    if str(path) not in str(error):
        error.args = (f"{path} cannot be used: {error}",)


def why_foreign(folder: Path, origin: str | None, source: Source, recipe: Path, root: Path) -> str | None:
    """Return why an archive outside the root is not known to have the files of this version, or ``None`` when it is.

    Parameters
    ----------
    folder : Path
        The version folder with the archive.
    origin : str, optional
        The name of its source; ``None`` for a folder that the user named by its path.
    source : Source
        The ``[source]`` of the recipe.
    recipe : Path
        The folder with the definition and the file list of this version.
    root : Path
        The version folder in the root.

    Returns
    -------
    str or None
        The reason, naming the archive.
    """
    archive = archive_of(folder)
    if not (folder / LOG_NAME).is_file() or is_reparse_point(folder / LOG_NAME):
        return f"{archive} is not used: there is no {LOG_NAME} beside its {MANIFEST_NAME}, so nothing says what it should hold"

    # Without an upstream the files are the version, and recipes are often alike. The list in the root says which files they are.
    if source.shipped and (root / LOG_NAME).is_file():
        return None if same_files(log_or_none(folder), log_or_none(root)) else (
            f"{archive} is not used: it has other files than {root / LOG_NAME} names, and nothing but its files says what this version is")
    if origin is None:
        return None
    own = manifest_text_hash(recipe / MANIFEST_NAME)
    if (own is not None and own == manifest_text_hash(folder / MANIFEST_NAME)) or same_files(log_or_none(folder), log_or_none(recipe)):
        return None
    return f"{archive} is not used: the {MANIFEST_NAME} of that folder is another one than that of {recipe}, and its files are not known to be the same"


# --- supporting helpers ---


def _archives(scope: Scope, folder: Path, origin: str | None, source: Source, recipe: Path, root: Path) -> list[Place]:
    """Return the ``App.7z`` of one version folder, when there is one, with the reason if it is refused.

    *recipe* is the folder with the definition of this version, and *root* its version folder in the root, which may not exist yet.
    """
    archive = archive_of(folder)
    if not archive.is_file():
        return []
    reason = "" if has_archive(folder) else f"{archive} is behind a link, which is not followed"
    if not reason and origin is not None:
        try:
            for path in (folder, archive.parent, archive, *(item for item in (folder / MANIFEST_NAME, folder / LOG_NAME) if item.is_file())):
                scope.require_trusted(path, "the source")
        except UntrustedLocationError as error:
            reason = str(error)
    if not reason and folder != root:
        reason = why_foreign(folder, origin, source, recipe, root) or ""
    return [Place("archive", archive, origin, refused=reason)]


def _raw(scope: Scope, folder: Path, origin: str | None, source: Source, allow_installer: bool) -> list[Place]:
    """Return the files of the vendor in the ``src`` of one version folder, each with the reason if it is refused."""
    found = []
    for raw in raw_files(source):
        for item in files_in(folder, raw):
            reason = item.refused
            # A note says that a file did not change since it was saved, and not that the vendor made it.
            if not reason and raw.sha256 is None and (scope.mode is Mode.SYSTEM or source.installer is not None):
                who = "a vendor installer" if source.installer is not None else "an administrator run"
                reason = f"{item.path} is not used: {who} needs the sha256 in {MANIFEST_NAME}"
            if not reason and source.runs_installer and not allow_installer:
                reason = f"{item.path} is not used: it is a vendor installer, and the setting hooks.allow_vendor_installers is false"
            found.append(Place("file", item.path, origin, item.name, item.sha256, reason))
    return found


def _usable(found: Sequence[Place], raw: RawFile, damaged: Mapping[tuple[Path | str, str | None], str]) -> tuple[Place, ...]:
    """Return the places of an extra file, its address last, with those refused that turned out to be bad in this run."""
    places = [*found, *([Place("address", name=raw.url)] if raw.url is not None else [])]
    return tuple(replace(item, refused=item.refused or damaged.get((item.path or item.name, raw.sha256), "")) for item in places)


def log_or_none(folder: Path) -> dict[str, FileRecord] | None:
    """Return the file list of a version folder, or ``None`` when there is none that can be read.

    Parameters
    ----------
    folder : Path
        The version folder.

    Returns
    -------
    dict of str to FileRecord, or None
        The list.
    """
    try:
        return read_log(folder)
    except (OSError, FileLogError):
        return None


def _add_notes(error: BaseException, reasons: Sequence[str], places: Places) -> None:
    """Add to an error what else was refused and which sources are not connected; ``gupkg.engine.errors.describe`` shows it."""
    for text in (*reasons, places.not_connected):
        if text:
            error.add_note(text)
