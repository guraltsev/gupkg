"""Draw a run's events on the console, in colour on a terminal and as plain text elsewhere, and as text in the log files.

What is shown, and where, is decided by ``gupkg.report.layout`` (issue 039); this module only draws it. On a terminal
lines are styled with Rich (phase names cyan, ``✓`` and ``+`` green, ``−`` and failures red, warnings yellow, program
output dim), a download has a live bar that leaves one lasting line, and a long line wraps under its own text. When output
is redirected, when ``NO_COLOR`` is set, or when ``TERM`` is ``dumb``, the same lines are plain ASCII text: no escape
codes, no carriage returns, ASCII marks (``ok + - x |``) and a ``==>`` verdict. The closing summary is always the last
thing printed.

A package's name is written as soon as the package starts, without a line end; a package with nothing else to show ends on
that line. Every other line, a question, and a warning or error written to the other stream end the open line first, so
a question is never swallowed and a run that stops still shows which package it was in.

Usage and API
-------------
Create ``ConsoleReporter(stream=None)`` and give it to the run (see ``gupkg.report.events.use_reporter``). ``stream``
defaults to the current standard output; pass ``sys.stderr`` to keep standard output for a machine-readable document.
With ``problems_to_stderr`` warnings and errors go to standard error, prefixed with their package. ``PlainFormatter``
turns events into the full-detail text lines of the ``.log`` files.

Implementation Approach
-----------------------
One ``handle`` method dispatches under a lock, because child processes report from reader threads. Rich renders only in
terminal mode, and only ``Text`` objects reach it, so brackets in package output stay literal. The plain path never raises
on text its stream cannot encode: unencodable characters are replaced.
"""

from __future__ import annotations

import dataclasses
import os
import sys
import threading
from typing import Any, TextIO

from .events import Diagnostic, Progress, event_to_dict
from .layout import Layout, Line, joined, rich_line, styled

# The roles of the lines that go to the problem stream when problems are separated.
PROBLEM_ROLES = frozenset({"warning", "error", "hint"})


# ---------------------------------------------------------------------------
# Text shared by every renderer
# ---------------------------------------------------------------------------


def format_bytes(value: int) -> str:
    """Render a byte count compactly, for example ``74.0 MiB``.

    Parameters
    ----------
    value : int
        Number of bytes.

    Returns
    -------
    str
        The count with a binary unit.

    Examples
    --------
    Basic usage:

    >>> format_bytes(512)
    '512 B'
    >>> format_bytes(2048)
    '2.0 KiB'
    >>> format_bytes(74 * 1024 * 1024)
    '74.0 MiB'

    Edge cases:

    >>> format_bytes(0)
    '0 B'
    >>> format_bytes(1024 ** 4)
    '1.0 TiB'
    """
    if value < 1024:
        return f"{value} B"
    amount = float(value)
    for unit in ("KiB", "MiB", "GiB"):
        amount /= 1024
        if amount < 1024:
            return f"{amount:.1f} {unit}"
    return f"{amount / 1024:.1f} TiB"


def format_progress(event: Progress) -> str:
    """Render one progress event as the text of a transfer that is still running.

    Parameters
    ----------
    event : Progress
        The progress event to describe.

    Returns
    -------
    str
        The task name with the amount done, the total and the percentage.

    Examples
    --------
    Basic usage:

    >>> from gupkg.report.events import Progress
    >>> format_progress(Progress('download', 1024, 4096))
    'download: 1.0 KiB / 4.0 KiB (25%)'
    >>> format_progress(Progress('download', 2048, None))
    'download: 2.0 KiB received'

    Variations:

    >>> format_progress(Progress('files', 3, 12, unit='files'))
    'files: 3 files / 12 files (25%)'
    """
    # Byte transfers read as sizes; any other unit is shown as plain counts.
    show = format_bytes if event.unit == "B" else (lambda n: f"{n} {event.unit}")
    if event.total is None:
        return f"{event.task}: {show(event.done)}" + (" received" if event.unit == "B" else "")
    percentage = min(event.done / event.total * 100, 100) if event.total else 100
    return f"{event.task}: {show(event.done)} / {show(event.total)} ({percentage:.0f}%)"


