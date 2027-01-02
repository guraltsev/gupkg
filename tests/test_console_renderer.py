"""Cover what a person sees on the console for a run's events: terminal, redirected output and NO_COLOR.

Behaviour covered here as the owner: a package's name is the least indented line of its block, and its phases are
labels in a column under it, never a rule; a package with nothing to show is one line that its outcome joins; a run's
verdict and summary come last.

The renderer is real, driven with an event sequence like the one an install
produces. A terminal is simulated with a recording Rich ``Console`` that
claims to be a terminal; redirected output is an in-memory text stream; real
child-process output (carriage returns, colour codes, non-ASCII text) comes
from an actual Python child run through ``WindowsSystem``. Real Windows
console modes and the UI programs' own rendering are out of scope.
"""

from __future__ import annotations

import io
import re
import sys

import pytest

from gupkg.report.console import ConsoleReporter
from gupkg.report.events import (
    Error, PackageEnd, PackageStart, PhaseEnd, PhaseStart, Progress, RunEnd, RunStart, Step,
    SubprocessLine, Warning, subprocess_lines, use_reporter,
)
from gupkg.report.summary import summary_lines

pytestmark = pytest.mark.unit

# One mebibyte, the unit of the sizes in the event list.
MIB = 1024 * 1024


def _install_events() -> list:
    """Return the events of a small install that downloads one file, warns once and fails verification."""
    # The run starts and a download makes progress.
    events: list = [
        RunStart("update", ("update", "firefox"), "user", False, "1.0.0"),
        PackageStart({"name": "firefox", "path": "C:\\opt\\firefox"}),
        PhaseStart("Fetch"),
        Progress("setup.exe", 0, 74 * MIB),
    ]
    events += [Progress("setup.exe", done * MIB, 74 * MIB) for done in (10, 30, 50)]
    # The download ends and verification fails after a warning.
    events += [
        Progress("setup.exe", 74 * MIB, 74 * MIB),
        Step("sha256 matches [vendor]", "ok"),
        PhaseEnd("Fetch", "ok", 1.25),
        # Verification warns, shows a child's line, fails and ends the run.
        PhaseStart("Verify"),
        Warning("checksum came from the vendor page"),
        SubprocessLine("git", "fatal: repository 'https://example.invalid/x.git' not found"),
        Error("verification failed", "check the URL"),
        PhaseEnd("Verify", "failed", 0.3),
        PackageEnd({"name": "firefox", "ok": False, "status": "failed"}),
        RunEnd("update: failed\nRun log: C:\\opt\\.gupkg\\logs\\run.log", 3),
    ]
    return events


def _feed(reporter: ConsoleReporter, events: list) -> None:
    """Hand every event to *reporter* in order."""
    for event in events:
        reporter.handle(event)


@pytest.fixture
def terminal():
    """A recording Rich console that behaves like a colour terminal, and where its raw output goes."""
    from rich.console import Console

    raw = io.StringIO()
    console = Console(record=True, force_terminal=True, width=100, color_system="truecolor", no_color=False, legacy_windows=False, file=raw)
    return console, raw


def test_terminal_shows_a_package_with_labelled_phases_a_live_bar_and_ends_with_the_summary(terminal, monkeypatch) -> None:
    """On a terminal a package's lines hang under its name with phase labels, a live bar becomes one lasting line, and the summary is last."""
    # Arrange: a terminal that may use colour.
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    console, raw = terminal

    # Act: report the events of a failed install.
    _feed(ConsoleReporter(console=console), _install_events())

    # Assert: the package, its labelled steps, the warning, the error with its hint and the outcome are on screen.
    text = console.export_text()
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    assert "firefox" in lines and not any(line.startswith("━━ Fetch") for line in lines)
    assert "            ✓  sha256 matches [vendor]" in lines
    assert "  Verify    │  fatal: repository 'https://example.invalid/x.git' not found" in lines
    assert "  WARNING: checksum came from the vendor page" in lines
    assert "  ERROR: verification failed" in lines and "    hint: check the URL" in lines
    assert "  ✗  firefox failed" in lines

    # The live bar showed progress while the download ran, then left one lasting line after the bar was erased.
    lasting = "Fetch     ✓  setup.exe  74.0 MiB"
    assert text.index("30.0/74.0 MiB") < text.index(lasting)
    assert text.count(lasting) == 1
    output = raw.getvalue()
    assert output.rindex("50.0/74.0 MiB") < output.rindex("[2K") < output.index("sha256 matches"), "the bar is erased before the lasting line"

    # The summary is the last thing printed, and the raw stream carries colour.
    assert lines[-3:] == ["━━ Failed (exit code 3) " + "━" * 40, "    update: failed", "    Run log: C:\\opt\\.gupkg\\logs\\run.log"]
    assert "\x1b[1m" in output


