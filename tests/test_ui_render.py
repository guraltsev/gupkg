"""Cover how the UI programs draw a run: each package owns its lines, literal text, bounded volume and the verdict at the end.

Behaviour covered: a package's name is the least indented and boldest line of its block and its phases are labels in a cyan
column under it, never a rule of their own; a run view (``hold``) gives a package with nothing to show one line with its
outcome and names it in the live text meanwhile; a failed phase says ``failed`` and its name; text that comes from a package
(brackets that look like markup, escape sequences, bidirectional overrides) is shown literally and cleaned; a transfer shows a
live progress line and leaves one lasting line when done; past the detail limit lines are counted not shown and the count is
reported once; the summary lists failures first and the verdict lines are ``Done`` or ``Failed (exit code N)``; the status
line after a run counts the results in plain words; an event of an unknown kind or with wrong types never raises.

Real: the renderer on records (including the recorded events of the real CLI). Mocked: nothing.
Out of scope: widgets (``test_ui_screens.py``) and the layout rules themselves (``test_console_renderer.py``).
"""

from __future__ import annotations

import json

import pytest

from gupkg_ui import render
from gupkg_ui.render import EventRenderer, count_words, progress_line, summary_lines, verdict_lines
from tests.support.ui import entry, load_fixture

pytestmark = pytest.mark.unit


def plain(lines) -> list[str]:
    """Return the plain text of rendered lines."""
    return [line.plain for line in lines]


def test_a_package_owns_its_lines_and_phases_are_labels_under_it(tmp_path) -> None:
    """The recorded events give the package's name in bold at column 0, then only indented lines, phase names in a cyan column."""
    records = [json.loads(line) for line in load_fixture("events_alpha.jsonl", tmp_path).splitlines()]
    lines = EventRenderer(hold=False).feed(records)

    # Assert: the name opens the block, everything after it is indented, and no rule splits it.
    start = plain(lines).index("alpha")
    block = lines[start + 1:]
    assert "bold" in str(lines[start].style) and all(line.plain.startswith("  ") for line in block)
    assert not any(line.plain.startswith("━") for line in lines)
    labels = {line.plain[span.start:span.end]: str(span.style) for line in block for span in line.spans if span.start == 2}
    assert labels == {"Resolve": "cyan", "Activate": "cyan"}
    assert block[-1].plain == "  ✓  alpha updated 1.0.0 → 2.0.0" and "green" in str(block[-1].style)


def test_a_run_view_gives_a_quiet_package_one_line_and_names_it_while_it_runs() -> None:
    """With nothing to show a package is one line with its version and outcome; until then the live text says which one runs."""
    renderer = EventRenderer(hold=True)
    started = renderer.feed([
        {"event": "package_start", "view": {"name": "tool"}, "path": "C:/opt/tool"},
        {"event": "phase_start", "phase": "Track"}, {"event": "step", "text": "asked the vendor", "kind": "detail"},
    ])
    live = renderer.progress_text()
    ended = renderer.feed([
        {"event": "phase_end", "phase": "Track", "status": "ok", "elapsed": 0.1},
        {"event": "package_end", "name": "tool", "result": {"ok": True, "status": "up-to-date", "version": "1.2", "note": "the vendor's newest is 1.2"}},
    ])

    assert started == [] and "tool" in live and "Track" in live
    assert [" ".join(text.split()) for text in plain(ended)] == ["tool 1.2 up to date (the vendor's newest is 1.2)"]


def test_a_failed_phase_says_failed_in_words_and_red() -> None:
    """Colour is never the only signal: a failed phase that showed nothing else carries its name, a cross and the word."""
    lines = EventRenderer(hold=False).feed([{"event": "phase_end", "phase": "Verify", "status": "failed", "elapsed": 1.25}])

    assert plain(lines) == ["Verify    ✗  failed"] and "red" in str(lines[0].style)


def test_text_from_a_package_is_literal_and_cleaned() -> None:
    """Brackets that look like markup stay as typed; escape sequences, control characters and bidirectional overrides are removed."""
    hostile = "[bold red]boom[/] \x1b[31mred\x1b[0m ‮evil\x07 [update.check]"
    lines = EventRenderer().feed([
        {"event": "step", "text": hostile, "kind": "info"},
        {"event": "warning", "text": hostile},
        {"event": "error", "text": hostile, "hint": hostile},
        {"event": "subprocess_line", "cmd": "git", "line": hostile},
        {"event": "package_start", "view": {"name": hostile}},
    ])

    # Assert: markup is shown literally and control characters are removed.
    text = "\n".join(plain(lines))
    assert "[bold red]boom[/]" in text and "[update.check]" in text
    assert "\x1b" not in text and "‮" not in text and "\x07" not in text
    assert any(line.plain.startswith("Warning: ") for line in lines) and any(line.plain.startswith("Error: ") for line in lines)


def test_a_transfer_shows_live_progress_and_one_lasting_line() -> None:
    """While a transfer runs only the live text changes; when it completes the log gets one lasting line and the live text clears."""
    renderer = EventRenderer()

    assert renderer.feed([{"event": "progress", "task": "tool.zip", "done": 512, "total": 2048, "unit": "B"}]) == []
    assert "tool.zip" in renderer.progress_text() and "25%" in renderer.progress_text()
    lasting = renderer.feed([{"event": "progress", "task": "tool.zip", "done": 2048, "total": 2048, "unit": "B"}])

    assert plain(lasting) == ["✓  tool.zip  2.0 KiB"]
    assert renderer.progress_text() is None


