"""Cover what a person sees and can do in the two UI programs, driven with Textual's pilot on a scripted ``gupkg``.

Behaviour covered: every screen of both programs (browser, package view, run view while running and after, the update confirmation, the checksum question, the cancel question, uninstall
confirmation, version picker, log view, help) shows a complete key-hint line on top and a status line at the bottom, at 80x24 and at 200x50; the hint lines of the browser and the package view
name their keys with plain verbs (``u update``, ``c look only``, ``v verify``) and fit 78 columns; the status line counts updates available and packages that need repair and, after a run,
says what happened (``Finished: 1 updated``); every key starts one ``gupkg`` call (``c`` is ``update --check-only``, ``v`` is ``verify``); the browser lists packages, filters, opens a package
and comes back with its filter and selection intact (and reloaded) after a run, all inside one application; the run view shows the phase headers in order, ends with the verdict as its last line and
follows the tail of a 2,000-line events file while still answering keys; Escape during a run asks "Cancel after the current package?" and a yes asks the running call to stop; dialogs answer only to
explicit keys (Enter never confirms); text from packages with markup characters is shown literally; ``gupkg-tui`` opens the package view of its target and Escape leaves the program.

Real: the Textual apps, screens, session, follower and subprocesses. Mocked: the ``gupkg`` executable (a scripted double replaying recorded documents) and the machine's settings (temporary files).
Out of scope: the real CLI (``test_manager_real_cli.py``), colour (``test_ui_render.py``) and real terminals (manual smoke test).
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from gupkg_ui.client import Client
from gupkg_ui.console import closing_text
from gupkg_ui.follow import EventStream
from gupkg_ui.render import EventRenderer, Note, verdict_lines
from gupkg_ui.screens.modals import ConfirmScreen
from gupkg_ui.screens.run import MAX_LOG_LINES, RunScreen
from tests.support.ui import FakeGupkg, entry, fixture_json, list_doc, purge_plan, registry_doc, result
from tests.support.ui_screens import has, open_browser, run_app, screen_text, update_run, wait_for

pytestmark = pytest.mark.process

# Terminal sizes that every screen is rendered at.
SIZES = [pytest.param((80, 24), id="80x24"), pytest.param((200, 50), id="200x50")]


def content(app) -> list[str]:
    """Return the rows of the screen between the two frame lines that show something (scroll-bar glyphs and blank rows left out)."""
    return [row.strip() for row in screen_text(app)[1:-1] if any(character.isalnum() for character in row)]


def ended(app, name: str, words: str = "updated") -> bool:
    """Return whether the screen shows the outcome line of package *name*: its name first, then its outcome words."""
    return any(row.split()[:1] == [name] and words in row for row in screen_text(app))


def assert_frame(app, width: int) -> None:
    """Assert the fixed frame: a hint line on top that is complete (not clipped) and a status line at the bottom."""
    rows = screen_text(app)
    hint, status = rows[0], rows[-1]
    assert hint.strip() and "…" not in hint, f"the key-hint line is missing or clipped: {hint!r}"
    assert status.strip(), "the status line is empty"
    assert len(hint) <= width


def info_of(name: str, tmp_path: Path) -> dict:
    """Return the recorded ``info`` document of ``alpha`` turned into the one of *name* (the same shape, another package)."""
    text = json.dumps(fixture_json("info_alpha.json", tmp_path)).replace("alpha", name)
    return json.loads(text)


# The setting under which a download nothing vouches for is asked about.
ASK = '[checksum]\nmissing = "ask"'


def skipped_alpha(fake: FakeGupkg, tmp_path: Path) -> None:
    """Schedule the first ``update`` call: the CLI skips alpha because nothing vouches for its download and nobody could be asked."""
    error = {"code": "checksum-missing", "message": "no checksum", "url": "https://example.org/alpha.zip", "skippable": True}
    doc = result("update", [entry("alpha", ok=False, status="skipped", code=3, error=error)])
    fake.respond("update", doc=doc, events={"dir": str(tmp_path / "home" / "opt" / ".gupkg" / "logs"), "result": doc, "packages": [{"name": "alpha", "path": str(tmp_path / "home" / "opt" / "alpha"), "records": []}]})


# -- the frame ----------------------------------------------------------------------


@pytest.mark.parametrize("size", SIZES)
def test_every_screen_of_the_manager_has_a_hint_line_and_a_status_line(tmp_path: Path, recorded_fake: FakeGupkg, size) -> None:
    """The browser, package view, update confirmation, uninstall question, version picker, log view, help and the run view (running and finished) all keep the frame."""
    update_run(recorded_fake, tmp_path, ("alpha",))
    seen: list[str] = []

    async def scenario(app, pilot) -> None:
        """Visit each screen and check the frame on it."""
        width = size[0]
        # The browser, then the help screen.
        await open_browser(app, pilot)
        assert_frame(app, width), seen.append("browser")
        await pilot.press("question_mark")
        await wait_for(pilot, lambda: has(app, "Browser"), "help")
        assert_frame(app, width), seen.append("help")
        # The end of the help fits on the large screen only.
        assert width < 200 or has(app, "q quits; in the log, the version list and this help it only goes back")
        # Close the help, open the package view and its log view.
        await pilot.press("escape")
        await pilot.press("enter")
        await wait_for(pilot, lambda: has(app, "Installed:"), "the package view")
        assert_frame(app, width), seen.append("package")
        await pilot.press("l")
        await wait_for(pilot, lambda: has(app, "log of alpha"), "the log view")
        assert_frame(app, width), seen.append("log")
        await pilot.press("escape")
        # The uninstall question, which is answered no.
        await pilot.press("x")
        await wait_for(pilot, lambda: has(app, "Uninstall"), "the uninstall question")
        assert_frame(app, width), seen.append("uninstall question")
        await pilot.press("n")
        # The version picker.
        await pilot.press("s")
        await wait_for(pilot, lambda: has(app, "choose the version to activate"), "the version picker")
        assert_frame(app, width), seen.append("version picker")
        await pilot.press("escape")
        # Update the package and follow the run to its end.
        await pilot.press("u")
        await wait_for(pilot, lambda: has(app, "Update 1 package?"), "the update confirmation")
        assert_frame(app, width), seen.append("update confirmation")
        await pilot.press("y")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen), "the run view")
        assert_frame(app, width), seen.append("run")
        await wait_for(pilot, lambda: app.screen.outcome is not None, "the run to finish")
        assert_frame(app, width), seen.append("run finished")

    run_app(tmp_path, recorded_fake, scenario, size=size)

    assert seen == ["browser", "help", "package", "log", "uninstall question", "version picker", "update confirmation", "run", "run finished"]


@pytest.mark.parametrize("size", SIZES)
def test_the_checksum_question_and_the_cancel_question_have_the_frame(tmp_path: Path, recorded_fake: FakeGupkg, size) -> None:
    """The two questions asked during a run keep the hint and status lines as well (``checksum.missing = "ask"``: the skipped package is asked about)."""
    skipped_alpha(recorded_fake, tmp_path)
    doc = result("update", [entry("alpha")])
    recorded_fake.respond("update", doc=doc, events={"dir": str(tmp_path / "home" / "opt" / ".gupkg" / "logs"), "stop_after": 0, "result": doc, "packages": [{"name": "alpha", "path": str(tmp_path / "home" / "opt" / "alpha"), "records": []}]})

    async def scenario(app, pilot) -> None:
        """Reach the checksum question, answer yes, then open the cancel question during the re-run."""
        await open_browser(app, pilot)
        # Confirm the update; the first call skips alpha, which raises the checksum question.
        await pilot.press("u")
        await wait_for(pilot, lambda: has(app, "Update 1 package?"), "the confirmation")
        await pilot.press("y")
        await wait_for(pilot, lambda: has(app, "Install it once unverified?"), "the checksum question")
        assert has(app, "url: https://example.org/alpha.zip")
        assert_frame(app, size[0])
        # Approve the download, then ask to cancel during the re-run.
        await pilot.press("y")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and ended(app, "alpha"), "the run to wait after its first package")
        await pilot.press("escape")
        await wait_for(pilot, lambda: has(app, "Cancel after the current package?"), "the cancel question")
        assert_frame(app, size[0])
        # Confirm the cancellation and wait for the run to end.
        await pilot.press("y")
        await wait_for(pilot, lambda: app.screen.outcome is not None if isinstance(app.screen, RunScreen) else False, "the run to end")

    run_app(tmp_path, recorded_fake, scenario, size=size, settings=ASK)


@pytest.mark.parametrize("size", SIZES)
def test_the_package_program_has_the_frame_and_escape_leaves_it(tmp_path: Path, recorded_fake: FakeGupkg, size) -> None:
    """``gupkg-tui`` opens the package view of its target with the frame; Escape at that view quits the program with exit code 0."""
    codes: list[object] = []

    async def scenario(app, pilot) -> None:
        """Open, check the frame, press Escape."""
        await wait_for(pilot, lambda: has(app, "Installed:"), "the package view")
        assert has(app, "alpha") and has(app, "Versions in the package folder")
        assert [line.split("  ")[-1].strip() for line in screen_text(app) if "2.0.0" in line and "populated" in line] == ["no upstream"]
        assert_frame(app, size[0])
        assert screen_text(app)[0].strip() == "Esc quit  u update  c look only  v verify  r repair  s switch  ? help"
        await pilot.press("escape")
        await wait_for(pilot, lambda: app.return_code is not None, "the program to leave")
        codes.append(app.return_code)

    # Act: run the package program.
    run_app(tmp_path, recorded_fake, scenario, size=size, program="tui")

    # Assert: it left with code 0, having made only a read call.
    assert codes == [0]
    assert recorded_fake.read_calls() == ["info"] and recorded_fake.calls() == []


def test_the_keys_and_the_state_are_said_in_plain_words_at_80x24(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """The hint lines of the browser and the package view name each key by what it does and fit 78 columns; the status line counts updates available.

    ``?`` explains the look (``c``, changes nothing) and the verify keys; the update confirmation says what happens and how to go back, and after the run
    the status line says what it did (``Finished: 1 updated``).
    """
    update_run(recorded_fake, tmp_path, ("alpha",))
    seen: dict[str, list[str]] = {}

    async def scenario(app, pilot) -> None:
        """Keep the browser, the help, the package view, the update confirmation and the finished run view as they are drawn."""
        await open_browser(app, pilot)
        await wait_for(pilot, lambda: "source main @ 4f2a9c1" in app.registry and has(app, "2 packages"), "the registry state")
        seen["browser"] = screen_text(app)
        await pilot.press("question_mark")
        await wait_for(pilot, lambda: has(app, "Browser"), "the help")
        seen["help"] = screen_text(app)
        await pilot.press("escape")
        await pilot.press("enter")
        await wait_for(pilot, lambda: has(app, "Installed:"), "the package view")
        seen["package"] = screen_text(app)
        await pilot.press("u")
        await wait_for(pilot, lambda: has(app, "Update 1 package?"), "the confirmation")
        seen["confirmation"] = screen_text(app)
        await pilot.press("y")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and app.screen.outcome is not None, "the run to finish")
        seen["run"] = screen_text(app)

    run_app(tmp_path, recorded_fake, scenario)

    for name, rows in seen.items():
        print(f"--- {name} ---", *rows, sep="\n")
    browser, package = seen["browser"], seen["package"]
    assert browser[0].strip() == "Enter open  u update  U all  c look only  v verify  a avail  ? help  q quit"
    assert package[0].strip() == "Esc back  u update  c look only  v verify  r repair  s switch  ? help"
    assert len(browser[0].rstrip()) <= 78 and len(package[0].rstrip()) <= 78
    assert "2 packages · 2 updates available · 0 need repair" in browser[-1] and " · alpha update available · " in package[-1]
    assert any(line.strip() == "status: update available → 2.0.0" for line in package)
    help_text = " ".join(" ".join(seen["help"]).split())
    assert "c looks for a newer version of the selected package and changes nothing" in help_text
    assert "v verify (changes nothing), V verify and repair what is wrong" in help_text
    confirmation = " ".join(" ".join(seen["confirmation"]).split())
    assert "Look for a new version of 1 package at its vendor, download it and switch to it." in confirmation and "Old versions stay" in confirmation
    assert seen["run"][-1].strip().startswith("Update: alpha: Finished: 1 updated")


# -- the browser --------------------------------------------------------------------


def test_the_browser_lists_the_packages_and_the_status_line_counts_them(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """Name, version, status in plain words (with the newer version) and registry columns; the status line has the scope, the counts and the registry revision."""
    async def scenario(app, pilot) -> None:
        """Read the table and the status line."""
        await open_browser(app, pilot)
        await wait_for(pilot, lambda: "source main @ 4f2a9c1" in app.registry and has(app, "2 packages"), "the registry state")
        rows = screen_text(app)
        assert any(word in rows[1] for word in ("Name", "Version")) and any("alpha" in row and "update available → 2.0.0" in row for row in rows)
        assert "2 packages · 2 updates available · 0 need repair" in rows[-1]

    run_app(tmp_path, recorded_fake, scenario)


def test_the_browser_shows_the_scope_on_the_status_line_at_80x24_and_has_no_mode_column(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """A run has one scope: at 80x24 the status line starts with ``user · <root>`` (the root shortened, its last folders kept) and then the counts of ``list --json``; the window title has the full root; the table has no Mode column."""
    shown: dict[str, object] = {}
    listed = fixture_json("list.json", tmp_path)

    async def scenario(app, pilot) -> None:
        """Wait for the inventory and keep what the screen and the app show."""
        await open_browser(app, pilot)
        await wait_for(pilot, lambda: "source main @ 4f2a9c1" in app.registry and has(app, "2 packages"), "the registry state")
        shown["rows"], shown["title"], shown["label"] = screen_text(app), app.sub_title, app.env.scope_label

    # Act: show the browser and capture the rows.
    run_app(tmp_path, recorded_fake, scenario)

    # Assert: the scope is on the status line and in the title, and there is no mode column.
    rows = shown["rows"]
    root = tmp_path / "roots" / "user"
    assert shown["label"] == f"user · {root}" and shown["title"] == f"user · {root}"
    counts = [sum(item["status"] == status for item in listed["packages"]) for status in ("outdated", "broken")]
    status = rows[-1].strip()
    assert status.startswith("user · C:\\…\\") and "\\roots\\user · " in status and len(rows[-1]) <= 80
    assert f"{len(listed['packages'])} packages · {counts[0]} updates available · {counts[1]} need repair" in status
    assert "Mode" not in rows[1] and rows[1].split()[:3] == ["Name", "Version", "Status"]


def test_the_package_program_shows_the_scope_first_on_its_status_line_at_80x24(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """``gupkg-tui`` shares the app: its status line starts with ``user · <root>`` and then names the package; the window title has the full root."""
    seen: dict[str, object] = {}

    async def scenario(app, pilot) -> None:
        """Wait for the package view and keep the status line."""
        await wait_for(pilot, lambda: has(app, "Installed:") and " · alpha " in screen_text(app)[-1], "the package view")
        seen["status"], seen["title"] = screen_text(app)[-1].strip(), app.sub_title

    run_app(tmp_path, recorded_fake, scenario, program="tui")

    assert seen["status"].startswith("user · C:\\…\\") and " · alpha " in seen["status"]
    assert seen["title"] == f"user · {tmp_path / 'roots' / 'user'}"


def test_the_a_key_lists_the_registry_packages_that_are_not_installed_and_a_second_press_hides_them(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """``a`` adds the registry's packages that are not installed to the table (the real CLI gives them the document's mode, like every row), says so in the status line, and ``a`` again hides them."""
    # The recorded documents of the real CLI: ``list`` and ``list --available`` are two reads with two answers (the double tells them apart).
    recorded_fake.respond("list --available", doc=fixture_json("list_available.json", tmp_path, "cli_docs"))
    seen: dict[str, object] = {}

    async def scenario(app, pilot) -> None:
        """Press ``a`` and read the table, the hint line and the status line; press it again."""
        await open_browser(app, pilot)
        await pilot.press("a")
        await wait_for(pilot, lambda: has(app, "copyq") and has(app, "graphviz"), "the available packages")
        seen["shown"] = (screen_text(app)[0], app.status_line(), [row for row in screen_text(app) if "copyq" in row])
        await pilot.press("a")
        await wait_for(pilot, lambda: not has(app, "copyq"), "the available packages to be hidden")

    # Act: open the available list, then hide it again.
    run_app(tmp_path, recorded_fake, scenario)

    # Assert: the hint, the status line and the rows describe the available packages.
    hint, status, rows = seen["shown"]
    assert "a hide" in hint
    assert "3 available from the sources" in status and "2 packages" in status and status.startswith("user · ")
    assert rows and "available" in rows[0]
    assert recorded_fake.read_calls() == ["list", "registry status", "list", "list --available", "registry status", "list", "registry status"]
    assert recorded_fake.calls() == []


def test_the_a_key_marks_a_package_this_mode_cannot_install_and_the_status_line_gives_the_reason(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """Owner answer Q14: a registry package the mode cannot install is listed, marked ``system only`` with the CLI's reason, which the status line shows on the highlighted row."""
    recorded = fixture_json("list_available.json", tmp_path, "cli_docs")
    reason = next(row["restriction_reason"] for row in recorded["packages"] if row["name"] == "drv")
    recorded_fake.respond("list --available", doc=recorded)
    seen: dict[str, object] = {}

    async def scenario(app, pilot) -> None:
        """Press ``a`` (the table is alpha, beta, copyq, drv, graphviz), move onto drv and read the table and the status line."""
        # Open the available list and move onto the system-only package.
        await open_browser(app, pilot)
        await pilot.press("a")
        await wait_for(pilot, lambda: has(app, "drv"), "the available package")
        await pilot.press("down", "down", "down")
        await wait_for(pilot, lambda: has(app, "is system only"), "the restriction on the status line")
        seen["rows"], seen["status"] = screen_text(app), app.screen.status_text()

    # Act: run the browser through the keys.
    run_app(tmp_path, recorded_fake, scenario)

    rows = seen["rows"]
    assert any("drv" in row and "available (system only)" in row for row in rows)
    assert rows[-1].strip().startswith("user · C:\\…\\") and " · drv is system only: " in rows[-1]
    assert f"drv is system only: {reason}" in seen["status"]


