"""Diagnose the health of an installed package (design 9.2, 9.5 and 13; decision D21).

``diagnose`` answers what ``gupkg verify`` reports for one package: whether ``current`` is valid and the active ``App`` is
non-empty, whether every effect of the install record is on the machine (a deleted shim, a missing ``PATH`` entry, a changed
shortcut), whether the install record has every effect that the active version declares (one that could not be applied is not
in it), whether the files of ``App`` still match the fingerprint recorded at install time (decision D41), whether the
version directory still matches the fingerprint that the followed registry publishes (decision D29), and what is
unverified about the install (skipped checksums, an origin that was not verified). A version directory whose only
differences from the registry's copy are files that an older gupkg wrote (a launcher, or a ``pkg.toml`` that describes the same
program files) is healthy, with a fixable ``outdated`` note (``outdated_files`` names the files). A ``pkg.toml`` that this gupkg
cannot read is a problem. It reads and reports; it never repairs. ``gupkg.engine.lifecycle`` repairs with ``verify --fix``: it takes
the outdated files from the registry and runs the install repair plan for the other fixable problems.

Usage and API
-------------
Call ``diagnose(system, view, mode=..., context=..., owners=...)``; the ``Diagnosis`` lists problems (what
makes the package unhealthy), notes (what is only worth knowing) and the keys of drifted effects, which the repair plan
applies again.

Implementation Approach
-----------------------
A receipt is a self-report: in user mode the user can edit it, so a stored ``verified`` is shown as a record
and never as proof. What can be checked again is checked again: the files of ``App`` against the recorded hashes and the
version directory against the registry's fingerprint. Nothing is followed through a link and nothing outside the package
is read, except the machine state that the install record names.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from ..model.checksum import unverified_note
from ..model.manifest import Manifest, parse_manifest
from ..model.plan import effect_key, effect_label
from ..model.state import Effect, PackageFilesError, PackageView, VersionState
from ..model.version import ARCHIVE_NAME, DATA_DIR_NAME, MANIFEST_NAME, command_name
from ..system.port import Mode, System
from .effects import EffectContext, EffectError, desired_effects, verify_each
from ..launchers import VERSION_LAUNCHERS, launcher_text
from ..services.fingerprint import FingerprintError, differences, fingerprint_directory, verify_directory
from .definitions import CORRECTABLE, definition_state
from .filelog import NO_LOG, compare_app, is_self_updating, may_have_accepted_files, settled_log, skipped_paths
from .packed import ACCEPTED, advice, ways_without_list
from .places import Places
from .planner import diff_effects, provided_names
from .receipts import read_receipt, receipt_checksum


# The name that ``manage.cmd`` of a version had in an older gupkg.
_OLD_LAUNCHER = "gupkg-tui.cmd"


@dataclass(frozen=True)
class Problem:
    """One finding: its ``kind`` (``current``, ``app-missing``, ``drift``, ``app-modified``, ``registry-fingerprint``...), text and whether ``--fix`` can repair it.

    Methods
    -------
    to_data
        Return the JSON-ready finding.

    Attributes
    ----------
    kind : str
        The kind of finding, such as ``current`` or ``drift``.
    message : str
        The readable text of the finding.
    fixable : bool
        Whether ``--fix`` can repair it.
    """

    kind: str
    message: str
    fixable: bool = False

    def to_data(self) -> dict[str, object]:
        """Return the JSON-ready finding.

        Returns
        -------
        dict[str, object]
            The ``kind``, ``message`` and ``fixable`` fields.
        """
        return {"kind": self.kind, "message": self.message, "fixable": self.fixable}


@dataclass(frozen=True)
class Diagnosis:
    """The outcome of a health check of one package.

    Attributes
    ----------
    installed : bool
        Whether ``current`` is valid (a package that is not installed has nothing to check).
    problems : tuple of Problem
        What makes the package unhealthy.
    notes : tuple of Problem
        What is only worth knowing: unverified installs, effects that could not be verified.
    drifted : frozenset
        The ``effect_key`` of recorded effects that are missing or changed, for the repair plan.
    """

    installed: bool
    problems: tuple[Problem, ...] = ()
    notes: tuple[Problem, ...] = ()
    drifted: frozenset[tuple[str, ...]] = frozenset()

    @property
    def healthy(self) -> bool:
        """Return whether nothing needs attention."""
        return not self.problems

    @property
    def fixable(self) -> bool:
        """Return whether ``--fix`` can repair at least one problem, or replace outdated files."""
        return any(item.fixable for item in (*self.problems, *self.notes))


def diagnose(
    system: System, view: PackageView, *, mode: Mode, full: bool = False,
    owners: Mapping[tuple[str, str], str] | None = None, context: EffectContext | None = None, sources: Sequence[Path] = (),
    places: Places = Places(),
) -> Diagnosis:
    """Diagnose one package.

    Parameters
    ----------
    system : System
        The machine boundary, used only to read what the install record says gupkg wrote.
    view : PackageView
        The package, built without verifying effects.
    mode : Mode
        The run's mode (a system-mode run does not read the user's environment).
    full : bool
        Read every file of ``App``; otherwise only those whose size or time differs from the log.
    owners : mapping, optional
        Which other installed package provides each name (``planner.name_owners``); a name the package's record shares with
        another package is reported as a ``name-conflict`` problem. Nothing is changed.
    context : EffectContext, optional
        Where the effects of the package go; with it, what the active version declares is compared with the install record.
    sources : sequence of Path
        The connected sources, in which a version name that a message suggests must be free.
    places : Places
        Where ``App`` of the active version can be made from (``find_places``). A missing one can be fixed when there is any place; changed
        files only from an ``App.7z``.

    Returns
    -------
    Diagnosis
        The findings.
    """
    problems: list[Problem] = []
    notes: list[Problem] = []
    if view.local is None:
        return Diagnosis(False)

    # ``current`` and the install record itself.
    current = view.local.current
    if current.status not in ("absent", "valid"):
        problems.append(Problem("current", f"{current.problem or f'current is {current.status}'}. To go on, {view.way_back}"))
    problems.extend(Problem("record", text) for text in view.problems)
    if view.kept.hold_problem is not None:
        notes.append(Problem("hold", view.kept.hold_problem))
    if current.status == "absent" and view.local.versions and view.record is not None and view.record.effects:
        problems.append(Problem("current-missing", _current_missing_text(view)))
    if view.installed is None:
        unknown = (Problem("maybe-installed", f"{view.name}: {view.undecided}"),) if view.undecided is not None else ()
        return Diagnosis(False, tuple(problems), unknown)

    # The active App must exist and be non-empty; a missing one is repaired when its source can rebuild it.
    version = view.installed.version
    state = view.local.version(version)
    manifest = state.manifest if state is not None else None
    if not view.installed.app_populated:
        why = f"; it cannot be made again: {places.why_none()}" if manifest is not None and manifest.source.recoverable and places.first is None else ""
        problems.append(Problem(
            "app-missing", f"{view.installed.app_problem or f'the App of {version} is missing or empty'}{why}", places.first is not None,
        ))

    # Every effect of the install record must still be on the machine.
    drifted: set[tuple[str, ...]] = set()
    for effect, drift, unverified in verify_each(system, view.installed.effects, mode=mode):
        if drift:
            drifted.add(effect_key(effect))
            problems.append(Problem("drift", drift, True))
        if unverified:
            notes.append(Problem("unverified-effect", f"not verified: {unverified}"))

    # An effect that an install could not apply is not in the record, so only the version's declarations tell that it is missing.
    if context is not None and view.record is not None and manifest is not None:
        try:
            declared, _ = desired_effects(manifest, context)
        except EffectError as error:
            notes.append(Problem("unverified-effect", f"not verified: what {version} declares cannot be worked out: {error}"))
        else:
            problems.extend(_unapplied(view, version, declared))

    # A name that another installed package of the root also claims (two install records on disk): a problem of both packages.
    for key, item in provided_names(view.installed.effects).items():
        other = (owners or {}).get(key)
        if other is not None and not (item.primary is not None and owners.get(item.primary) == other):
            problems.append(Problem(
                "name-conflict",
                f"{view.name} and {other} both provide the {item.word} '{item.name}' ({item.where}). Uninstall one of them, "
                "or use a package definition with a different name.",
            ))

    # What the receipt says, and what can be checked again.
    notes.extend(_accepted_notes(view, sources))
    receipt = read_receipt(view.local.path, version)
    if receipt.problem:
        notes.append(Problem("receipt", receipt.problem))
    elif receipt.data is not None:
        notes.extend(_receipt_notes(receipt.data, view))
    if state is not None and manifest is not None:
        if view.installed.app_populated:
            archived = any(item.kind == "archive" and not item.refused for item in places.items)
            found = _app_problems(view, state, full, sources, archived)
            (notes if found and found[0].kind == "no-log" else problems).extend(found)
    if state is not None:
        if manifest is not None and manifest.unknown:
            notes.append(Problem("unknown-keys", unknown_keys(view.name, version, manifest)))
        found = _definition_problems(view, state)
        (notes if found and found[0].kind == "outdated" else problems).extend(found)
    return Diagnosis(True, tuple(problems), tuple(notes), frozenset(drifted))


def unknown_keys(name: str, version: str, manifest: Manifest) -> str:
    """Return the sentence about the keys of a definition that this gupkg ignores.

    Parameters
    ----------
    name, version : str
        The package and the version.
    manifest : Manifest
        Its definition, with ``unknown`` keys.

    Returns
    -------
    str
        The sentence.
    """
    return f"{name} {version}: this gupkg ignores parts of {MANIFEST_NAME} that it does not know ({'; '.join(manifest.unknown)}); a newer gupkg may use them"


def install_notes(view: PackageView) -> tuple[list[Problem], dict | None]:
    """Return the notes about how the active version of *view* was verified, and its receipt data (``None`` without one).

    This is what ``list --details`` and ``info`` show: a skipped checksum, an origin that was not verified, and, in user
    mode, the reminder that a stored ``verified`` is the install's own report and not proof.

    Parameters
    ----------
    view : PackageView
        The package whose active version is described.

    Returns
    -------
    tuple[list[Problem], dict or None]
        The notes, and the receipt data as stored (``None`` without a usable receipt).
    """
    # Without an installed version there is nothing to describe.
    if view.local is None or view.installed is None:
        return [], None
    # An unreadable receipt is itself the note; a missing one yields none.
    receipt = read_receipt(view.local.path, view.installed.version)
    if receipt.problem:
        return [Problem("receipt", receipt.problem)], None
    if receipt.data is None:
        return [], None
    return _receipt_notes(receipt.data, view), dict(receipt.data)


def _receipt_notes(data: dict, view: PackageView) -> list[Problem]:
    """Return the notes of a receipt: skipped checksums, an origin that was not verified, a self-reported ``verified``."""
    # A damaged checksum record makes the install count as unverified.
    notes: list[Problem] = []
    record = receipt_checksum(data)
    if "checksum" in data and record is None:
        return [Problem("receipt", "what the receipt says about the download checksum is not valid; the install is treated as unverified")]
    if record is None:
        return notes
    # Either the checksum was skipped, or note whether the registry fingerprint left App uncovered.
    note = unverified_note(record.decision)
    if note is not None:
        notes.append(Problem("unverified", note))
    else:
        # A registry fingerprint of version 1 ignores App, which deserves its own note.
        origin = data.get("origin")
        if record.decision == "registry-fingerprint" and isinstance(origin, dict) and origin.get("app_covered") is False:
            notes.append(Problem(
                "verified-partly",
                "verified (App not covered): the App comes with the version, and the fingerprint of the source "
                "ignores it; its files are compared only with the file list that the installation wrote",
            ))
    # In user mode the receipt is editable, so its own "verified" is not proof.
    mode = view.record.mode if view.record is not None else None
    if note is None and mode == "user":
        notes.append(Problem(
            "self-reported",
            f"recorded as {record.decision} in the receipt; in {mode} mode the receipt can be edited by the user, so this is "
            "the install's own report, not proof",
        ))
    return notes


def _app_problems(view: PackageView, state, full: bool, sources: Sequence[Path], archived: bool) -> list[Problem]:
    """Compare the active ``App`` with its file list (decision D41): a difference is a fault, because ``App`` holds only the program."""
    try:
        skip = skipped_paths(state.manifest, view.local.kept)
    except PackageFilesError as error:
        return [Problem("package-files", str(error))]
    if is_self_updating(view.name, state.name):
        return []
    try:
        log, why = settled_log(view.path, state.name, skip)
        changed = compare_app(state.path / "App", log, skip, full=full) if log is not None else None
    except OSError as error:
        return [Problem("app-unreadable", f"The App of {state.name} cannot be compared with its file list: {error}")]
    if log is None:
        if why == NO_LOG:
            way = (ways_without_list(view.name, state, view.local.kept, sources) if state.manifest.source.recoverable
                   else f"`gupkg pkg pack {command_name(view.name, state.name)}` makes one of the files as they are now")
            return [Problem("no-log", f"{view.name} {state.name}: {why}. {way}")]
        return [Problem("app-modified", f"{view.name} {state.name}: {why}. {advice(view.name, state, view.local.kept, sources)}", archived)]

    # One problem per kind of difference, each naming at most ten files. The first one says what can be done, before its names: a
    # summary shows only the beginning.
    found = []
    for kind, names, text in (("modified", changed.modified, "changed"), ("missing", changed.missing, "deleted"), ("extra", changed.extra, "added")):
        if names:
            shown = ", ".join(names[:10]) + (f" and {len(names) - 10} more" if len(names) > 10 else "")
            way = "" if found else f". {advice(view.name, state, view.local.kept, sources)} These files"
            found.append(Problem(f"app-{kind}", f"files of the App were {text} since the install{way}: {shown}", archived))
    return found


def _accepted_notes(view: PackageView, sources: Sequence[Path]) -> list[Problem]:
    """Name the versions, active or not, whose file list an older gupkg may have made of changed files."""
    return [
        Problem("maybe-accepted", f"{view.name} {state.name}: {ACCEPTED}"
                + (f", so `cleanup` keeps its App unless an {ARCHIVE_NAME} has the same files" if state.populated else "")
                + f". {ways_without_list(view.name, state, view.local.kept, sources)}")
        for state in view.local.versions
        if (state.populated or state.packed) and not is_self_updating(view.name, state.name)
        and may_have_accepted_files(view.path, view.name, state.name, state.manifest)
    ]


def _definition_problems(view: PackageView, state: VersionState) -> list[Problem]:
    """Judge ``pkg.toml`` and the launchers: unreadable, only outdated, or different from the registry's fingerprint (decision D29)."""
    # Files that an older gupkg wrote are replaced by --fix; they matter only when this gupkg cannot read the definition.
    outdated = outdated_files(view, state)
    command = f"`gupkg verify {command_name(view.name)} --fix`"
    if state.manifest is None:
        way = f"{command} takes the one of the source (the old one is kept)" if MANIFEST_NAME in outdated else "correct the file, or install another version"
        return [Problem("definition", f"{view.name} {state.name}: this gupkg cannot use its {MANIFEST_NAME} ({'; '.join(state.problems)}); {way}", bool(outdated))]
    if outdated:
        return [Problem(
            "outdated",
            f"{view.name} {state.name}: source {view.registry.registry} has newer {', '.join(outdated)}; the program's files are not affected. "
            f"{command} takes them (the old ones are kept)",
            True,
        )]

    # Only a followed registry that publishes a fingerprint for this version can be compared.
    published = view.registry.version(state.name) if view.registry is not None else None
    if published is None or published.fingerprint is None:
        return []
    try:
        problems = verify_directory(state.path, published.fingerprint.lower(), published.path)
    except OSError as error:
        return [Problem("registry-fingerprint", f"The fingerprint of {state.path} cannot be computed: {error}")]
    if not problems:
        return []
    return [Problem(
        "registry-fingerprint",
        f"{view.name} {state.name} does not match the fingerprint of source {view.registry.registry}: " + "; ".join(problems[:21]),
    )]