def test_redirected_output_is_plain_text_with_labelled_phases_and_one_progress_line(monkeypatch) -> None:
    """Redirected output is ASCII with no ANSI codes, no carriage returns, only the lasting progress line, and each warning once."""
    # Arrange: a plain stream that may use colour.
    monkeypatch.delenv("NO_COLOR", raising=False)
    stream = io.StringIO()

    # Act: report the events of a failed install.
    _feed(ConsoleReporter(stream), _install_events())

    # Assert: the whole block, then the verdict and the summary.
    output = stream.getvalue()
    assert "\x1b" not in output and "\r" not in output
    assert output.splitlines() == [
        "gupkg update (user)",
        "firefox",
        "  Fetch     ok setup.exe  74.0 MiB",
        "            ok sha256 matches [vendor]",
        "  WARNING: checksum came from the vendor page",
        "  Verify    |  fatal: repository 'https://example.invalid/x.git' not found",
        "  ERROR: verification failed",
        "    hint: check the URL",
        "  x  firefox failed",
        "==> Failed (exit code 3)",
        "    update: failed",
        "    Run log: C:\\opt\\.gupkg\\logs\\run.log",
    ]


def test_a_long_reason_in_redirected_output_is_cut_after_a_word_and_marked_in_ascii(monkeypatch) -> None:
    """A program that reads the pipe in another code page shows the one character ``…`` as three wrong ones."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    message = "there is no game.zip in " + "C:\\folder with spaces\\" * 20
    stream = io.StringIO()
    summary = "\n".join(summary_lines([{"package": "game", "ok": False, "status": "failed", "error": {"message": message}}]))

    _feed(ConsoleReporter(stream=stream), [RunStart("install", ("install", "game"), "user", False, "1.0.0"), RunEnd(summary, 1)])

    [line] = [line.strip() for line in stream.getvalue().splitlines() if "there is no" in line]
    assert line.isascii() and line.endswith("with spaces\\C:\\folder ...") and len(line) < 320


def test_a_package_with_nothing_to_show_is_one_line_its_outcome_joins(monkeypatch) -> None:
    """A package whose work showed nothing gets its name, version and outcome on one line; its hidden detail stays in the log."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    stream = io.StringIO()
    events = [
        PackageStart({"name": "7zip", "path": "C:\\opt\\7zip"}),
        PhaseStart("Track"), Step("asked the vendor", "detail"), PhaseEnd("Track", "ok", 0.1),
        PackageEnd({"name": "7zip", "ok": True, "status": "up-to-date", "version": "26.06", "note": "the vendor's newest is 26.06"}),
        PackageStart({"name": "ffmpeg", "path": "C:\\opt\\ffmpeg"}),
        PhaseStart("Track"), Step("new version 9.2 at the vendor", "add"), PhaseEnd("Track", "ok", 0.1),
        PackageEnd({"name": "ffmpeg", "ok": True, "status": "updated", "version": "9.2", "previous": "9.1"}),
    ]

    _feed(ConsoleReporter(stream), events)

    assert stream.getvalue().splitlines() == [
        "7zip                     26.06          up to date (the vendor's newest is 26.06)",
        "ffmpeg",
        "  Track     +  new version 9.2 at the vendor",
        "  ok ffmpeg updated 9.1 -> 9.2",
    ]


