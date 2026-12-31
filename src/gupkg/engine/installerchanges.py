"""Notice what a vendor installer changed outside the staged ``App``, and clean it up.

A vendor installer runs on the computer itself and may leave shortcuts, registry keys and folders behind that gupkg did not make. This module
looks at the places that installers usually write to before and after the run. It is a heuristic: a change in another place is not noticed, and
a change that another program made at the same time is taken for one of the installer.

Usage and API
-------------
``watched_changes(system, stage, name, cleanup)`` is a context manager around the run of the installer. It reports through events and raises
nothing of its own.

Implementation Approach
-----------------------
``System.footprint`` lists the places. When the installer has ended, also by a failure or Ctrl-C, the lists are compared. A new shortcut into
the stage is deleted, because the stage gets another path and the shortcut would lead nowhere; gupkg makes its own from ``[[shortcut]]``. The
package's cleanup script then gets the other changes, since only its author knows which are safe to undo. A last look names what is left. A
cleanup that fails is a warning: the program itself is complete.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from ..catalog.local import is_inside
from ..report.events import Step, Warning, emit
from ..system.port import System, Trace

# The most changes that the warning names; the cleanup script always gets all of them.
_MOST_NAMED = 30


@contextmanager
def watched_changes(system: System, stage: Path, name: str, cleanup: Callable[[Mapping[str, Any]], None] | None) -> Iterator[None]:
    """Compare the computer before and after the block, which runs the installer, and clean up what can be cleaned up.

    Parameters
    ----------
    system : System
        The machine.
    stage : Path
        The staged ``App`` that the installer installs into.
    name : str
        The package and version, for the messages.
    cleanup : callable or None
        Runs the package's cleanup script with ``succeeded`` (whether the installer did) and ``changes``, a list of tables with the keys
        ``kind``, ``where``, ``detail`` and ``new``.

    Yields
    ------
    None
        The block runs the installer.
    """
    before = system.footprint()
    succeeded = False
    try:
        yield
        succeeded = True
    finally:
        # A failure here must not hide how the installer ended.
        try:
            _delete_dead_shortcuts(system, before, stage)
            if cleanup is not None:
                _run_cleanup(cleanup, before, system.footprint(), succeeded)
            _report(before, system.footprint(), name)
        except Exception as error:
            emit(Warning(f"what the installer of {name} changed outside App could not be found out: {error}"))


# --- supporting helpers ---


def _changes(before: Mapping[Trace, str], after: Mapping[Trace, str]) -> list[Trace]:
    """Return what is new or different, in a stable order."""
    return sorted(trace for trace, detail in after.items() if before.get(trace) != detail)


def _delete_dead_shortcuts(system: System, before: Mapping[Trace, str], stage: Path) -> None:
    """Delete each new shortcut that starts something in the stage, and the new folders around it that are empty then."""
    emptied: set[Path] = set()
    new = [Path(trace.where) for trace in _changes(before, system.footprint()) if trace.kind == "shortcut" and trace not in before]
    for path in new:
        if path.suffix.lower() != ".lnk":
            continue
        # A shortcut that cannot be read or deleted stays, and is named with the other changes.
        with suppress(OSError, ValueError):
            if is_inside(Path(system.read_shortcut(path).target_path), stage):
                system.delete_shortcut(path)
                emptied.update(path.parents)
                emit(Step(f"deleted a shortcut that the installer made: {path}", "info"))

    # Other new folders may be the user's own. The inner ones come first.
    for folder in sorted(emptied.intersection(new), reverse=True):
        with suppress(OSError):
            os.rmdir(folder)


def _run_cleanup(
    cleanup: Callable[[Mapping[str, Any]], None], before: Mapping[Trace, str], after: Mapping[Trace, str], succeeded: bool,
) -> None:
    """Run the cleanup script with the changes; whatever goes wrong in it is a warning."""
    changes = [
        {"kind": trace.kind, "where": trace.where, "detail": after[trace], "new": trace not in before} for trace in _changes(before, after)
    ]
    emit(Step(f"running the package's cleanup script for {len(changes)} change(s)", "info"))
    try:
        cleanup({"succeeded": succeeded, "changes": changes})
    except Exception as error:
        emit(Warning(f"the cleanup script failed: {error}"))


def _report(before: Mapping[Trace, str], after: Mapping[Trace, str], name: str) -> None:
    """Name the changes that are left."""
    left = _changes(before, after)
    if not left:
        emit(Step("no change outside App was noticed", "ok"))
        return
    # The text of a variable can be long or secret, so only its name is shown.
    details = {trace: f" ({after[trace]})" if after[trace] and trace.kind != "environment" else "" for trace in left[:_MOST_NAMED]}
    lines = [f"  {trace.kind}: {trace.where}{detail}" for trace, detail in details.items()]
    if len(left) > _MOST_NAMED:
        lines.append(f"  and {len(left) - _MOST_NAMED} more")
    emit(Warning("\n".join((
        f"these places outside App changed while the installer of {name} ran. gupkg does not undo them; a cleanup script can "
        "([source.installer] cleanup):", *lines,
    ))))
