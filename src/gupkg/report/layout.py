"""Lay out a run's events for a person: what is shown, at which column, and as what (issue 039).

Every human rendering of a run (the CLI on a terminal and redirected, the ``.log`` text files, the run view of the UI
programs and the console commands of ``gupkg-manager``) uses this one layout, so they cannot drift apart. The layout reads
event records in their wire shape (``event_to_dict``) and returns ``Line`` values; a painter only draws them (Rich styles,
plain text, a Textual log).

What a person sees, in brief detail:

- One header line for the run: the command, the scope (``user root C:\\...\\opt (...)``) and ``elevated``.
- A package's name at column 0. A package that has nothing else to show (an update that found nothing new) ends on that
  same line with its version and its outcome in words: ``7zip                     26.06          up to date``.
- Inside a package, lines are indented: a phase's name in a column of its own on the first line of the phase, the steps
  after it with their mark (``✓`` done, ``+`` added, ``−`` removed, ``│`` output of a program), warnings and errors at
  column 2 with their hint below. A package that showed detail ends with its outcome at column 2, naming the package.
- Phases have no header and no end line: a phase that shows nothing (skipped, or only internal detail) is not shown; a
  phase that fails without a word says ``✗ failed``.
- Steps of the kind ``detail`` (plans, provenance, restatements of the outcome) are not shown; the log has them.

Full detail (the ``.log`` files) shows everything, with the same columns: detail steps, every phase with its time or
``skipped``, the package folder and the package's log.

Usage and API
-------------
``Layout(detail="brief"|"full", hold=..., unicode=..., problem_words=..., verdict=...)``; ``feed(record)`` returns the lines
an event record adds, ``close()`` the line that ends a package left unfinished (a call that was stopped), ``live_text()`` what
a live line says while a package is held. ``Line`` carries the text (indentation included), its ``role`` (what a painter
styles), the column where wrapped text continues (``hang``), styled ``spans``, and whether it stays ``open`` (written without
a line end) or ``joins`` the open line. ``rich_line(text, hang)`` draws a styled line with a hanging indent.

Implementation Approach
-----------------------
One pass over the records keeps only what the display needs: the open package, whether it has shown anything, the open
phase and whether its name was shown. On a stream (``hold=False``) a package's name is written at once without a line end,
so a run that hangs or is killed still shows which package it was in, and a question or a problem is never swallowed: the
painter ends the open line before any other line. A screen with a live line (``hold=True``) writes the name only when the
package has something to show, or with its outcome when it ends. Every text field is untrusted and is cleaned and cut.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .events import clean_line
from .summary import CHANGED, DOWNLOADED, FAILED, NOT_DONE, REPAIR, hang_of, outcome, reason, version_text

# The longest text of one line that is shown; a longer one is cut and ends with an ellipsis.
MAX_LINE_CHARS = 2000
# The most lines of one step that are shown (a plan of many packages is one step); the rest are counted.
MAX_STEP_LINES = 5000
# Width of the column that names the phase of a line inside a package.
LABEL_WIDTH = 10
# Columns of a one-line outcome: the package name and its version are padded to these widths.
NAME_WIDTH, VERSION_WIDTH = 24, 14
# The marks of each kind of line, on a terminal and as plain ASCII; each is drawn in a field of two columns.
MARKS = {
    True: {"ok": "✓", "add": "+", "remove": "−", "fail": "✗", "skip": "–", "child": "│", "arrow": "→"},
    False: {"ok": "ok", "add": "+", "remove": "-", "fail": "x", "skip": "-", "child": "|", "arrow": "->"},
}
# The Rich style of each role; a role not listed is drawn unstyled. Colour only reinforces what the words and marks say.
STYLES = {
    "run": "bold", "package": "bold", "label": "cyan", "info": "dim", "ok": "green", "add": "green", "remove": "red",
    "fail": "bold red", "child": "dim", "prompt": "bold", "warning": "yellow", "error": "bold red", "hint": "dim",
    "outcome-failed": "red", "outcome-changed": "green", "outcome-not-done": "yellow", "outcome-repair": "yellow",
    "verdict-ok": "bold green", "verdict-failed": "bold red",
}
# The role of an outcome line, by the group of its result.
_OUTCOME_ROLES = {FAILED: "outcome-failed", REPAIR: "outcome-repair", NOT_DONE: "outcome-not-done", CHANGED: "outcome-changed",
                  DOWNLOADED: "outcome-changed"}
# The mark and role of a step, by its kind; an unknown kind is shown as information.
_STEP_KINDS = {"ok": ("ok", "ok"), "add": ("add", "add"), "remove": ("remove", "remove")}


@dataclass(frozen=True)
class Line:
    """One line of a run's output, laid out.

    Attributes
    ----------
    text : str
        The whole line, indentation included, without a line end.
    role : str
        What the line is (``package``, ``ok``, ``warning`` ...): the painter's style, and where a problem goes.
    hang : int
        The column where the text continues when the line is wrapped.
    spans : tuple of (int, int, str)
        Parts of the line with a role of their own (``label``, ``package``): start, end and role.
    open : bool
        The line is written without a line end: a later line may join it.
    joins : bool
        The text continues the open line and ends it.
    package : str or None
        The package the line belongs to (a problem written to another stream is prefixed with it).
    """

    text: str
    role: str = "info"
    hang: int = 0
    spans: tuple[tuple[int, int, str], ...] = ()
    open: bool = False
    joins: bool = False
    package: str | None = None


class Layout:
    """Turn event records into laid-out lines, one record after another.

    Parameters
    ----------
    detail : str, default="brief"
        ``brief`` for a person watching (detail steps and quiet phases are left out), ``full`` for a log file.
    hold : bool, default=False
        Write a package's name only when it has something to show (a screen with a live line); otherwise the name is
        written at once and left open.
    unicode : bool, default=True
        Draw Unicode marks and rules; ``False`` draws ASCII only (redirected output, log files).
    problem_words : tuple of str, default=("WARNING", "ERROR")
        The words that start a warning and an error.
    verdict : bool, default=True
        Draw the verdict and summary of a ``run_end`` record (a UI program draws its own).

    Attributes
    ----------
    package : str or None
        The package whose lines are being laid out.

    Methods
    -------
    feed
        Return the lines one record adds.
    close
        Return the line that ends a package left unfinished.
    live_text
        Return what a live line says now.
    """

    def __init__(
        self, *, detail: str = "brief", hold: bool = False, unicode: bool = True, problem_words: tuple[str, str] = ("WARNING", "ERROR"),
        verdict: bool = True,
    ) -> None:
        self._full = detail == "full"
        self._hold = hold and not self._full
        self._marks = MARKS[bool(unicode)]
        self._unicode = bool(unicode)
        self._warning_word, self._error_word = problem_words
        self._verdict = verdict
        self._links: dict[str, str] = {}
        self.package: str | None = None
        self._shown = False
        self._errored = False
        self._phase: str | None = None
        self._labelled = False

    # -- the records ------------------------------------------------------------------------------------------------------

    def feed(self, record: Mapping[str, Any]) -> list[Line]:
        """Return the lines that *record* adds; a record of an unknown kind adds nothing.

        Parameters
        ----------
        record : mapping
            One event record (``{"event": <name>, ...}``).

        Returns
        -------
        list of Line
            The lines, possibly none.
        """
        kind = record.get("event") if isinstance(record, Mapping) else None
        handler = getattr(self, f"_on_{kind}", None) if isinstance(kind, str) else None
        return handler(record) if handler is not None else []

    def close(self) -> list[Line]:
        """Return the line that ends a package left unfinished (the call ended without its ``package_end``).

        Returns
        -------
        list of Line
            One line naming the package, or none when no package is open.
        """
        if self.package is None:
            return []
        name, mark, words = self.package, self._marks["fail"], "did not finish (see its log)"
        lines = self._quiet_end(name, f"{mark} {words}", "outcome-failed") if not self._shown else [
            Line(f"  {mark:<2} {name} {words}", "outcome-failed", 5, package=name)
        ]
        self._reset()
        return lines

    def use_ascii(self) -> None:
        """Draw ASCII marks from now on (a terminal that turned out unable to draw the Unicode ones)."""
        self._marks, self._unicode = MARKS[False], False

    def live_text(self) -> str | None:
        """Return what a live line says while a package is held: its name and the phase it is in.

        Returns
        -------
        str or None
            ``7zip: Track…``, or ``None`` when no package is open.
        """
        if self.package is None:
            return None
        return f"{self.package}: {self._phase}…" if self._phase else f"{self.package}…"

    def _on_run_start(self, record: Mapping[str, Any]) -> list[Line]:
        """Say once which command runs, in which scope, and whether elevated."""
        lines = self.close()
        command = _clean(record.get("command", "?"), 60)
        # A log names the scope in its header comments already; its run line keeps only the mode.
        scope = _clean((None if self._full else record.get("scope")) or record.get("mode") or "?", 400)
        elevated = record.get("elevated") is True
        if self._unicode:
            text = f"gupkg {command}  ·  {scope}" + ("  ·  elevated" if elevated else "")
        else:
            text = f"gupkg {command} ({scope}{', elevated' if elevated else ''})"
        return [*lines, Line(text, "run")]

    def _on_log_link(self, record: Mapping[str, Any]) -> list[Line]:
        """Remember a package's log, which the full layout names under the package."""
        if isinstance(record.get("package"), str) and isinstance(record.get("log"), str):
            self._links[record["package"]] = record["log"]
        return []

    def _on_package_start(self, record: Mapping[str, Any]) -> list[Line]:
        """Start a package: its name at column 0 (left open on a stream, held on a screen, with its folder in a log)."""
        lines = self.close()
        view = record.get("view") if isinstance(record.get("view"), Mapping) else {}
        name = _clean(view.get("name", "?"), 120)
        self.package, self._shown, self._errored = name, False, False
        self._phase, self._labelled = None, False

        # A log names the folder and the package's own log; a stream writes the name now; a screen holds it.
        if self._full:
            self._shown = True
            path = _clean(view.get("path") or "", 400)
            lines.append(Line(f"{name}  ({path})" if path else name, "package", spans=((0, len(name), "package"),), package=name))
            if name in self._links:
                lines.append(Line(f"  log: {_clean(self._links[name], 400)}", "info", 7, package=name))
            return lines
        if not self._hold:
            lines.append(Line(name, "package", open=True, package=name))
        return lines

    def _on_phase_start(self, record: Mapping[str, Any]) -> list[Line]:
        """Enter a phase: its name is shown with its first visible line."""
        self._phase, self._labelled = _clean(record.get("phase", "?"), 40), False
        return []

    def _on_phase_end(self, record: Mapping[str, Any]) -> list[Line]:
        """End a phase: a log shows its time or that it was skipped; a person sees only a failure that said nothing."""
        status = record.get("status") if isinstance(record.get("status"), str) else "?"
        elapsed = record.get("elapsed")
        seconds = f"{elapsed:.1f}s" if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool) else ""
        lines: list[Line] = []
        # An end whose start was not seen (a log that begins mid-phase) still names its phase.
        if self._phase is None and isinstance(record.get("phase"), str):
            self._phase = _clean(record["phase"], LABEL_WIDTH * 4)
        if self._full:
            mark, words = {"ok": ("ok", seconds), "skipped": ("skip", "skipped"), "failed": ("fail", f"failed {seconds}")}.get(
                status, ("", f"{_clean(status, 20)} {seconds}"))
            lines = self._row(mark, words.strip(), "fail" if status == "failed" else "info")
        elif status == "failed" and not self._labelled:
            lines = self._shown_lines(self._row("fail", "failed", "fail"))
        self._phase, self._labelled = None, False
        return lines

    def _on_step(self, record: Mapping[str, Any]) -> list[Line]:
        """Show a step with its mark; a detail step only in full detail."""
        kind = record.get("kind")
        if kind == "detail" and not self._full:
            return []
        mark, role = _STEP_KINDS.get(kind, ("", "info"))
        # A step may be long (a whole plan): every line is kept, each cut at the line limit.
        text = record.get("text", "")
        return self._shown_lines(self._row(mark, clean_line(text if isinstance(text, str) else str(text)), role))

    def _on_subprocess_line(self, record: Mapping[str, Any]) -> list[Line]:
        """Show one line of a program's output, behind a bar."""
        return self._shown_lines(self._row("child", _clean(record.get("line", ""), MAX_LINE_CHARS), "child"))

    def _on_progress(self, record: Mapping[str, Any]) -> list[Line]:
        """A finished transfer leaves one line with its size; a running one only makes its package visible."""
        task = _clean(record.get("task", "?"), 200)
        done, total, unit = _count(record.get("done")), _count(record.get("total")), record.get("unit", "B")
        if total and done is not None and done >= total:
            return self._shown_lines(self._row("ok", f"{task}  {_amount(total, unit)}", "ok"))
        # A bar is about to be drawn: the package's name line must be complete first.
        if self.package is not None and not self._shown:
            return self._shown_lines([])
        return []

    def _on_prompt(self, record: Mapping[str, Any]) -> list[Line]:
        """Show a question the run is about to ask."""
        indent = "  " if self.package is not None else ""
        return self._shown_lines([Line(f"{indent}? {_clean(record.get('text', ''), MAX_LINE_CHARS)}", "prompt", len(indent) + 2,
                                       package=self.package)])

    def _on_warning(self, record: Mapping[str, Any]) -> list[Line]:
        """Show a warning, in its package at column 2 or at column 0 for the run."""
        return self._shown_lines(self._problem(self._warning_word, record.get("text", ""), None, "warning"))

    def _on_error(self, record: Mapping[str, Any]) -> list[Line]:
        """Show an error and its hint."""
        self._errored = self.package is not None
        return self._shown_lines(self._problem(self._error_word, record.get("text", ""), record.get("hint"), "error"))

    def _on_unreadable(self, record: Mapping[str, Any]) -> list[Line]:
        """Say that part of an events file could not be read (a skipped line is never silent); the open package goes on."""
        text = f"the events file could not be read here ({_clean(record.get('reason', 'unreadable'), 200)})"
        return self._shown_lines(self._problem(self._warning_word, text, None, "warning"))

    def _on_package_end(self, record: Mapping[str, Any]) -> list[Line]:
        """End a package with its outcome: on its name line when it showed nothing else, otherwise at column 2."""
        result = record.get("result") if isinstance(record.get("result"), Mapping) else {}
        # An end whose start was not seen (part of the file was unreadable) still shows its outcome, under the name it gives.
        if self.package is None:
            given = result.get("name") or result.get("package")
            if not isinstance(given, str) or not given:
                return []
            self.package, self._shown = _clean(given, 120), False
        name = self.package
        found = outcome(result)
        role = _OUTCOME_ROLES.get(found.group, "outcome")
        version = version_text(result, arrow=self._marks["arrow"])
        note = reason(result)

        # A quiet package ends on its name line: version, words and the reason.
        if not self._shown:
            rest = f"{version:<{VERSION_WIDTH}} {found.words}" if version else found.words
            lines = self._quiet_end(name, rest + (f" ({note})" if note else ""), role)
        # A package that showed detail ends with its name, words and version; a failure's reason is already above it.
        else:
            text = f"  {self._marks[found.mark]:<2} {name} {found.words}" + (f" {version}" if version else "")
            if note and not (found.group == FAILED and self._errored):
                text += f" ({note})"
            lines = [Line(text, role, 5, package=name)]
        self._reset()
        return lines

    def _on_run_end(self, record: Mapping[str, Any]) -> list[Line]:
        """End the run: close an unfinished package, then the verdict and the summary."""
        lines = self.close()
        if not self._verdict:
            return lines
        code = record.get("exit_code")
        ok = code == 0
        title = "Done" if ok else f"Failed (exit code {_clean(str(code), 20)})"
        header = f"━━ {title} " + "━" * max(3, 60 - len(title)) if self._unicode else f"==> {title}"
        lines.append(Line(header, "verdict-ok" if ok else "verdict-failed"))
        summary = record.get("summary") if isinstance(record.get("summary"), str) else ""
        arrow = self._marks["arrow"]
        texts = [f"    {_clean(part, MAX_LINE_CHARS).replace('→', arrow)}" for part in summary.splitlines()]
        lines.extend(Line(text, "summary", hang_of(text)) for text in texts)
        return lines

    # -- composing lines --------------------------------------------------------------------------------------------------

    def _row(self, mark: str, text: str, role: str) -> list[Line]:
        """Return the lines of one step: the phase's name in its column (first line of the phase only), the mark, the text."""
        inside = self.package is not None
        label = ""
        if self._phase is not None and not self._labelled:
            label, self._labelled = self._phase, True
        # Inside a package every line has the label column; outside one, a line without a phase starts at column 0.
        if inside or self._phase is not None:
            lead = ("  " if inside else "") + label.ljust(LABEL_WIDTH - 1) + " "
            field = f"{self._marks.get(mark, ''):<2} "
        else:
            lead, field = "", f"{self._marks[mark]:<2} " if mark else ""
        start = 2 if inside else 0
        spans = ((start, start + len(label), "label"),) if label else ()
        hang = len(lead) + len(field)
        parts = [_clean(part, MAX_LINE_CHARS) for part in text.splitlines()] or [""]
        if len(parts) > MAX_STEP_LINES:
            parts = [*parts[:MAX_STEP_LINES], f"… {len(parts) - MAX_STEP_LINES} more lines are not shown"]
        lines = [Line(lead + field + parts[0], role, hang, spans, package=self.package)]
        lines.extend(Line(" " * hang + part, role, hang, package=self.package) for part in parts[1:])
        return lines

    def _problem(self, word: str, text: Any, hint: Any, role: str) -> list[Line]:
        """Return a warning or an error: the word and the first line, then its further lines and its hint, indented."""
        indent = "  " if self.package is not None else ""
        parts = _clean(text, MAX_LINE_CHARS * 5).splitlines() or [""]
        lines = [Line(f"{indent}{word}: {parts[0]}", role, len(indent) + 2, package=self.package)]
        lines.extend(Line(f"{indent}  {part}", role, len(indent) + 4, package=self.package) for part in parts[1:50])
        if isinstance(hint, str) and hint.strip():
            hints = _clean(hint, MAX_LINE_CHARS).splitlines()
            lines.append(Line(f"{indent}  hint: {hints[0]}", "hint", len(indent) + 8, package=self.package))
            lines.extend(Line(f"{indent}        {part}", "hint", len(indent) + 8, package=self.package) for part in hints[1:20])
        return lines

    def _shown_lines(self, lines: list[Line]) -> list[Line]:
        """Mark the open package as visible; a held package's name is written first."""
        if self.package is not None and not self._shown:
            self._shown = True
            if self._hold:
                return [Line(self.package, "package", package=self.package), *lines]
            # On a stream the open name line ends with the next line; a bar needs it ended now.
            if not lines:
                return [Line("", "package", joins=True, package=self.package)]
        return lines

    def _quiet_end(self, name: str, rest: str, role: str) -> list[Line]:
        """Return the end of a package that showed nothing: joined to its open name line, or one line on a screen."""
        gap = " " * max(1, NAME_WIDTH - len(name) + 1)
        if self._hold:
            return [Line(f"{name}{gap}{rest}", role, NAME_WIDTH + 1, ((0, len(name), "package"),), package=name)]
        return [Line(f"{gap}{rest}", role, NAME_WIDTH + 1, joins=True, package=name)]

    def _reset(self) -> None:
        """Forget the package that ended."""
        self.package, self._shown, self._errored, self._phase, self._labelled = None, False, False, None, False


