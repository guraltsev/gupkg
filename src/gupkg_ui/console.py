"""Show a batch on the console and ask its questions there: the output side of the non-interactive commands of the UI programs.

The commands of ``gupkg-manager`` (``update``, ``verify``, ``repair`` ...; and the text printed after a UI program closes) write to a normal console.
This module provides the ``Sink`` that prints a batch's lines (in colour on a terminal, as plain text when output is redirected or ``NO_COLOR``
is set), the yes-or-no prompts for a batch and for a download nothing vouches for, and the combined ``--json`` document of a batch, which has the shape of
the CLI's own result document (``"api": 3``) so a schedule parses both the same way.

Usage and API
-------------
``ConsoleSink(stream)`` is a ``Sink``. ``console_confirm(...)`` and ``console_ask_checksum(...)`` return the question callbacks for a person at a
terminal. ``outcome_document(command, outcome)`` builds the machine document; ``closing_text(outcome)`` returns the lines printed after a
program closes (the summary and the log paths).

Implementation Approach
-----------------------
Only ``rich.text.Text`` objects reach Rich, so brackets in package output stay literal. The prompts take one line from the given input stream and
treat anything but ``y`` or ``yes`` as no, so a closed or empty input is a refusal.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any, TextIO

from rich.console import Console
from rich.control import Control
from rich.text import Text

from gupkg.report.events import API_VERSION

from .interaction import MissingChecksum
from .render import Row, literal, renderable, summary_lines
from .session import BatchOutcome


def configure_streams(*streams: TextIO) -> None:
    """Make writing to *streams* unable to crash: a redirected stream is UTF-8 and a character it cannot encode is replaced.

    The launcher runs ``python -I``, which ignores ``PYTHONIOENCODING``, so a pipe or a file would use the ANSI code page and fail on the
    heavy rules and marks of the output; a console keeps its own code page.

    Parameters
    ----------
    *streams : TextIO
        The streams to make safe, normally standard output and standard error.
    """
    # Reconfigure each stream that can be: a terminal only replaces what it cannot show, a pipe or file also becomes UTF-8.
    for stream in streams:
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        # A terminal keeps its code page and only gets the replacement rule.
        try:
            if stream.isatty():
                reconfigure(errors="replace")
            else:
                reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


class ConsoleSink:
    """A ``Sink`` that prints lasting lines to a text stream and ignores live progress (a console keeps no in-place line).

    A package's name is printed as soon as it starts, without a line end; its outcome joins that line when it has nothing else to
    show, and any other line ends it first. A run that stops therefore still shows which package it was in.

    Parameters
    ----------
    stream : TextIO
        Where the lines go. On a terminal (and without ``NO_COLOR``) the lines are drawn with their colours and Unicode marks;
        anywhere else they are plain ASCII text.

    Attributes
    ----------
    live : bool
        Always ``False``: a console has no live line.
    unicode : bool
        Whether the stream is a terminal that gets Unicode marks.

    Methods
    -------
    lines
        Print each line.
    progress
        Ignore live progress.
    status
        Ignore the one-line state.
    """

    live = False

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self._console = Console(file=stream, highlight=False) if _colour(stream) else None
        # Unicode marks go with the drawn (coloured) form only, as on the CLI: NO_COLOR and a redirect get ASCII.
        self.unicode = self._console is not None
        self._open = False
        self._open_row: Text | None = None

    def lines(self, lines: Sequence[Text]) -> None:
        """Print each line.

        Parameters
        ----------
        lines : sequence of Text
            The lasting lines to print, drawn in colour on a terminal and as plain text elsewhere.
        """
        for line in lines:
            # A joining line ends the open one; one with no open line to join stands alone, named by its package.
            if getattr(line, "joins", False):
                if not self._open:
                    if not line.plain:
                        continue
                    line = Text(getattr(line, "package", None) or "") + line
                elif self._console is not None and self._open_row is not None and line.plain:
                    # On a terminal the whole line is drawn again from column 0, so a long one wraps under its own text.
                    line = _joined_row(self._open_row, line)
                    self._console.control(Control.move_to_column(0))
                self._open, self._open_row = False, None
                self._write(line, "\n")
                continue
            # Any other line ends the open one first.
            if self._open:
                self._write(Text(""), "\n")
            self._open = bool(getattr(line, "open", False))
            self._open_row = line if self._open else None
            self._write(line, "" if self._open else "\n")
        self._stream.flush()

    def _write(self, line: Text, end: str) -> None:
        """Print one line through Rich on a colour terminal (wrapping under its own text), otherwise as plain text."""
        if self._console is None:
            self._stream.write(line.plain + end)
        elif end:
            self._console.print(renderable(line))
        else:
            self._console.print(line, end="")

    def progress(self, text: str | None) -> None:
        """Ignore live progress, because the lasting line of a finished transfer is printed by ``lines``.

        Parameters
        ----------
        text : str or None
            The live progress text, which is dropped.
        """

    def status(self, text: str) -> None:
        """Ignore the one-line state, because the console shows the log itself.

        Parameters
        ----------
        text : str
            The state text, which is dropped.
        """


def console_confirm(stdin: TextIO, stream: TextIO):
    """Return the callback that asks once for a whole plan on the console (the plan itself was already printed).

    Parameters
    ----------
    stdin : TextIO
        Where the answer is read from.
    stream : TextIO
        Where the question is written.

    Returns
    -------
    callable
        ``confirm(lines, question)``, which answers whether the person agreed.
    """
    def _confirm(lines: list[Text], question: str) -> bool:
        """Ask *question* on the console and return whether the person agreed (*lines*, already printed, is unused)."""
        return _answer(question, stdin, stream)
    return _confirm


def console_ask_checksum(stdin: TextIO, stream: TextIO):
    """Return the callback that asks, per package, whether to install it once unverified (the default is no).

    Parameters
    ----------
    stdin : TextIO
        Where the answer is read from.
    stream : TextIO
        Where the question is written.

    Returns
    -------
    callable
        ``ask(item)``, which answers whether the package may be installed once unverified.
    """
    def _ask(item: MissingChecksum) -> bool:
        """Show the package, version and URL, then return whether the unverified install was approved."""
        # Say exactly what is about to be installed unverified, from where, before asking.
        stream.write(
            f"{literal(item.package, limit=80)} {literal(item.version or '?', limit=40)}: nothing vouches for its download (no SHA-256).\n"
            f"  url: {literal(item.url)}\n"
        )
        return _answer("Install it once unverified?", stdin, stream)
    return _ask


def outcome_document(command: str, outcome: BatchOutcome) -> dict[str, Any]:
    """Return the ``--json`` document of a batch: the CLI's head (``api``, ``command``, ``ok``, ``exit_code``) and one entry per target.

    Parameters
    ----------
    command : str
        The command of the batch (``update``, ``verify``, ``repair`` ...).
    outcome : BatchOutcome
        The combined outcome.

    Returns
    -------
    dict
        The head, one entry per target, the calls that were made and, when a call failed, ``errors``.
    """
    # Start from the CLI's head and the per-target entries, so a schedule reads this document like a CLI one.
    document: dict[str, Any] = {
        "api": API_VERSION, "command": command, "ok": outcome.ok, "exit_code": outcome.exit_code,
        "cancelled": outcome.cancelled,
        "results": list(outcome.entries),
        "calls": [{"argv": list(call.argv), "exit_code": call.exit_code, "problems": list(call.problems)} for call in outcome.calls],
    }

    # Add call-level errors only when a call failed, as the CLI does.
    if outcome.problems:
        document["errors"] = [{"code": "call-failed", "message": literal(item)} for item in outcome.problems]
    return document


def closing_text(outcome: BatchOutcome) -> list[str]:
    """Return the lines to print after a UI program closes: the summary of the last run and where its logs are.

    Parameters
    ----------
    outcome : BatchOutcome
        The last batch of the program.

    Returns
    -------
    list of str
        The summary lines (``gupkg.report.summary.summary_lines``), which name the log of each failed package.
    """
    return summary_lines(outcome.entries)


# --- supporting helpers ---


def _joined_row(open_row: Text, line: Text) -> Text:
    """Return the whole line an open row and the row that joins it make, wrapping where the joining row does."""
    whole = Row()
    whole.append_text(open_row)
    whole.append_text(line)
    whole.hang, whole.package = getattr(line, "hang", 0), getattr(line, "package", None)
    return whole


def _colour(stream: TextIO) -> bool:
    """Return whether *stream* is a terminal that may show colour (not redirected, ``NO_COLOR`` unset, ``TERM`` not ``dumb``)."""
    return _terminal(stream) and not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb"


def _terminal(stream: TextIO) -> bool:
    """Return whether *stream* is an interactive terminal."""
    isatty = getattr(stream, "isatty", None)
    try:
        return bool(isatty and isatty())
    except (OSError, ValueError):
        return False


def _answer(prompt: str, stdin: TextIO, stream: TextIO) -> bool:
    """Write *prompt*, read one line and return whether it is ``y`` or ``yes`` (nothing, a closed input or anything else is no)."""
    stream.write(f"{prompt} [y/N] ")
    stream.flush()
    try:
        line = stdin.readline()
    except (OSError, ValueError):
        return False
    return line.strip().lower() in ("y", "yes")
