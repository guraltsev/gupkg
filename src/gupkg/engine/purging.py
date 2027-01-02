"""Say what ``uninstall --purge`` would destroy, and which other copies of each version there are.

Usage and API
-------------
``judge_purge(scope, view, compare=...)`` returns a ``PurgeReport``: the steps that explain, the question to ask, and the facts for ``--json``.

Implementation Approach
-----------------------
Nothing is changed, no vendor is asked and no archive is read, so the answer comes at once also for a large program. Only when somebody is asked,
the copies of raw files in the sources are read once and compared with their checksums: that is what the answer depends on. That a copy was packed
correctly is known from the certificate beside it (``gupkg.engine.certificate``); comparing its checksum takes long and is left to ``--check``. The files of ``App`` are compared with their
log by size and time, because a copy holds the files of the log and not what a program or its user changed since. Such changes are in a copy only
when a source has them as a version of the user's own (``gupkg.engine.ownversions``).
"""

from __future__ import annotations

import os
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from ..core import format_bytes
from ..catalog.stores import connect_stores
from ..model.plan import PlanStep
from ..model.scope import Scope
from ..model.state import PackageFiles, PackageView, VersionState
from ..model.version import SAVED_NAME, SRC_NAME, command_name
from ..payload import extra_files, files_in, raw_files, read_saved
from ..services.artifact import hash_file
from ..services.safepath import is_reparse_point
from .backup import read_src
from .certificate import Certificate, read_certificate
from .filelog import Difference, FileLogError, compare_app, read_log, skipped_paths
from .ownversions import find_own
from .packed import PackError, edited_markers
from .planner import from_vendor
from .receipts import read_receipt
from .sourcefolder import NewFile, require_outside_roots
from .sourcing import SourceCopy, list_copies, why_untrusted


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


def judge_purge(scope: Scope, view: PackageView, *, compare: bool = False) -> PurgeReport:
    """Look for other copies of everything that a purge of a package deletes.

    Parameters
    ----------
    scope : Scope
        The scope of the run, with its sources.
    view : PackageView
        The package, which is on disk.
    compare : bool
        Read the copies of raw files in the sources. Without it the steps say which of them were not read.

    Returns
    -------
    PurgeReport
        The steps, the question and the facts.
    """
    # An uninstall needs no source, so nobody has looked yet which ones are connected.
    scope = connect_stores(scope)
    steps: list[PlanStep] = []
    for source in scope.stores:
        # A source that leads into a root, perhaps to this very package, has no other copy.
        try:
            require_outside_roots(source / view.name.rsplit("/", 1)[-1], scope.root)
        except PackError as error:
            scope = replace(scope, stores=tuple(item for item in scope.stores if item != source))
            steps.append(PlanStep(f"{scope.source_name(source)} does not count as a copy: {error}", "info"))
    verdicts: list[str] = []
    versions: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []
    for state in view.local.versions:
        if state.populated or state.packed:
            facts = _judge_version(scope, view, state, steps, verdicts)
            versions.append(facts)

        # What the user keeps in src goes with the folder, also when the version has no files of its own.
        if files := _judge_src(scope, view, state, steps, verdicts, compare):
            sources.append({"version": state.name, "files": files})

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
    return PurgeReport(tuple(steps), question, {"versions": versions, "src": sources, "data_files": files, "data_size": size, "verdicts": verdicts})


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
        why = "to compare the checksum of the archive too" if best.certified else "to prove and certify it"
        steps.append(PlanStep(f'{state.name}: {why} (reads the whole archive): gupkg --root "{scope.root}" pkg pack {name} -o {_word(best.source)} --check'))

    # Files that were changed can be an own version in a source. The purge deletes one in the root.
    own = find_own(view.name, state, view.local.kept, [source for source in scope.stores if why_untrusted(scope, source) is None], root=False) if state.populated else None
    raws = (*raw_files(state.manifest.source), *extra_files(state.manifest.source)) if recoverable else ()
    if recoverable and state.manifest.source.on_drive:
        raws = tuple(raw for raw in raws if (raw.file or raw.url) in state.manifest.source.drive_files)
    found = [[scope.source_name(source) for source in scope.stores
              if any(not item.refused for item in files_in(source / view.name.rsplit("/", 1)[-1] / state.name, raw))] for raw in raws]
    has = ", ".join(dict.fromkeys(name for names in found for name in names)) if found and all(found) else ""
    raw_there = f"{state.name}: {has} has the files that it is made from, which were not read"

    # The best way back decides what the question says.
    if certified:
        verdicts.append(f"{state.name} has a certified copy in {certified[0].source}.")
    elif same:
        verdicts.append(f"{state.name} has a copy in {same[0].source}, but it is not certified: nothing shows that it was packed correctly. `--check` proves it (command above).")
    elif recoverable and state.manifest.source.on_drive:
        source = state.manifest.source
        address = ", ".join(source.drive_files) + ("" if source.download_url in source.drive_files else " in a src") + from_vendor(source)
        steps.append(PlanStep(raw_there if has else f"{state.name}: no copy in a connected source; it can be built again only from {address}"))
        verdicts.append(f"{state.name} can be built again only from {address}; " + (f"{has} has it." if has else "whether every file is still there was not checked."))
    elif recoverable:
        steps.append(PlanStep(raw_there if has else
                              f"{state.name}: no copy in a connected source; it has to come from its vendor again, who may not have it any more"))
    elif own is None:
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
    elif changed and own is None:
        steps.append(PlanStep(f"{state.name}: these changes in App are in no copy: {changed}", "remove"))
        count = len(changed.modified) + len(changed.missing) + len(changed.extra)
        verdicts.append(f"The App of {state.name} has {_count(count)} changed, added or deleted since it was recorded; that is in no copy.")
    edited = _edited_markers(view, state, bool(same))
    if own is not None and (changed or edited or not same):
        proof = read_certificate(own)
        known = "certified" if isinstance(proof, Certificate) else f"not certified: {proof}"
        steps.append(PlanStep(f"{state.name}: App as it is now is in {scope.source_name(own.parent.parent)} as version {own.name} ({own}), compared by size and time; {known}", "ok"))
        verdicts.append(f"{state.name} as it is now is in {scope.source_name(own.parent.parent)} as version {own.name}, compared by size and time{'' if known == 'certified' else ', but it is not certified'}.")
    elif edited:
        steps.append(PlanStep(f"{state.name}: you changed {edited}, which marks the program as portable; that is in no copy", "remove"))
        verdicts.append(f"{edited} was changed, and that is in no copy.")
    if state.packed:
        steps.append(PlanStep(f"{state.name}: the packed files in {state.path} are deleted too", "remove"))
        verdicts.append(f"The packed files of {state.name} in this folder are deleted too.")
    return {
        "version": state.name, "recoverable": recoverable, "copies": [copy.to_data() for copy in copies],
        "changed": changed if isinstance(changed, str) else None if changed is None else str(changed),
        "changed_in": str(own) if own is not None and (changed or edited) else None,
    }