def rich_line(line: Any, hang: int) -> Any:
    """Return a styled line that wraps with a hanging indent: continuation lines start at column *hang*, never at 0.

    Parameters
    ----------
    line : rich.text.Text
        The styled line.
    hang : int
        The column where wrapped text continues; 0 (or a line not longer than it) returns *line* itself.

    Returns
    -------
    rich.console.RenderableType
        The line, or a two-column grid whose second column wraps and folds long words such as paths.
    """
    from rich.table import Table

    if hang <= 0 or len(line.plain) <= hang:
        return line
    grid = Table.grid(padding=0)
    grid.add_column(width=hang, no_wrap=True)
    grid.add_column(ratio=1, overflow="fold")
    grid.add_row(line[:hang], line[hang:])
    return grid


def joined(open_line: Line, line: Line) -> Line:
    """Return the whole line that an open line and the line that joins it make, for a terminal that draws it again from column 0.

    Parameters
    ----------
    open_line : Line
        The open line (a package's name).
    line : Line
        The line that joins it (the package's outcome).

    Returns
    -------
    Line
        One line with both texts, the open line's style kept on its part, and the joining line's hanging indent.

    Examples
    --------
    >>> joined(Line("7zip", "package", open=True), Line("  up to date", "outcome", 6, joins=True)).text
    '7zip  up to date'
    """
    shift = len(open_line.text)
    spans = ((0, shift, open_line.role), *open_line.spans, *((start + shift, end + shift, role) for start, end, role in line.spans))
    return Line(open_line.text + line.text, line.role, line.hang, spans, package=line.package)