def outdated_files(view: PackageView, state: VersionState) -> tuple[str, ...]:
    """Return the files of a version that can be replaced by the registry's, when they alone make the two differ.

    These are launchers whose registry copy is exactly what this gupkg writes, the launcher of an older gupkg that no longer
    exists, and a ``pkg.toml`` that was not edited here and describes the same program files as the registry's.

    Parameters
    ----------
    view : PackageView
        The package, with the registry entry it follows.
    state : VersionState
        The version.

    Returns
    -------
    tuple of str
        The file names; empty when anything else differs, or the registry's copy is missing or not the one it published.
    """
    published = view.registry.version(state.name) if view.registry is not None else None
    if published is None or published.fingerprint is None:
        return ()
    names = []
    try:
        found = differences(published.path, state.path)
        if found and fingerprint_directory(published.path) != published.fingerprint.lower():
            return ()
        for line in found:
            name, _, change = line.rpartition(" ")
            if name in VERSION_LAUNCHERS and change != "(extra)":
                replaceable = (published.path / name).read_bytes() == launcher_text(VERSION_LAUNCHERS[name]).encode("ascii")
            elif name == MANIFEST_NAME:
                replaceable = change == "(changed)" and _same_program_files(view, state, published.path)
            else:
                replaceable = name == _OLD_LAUNCHER and change == "(extra)"
            if not replaceable:
                return ()
            names.append(name)
    except (FingerprintError, OSError, ValueError):
        return ()
    return tuple(names)