@pytest.mark.parametrize(
    "setting", [{"NO_COLOR": "1"}, {"TERM": "dumb"}], ids=["no-color", "dumb-terminal"]
)
def test_a_terminal_with_no_color_or_dumb_terminal_gets_the_plain_text_form(terminal, monkeypatch, setting) -> None:
    """A terminal that opts out of colour (NO_COLOR) or cannot draw (TERM=dumb) gets plain headers and no escape codes."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    for name, value in setting.items():
        monkeypatch.setenv(name, value)
    console, raw = terminal

    _feed(ConsoleReporter(console=console), _install_events())

    output = raw.getvalue()
    assert "\x1b" not in output and "\r" not in output
    assert "  Fetch     ok setup.exe  74.0 MiB" in output.splitlines()
    assert output.count("setup.exe") == 1


def test_the_standard_output_is_looked_up_at_each_write(capsys: pytest.CaptureFixture[str], monkeypatch) -> None:
    """With no stream given the renderer writes to whatever standard output is current, so redirection by a caller is honoured."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    reporter = ConsoleReporter()

    reporter.handle(Step("resolved"))

    assert capsys.readouterr().out == "resolved\n"


def test_text_the_stream_cannot_encode_is_replaced_instead_of_failing_the_run() -> None:
    """Output redirected to a legacy code page never raises on characters outside it; they are replaced."""
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp1252", errors="strict", write_through=True)

    reporter = ConsoleReporter(stream)
    reporter.handle(SubprocessLine("tool", "caf\u00e9 \u65e5\u672c done"))
    reporter.handle(Step("check \u2713 mark"))

    decoded = raw.getvalue().decode("cp1252")
    assert "caf\u00e9 ?? done" in decoded and "check ? mark" in decoded


