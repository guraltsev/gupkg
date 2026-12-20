"""Cover how the manager shows an unowned-file refusal: the CLI's ``file-exists`` failure is on the run screen, in words.

Behavior covered: an update that the CLI refuses with the error code ``file-exists`` ends on the run screen with the whole message
(the path, the reason, the ``--overwrite`` value that lifts it), the verdict line and the one-line failure summary, under the hint
line and above the status line, at 80x24. The manager has no overwrite key: the message names the CLI flag.

Real: the Textual manager, its run screen, session and follower. Mocked: the ``gupkg`` executable (a scripted double).
Out of scope: the refusal itself (``test_engine_unowned_files.py``).
"""

from __future__ import annotations

from pathlib import Path

from gupkg_ui.screens.run import RunScreen
from tests.support.ui_screens import has, open_browser, run_app, screen_text, update_run, wait_for
from tests.support.ui import FakeGupkg, entry, result
import pytest

pytestmark = pytest.mark.process

# Message shown for the sample unowned file.
MESSAGE = (
    "alpha cannot be installed: 'C:\\Users\\me\\opt\\bin\\tool.exe' already exists and no installed package owns it. Move or "
    "delete that file, or run the command again with --overwrite=orphaned-bin-files to replace it."
)


def test_the_run_screen_shows_the_unowned_file_refusal(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """The refusal text (path, reason, the flag) is on the finished run screen at 80x24, with the hint and status lines."""
    update_run(recorded_fake, tmp_path, ("alpha",), records=[
        {"event": "phase_start", "phase": "Resolve"}, {"event": "error", "text": MESSAGE},
        {"event": "phase_end", "phase": "Resolve", "status": "failed", "elapsed": 0.1},
    ])
    # The update fails with the refusal, and the fake CLI answers with that document.
    failing = result("update", [entry("alpha", ok=False, status="failed", code=2, error={"code": "file-exists", "message": MESSAGE})])
    recorded_fake.scenario["update"][0]["doc"] = failing
    recorded_fake.scenario["update"][0]["events"]["result"] = failing
    recorded_fake.respond("update", **recorded_fake.scenario["update"].pop(0))
    shown: list[list[str]] = []

    # Act: drive the screens and keep what they show.
    async def scenario(app, pilot) -> None:
        """Run the refused update and keep what the screen shows."""
        await open_browser(app, pilot)
        await pilot.press("u")
        await wait_for(pilot, lambda: has(app, "Update 1 package?"), "the confirmation")
        await pilot.press("y")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and app.screen.outcome is not None, "the run to finish")
        shown.append(screen_text(app))

    # Act: run the app through the scenario.
    run_app(tmp_path, recorded_fake, scenario, size=(80, 24))

    # Assert: the refusal and its advice are shown on the failed run screen.
    text = " ".join(" ".join(shown[0]).split())
    assert "alpha cannot be installed: 'C:\\Users\\me\\opt\\bin\\tool.exe' already exists and no installed package owns it." in text
    assert "--overwrite=orphaned-bin-files" in text and "to replace it." in text
    assert any("Failed (exit code 2)" in row for row in shown[0]) and shown[0][0].strip() and shown[0][-1].strip()
    print("\n".join(shown[0]))
