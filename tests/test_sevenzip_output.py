"""What a person sees of 7-Zip: nothing when it succeeds, everything when it fails.

Usage and API
-------------
Unit tests: a fake process runner stands in for 7-Zip.

Implementation Approach
-----------------------
The reported events are collected; ``Diagnostic`` goes to the log files only, ``SubprocessLine`` also to the screen.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from gupkg.report.events import Diagnostic, SubprocessLine, use_reporter
from gupkg.services.unpack.sevenzip import SevenZip, SevenZipError
from gupkg.system.port import ProcessAborted

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("outcome", ["success", "failure", "stopped"], ids=str)
def test_the_output_of_7zip_is_shown_only_when_it_does_not_succeed(tmp_path: Path, outcome: str) -> None:
    """A successful extraction writes the lines to the log alone; a failed or stopped one shows them."""

    def run(_argv: object, on_line: object, **_options: object) -> SimpleNamespace:
        """Print one line, then end as the case says."""
        on_line("Scanning the drive")
        if outcome == "stopped":
            raise ProcessAborted("too large")
        return SimpleNamespace(returncode=0 if outcome == "success" else 2, stdout="", stderr="")

    events: list[object] = []
    seven_zip = SevenZip(SimpleNamespace(run=run), tmp_path / "7z.exe")
    with use_reporter(SimpleNamespace(handle=events.append)):
        if outcome == "success":
            seven_zip.extract(tmp_path / "a.7z", tmp_path)
        else:
            with pytest.raises(SevenZipError):
                seven_zip.extract(tmp_path / "a.7z", tmp_path)

    kinds = [type(getattr(event, "payload", event)) for event in events]
    assert kinds == [Diagnostic if outcome == "success" else SubprocessLine]