def _same_program_files(view: PackageView, state: VersionState, reference: Path) -> bool:
    """Return whether the registry's ``pkg.toml`` describes the installed ``App`` as well, and the installed one was not edited here."""
    known = definition_state(view.path, state)
    if known is not None and (known["edited"] or known["source"] != view.registry.registry):
        return False
    ours, theirs = ((folder / MANIFEST_NAME).read_text(encoding="utf-8-sig") for folder in (state.path, reference))
    wanted = parse_manifest(theirs)

    # The archive is the same one: the same hash was declared, or the download had it.
    source = tomllib.loads(ours).get("source", {})
    declared = str(source.get("sha256") or "").lower()
    if not declared:
        record = receipt_checksum(read_receipt(view.path, state.name).data or {})
        declared = (record.observed_sha256 or "") if record is not None else ""
    if declared != (wanted.source.sha256 or "").lower():
        return False

    # A definition that this gupkg cannot read is judged by its source, and only when the package keeps no data of its own.
    if state.manifest is None:
        other = tomllib.loads(theirs).get("source", {})
        same = all(source.get(key) == other.get(key) for key in {*source, *other} - {"sha256", "sha256_from"})
        return same and not (view.path / DATA_DIR_NAME).exists()
    mine: Manifest = parse_manifest(ours)
    hashed = replace(mine.source, sha256=wanted.source.sha256, sha256_from=wanted.source.sha256_from)
    mine = replace(mine, source=hashed, unknown=wanted.unknown, **{name: getattr(wanted, name) for name in CORRECTABLE})

    # A definition that only began to keep data describes the same files: the next change of version saves them from this App.
    keeps_more = mine.portable is None and wanted.portable is not None and not wanted.portable.markers
    if keeps_more and view.record is not None and view.record.mode is not None and wanted.supports(view.record.mode):
        mine = replace(mine, modes=wanted.modes, portable=wanted.portable)
    return mine == wanted


