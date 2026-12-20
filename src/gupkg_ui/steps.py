"""Turn the targets of an operation into the ``gupkg`` call that runs it.

A run has one scope, so the CLI never has to guess a mode and a batch is **one** call of the CLI that carries every target. A package re-run
with an approved ``--skip-checksum`` is a second operation of its own (``gupkg_ui.flows.approval_follow_up``), not a second step here.

Usage and API
-------------
``make_steps(command, subjects, settings=..., options=..., trailing=...)`` returns the ``Step`` list. ``subject_of(row)`` turns an inventory row into
the thing an operation acts on, and ``safe_subjects(command, subjects)`` splits off the targets the launcher cannot be given.

Implementation Approach
-----------------------
Targets are package names. The events folder of a call is the ``.gupkg\\logs`` of its first target's root.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .client import ClientError, refuse_unsafe, targets_after_options
from .plans import PackageRow
from .session import EXIT_USAGE, Step, synthetic_entry
from .settings import UiSettings

@dataclass(frozen=True)
class Subject:
    """Something an operation acts on: a target, its package folder (``None`` before it exists) and its name.

    Attributes
    ----------
    target : str
        The target text the person gave.
    path : str or None
        The package folder; ``None`` before it exists.
    name : str
        The package name.
    package_dir : Path | None
        The package folder, or ``None`` when the package is not in a root yet.
    """

    target: str
    path: str | None
    name: str

    @property
    def package_dir(self) -> Path | None:
        """The package folder, or ``None`` when the package is not in a root yet."""
        return Path(self.path) if self.path else None


def subject_of(row: PackageRow) -> Subject:
    """Return the subject of an inventory row.

    Parameters
    ----------
    row : PackageRow
        An inventory row.

    Returns
    -------
    Subject
        The target, folder and name of the row.
    """
    return Subject(row.target, row.path, row.name)


def safe_subjects(command: str, subjects: Sequence[Subject]) -> tuple[list[Subject], list[dict]]:
    """Split *subjects* into those whose target can be passed to the launcher and the entries of those that cannot.

    A name with a character such as ``& | < > ^ " % !`` or a control character is refused here, for every call (the launcher is a ``.cmd``
    file, and the CLI refuses the same characters): one such package never blocks the others.

    Parameters
    ----------
    command : str
        The CLI command word, recorded in the entries of refused subjects.
    subjects : sequence of Subject
        The candidates.

    Returns
    -------
    tuple of (list of Subject, list of dict)
        The subjects that can be passed on and the failure entries of those that cannot.
    """
    safe: list[Subject] = []
    refused: list[dict] = []
    for subject in subjects:
        try:
            refuse_unsafe([subject.target])
        except ClientError as error:
            refused.append(synthetic_entry(subject.target, command, "failed", EXIT_USAGE, str(error)))
        else:
            safe.append(subject)
    return safe, refused


def events_dir_for(subject: Subject, settings: UiSettings) -> Path:
    """Return the ``.gupkg\\logs`` folder where a call on *subject* writes its events file: its root's, known from its folder or the settings.

    Parameters
    ----------
    subject : Subject
        The first target of the call.
    settings : UiSettings
        The settings whose root is used when the subject has no folder yet.

    Returns
    -------
    Path
        The events folder.
    """
    root = subject.package_dir.parent if subject.package_dir is not None else settings.root
    return root / ".gupkg" / "logs"


def make_steps(
    command: str,
    subjects: Sequence[Subject],
    *,
    settings: UiSettings,
    options: Sequence[str] = (),
    trailing: Sequence[str] = (),
) -> list[Step]:
    """Return the one call of *command* that carries every subject, or no call for no subjects.

    Parameters
    ----------
    command : str
        The CLI command word (``update``, ``install``, ``uninstall``, ``verify``, ``cleanup`` ...).
    subjects : sequence of Subject
        What to act on, in order.
    settings : UiSettings
        Where the root is (for the events folder).
    options : sequence of str
        Options of the call (``--yes``, ``--download-only``, ``--skip-checksum=user-approved`` ...); targets are added after ``--``.
    trailing : sequence of str
        Arguments that follow the targets after ``--`` (the version of ``switch``).

    Returns
    -------
    list of Step
        The call to make; empty for no subjects. Its events folder is that of the first target.
    """
    if not subjects:
        return []
    targets = tuple(item.target for item in subjects)
    return [Step(command, targets_after_options(command, options, [*targets, *trailing]), targets, events_dir_for(subjects[0], settings))]
