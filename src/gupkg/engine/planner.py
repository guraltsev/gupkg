"""Plan one operation on one package as data, without touching the machine (design 13.1 and 13.3).

``plan_install`` serves ``install``, ``update``, ``switch`` and repairs: from the package view, the chosen
version and the effects the version declares it works out what to copy in, whether ``App`` is populated and
from where, whether ``current`` moves, and which integration effects are added, updated, kept and removed
against the install record. ``plan_uninstall``, ``plan_cleanup`` and ``plan_look`` do the same for
the other operations. A plan never contains a tracker step except the look of ``update`` (decision D11).

Usage and API
-------------
Gather the facts (the view, the chosen version with its manifest, the desired effects) and call the matching
``plan_*`` function. The result is an ``InstallPlan`` of ``gupkg.model.plan``; ``plan.to_data()`` is the
``--plan --json`` document. ``diff_effects(recorded, desired)`` is the one place that decides which effects
are added, updated, kept or removed. ``PlanError`` (exit code 2) reports a request that cannot be planned,
such as an ``App`` that is missing with no way to rebuild it.

Implementation Approach
-----------------------
Planning is a pure function of its arguments: it reads no file and calls no ``System`` method, so each rule is
tested on plain data. The rules for an ``App`` without an upstream, or protected by ``shipped = true``, live here: cleanup drops it only when there is
an ``App.7z`` of it, ``--refresh`` replaces it only from one, and an address is used only when it is missing. Facts the plan needs
that only a disk can answer (whether a script's recorded inputs still exist, which receipts there are) are
passed in as ``CleanupFacts``.
"""

from __future__ import annotations

import os
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import cmp_to_key
from pathlib import Path

from ..model.checksum import ChecksumPlan, plan_checksum
from ..model.manifest import APP_MISSING_ERROR, INSTALLER_LABEL, Manifest, Source, invalid_checksum_problem
from ..model.plan import (
    UPDATE_PHASES,
    INSTALL_PHASES,
    OVERWRITE_KINDS,
    CopyIn,
    InstallPlan,
    Phase,
    PlanStep,
    PlannedEffect,
    PopulatePlan,
    Request,
    effect_key,
    normalize_entry,
)
from ..model.scope import Scope, check_supported
from ..model.settings import KEEP_NONE, KEEP_ROOT
from ..model.state import Candidate, Effect, PackageView, VersionState
from ..model.version import ARCHIVE_NAME, command_name, compare_versions, is_own_version
from ..redact import redact_url
from .places import Places

# Process exit status that reports a request which cannot be planned.
EXIT_PLAN = 2


class PlanError(ValueError):
    """Report a request that cannot be planned; the message says what to do instead."""

    exit_code = EXIT_PLAN


class ActiveUnknown(PlanError):
    """Refuse to delete anything of a package while it cannot be told which version is active."""


class CannotBeMade(PlanError):
    """Refuse a version whose ``App`` cannot be made here, which is known before anything is changed."""


class NameConflict(PlanError):
    """Refuse a package that would provide a name another installed package already provides; the stable code is ``name-conflict``.

    Parameters
    ----------
    message : str
        The readable message.
    name : str
        The name that two packages claim.
    packages : 'Sequence[str]'
        The packages that claim the name.
    """

    error_code = "name-conflict"

    def __init__(self, message: str, *, name: str, packages: "Sequence[str]") -> None:
        """Build the message; *name* and *packages* (the packages that claim it) are the details of the failure document."""
        super().__init__(message)
        self.error_details = {"name": name, "packages": list(packages)}


# What a package puts on the machine under a name of its own: a shim or wrapper in ``bin`` (identified by its path), a Start Menu
# shortcut (its path) and an environment variable (scope and name). A ``PATH`` entry is shared by design and is not a name.
_NAME_WORDS = {"shim": "shim", "file": "wrapper", "shortcut": "shortcut", "env": "environment variable"}


@dataclass(frozen=True)
class ProvidedName:
    """One name that an effect provides: its comparison ``key``, its words for a message and where it lives.

    Attributes
    ----------
    key : tuple[str, str]
        The comparison key of the name.
    word : str
        The word that describes the name in a message, such as ``shim``.
    name : str
        The name as written.
    where : str
        Where the name lives (a path or a registry key).
    primary : tuple[str, str] | None
        For a shim's configuration file, the key of the shim itself.
    """

    key: tuple[str, str]
    word: str
    name: str
    where: str
    primary: tuple[str, str] | None = None  # for a shim's configuration file: the key of the shim itself


def provided_names(effects: Sequence[Effect]) -> dict[tuple[str, str], ProvidedName]:
    """Return the names *effects* provide, by comparison key (letter case ignored).

    A shim and a wrapper file share one namespace, the path in ``bin``; a shortcut is its ``.lnk`` path; an environment
    variable is its scope and name. ``path`` effects and everything else provide no name.

    Parameters
    ----------
    effects : sequence of Effect
        The effects of an install record or of a desired install.

    Returns
    -------
    dict
        Each comparison key mapped to the ``ProvidedName`` it identifies.
    """
    # Walk the effects, ignoring those (such as ``path``) that provide no name.
    found: dict[tuple[str, str], ProvidedName] = {}
    for effect in effects:
        word = _NAME_WORDS.get(effect.kind)
        if word is None:
            continue
        # An environment variable is named by its scope and name.
        fields = effect.fields
        if effect.kind == "env":
            scope, name = str(fields.get("scope", "")), str(fields.get("name", ""))
            key = ("env", f"{scope}:{name}".casefold())
            found.setdefault(key, ProvidedName(key, word, name, f"{scope} environment"))
            continue
        # A shim, wrapper or shortcut is named by its path.
        path = str(fields.get("path", ""))
        group = "shortcut" if effect.kind == "shortcut" else "file"
        key = (group, os.path.normcase(os.path.normpath(path)).casefold())
        found.setdefault(key, ProvidedName(key, word, path.rsplit("\\", 1)[-1], path))
        shim_key = key

        # A launcher shim also writes ``<name>.config.toml`` into ``bin``: the same namespace as a wrapper file.
        config = str(fields.get("config", "")) if effect.kind == "shim" else ""
        if config:
            key = ("file", os.path.normcase(os.path.normpath(config)).casefold())
            found.setdefault(key, ProvidedName(key, "shim configuration file", config.rsplit("\\", 1)[-1], config, shim_key))
    return found