def test_progress_with_untrusted_numbers_never_raises() -> None:
    """Negative, text or boolean numbers give a readable line, not an exception."""
    assert "unknown" in progress_line("t", "many", 10, "B")
    assert "received" in progress_line("t", 5, 0, "B")
    assert render.format_bytes(-1) == "?" and render.format_bytes(True) == "?"


def test_detail_lines_past_the_limit_are_counted_not_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    """A runaway stream of detail lines is bounded; the omitted count is reported once, and headers and errors are still shown."""
    monkeypatch.setattr(render, "MAX_DETAIL_LINES", 5)
    renderer = EventRenderer()
    records = [{"event": "subprocess_line", "cmd": "x", "line": str(number)} for number in range(50)] + [{"event": "error", "text": "late failure"}]

    shown = plain(renderer.feed(records))

    assert len([line for line in shown if "│" in line]) == 5 and "Error: late failure" in shown
    assert plain(renderer.finish()) == ["    … 45 more detail lines are in the log, not shown here"] and renderer.finish() == []


def test_unknown_events_and_wrong_types_are_ignored_not_raised() -> None:
    """A newer gupkg may add event kinds, and a hostile file may put wrong types in fields; the renderer shows what it understands."""
    lines = EventRenderer().feed([
        {"event": "from_the_future", "x": 1}, {"event": 12}, {"event": "phase_start", "phase": 7},
        {"event": "phase_end", "phase": None, "status": None, "elapsed": "soon"}, {"event": "package_end", "result": "nope"},
    ])

    assert all(isinstance(text, str) for text in plain(lines))


def test_the_summary_puts_failures_first_and_the_verdict_comes_last() -> None:
    """Failures come first with their reason, then what was not done and why, then what changed; the closing header says Done or Failed."""
    entries = [
        entry("alpha"), entry("beta", ok=False, status="failed", code=3, error={"code": "x", "message": "boom"}, log="C:/opt/beta/u.log"),
        entry("gamma", status="skipped"), entry("delta", status="refused", error={"code": "refused", "message": "refused: no checksum"}),
    ]
    summary = summary_lines(entries)
    lines = plain(verdict_lines(3, summary))

    # Assert: the groups come in the order of attention, and the verdict header leads the indented summary.
    assert [line for line in summary if not line.startswith(" ")] == ["Failed (1):", "Not done (2):", "Changed (1):"]
    assert summary[1].split() == ["beta", "boom"] and summary[2].split() == ["log:", "C:/opt/beta/u.log"]
    assert summary[-1].split() == ["alpha", "updated", "1.0.0", "→", "2.0.0"]
    assert lines[0].startswith("━━ Failed (exit code 3)") and lines[1] == "    Failed (1):"
    assert plain(verdict_lines(0, ["  alpha  updated 1 → 2"], plain=True)) == ["==> Done", "      alpha  updated 1 -> 2"]


def test_the_outcome_of_a_batch_is_counted_in_plain_words() -> None:
    """The run view's status line says what happened, a skip by its cause: a download nothing vouches for is refused, a cancel request stops."""
    unverified = {"code": "checksum-missing", "message": "no checksum", "skippable": True}
    entries = [
        entry("a"), entry("b"), entry("c", status="up-to-date"), entry("d", status="failed", ok=False, code=3),
        entry("e", status="skipped", ok=False, code=3, error=unverified), entry("f", status="skipped", code=5), entry("g", status="cancelled"),
    ]

    assert count_words(entries) == "1 failed, 1 refused (no download checksum), 1 skipped (stopped), 1 not confirmed, 2 updated, 1 up to date"
    assert count_words([]) == "nothing to do"


def test_an_unreadable_record_inside_a_package_leaves_the_package_to_its_real_outcome() -> None:
    """A line of the events file that cannot be read is said under the package, which goes on to its real outcome."""
    renderer = EventRenderer(hold=True)

    lines = renderer.feed([
        {"event": "package_start", "view": {"name": "ffmpeg"}},
        {"event": "unreadable", "reason": "a record of 9000000 bytes was longer than the limit"},
        {"event": "step", "text": "new version 2 at the vendor", "kind": "add"},
        {"event": "package_end", "result": {"name": "ffmpeg", "ok": True, "status": "updated", "version": "2", "previous": "1"}},
    ]) + renderer.close()

    assert plain(lines) == [
        "ffmpeg",
        "  Warning: the events file could not be read here (a record of 9000000 bytes was longer than the limit)",
        "            +  new version 2 at the vendor",
        "  ✓  ffmpeg updated 1 → 2",
    ]


def test_the_end_of_a_package_whose_start_was_not_read_still_shows_its_outcome() -> None:
    """A package_end without its package_start (part of the file was unreadable) gives the outcome under the name it carries."""
    lines = EventRenderer(hold=True).feed([{"event": "package_end", "result": {"name": "beta", "ok": True, "status": "up-to-date", "version": "1.0"}}])

    assert [" ".join(line.split()) for line in plain(lines)] == ["beta 1.0 up to date"]