def test_package_text_with_markup_and_escape_codes_is_shown_literally_on_a_terminal(terminal, monkeypatch) -> None:
    """Bracketed text from a package prints as written on a terminal rather than being interpreted as markup."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    console, _ = terminal

    _feed(ConsoleReporter(console=console), [
        Step("[bold red]not markup[/] and [link=http://x]text[/link]"),
        Warning("[/unclosed"),
    ])

    text = console.export_text()
    assert "[bold red]not markup[/] and [link=http://x]text[/link]" in text
    assert "WARNING: [/unclosed" in text


@pytest.mark.process
def test_real_child_process_output_is_shown_line_by_line_without_control_codes(monkeypatch) -> None:
    """Output of a real child (carriage-return progress, colour codes, non-ASCII text, an error stream) renders as clean separate lines."""
    from gupkg.system.windows import WindowsSystem

    # Arrange: a child process that writes progress with carriage returns and colour codes.
    monkeypatch.delenv("NO_COLOR", raising=False)
    program = (
        "import sys\n"
        "sys.stdout.reconfigure(encoding='utf-8'); sys.stderr.reconfigure(encoding='utf-8')\n"
        "sys.stdout.write('Receiving objects:  10%\\rReceiving objects: 100%\\n')\n"
        "sys.stdout.write('\\x1b[31mred text\\x1b[0m caf\u00e9\\n'); sys.stdout.flush()\n"
        "sys.stderr.write('fatal: repository not found\\n')\n"
        "sys.exit(128)\n"
    )
    # Capture the output of the run in a plain stream.
    stream = io.StringIO()
    argv = [sys.executable, "-c", program]

    # Act: run the child through the reporter.
    with use_reporter(ConsoleReporter(stream)):
        result = WindowsSystem().run(argv, on_line=subprocess_lines(argv))

    # Assert: the exit status is reported and the lines are clean.
    assert result.returncode == 128
    output = stream.getvalue()
    assert "\r" not in output and "\x1b" not in output
    body = [re.sub(r"^\s*\|\s+", "", line) for line in output.splitlines()]
    assert "Receiving objects: 100%" in body
    assert "red text caf\u00e9" in body
    assert "fatal: repository not found" in body


def test_a_terminal_that_cannot_encode_the_marks_falls_back_to_plain_text(monkeypatch) -> None:
    """A terminal stream with a legacy encoding still shows every event: the renderer drops to plain text instead of failing."""
    from rich.console import Console

    # Arrange: a terminal whose code page cannot encode the marks.
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp1252", errors="strict", write_through=True)
    stream.isatty = lambda: True
    console = Console(file=stream, force_terminal=True, width=80, color_system=None, legacy_windows=False)

    # Act: report a few events.
    reporter = ConsoleReporter(console=console)
    _feed(reporter, [PhaseStart("Fetch"), PhaseEnd("Fetch", "ok", 1.0), Warning("still visible"), RunEnd("summary", 0)])

    # Assert: the warning and the summary are still plain text.
    text = raw.getvalue().decode("cp1252")
    assert "WARNING: still visible" in text
    assert text.rstrip().endswith("summary")
    assert reporter.fancy is False


def test_warnings_and_errors_go_to_the_problem_stream_and_everything_else_to_the_main_one(monkeypatch) -> None:
    """With problems_to_stderr, plain output keeps phases and the summary on one stream and every warning and error, with its hint, on the other."""
    # Arrange: separate streams for the main output and for problems.
    monkeypatch.delenv("NO_COLOR", raising=False)
    main, problems = io.StringIO(), io.StringIO()

    # Act: report the events of a failed install.
    _feed(ConsoleReporter(main, problems_to_stderr=True, problems_stream=problems), _install_events())

    # Assert: warnings and errors appear only in the problem stream.
    lines = main.getvalue().splitlines()
    assert "  Fetch     ok setup.exe  74.0 MiB" in lines and lines[-3] == "==> Failed (exit code 3)"
    assert not any("WARNING" in line or "ERROR" in line or "hint:" in line for line in lines)
    assert problems.getvalue().splitlines() == [
        "firefox: WARNING: checksum came from the vendor page",
        "firefox: ERROR: verification failed",
        "firefox: hint: check the URL",
    ]


def test_problems_use_their_own_console_on_a_terminal(terminal, monkeypatch) -> None:
    """On a terminal, with problems_to_stderr, warnings and errors are drawn on the problem console and the rest on the main one."""
    from rich.console import Console

    # Arrange: a terminal and a separate console for problems.
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    console, raw = terminal
    problem_raw = io.StringIO()
    problem_console = Console(record=True, force_terminal=True, width=100, color_system="truecolor", no_color=False, legacy_windows=False, file=problem_raw)

    # Act: report the events of a failed install.
    _feed(ConsoleReporter(console=console, problems_to_stderr=True, problems_console=problem_console), _install_events())

    # Assert: the warning and the error are in the problem console only.
    problem_text, main_text = problem_console.export_text(), console.export_text()
    assert "WARNING: checksum came from the vendor page" in problem_text
    assert "ERROR: verification failed" in problem_text
    assert "WARNING" not in main_text and "ERROR" not in main_text
    assert "Fetch" in main_text


@pytest.mark.parametrize("mode", ["plain", "terminal"])
def test_escape_sequences_in_steps_warnings_and_errors_never_reach_the_output(terminal, monkeypatch, mode) -> None:
    """Package text with colour codes, cursor movement or a window-title request is shown without the control sequences, on both render paths."""
    # Arrange: events whose text holds escape sequences.
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    hostile = "\x1b[31mred\x1b[0m \x1b]0;owned\x07title \x1b[2J gone\rtail\x00"
    events = [Step(hostile), Warning(hostile), Error(hostile, hint=hostile), RunEnd(hostile, 0)]
    # Act: report them on a plain stream or on a terminal.
    if mode == "plain":
        stream = io.StringIO()
        _feed(ConsoleReporter(stream), events)
        output = stream.getvalue()
    else:
        console, raw = terminal
        _feed(ConsoleReporter(console=console), events)
        output = console.export_text()
        # Rich adds its own styling codes; none of the hostile ones may appear.
        assert "\x1b]0" not in raw.getvalue() and "\x1b[2J" not in raw.getvalue()

    # Assert: no control sequence of the events reaches the output.
    assert "\x1b[31m" not in output and "\x1b]0" not in output and "\x1b[2J" not in output
    assert "\x00" not in output and "\r" not in output
    assert "red title  gonetail" in output


def test_the_text_log_is_cleaned_like_the_console_while_the_json_log_keeps_the_original(tmp_path) -> None:
    """The text log never holds control sequences from package text; the JSONL keeps the original, safely escaped by JSON."""
    import json

    from gupkg.report.session import RunSession

    # Arrange and act: run a session that emits a step with an escape sequence.
    session = RunSession(
        command="verify", argv=[], mode="user", elevated=False, version="1.0.0", reporters=[], fallback_base=tmp_path,
    )
    with session:
        from gupkg.report.events import emit

        emit(Step("\x1b[31mred\x1b[0m step"))
        session.finish("done", 0)

    # Assert: the text log is clean and the JSON log keeps the original.
    [log] = (tmp_path / ".gupkg" / "logs").glob("2*.log")
    [events] = (tmp_path / ".gupkg" / "logs").glob("2*.jsonl")
    assert "\x1b" not in log.read_text(encoding="utf-8") and "red step" in log.read_text(encoding="utf-8")
    steps = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines() if '"step"' in line]
    assert steps[0]["text"] == "\x1b[31mred\x1b[0m step"


@pytest.mark.parametrize(
    ("hostile", "shown"),
    [
        pytest.param("\u009b31mred\u009b0m text", "red text", id="single-character-csi"),
        pytest.param("a\u0085b\u0090c\u009d", "abc", id="c1-controls"),
        pytest.param("\x1bPpayload-that-steers\x1b\\after", "after", id="device-control-string"),
        pytest.param("\x1b_apc payload\x07done", "done", id="application-command"),
        pytest.param("safe\u202egnp.exe\u202c end \u2066x\u2069", "safegnp.exe end x", id="bidi-overrides-and-isolates"),
        pytest.param("\x1b]8;;http://example.invalid/x\x07click here\x1b]8;;\x07", "click here", id="osc8-hyperlink-keeps-its-text"),
    ],
)
def test_displayed_text_loses_single_byte_csi_device_strings_c1_controls_and_bidi_overrides(hostile: str, shown: str) -> None:
    """Terminal-steering sequences and text-reordering characters are removed from displayed text; the visible words stay."""
    stream = io.StringIO()

    ConsoleReporter(stream).handle(Step(hostile))

    assert stream.getvalue() == f"{shown}\n"


def test_displayed_text_keeps_legitimate_characters() -> None:
    """Non-ASCII words, Windows paths with brackets, tabs and ordinary punctuation are shown unchanged."""
    stream = io.StringIO()
    text = "C:\\Users\\Zo\u00eb [x86]\\caf\u00e9\\\u65e5\u672c.exe\tdone (100%) <ok> {y}"

    ConsoleReporter(stream).handle(Step(text))

    assert stream.getvalue() == f"{text}\n"


def test_the_output_does_not_depend_on_the_ambient_console_settings(monkeypatch, terminal) -> None:
    """Even when the developer's shell sets NO_COLOR, TERM, COLUMNS or Python encoding variables, the terminal and plain renderers behave as tested."""
    for name, value in (
        ("NO_COLOR", "1"), ("TERM", "dumb"), ("COLUMNS", "20"), ("PYTHONUTF8", "1"), ("PYTHONIOENCODING", "cp1252"),
    ):
        monkeypatch.setenv(name, value)
    stream = io.StringIO()

    # Plain by environment, whatever the stream; the injected terminal is plain too.
    _feed(ConsoleReporter(stream), [PhaseStart("Fetch"), Step("fetched", "ok")])
    console, raw = terminal
    reporter = ConsoleReporter(console=console)

    assert stream.getvalue() == "Fetch     ok fetched\n" and reporter.fancy is False