class NameIndex:
    """Which installed packages provide each name, built once from the install records and updated one package at a time.

    ``owners(exclude)`` is the read-only view the checks use: the first package (by name, letter case ignored) that provides a
    name and is not *exclude*. Replacing or dropping one package costs only that package's names, so a batch never rescans.

    Parameters
    ----------
    installed : Mapping[str, Sequence[Effect]] | None
        A map from package name to the effects of its install record.

    Methods
    -------
    set
        Record that *package* provides the names of *effects* (replacing what it provided before).
    drop
        Forget the names of *package* (it was uninstalled or has no record).
    owners
        Return the owners of every name for a package named *exclude*, which never owns a name
        against itself.
    """

    def __init__(self, installed: Mapping[str, Sequence[Effect]] | None = None) -> None:
        """Index *installed*, a map from package name to the effects of its install record."""
        self._by_key: dict[tuple[str, str], list[str]] = {}
        self._keys: dict[str, tuple[tuple[str, str], ...]] = {}
        for package, effects in (installed or {}).items():
            self.set(package, effects)

    def set(self, package: str, effects: Sequence[Effect]) -> None:
        """Record that *package* provides the names of *effects* (replacing what it provided before).

        Parameters
        ----------
        package : str
            The package name.
        effects : sequence of Effect
            The effects of its install record.
        """
        self.drop(package)
        keys = tuple(provided_names(effects))
        self._keys[package] = keys
        for key in keys:
            owners = self._by_key.setdefault(key, [])
            owners.append(package)
            owners.sort(key=str.casefold)

    def drop(self, package: str) -> None:
        """Forget the names of *package* (it was uninstalled or has no record).

        Parameters
        ----------
        package : str
            The package name; an unknown package is ignored.
        """
        for key in self._keys.pop(package, ()):
            owners = self._by_key[key]
            owners.remove(package)
            if not owners:
                del self._by_key[key]

    def owners(self, exclude: str) -> "_Owners":
        """Return the owners of every name for a package named *exclude*, which never owns a name against itself.

        Parameters
        ----------
        exclude : str
            The package name to leave out (letter case ignored).

        Returns
        -------
        Mapping
            A read-only map from a name key to the first other package that provides it.
        """
        return _Owners(self._by_key, exclude.casefold())


class _Owners(Mapping):
    """Read-only map from a name key to the package that owns it, leaving out one package."""

    def __init__(self, by_key: Mapping[tuple[str, str], list[str]], exclude: str) -> None:
        self._by_key, self._exclude = by_key, exclude

    def __getitem__(self, key: tuple[str, str]) -> str:
        for package in self._by_key.get(key, ()):
            if package.casefold() != self._exclude:
                return package
        raise KeyError(key)

    def __iter__(self):
        return (key for key in self._by_key if key in self)

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def __bool__(self) -> bool:
        """Return whether any package provides a name (cheap; a name of *exclude* alone still counts and is skipped on lookup)."""
        return bool(self._by_key)


def name_owners(installed: Mapping[str, Sequence[Effect]], *, exclude: str) -> dict[tuple[str, str], str]:
    """Return which installed package provides each name: the recorded effects of every package but *exclude* (letter case ignored).

    The first package (by name) that claims a name owns it.

    Parameters
    ----------
    installed : Mapping
        Maps a package name to the effects of its install record.
    exclude : str
        The package name to leave out.

    Returns
    -------
    dict
        Each name key mapped to its owning package.
    """
    return dict(NameIndex(installed).owners(exclude))


def _refusal(package: str, other: str, item: ProvidedName) -> NameConflict:
    """Return the refusal of *package* for the name *item* that the installed package *other* already provides."""
    return NameConflict(
        f"{package} cannot be installed: it would provide the {item.word} '{item.name}' ({item.where}), which the installed "
        f"package '{other}' already provides. Uninstall '{other}' first, or use a package definition with a different name.",
        name=item.name, packages=(package, other),
    )


def check_names(package: str, desired: Sequence[Effect], owners: Mapping[tuple[str, str], str]) -> None:
    """Refuse *desired* when it provides a name that an installed package listed in *owners* provides.

    Parameters
    ----------
    package : str
        The package that would be installed.
    desired : sequence of Effect
        The effects it would apply.
    owners : Mapping
        Which other installed package provides each name key (``name_owners``).

    Raises
    ------
    NameConflict
        Naming both packages, the name and what to do; nothing has been changed.
    """
    for key, item in provided_names(desired).items():
        other = owners.get(key)
        if other is not None and other.casefold() != package.casefold():
            raise _refusal(package, other, item)


def check_names_between(wanted: Mapping[str, Sequence[Effect]]) -> dict[str, NameConflict]:
    """Find the packages of one command that provide the same name; return the refusal of each package involved.

    The refusal names both packages of the first clash found for each.

    Parameters
    ----------
    wanted : Mapping
        Maps a package name to the effects its operation would apply.

    Returns
    -------
    dict
        Maps each package that clashes to its ``NameConflict``; empty when there is no clash.
    """
    # The first package to claim a name keeps it; a later claim by another package is a clash for both.
    claimed: dict[tuple[str, str], str] = {}
    refused: dict[str, NameConflict] = {}
    for package, effects in wanted.items():
        for key, item in provided_names(effects).items():
            other = claimed.setdefault(key, package)
            if other.casefold() == package.casefold():
                continue
            # Two different packages claim the name: both are refused with the same message.
            error = NameConflict(
                f"{other} and {package} both provide the {item.word} '{item.name}' ({item.where}). Install one of them, or "
                "give one of them a package definition with a different name.",
                name=item.name, packages=(other, package),
            )
            refused.setdefault(other, error)
            refused.setdefault(package, error)
    return refused


def name_key(group: str, path: str) -> tuple[str, str]:
    """Return the comparison key of a path in ``bin`` (*group* ``file``) or of a shortcut (``shortcut``), letter case ignored.

    Parameters
    ----------
    group : str
        ``file`` for a path in ``bin`` or ``shortcut`` for a Start Menu shortcut.
    path : str
        The path to compare.

    Returns
    -------
    tuple of str
        The group and the normalized, case-folded path.
    """
    return group, os.path.normcase(os.path.normpath(path)).casefold()


@dataclass(frozen=True)
class UnownedFile:
    """A file or shortcut that a plan would write over and that no installed package owns; ``kind`` is an ``--overwrite`` kind.

    Attributes
    ----------
    path : str
        The file or shortcut that would be overwritten.
    kind : str
        The ``--overwrite`` kind of the file.
    reason : str
        Why no installed package owns it.
    """

    path: str
    kind: str
    reason: str = ""


class FileExists(PlanError):
    """Refuse a package that would write over a file no installed package owns; the stable code is ``file-exists``.

    Parameters
    ----------
    message : str
        The readable message.
    paths : 'Sequence[str]'
        The files that would be overwritten.
    overwrite : str
        The ``--overwrite`` value that would lift the refusal.
    """

    error_code = "file-exists"

    def __init__(self, message: str, *, paths: "Sequence[str]", overwrite: str) -> None:
        """Build the message; *paths* are the files and *overwrite* the ``--overwrite`` value that would lift the refusal."""
        super().__init__(message)
        self.error_details = {"paths": list(paths), "overwrite": overwrite}