class PlainFormatter:
    """Turn events into the full-detail text lines of a log file: ASCII marks, no colour, no carriage returns.

    A transfer that never completed leaves its last progress line when the log is finished, so an interrupted download
    shows how far it got.

    Methods
    -------
    feed
        Return the lines *event* adds.
    finish
        Return the last line of every transfer that ended without completing.
    """

    def __init__(self) -> None:
        self._layout = Layout(detail="full", unicode=False)
        self._pending: dict[str, Progress] = {}

    def feed(self, event: Any) -> list[str]:
        """Return the lines *event* adds.

        Parameters
        ----------
        event : object
            Any report event.

        Returns
        -------
        list of str
            The plain text lines for the event, possibly empty.
        """
        # A running transfer is remembered, not written; a finished one is forgotten and written by the layout.
        if isinstance(event, Progress):
            if event.total is not None and 0 < event.total <= event.done:
                self._pending.pop(event.task, None)
            else:
                self._pending[event.task] = event
                return []
        if isinstance(event, Diagnostic):
            return []
        return [line.text for line in self._layout.feed(event_to_dict(event)) if not (line.joins and not line.text)]

    def link(self, package: str, log: str) -> None:
        """Remember the log of *package*, which is named under the package when it starts.

        Parameters
        ----------
        package : str
            The package name.
        log : str
            The path of its text log.
        """
        self._layout.feed({"event": "log_link", "package": package, "log": log})

    def finish(self) -> list[str]:
        """Return the last line of every transfer that ended without completing.

        Returns
        -------
        list of str
            One line per unfinished transfer.
        """
        lines = [f"    {format_progress(item)} (did not complete)" for item in self._pending.values()]
        self._pending.clear()
        return lines


# ---------------------------------------------------------------------------
# The console reporter
# ---------------------------------------------------------------------------