@pytest.mark.parametrize(
    ("hostile", "shown"),
    [
        pytest.param("a\x1bPx\x1bXy\x1b\\b", "ab", id="device-string-with-an-embedded-escape"),
        pytest.param("a\x1bPpayload\x07b", "ab", id="device-string-ended-by-bel"),
        pytest.param("a\x1bPsecret\nnext line", "a\nnext line", id="unterminated-device-string-ends-with-its-line"),
        pytest.param("a\x1b]0;title payload\nnext line", "a\nnext line", id="unterminated-osc-ends-with-its-line"),
        pytest.param("a\x1b]0;title payload", "a", id="unterminated-osc-ends-with-the-text"),
        pytest.param("a\x1b]0;one\x07b\x1b]0;two\x1b\\c", "abc", id="two-terminated-osc-strings"),
        pytest.param("one\x1bPsecret\ntwo\x1b_apc\nthree", "one\ntwo\nthree", id="each-unterminated-string-stays-on-its-line"),
    ],
)
def test_escape_strings_are_stripped_to_their_terminator_or_the_end_of_their_own_line(hostile: str, shown: str) -> None:
    """A terminated string loses exactly its payload; an unterminated one loses its payload up to the end of its own line only."""
    from gupkg.report.events import clean_line

    assert clean_line(hostile) == shown