def check_unowned(
    package: str, found: Sequence[UnownedFile], allowed: Sequence[str] = (), *, command: str | None = None,
    verb: str = "installed", state: str = "",
) -> tuple[UnownedFile, ...]:
    """Refuse *found* unless ``--overwrite`` (*allowed*, a list of kinds) lifts it; return the files that will be replaced.

    Each kind lifts only its own files. The message names the exact ``--overwrite`` value that would lift the refusal: the
    kinds already allowed and the kinds still needed.

    Parameters
    ----------
    package : str
        The package that would write the files.
    found : sequence of UnownedFile
        The files no installed package owns.
    allowed : sequence of str
        The ``--overwrite`` kinds the user already allowed.
    command : str, optional
        The command to run instead of "the command again" (``verify --fix`` changes nothing and names the command that
        overwrites).
    verb : str
        The word of "cannot be ...".
    state : str
        A sentence appended to say what state the package is in when the refusal comes after work has started.

    Returns
    -------
    tuple of UnownedFile
        The files that will be replaced.

    Raises
    ------
    FileExists
        Listing every refused path (five at most), nothing has been changed.
    """
    # Every file whose kind is not allowed is refused, with the overwrite value that would lift the refusal.
    refused = [item for item in found if item.kind not in allowed]
    if refused:
        needed = [kind for kind in OVERWRITE_KINDS if kind in allowed or any(item.kind == kind for item in refused)]
        # Build the message pieces: the overwrite value, the shown paths and the reasons.
        value = ",".join(needed)
        many = len(refused) > 1
        shown = ", ".join(f"'{item.path}'" for item in refused[:5]) + (f" and {len(refused) - 5} more" if len(refused) > 5 else "")
        way = f"`{command}{value}`" if command else f"the command again with --overwrite={value}"
        why = "".join(f" '{item.path}': {item.reason}." for item in refused[:5] if item.reason)
        # Refuse, naming the files, the reasons and the command that would lift the refusal.
        raise FileExists(
            f"{package} cannot be {verb}: {shown} already exist{'' if many else 's'} and no installed package owns "
            f"{'them' if many else 'it'}.{why} Move or delete {'those files' if many else 'that file'}, or run {way} to replace "
            f"{'them' if many else 'it'}.{state}",
            paths=[item.path for item in refused], overwrite=value,
        )
    return tuple(found)


class InvalidVersion(PlanError):
    """Report that a version directory is not valid; a malformed declared hash has the stable code ``invalid-checksum``.

    Parameters
    ----------
    message : str
        The readable message.
    version : str
        The version directory that is not valid.
    problems : 'Sequence[str]'
        The problems found in it.
    """

    def __init__(self, message: str, *, version: str, problems: "Sequence[str]") -> None:
        """Build the message; *version* and *problems* decide the error code."""
        super().__init__(message)
        if invalid_checksum_problem(problems):
            self.error_code = "invalid-checksum"
            self.error_details = {"version": version, "field": "source.sha256"}


@dataclass(frozen=True)
class Chosen:
    """The version an operation works on.

    Attributes
    ----------
    candidate : Candidate
        The version and where it comes from (a local directory, a registry pinned version).
    manifest : Manifest
        Its parsed ``pkg.toml``.
    state : VersionState, optional
        The local version directory (the source folder of a distribution), when the version is on disk.
    """

    candidate: Candidate
    manifest: Manifest
    state: VersionState | None = None


@dataclass(frozen=True)
class CleanupFacts:
    """What only a disk can say about a package, for ``plan_cleanup``.

    ``receipts`` are the versions that have a receipt, ``work`` the entries of ``.gupkg\\work``, and
    ``inputs_present`` says per version whether the recorded inputs of a script-populated ``App`` still exist, and
    ``bundled`` names the versions whose directory holds a bundled ``gupkg`` folder. ``work`` lists only the entries old
    enough to remove.

    Attributes
    ----------
    receipts : tuple[str, ...]
        The versions that have a receipt.
    work : tuple[str, ...]
        The entries of the work folder that are old enough to remove.
    inputs_present : Mapping[str, bool]
        Per version, whether the recorded inputs of a script-populated ``App`` still exist.
    bundled : tuple[str, ...]
        The versions whose directory holds a bundled gupkg folder.
    in_sources : Mapping[str, str]
        The versions whose very files a connected source holds, with its name.
    lacking : Mapping[str, tuple[str, ...]]
        Per version, the files of its recipe that no vendor offers and that are in no ``src``, here or in a connected source.
    accepted : frozenset of str
        The versions whose file list may name files that the user changed (``filelog.may_have_accepted_files``).
    young_work : tuple[str, ...]
        The other entries of the work folder.
    saved_as : Mapping[str, str]
        The versions whose files were changed, or may have been, with the folder of the ``VERSION.local.N`` that has them as they are now.
    unasked : str
        The end of a reason to keep an ``App`` that a source could let go: which sources are not connected. Empty when all are.
    """

    receipts: tuple[str, ...] = ()
    work: tuple[str, ...] = ()
    inputs_present: Mapping[str, bool] = field(default_factory=dict)
    bundled: tuple[str, ...] = ()
    in_sources: Mapping[str, str] = field(default_factory=dict)
    lacking: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    accepted: frozenset[str] = frozenset()
    young_work: tuple[str, ...] = ()
    unasked: str = ""
    saved_as: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class CleanupPlan:
    """What ``cleanup`` removes from one package: ``App`` folders, receipts and work entries, and what it keeps.

    Methods
    -------
    to_data
        Return the JSON-ready description of the cleanup.

    Attributes
    ----------
    package : str
        The package name.
    drop_apps : tuple[str, ...]
        The versions whose ``App`` folder is removed.
    kept_apps : tuple[tuple[str, str], ...]
        ``(version, reason)`` pairs for the ``App`` folders that stay.
    drop_receipts : tuple[str, ...]
        The versions whose receipt is removed.
    drop_work : tuple[str, ...]
        The work entries that are removed.
    drop_bundled : tuple[str, ...]
        The versions whose bundled gupkg folder is removed.
    settle : tuple[str, ...]
        The versions whose ``App`` is removed because an ``App.7z`` in the package folder has the same files, which the run reads first: their own, or that
        of the version in ``saved_as``.
    only_in_source : tuple[str, ...]
        Those of ``drop_apps`` that may go only because a connected source has the same files: neither a file in a ``src`` nor the vendor
        would give them back.
    kept_work : tuple[str, ...]
        The work entries that stay, because they changed too short a time ago to be given up.
    told : tuple[str, ...]
        Those of ``kept_apps`` whose reason the user can change, by a command or by connecting a source: the run names them too.
    saved_as : Mapping[str, str]
        ``CleanupFacts.saved_as`` of the versions that lose their ``App``: that folder is the other copy, whatever else there is.
    empty : bool
        Return whether there is nothing to remove.
    """

    package: str
    drop_apps: tuple[str, ...] = ()
    kept_apps: tuple[tuple[str, str], ...] = ()
    drop_receipts: tuple[str, ...] = ()
    drop_work: tuple[str, ...] = ()
    drop_bundled: tuple[str, ...] = ()
    settle: tuple[str, ...] = ()
    only_in_source: tuple[str, ...] = ()
    kept_work: tuple[str, ...] = ()
    told: tuple[str, ...] = ()
    saved_as: Mapping[str, str] = field(default_factory=dict)

    @property
    def empty(self) -> bool:
        """Return whether there is nothing to remove."""
        return not (self.drop_apps or self.drop_receipts or self.drop_work or self.drop_bundled or self.settle)

    def to_data(self) -> dict[str, object]:
        """Return the JSON-ready description of the cleanup.

        Returns
        -------
        dict[str, object]
            The package, the dropped and kept ``App`` folders, receipts, work entries and bundled copies.
        """
        return {
            "package": self.package, "drop_apps": list(self.drop_apps),
            "kept_apps": [{"version": version, "why": why} for version, why in self.kept_apps],
            "drop_receipts": list(self.drop_receipts), "drop_work": list(self.drop_work),
            "drop_bundled": list(self.drop_bundled),
            "settle": list(self.settle), "only_in_source": list(self.only_in_source), "kept_work": list(self.kept_work), "saved_as": dict(self.saved_as),
        }


