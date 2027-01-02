"""Describe what gupkg knows about one package as immutable data, and derive its status.

A ``PackageView`` joins the facts about a package: the local package root (its version
directories, tracker and ``current``), the install record, the registry entry it follows
and what is installed. ``view.status`` derives the one status shown to users
(``available``, ``local``, ``installed``, ``outdated`` or ``broken``; a version that fails
validation is ``invalid`` on its own), and ``known_candidates(view)`` lists the versions
an install or update may choose from. The module also parses and renders the install
record ``<package>\\.gupkg\\package.toml`` as plain
data. It does no input or output and never looks at a disk.

Usage and API
-------------
``gupkg.catalog`` builds the views; callers consume ``PackageView.status``,
``PackageView.local``, ``PackageView.registry`` and friends. ``parse_install_record(data)``
and ``install_record_to_data(record)`` convert between the TOML data of an install record
and ``InstallRecord``.

Implementation Approach
-----------------------
Every field is a frozen dataclass of plain values, so a view can be compared, cached and
shared between front ends. Facts are collected elsewhere (``gupkg.catalog``); the status
and the candidate list are pure functions of those facts, using the version ordering and
reserved names of ``gupkg.model.version``. A local version directory of the same name as
a registry version always wins over it, because a copy never overwrites (design 5.3).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cmp_to_key
from pathlib import Path
from typing import Any

from .manifest import Manifest
from .version import command_name, compare_versions, is_own_version

# The install modes an install record may name.
MODES = ("system", "user")

# The statuses of design 5.2 that describe a whole package; ``invalid`` belongs to one version.
STATUSES = ("available", "local", "installed", "outdated", "broken")

# The schema number written into every install record.
RECORD_SCHEMA = 1
# A tracker content hash: 64 lower-case hexadecimal digits.
_SHA256 = re.compile(r"[0-9a-f]{64}")


class RecordError(ValueError):
    """Report an install record or ``state.toml`` that is not valid, listing every problem.

    Parameters
    ----------
    problems : str | list[str] | tuple[str, ...]
        One message or a list of messages.
    """

    def __init__(self, problems: str | list[str] | tuple[str, ...]) -> None:
        """Build the error from one message or a list of messages."""
        self.problems = (problems,) if isinstance(problems, str) else tuple(problems)
        super().__init__("; ".join(self.problems))


# ---------------------------------------------------------------------------
# Roots, links and the install record
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Root:
    """The directory that holds the packages of the run (its scope's root).

    Attributes
    ----------
    path : Path
        The root directory.
    """

    path: Path


@dataclass(frozen=True)
class Link:
    """Which registry entry a local package follows, as recorded in its install record.

    With neither ``registry`` nor ``name`` set (and ``unlinked`` false) the package follows
    the entry with its own name (decision D2). ``unlinked`` is the opt-out written by
    ``gupkg link --unlink``. ``revision`` and ``tracker_sha256`` remember which registry
    revision and which tracker content were last copied in.

    Attributes
    ----------
    registry : str | None
        The registry the package follows.
    name : str | None
        The registry entry the package follows.
    revision : str | None
        The registry revision last copied in.
    tracker_sha256 : str | None
        The hash of the tracker last copied in.
    unlinked : bool
        Whether the package opted out of following an entry.
    """

    registry: str | None = None
    name: str | None = None
    revision: str | None = None
    tracker_sha256: str | None = None
    unlinked: bool = False


@dataclass(frozen=True)
class Effect:
    """One integration effect applied by an install (written by the engine, issue 028).

    Attributes
    ----------
    kind : str
        The effect kind, such as ``shim`` or ``shortcut``.
    fields : Mapping[str, Any]
        The effect's fields.
    adopted : bool
        Whether the effect adopted an existing item.
    """

    kind: str
    fields: Mapping[str, Any] = field(default_factory=dict)
    adopted: bool = False


@dataclass(frozen=True)
class InstallRecord:
    """The content of ``<package>\\.gupkg\\package.toml``: mode, link and applied effects.

    Attributes
    ----------
    mode : str | None
        The mode that installed the package.
    link : Link | None
        The registry link.
    effects : tuple[Effect, ...]
        The applied effects.
    """

    mode: str | None = None
    link: Link | None = None
    effects: tuple[Effect, ...] = ()


def _string(table: Mapping[str, Any], key: str, where: str, problems: list[str]) -> str | None:
    """Return a non-empty string value, or ``None`` when absent or wrong (recording the problem)."""
    if key not in table:
        return None
    value = table[key]
    if not isinstance(value, str) or not value.strip():
        problems.append(f"{where}{key} must be a non-empty string")
        return None
    return value


def _check_keys(table: Mapping[str, Any], allowed: tuple[str, ...], where: str, problems: list[str]) -> None:
    """Record every key of *table* that is not in *allowed*."""
    for key in table:
        if key not in allowed:
            problems.append(f"unknown key '{where}{key}'; allowed keys: {', '.join(allowed)}")


def parse_install_record(data: Mapping[str, Any]) -> InstallRecord:
    """Validate the parsed TOML of an install record.

    Parameters
    ----------
    data : mapping
        The parsed ``package.toml`` of a package's ``.gupkg`` folder.

    Returns
    -------
    InstallRecord
        The typed record.

    Raises
    ------
    RecordError
        If the schema, a key or a value is not valid; the error lists every problem.

    Examples
    --------
    Basic usage:

    >>> record = parse_install_record({
    ...     "schema": RECORD_SCHEMA,
    ...     "mode": "user",
    ...     "link": {"registry": "main", "name": "tool"},
    ...     "effect": [{"kind": "shim", "path": "C:/b/tool.cmd"}],
    ... })
    >>> record.mode, record.link.registry
    ('user', 'main')
    >>> [(effect.kind, effect.fields["path"]) for effect in record.effects]
    [('shim', 'C:/b/tool.cmd')]

    Edge cases:

    >>> parse_install_record({"schema": 99, "mode": "bogus"})
    Traceback (most recent call last):
        ...
    gupkg.model.state.RecordError: unsupported install record schema (99); expected 1; mode must be one of system, user
    """
    # Check the top-level keys and schema first; every problem is collected before anything is raised.
    problems: list[str] = []
    _check_keys(data, ("schema", "mode", "link", "effect"), "", problems)
    if data.get("schema") != RECORD_SCHEMA:
        problems.append(f"unsupported install record schema ({data.get('schema', 'missing')!r}); expected {RECORD_SCHEMA}")

    # The install mode that the package was installed with.
    mode = _string(data, "mode", "", problems)
    # An unknown mode is reported and dropped rather than carried forward.
    if mode is not None and mode not in MODES:
        problems.append(f"mode must be one of {', '.join(MODES)}")
        mode = None

    # The link: a followed registry entry, or the opt-out, never both.
    link: Link | None = None
    if "link" in data:
        table = data["link"]
        if not isinstance(table, dict):
            problems.append("link must be a table")
        else:
            # The opt-out flag must be a boolean; the other keys are strings checked below.
            _check_keys(table, ("registry", "name", "revision", "tracker_sha256", "unlinked"), "link.", problems)
            unlinked = table.get("unlinked", False)
            if not isinstance(unlinked, bool):
                problems.append("link.unlinked must be true or false")
                unlinked = False
            # Build the link from its validated strings, then check the combinations.
            link = Link(
                registry=_string(table, "registry", "link.", problems),
                name=_string(table, "name", "link.", problems),
                revision=_string(table, "revision", "link.", problems),
                tracker_sha256=_string(table, "tracker_sha256", "link.", problems),
                unlinked=unlinked,
            )
            # The tracker hash must be well formed, and an opt-out excludes a followed entry.
            if link.tracker_sha256 is not None and not _SHA256.fullmatch(link.tracker_sha256):
                problems.append("link.tracker_sha256 must be 64 lower-case hexadecimal digits")
            if link.unlinked and (link.registry or link.name):
                problems.append("link.unlinked cannot be combined with link.registry or link.name")

    # The applied effects: free-form tables with a kind, kept as written.
    effects: list[Effect] = []
    raw_effects = data.get("effect", [])
    # The effects must be an array of tables.
    if not isinstance(raw_effects, list) or any(not isinstance(item, dict) for item in raw_effects):
        problems.append("effect must be an array of tables ([[effect]])")
        raw_effects = []
    # Every effect needs a kind; its other fields are kept exactly as written.
    for index, item in enumerate(raw_effects):
        kind = item.get("kind")
        if not isinstance(kind, str) or not kind.strip():
            problems.append(f"effect[{index}].kind must be a non-empty string")
            continue
        adopted = item.get("adopted", False)
        if not isinstance(adopted, bool):
            problems.append(f"effect[{index}].adopted must be true or false")
            adopted = False
        # Everything except the two known keys is kept as the effect's fields.
        extra = {key: value for key, value in item.items() if key not in ("kind", "adopted")}
        effects.append(Effect(kind, extra, adopted))
    # Raise one error listing everything that was wrong.
    if problems:
        raise RecordError(problems)
    return InstallRecord(mode, link, tuple(effects))


def install_record_to_data(record: InstallRecord) -> dict[str, Any]:
    """Return the TOML-ready data of an install record.

    Parameters
    ----------
    record : InstallRecord
        The record to write.

    Returns
    -------
    dict
        Plain data for ``gupkg.tomlio``; unset values are left out.

    Examples
    --------
    Basic usage:

    >>> record = parse_install_record({"schema": RECORD_SCHEMA, "mode": "user", "link": {"registry": "main"}})
    >>> install_record_to_data(record)
    {'schema': 1, 'mode': 'user', 'link': {'registry': 'main'}}
    >>> parse_install_record(install_record_to_data(record)) == record
    True
    """
    # Write only what is set, so a round trip through TOML adds nothing.
    data: dict[str, Any] = {"schema": RECORD_SCHEMA}
    if record.mode is not None:
        data["mode"] = record.mode
    # The link keeps only its set strings, plus the opt-out flag when true.
    if record.link is not None:
        link = {
            key: value
            for key, value in (
                # The string fields of the link, in file order.
                ("registry", record.link.registry),
                ("name", record.link.name),
                ("revision", record.link.revision),
                ("tracker_sha256", record.link.tracker_sha256),
            )
            if value is not None
        }
        if record.link.unlinked:
            link["unlinked"] = True
        data["link"] = link
    # Effects keep their free-form fields; ``adopted`` is written only when true.
    if record.effects:
        data["effect"] = [
            {"kind": effect.kind, **({"adopted": True} if effect.adopted else {}), **dict(effect.fields)}
            for effect in record.effects
        ]
    return data


# ---------------------------------------------------------------------------
# Facts about the local package root
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VersionState:
    """One version directory.

    ``pinned`` says that its ``pkg.toml`` is a valid format 2 version manifest (a concrete
    source). ``problems`` is empty exactly when the version is valid; a version with
    problems is ``invalid`` and takes no part in installs and updates.

    Attributes
    ----------
    name : str
        The version name.
    path : Path
        The version directory.
    pinned : bool
        Whether its ``pkg.toml`` is a valid version manifest.
    populated : bool
        Whether ``App`` holds files.
    problems : tuple[str, ...]
        Why the version is invalid, empty when valid.
    manifest : Manifest | None
        The parsed manifest, or ``None``.
    pkg_toml_sha256 : str | None
        The hash of ``pkg.toml``.
    valid : bool
        Return whether the version directory passes validation.
    packed : bool
        Whether ``App.7z`` holds the files of ``App``.
    status : str
        Return ``invalid``, ``available`` (valid, no files yet), ``packed`` or ``populated``.
    """

    name: str
    path: Path
    pinned: bool
    populated: bool
    problems: tuple[str, ...] = ()
    manifest: Manifest | None = None
    pkg_toml_sha256: str | None = None
    packed: bool = False

    @property
    def valid(self) -> bool:
        """Return whether the version directory passes validation."""
        return not self.problems

    @property
    def status(self) -> str:
        """Return ``invalid``, ``available`` (valid, no files yet), ``packed`` or ``populated``."""
        if self.problems:
            return "invalid"
        return "populated" if self.populated else "packed" if self.packed else "available"


def plain_path(path: str) -> str:
    """Return a relative path with ``/`` between its parts and nothing else, so that one file has one spelling.

    Parameters
    ----------
    path : str
        The path as a person wrote it.

    Returns
    -------
    str
        The same path; ``..`` stays, for the code that refuses it.

    Examples
    --------
    >>> plain_path(".\\\\saves//slot 1\\\\")
    'saves/slot 1'
    """
    return "/".join(part for part in path.replace("\\", "/").split("/") if part not in ("", "."))


def path_matcher(paths: Sequence[str]) -> Callable[[str], bool]:
    """Return a function that tells whether a relative path is one of *paths* or lies below one.

    Parameters
    ----------
    paths : sequence of str
        Relative paths. In the last part ``*`` stands for any characters and ``?`` for one.

    Returns
    -------
    callable
        Takes a relative path with ``/``; letter case is ignored, as Windows does.

    Examples
    --------
    >>> is_data = path_matcher(["config", "*.dcp"])
    >>> is_data("config/a.ini"), is_data("My.DCP"), is_data("sub/my.dcp"), is_data("app.exe")
    (True, True, False, False)
    """
    plain = [plain_path(path).casefold() for path in paths if path.strip()]
    exact = tuple(path for path in plain if not is_pattern(path))
    # Windows allows [ and ] in names, so only * and ? are special.
    texts = [re.escape(path).replace(r"\*", "[^/]*").replace(r"\?", "[^/]") for path in plain if is_pattern(path)]
    pattern = re.compile(f"(?:{'|'.join(texts)})(?:/.*)?", re.DOTALL) if texts else None

    def _matches(path: str) -> bool:
        """Compare one path with the exact paths first, then with the patterns."""
        folded = path.casefold()
        return any(folded == item or folded.startswith(item + "/") for item in exact) or bool(pattern and pattern.fullmatch(folded))

    return _matches


def is_pattern(path: str) -> bool:
    """Return whether *path* has a ``*`` or ``?``, which no Windows file name can have.

    Parameters
    ----------
    path : str
        The path.

    Returns
    -------
    bool
        Whether it stands for several files.
    """
    return "*" in path or "?" in path


class PackageFilesError(ValueError):
    """Report that a package's own list of persisted paths cannot be read, so nothing may be replaced or deleted."""


@dataclass(frozen=True)
class PackageFiles:
    """What the user decided about a package: which paths of ``App`` hold data, and which versions ``update`` leaves alone.

    Methods
    -------
    persisted
        Return the persisted paths of a version.
    holds
        Return whether ``update`` must not go to a version by itself.

    Attributes
    ----------
    persist : tuple[str, ...]
        Paths below ``App`` that hold data in every version.
    left : str | None
        The highest version that the user went back from.
    back_to : str | None
        The version that the user went back to; a new install takes it again.
    superseded : tuple[str, ...]
        Versions with a higher number that are older all the same.
    problem : str | None
        Why the list of persisted paths cannot be used, or ``None``.
    hold_problem : str | None
        Why it is not known what ``update`` leaves alone, or ``None``. No data depends on that.
    """

    persist: tuple[str, ...] = ()
    left: str | None = None
    back_to: str | None = None
    superseded: tuple[str, ...] = ()
    problem: str | None = None
    hold_problem: str | None = None

    def persisted(self, manifest: Manifest | None) -> tuple[str, ...]:
        """Return the persisted paths of the version with *manifest*: its own and those of the package.

        Parameters
        ----------
        manifest : Manifest or None
            The definition of the version.

        Returns
        -------
        tuple of str
            Relative paths with ``/``, each once, none below another one.

        Raises
        ------
        PackageFilesError
            If the files of the package cannot be used: acting without them could lose data.
        """
        if self.problem is not None:
            raise PackageFilesError(self.problem)
        own = manifest.portable.persist if manifest is not None and manifest.portable is not None else ()
        paths = {path.casefold(): path for path in map(plain_path, (*own, *self.persist))}
        return tuple(path for folded, path in paths.items() if not any(folded.startswith(other + "/") for other in paths))

    def holds(self, version: str) -> bool:
        """Return whether ``update`` must not go to *version* by itself.

        Parameters
        ----------
        version : str
            The version.

        Returns
        -------
        bool
            Whether it is superseded, or not higher than the version the user went back from.
        """
        if version.casefold() in (item.casefold() for item in self.superseded):
            return True
        return self.left is not None and compare_versions(version, self.left) <= 0


@dataclass(frozen=True)
class TrackerState:
    """The tracker ``_check_updates``; ``sha256`` is the content hash of the whole directory.

    Attributes
    ----------
    path : Path
        The tracker directory.
    problems : tuple[str, ...]
        Why the tracker is invalid.
    manifest : Manifest | None
        The parsed manifest, or ``None``.
    sha256 : str | None
        The content hash of the directory.
    valid : bool
        Return whether the tracker passes validation.
    """

    path: Path
    problems: tuple[str, ...] = ()
    manifest: Manifest | None = None
    sha256: str | None = None

    @property
    def valid(self) -> bool:
        """Return whether the tracker passes validation."""
        return not self.problems


@dataclass(frozen=True)
class CurrentState:
    """What the ``current`` entry of a package root is.

    ``status`` is ``absent`` (no ``current``), ``valid`` (a junction to a version directory
    of this package root), ``not-a-link``, ``dangling`` (the target is missing),
    ``escapes`` (the target lies outside the package root or is not one of its direct
    children), ``bad-target`` (not a version directory with a ``pkg.toml``) or ``unreadable``
    (Windows could not say, so a version may be active).

    Attributes
    ----------
    status : str
        ``absent``, ``valid``, ``not-a-link``, ``dangling``, ``escapes``, ``bad-target`` or ``unreadable``.
    version : str | None
        The version it points to, when valid.
    target : Path | None
        Where it points.
    problem : str | None
        What is wrong, or ``None``.
    """

    status: str
    version: str | None = None
    target: Path | None = None
    problem: str | None = None


@dataclass(frozen=True)
class LocalState:
    """A package root on disk: version directories (oldest first), tracker and ``current``.

    Methods
    -------
    version
        Return the version directory called *name* (letter case ignored), or ``None``.

    Attributes
    ----------
    path : Path
        The package root.
    versions : tuple[VersionState, ...]
        The version directories, oldest first.
    tracker : TrackerState | None
        The tracker, if any.
    current : CurrentState
        The state of ``current``.
    kept : PackageFiles
        What the user decided about the package.
    valid_versions : tuple[VersionState, ...]
        Return the valid version directories, oldest first.
    """

    path: Path
    versions: tuple[VersionState, ...] = ()
    tracker: TrackerState | None = None
    current: CurrentState = CurrentState("absent")
    kept: PackageFiles = PackageFiles()

    def version(self, name: str) -> VersionState | None:
        """Return the version directory called *name* (letter case ignored), or ``None``.

        Parameters
        ----------
        name : str
            The version name.

        Returns
        -------
        VersionState or None
            The matching version directory, or ``None`` when there is none.
        """
        folded = name.casefold()
        return next((item for item in self.versions if item.name.casefold() == folded), None)

    @property
    def valid_versions(self) -> tuple[VersionState, ...]:
        """Return the valid version directories, oldest first."""
        return tuple(item for item in self.versions if item.valid)


@dataclass(frozen=True)
class InstalledState:
    """The active version of a package whose ``current`` is valid.

    ``drift`` lists install-record effects that the system no longer has, and
    ``unverified`` the effect kinds that could not be verified (both are only filled in
    when the catalog is asked to verify effects).

    Attributes
    ----------
    version : str
        The active version.
    path : Path
        Its directory.
    app_populated : bool
        Whether its ``App`` has files.
    app_problem : str | None
        What is wrong with ``App``, or ``None``.
    effects : tuple[Effect, ...]
        The recorded effects.
    drift : tuple[str, ...]
        Recorded effects the system no longer has.
    unverified : tuple[str, ...]
        Effect kinds that could not be verified.
    """

    version: str
    path: Path
    app_populated: bool
    app_problem: str | None = None
    effects: tuple[Effect, ...] = ()
    drift: tuple[str, ...] = ()
    unverified: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Facts about the registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RegistryVersion:
    """One pinned version of a registry entry, with its fingerprint when the registry publishes one.

    Attributes
    ----------
    name : str
        The version name.
    path : Path
        Its directory in the registry.
    fingerprint : str | None
        The published fingerprint, or ``None``.
    pkg_toml_sha256 : str | None
        The hash of its ``pkg.toml``.
    """

    name: str
    path: Path
    fingerprint: str | None = None
    pkg_toml_sha256: str | None = None


@dataclass(frozen=True)
class RegistryTracker:
    """The tracker of a registry entry; ``sha256`` is the content hash of its directory.

    Attributes
    ----------
    path : Path
        The tracker directory.
    sha256 : str
        Its content hash.
    """

    path: Path
    sha256: str


@dataclass(frozen=True)
class RegistryEntry:
    """One package of a registry: its valid pinned versions (oldest first), tracker and revision.

    Methods
    -------
    version
        Return the pinned version called *name* (letter case ignored), or ``None``.

    Attributes
    ----------
    registry : str
        The registry name.
    name : str
        The package name.
    revision : str | None
        The registry revision.
    path : Path
        The entry directory.
    versions : tuple[RegistryVersion, ...]
        The pinned versions, oldest first.
    tracker : RegistryTracker | None
        The tracker, if any.
    """

    registry: str
    name: str
    revision: str | None
    path: Path
    versions: tuple[RegistryVersion, ...] = ()
    tracker: RegistryTracker | None = None

    def version(self, name: str) -> RegistryVersion | None:
        """Return the pinned version called *name* (letter case ignored), or ``None``.

        Parameters
        ----------
        name : str
            The version name.

        Returns
        -------
        RegistryVersion or None
            The matching pinned version, or ``None`` when there is none.
        """
        folded = name.casefold()
        return next((item for item in self.versions if item.name.casefold() == folded), None)


@dataclass(frozen=True)
class Candidate:
    """A version that an install or update may choose, with where it comes from.

    ``source`` is ``local`` (a version directory in the package root), ``registry`` (a pinned version that would be
    copied in from ``registry``) or ``store`` (a packed version that would be copied in from a store).

    Attributes
    ----------
    version : str
        The version name.
    source : str
        ``local``, ``registry`` or ``store``.
    path : Path
        The directory it comes from.
    registry : str | None
        The registry it comes from, if any.
    fingerprint : str | None
        The published fingerprint, if any.
    """

    version: str
    source: str
    path: Path
    registry: str | None = None
    fingerprint: str | None = None


# ---------------------------------------------------------------------------
# The view
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PackageView:
    """Everything known about one package, built by ``gupkg.catalog.Catalog.describe``.

    Attributes
    ----------
    name : str
        The package name (folder names joined by ``/`` for a package in grouping folders).
    root : Root or None
        The root that holds the package; ``None`` for a registry entry with no local package.
    local : LocalState or None
        The package root on disk, or ``None`` when there is none.
    registry : RegistryEntry or None
        The registry entry the package follows (the same-name entry by default, D2).
    unfollowed : RegistryEntry or None
        The same-name entry of a registry the package opted out of, for display only.
    link : Link or None
        The link of the install record.
    installed : InstalledState or None
        The active version, when ``current`` is valid.
    diverged : tuple of str
        Local versions whose ``pkg.toml`` differs from the followed registry's copy.
    problems : tuple of str
        Problems that make the package ``broken``: an unreadable or missing install record, or a
        recorded mode that is not the run's.
    warnings : tuple of str
        Problems that do not (a link to a registry entry that is missing, for example).
    record : InstallRecord or None
        The parsed install record.
    restriction : str or None
        ``system only`` or ``user only`` for an ``available`` package that the run's mode cannot install (Q14).
    restriction_reason : str or None
        The refusal text that goes with *restriction*.
    maybe_installed : str or None
        Why the package may be in use although ``current`` is missing (``gupkg.catalog.record.why_maybe_installed``).
    path : Path or None
        The package root directory.
    status : str
        The status of design 5.2.
    unknown_active : str or None
        Why it cannot be told which version is active, if so; then nothing may be deleted on the ground that it is not active.
    undecided : str or None
        What to tell about a package that may be installed or not: no fault, but not "not installed" either.
    way_back : str
        What to do then.
    needs_choice : bool
        Whether a plain install may activate another version than the one in use, so a person has to name it.
    """

    name: str
    root: Root | None
    local: LocalState | None
    registry: RegistryEntry | None = None
    unfollowed: RegistryEntry | None = None
    link: Link | None = None
    installed: InstalledState | None = None
    diverged: tuple[str, ...] = ()
    problems: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    record: InstallRecord | None = None
    restriction: str | None = None
    restriction_reason: str | None = None
    maybe_installed: str | None = None

    @property
    def path(self) -> Path | None:
        """Return the package root directory, or ``None`` when there is no local package."""
        return self.local.path if self.local is not None else None

    @property
    def kept(self) -> PackageFiles:
        """Return what the package's ``persist.toml`` and ``hold.toml`` say; nothing when there is no local package yet."""
        return self.local.kept if self.local is not None else PackageFiles()

    @property
    def following(self) -> str | None:
        """Return ``registry/name`` of the entry the package follows, or ``None``."""
        return f"{self.registry.registry}/{self.registry.name}" if self.registry is not None else None

    @property
    def note(self) -> str | None:
        """Return the text shown beside a package that opted out of its same-name registry entry."""
        if self.unfollowed is None:
            return None
        return f"source {self.unfollowed.registry} has the same name (not followed)"

    @property
    def broken_reasons(self) -> tuple[str, ...]:
        """Return why the package is ``broken``: ``current``, the active ``App``, drift or the record."""
        # Collect problems with ``current``, then with the active ``App`` and its drift, then the record's own.
        reasons: list[str] = []
        if self.local is not None:
            current = self.local.current
            if current.status not in ("absent", "valid"):
                reasons.append(current.problem or f"current is {current.status}")
            elif self.maybe_installed is not None and self.record is not None and self.record.effects:
                reasons.append(self.maybe_installed)
        # An installed package is also broken when its active App is missing or its integration drifted.
        if self.installed is not None:
            if not self.installed.app_populated:
                reasons.append(self.installed.app_problem or f"the App of {self.installed.version} is missing or empty")
            reasons.extend(f"drift: {item}" for item in self.installed.drift)
        reasons.extend(self.problems)
        return tuple(reasons)

    @property
    def unknown_active(self) -> str | None:
        """Return why it cannot be told which version is active, or ``None``; a package that is not installed has no active one."""
        if self.local is None or self.local.current.status == "valid":
            return None
        if self.local.current.status != "absent":
            return self.local.current.problem or f"current is {self.local.current.status}"
        return self.maybe_installed or ("; ".join(self.problems) or None if self.record is None else None)

    @property
    def undecided(self) -> str | None:
        """Return the note for a package without ``current`` that may be installed, with both commands; ``None`` when it is known.

        An uninstall of gupkg 1.1.29 and older left nothing that tells the two apart, so this is no fault of the package.
        """
        if self.maybe_installed is None or self.broken_reasons:
            return None
        return f"it is not known whether it is installed ({self.maybe_installed}): {self.way_back}"

    @property
    def way_back(self) -> str:
        """Return what to do when ``unknown_active`` says something: the commands for a package that is used, and for one that is not."""
        if self.local is not None and self.local.current.status == "unreadable":
            return "try again, and restart Windows if it stays so"
        # The command is complete when there is only one version to choose.
        versions = self.local.valid_versions if self.local is not None else ()
        wanted = command_name(self.name, versions[0].name if len(versions) == 1 else "VERSION")
        choose = "" if len(versions) == 1 else " with the version that you use"
        text = f"run `gupkg install {wanted}`{choose}, or `gupkg uninstall {command_name(self.name)}` if you do not use it (that deletes no version)"
        return f"move {self.path / 'current'} away, then {text}" if self.local is not None and self.local.current.status == "not-a-link" else text

    @property
    def needs_choice(self) -> bool:
        """Return whether a plain install may activate another version than the one in use: it is unknown, and there is not exactly one.

        An install takes a local version before any of a source, and never one of the user's own without its number.
        """
        if self.unknown_active is None or self.local is None:
            return False
        return [is_own_version(item.name) for item in self.local.valid_versions] != [False]

    @property
    def status(self) -> str:
        """Return the status of design 5.2: ``available``, ``local``, ``installed``, ``outdated`` or ``broken``.

        A valid ``current`` whose populated active version fails format 2 validation is still
        ``installed``: ``invalid`` belongs to that version alone (design 5.2) and never blocks the package.
        """
        if self.local is None:
            return "available"
        if self.broken_reasons:
            return "broken"
        if self.installed is None:
            return "local"
        return "outdated" if known_candidates(self) else "installed"


def known_candidates(view: PackageView) -> tuple[Candidate, ...]:
    """Return the versions an install or update may choose from, newest first.

    Parameters
    ----------
    view : PackageView
        The package. Nothing is read: a tracker is never run (D11).

    Returns
    -------
    tuple of Candidate
        The valid local version directories (including those written by earlier
        ``update`` runs) and the pinned versions of the followed registry entry.
        A registry version is left out when a local directory of the same name exists,
        because a copy never overwrites. A version of the user's own (``2.0.local.1``) is never
        listed: it is taken only when it is named. For an installed package only versions newer than
        ``current`` are listed. Every pinned version the registry holds is offered (D36).
    """
    local_names = {item.name.casefold() for item in view.local.versions} if view.local is not None else set()
    found: list[Candidate] = []
    if view.local is not None:
        found.extend(Candidate(item.name, "local", item.path) for item in view.local.valid_versions)
    if view.registry is not None:
        found.extend(
            Candidate(item.name, "registry", item.path, view.registry.registry, item.fingerprint)
            for item in view.registry.versions
            if item.name.casefold() not in local_names
        )

    # A version of the user's own is taken only when it is named, wherever it is.
    found = [item for item in found if not is_own_version(item.version)]

    # An installed package only moves forward; ``switch`` is the explicit way back (design 5.3 rule 4).
    if view.installed is not None:
        found = [item for item in found if compare_versions(item.version, view.installed.version) > 0]

    # What the user went back from is no update. A new install takes something newer than it, else what the user went back to.
    if view.local is not None:
        kept = view.local.kept
        free = [item for item in found if not kept.holds(item.version)]
        chosen = [item for item in found if kept.back_to is not None and item.version.casefold() == kept.back_to.casefold()]
        found = free if free or view.installed is not None else chosen or found

    # Newest first; sorting is stable, so a local directory stays ahead of a registry version of the same name.
    found.sort(key=cmp_to_key(lambda left, right: compare_versions(right.version, left.version)))
    return tuple(found)
