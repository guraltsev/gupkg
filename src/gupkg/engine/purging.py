"""Say what ``uninstall --purge`` would destroy, and which other copies of each version there are.

Usage and API
-------------
``judge_purge(scope, view)`` returns a ``PurgeReport``: the steps that explain, the question to ask, and the facts for ``--json``.

Implementation Approach
-----------------------
Nothing is changed, no vendor is asked and no archive is read, so the answer comes at once also for a large program. That a copy was packed
correctly is known from the certificate beside it (``gupkg.engine.certificate``); comparing its checksum takes long and is left to ``--check``. The files of ``App`` are compared with their
log by size and time, because a copy holds the files of the log and not what a program or its user changed since.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ..catalog.stores import connect_stores
from ..model.plan import PlanStep
from ..model.scope import Scope
from ..model.state import PackageFiles, PackageView, VersionState
from ..model.version import ARCHIVE_NAME, CERTIFICATE_NAME, SRC_NAME, command_name
from ..report.console import format_bytes
from ..services.safepath import is_reparse_point
from .filelog import Difference, FileLogError, compare_app, read_log, skipped_paths
from .sourcing import SourceCopy, list_copies


@dataclass(frozen=True)
class PurgeReport:
    """What a purge would destroy.

    Attributes
    ----------
    steps : tuple of PlanStep
        One line for each fact, for the screen and the log.
    question : str
        The confirmation, which repeats whatever would be lost.
    data : dict
        The same facts for ``--json``.
    """

    steps: tuple[PlanStep, ...]
    question: str
    data: dict[str, Any]


def judge_purge(scope: Scope, view: PackageView) -> PurgeReport:
    """Look for other copies of everything that a purge of a package deletes.

    Parameters
    ----------
    scope : Scope
        The scope of the run, with its sources.
    view : PackageView
        The package, which is on disk.

    Returns
    -------
    PurgeReport
        The steps, the question and the facts.
    """
    # An uninstall needs no source, so nobody has looked yet which ones are connected.
    scope = connect_stores(scope)
    steps: list[PlanStep] = []
    verdicts: list[str] = []
    versions: list[dict[str, Any]] = []
    for state in view.local.versions:
        if state.populated or state.packed:
            facts = _judge_version(scope, view, state, steps, verdicts)
            versions.append(facts)

        # What the user keeps in src goes with the folder, also when the version has no files of its own.
        src, (count, size) = state.path / SRC_NAME, _measure_src(state.path)
        if count:
            steps.append(PlanStep(f"{state.name}: {_count(count)} in {src}, {format_bytes(size)}, are deleted too", "remove"))
            verdicts.append(f"{src} ({_count(count)}, {format_bytes(size)}) is deleted too; gupkg knows of no copy of it.")

    # Settings and saves in data are in no archive that gupkg makes.
    data = view.path / "data"
    files, size = _measure(data)
    if files:
        folder = f"including its data folder {data}"
        steps.append(PlanStep(f"{data}: {_count(files)}, {format_bytes(size)}. Settings and saves in it are in no copy: copy the folder yourself to keep them"))
    else:
        folder = "(it has no files in a data folder)"
        steps.append(PlanStep("no files in a data folder. gupkg does not know what the program keeps elsewhere, and a purge leaves that alone"))
    if files:
        verdicts.append(f"The data folder ({_count(files)}, {format_bytes(size)}) is in no copy.")
    question = " ".join((f"Delete {view.path} {folder}?", *verdicts))
    return PurgeReport(tuple(steps), question, {"versions": versions, "data_files": files, "data_size": size, "verdicts": verdicts})


# --- supporting helpers ---


def _judge_version(scope: Scope, view: PackageView, state: VersionState, steps: list[PlanStep], verdicts: list[str]) -> dict[str, Any]:
    """Add the steps and the verdict of one version, and return its facts."""
    copies = list_copies(scope, view.name, state)
    same = [copy for copy in copies if copy.kind == "same"]
    certified = [copy for copy in same if copy.certified is not None]
    recoverable = state.manifest is not None and state.manifest.source.recoverable
    name = command_name(view.name, state.name)
    steps += [PlanStep(f"{state.name}: {_describe(copy)}", "ok" if copy.certified else "info") for copy in copies]

    # Both checks read the whole archive, so they are offered and not made here.
    if best := next(iter((*certified, *same)), None):
        why = "to compare its checksum too" if best.certified else "to prove and certify it"
        steps.append(PlanStep(f'{state.name}: {why} (reads the whole archive): gupkg --root "{scope.root}" pkg pack {name} -o {_word(best.source)} --check'))

    # The best way back decides what the question says.
    if certified:
        verdicts.append(f"{state.name} has a certified copy in {certified[0].source}.")
    elif same:
        verdicts.append(f"{state.name} has a copy in {same[0].source}, but it is not certified: nothing shows that it was packed correctly. `--check` proves it (command above).")
    elif recoverable and state.manifest.source.on_drive:
        address = state.manifest.source.download_url
        steps.append(PlanStep(f"{state.name}: no copy in a connected source; it can be built again only from {address}"))
        verdicts.append(f"{state.name} can be built again only from {address}; whether that file is still there was not checked.")
    elif recoverable:
        steps.append(PlanStep(f"{state.name}: no copy in a connected source; it has to come from its vendor again, who may not have it any more"))
    else:
        steps.append(PlanStep(f"{state.name}: no copy in a connected source, and no download_url or script to build it from", "remove"))
        verdicts.append(
            f"The App of {state.name} cannot be rebuilt (no download_url or script), and no connected source is known to have the same files: it is lost for good."
        )
        if offline := [copy.source for copy in copies if copy.kind == "offline"]:
            verdicts.append(f"Not connected, so not checked: {', '.join(offline)}.")

    # A copy has the files as they were logged; what changed since exists only here.
    changed = _changes(state, view.local.kept)
    if isinstance(changed, str):
        steps.append(PlanStep(f"{state.name}: whether files of App changed since they were recorded is not known: {changed}"))
    elif changed:
        steps.append(PlanStep(f"{state.name}: these changes in App are in no copy: {changed}", "remove"))
        count = len(changed.modified) + len(changed.missing) + len(changed.extra)
        verdicts.append(f"The App of {state.name} has {_count(count)} changed, added or deleted since it was recorded; that is in no copy.")
    if state.packed:
        steps.append(PlanStep(f"{state.name}: the packed files in {state.path} are deleted too", "remove"))
        verdicts.append(f"The packed files of {state.name} in this folder are deleted too.")
    return {
        "version": state.name, "recoverable": recoverable, "copies": [copy.to_data() for copy in copies],
        "changed": changed if isinstance(changed, str) else None if changed is None else str(changed),
    }


def _describe(copy: SourceCopy) -> str:
    """Return what is known about one copy."""
    number = f" as version {copy.folder.name}" if copy.renamed else ""
    if copy.kind == "same":
        proof = (f"certified on {datetime.fromisoformat(copy.certified).astimezone():%Y-%m-%d} as packed correctly; its checksum was not compared now" if copy.certified
                 else f"not certified: {copy.why}")
        return f"the same files are in {copy.source}{number} ({copy.folder}); {proof}"
    return f"{copy.source}: {copy.why}"


def _changes(state: VersionState, kept: PackageFiles) -> Difference | str | None:
    """Return how ``App`` differs from its log, why that is not known, or ``None`` when only an archive is here."""
    if not state.populated:
        return None
    try:
        log = read_log(state.path)
        return compare_app(state.path / "App", log, skipped_paths(state.manifest, kept)) if log is not None else "it has no list of its files"
    except (OSError, FileLogError) as error:
        return str(error)


def _measure_src(folder: Path) -> tuple[int, int]:
    """Return the number and the bytes of the files in the ``src`` of a version, without gupkg's own archive and its certificate."""
    if is_reparse_point(folder / SRC_NAME):
        return 0, 0
    count, size = _measure(folder / SRC_NAME)
    own = [path for path in (folder / SRC_NAME / ARCHIVE_NAME, folder / SRC_NAME / CERTIFICATE_NAME) if path.is_file()]
    return count - len(own), size - sum(path.stat().st_size for path in own)


def _measure(folder: Path) -> tuple[int, int]:
    """Return the number and the bytes of the files below *folder*, without following links."""
    files = size = 0
    for base, _, names in os.walk(folder):
        for name in names:
            files += 1
            try:
                size += os.lstat(os.path.join(base, name)).st_size
            except OSError:
                continue
    return files, size


def _count(files: int) -> str:
    """Return a number of files in words."""
    return f"{files} file{'' if files == 1 else 's'}"


def _word(text: str) -> str:
    """Return *text* as one word of a command line."""
    return f'"{text}"' if " " in text else text