# ---------------------------------------------------------------------------
# Install, update, switch and repair
# ---------------------------------------------------------------------------


def plan_install(
    request: Request,
    view: PackageView,
    context: Scope,
    chosen: Chosen,
    desired: Sequence[Effect],
    *,
    places: Places,
    notes: Sequence[str] = (),
    copy_in: CopyIn | None = None,
    package_path: Path | None = None,
    url_from: str = "pkg.toml",
    drifted: Collection[tuple[str, ...]] = frozenset(),
    allow_installer: bool = True,
    owners: Mapping[tuple[str, str], str] | None = None,
) -> InstallPlan:
    """Plan an install-like operation: ``install``, ``update``, ``switch`` or a repair.

    Parameters
    ----------
    request : Request
        The request (``refresh`` rebuilds a recoverable ``App``).
    view : PackageView
        The package as it is now (an ``available`` view for a registry-only package).
    context : Scope
        The scope of the run.
    chosen : Chosen
        The version to activate and its manifest.
    desired : sequence of Effect
        The integration effects the version declares for this mode.
    places : Places
        Where ``App`` can be made from (``find_places``).
    notes : sequence of str
        Facts to report (the origin label, what the mode left out).
    copy_in : CopyIn, optional
        A version directory that is copied into the package root before anything else.
    package_path : Path, optional
        The package root when the view has none yet.
    url_from : str
        Where the download URL comes from, reported in the checksum plan.
    drifted : collection of tuple
        The ``effect_key`` of recorded effects that a repair found missing or changed on the machine.
    allow_installer : bool
        The ``hooks.allow_vendor_installers`` setting: whether a version that runs a vendor installer may be populated.
    owners : mapping, optional
        Which other installed package provides each name (``name_owners``); a name the version would provide that another
        package already provides is refused. A download-only update integrates nothing and is not checked.

    Returns
    -------
    InstallPlan
        The plan, with the phases of design 13.1.

    Raises
    ------
    PlanError
        If ``App`` is missing and cannot be rebuilt (``App is missing and no way to recover it.``), or the
        manifest does not support the mode.
    ModeRefused
        If the manifest's ``modes`` lack the scope's mode (the refusal of ``check_supported``).
    NameConflict
        If the version would provide a shim, wrapper, shortcut or environment variable that another installed package provides.
    """
    # Refuse a mode the manifest does not support and, unless only downloading, a clash of names.
    manifest = chosen.manifest
    version = chosen.candidate.version
    check_supported(
        context, manifest.modes, command=request.operation, name=view.name, version=version,
        installed=view.installed.version if view.installed is not None else None,
    )
    if owners and not request.download_only:
        check_names(view.name, desired, owners)
    # Gather the starting facts: where the package lives, what is installed and what the record holds.
    path = package_path or view.path or context.package_dir(view.name)
    previous = view.installed.version if view.installed is not None else None
    record_effects = view.record.effects if view.record is not None else ()

    # How App is obtained and whether anything has to happen.
    populate = plan_populate(
        manifest, chosen.state, places, refresh=request.refresh, url_from=url_from, allow_installer=allow_installer,
    )

    # The integration diff against what the install record says is applied now. An effect that is recorded but
    # known to be missing on the machine (a repair found it) is applied again. A repair (`repair`, or `install` of the
    # installed version) writes every effect the package owns again, so that, say, a shim launcher left by an older gupkg
    # is replaced although it is not drift.
    effects = diff_effects(record_effects, desired)
    rewrite_all = request.operation in ("install", "repair") and previous is not None and previous.casefold() == version.casefold()
    if drifted or rewrite_all:
        effects = tuple(
            PlannedEffect("update", item.effect, item.effect)
            if item.action == "keep" and (rewrite_all or effect_key(item.effect) in drifted) else item
            for item in effects
        )
    # Activate when nothing is installed, the version changes or ``current`` is not valid.
    activating = previous is None or previous.casefold() != version.casefold() or (
        view.local is not None and view.local.current.status != "valid"
    )

    # A download-only update prepares the version and stops: nothing is activated or integrated.
    if request.download_only:
        effects, activating = (), False

    # Assemble the readable phases and the plan record.
    phases = _install_phases(request, view, context, chosen, populate, copy_in, effects, activating, previous, notes)
    return InstallPlan(
        request.operation, view.name, Path(path), context.root, context.mode, version, previous, populate, copy_in,
        effects, phases, tuple(notes), False,
        {"download_only": True} if request.download_only else {},
    )