def _describe(copy: SourceCopy) -> str:
    """Return what is known about one copy."""
    number = f" as version {copy.folder.name}" if copy.renamed else ""
    if copy.kind == "same":
        proof = (f"certified on {datetime.fromisoformat(copy.certified).astimezone():%Y-%m-%d} as packed correctly; the checksum of the archive was not compared now" if copy.certified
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


def _judge_src(scope: Scope, view: PackageView, state: VersionState, steps: list[PlanStep], verdicts: list[str], compare: bool) -> list[dict[str, Any]]:
    """Add the steps and the verdict of what is in the ``src`` of a version, and return the facts of each file."""
    src = state.path / SRC_NAME
    try:
        files = read_src(state).files
    except (OSError, PackError) as error:
        steps.append(PlanStep(f"{state.name}: what is in {src} is not known: {error}", "remove"))
        verdicts.append(f"{src} is deleted too, and what is in it is not known.")
        return []
    if not files:
        return []
    sizes = [item.path.stat().st_size for item in files]
    steps.append(PlanStep(f"{state.name}: {_count(len(files))} in {src}, {format_bytes(sum(sizes))}, are deleted too", "remove"))

    # Only a file with a recorded checksum can be recognised elsewhere.
    facts, alone = [], []
    for item, size in zip(files, sizes, strict=True):
        copies, unread = [], []
        for source in scope.stores if item.sha256 is not None else ():
            folder = source / view.name.rsplit("/", 1)[-1] / state.name / SRC_NAME
            place, there = scope.source_name(source), _same_size(folder, item, size)
            if there is not None and not compare:
                unread.append(place)
            elif there is not None and _has_checksum(there, item.sha256):
                copies.append(place)
        words = f"the same file is in {', '.join(copies)}, compared now" if copies else (
            f"{', '.join(unread)} has a file of this name and size, which was not read: gupkg compares it when it asks somebody" if unread else "gupkg knows of no copy of it")
        steps.append(PlanStep(f"{state.name}: {item.file} ({format_bytes(size)}): {words}", "ok" if copies else "info"))
        alone += [] if copies else [item.file]
        facts.append({"file": item.file, "size": size, "copies": copies, "not_compared": unread})
    offline = f" Not connected, so not checked: {', '.join(scope.source_name(item) for item in scope.offline_stores)}." if alone and scope.offline_stores else ""
    verdicts.append(f"{src} ({_count(len(files))}, {format_bytes(sum(sizes))}) is deleted too; " + (
        f"gupkg knows of no {'compared ' if any(item['not_compared'] for item in facts) else ''}copy of {', '.join(alone)}.{offline}" if alone else "each file has a copy in a source, compared now."))
    return facts


def _same_size(src: Path, item: NewFile, size: int) -> Path | None:
    """Return the file in the ``src`` of a source that may be a copy: by its name or its note, never behind a link."""
    saved = [note.file for note in read_saved(src)[0] if note.sha256 == item.sha256] if (src / SAVED_NAME).is_file() else []
    for name in (item.file, *saved):
        path = src / name
        if path.is_file() and path.stat().st_size == size and not any(is_reparse_point(part) for part in (path, *path.parents)[: len(Path(name).parts) + 3]):
            return path
    return None


def _has_checksum(path: Path, sha256: str) -> bool:
    """Return whether a file can be read and is the one with this checksum."""
    with suppress(OSError):
        return hash_file(path, task=f"comparing {path.name}")[0] == sha256
    return False


def _edited_markers(view: PackageView, state: VersionState, is_copied: bool) -> str:
    """Return the markers of a portable program that somebody changed, in words; a vendor's own file does not count when he is the way back."""
    if not state.populated or state.manifest is None:
        return ""
    noted = (read_receipt(view.path, state.name).data or {}).get("markers")
    with suppress(OSError):
        return " and ".join(map(str, edited_markers(state, view.local.kept, noted if isinstance(noted, dict) and not is_copied else None)))
    return ""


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