def styled(line: Line, *, colour: bool = True) -> Any:
    """Return *line* as a Rich ``Text`` with the styles of its role and spans (only bold and dim without *colour*).

    Parameters
    ----------
    line : Line
        A laid-out line.
    colour : bool, default=True
        ``False`` keeps only emphasis.

    Returns
    -------
    rich.text.Text
        The styled text, never parsed as markup.
    """
    from rich.text import Text

    def _style(role: str) -> str:
        """Return the style of *role*, without colour words when colour is off."""
        style = STYLES.get(role, "")
        return style if colour else " ".join(word for word in style.split() if word in ("bold", "dim"))

    text = Text(line.text, style=_style(line.role))
    for start, end, role in line.spans:
        text.stylize(_style(role), start, end)
    return text


# --- supporting helpers ---


def _clean(value: Any, limit: int) -> str:
    """Return *value* as text without control sequences, cut at *limit* characters."""
    text = clean_line(value if isinstance(value, str) else str(value))
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _count(value: Any) -> int | None:
    """Return *value* as a non-negative integer, or ``None`` when it is not one (an event field is untrusted)."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _amount(value: int, unit: Any) -> str:
    """Return an amount of a transfer: a size for bytes, a count otherwise."""
    if unit != "B":
        return f"{value} {_clean(unit, 12)}"
    if value < 1024:
        return f"{value} B"
    amount = float(value)
    for name in ("KiB", "MiB", "GiB"):
        amount /= 1024
        if amount < 1024:
            return f"{amount:.1f} {name}"
    return f"{amount / 1024:.1f} TiB"


def lines_text(lines: Sequence[Line]) -> str:
    """Return *lines* as plain text the way a stream writes them: open lines continued by the lines that join them.

    Parameters
    ----------
    lines : sequence of Line
        Laid-out lines in order.

    Returns
    -------
    str
        The text, each line ended by a newline.

    Examples
    --------
    >>> lines_text([Line("a", open=True), Line(" b", joins=True), Line("c")])
    'a b\\nc\\n'
    """
    out, open_line = [], False
    for line in lines:
        if line.joins and open_line:
            out.append(line.text + "\n")
            open_line = False
            continue
        if open_line:
            out.append("\n")
            open_line = False
        # A joining line whose open line was already ended stands on its own, under its package's name.
        if line.joins:
            if line.text:
                out.append((line.package or "") + line.text + "\n")
            continue
        out.append(line.text + ("" if line.open else "\n"))
        open_line = line.open
    if open_line:
        out.append("\n")
    return "".join(out)