def plan_populate(
    manifest: Manifest, state: VersionState | None, places: Places, *, refresh: bool, url_from: str, allow_installer: bool = True,
) -> PopulatePlan:
    """Decide how the version's ``App`` is obtained and whether that has to happen now.

    A populated ``App`` stays unless ``refresh`` asks to rebuild it. One with ``shipped = true`` and an upstream is then replaced only
    from an ``App.7z``. A missing ``App`` is made from the first of the *places*, whatever ``shipped`` says.

    Parameters
    ----------
    manifest : Manifest
        The manifest of the chosen version.
    state : VersionState or None
        The local version directory, when the version is on disk.
    places : Places
        Where ``App`` can be made from; only archives when ``shipped = true`` protects the one that is there.
    refresh : bool
        Whether ``--refresh`` asks to rebuild ``App``.
    url_from : str
        Where the download URL comes from, reported in the checksum plan.
    allow_installer : bool
        Whether a vendor installer may be planned.

    Returns
    -------
    PopulatePlan
        How ``App`` is obtained, or why nothing has to happen.

    Raises
    ------
    CannotBeMade
        When ``App`` has to be made and no place has anything to make it from. The message starts with ``App is missing and no way to
        recover it.`` when it is missing, and names what is refused and which sources are not connected.
    """
    # Classify how the App comes about, and what is already there.
    source = manifest.source
    kind = "script" if source.populate == "script" else "shipped" if source.populate == "none" else (
        "git" if source.kind == "git" else "download"
    )
    populated = bool(state is not None and state.populated)
    recoverable, first = source.recoverable, places.first

    # Plan the checksum rules when there is a download, or a saved one, to verify.
    checksum = None
    if source.populate == "download":
        git = source.git
        checksum = plan_checksum(
            source.download_url or source.file, source.sha256, url_from=url_from, commit=git.commit if git else None, git=kind == "git"
        )

    # A populated App is kept; only --refresh rebuilds it. What `shipped` protects against is that the vendor has other files now.
    protected = source.shipped and recoverable and (first is None or first.kind != "archive")
    if populated and (not refresh or protected):
        why = "shipped = true protects the App that is here" if refresh else "App is already populated"
        return replace(_populate_plan(kind, False, why, source, checksum, recoverable, allow_installer), refused=places.refusals)
    if first is None:
        raise CannotBeMade(f"{'The App stays as it is: nothing is here to make it from again.' if populated else APP_MISSING_ERROR} {places.why_none()}")

    # An archive is the finished program: nothing is downloaded, built or run through an installer.
    why = "--refresh rebuilds the App" if populated else "App is missing"
    if first.kind == "archive":
        found = PopulatePlan("packed", True, f"{ARCHIVE_NAME} is unpacked", recoverable=True)
    else:
        found = _populate_plan(kind, True, why, source, checksum, recoverable, allow_installer)
        found = replace(found, extra=tuple(
            {**places.wanted(item.file).to_data(), "file": item.file, "url": item.download_url, "sha256": item.sha256} for item in source.extra
        ))
    return replace(found, place=first.to_data(), refused=places.refusals)


def _populate_plan(
    kind: str, needed: bool, why: str, source: Source, checksum: ChecksumPlan | None, recoverable: bool, allow_installer: bool
) -> PopulatePlan:
    """Build a ``PopulatePlan``; a vendor installer that has to run is refused when the setting forbids it.

    Raises
    ------
    PlanError
        If a vendor installer must run but the setting forbids it or no sha256 is pinned.
    """
    # A vendor installer is code from the vendor: it needs the setting and a pinned checksum.
    installer = source.installer.run if source.runs_installer and kind == "download" else None
    if installer is not None and needed and not allow_installer:
        raise CannotBeMade(
            f"This version {INSTALLER_LABEL} ([source.installer]), and the setting hooks.allow_vendor_installers is false; "
            "nothing was installed."
        )
    # An installer that must run needs a pinned sha256 as well.
    if installer is not None and needed and (checksum is None or checksum.sha256 != "present"):
        raise PlanError(
            f"This version {INSTALLER_LABEL} ([source.installer]) and pins no sha256. A vendor installer runs only from a "
            "download that matches a pinned sha256 (--skip-checksum does not apply to it); pin one with `gupkg pkg pin`. "
            "Nothing was installed."
        )
    return PopulatePlan(kind, needed, why, source.download_url, checksum, source.script, recoverable, installer)


def diff_effects(recorded: Sequence[Effect], desired: Sequence[Effect]) -> tuple[PlannedEffect, ...]:
    """Diff the desired effects against the install record.

    Parameters
    ----------
    recorded : sequence of Effect
        The effects the install record says are applied.
    desired : sequence of Effect
        The effects the chosen version declares.

    Returns
    -------
    tuple of PlannedEffect
        ``add`` for a new effect, ``update`` for one with the same identity and other fields, ``keep`` for an
        identical one (the recorded effect is kept, so facts such as ``added`` survive) and ``remove`` for a
        recorded effect that is no longer wanted. Removals come last.
    """
    # Compare by identity: new, changed and identical desired effects first, then recorded effects no longer wanted.
    before = {effect_key(item): item for item in recorded}
    wanted: dict[tuple[str, ...], Effect] = {}
    result: list[PlannedEffect] = []
    # Classify each desired effect against the record.
    for item in desired:
        key = effect_key(item)
        wanted[key] = item
        old = before.get(key)
        if old is None:
            result.append(PlannedEffect("add", item))
        elif _comparable(old) == _comparable(item):
            result.append(PlannedEffect("keep", old))
        else:
            result.append(PlannedEffect("update", item, old))
    # Recorded effects that are no longer wanted come last, as removals.
    for key, old in before.items():
        if key not in wanted:
            result.append(PlannedEffect("remove", old, old))
    return tuple(result)


def _comparable(effect: Effect) -> tuple[str, tuple[tuple[str, str], ...]]:
    """Return the part of an effect that decides whether it changed (the run-time fact ``added`` does not).

    A ``PATH`` entry is compared the way ``PATH`` entries are (case, trailing separator), not as written.
    """
    fields = {key: value for key, value in effect.fields.items() if key != "added"}
    if effect.kind == "path" and "entry" in fields:
        fields["entry"] = normalize_entry(str(fields["entry"]))
    return effect.kind, tuple(sorted((key, repr(value)) for key, value in fields.items()))


def _effect_line(item: PlannedEffect) -> PlanStep:
    """Return the Integrate line of one planned effect."""
    fields = item.effect.fields
    label = str(fields.get("name") or fields.get("entry") or fields.get("path") or "")
    label = label.rsplit("\\", 1)[-1] if item.effect.kind in ("shortcut", "shim", "file") else label
    # The kind of the step draws the mark (+ or -), so the text says only what the mark cannot: an update or an unchanged one.
    suffix = {"add": "", "update": "  updated", "remove": "  stale, removed", "keep": "  unchanged"}[item.action]
    kind = {"add": "add", "update": "add", "remove": "remove", "keep": "info"}[item.action]
    return PlanStep(f"{item.effect.kind}  {label}{suffix}", kind)


def _where(place: Mapping[str, str | None]) -> str:
    """Return the path of a place, with the name of its source."""
    return f"{place['path']}" + (f" (source {place['source']})" if place["source"] is not None else "")