def test_filter_selection_and_the_application_survive_opening_a_package_and_a_run(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """Filter to ``beta``, open it, run an update and go back: the same application is still on the browser with the filter text and the selection, and the list was re-read."""
    update_run(recorded_fake, tmp_path, ("beta",))
    recorded_fake.respond("list", doc=list_doc([("alpha", "user", "outdated", "1.0.0", "2.0.0", str(tmp_path / "home" / "opt" / "alpha")), ("beta", "user", "installed", "2.0.0", None, str(tmp_path / "home" / "opt" / "beta"))]))
    recorded_fake.read_scenario["info"].clear()
    recorded_fake.respond("info", doc=info_of("beta", tmp_path))
    identity: list[object] = []

    async def scenario(app, pilot) -> None:
        """Filter, open, update, come back."""
        await open_browser(app, pilot)
        identity.append(id(app))
        # Type a filter that leaves only beta.
        await pilot.press("slash")
        for letter in "bet":
            await pilot.press(letter)
        await wait_for(pilot, lambda: not has(app, "alpha"), "the filter to apply")
        # Open the package view of the filtered row.
        await pilot.press("enter")
        await pilot.press("enter")
        await wait_for(pilot, lambda: has(app, "Installed:"), "the package view")
        # Update it and wait for the run to finish.
        await pilot.press("u")
        await wait_for(pilot, lambda: has(app, "Update 1 package?"), "the confirmation")
        await pilot.press("y")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and app.screen.outcome is not None, "the run to finish")
        # Go back; the same application shows the browser again with the filter in place.
        await pilot.press("escape")
        await pilot.press("escape")
        await wait_for(pilot, lambda: has(app, "beta") and has(app, "installed"), "the browser to be back and reloaded")
        assert id(app) == identity[0] and not has(app, "alpha")
        assert has(app, "bet")
        assert app.screen.selected_target() == "beta"

    run_app(tmp_path, recorded_fake, scenario)

    assert recorded_fake.read_calls().count("list") == 2