# What each child process of the timing tests runs: it cleans the given lines and reports the slowest one.
_TIMING_CHILD = """
import json, sys, time
sys.path.insert(0, {source!r})
from gupkg.report.events import clean_line
lines = json.loads(sys.stdin.read())
slowest = 0.0
for line in lines:
    started = time.perf_counter()
    clean_line(line)
    slowest = max(slowest, time.perf_counter() - started)
print(slowest)
"""


def _slowest_line(lines: list[str], *, timeout: float) -> float:
    """Clean *lines* in a child process and return the slowest line's time; a child that exceeds *timeout* fails the test instead of hanging it."""
    import json
    import subprocess
    import sys
    from pathlib import Path

    import gupkg

    # Run the cleaning in a child process, so that a slow one is stopped by the timeout.
    source = str(Path(gupkg.__file__).resolve().parents[1])
    try:
        done = subprocess.run(
            [sys.executable, "-c", _TIMING_CHILD.format(source=source)],
            input=json.dumps(lines), capture_output=True, text=True, timeout=timeout,
        )
    # A timeout means the cleaning is not linear.
    except subprocess.TimeoutExpired:
        pytest.fail(f"cleaning did not finish within {timeout} s: it is not linear")
    assert done.returncode == 0, done.stderr
    return float(done.stdout)


# Hostile inputs for the cleaning of control sequences.
HOSTILE_LINES = {
    "dcs-openers": "\x1bPx" * 21_000,
    "doubled-dcs-openers": "\x1bP\x1bP" * 16_000,
    "bare-dcs-openers": "\x1bP" * 20_000,
    "osc-openers": "\x1b]x" * 21_000,
    "apc-openers": "\x1b_" * 30_000,
    "csi-openers": "\x1b[" * 30_000,
    "bare-escapes": "\x1b" * 60_000,
    "mixed-escape-run": "\x1bP\x1b]\x1b_\x1bX\x1b[\x1b" * 9_000,
}


@pytest.mark.process
@pytest.mark.parametrize("name", list(HOSTILE_LINES))
def test_a_64_kib_line_of_unterminated_escape_openers_is_cleaned_in_linear_time(name: str) -> None:
    """Repeated unterminated escape openers, the worst input for a backtracking pattern, clean in well under a second."""
    assert _slowest_line([HOSTILE_LINES[name][:64 * 1024]], timeout=60) < 1.0