def _keeping(view: PackageView, context: Scope) -> list[PlanStep]:
    """Return the step that says where the downloads are kept (``install.keep_sources``), if they are."""
    place = context.settings["install.keep_sources"]
    if place.casefold() == KEEP_NONE or view.name.casefold() == "gupkg":
        return []
    return [PlanStep("keep what was downloaded in " + ("src of the version folder" if place.casefold() == KEEP_ROOT else f"the source {place}"))]


def _install_phases(
    request: Request,
    view: PackageView,
    context: Scope,
    chosen: Chosen,
    populate: PopulatePlan,
    copy_in: CopyIn | None,
    effects: Sequence[PlannedEffect],
    activating: bool,
    previous: str | None,
    notes: Sequence[str],
) -> tuple[Phase, ...]:
    """Build the phases of an install-like plan, each with its readable steps."""
    # The Resolve phase says what is being moved, where from, in which scope, and any notes.
    version = chosen.candidate.version
    folder_source = context.source_name(chosen.candidate.path.parent.parent) if chosen.candidate.source == "store" else ""
    where = {"local": "version folder in the package", "registry": f"source {chosen.candidate.registry}", "store": f"source {folder_source}"}.get(
        chosen.candidate.source, chosen.candidate.source
    )
    move = f"{view.name}  {previous}  ->  {version}" if previous and previous != version else f"{view.name}  {version}"
    # The scope and the copy are said once by the run header and the log; only the move and the notes are shown to a person.
    resolve = [PlanStep(f"{move} ({where})"), PlanStep(context.describe(), "detail")]
    if copy_in is not None:
        origin = {"distribution": "a distribution folder", "store": f"the source {folder_source}"}.get(copy_in.origin, f"the cache of source {copy_in.registry}")
        resolve.append(PlanStep(f"copy {copy_in.source} into the package root (from {origin})", "detail"))
    resolve.extend(PlanStep(text) for text in notes)

    # Decide which phases have work, and fill the steps of each.
    place = populate.place or {}
    saved = place.get("kind") == "file"
    fetching = populate.needed and (populate.kind == "download" or bool(populate.extra))
    verifying = populate.needed and (populate.kind in ("download", "git") or bool(populate.extra))
    building = populate.needed
    skip = "App is already populated" if not populate.needed else ""
    steps: dict[str, list[PlanStep]] = {name: [] for name in INSTALL_PHASES}
    steps["Resolve"] = resolve
    steps["Fetch"] += [
        PlanStep(f"take {_where(item)}" if item["kind"] == "file" else f"download {item['file']} from {redact_url(item['url'])}") for item in populate.extra
    ]
    if fetching and populate.kind == "download":
        steps["Fetch"].append(PlanStep(f"take {_where(place)}" if saved else f"{'find' if chosen.manifest.source.main_on_drive else 'download'} {populate.url}"))
    steps["Verify"] += [PlanStep(f"download checksum of {item['file']}: {item['sha256']}") for item in populate.extra]
    if verifying and populate.kind != "script":
        steps["Verify"].append(PlanStep(f"download checksum: {populate.checksum.sha256 if populate.checksum else 'n/a'}"))
    # Building the App covers unpacking or running the populate source, then preparing it.
    steps["Unpack"] += [PlanStep(reason) for reason in populate.refused]
    if building:
        verb = {"script": f"run the populate script {populate.script}", "download": "unpack the file" if saved or chosen.manifest.source.main_on_drive else "unpack the download",
                "git": "check out the repository", "packed": f"unpack {_where(place)}"}[populate.kind]
        if populate.kind == "download" and chosen.manifest.source.installer is not None:
            verb = "unpack the installer without running it"
        if populate.installer is not None:
            verb = f"{INSTALLER_LABEL}: {' '.join(populate.installer)}"
        steps["Unpack"].append(PlanStep(verb))
        steps["Prepare"].append(PlanStep("run the prepare steps, rename the finished App into place"))
    # Activation hands over persisted data, then moves ``current``.
    if activating:
        persisted = view.kept.persisted(chosen.manifest)
        if persisted:
            steps["Activate"].append(PlanStep(f"hand over persisted data: {', '.join(persisted)}"))
        steps["Activate"].append(PlanStep(f"switch current to {version}"))
    steps["Integrate"] = [_effect_line(item) for item in effects if item.action != "keep"]
    steps["Finish"] = [PlanStep("write the receipt and the install record")]
    steps["Finish"] += _keeping(view, context) if fetching else []

    # A phase without work is shown as skipped, with the reason.
    skipped_why = {
        "Fetch": (skip or "nothing is downloaded") if not fetching else "",
        "Verify": (skip or "nothing is downloaded") if not verifying else "",
        "Unpack": skip if not building else "",
        "Prepare": skip if not building else "",
        "Activate": ("download only: nothing is activated" if request.download_only else "current already points at this version")
        if not activating else "",
        "Integrate": ("download only: nothing is integrated" if request.download_only else "no effect changes")
        if not steps["Integrate"] else "",
    }
    # One phase per name, in the fixed order.
    return tuple(
        Phase(name, tuple(steps[name]), bool(skipped_why.get(name)), skipped_why.get(name, "")) for name in INSTALL_PHASES
    )


# ---------------------------------------------------------------------------
# Uninstall
# ---------------------------------------------------------------------------


def plan_uninstall(request: Request, view: PackageView, context: Scope) -> InstallPlan:
    """Plan ``uninstall``: remove every recorded effect, then ``current``; ``--purge`` also deletes the package root.

    The version directories (and their ``App`` folders) stay, so the package becomes
    ``local`` again. ``extra`` names what ``--purge`` would delete and which ``App`` folders cannot be rebuilt,
    which is what the confirmation shows.

    Parameters
    ----------
    request : Request
        The request (``purge`` also deletes the package root).
    view : PackageView
        The package as it is now.
    context : Scope
        The scope of the run.

    Returns
    -------
    InstallPlan
        The uninstall plan.

    Raises
    ------
    PlanError
        If there is no package on disk, or its folder or ``current`` cannot be read.
    """
    # An uninstall needs a package on disk; every recorded effect is removed.
    if view.local is None or view.path is None:
        raise PlanError(f"'{view.name}' is not installed")
    if view.local.current.status == "unreadable":
        # ``current`` would stay unnoticed, and a purge could not name everything that it deletes.
        require_known_active(view)
    effects = tuple(PlannedEffect("remove", item, item) for item in (view.record.effects if view.record else ()))
    previous = view.installed.version if view.installed is not None else None

    # What --purge would destroy: the data folder and every App that cannot be rebuilt.
    unrecoverable: list[str] = []
    for state in view.local.versions:
        if (state.populated or state.packed) and state.manifest is not None and not state.manifest.source.recoverable:
            unrecoverable.append(state.name)
    extra: dict[str, object] = {}
    if request.purge:
        packed = [state.name for state in view.local.versions if state.packed]
        extra = {"purge": {"package_root": str(view.path), "data": str(view.path / "data"), "unrecoverable_apps": unrecoverable, "packed": packed}}
    # Describe each phase of the uninstall.
    steps = [
        PlanStep(f"{view.name}: uninstall"),
        PlanStep(context.describe()),
        *([PlanStep("--purge: delete the whole package root including data\\", "remove")] if request.purge else []),
    ]
    # The four phases of an uninstall; Integrate and Activate are skipped when there is nothing to undo.
    phases = (
        Phase("Resolve", tuple(steps)),
        Phase("Integrate", tuple(_effect_line(item) for item in effects), not effects, "no effect is recorded" if not effects else ""),
        Phase("Activate", (PlanStep("remove current", "remove"),), previous is None, "not installed" if previous is None else ""),
        Phase("Finish", (PlanStep("delete the package root" if request.purge else "write the install record"),)),
    )
    # The uninstall plan has no populate or copy-in part.
    return InstallPlan(
        "uninstall", view.name, view.path, context.root, context.mode, previous, previous, None, None, effects, phases,
        (), request.purge, extra,
    )


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------


