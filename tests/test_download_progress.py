"""Cover download size and progress feedback visible to command-line and UI users.

Behaviour covered: a download of known length announces its total and ends with one event whose ``done`` equals its total (not
two); redirected human output of an install has exactly one lasting line per download and no carriage returns, while
``--json`` keeps standard output a single document; a server that omits the size is shown as bytes received, and the final event
states the size that was learned; a UI receives transient progress text and one lasting line with the size.

Real: the HTTP client policy (``gupkg.services.http``), the engine, the argument parser, the event stream and the plain-text
renderer. Mocked: a ``FakeSystem`` that serves the downloaded bytes (and announces, or withholds, their size). Real network
behaviour and the Rich terminal bar (``test_console_renderer.py``) are out of scope.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gupkg.report.events import MultiReporter, Progress, event_to_dict, use_reporter
from gupkg.report.layout import Layout
from gupkg.services.http import HttpClient
from gupkg.system.fake import FakeResponse, FakeSystem
from tests.support.cli import CliWorld
from gupkg_ui.render import EventRenderer
from tests.support.reporters import Collector

pytestmark = pytest.mark.unit


class Shown:
    """A reporter that keeps what a person sees: the lasting lines of the layout and the live text of the UI renderer."""

    def __init__(self) -> None:
        self.layout, self.renderer = Layout(unicode=False), EventRenderer(hold=False)
        self.lines: list[str] = []
        self.transients: list[str] = []

    def handle(self, event: Progress) -> None:
        record = event_to_dict(event)
        self.lines += [line.text for line in self.layout.feed(record) if line.text]
        self.renderer.feed([record])
        live = self.renderer.progress_text()
        if live:
            self.transients.append(live)


def download(system: FakeSystem, tmp_path: Path, content: bytes, *reporters) -> list[Progress]:
    """Download a fixture through the HTTP client with *reporters* installed; return the progress events it sent."""
    collector = Collector()
    with use_reporter(MultiReporter([collector, *reporters])):
        HttpClient(system, cache_dir=tmp_path / "cache", env={}, retries=0).download("https://example.invalid/payload", label="Downloading update")
    return [event for event in collector.events if isinstance(event, Progress)]


def test_a_download_of_known_size_announces_its_total_and_completes_once(tmp_path: Path) -> None:
    """The first event carries the total, and exactly one event ends the transfer with done equal to total."""
    system = FakeSystem(tmp_path / "machine")
    content = b"x" * (300 * 1024)
    system.add_url("https://example.invalid/payload", content)

    progress = download(system, tmp_path, content)

    assert progress[0] == Progress("Downloading update", 0, len(content))
    assert [event for event in progress if event.done == event.total] == [Progress("Downloading update", len(content), len(content))]


def test_a_redirected_install_prints_one_final_progress_line_and_json_keeps_standard_output_clean(cli_world: CliWorld) -> None:
    """Human output has one lasting Fetch line per download and no carriage return; --json standard output is only the document."""
    cli_world.publish("tool", "1.0.0", members={"tool.exe": "payload" * 5000})
    cli_world.publish("other", "1.0.0", members={"other.exe": "payload" * 5000})

    human = cli_world.cli("install", "tool")
    machine = cli_world.cli("install", "other", "--json")

    lines = [line for line in human.out.splitlines() if "tool-1.0.0.zip" in line and "Fetch" in line]
    assert human.code == 0 and len(lines) == 1 and "\r" not in human.out
    assert json.loads(machine.out)["ok"] is True
    assert "==>" not in machine.out and len([line for line in machine.err.splitlines() if "other-1.0.0.zip" in line and "Fetch" in line]) == 1


def test_the_events_file_of_an_install_carries_the_progress_of_the_download(cli_world: CliWorld) -> None:
    """A UI that follows --events-file sees the total up front and a last event that equals it."""
    cli_world.publish("tool", "1.0.0", members={"tool.exe": "payload" * 5000})

    assert cli_world.cli("install", "tool", "--events-file", "run.jsonl").code == 0

    records = [json.loads(line) for line in (cli_world.user / "tool" / ".gupkg" / "logs" / "run.jsonl").read_text(encoding="utf-8").splitlines()]
    progress = [record for record in records if record["event"] == "progress"]
    assert progress[0]["done"] == 0 and progress[0]["total"] and progress[-1]["done"] == progress[-1]["total"] == progress[0]["total"]
    assert sum(record["done"] == record["total"] for record in progress) == 1


def test_a_download_of_unknown_size_reports_received_bytes(tmp_path: Path) -> None:
    """A server that omits the size is shown as bytes received, and the final event states the size it learned."""
    system = FakeSystem(tmp_path / "machine")
    content = b"x" * (200 * 1024)
    system.add_url("https://example.invalid/payload", FakeResponse(content, report_size=False))
    shown = Shown()

    progress = download(system, tmp_path, content, shown)

    assert progress[0] == Progress("Downloading update", 0, None)
    assert all(event.total is None for event in progress[:-1])
    assert progress[-1] == Progress("Downloading update", len(content), len(content))
    assert shown.lines == ["ok Downloading update  200.0 KiB"]


def test_a_live_ui_gets_transient_progress_then_one_final_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Intermediate progress is transient text, and the lasting lines are exactly one line with the size."""
    system = FakeSystem(tmp_path / "machine")
    content = b"x" * (256 * 1024)
    system.add_url("https://example.invalid/payload", content)
    clock = iter(float(index) for index in range(10_000))
    monkeypatch.setattr("gupkg.services.http.time.monotonic", lambda: next(clock))
    shown = Shown()

    download(system, tmp_path, content, shown)

    assert shown.transients and all("(100%)" not in text for text in shown.transients)
    assert shown.lines == ["ok Downloading update  256.0 KiB"]