class ConsoleReporter:
    """Print a run's events to a stream, in colour on a terminal and as plain text otherwise.

    Parameters
    ----------
    stream : TextIO, optional
        Destination; ``None`` means the current ``sys.stdout`` at each write,
        so output redirected later is still honoured.
    console : rich.console.Console, optional
        A prepared Rich console (tests record with one); when given it decides
        the destination and whether the output is a terminal.
    problems_to_stderr : bool, default=False
        Print warnings and errors (with their package's name in front) on standard error (or *problems_stream*) and
        everything else on *stream*.
    problems_stream, problems_console : optional
        Destination (plain text) and prepared Rich console (terminal) for the
        problems when *problems_to_stderr* is set; the current ``sys.stderr``
        by default.
    color : str, default="auto"
        The ``[ui] color`` setting: ``never`` prints plain text even on a terminal, ``always`` draws with Rich even when
        output is redirected, ``auto`` decides by the terminal. ``NO_COLOR`` and ``TERM=dumb`` still turn colour off for ``auto``.

    Methods
    -------
    handle
        Render one event.
    """

    def __init__(
        self,
        stream: TextIO | None = None,
        *,
        console: Any = None,
        problems_to_stderr: bool = False,
        problems_stream: TextIO | None = None,
        problems_console: Any = None,
        color: str = "auto",
    ) -> None:
        self._stream = stream
        self._problems_to_stderr = problems_to_stderr
        self._problems_stream = problems_stream
        self._problems_console = problems_console
        self._lock = threading.RLock()
        self._tasks: dict[str, Any] = {}
        self._progress: Any = None
        self._open = False
        self._open_line: Line | None = None
        self._drawn = 0

        # Decide the mode once: colour only for a real terminal that has not
        # opted out through NO_COLOR or TERM=dumb.
        if console is not None and stream is None:
            self._stream = console.file
        probe = console.file if console is not None else (stream or sys.stdout)
        is_terminal = console.is_terminal if console is not None else _is_terminal(probe)
        automatic = bool(is_terminal) and not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb"
        self.fancy = color == "always" or (color == "auto" and automatic)
        self._console = None
        if self.fancy:
            from rich.console import Console

            self._console = console or Console(file=stream, highlight=False)
        self._layout = Layout(unicode=self.fancy)

    def handle(self, event: Any) -> None:
        """Render one event.

        Parameters
        ----------
        event : object
            Any report event.
        """
        if isinstance(event, Diagnostic):
            return
        with self._lock:
            lines = self._layout.feed(event_to_dict(event))
            # A terminal whose encoding cannot draw the marks falls back to plain text for the rest of the run.
            if self.fancy:
                try:
                    self._drawn = 0
                    self._draw(event, lines)
                    return
                except UnicodeEncodeError:
                    self.fancy = False
                    self._layout.use_ascii()
                    self._drop_unfinished_progress()
                    # The lines already drawn stay; the rest are drawn as plain text.
                    lines = [_ascii(line) for line in lines[self._drawn:]]
            for line in lines:
                self._write_plain(line)

    # -- plain ---------------------------------------------------------------

    def _write_plain(self, line: Line) -> None:
        """Write one laid-out line as plain text: an open line keeps its line end for later, a problem may go to its own stream."""
        main = self._stream or sys.stdout
        line = self._settle(line, lambda: self._write(main, "\n"))
        if line is None:
            return
        if self._problems_to_stderr and line.role in PROBLEM_ROLES:
            main.flush()
            problems = self._problems_stream or sys.stderr
            # Under its package on one terminal; named when the two streams are read apart (either is redirected).
            together = _is_terminal(problems) and _is_terminal(main)
            self._write(problems, (line if together else _named(line)).text + "\n")
            return
        self._write(main, line.text + ("" if line.open else "\n"))
        self._open = line.open

    def _write(self, stream: TextIO, text: str) -> None:
        """Write *text*, replacing characters the stream cannot encode, and flush."""
        try:
            stream.write(text)
        except UnicodeEncodeError:
            encoding = getattr(stream, "encoding", None) or "ascii"
            stream.write(text.encode(encoding, "replace").decode(encoding))
        stream.flush()

    def _settle(self, line: Line, end_open) -> Line | None:
        """Join *line* to the open line, or end the open line first; return what is left to write (``None`` when nothing)."""
        if line.joins:
            if self._open:
                self._open = False
                return dataclasses.replace(line, joins=False)
            # The open line was already ended: a joining line stands on its own, under its package's name.
            return dataclasses.replace(line, text=(line.package or "") + line.text, joins=False) if line.text else None
        if self._open:
            self._open = False
            end_open()
        return line

    # -- terminal ------------------------------------------------------------

    def _draw(self, event: Any, lines: list[Line]) -> None:
        """Draw the laid-out lines with Rich, then move a download's live bar."""
        console = self._console
        # A bar must be gone before a lasting line is printed: any other event ends a transfer that never completed, and a
        # completed transfer removes its own bar before its lasting line.
        running = isinstance(event, Progress) and not (event.total is not None and 0 < event.total <= event.done)
        if not isinstance(event, Progress):
            self._drop_unfinished_progress()
        elif not running:
            self._draw_progress(event)
        for line in lines:
            # An outcome that joins its package's open name line redraws the whole line from column 0, so a long one wraps
            # under its own text rather than at the terminal's edge.
            if line.joins and line.text and self._open and self._open_line is not None:
                from rich.control import Control

                whole = joined(self._open_line, line)
                self._open, self._open_line = False, None
                console.control(Control.move_to_column(0))
                console.print(rich_line(styled(whole), whole.hang))
                self._drawn += 1
                continue
            line = self._settle(line, lambda: console.print())
            if line is None:
                self._drawn += 1
                continue
            target = console
            if self._problems_to_stderr and line.role in PROBLEM_ROLES:
                if self._problems_console is None:
                    from rich.console import Console

                    self._problems_console = Console(stderr=True, highlight=False)
                target = self._problems_console
                line = line if target.is_terminal and console.is_terminal else _named(line)
            if line.open:
                target.print(styled(line), end="")
            else:
                target.print(rich_line(styled(line), line.hang))
            self._open = line.open
            self._open_line = line if line.open else None
            self._drawn += 1
        if running:
            self._draw_progress(event)

    def _draw_progress(self, event: Progress) -> None:
        """Move the transient bar of a transfer; a completed transfer removes it (the layout wrote its lasting line)."""
        from rich.progress import (
            BarColumn, DownloadColumn, MofNCompleteColumn, Progress as RichProgress,
            TextColumn, TransferSpeedColumn,
        )

        # A completed transfer only removes its bar.
        if event.total is not None and 0 < event.total <= event.done:
            if event.task in self._tasks and self._progress is not None:
                self._progress.remove_task(self._tasks.pop(event.task))
                if not self._tasks:
                    self._progress.stop()
                    self._progress = None
            return

        # Start the bar lazily; it is transient, so it disappears when stopped.
        if self._progress is None:
            counts = DownloadColumn(binary_units=True) if event.unit == "B" else MofNCompleteColumn()
            columns = [TextColumn("  {task.description}"), BarColumn(), counts]
            if event.unit == "B":
                columns.append(TransferSpeedColumn())
            self._progress = RichProgress(*columns, console=self._console, transient=True, auto_refresh=False)
            self._progress.start()
        # Register the task on first sight, then move its bar to the new position.
        if event.task not in self._tasks:
            self._tasks[event.task] = self._progress.add_task(event.task, total=event.total)
        self._progress.update(self._tasks[event.task], completed=event.done, total=event.total, refresh=True)

    def _drop_unfinished_progress(self) -> None:
        """Remove a bar whose transfer ended without completing, before other text prints."""
        if self._progress is not None:
            self._progress.stop()
            self._progress = None
            self._tasks.clear()


def _named(line: Line) -> Line:
    """Return a problem line as it reads on a stream of its own (redirected): its package's name in front, without the indent."""
    if not line.package:
        return line
    return dataclasses.replace(line, text=f"{line.package}: {line.text.lstrip()}", hang=0, spans=())


def _ascii(line: Line) -> Line:
    """Return *line* with the Unicode marks of a terminal replaced by their ASCII forms (for a terminal that cannot draw them)."""
    text = line.text
    for unicode, plain in (("✓ ", "ok"), ("−", "-"), ("✗", "x"), ("–", "-"), ("│", "|"), ("→", "->"), ("·", ";"), ("━", "=")):
        text = text.replace(unicode, plain)
    return dataclasses.replace(line, text=text)


def _is_terminal(stream: Any) -> bool:
    """Return whether *stream* is an interactive terminal."""
    isatty = getattr(stream, "isatty", None)
    try:
        return bool(isatty and isatty())
    except (OSError, ValueError):
        return False