def plan_cleanup(request: Request, view: PackageView, facts: CleanupFacts) -> CleanupPlan:
    """Plan ``cleanup`` for one package (design 13.3).

    Drops the ``App`` of every old version that has an ``App.7z``, and of recoverable versions that are not ``current`` beyond the
    newest ``keep`` older ones (when nothing is installed, beyond the newest ``keep`` versions); keeps every
    ``App`` without an upstream or protected by ``shipped = true``, every ``App`` of a version newer than ``current`` (an update that ``update --download-only`` prepared; one of the user's own unless ``keep`` is 0), the
    ``App`` of a script-populated version whose inputs are gone (it could not be rebuilt), every ``App`` whose file came from a
    drive, unless each of its files is in a ``src``, and every ``App`` that may have files which the user changed. An old version whose very files a
    source has packed is dropped beyond ``keep`` all the same. One with changed files that a ``VERSION.local.N`` has takes no place among the ``keep``: it is
    dropped like a packed one when that version is in the root, and with ``keep`` 0 when it is in a source. Also drops receipts of versions that no longer
    exist and everything in ``.gupkg\\work``. ``--bundled`` drops bundled gupkg copies of version directories. Nothing in ``src`` goes.

    Parameters
    ----------
    request : Request
        The request (``keep`` and ``bundled``).
    view : PackageView
        The package as it is now.
    facts : CleanupFacts
        What only the disk can say: receipts, work entries, script inputs and bundled copies.

    Returns
    -------
    CleanupPlan
        What to remove and what is kept, with the reasons.

    Raises
    ------
    PlanError
        If there is no package on disk, or it cannot be told which version is active.
    """
    # Cleaning needs a package root.
    if view.local is None:
        raise PlanError(f"'{view.name}' has no package root to clean")
    require_known_active(view)
    # Sort every populated version into "kept, with a reason" or "candidate for dropping".
    current = view.installed.version if view.installed is not None else None
    kept: list[tuple[str, str]] = []
    candidates: list[VersionState] = []
    # Only populated Apps are in question; each is kept for a stated reason or becomes a candidate.
    settle: list[str] = []
    only_in_source: list[str] = []
    told: list[str] = []
    for state in view.local.versions:
        if not state.populated:
            continue
        source, needed = state.manifest.source if state.manifest is not None else None, needs_app(view, state.name)
        is_saved = state.name in facts.saved_as and not needed
        smaller = f"`gupkg pkg pack {command_name(view.name, state.name)}` and `gupkg cleanup {command_name(view.name)}` make it small"
        if current is not None and state.name.casefold() == current.casefold():
            kept.append((state.name, "current"))
        elif source is None:
            kept.append((state.name, "invalid version: kept"))
        # The archive beside it, or that of a version of the user's own here, has the files and takes its space already: App goes whatever `keep` says.
        elif not needed and (state.packed or is_saved and Path(facts.saved_as[state.name]).parent == view.path):
            settle.append(state.name)
        # Changed files are not what a user wants to go back to, so this App takes no place of a good version.
        elif is_saved and request.keep:
            kept.append((state.name, f"its files as they are now are in {facts.saved_as[state.name]}; `gupkg cleanup {command_name(view.name)} --keep 0` deletes this App"))
            told.append(state.name)
            continue
        elif is_saved:
            candidates.append(state)
        elif state.name in facts.accepted and not needed:
            kept.append((state.name, "its file list may name files that you changed; `gupkg verify` says what to do"))
        # An App that cannot be rebuilt (no upstream, or script inputs gone) must never be dropped, nor one that the recipe protects.
        elif not source.recoverable:
            kept.append((state.name, "no upstream: it cannot be made again"))
        elif source.shipped:
            kept.append((state.name, "shipped = true protects it"))
        elif source.populate == "script" and not facts.inputs_present.get(state.name, False):
            kept.append((state.name, "the populate script's inputs are gone"))
        # A drive can be gone for good, and no vendor has the file then. What an installer does when it runs may change, so its file is no copy.
        elif source.on_drive and (source.runs_installer or facts.lacking.get(state.name, source.drive_files)):
            gone = facts.lacking.get(state.name, ())
            what = ", ".join(source.drive_files) if source.vendor_files else "its files"
            kept.append((state.name, f"{what} came from a drive, not from a vendor{f', and no src has {', '.join(gone)}' if gone else ''}; {smaller}"))
        # The vendor may replace a file without saying so. Without a hash nobody would notice that other files came back.
        elif source.populate == "download" and not (source.sha256 or (source.git is not None and source.git.commit)):
            kept.append((state.name, f"no download checksum says that the vendor still has the same file; {smaller}"))
        # A version newer than current is an update that `update --download-only` prepared.
        elif needed:
            kept.append((state.name, "newer than current (an update is ready)"))
        else:
            candidates.append(state)

        # Somewhere else there are the same files: whatever made this App, and whatever its list says, they can come back from there.
        if needed or source is None or not kept or kept[-1][0] != state.name:
            continue
        if state.name in facts.in_sources:
            kept.pop()
            candidates.append(state)
            only_in_source.append(state.name)
            continue
        # It stays. A source that is not connected may have them, and some reasons name a command: both are for the user to change.
        kept[-1] = (state.name, kept[-1][1] + facts.unasked)
        if facts.unasked or "`gupkg " in kept[-1][1]:
            told.append(state.name)

    # Keep the newest `keep` older versions; drop the rest. A version of the user's own that is newer than the active one is no older one
    # and not counted; it goes only when the user wants no other version at all.
    candidates.sort(key=cmp_to_key(lambda left, right: compare_versions(right.name, left.name)))
    newer = [state for state in candidates if current is not None and is_own_version(state.name) and compare_versions(state.name, current) > 0]
    older = [state for state in candidates if state not in newer]
    for state in older[: request.keep]:
        kept.append((state.name, f"one of the {request.keep} newest older versions"))
    if request.keep:
        kept += [(state.name, "newer than current; `--keep 0` drops it") for state in newer]
        newer = []
    # Receipts of vanished versions and bundled copies of existing ones are dropped too.
    drop = tuple(state.name for state in (*newer, *older[request.keep:]))
    existing = {state.name.casefold() for state in view.local.versions}
    receipts = tuple(item for item in facts.receipts if item.casefold() not in existing)
    present = {name.casefold() for name in facts.bundled}
    bundled = tuple(state.name for state in view.local.versions if state.name.casefold() in present) if request.bundled else ()
    return CleanupPlan(view.name, drop, tuple(kept), receipts, facts.work, bundled, tuple(settle),
                       tuple(item for item in only_in_source if item in drop), facts.young_work, tuple(told),
                       {version: folder for version, folder in facts.saved_as.items() if version in (*drop, *settle)})


