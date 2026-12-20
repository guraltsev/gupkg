"""Diagnose the health of an installed package (design 9.2, 9.5 and 13; decision D21).

``diagnose`` answers what ``gupkg verify`` reports for one package: whether ``current`` is valid and the active ``App`` is
non-empty, whether every effect of the install record is on the machine (a deleted shim, a missing ``PATH`` entry, a changed
shortcut), whether the files of ``App`` still match the fingerprint recorded at install time (decision D41), whether the
version directory still matches the fingerprint that the followed registry publishes (decision D29), and what is
unverified about the install (skipped checksums, an origin that was not verified). A version directory whose only
difference from the registry's copy is a launcher written by an older gupkg is a fixable ``launchers`` problem
(``stale_launchers`` names the files). It reads and reports; it never repairs. ``gupkg.engine.lifecycle`` repairs with
``verify --fix``: it writes stale launchers again and runs the install repair plan for the other fixable problems.

Usage and API
-------------
Call ``diagnose(system, view, mode=..., record_manifest=..., owners=...)``; the ``Diagnosis`` lists problems (what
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

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from ..model.checksum import unverified_note
from ..model.plan import effect_key
from ..model.state import PackageView
from ..system.port import Mode, System
from .effects import verify_each
from ..launchers import VERSION_LAUNCHERS, launcher_text
from ..services.fingerprint import FingerprintError, differing_files, file_digests, verify_directory
from .fingerprint import aggregate_digest, app_files, diff_app
from .planner import provided_names
from .receipts import read_receipt, receipt_checksum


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
        """Return whether ``--fix`` can repair at least one problem."""
        return any(item.fixable for item in self.problems)


def diagnose(
    system: System, view: PackageView, *, mode: Mode, record_manifest: bool,
    owners: Mapping[tuple[str, str], str] | None = None,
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
    record_manifest : bool
        The global ``install.record_manifest`` setting; when off, ``App`` files are not compared.
    owners : mapping, optional
        Which other installed package provides each name (``planner.name_owners``); a name the package's record shares with
        another package is reported as a ``name-conflict`` problem. Nothing is changed.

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
        problems.append(Problem("current", current.problem or f"current is {current.status}"))
    problems.extend(Problem("record", text) for text in view.problems)
    if current.status == "absent" and view.local.versions and view.record is not None and view.record.effects:
        problems.append(Problem("current-missing", _current_missing_text(view)))
    if view.installed is None:
        return Diagnosis(False, tuple(problems), ())

    # The active App must exist and be non-empty; a missing one is repaired when its source can rebuild it.
    version = view.installed.version
    state = view.local.version(version)
    manifest = state.manifest if state is not None else None
    if not view.installed.app_populated:
        recoverable = bool(manifest is not None and manifest.source.recoverable)
        problems.append(Problem(
            "app-missing", view.installed.app_problem or f"the App of {version} is missing or empty", recoverable,
        ))

    # Every effect of the install record must still be on the machine.
    drifted: set[tuple[str, ...]] = set()
    for effect, drift, unverified in verify_each(system, view.installed.effects, mode=mode):
        if drift:
            drifted.add(effect_key(effect))
            problems.append(Problem("drift", drift, True))
        if unverified:
            notes.append(Problem("unverified-effect", f"not verified: {unverified}"))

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
    receipt = read_receipt(view.local.path, version)
    if receipt.problem:
        notes.append(Problem("receipt", receipt.problem))
    elif receipt.data is not None:
        notes.extend(_receipt_notes(receipt.data, view))
        if view.installed.app_populated and record_manifest:
            problems.extend(_app_problems(receipt.data, view, state, manifest))
    if state is not None and manifest is not None:
        problems.extend(_registry_problems(view, version, state.path, manifest))
    return Diagnosis(True, tuple(problems), tuple(notes), frozenset(drifted))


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
        return [Problem("receipt", "the receipt's checksum record is not valid; the install is treated as unverified")]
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
                "verified (App not covered): the shipped App is not covered by the registry fingerprint (version 1 of the "
                "fingerprint ignores App); its files are compared only with the install-time record",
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


def _app_problems(data: dict, view: PackageView, state, manifest) -> list[Problem]:
    """Compare the files of the active ``App`` with the fingerprint recorded at install time (decision D41)."""
    # Nothing to compare when no App fingerprint was recorded at install time.
    app_record = data.get("app")
    if not isinstance(app_record, dict) or not app_record.get("recorded"):
        return []

    # Files that the package persists legitimately change, so they are not compared.
    skip: tuple[str, ...] = ()
    if manifest is not None and manifest.portable is not None:
        skip = manifest.portable.persist
    # Large Apps record only one digest and take the separate path.
    app = Path(view.installed.path) / "App"
    if not isinstance(app_record.get("files"), dict):
        return _large_app_problems(app_record, app, view, skip)

    # Diff the files on disk against the recorded hashes.
    try:
        modified, missing, extra = diff_app(app, {str(k): str(v) for k, v in app_record["files"].items()}, skip)
    except OSError as error:
        return [Problem("app-unreadable", f"The App of {view.installed.version} cannot be read: {error}")]
    # Report each kind of difference, naming at most ten files.
    found = []
    for kind, names, text in (("modified", modified, "changed"), ("missing", missing, "deleted"), ("extra", extra, "added")):
        if names:
            shown = ", ".join(names[:10]) + (f" and {len(names) - 10} more" if len(names) > 10 else "")
            found.append(Problem(f"app-{kind}", f"files of the App were {text} since the install: {shown}"))
    return found


def _large_app_problems(app_record: dict, app: Path, view: PackageView, skip: Sequence[str]) -> list[Problem]:
    """Compare an ``App`` whose file list was not recorded (too many files) by its one digest; the files cannot be named."""
    # Only a record that deliberately omitted its file list can be compared by digest.
    fingerprint = app_record.get("fingerprint")
    if not app_record.get("files_omitted") or not isinstance(fingerprint, str):
        return []

    # Persisted data changes the digest legitimately, so the comparison is skipped.
    if skip:
        return [Problem("receipt", f"the App of {view.installed.version} has too many files to list and persists data, so it is not compared")]
    # Recompute the one digest of the App and compare.
    try:
        found = aggregate_digest(app_files(app))
    except OSError as error:
        return [Problem("app-unreadable", f"The App of {view.installed.version} cannot be read: {error}")]
    if found == fingerprint.lower():
        return []
    return [Problem("app-modified", f"the App of {view.installed.version} differs from its install fingerprint (too many files to name which)")]


def _registry_problems(view: PackageView, version: str, directory: Path, manifest) -> list[Problem]:
    """Compare the version directory with the fingerprint the followed registry publishes (decision D29)."""
    # Only a followed registry that publishes a fingerprint for this version can be compared.
    if view.registry is None:
        return []
    published = view.registry.version(version)
    if published is None or published.fingerprint is None:
        return []

    # Verify the version directory against the published fingerprint.
    try:
        problems = verify_directory(directory, published.fingerprint.lower(), published.path)
    except OSError as error:
        return [Problem("registry-fingerprint", f"The fingerprint of {directory} cannot be computed: {error}")]
    if not problems:
        return []
    # Launchers written by an older gupkg are the only difference: ``verify --fix`` writes them from this gupkg's templates.
    stale = stale_launchers(directory, published.path)
    if stale:
        return [Problem(
            "launchers",
            f"{view.name} {version}: {', '.join(stale)} {'was' if len(stale) == 1 else 'were'} written by an older gupkg and "
            f"{'differs' if len(stale) == 1 else 'differ'} from the registry's copy; `gupkg verify {view.name} --fix` writes {'it' if len(stale) == 1 else 'them'} again",
            True,
        )]
    return [Problem(
        "registry-fingerprint",
        f"{view.name} {version} does not match the fingerprint of registry {view.registry.registry}: " + "; ".join(problems[:21]),
    )]


def stale_launchers(directory: Path, reference: Path | None) -> tuple[str, ...]:
    """Return the version launchers that alone make *directory* differ from the registry's copy *reference*.

    They count only when every differing file is a changed version launcher and the registry's copy of each is exactly the
    launcher this gupkg writes, so writing them again makes the directory match the registry.

    Parameters
    ----------
    directory : Path
        The installed version directory.
    reference : Path or None
        The registry's copy of the same version, ``None`` when it is not at hand.

    Returns
    -------
    tuple of str
        The launcher file names to write again; empty when anything else differs or the registry's copy is not at hand.
    """
    if reference is None:
        return ()
    try:
        differing = differing_files(file_digests(reference), file_digests(directory))
        names = tuple(line.removesuffix(" (changed)") for line in differing)
        if not names or any(not line.endswith(" (changed)") or name not in VERSION_LAUNCHERS for line, name in zip(differing, names)):
            return ()
        same = all((reference / name).read_bytes() == launcher_text(VERSION_LAUNCHERS[name]).encode("ascii") for name in names)
    except (FingerprintError, OSError, ValueError):
        return ()
    return names if same else ()


# --- supporting helpers ---


def _current_missing_text(view: PackageView) -> str:
    """Say that a package with version directories and recorded integration has no ``current``, and how to activate a version again.

    ``gupkg switch`` refuses a package that has no active version, so the way back is ``gupkg install <name>`` (it activates
    the newest valid version and applies the integration again); ``verify --fix`` does not do that for a package it cannot call installed.
    """
    shims = [Path(str(item.fields.get("path") or "")).name for item in view.record.effects if item.kind == "shim"]
    left = (
        f"the {'shim' if len(shims) == 1 else 'shims'} {', '.join(f'`{name}`' for name in shims)} {'is' if len(shims) == 1 else 'are'} still in `bin`"
        if shims else "its recorded integration is still in place"
    )
    versions = ", ".join(item.name for item in view.local.versions)
    return (
        f"{view.name} has versions {versions} but no active version (`current` is missing) and {left}. "
        f"Run `gupkg install {view.name}` to activate a version again."
    )