@pytest.mark.process
def test_a_10_mb_flood_of_hostile_lines_is_cleaned_in_linear_time() -> None:
    """Ten megabytes of hostile lines, cut into 64 KiB lines like the output reader does, clean with every line fast."""
    flood = "".join(HOSTILE_LINES.values())
    flood = flood * (10 * 1024 * 1024 // len(flood) + 1)
    lines = [flood[i : i + 64 * 1024] for i in range(0, 10 * 1024 * 1024, 64 * 1024)]

    assert _slowest_line(lines, timeout=120) < 1.0


def test_the_ui_color_setting_overrides_the_terminal_detection() -> None:
    """`always` draws with Rich on redirected output, `never` stays plain, `auto` follows the terminal (a redirect is plain)."""
    assert ConsoleReporter(io.StringIO(), color="always").fancy is True
    assert ConsoleReporter(io.StringIO(), color="never").fancy is False
    assert ConsoleReporter(io.StringIO(), color="auto").fancy is False


def test_a_step_of_many_lines_is_shown_whole(monkeypatch) -> None:
    """A step that holds many lines (the plan of several packages is one step) is printed with every line."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    stream = io.StringIO()

    ConsoleReporter(stream).handle(Step("\n".join(f"line {number}" for number in range(60))))

    assert stream.getvalue().splitlines() == [f"line {number}" for number in range(60)]


def test_problems_are_named_when_only_standard_output_is_redirected(monkeypatch) -> None:
    """Output in a file and problems on the terminal are read apart, so each problem line names its package."""
    monkeypatch.delenv("NO_COLOR", raising=False)

    class Terminal(io.StringIO):
        """A problem stream that is a terminal."""

        def isatty(self) -> bool:
            return True

    main, problems = io.StringIO(), Terminal()

    _feed(ConsoleReporter(main, problems_to_stderr=True, problems_stream=problems), _install_events())

    assert problems.getvalue().splitlines() == [
        "firefox: WARNING: checksum came from the vendor page",
        "firefox: ERROR: verification failed",
        "firefox: hint: check the URL",
    ]


def test_a_long_one_line_outcome_on_a_terminal_wraps_under_its_own_text(monkeypatch) -> None:
    """On a terminal the outcome of a quiet package is drawn again from column 0 as one line, so it wraps at its outcome column."""
    from rich.console import Console

    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    raw = io.StringIO()
    console = Console(file=raw, force_terminal=True, width=60, color_system=None, legacy_windows=False)
    events = [
        PackageStart({"name": "crystaldiskinfo-portable", "path": "C:\\opt\\x"}),
        PackageEnd({"name": "crystaldiskinfo-portable", "ok": True, "status": "up-to-date", "version": "9.4.2",
                    "note": "no update source: only the versions here count"}),
    ]

    _feed(ConsoleReporter(console=console), events)

    # Assert: after the move to column 0 the whole line is drawn, its continuation under the outcome column.
    drawn = re.sub(r"\x1b\[[0-9;]*m", "", raw.getvalue().split("\x1b[1G")[-1]).splitlines()
    assert drawn[0].startswith("crystaldiskinfo-portable 9.4.2          up to date")
    assert len(drawn) > 1 and all(line.startswith(" " * 25) and line.strip() for line in drawn[1:])
    assert all(len(line) <= 60 for line in drawn), "a line wider than the terminal wraps at its edge, to column 0"


def test_a_terminal_that_cannot_encode_a_later_line_keeps_the_lines_already_drawn_once(monkeypatch) -> None:
    """The fall back to plain text happens at the line that fails: the lines of the same event drawn before it are not drawn again."""
    from rich.console import Console

    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp1252", errors="strict", write_through=True)
    console = Console(file=stream, force_terminal=True, color_system=None, width=200, legacy_windows=False)

    _feed(ConsoleReporter(console=console), [PackageStart({"name": "tool", "path": "x"}), PhaseStart("Track"),
                                             Step("first line ok\nsecond line \u4e2d\u6587 name")])

    text = raw.getvalue().decode("cp1252")
    assert text.count("first line ok") == 1 and "second line ?? name" in text