def from_vendor(source: Source) -> str:
    """Return the words for the files of a recipe that have to come from their vendor again, to follow a list of others; or nothing."""
    return f" and {' and '.join(source.vendor_files)} from its vendor" if source.vendor_files else ""


def require_known_active(view: PackageView) -> None:
    """Refuse to delete anything on the ground that a version is not active, when it cannot be told which one is.

    Parameters
    ----------
    view : PackageView
        The package.

    Raises
    ------
    ActiveUnknown
        If ``current`` is neither a version of the package nor absent, or is absent although the package may be installed.
    """
    if view.unknown_active is None:
        return
    raise ActiveUnknown(f"nothing was deleted, because gupkg cannot tell which version is active ({view.unknown_active}). To go on, {view.way_back}")


def needs_app(view: PackageView, version: str) -> bool:
    """Return whether a version is active, or newer than the active one and next in line for ``update``, which the user's own never is.

    Parameters
    ----------
    view : PackageView
        The package.
    version : str
        The version.

    Returns
    -------
    bool
        ``False`` for every version of a package that is not installed, and for one the user went back from.
    """
    if view.installed is None:
        return False
    order = compare_versions(version, view.installed.version)
    return version.casefold() == view.installed.version.casefold() or (
        order > 0 and not view.kept.holds(version) and not is_own_version(version)
    )


# ---------------------------------------------------------------------------
# Update: look at the vendor, write, prepare, switch
# ---------------------------------------------------------------------------


def plan_look(
    request: Request, view: PackageView, context: Scope, *, tracker_action: str, recipe: str, has_tracker: bool,
    unfinished: str | None = None, problems: Sequence[str] = (),
) -> InstallPlan:
    """Plan ``update`` without asking the vendor (issue 038 §3.1): the recipe, the vendor, the write, the download, the switch.

    Parameters
    ----------
    request : Request
        The request (``check_only``, ``download_only``).
    view : PackageView
        The package (it must be local).
    context : Scope
        The scope of the run.
    tracker_action : str
        What happens to the tracker first: ``none``, ``copy``, ``refresh`` or ``keep`` (``Catalog.tracker_sync``).
    recipe : str
        The words that say which recipe is used.
    has_tracker : bool
        Whether there is a recipe to ask the vendor with.
    unfinished : str or None
        The newest local version when it has no ``App``: with nothing newer on offer, it is the one prepared.
    problems : sequence of str
        What ``update`` will pass over and why.

    Returns
    -------
    InstallPlan
        The plan, with the phases of an update. ``--check-only`` skips everything after asking the vendor;
        ``--download-only`` skips the switch.
    """
    # Resolve: what is updated, where, and with which recipe.
    steps: dict[str, list[PlanStep]] = {name: [] for name in UPDATE_PHASES}
    # These steps explain the plan; a run shows them only in its log (the outcome says what was found).
    steps["Resolve"] = [PlanStep(f"{view.name}: look for a new version at the vendor", "detail"), PlanStep(context.describe(), "detail"),
                        PlanStep(recipe, "detail"), *map(PlanStep, problems)]
    if has_tracker and tracker_action in ("copy", "refresh"):
        steps["Resolve"].append(PlanStep(f"{tracker_action} the recipe of source {view.registry.registry} into {view.name}\\_check_updates", "detail"))

    # Track and Write: ask the vendor, then write the newer version (or prepare the newest local one still without App).
    if has_tracker:
        steps["Track"].append(PlanStep("run the recipe's [track] provider; compare with the local versions"))
        steps["Write"].append(PlanStep("render the pinned pkg.toml and write the version directory"))
    elif view.registry is not None and view.registry.versions:
        steps["Track"].append(PlanStep(f"compare the newest version of source {view.registry.registry} with the local versions"))
        steps["Write"].append(PlanStep("copy that version in when it is newer"))
    if context.stores:
        steps["Track"].append(PlanStep(f"look for a newer version in {', '.join(map(str, context.stores))}"))
    if unfinished is not None:
        steps["Track"].append(PlanStep(f"version {unfinished} has no App: with nothing newer on offer, it is the one to download"))

    # Fetch to Prepare: the download is checked against every known hash of its version; then the switch.
    steps["Fetch"] = [PlanStep("download the new version")]
    steps["Verify"] = [PlanStep("the hashes that name this version must agree; with none, the setting checksum.missing decides")]
    steps["Unpack"] = [PlanStep("unpack into a staged App")]
    steps["Prepare"] = [PlanStep("prepare and rename into place")]
    steps["Activate"] = [PlanStep("switch current to the newest prepared version; the old version stays")]
    steps["Integrate"] = [PlanStep("re-apply shortcuts, shims and PATH entries for the new version")]
    steps["Finish"] = [PlanStep("record the result in .gupkg\\state\\track.toml and the receipt")]
    steps["Finish"] += _keeping(view, context)

    # --check-only stops after the vendor answered; --download-only before the switch.
    off: dict[str, str] = {}
    if request.check_only:
        off = {name: "--check-only" for name in UPDATE_PHASES[2:-1]}
    elif request.download_only:
        off = {"Activate": "--download-only", "Integrate": "--download-only"}
    phases = tuple(Phase(name, tuple(steps[name]), name in off, off.get(name, "")) for name in UPDATE_PHASES)

    # Nothing is chosen yet: the vendor decides the version when the run asks it.
    path = view.path or context.package_dir(view.name)
    return InstallPlan(
        "update", view.name, Path(path), context.root, context.mode, None,
        view.installed.version if view.installed else None, None, None, (), phases,
        (), False, {"recipe": recipe, "check_only": request.check_only, "download_only": request.download_only},
    )
