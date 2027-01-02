"""Describe what an operation will do as immutable data: requests, effects, phases, plans and results.

An ``InstallPlan`` is the whole answer to "what would ``gupkg install firefox`` do?": the
chosen version, the install mode, whether the population of ``App`` is needed and where its
source comes from, and the integration effects to add, update and remove. The planner builds
it from a package view without touching the machine; the executor runs it; ``--plan --json``
prints ``InstallPlan.to_data()``. The module also defines the typed results the lifecycle
entry points return, so front ends render them and never parse text.

Usage and API
-------------
Build a ``Request`` per target, inspect ``InstallPlan`` fields or ``plan.to_data()``, and
consume ``PackageResult`` and ``BatchResult`` for the outcome. ``effect_key(effect)`` names the identity
of an effect, so two effects with the same key but different fields are an update. ``EFFECT_KINDS``
lists the kinds the install record carries.

Implementation Approach
-----------------------
Everything is a frozen dataclass of plain values. An effect is the ``Effect`` of ``gupkg.model.state``
(the install record's own type), so what the plan declares is exactly what the record stores and
what ``verify`` checks. Effect fields are strings (and booleans) only, so they survive a round trip
through TOML unchanged. The module does no input or output.

Effect kinds and their fields (all paths absolute):

``shortcut``
    ``path`` (the ``.lnk``), ``target``, ``arguments``, ``working_dir``, ``icon_location``, ``description``, and
    ``run_as_admin`` (present, as ``true``, only for a shortcut that asks for the UAC prompt).
``shim``
    ``path`` (the launcher ``.exe``), ``config`` (its ``.config.toml``), ``type``, ``linkage``, ``target``,
    ``arguments``, ``forward_args``, ``elevate``, ``working_dir`` and ``config_sha256``.
``file``
    ``path``, ``content`` and ``sha256`` of a content wrapper (a ``.cmd`` shim).
``env``
    ``scope`` (``system`` or ``user``), ``name``, ``value``.
``path``
    ``scope``, ``entry`` and ``added`` (this install put the entry on ``PATH``); ``shared`` marks the
    ``bin`` folder, which belongs to the mode and is never removed by one package.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..redact import redact_text, redact_url
from .checksum import ChecksumPlan
from .manifest import INSTALLER_LABEL
from .state import Effect

# Every operation a ``Request`` may name.
OPERATIONS = ("install", "update", "switch", "uninstall", "cleanup", "repair", "verify", "link", "pack", "backup", "persist")

# The phases of an install-like plan, in order (design 13.1).
INSTALL_PHASES = ("Resolve", "Fetch", "Verify", "Unpack", "Prepare", "Activate", "Integrate", "Finish")
# The phases of an ``update`` plan, in order: ask the vendor and write the version before the install-like phases.
UPDATE_PHASES = ("Resolve", "Track", "Write", "Fetch", "Verify", "Unpack", "Prepare", "Activate", "Integrate", "Finish")

# The kinds of effect the install record carries and ``verify`` checks.
EFFECT_KINDS = ("shortcut", "shim", "file", "env", "path")

# Exit codes of design 10.1 that results carry.
EXIT_OK = 0  # everything succeeded
EXIT_USER = 2  # a user or configuration error
EXIT_FAILED = 3  # the operation failed
EXIT_INTERNAL = 4  # an internal error


# Exit code when input was needed and declined (a skipped target).
EXIT_INPUT = 5
# Exit code when the package needs a newer gupkg than the one running.
EXIT_NEWER_GUPKG = 6

# What ``--overwrite=KINDS`` may replace: a file in ``bin`` or a Start Menu shortcut that no installed package owns.
OVERWRITE_BIN_FILES = "orphaned-bin-files"  # an unowned file in the ``bin`` folder
OVERWRITE_SHORTCUTS = "orphaned-shortcuts"  # an unowned Start Menu shortcut
# Every kind ``--overwrite`` accepts.
OVERWRITE_KINDS = (OVERWRITE_BIN_FILES, OVERWRITE_SHORTCUTS)


def parse_overwrite(text: str) -> tuple[str, ...]:
    """Return the kinds named by the value of ``--overwrite`` (a comma-separated list).

    Parameters
    ----------
    text : str
        The value of ``--overwrite``.

    Returns
    -------
    tuple of str
        The kinds, in the order given.

    Raises
    ------
    ValueError
        If the value is empty, has an empty item, a duplicate or an unknown kind; the message lists the valid kinds.

    Examples
    --------
    Basic usage:

    >>> parse_overwrite("orphaned-bin-files, orphaned-shortcuts")
    ('orphaned-bin-files', 'orphaned-shortcuts')

    Edge cases:

    >>> parse_overwrite("everything")
    Traceback (most recent call last):
        ...
    ValueError: --overwrite does not know the kind 'everything'; the valid kinds are: orphaned-bin-files, orphaned-shortcuts
    >>> parse_overwrite("orphaned-bin-files,orphaned-bin-files")
    Traceback (most recent call last):
        ...
    ValueError: --overwrite names 'orphaned-bin-files' twice; the valid kinds are: orphaned-bin-files, orphaned-shortcuts
    """
    # Refuse an empty value, then validate the items one by one.
    valid = ", ".join(OVERWRITE_KINDS)
    if not text.strip():
        raise ValueError(f"--overwrite needs the kinds of file to replace, a comma-separated list of: {valid}")
    kinds: list[str] = []
    # Every item must be non-empty, known and unique so a typo is never ignored.
    for item in text.split(","):
        item = item.strip()
        if not item:
            raise ValueError(f"--overwrite has an empty item in '{text}'; the valid kinds are: {valid}")
        if item not in OVERWRITE_KINDS:
            raise ValueError(f"--overwrite does not know the kind '{item}'; the valid kinds are: {valid}")
        if item in kinds:
            raise ValueError(f"--overwrite names '{item}' twice; the valid kinds are: {valid}")
        kinds.append(item)
    return tuple(kinds)


@dataclass(frozen=True)
class Request:
    """Describe one operation on one target.

    Attributes
    ----------
    operation : str
        One of ``OPERATIONS``.
    selector : str
        The target as the user wrote it (``name``, ``name@version``, a path).
    version : str, optional
        The version ``switch`` activates.
    refresh : bool
        ``install --refresh``: rebuild an ``App`` that can be rebuilt.
    ignore_saved : bool
        ``--ignore-saved``: rebuild it from the address or the script, and use no ``src``.
    purge : bool
        ``uninstall --purge``: also delete the package root and its data.
    keep : int
        ``cleanup --keep N``: how many non-current ``App`` folders stay (default one previous).
    bundled : bool
        ``cleanup --bundled``: drop bundled gupkg copies where a launcher would find a gupkg through gupkg-location or PATH.
    check_only : bool
        ``update --check-only``: ask the vendor and report what is newer; write nothing.
    skip : str, optional
        The decision of ``--skip-checksum`` (``gupkg.model.checksum.parse_skip_flag``).
    fix : bool
        ``verify --fix``: re-apply integration and rebuild a missing ``App``.
    download_only : bool
        ``update --download-only``: ask the vendor, write and prepare the newer version, and switch nothing.
    sweep : bool
        ``cleanup`` over every package of a root rather than the packages the user named: a package that another run holds is
        left alone (status ``locked``, not a failure). A package the user names that is busy fails with ``package-busy``.
    link_to : str, optional
        ``link``: the ``registry/name`` entry the package follows from now on (without it the package follows the entry with
        its own name again).
    unlink : bool
        ``link --unlink``: the package follows no registry entry.
    overwrite : tuple of str
        ``--overwrite=KINDS`` of ``install``, ``update``, ``switch`` and repairs: the kinds of unowned file that may be replaced
        (``OVERWRITE_KINDS``).
    refresh_recipe : bool
        ``update --refresh-recipe``: replace the package's own update recipe with the followed registry's, keeping the old one.
    full : bool
        ``verify --files``: read every file of ``App`` rather than only those whose size or time changed.
    paths : tuple of str
        ``persist``: the paths below ``App`` that hold data.
    refresh_definition : bool
        ``install --refresh-definition``: take the correction that the origin of the active version's ``pkg.toml`` has.
    discard_edits : bool
        ``--discard-edits``: do so although the file was edited here.
    against : str, optional
        ``verify --against``: a file list or a list of ``sha256sum`` to compare ``App`` with; empty for the one of a source.
    output : Path, optional
        ``pack -o`` and ``backup --to``: the folder of the source that gets a copy.
    as_version : str, optional
        ``pack --as``: the name of the new version that gets the files, here or with *output* in the source.
    level : str, optional
        ``pack --level``: how hard to compress; the engine's default when omitted.
    try_seconds : int, optional
        ``pack --test``: only try each level on a sample, for so many seconds at most.
    check : bool
        ``pack -o --check``: read a copy that is there already completely.
    move : bool
        ``backup --move``: delete from ``src`` in the root what is in the source then.
    """

    operation: str
    selector: str
    version: str | None = None
    refresh: bool = False
    purge: bool = False
    keep: int = 1
    bundled: bool = False
    check_only: bool = False
    skip: str | None = None
    fix: bool = False
    download_only: bool = False
    sweep: bool = False
    link_to: str | None = None
    unlink: bool = False
    overwrite: tuple[str, ...] = ()
    refresh_recipe: bool = False
    full: bool = False
    paths: tuple[str, ...] = ()
    refresh_definition: bool = False
    discard_edits: bool = False
    against: str | None = None
    output: Path | None = None
    as_version: str | None = None
    level: str | None = None
    try_seconds: int | None = None
    check: bool = False
    ignore_saved: bool = False
    move: bool = False

    def __post_init__(self) -> None:
        """Refuse an operation the engine does not know and a negative or non-integer ``keep``.

        Raises
        ------
        ValueError
            If the operation is unknown or ``keep`` is not a whole number of zero or more.
        """
        if self.operation not in OPERATIONS:
            raise ValueError(f"unknown operation {self.operation!r}; expected one of {', '.join(OPERATIONS)}")
        if isinstance(self.keep, bool) or not isinstance(self.keep, int) or self.keep < 0:
            raise ValueError("keep must be a whole number of zero or more")


def effect_key(effect: Effect) -> tuple[str, ...]:
    """Return what identifies *effect*: same key and different fields means the effect is an update.

    A shortcut, shim or content file is identified by its path (letter case ignored), an environment
    value by scope and name, a ``PATH`` entry by scope and normalised entry.

    Parameters
    ----------
    effect : Effect
        The effect to identify.

    Returns
    -------
    tuple of str
        The identity of the effect: its kind followed by the fields that name it.
    """
    # Environment values and PATH entries are identified by scope and name; the rest by their path.
    fields = effect.fields
    if effect.kind in ("env",):
        return (effect.kind, str(fields.get("scope", "")), str(fields.get("name", "")).casefold())
    if effect.kind == "path":
        return (effect.kind, str(fields.get("scope", "")), normalize_entry(str(fields.get("entry", ""))))
    return (effect.kind, os.path.normcase(os.path.normpath(str(fields.get("path", "")))))


def effect_label(effect: Effect) -> str:
    """Return a short name of an effect for messages, such as ``shortcut Tool.lnk``.

    Parameters
    ----------
    effect : Effect
        The effect to name.

    Returns
    -------
    str
        Its kind, and its name, ``PATH`` entry or file name.
    """
    fields = effect.fields
    name = str(fields.get("name") or fields.get("entry") or fields.get("path") or "")
    return f"{effect.kind} {name.rsplit(chr(92), 1)[-1] if effect.kind in ('shortcut', 'shim', 'file') else name}"


def normalize_entry(entry: str) -> str:
    """Return a ``PATH`` entry in the form used to compare entries: normalised, no trailing separator, lower case.

    Parameters
    ----------
    entry : str
        A folder as it appears on ``PATH``.

    Returns
    -------
    str
        The comparison form of *entry*.
    """
    return os.path.normcase(os.path.normpath(entry)).rstrip("\\/")


@dataclass(frozen=True)
class PlannedEffect:
    """One effect of a plan and what the executor does with it.

    ``action`` is ``add`` (not in the install record), ``update`` (in the record with other fields),
    ``keep`` (identical) or ``remove`` (in the record, no longer wanted). ``previous`` holds the
    recorded effect of an ``update`` or ``remove``.

    Methods
    -------
    to_data
        Return the JSON-ready description used by ``--plan --json``.

    Attributes
    ----------
    action : str
        ``add``, ``update``, ``keep`` or ``remove``.
    effect : Effect
        The effect the plan wants (or the removed one).
    previous : Effect | None
        The recorded effect of an ``update`` or ``remove``.
    """

    action: str
    effect: Effect
    previous: Effect | None = None

    def to_data(self) -> dict[str, Any]:
        """Return the JSON-ready description used by ``--plan --json``.

        Returns
        -------
        dict
            The action, the effect kind and the effect's fields.
        """
        return {"action": self.action, "kind": self.effect.kind, **{key: value for key, value in self.effect.fields.items()}}


@dataclass(frozen=True)
class PlanStep:
    """One readable line of a phase; ``kind`` is ``info``, ``add``, ``remove``, ``ok`` or ``detail`` (the event step kinds).

    ``--plan`` shows every step; a run emits each as a ``Step`` of its kind, and a ``detail`` step reaches only the log files.

    Attributes
    ----------
    text : str
        The readable line.
    kind : str
        ``info``, ``add``, ``remove``, ``ok`` or ``detail``.
    """

    text: str
    kind: str = "info"


@dataclass(frozen=True)
class Phase:
    """One phase of a plan with its steps; a skipped phase says why.

    Methods
    -------
    to_data
        Return the JSON-ready description of the phase.

    Attributes
    ----------
    name : str
        The phase name.
    steps : tuple[PlanStep, ...]
        The readable steps.
    skipped : bool
        Whether the phase is skipped.
    reason : str
        Why it is skipped.
    """

    name: str
    steps: tuple[PlanStep, ...] = ()
    skipped: bool = False
    reason: str = ""

    def to_data(self) -> dict[str, Any]:
        """Return the JSON-ready description of the phase.

        Returns
        -------
        dict
            The name, the skipped flag, the redacted step texts and, when set, the reason.
        """
        data: dict[str, Any] = {"name": self.name, "skipped": self.skipped, "steps": [redact_text(step.text) for step in self.steps]}
        if self.reason:
            data["reason"] = self.reason
        return data


@dataclass(frozen=True)
class PopulatePlan:
    """How the chosen version's ``App`` is obtained, and whether anything has to happen.

    Methods
    -------
    to_data
        Return the JSON-ready description of the population.

    Attributes
    ----------
    kind : str
        ``download``, ``git``, ``script``, ``packed`` (an ``App.7z``) or ``shipped``, which programs read: no upstream.
    needed : bool
        Whether ``App`` is built now: it is missing or empty, or ``--refresh`` rebuilds a recoverable one.
    reason : str
        Why it is (not) needed, for the Resolve phase and the plan output.
    url : str, optional
        The address the built-in download script fetches (the only one: design section 4).
    checksum : ChecksumPlan, optional
        What ``--plan`` reports for the download (``present`` or ``missing``; a malformed declared hash makes the version invalid, so no plan exists).
    script : str, optional
        The custom populate script.
    recoverable : bool
        Whether a missing ``App`` can be rebuilt (a download URL, a git source or a script).
    installer : tuple of str, optional
        The ``[source.installer] run`` arguments when the version runs a vendor installer (labelled ``runs vendor installer``).
    place : Mapping, optional
        Where the files come from when nothing turns out to be wrong with them: ``kind``, ``path`` and ``source``
        (``gupkg.engine.places.Place``). Only when ``App`` is built now.
    refused : tuple of str
        The places before it that are passed over, each with the reason.
    extra : tuple of Mapping
        The same for each file of ``[[source.extra]]``, with its ``file``, ``url`` and ``sha256`` in the recipe.
    """

    kind: str
    needed: bool
    reason: str
    url: str | None = None
    checksum: ChecksumPlan | None = None
    script: str | None = None
    recoverable: bool = False
    installer: tuple[str, ...] | None = None
    place: Mapping[str, str | None] | None = None
    refused: tuple[str, ...] = ()
    extra: tuple[Mapping[str, str | None], ...] = ()

    def to_data(self) -> dict[str, Any]:
        """Return the JSON-ready description of the population.

        Returns
        -------
        dict
            The kind, need and reason, plus the installer, URL, checksum, script, place, refused places and extra files when set.
        """
        # Always-present fields first, then the optional ones that are set.
        data: dict[str, Any] = {"kind": self.kind, "needed": self.needed, "reason": self.reason, "recoverable": self.recoverable}
        if self.installer is not None:
            data["label"] = INSTALLER_LABEL
            data["installer"] = list(self.installer)
        # URLs are redacted so credentials never reach the plan output.
        if self.url is not None:
            data["url"] = redact_url(self.url)
        if self.checksum is not None:
            data["checksum"] = self.checksum.to_data()
        if self.script is not None:
            data["script"] = self.script
        if self.place is not None:
            data["place"] = dict(self.place)
        if self.refused:
            data["refused"] = list(self.refused)
        if self.extra:
            data["extra"] = [{**item, "url": redact_url(item["url"]) if item["url"] is not None else None} for item in self.extra]
        return data


@dataclass(frozen=True)
class CopyIn:
    """A version directory that is copied into the package root before the install.

    ``origin`` is ``registry`` (a pinned version of a followed registry), ``store`` (a packed version of a store),
    ``distribution`` (a folder outside every root, design 21.4) or ``tracker`` (the registry's tracker alone).

    Methods
    -------
    to_data
        Return the JSON-ready description of the copy.

    Attributes
    ----------
    origin : str
        ``registry``, ``store``, ``distribution`` or ``tracker``.
    source : Path
        The folder that is copied.
    registry : str | None
        The registry the copy comes from, if any.
    fingerprint : str | None
        The fingerprint the registry publishes, if any.
    """

    origin: str
    source: Path
    registry: str | None = None
    fingerprint: str | None = None

    def to_data(self) -> dict[str, Any]:
        """Return the JSON-ready description of the copy.

        Returns
        -------
        dict
            The origin, the source folder and, when set, the registry.
        """
        data: dict[str, Any] = {"origin": self.origin, "source": str(self.source)}
        if self.registry is not None:
            data["registry"] = self.registry
        return data


@dataclass(frozen=True)
class InstallPlan:
    """What one operation on one package will do, before it does anything.

    Methods
    -------
    to_data
        Return the JSON-ready plan document of ``--plan --json`` (design 10.4).

    Attributes
    ----------
    operation : str
        The operation the plan serves (``install``, ``update``, ``switch``, ``uninstall``...).
    package : str
        The package name.
    package_path : Path
        The package root (it exists only after a copy-in for a registry-only package).
    root : Path
        The root that holds the package.
    mode : str
        ``system`` or ``user``.
    version : str, optional
        The version the plan activates (or, for ``uninstall``, the active one).
    previous : str, optional
        The version active now, if any.
    populate : PopulatePlan, optional
        The population of ``App``; ``None`` for operations that never populate.
    copy_in : CopyIn, optional
        A version directory to copy into the package root first.
    effects : tuple of PlannedEffect
        The integration diff against the install record.
    phases : tuple of Phase
        The phases in order, each with readable steps.
    notes : tuple of str
        Facts the plan reports (origin label, diverged versions).
    purge : bool
        ``uninstall --purge``.
    """

    operation: str
    package: str
    package_path: Path
    root: Path
    mode: str
    version: str | None = None
    previous: str | None = None
    populate: PopulatePlan | None = None
    copy_in: CopyIn | None = None
    effects: tuple[PlannedEffect, ...] = ()
    phases: tuple[Phase, ...] = ()
    notes: tuple[str, ...] = ()
    purge: bool = False
    extra: Mapping[str, Any] = field(default_factory=dict)

    @property
    def changes(self) -> tuple[PlannedEffect, ...]:
        """Return the effects that change the machine (everything except ``keep``)."""
        return tuple(item for item in self.effects if item.action != "keep")

    def to_data(self) -> dict[str, Any]:
        """Return the JSON-ready plan document of ``--plan --json`` (design 10.4).

        Per target: the chosen version, the mode, ``sha256: present | missing``, the source URL, and the effects to add or remove.

        Returns
        -------
        dict
            The plan document for the target.
        """
        # The fields every plan carries; unchanged effects are left out.
        data: dict[str, Any] = {
            "operation": self.operation,
            "package": self.package,
            "path": str(self.package_path),
            "mode": self.mode,
            "version": self.version,
            "previous": self.previous,
            # Only effects that change the machine are listed; the phases carry the readable steps.
            "effects": [item.to_data() for item in self.effects if item.action != "keep"],
            "phases": [item.to_data() for item in self.phases],
            "notes": [redact_text(note) for note in self.notes],
        }
        # Add the population and surface its checksum and URL at the top level for the manager.
        if self.populate is not None:
            data["populate"] = self.populate.to_data()
            if self.populate.checksum is not None:
                data["sha256"] = self.populate.checksum.sha256
                data["url"] = redact_url(self.populate.checksum.url)
            elif self.populate.url is not None:
                data["url"] = redact_url(self.populate.url)
        # Optional parts last: the copy-in, the purge flag and the caller's extra fields.
        if self.copy_in is not None:
            data["copy_in"] = self.copy_in.to_data()
        if self.purge:
            data["purge"] = True
        data.update(dict(self.extra))
        return data


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PackageResult:
    """The typed outcome of one operation on one package.

    Methods
    -------
    to_data
        Return the per-target entry of the ``--json`` result document.

    Attributes
    ----------
    package : str
        The package name or the target text when it could not be resolved.
    operation : str
        The operation.
    ok : bool
        Whether it succeeded.
    status : str
        ``installed``, ``repaired``, ``updated``, ``up-to-date``, ``switched``, ``uninstalled``, ``purged``, ``cleaned``, ``nothing-to-remove``,
        ``prepared``, ``update-available``, ``healthy``, ``unhealthy``, ``not-installed``, ``skipped`` or ``failed``;
        ``locked`` and ``active-unknown`` for a package that a ``cleanup`` of the whole root left alone.
    version : str, optional
        The version now active (or found, for ``update --check-only`` and ``--download-only``).
    previous : str, optional
        The version that was active before.
    mode : str, optional
        The install mode.
    exit_code : int
        0, 2 (user or configuration error), 3 (operation failed), 4 (internal) or 5 (declined, input needed).
    error : dict, optional
        A structured error (``code``, ``message``, ``hint`` and what the error carries, such as ``url``).
    receipt : str, optional
        The receipt file written.
    log : str, optional
        The package's log file for the run.
    warnings : tuple of str
        Problems that did not stop the work.
    details : dict
        Operation-specific facts (applied effects, versions removed, problems found by ``verify``...).
    """

    package: str
    operation: str
    ok: bool
    status: str
    version: str | None = None
    previous: str | None = None
    mode: str | None = None
    exit_code: int = EXIT_OK
    error: Mapping[str, Any] | None = None
    receipt: str | None = None
    log: str | None = None
    warnings: tuple[str, ...] = ()
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_data(self) -> dict[str, Any]:
        """Return the per-target entry of the ``--json`` result document.

        Returns
        -------
        dict
            The result fields, with warnings redacted, plus the error and details when present.
        """
        data: dict[str, Any] = {
            "package": self.package, "operation": self.operation, "ok": self.ok, "status": self.status,
            "version": self.version, "previous": self.previous, "mode": self.mode, "exit_code": self.exit_code,
            "receipt": self.receipt, "log": self.log, "warnings": [redact_text(item) for item in self.warnings],
        }
        if self.error is not None:
            data["error"] = dict(self.error)
        if self.details:
            data["details"] = dict(self.details)
        # The short reason a person reads with the outcome ("the vendor's newest is 26.06"), when the operation gave one.
        if isinstance(self.details.get("note"), str):
            data["note"] = redact_text(self.details["note"])
        return data


@dataclass(frozen=True)
class BatchResult:
    """The outcome of a call with several targets: one ``PackageResult`` per target.

    Methods
    -------
    to_data
        Return the ``--json`` result document of the call.
    summary
        Return the closing summary: one line per target, naming every failure.

    Attributes
    ----------
    results : tuple[PackageResult, ...]
        One result per target.
    ok : bool
        Return whether every target succeeded (a skipped one counts as not done).
    exit_code : int
        Return the call's exit code: zero when all succeeded, else the highest code of a failure.
    """

    results: tuple[PackageResult, ...] = ()

    @property
    def ok(self) -> bool:
        """Return whether every target succeeded (a skipped one counts as not done)."""
        return all(item.ok and item.status != "skipped" for item in self.results)

    @property
    def exit_code(self) -> int:
        """Return the call's exit code: zero when all succeeded, else the highest code of a failure."""
        failed = [item.exit_code or EXIT_FAILED for item in self.results if not item.ok]
        if failed:
            return max(failed)
        return EXIT_INPUT if any(item.status == "skipped" for item in self.results) else EXIT_OK

    def to_data(self) -> dict[str, Any]:
        """Return the ``--json`` result document of the call.

        Returns
        -------
        dict
            The overall ``ok``, the exit code and one entry per target.
        """
        return {"ok": self.ok, "exit_code": self.exit_code,
                "results": [item.to_data() for item in self.results]}

    def summary(self, run_warnings: Sequence[str] = (), *, arrow: str = "→") -> str:
        """Return the closing summary: what failed or was not done first, then what changed, then what stayed, then the warnings.

        Parameters
        ----------
        run_warnings : sequence of str
            Warnings of the run itself (not of a package), repeated at the end.
        arrow : str, default="→"
            The arrow of a version change.

        Returns
        -------
        str
            The summary lines of ``gupkg.report.summary.summary_lines``.
        """
        from ..report.summary import summary_lines

        return "\n".join(summary_lines([item.to_data() for item in self.results], run_warnings, arrow=arrow))


def split_effects(effects: Sequence[PlannedEffect]) -> dict[str, list[PlannedEffect]]:
    """Group planned effects by their action.

    Parameters
    ----------
    effects : sequence of PlannedEffect
        The effects of a plan.

    Returns
    -------
    dict of str to list of PlannedEffect
        The effects under ``add``, ``update``, ``keep`` and ``remove``, in their original order.
    """
    groups: dict[str, list[PlannedEffect]] = {"add": [], "update": [], "keep": [], "remove": []}
    for item in effects:
        groups[item.action].append(item)
    return groups
