"""Turn the event records of a ``gupkg`` run into styled Rich lines for the UI programs, and results into the closing verdict.

The lines are laid out by ``gupkg.report.layout``, the layout the CLI uses too (issue 039), so the run view, the console
commands of ``gupkg-manager`` and the CLI show the same thing: one line per package that has nothing else to say, its outcome
on that line; the detail of a package that did something, indented under its name, a phase's name in a column of its own;
warnings and errors with ``Warning:`` and ``Error:``; a progress line for transfers; and a verdict and summary that the caller
writes last. Nothing is markup: every piece of text comes from a package, the network or a hook, so it is stripped of escape
sequences, control characters and bidirectional overrides and put into a ``rich.text.Text`` as literal characters. Nothing
relies on colour alone.

A sink with a live line (``Sink.live``, the run view) gets a package's name only once the package has something to show, or
with its outcome; meanwhile the live line says which package runs and in which phase. A sink without one (a console) gets the
name at once, as a line that stays open (``Row.open``) and is either ended by the next line or joined by the outcome.

Usage and API
-------------
``EventRenderer(colour, hold=..., unicode=...)``: ``feed(records)`` returns the ``Row`` lines that a batch of records adds;
``progress_text()`` is the live line (a running transfer, or the held package); ``close()`` ends a package that a call left
unfinished; ``finish()`` returns a closing note when output was left out; ``run_warnings`` are the warnings of the runs
themselves. ``verdict_lines(exit_code, summary)`` returns the header and indented summary that end a log;
``summary_lines`` and ``count_words`` (from ``gupkg.report.summary``) build them from result entries. ``renderable(line)``
draws a ``Row`` with its hanging indent.

Implementation Approach
-----------------------
Volume is bounded so that a hostile or runaway event stream cannot freeze the display: a line is cut at ``MAX_LINE_CHARS``
and, past ``MAX_DETAIL_LINES`` shown detail lines (steps and child-process output), only a count of the omitted lines is kept,
while package lines, warnings, errors and outcomes are always shown.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from rich.text import Text

from gupkg.report.events import clean_line
from gupkg.report.layout import Layout, Line, rich_line, styled
from gupkg.report.summary import count_words, hang_of, summary_lines

__all__ = [
    "EventRenderer", "Note", "Row", "count_words", "format_bytes", "literal", "monochrome", "progress_line", "renderable", "summary_lines",
    "verdict_lines",
]

# The longest line that is shown; a longer one is cut and ends with an ellipsis.
MAX_LINE_CHARS = 2000
# Detail lines (steps and child-process output) shown per renderer; the rest is counted, never kept.
MAX_DETAIL_LINES = 10000
# Width of the filled part of a progress bar.
BAR_WIDTH = 20
# The roles of the detail lines that count toward the limit.
_DETAIL_ROLES = frozenset({"info", "ok", "add", "remove", "child", "fail"})


class Row(Text):
    """A styled line that knows where it wraps and whether it stays open.

    Attributes
    ----------
    hang : int
        The column where wrapped text continues.
    open : bool
        Written without a line end: the next row either ends it or joins it.
    joins : bool
        Continues the open row and ends it.
    package : str or None
        The package the line belongs to.
    """

    hang: int = 0
    open: bool = False
    joins: bool = False
    package: str | None = None


class Note(Text):
    """A line of a confirmation that must stay in view next to the question (what stays, how to undo it).

    A console prints it where it is, after the list and just before the question; a dialog, whose question is at the top and
    whose list scrolls, shows it under the question.
    """


def _row(line: Line, colour: bool) -> Row:
    """Return the ``Row`` of a laid-out line, styled by its role."""
    text = styled(line, colour=colour)
    row = Row(text.plain, style=text.style, spans=text.spans)
    row.hang, row.open, row.joins, row.package = line.hang, line.open, line.joins, line.package
    return row


def renderable(line: Text) -> Any:
    """Return *line* ready to draw: a ``Row`` wraps under its own text, never at column 0.

    Parameters
    ----------
    line : Text
        A line from the renderer (a ``Row``) or any other ``Text``.

    Returns
    -------
    rich.console.RenderableType
        The line itself, or a grid with a hanging indent.
    """
    return rich_line(line, getattr(line, "hang", 0))


# ---------------------------------------------------------------------------
# Text that is safe to show
# ---------------------------------------------------------------------------


def literal(value: Any, *, limit: int = MAX_LINE_CHARS) -> str:
    """Return *value* as text that is safe to show.

    Parameters
    ----------
    value : object
        Any value; a non-string is converted with ``str``.
    limit : int
        The longest result in characters; a longer text is cut and ends with an ellipsis.

    Returns
    -------
    str
        The text without escape sequences, control characters or bidirectional overrides.

    Examples
    --------
    Basic usage:

    >>> literal('plain text')
    'plain text'
    >>> literal(42)
    '42'
    >>> literal('\\x1b[31mred\\x1b[0m')
    'red'

    Edge cases:

    >>> literal('abcdefghij', limit=5)
    'abcd…'
    """
    text = clean_line(value if isinstance(value, str) else str(value))
    return text if len(text) <= limit else text[: limit - 1] + "…"


def format_bytes(value: Any) -> str:
    """Render a byte count compactly, for example ``74.0 MiB``.

    Parameters
    ----------
    value : object
        A byte count (an untrusted event field).

    Returns
    -------
    str
        The count with a binary unit, or ``?`` when *value* is not a non-negative number.

    Examples
    --------
    Basic usage:

    >>> format_bytes(512)
    '512 B'
    >>> format_bytes(5 * 1024 * 1024)
    '5.0 MiB'

    Edge cases:

    >>> format_bytes(-1)
    '?'
    >>> format_bytes('lots')
    '?'
    >>> format_bytes(True)
    '?'
    """
    # Reject anything that is not a plain non-negative number, then pick the largest unit that keeps the amount below 1024.
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return "?"
    if value < 1024:
        return f"{int(value)} B"
    amount = float(value)
    for unit in ("KiB", "MiB", "GiB"):
        amount /= 1024
        if amount < 1024:
            return f"{amount:.1f} {unit}"
    return f"{amount / 1024:.1f} TiB"


def progress_line(task: Any, done: Any, total: Any, unit: Any) -> str:
    """Render one transfer as ``task  [#####-----]  done / total`` with percentage, in text that is safe to show.

    Parameters
    ----------
    task : object
        The name of the transfer.
    done : object
        Units transferred so far (an untrusted event field).
    total : object
        Units expected, or a falsy value when unknown.
    unit : object
        ``"B"`` for bytes, otherwise a short unit name.

    Returns
    -------
    str
        One line; without a usable *done* it says that progress is unknown, without a *total* it shows only what was received.

    Examples
    --------
    Basic usage:

    >>> progress_line('download', 1024, 4096, 'B')
    'download  [█████░░░░░░░░░░░░░░░]  1.0 KiB / 4.0 KiB  25%'
    >>> progress_line('download', 2048, None, 'B')
    'download: 2.0 KiB received'

    Edge cases:

    >>> progress_line('download', None, 10, 'B')
    'download: progress unknown'
    >>> progress_line('files', 3, 12, 'files')
    'files  [█████░░░░░░░░░░░░░░░]  3 files / 12 files  25%'
    """
    # Choose how amounts are written and clean every untrusted field before it is formatted.
    show = format_bytes if unit == "B" else (lambda number: f"{number} {literal(unit, limit=12)}")
    done_n, total_n = _count(done), _count(total)
    label = literal(task, limit=80)
    if done_n is None:
        return f"{label}: progress unknown"

    # With a known total, draw the bar and the percentage.
    if not total_n:
        return f"{label}: {show(done_n)}" + (" received" if unit == "B" else "")
    share = min(done_n / total_n, 1.0)
    filled = round(share * BAR_WIDTH)
    return f"{label}  [{'█' * filled}{'░' * (BAR_WIDTH - filled)}]  {show(done_n)} / {show(total_n)}  {share * 100:.0f}%"


def monochrome(line: Text) -> Text:
    """Return *line* without any colour, so the words and marks carry every meaning.

    Parameters
    ----------
    line : Text
        A styled line.

    Returns
    -------
    Text
        The same text with only emphasis (bold, dim, italic, underline, reverse) kept.
    """
    # Only emphasis survives; any colour word of the style is dropped.
    kept_styles = frozenset({"bold", "dim", "italic", "underline", "reverse"})
    kept = " ".join(word for word in str(line.style).split() if word in kept_styles)
    plain = Text(line.plain, style=kept)
    # A row keeps where it wraps and whether it stays open.
    if isinstance(line, Row):
        row = Row(line.plain, style=kept)
        row.hang, row.open, row.joins, row.package = line.hang, line.open, line.joins, line.package
        return row
    return plain


def verdict_lines(exit_code: int, summary: Sequence[str], *, plain: bool = False, colour: bool = True) -> list[Text]:
    """Return the header and the indented summary that end a log: ``━━ Done`` or ``━━ Failed (exit code N)`` come last.

    Parameters
    ----------
    exit_code : int
        The combined exit code of the run; zero is success.
    summary : sequence of str
        The summary lines to show under the header (already safe text).
    plain : bool, default=False
        Use the ASCII ``==>`` header (and ``->`` arrows) of output that is not a terminal instead of the heavy rule.
    colour : bool, default=True
        ``False`` keeps only emphasis, no colour.

    Returns
    -------
    list of Text
        The header followed by the indented summary lines.
    """
    # The header says the outcome in words, and ``plain`` swaps the heavy rule for the ``==>`` form of redirected output.
    ok = exit_code == 0
    title = "Done" if ok else f"Failed (exit code {exit_code})"
    header = f"==> {title}" if plain else f"━━ {title} " + "━" * max(3, 60 - len(title))
    texts = [f"    {line.replace('→', '->') if plain else line}" for line in summary]
    body = [Line(text, "summary", hang_of(text)) for text in texts]
    lines = [Line(header, "verdict-ok" if ok else "verdict-failed"), *body]
    return [_row(line, colour) for line in lines]


class EventRenderer:
    """Render event records, one batch after another, into styled lines.

    Parameters
    ----------
    colour : bool, default=True
        Whether lines may be coloured; ``False`` (``NO_COLOR`` or ``[ui] color = "never"``) keeps only bold and dim.
    hold : bool, default=True
        The sink has a live line: a package's name is written only once it has something to show (see the module).
    unicode : bool, default=True
        Draw Unicode marks; ``False`` draws ASCII (output that is not a terminal).

    Attributes
    ----------
    detail_omitted : int
        The number of detail lines that were counted but not shown.
    run_warnings : list of str
        The warnings given outside every package (a registry that could not be synchronised), for the summary.
    runs : int
        The number of run headers (``run_start``) seen, so a caller knows whether a call wrote one.

    Methods
    -------
    feed
        Return the lines that a batch of records adds.
    close
        Return the line that ends a package a call left unfinished.
    progress_text
        Return the live text: the transfer that runs now, or the package being worked on.
    finish
        Return the closing note about omitted lines.
    """

    def __init__(self, colour: bool = True, *, hold: bool = True, unicode: bool = True) -> None:
        self._colour = colour
        self._hold = hold
        self._layout = Layout(hold=hold, unicode=unicode, problem_words=("Warning", "Error"), verdict=False)
        self._progress: dict[str, tuple[Any, Any, Any, Any]] = {}
        self._detail_shown = 0
        self.detail_omitted = 0
        self.run_warnings: list[str] = []
        self.runs = 0

    def feed(self, records: Iterable[Mapping[str, Any]]) -> list[Text]:
        """Return the lines that *records* add; a record of an unknown kind adds nothing (a newer gupkg may add kinds).

        Parameters
        ----------
        records : iterable of mapping
            The event records, in order.

        Returns
        -------
        list of Text
            The styled lines (``Row`` objects), without colour when the renderer was made with ``colour=False``.
        """
        lines: list[Text] = []
        for record in records:
            if not isinstance(record, Mapping):
                continue
            # Keep the state of a running transfer for the live line; a package's end forgets it.
            kind = record.get("event")
            if kind == "progress":
                self._track(record)
            elif kind in ("package_end", "run_start", "run_end"):
                self._progress.clear()
            self.runs += kind == "run_start"
            # The run's own warnings are repeated in the summary.
            if kind == "warning" and self._layout.package is None and isinstance(record.get("text"), str):
                text = literal(record["text"], limit=500)
                if text not in self.run_warnings:
                    self.run_warnings.append(text)
            lines.extend(self._rows(self._layout.feed(record)))
        return lines

    def close(self) -> list[Text]:
        """Return the line that ends a package a call left unfinished (stopped, or crashed before its end).

        Returns
        -------
        list of Text
            One line naming the package, or none.
        """
        self._progress.clear()
        return self._rows(self._layout.close())

    def progress_text(self) -> str | None:
        """Return the live text: the transfer that runs now (the latest started one), or the package that is held.

        Returns
        -------
        str or None
            One line, or ``None`` when nothing runs.
        """
        if self._progress:
            task = next(reversed(self._progress))
            return progress_line(task, *self._progress[task][1:])
        return self._layout.live_text() if self._hold else None

    def finish(self) -> list[Text]:
        """Return the closing note about omitted lines.

        Returns
        -------
        list of Text
            One dim note that names the count, or an empty list when nothing was left out.
        """
        if not self.detail_omitted:
            return []
        note = f"    … {self.detail_omitted} more detail lines are in the log, not shown here"
        self.detail_omitted = 0
        return [Text(note, style="dim")]

    def _rows(self, lines: Sequence[Line]) -> list[Text]:
        """Return the rows of *lines*, counting the detail lines past the limit instead of showing them."""
        rows: list[Text] = []
        for line in lines:
            if line.role in _DETAIL_ROLES:
                if self._detail_shown >= MAX_DETAIL_LINES:
                    self.detail_omitted += 1
                    continue
                self._detail_shown += 1
            rows.append(_row(line, self._colour))
        return rows

    def _track(self, record: Mapping[str, Any]) -> None:
        """Keep the live state of a transfer; a finished one is forgotten (the layout wrote its lasting line)."""
        task = literal(record.get("task", "?"), limit=80)
        done, total, unit = record.get("done"), record.get("total"), record.get("unit", "B")
        self._progress.pop(task, None)
        if not (_count(total) and _count(done) is not None and _count(done) >= _count(total)):
            self._progress[task] = (task, done, total, unit)


# --- supporting helpers ---


def _count(value: Any) -> int | None:
    """Return *value* as a non-negative integer, or ``None`` when it is not one (an event field is untrusted)."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