def test_names_with_markup_characters_are_shown_literally(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """A package called ``[bold red]x[/]`` or with a control character is drawn as typed; the program neither crashes nor styles it."""
    hostile = "[bold red]x[/] \x1b[31m"
    recorded_fake.read_scenario["list"].clear()
    recorded_fake.respond("list", doc=list_doc([(hostile, "user", "installed", "[b]1[/b]", None, None)]))

    async def scenario(app, pilot) -> None:
        """The row shows the characters, cleaned."""
        await wait_for(pilot, lambda: has(app, "[bold red]x[/]"), "the hostile name")
        assert has(app, "[b]1[/b]") and not any("\x1b" in row for row in screen_text(app))

    run_app(tmp_path, recorded_fake, scenario)


def test_an_unreadable_inventory_is_shown_in_the_status_line_not_a_crash(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """If the listing cannot be read the browser says so (ERROR in the status line, the full text in a notification and in ``app.problems``) and stays usable."""
    recorded_fake.read_scenario["list"].clear()
    recorded_fake.respond("list", doc={"nonsense": True})

    async def scenario(app, pilot) -> None:
        """Wait for the error and quit with the key."""
        await wait_for(pilot, lambda: has(app, "ERROR:"), "the error")
        assert any("DocumentError" in text and "'api' is missing" in text for text in app.problems)
        await pilot.press("q")

    run_app(tmp_path, recorded_fake, scenario)


def test_an_unreadable_registry_status_shows_a_message_in_the_status_line_at_80x24(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """A registry status that cannot be read is not left out silently: ``ERROR: sources unreadable: <reason>`` leads the program's part of the status line, the full text is in ``app.problems``, the browser still lists the packages."""
    recorded_fake.read_scenario["registry status"] = []
    recorded_fake.respond("registry status", error=OSError("cache is locked"))
    seen: dict[str, object] = {}

    async def scenario(app, pilot) -> None:
        """Wait for the error and keep the screen."""
        await open_browser(app, pilot)
        await wait_for(pilot, lambda: "sources unreadable" in screen_text(app)[-1], "the message in the status line")
        seen["screen"], seen["problems"] = screen_text(app), list(app.problems)

    # Act: show the browser while the registry status cannot be read.
    run_app(tmp_path, recorded_fake, scenario)

    # Assert: the message is on the status line and the packages are still listed.
    screen = seen["screen"]
    print("\n".join(screen))
    assert "ERROR: sources unreadable: cache is locked" in screen[-1] and len(screen[-1]) <= 80
    assert any("alpha" in row for row in screen) and "OSError" in seen["problems"][0] and "locked" in seen["problems"][0]


def test_no_read_of_the_manager_starts_the_cli(tmp_path: Path, recorded_fake: FakeGupkg, monkeypatch: pytest.MonkeyPatch) -> None:
    """The inventory, ``a``, a package's details and the registry state are read in-process: with the ``Client`` made to fail on any use, the browser and the package view still work and the double saw no call."""
    async def forbidden(*args, **kwargs):
        """Fail the test: a read went through the CLI."""
        raise AssertionError("a read used the Client")

    monkeypatch.setattr(Client, "query", forbidden)
    monkeypatch.setattr(Client, "call", forbidden)
    recorded_fake.respond("list --available", doc=fixture_json("list_available.json", tmp_path, "cli_docs"))

    # Open the browser, the available list and a package view; none may use the CLI client.
    async def scenario(app, pilot) -> None:
        """Load, press ``a``, open the first package."""
        await open_browser(app, pilot)
        await pilot.press("a")
        await wait_for(pilot, lambda: has(app, "copyq"), "the available packages")
        await pilot.press("enter")
        await wait_for(pilot, lambda: has(app, "Installed:"), "the package view")

    run_app(tmp_path, recorded_fake, scenario)

    assert recorded_fake.calls() == [] and {"list", "list --available", "info", "registry status"} <= set(recorded_fake.read_calls())


def test_a_package_whose_active_version_cannot_be_read_is_unknown_not_uninstalled(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """A package whose ``current`` cannot be read needs repair and is not called "not installed"; what each source has is listed by its name, as in ``gupkg info``."""
    document = fixture_json("info_alpha.json", tmp_path)
    document["packages"][0].update(
        status="broken", version=None, problems=['"current" could not be read: access denied'], following="main/alpha", registry_versions=["2.0.0"],
        sources={"backup": ["1.0.0", "1.0.0.local.1"]},
        last_check={"checked": "2026-01-02T03:04:05Z", "found": "2.0.0", "outcome": "newer", "phases": {}})
    recorded_fake.read_scenario["info"].clear()
    recorded_fake.respond("info", doc=document)

    async def scenario(app, pilot) -> None:
        """Read the view of ``gupkg-tui``."""
        await wait_for(pilot, lambda: has(app, "Installed: unknown"), "the package view")
        assert has(app, "status: needs repair") and has(app, "access denied") and not has(app, "not installed")
        assert has(app, "In source main: 2.0.0") and has(app, "In source backup: 1.0.0, 1.0.0.local.1")
        assert has(app, "Last look for updates: 2026-01-02T03:04:05Z, found 2.0.0 (newer)")

    async def browse(app, pilot) -> None:
        """Read the row of the browser, which says the same about the version."""
        await wait_for(pilot, lambda: has(app, "needs repair"), "the browser")
        assert any(row.split()[:4] == ["alpha", "unknown", "needs", "repair"] for row in screen_text(app)) and has(app, "· 1 need")
        assert screen_text(app)[-1].count("1 package ·") == 1

    run_app(tmp_path, recorded_fake, scenario, program="tui")
    listed = list_doc([("alpha", "user", "broken", None, None, None)])
    recorded_fake.read_scenario["list"].clear()
    recorded_fake.respond("list", doc=listed)
    run_app(tmp_path, recorded_fake, browse)


def test_the_browser_says_what_an_install_does_and_which_packages_an_update_passes_over(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """Only an installed package is installed "again"; U names what it leaves out, and a package that may be installed is not called uninstalled."""
    document = list_doc([
        ("lost", "user", "broken", None, "2.0", str(tmp_path / "lost")), ("old", "user", "local", None, "1.0", str(tmp_path / "old")),
        ("spare", "user", "local", None, "3.0", str(tmp_path / "spare")), ("tool", "user", "installed", "1.0", None, str(tmp_path / "tool")),
        ("web", "user", "available", None, None, None),
    ])
    document["packages"][1]["maybe_installed"] = "it is not known whether it is installed: run one of two commands"
    recorded_fake.read_scenario["list"].clear()
    recorded_fake.respond("list", doc=document)
    asked: list[str] = []

    async def scenario(app, pilot) -> None:
        """Open the question of every row, then press U."""
        await wait_for(pilot, lambda: has(app, "spare"), "the browser")
        assert any(row.split()[:4] == ["old", "unknown", "maybe", "installed"] for row in screen_text(app)) and has(app, "1 needs repair")
        for _ in range(5):
            await pilot.press("i")
            await wait_for(pilot, lambda: has(app, "Install "), "the question")
            asked.append(" ".join(" ".join(screen_text(app)).replace("│", " ").split()))
            await pilot.press("escape")
            await wait_for(pilot, lambda: not has(app, "Install "), "the browser")
            await pilot.press("down")
        await pilot.press("U")
        await wait_for(pilot, lambda: has(app, "Left out, needs repair: lost") and has(app, "Left out, not known whether"), "what is left out")

    run_app(tmp_path, recorded_fake, scenario, size=(120, 40), toasts=True)

    lost, old, spare, tool, web = asked
    assert "Install lost?" in lost and "Install old?" in old and all("not known which version was active" in text and "takes the newest version in its folder" in text for text in (lost, old))
    # The list names the newest version anywhere (3.0), which may be one of a source; an install takes the newest one in the folder.
    assert "Install spare?" in spare and "takes the newest version in its folder" in spare and "3.0" not in spare and "installed again" not in spare and "x uninstalls it" in spare
    assert "Install or repair tool?" in tool and "the active version, 1.0, is installed again" in tool
    assert "Install web?" in web and "newest version" in web and "installed again" not in web and recorded_fake.calls() == []


def test_the_package_view_says_that_a_package_may_be_installed(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """The version, the status, the status line and the note agree, and no newer version is offered."""
    document = fixture_json("info_alpha.json", tmp_path)
    document["packages"][0].update(status="local", version=None, newest_known="2.0.0", problems=[], maybe_installed="it is not known whether it is installed: two ways")
    recorded_fake.read_scenario["info"].clear()
    recorded_fake.respond("info", doc=document)

    async def scenario(app, pilot) -> None:
        """Read the view of ``gupkg-tui``."""
        await wait_for(pilot, lambda: has(app, "Installed: unknown"), "the package view")
        assert any(line.strip() == "status: maybe installed" for line in screen_text(app)) and has(app, "Note: it is not known whether it is installed")
        assert "alpha maybe installed" in screen_text(app)[-1]

    run_app(tmp_path, recorded_fake, scenario, program="tui")


def test_the_run_view_puts_the_run_state_before_the_scope_at_80x24(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """On the run view the status line starts with the title and state of the run, then the scope: a long root can never push ``Finished`` out of 80 columns (every other screen starts with the scope)."""
    update_run(recorded_fake, tmp_path, ("alpha",))
    seen: dict[str, object] = {}

    async def scenario(app, pilot) -> None:
        """Run an update and keep the browser's and the finished run view's status lines."""
        await open_browser(app, pilot)
        seen["browser"] = screen_text(app)[-1]
        # Update the package and wait for the finished run view.
        await pilot.press("u")
        await wait_for(pilot, lambda: has(app, "Update 1 package?"), "the confirmation")
        await pilot.press("y")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and app.screen.outcome is not None, "the run to finish")
        seen["run"] = screen_text(app)

    run_app(tmp_path, recorded_fake, scenario)

    print("\n".join(seen["run"]))
    run = seen["run"][-1]
    assert len(run) <= 80 and run.index("Finished") < run.index("user · ") and not run.strip().startswith("user · ")
    assert seen["browser"].strip().startswith("user · ")


def test_a_long_update_list_keeps_the_way_back_in_view_under_the_question(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """At 80x24 a confirmation of 40 packages shows the question and the note on how to go back; only the list scrolls."""
    from rich.text import Text

    lines = [Text("Look for new versions of 40 packages at their vendors, download them and switch to them."),
             *(Text(f"  package{number:<17} 1.0.0") for number in range(40)),
             Note("Old versions stay: `gupkg switch NAME VERSION` (s in the package view) goes back to one.")]

    async def scenario(app, pilot) -> None:
        """Open the dialog and read the screen."""
        await open_browser(app, pilot)
        app.push_screen(ConfirmScreen("Update 40 packages?", lines))
        await wait_for(pilot, lambda: has(app, "Update 40 packages?"), "the confirmation")
        assert has(app, "Old versions stay") and has(app, "package0 ") and not has(app, "package39")
        assert_frame(app, 80)

    run_app(tmp_path, recorded_fake, scenario)


# -- running ------------------------------------------------------------------------


def test_the_run_view_shows_the_phases_in_order_and_the_verdict_last(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """The labels Resolve then Fetch appear in that order under the package, and the last line of the log is the summary under ``Done``."""
    records = [
        {"event": "phase_start", "phase": "Resolve"}, {"event": "step", "text": "alpha  1.0.0  ->  2.0.0", "kind": "info"}, {"event": "phase_end", "phase": "Resolve", "status": "ok", "elapsed": 0.1},
        {"event": "phase_start", "phase": "Fetch"}, {"event": "phase_end", "phase": "Fetch", "status": "ok", "elapsed": 0.2},
    ]
    update_run(recorded_fake, tmp_path, ("alpha",), records=records)

    async def scenario(app, pilot) -> None:
        """Run an update and read the finished log."""
        await open_browser(app, pilot)
        # Update the package and wait for the finished run view.
        await pilot.press("u")
        await wait_for(pilot, lambda: has(app, "Update 1 package?"), "the confirmation")
        await pilot.press("y")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and app.screen.outcome is not None, "the run to finish")
        # Assert: the phases appear in order and the verdict is the last line.
        rows = content(app)
        assert "Resolve      alpha  1.0.0  ->  2.0.0" in rows and rows.index("alpha") < rows.index("Resolve      alpha  1.0.0  ->  2.0.0")
        assert rows[-3].startswith("━━ Done") and rows[-1] == "alpha  updated 1.0.0 → 2.0.0" and "Finished" in screen_text(app)[-1]

    run_app(tmp_path, recorded_fake, scenario)


def test_a_2000_line_events_file_keeps_the_view_on_the_tail_and_the_keys_alive(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """The log follows the tail through 2,000 lines; the view can be scrolled back; keys (help) still work while and after it is fed."""
    records = [{"event": "subprocess_line", "cmd": "git", "line": f"line {number}"} for number in range(2000)]
    update_run(recorded_fake, tmp_path, ("alpha",), records=records)

    async def scenario(app, pilot) -> None:
        """Feed the file, check the tail, scroll back, open help."""
        await open_browser(app, pilot)
        # Update the package and wait for the finished run view.
        await pilot.press("u")
        await wait_for(pilot, lambda: has(app, "Update 1 package?"), "the confirmation")
        await pilot.press("y")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and app.screen.outcome is not None, "the run to finish")
        # The log follows the tail, can be scrolled back, and help still answers.
        log = app.screen.query_one("RunLog")
        await wait_for(pilot, lambda: has(app, "alpha  updated 1.0.0 → 2.0.0") and log.scroll_y >= log.max_scroll_y - 1, "the view to reach the tail")
        await pilot.press("pageup")
        await wait_for(pilot, lambda: log.scroll_y < log.max_scroll_y - 1, "the view to scroll back")
        await pilot.press("question_mark")
        await wait_for(pilot, lambda: has(app, "Browser"), "help to answer while the log is long")
        await pilot.press("escape")

    run_app(tmp_path, recorded_fake, scenario)


def test_escape_during_a_run_asks_and_a_no_keeps_it_running(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """Escape never leaves a running view: it asks to cancel after the current package, and ``n`` lets the run go on to its end."""
    update_run(recorded_fake, tmp_path, ("alpha",), delay=1.0)

    async def scenario(app, pilot) -> None:
        """Press Escape while the double sleeps, answer no, wait for the end."""
        await open_browser(app, pilot)
        # Update the package and wait for the run view.
        await pilot.press("u")
        await wait_for(pilot, lambda: has(app, "Update 1 package?"), "the confirmation")
        await pilot.press("y")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen), "the run view")
        # Escape asks whether to cancel; answering no lets the run finish.
        await pilot.press("escape")
        await wait_for(pilot, lambda: has(app, "Cancel after the current package?"), "the question")
        await pilot.press("n")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and app.screen.outcome is not None, "the run to finish")
        assert app.screen.outcome.ok and not app.screen.outcome.cancelled

    run_app(tmp_path, recorded_fake, scenario)

    assert recorded_fake.stop_events() == []


def test_a_yes_to_the_cancel_question_asks_the_call_to_stop_after_the_current_package(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """The stop marker the run announced is created, the double sees it after package one, and the second package is reported skipped."""
    doc = result("update", [entry("alpha"), entry("beta", status="skipped", version=None, previous=None, code=5)])
    recorded_fake.respond("update", doc=doc, events={
        "dir": str(tmp_path / "home" / "opt" / ".gupkg" / "logs"), "stop_after": 0, "result": doc,
        "packages": [{"name": name, "path": str(tmp_path / "home" / "opt" / name), "records": []} for name in ("alpha", "beta")],
    })

    # The double stops after the first package once it sees the stop marker.
    async def scenario(app, pilot) -> None:
        """Cancel after the first package has ended."""
        await open_browser(app, pilot)
        # Update both packages and wait until the first has ended.
        await pilot.press("U")
        await wait_for(pilot, lambda: has(app, "Update 2 packages?") and has(app, "Old versions stay"), "the confirmation")
        await pilot.press("y")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and ended(app, "alpha"), "package one to end")
        # Escape, then confirm the cancellation.
        await pilot.press("escape")
        await wait_for(pilot, lambda: has(app, "Cancel after the current package?"), "the question")
        await pilot.press("y")
        await wait_for(pilot, lambda: app.screen.outcome is not None if isinstance(app.screen, RunScreen) else False, "the run to end")
        # Assert: the second package is reported skipped and the exit code is 5.
        text = "\n".join(screen_text(app))
        assert "beta   skipped (stopped)" in text and "Stopped after the current package at your request." in text
        assert app.screen.outcome.exit_code == 5

    run_app(tmp_path, recorded_fake, scenario)

    assert recorded_fake.stop_events()[0]["saw_stop"] is True


def test_dialogs_answer_only_to_explicit_keys(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """Enter does not confirm an uninstall; ``n`` and Escape decline; ``y`` runs it (with ``--yes`` for the CLI, which is called with ``--no-input``)."""
    doc = result("uninstall", [entry("alpha", "uninstall", status="uninstalled")])
    recorded_fake.respond("uninstall", doc=doc, events={"dir": str(tmp_path / "home" / "opt" / ".gupkg" / "logs"), "result": doc, "packages": [{"name": "alpha", "path": str(tmp_path / "home" / "opt" / "alpha"), "records": []}]})

    async def scenario(app, pilot) -> None:
        """Try the keys in turn."""
        await open_browser(app, pilot)
        # The uninstall question ignores Enter and closes on Escape.
        await pilot.press("x")
        await wait_for(pilot, lambda: has(app, "Uninstall alpha?"), "the question")
        await pilot.press("enter")
        await pilot.pause()
        assert has(app, "Uninstall alpha?")
        await pilot.press("escape")
        await wait_for(pilot, lambda: not has(app, "Uninstall alpha?"), "the question to close")
        assert not [call for call in recorded_fake.calls() if call["key"] == "uninstall"]
        # Asking again and answering y runs the uninstall.
        await pilot.press("x")
        await wait_for(pilot, lambda: has(app, "Uninstall alpha?"), "the question again")
        await pilot.press("y")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and app.screen.outcome is not None, "the run")

    run_app(tmp_path, recorded_fake, scenario)

    (call,) = [item for item in recorded_fake.calls() if item["key"] == "uninstall"]
    assert call["targets"] == ["alpha"] and "--yes" in call["options"] and "--no-input" in call["options"] and "--purge" not in call["options"]


def test_the_purge_question_shows_the_other_copies(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """``X`` in the package view looks for copies first and shows them in the question; ``n`` deletes nothing."""
    recorded_fake.respond("uninstall:plan", doc=purge_plan("alpha"))

    async def scenario(app, pilot) -> None:
        """Open the package and ask for a purge."""
        await wait_for(pilot, lambda: has(app, "Recipe"), "the package view")
        await pilot.press("X")
        await wait_for(pilot, lambda: has(app, "Delete alpha and ALL its data?"), "the question")
        assert has(app, "1.0 has a certified copy in games.") and has(app, "1.0: the same files are in games")
        await pilot.press("n")
        await wait_for(pilot, lambda: not has(app, "Delete alpha and ALL its data?"), "the question to close")

    run_app(tmp_path, recorded_fake, scenario, program="tui")

    assert [call["key"] for call in recorded_fake.calls()] == ["uninstall:plan"]


def test_a_remote_source_that_was_never_pulled_is_announced_in_the_hint_line_and_the_status_line(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """With a remote source that was never pulled, the key-hint line leads with `s PULL THE SOURCES` (and still fits 78 columns) and the status line says it."""
    recorded_fake.read_scenario["registry status"] = []  # the fixture's preset answer is replaced
    recorded_fake.respond("registry status", doc=registry_doc(None))
    seen: dict[str, str] = {}

    async def scenario(app, pilot) -> None:
        """Read the two frame lines once the browser has loaded."""
        await open_browser(app, pilot)
        await wait_for(pilot, lambda: "NOT PULLED YET" in app.registry and app.registry_unsynced and has(app, "2 packages"), "the registry state")
        rows = screen_text(app)
        seen["hint"], seen["status"], seen["full"] = rows[0], rows[-1], app.status_line()
        await pilot.press("a")
        await wait_for(pilot, lambda: "so its packages are not listed" in " ".join(" ".join(screen_text(app)).split()), "why nothing is listed")

    # Act: show the browser of a root whose remote source was never pulled.
    recorded_fake.respond("list --available", doc=list_doc([]))
    run_app(tmp_path, recorded_fake, scenario, toasts=True)

    # Assert: the hint line and the status line say that the source is not pulled.
    assert seen["hint"].strip().startswith("s PULL THE SOURCES") and "a avail" in seen["hint"] and len(seen["hint"].rstrip()) <= 78
    assert seen["status"].strip().startswith("user · C:\\…\\") and "source main: NOT PULLED YET, press s" in seen["status"]
    assert "2 packages" in seen["full"]


def test_the_s_key_pulls_the_sources_with_one_cli_call_and_no_package(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """In the manager, ``s`` runs ``gupkg source pull`` once with the machine options, names no package, and returns to the browser."""
    doc = result("source pull", [])
    recorded_fake.respond("source", doc=doc, events={"dir": str(tmp_path / "roots" / "user" / ".gupkg" / "logs"), "result": doc, "packages": []})

    async def scenario(app, pilot) -> None:
        """Press ``s`` in the browser, wait for the run to finish and leave the run view."""
        await open_browser(app, pilot)
        await pilot.press("s")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and app.screen.outcome is not None, "the run")
        await pilot.press("escape")
        await wait_for(pilot, lambda: has(app, "alpha") and not isinstance(app.screen, RunScreen), "the browser")

    # Act: press s in the manager.
    run_app(tmp_path, recorded_fake, scenario)

    (call,) = [item for item in recorded_fake.calls() if item["key"] == "source" and "pull" in item["argv"]]
    assert call["targets"] == [] and "--no-input" in call["options"] and "--json" in call["options"] and "--events-file" in call["options"]


def test_a_finished_pull_does_not_say_nothing_to_do(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """A pull returns no package results; the run view and its status line say it finished, never ``nothing to do`` for a call that ran."""
    doc = result("source pull", [])
    # The manager writes the events of a pull into the logs of the run's root (the user root of ``make_env``).
    recorded_fake.respond("source", doc=doc, events={"dir": str(tmp_path / "roots" / "user" / ".gupkg" / "logs"), "result": doc, "packages": []})
    recorded_fake.read_scenario["registry status"] = [{"doc": registry_doc(None)}, {"doc": registry_doc("1234567890")}]
    seen: dict[str, str] = {}

    async def scenario(app, pilot) -> None:
        """Press ``s`` and read the status line once the run has finished."""
        await open_browser(app, pilot)
        assert "NOT PULLED YET" in app.status_line()
        await pilot.press("s")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and app.screen.outcome is not None, "the run")
        await pilot.pause()
        seen["status"], seen["full"] = screen_text(app)[-1], app.screen.status_text()
        assert has(app, "Done") and not has(app, "nothing to do")

    # Act: pull the sources from the manager.
    run_app(tmp_path, recorded_fake, scenario)

    # Assert: the status line reports the finished run without claiming that nothing was done.
    assert "Finished" in seen["status"] and "nothing to do" not in seen["status"]
    # It also says that the source is pulled, before the log is left.
    assert "source main @ 1234567" in seen["full"] and "NOT PULLED YET" not in seen["full"]


@pytest.mark.parametrize("told", [pytest.param(True, id="with-a-reason"), pytest.param(False, id="without-one")])
def test_a_failed_pull_shows_its_reason_and_no_package(tmp_path: Path, recorded_fake: FakeGupkg, told: bool) -> None:
    """The summary names the source and why it could not be pulled; a call that gives no reason is still a failure that says so."""
    why = "source main could not be pulled, so its cache stays as it was: no network"
    doc = result("source pull", []) | {"ok": False, "exit_code": 3}
    recorded_fake.respond("source", doc=doc, exit=3, events={
        "dir": str(tmp_path / "roots" / "user" / ".gupkg" / "logs"), "result": doc, "packages": [], "warnings": [why] if told else []})
    seen: dict[str, object] = {}

    async def scenario(app, pilot) -> None:
        """Press ``s`` and keep what the finished run shows."""
        await open_browser(app, pilot)
        await pilot.press("s")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and app.screen.outcome is not None, "the run")
        await pilot.pause()
        seen["rows"], seen["outcome"] = screen_text(app), app.screen.outcome

    run_app(tmp_path, recorded_fake, scenario, size=(120, 24))

    shown = "\n".join(seen["rows"])
    assert "no target" not in shown and ("returned no result" in shown) is not told and "nothing to do" not in shown
    assert "Failed (exit code 3)" in seen["rows"][-1] and seen["outcome"].exit_code == 3
    closing = "\n".join(closing_text(seen["outcome"]))
    assert (why in shown and why in closing) if told else "returned no result" in closing


def test_every_operation_is_one_cli_call_with_the_machine_options(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """Look for updates (``update --check-only``, not asked), install or repair (asked) and verify (not asked) each arrive as one ``gupkg`` call for the package."""
    for command, status in (("update", "update-available"), ("install", "installed"), ("verify", "healthy")):
        doc = result(command, [entry("alpha", command, status=status)])
        recorded_fake.respond(command, doc=doc, events={"dir": str(tmp_path / "home" / "opt" / ".gupkg" / "logs"), "result": doc, "packages": [{"name": "alpha", "path": str(tmp_path / "home" / "opt" / "alpha"), "records": []}]})

    async def scenario(app, pilot) -> None:
        """Run the three operations from the browser, leaving each run view."""
        await open_browser(app, pilot)
        # Run the three operations in turn, answering the question where there is one.
        for keys, expected in (("c", None), ("i", "Install or repair alpha?"), ("v", None)):
            await pilot.press(keys)
            if expected:
                await wait_for(pilot, lambda: has(app, expected), "the question")
                await pilot.press("y")
            await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and app.screen.outcome is not None, "the run")
            await pilot.press("escape")
            await wait_for(pilot, lambda: has(app, "alpha") and not isinstance(app.screen, RunScreen), "the browser")

    run_app(tmp_path, recorded_fake, scenario)

    # Assert: one call per operation, in order, each for the one package.
    operations = recorded_fake.calls()
    assert [call["key"] for call in operations] == ["update", "install", "verify"] and "--check-only" in operations[0]["options"]
    assert all(call["targets"] == ["alpha"] for call in operations)


def test_the_package_program_runs_each_key_as_one_cli_call(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """From ``gupkg-tui`` each key starts one ``gupkg`` call for the package (with ``--yes`` for the confirmations already given) and Escape comes back to the same view."""
    root = tmp_path / "home" / "opt" / ".gupkg" / "logs"
    package = {"name": "alpha", "path": str(tmp_path / "home" / "opt" / "alpha"), "records": []}
    look = result("update", [entry("alpha", status="update-available")])
    recorded_fake.respond("update", doc=look, events={"dir": str(root), "result": look, "packages": [package]})
    for command, status in (("install", "installed"), ("uninstall", "uninstalled"), ("verify", "healthy")):
        doc = result(command, [entry("alpha", command, status=status)])
        recorded_fake.respond(command, doc=doc, events={"dir": str(root), "result": doc, "packages": [package]})
    update_run(recorded_fake, tmp_path, ("alpha",))

    async def scenario(app, pilot) -> None:
        """Press each operation key, answer the dialog where there is one, and come back."""
        await wait_for(pilot, lambda: has(app, "Installed:"), "the package view")
        # Press each operation key, answer the question where there is one, and come back.
        for key, question in (("c", None), ("r", "Install or repair alpha?"), ("x", "Uninstall alpha?"), ("v", None), ("u", "Update 1 package?")):
            await pilot.press(key)
            if question:
                await wait_for(pilot, lambda: has(app, question), f"the question for {key}")
                await pilot.press("y")
            await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and app.screen.outcome is not None, f"the run of {key}")
            assert app.screen.outcome.ok, (key, app.screen.outcome.entries, app.screen.outcome.problems)
            await pilot.press("escape")
            await wait_for(pilot, lambda: has(app, "Versions in the package folder") and not isinstance(app.screen, RunScreen), "the package view")

    run_app(tmp_path, recorded_fake, scenario, program="tui")

    # Assert: one call per operation, each for the package.
    operations = recorded_fake.calls()
    assert [call["key"] for call in operations] == ["update", "install", "uninstall", "verify", "update"]
    assert all(call["targets"] == ["alpha"] and "--no-input" in call["options"] for call in operations)
    assert "--check-only" in operations[0]["options"] and "--check-only" not in operations[-1]["options"]
    # Verifying changes nothing and needs no answer; every other call carries the answer already given (a look is never asked).
    assert [call["key"] for call in operations if "--yes" not in call["options"]] == ["verify"]


def test_cli_error_text_with_markup_is_shown_literally_everywhere(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """A ``[red]x`` inside what the CLI says (an api value, an error message, a log lookup failure) reaches the status line, the package view, the run log and the toast as typed."""
    recorded_fake.read_scenario["info"].clear()
    recorded_fake.respond("info", doc={"api": "[red]x", "command": "info", "ok": True, "exit_code": 0})
    failing = result("update", [entry("alpha", ok=False, status="failed", code=3, error={"code": "x", "message": "[red]boom[/red] [bold]x"})])
    recorded_fake.respond("update", doc=failing, events={"dir": str(tmp_path / "home" / "opt" / ".gupkg" / "logs"), "result": failing, "packages": [{"name": "alpha", "path": str(tmp_path / "home" / "opt" / "alpha"), "records": [{"event": "error", "text": "[red]x"}]}]})

    async def scenario(app, pilot) -> None:
        """Look at the toast of a failed log lookup, then the failed run's log."""
        await open_browser(app, pilot)
        # The toast of a failed log lookup shows the text literally.
        await pilot.press("l")
        await wait_for(pilot, lambda: has(app, "[red]x"), "the toast with the literal text")
        # The failed run's log shows the text literally too.
        await pilot.press("u")
        await wait_for(pilot, lambda: has(app, "Update 1 package?"), "the confirmation")
        await pilot.press("y")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and app.screen.outcome is not None, "the run to finish")
        assert has(app, "Error: [red]x") and has(app, "[red]boom[/red] [bold]x")

    run_app(tmp_path, recorded_fake, scenario, toasts=True)


# -- Ctrl-C ---------------------------------------------------------------------------


def slow_update(fake: FakeGupkg, tmp_path: Path, delay: float = 1.5) -> None:
    """Schedule a one-package update whose call takes *delay* seconds to start answering (a call that is in flight for a while)."""
    update_run(fake, tmp_path, ("alpha",), delay=delay)


def test_ctrl_c_on_a_running_run_asks_the_cancel_question_and_never_quits(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """Ctrl-C while a call runs opens "Cancel after the current package?"; a second Ctrl-C with that dialog open is ignored; ``n`` lets the run finish."""
    slow_update(recorded_fake, tmp_path)

    async def scenario(app, pilot) -> None:
        """Press Ctrl-C twice during the call, then answer no."""
        await open_browser(app, pilot)
        # Update the package and wait for the call to start.
        await pilot.press("u")
        await wait_for(pilot, lambda: has(app, "Update 1 package?"), "the confirmation")
        await pilot.press("y")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and app.screen.session is not None and app.screen.session.running, "the call to be in flight")
        # Ctrl-C asks the cancel question; a second Ctrl-C does not close it.
        await pilot.press("ctrl+c")
        await wait_for(pilot, lambda: has(app, "Cancel after the current package?"), "the cancel question")
        await pilot.press("ctrl+c")
        await pilot.pause()
        assert has(app, "Cancel after the current package?") and app.return_code is None
        # Answering no lets the run finish.
        await pilot.press("n")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and app.screen.outcome is not None, "the run to finish")
        assert app.screen.outcome.ok and app.return_code is None

    run_app(tmp_path, recorded_fake, scenario)


def test_ctrl_c_over_a_question_asked_during_a_run_is_ignored(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """The checksum question comes after the first call of an update, inside the running batch: Ctrl-C does not quit, the answer does, and no leaves it skipped."""
    skipped_alpha(recorded_fake, tmp_path)

    async def scenario(app, pilot) -> None:
        """Reach the follow-up question, press Ctrl-C, answer no."""
        await open_browser(app, pilot)
        # Confirm the update; the question appears inside the running batch.
        await pilot.press("u")
        await wait_for(pilot, lambda: has(app, "Update 1 package?"), "the confirmation")
        await pilot.press("y")
        await wait_for(pilot, lambda: has(app, "Install it once unverified?"), "the follow-up question")
        # Ctrl-C over the question does nothing; answering no ends the run with the package refused.
        await pilot.press("ctrl+c")
        await pilot.pause()
        assert has(app, "Install it once unverified?") and app.return_code is None
        await pilot.press("n")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and app.screen.outcome is not None, "the run to finish")
        assert "refused (no download checksum)" in screen_text(app)[-1]

    run_app(tmp_path, recorded_fake, scenario, settings=ASK)

    assert len(recorded_fake.calls()) == 1


@pytest.mark.parametrize("where", [pytest.param("update-confirmation", id="update-confirmation"), pytest.param("browser", id="browser")])
def test_ctrl_c_quits_when_nothing_is_running(tmp_path: Path, recorded_fake: FakeGupkg, where: str) -> None:
    """On the browser, and on an update that was not confirmed yet (no call has started), Ctrl-C quits with exit code 1."""
    update_run(recorded_fake, tmp_path, ("alpha",))

    async def scenario(app, pilot) -> None:
        """Go to the place and press Ctrl-C."""
        await open_browser(app, pilot)
        if where == "update-confirmation":
            await pilot.press("u")
            await wait_for(pilot, lambda: has(app, "Update 1 package?"), "the confirmation")
        await pilot.press("ctrl+c")
        await wait_for(pilot, lambda: app.return_code == 1, "the program to quit")

    # Act: go to the place and press Ctrl-C.
    run_app(tmp_path, recorded_fake, scenario)

    assert not [call for call in recorded_fake.calls() if call["key"] == "update"]


# -- responsiveness and colour -----------------------------------------------------------


def test_a_100000_record_run_keeps_the_keys_responsive_and_the_log_bounded(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """While 100,000 events are ingested a key press is handled within 0.5 s (the log never re-renders what it has, and keeps at most its cap of lines)."""
    records = [{"event": "subprocess_line", "cmd": "git", "line": f"line {number}"} for number in range(100_000)]
    update_run(recorded_fake, tmp_path, ("alpha",), records=records)
    latencies: list[float] = []

    async def scenario(app, pilot) -> None:
        """Start the run and press the help key while the follower is still reading, timing the answer."""
        await open_browser(app, pilot)
        await pilot.press("u")
        await wait_for(pilot, lambda: has(app, "Update 1 package?"), "the confirmation")
        await pilot.press("y")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and has(app, "line "), "ingestion to begin", timeout=60)
        # Three presses while the file is being read; the best one is judged, so one scheduling hiccup of a busy machine cannot fail the test (a blocked loop slows all three).
        for _ in range(3):
            started = time.monotonic()
            await pilot.press("question_mark")
            await wait_for(pilot, lambda: has(app, "Browser"), "help to open during ingestion")
            latencies.append(time.monotonic() - started)
            await pilot.press("escape")
            await wait_for(pilot, lambda: not has(app, "Browser"), "help to close")
        # Wait for the run to finish; the log stays bounded.
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and app.screen.outcome is not None, "the run to finish", timeout=60)
        log = app.screen.query_one("RunLog")
        assert len(log.lines) <= MAX_LOG_LINES and has(app, "alpha  updated 1.0.0 → 2.0.0")

    run_app(tmp_path, recorded_fake, scenario)

    assert len(latencies) == 3 and min(latencies) < 0.5, f"key presses took {latencies} seconds during ingestion"


def test_ingesting_100000_records_takes_bounded_time(tmp_path: Path) -> None:
    """Reading and rendering 100,000 records (follower, parser, renderer) stays under 5 s: detail lines past the cap are counted, not drawn."""
    path = tmp_path / "events.jsonl"
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        for number in range(100_000):
            handle.write(json.dumps({"event": "subprocess_line", "cmd": "git", "line": f"line {number}"}) + "\n")
    # Feed everything through the follower and the renderer, polling until the file is consumed.
    stream, renderer = EventStream(path), EventRenderer()
    started = time.monotonic()
    shown = 0
    while True:
        batch = stream.poll()
        if not batch:
            break
        shown += len(renderer.feed(batch))

    assert time.monotonic() - started < 5.0
    assert shown <= 10_000 and renderer.detail_omitted >= 90_000


def test_with_colour_off_nothing_is_carried_by_colour_alone(tmp_path: Path, recorded_fake: FakeGupkg) -> None:
    """With ``[ui] color = "never"`` (the program's own setting) at 80x24 the run view shows failures, warnings and errors in words and marks, and its lines carry no colour."""
    records = [
        {"event": "phase_start", "phase": "Verify"}, {"event": "warning", "text": "slow mirror"}, {"event": "error", "text": "checksum differs", "hint": "retry later"},
        {"event": "phase_end", "phase": "Verify", "status": "failed", "elapsed": 0.5},
    ]
    update_run(recorded_fake, tmp_path, ("alpha",), records=records)
    # The CLI double answers the update with a failed document.
    recorded_fake.scenario["update"][0]["doc"] = result("update", [entry("alpha", ok=False, status="failed", code=3, error={"code": "x", "message": "checksum differs"})])
    recorded_fake.scenario["update"][0]["events"]["result"] = recorded_fake.scenario["update"][0]["doc"]
    recorded_fake.respond("update", **recorded_fake.scenario["update"].pop(0))
    coloured: list[bool] = []

    async def scenario(app, pilot) -> None:
        """Run the failing update and read the screen and the log's own styles."""
        await open_browser(app, pilot)
        # Run the failing update and wait for the finished run view.
        await pilot.press("u")
        await wait_for(pilot, lambda: has(app, "Update 1 package?"), "the confirmation")
        await pilot.press("y")
        await wait_for(pilot, lambda: isinstance(app.screen, RunScreen) and app.screen.outcome is not None, "the run to finish")
        # The failure is carried by words, not by colour alone.
        text = "\n".join(screen_text(app))
        for word in ("Verify    ✗  failed", "Warning: slow mirror", "Error: checksum differs", "✗  alpha failed", "Failed (exit code 3)", "alpha  checksum differs"):
            assert word in text, word
        assert "alpha updated" not in text
        coloured.append(app.env.settings.colour)

    run_app(tmp_path, recorded_fake, scenario, settings='[ui]\ncolor = "never"')

    assert coloured == [False]


def test_the_renderer_without_colour_keeps_only_emphasis(tmp_path: Path) -> None:
    """Every kind of line, rendered without colour, has no colour word in its style and still says what happened."""
    records = [
        {"event": "run_start", "command": "update", "mode": "user", "elevated": False}, {"event": "package_start", "view": {"name": "p"}},
        {"event": "phase_start", "phase": "Fetch"}, {"event": "phase_end", "phase": "Fetch", "status": "failed", "elapsed": 1.0},
        {"event": "step", "text": "x", "kind": "add"}, {"event": "warning", "text": "w"}, {"event": "error", "text": "e", "hint": "h"},
        {"event": "package_end", "result": {"name": "p", "ok": False, "status": "failed"}},
    ]
    lines = EventRenderer(colour=False).feed(records) + verdict_lines(3, ["Failed (1):", "  p  e"], colour=False)

    assert all(not ({"red", "green", "cyan", "yellow", "magenta", "blue"} & set(str(line.style).split())) for line in lines)
    assert any(line.plain == "  Fetch     ✗  failed" for line in lines) and any(line.plain == "  Warning: w" for line in lines)
    assert any(line.plain == "  Error: e" for line in lines) and any(line.plain == "  ✗  p failed" for line in lines)
    assert any(line.plain.startswith("━━ Failed (exit code 3)") for line in lines)


@pytest.mark.parametrize("program", ["manager", "tui"])
def test_the_root_of_the_run_is_on_the_status_line_and_in_the_title_at_80x24(tmp_path: Path, recorded_fake: FakeGupkg, program: str) -> None:
    """``--root DIR`` is the root of the run: both programs start on it and their status line (after ``user ·``) and window title show it."""
    root = tmp_path / "chosen-root"
    root.mkdir()
    seen: dict[str, object] = {}

    async def scenario(app, pilot) -> None:
        """Wait for the screen and keep its rows and the title."""
        await wait_for(pilot, lambda: has(app, "alpha"), "the first screen")
        seen["rows"], seen["title"] = screen_text(app), app.sub_title

    # Act: start the program on the chosen root.
    run_app(tmp_path, recorded_fake, scenario, program=program, root=root)

    status = seen["rows"][-1].strip()
    assert seen["title"] == f"user · {root}" and status.startswith("user · ") and "chosen-root" in status and len(seen["rows"][-1]) <= 80
    print("\n".join(seen["rows"]))