# --- supporting helpers ---


def _unapplied(view: PackageView, version: str, declared: Sequence[Effect]) -> list[Problem]:
    """Return one fixable problem for every difference between what *version* declares and what the install record says is applied."""
    texts = {
        "add": f"is declared by {version} but was not applied",
        "update": f"was not updated to what {version} declares",
        "remove": f"is not declared by {version} but was not removed",
    }
    return [
        Problem("not-applied", f"{effect_label(item.effect)} {texts[item.action]}; `gupkg verify {command_name(view.name)} --fix` repairs it", True)
        for item in diff_effects(view.record.effects, declared) if item.action != "keep"
    ]


def _current_missing_text(view: PackageView) -> str:
    """Say that a package with version directories and recorded integration has no ``current``, and how to activate a version again.

    ``gupkg switch`` refuses a package that has no active version, so the way back is ``gupkg install``; ``verify --fix`` does not do that
    for a package it cannot call installed. An uninstall that could not remove everything leaves the same state, and is run again.
    """
    shims = [Path(str(item.fields.get("path") or "")).name for item in view.record.effects if item.kind == "shim"]
    left = (
        f"the {'shim' if len(shims) == 1 else 'shims'} {', '.join(f'`{name}`' for name in shims)} {'is' if len(shims) == 1 else 'are'} still in `bin`"
        if shims else "its recorded integration is still in place"
    )
    versions = ", ".join(item.name for item in view.local.versions)
    return (
        f"{view.name} has versions {versions} but no active version (`current` is missing) and {left}. "
        f"To go on, {view.way_back}"
    )
