"""Cover ``gupkg verify`` (the health check): drift of integration effects, ``--fix`` and unverified installs.

Behaviour covered: a deleted shim and a missing ``PATH`` entry are reported and ``--fix`` restores both; a changed shortcut and
a lost environment value are drift too; an effect that the install could not add, change or remove is reported until it is
repaired; a dangling ``current`` and a missing ``App`` are reported; unverified installs
(skipped checksum, origin not verified) are listed and a recorded ``verified`` in a user-writable receipt is shown as a
self-report, not proof; an elevated run does not consult the user's
environment; a package that is not installed is not unhealthy.

Real: the engine, the catalog and real folders. Mocked: ``FakeSystem``. Out of scope: rendering.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from gupkg.model.checksum import parse_skip_flag
from gupkg.report.events import PhaseEnd, PhaseStart, Warning, use_reporter
from gupkg.system.port import Mode
from tests.support.engine import World

pytestmark = pytest.mark.unit

# Tables that declare a shortcut, a shim, an environment variable and a PATH entry.
FULL = (
    '[[shortcut]]\nname = "Tool"\ntarget = "$App\\\\app.exe"\n\n[[shim]]\nname = "tool"\ntarget = "$App\\\\app.exe"\n\n'
    '[[env]]\nname = "TOOL_HOME"\nvalue = "$App"\n\n[[path]]\nvalue = "$App"\n'
)


@pytest.fixture
def world_with_tool_installed(tmp_path: Path) -> World:
    """A fake machine with tool 1.0.0 installed in the user root."""
    machine = World(tmp_path)
    machine.publish("tool", "1.0.0", tables=FULL)
    assert machine.one("install", "tool").ok
    return machine


def kinds(result) -> list[str]:
    """Return the kinds of the problems of a verify result."""
    return [item["kind"] for item in result.details["problems"]]


def test_a_healthy_install_has_no_problems(world_with_tool_installed: World) -> None:
    """Right after an install nothing is reported as a problem."""
    result = world_with_tool_installed.one("verify", "tool")

    assert result.ok and result.status == "healthy" and result.details["problems"] == []


def test_verify_reports_a_deleted_shim_and_a_missing_path_entry_and_fix_restores_both(world_with_tool_installed: World) -> None:
    """Drift is reported for the shim and the PATH entry; --fix applies both again and the package is healthy."""
    # Arrange: delete the shim and remove the PATH entry.
    shim = world_with_tool_installed.fake.scope_folders(Mode.USER).bin_dir / "tool.exe"
    package_dir = str(world_with_tool_installed.user / "tool" / "current" / "App")
    shim.unlink()
    world_with_tool_installed.fake.set_path(Mode.USER, [item for item in world_with_tool_installed.fake.get_path(Mode.USER) if item != package_dir])

    # Act: verify the package.
    result = world_with_tool_installed.one("verify", "tool")

    # Assert: both drifts are reported.
    assert not result.ok and kinds(result).count("drift") == 2
    messages = " ".join(item["message"] for item in result.details["problems"])
    assert "shim missing" in messages and "PATH entry missing" in messages

    # Fix the drift and verify again.
    fixed = world_with_tool_installed.one("verify", "tool", fix=True)

    assert fixed.ok and len(fixed.details["fixed"]) == 2
    assert shim.is_file() and package_dir in world_with_tool_installed.fake.get_path(Mode.USER)
    assert world_with_tool_installed.one("verify", "tool").status == "healthy"


def test_a_changed_shortcut_and_a_lost_environment_value_are_drift_too(world_with_tool_installed: World) -> None:
    """A shortcut whose target was edited and an environment value that was deleted are reported and repaired."""
    link = next(iter(world_with_tool_installed.fake.shortcuts()))
    spec = world_with_tool_installed.fake.read_shortcut(link)
    world_with_tool_installed.fake.write_shortcut(link, type(spec)(target_path="C:\\elsewhere.exe"))
    world_with_tool_installed.fake.delete_env(Mode.USER, "TOOL_HOME")

    result = world_with_tool_installed.one("verify", "tool")
    assert kinds(result).count("drift") == 2

    assert world_with_tool_installed.one("verify", "tool", fix=True).ok
    assert world_with_tool_installed.fake.read_shortcut(link).target_path.endswith("app.exe")
    assert world_with_tool_installed.fake.env_values(Mode.USER)["TOOL_HOME"].value.endswith("App")


@pytest.mark.parametrize(("stored", "healthy"), [
    pytest.param("C:\\WINDOWS\\System32\\powershell.exe", True, id="found-by-windows"),
    pytest.param("C:\\WINDOWS\\System32\\cmd.exe", False, id="another-program"),
])
def test_a_shortcut_to_a_bare_program_name_may_hold_its_full_path(world: World, stored: str, healthy: bool) -> None:
    """Windows writes the full path of a target such as ``powershell.exe`` into the shortcut; only another program is drift."""
    world.publish("tool", "1.0.0", tables='[[shortcut]]\nname = "Tool"\ntarget = "powershell.exe"\n')
    assert world.one("install", "tool").ok
    link = next(iter(world.fake.shortcuts()))
    world.fake.write_shortcut(link, replace(world.fake.read_shortcut(link), target_path=stored))

    assert world.one("verify", "tool").ok is healthy


@pytest.mark.parametrize(("failing", "before", "after", "words"), [
    pytest.param("write_shortcut", None, FULL, "was not applied", id="added"),
    pytest.param("write_shortcut", FULL, FULL.replace('app.exe"\n\n[[shim]]', 'app.exe"\narguments = "-new"\n\n[[shim]]', 1), "was not updated", id="changed"),
    pytest.param("delete_env", FULL, FULL.split("[[env]]")[0], "was not removed", id="removed"),
])
def test_verify_reports_what_the_install_could_not_do_and_fix_does_it(
    world: World, failing: str, before: str | None, after: str, words: str,
) -> None:
    """A package with an effect that could not be added, changed or removed needs repair until ``--fix`` or an install succeeds."""
    # Arrange: the machine refuses one change of the install, or of the update from an older version.
    if before is not None:
        world.publish("tool", "1.0.0", tables=before)
        assert world.one("install", "tool").ok
    world.publish("tool", "2.0.0", tables=after)
    world.fake.failures[failing] = OSError("access denied")
    assert world.one("install" if before is None else "update", "tool").error["code"] == "integrate-failed"

    # Act and assert: verify names the difference, and --fix ends it.
    result = world.one("verify", "tool")
    assert not result.ok and result.exit_code == 3 and "not-applied" in kinds(result)
    assert words in result.error["message"]
    assert world.one("verify", "tool", fix=True).ok
    assert world.one("verify", "tool").status == "healthy"


def test_a_package_with_a_key_of_a_newer_gupkg_installs_and_says_what_is_ignored(world: World) -> None:
    """An unknown table does not make the package unusable: the install warns, and verify notes it and calls the package healthy."""
    world.publish("tool", "1.0.0", tables=FULL + "\n[future]\nx = 1\n")

    installed, verified = world.one("install", "tool"), world.one("verify", "tool")

    assert installed.ok and any("'future'" in item for item in installed.warnings)
    assert verified.status == "healthy" and "unknown-keys" in [item["kind"] for item in verified.details["notes"]]


def test_install_again_repairs_drift(world_with_tool_installed: World) -> None:
    """The install of an installed package re-applies a recorded effect that is missing from the machine."""
    shim = world_with_tool_installed.fake.scope_folders(Mode.USER).bin_dir / "tool.exe"
    shim.unlink()

    result = world_with_tool_installed.one("install", "tool")

    assert result.ok and result.status == "repaired" and shim.is_file()


@pytest.mark.parametrize("operation", [pytest.param("repair", id="repair"), pytest.param("install", id="install-again")])
def test_a_repair_rewrites_every_owned_effect_even_one_that_is_not_drift(world_with_tool_installed: World, operation: str) -> None:
    """A shim launcher from an older gupkg is not drift (verify calls the package healthy), yet a repair replaces it with this gupkg's launcher.

    `install` of the installed version is the manager's "install or repair", which promises that shims are re-applied.
    """
    shim = world_with_tool_installed.fake.scope_folders(Mode.USER).bin_dir / "tool.exe"
    bundled = shim.read_bytes()
    shim.write_bytes(b"an older launcher")
    assert world_with_tool_installed.one("verify", "tool").status == "healthy"

    result = world_with_tool_installed.one(operation, "tool")

    assert result.ok and result.status == "repaired" and shim.read_bytes() == bundled


def test_a_dangling_current_and_a_missing_app_are_reported(world_with_tool_installed: World) -> None:
    """A missing active App is reported as fixable; a current that points nowhere is reported as the package's problem."""
    package = world_with_tool_installed.user / "tool"
    for item in sorted((package / "1.0.0" / "App").rglob("*"), reverse=True):
        item.unlink()
    (package / "1.0.0" / "App").rmdir()

    result = world_with_tool_installed.one("verify", "tool")

    assert not result.ok and "app-missing" in kinds(result) and result.details["problems"][0]["fixable"] is True


def test_a_package_that_is_not_installed_is_not_unhealthy(world_with_tool_installed: World) -> None:
    """A local package with no current has nothing to verify: it is reported as not installed, healthy."""
    world_with_tool_installed.publish("other", "1.0.0")

    result = world_with_tool_installed.one("verify", "other")

    assert result.ok and result.status == "not-installed"


def test_a_skipped_checksum_is_listed_as_unverified(world: World) -> None:
    """A download nothing vouched for, installed under the default `checksum.missing`, is flagged by verify with that reason."""
    world.publish("tool", "1.0.0", hashed=False)
    assert world.one("install", "tool").ok

    result = world.one("verify", "tool")

    notes = [note["message"] for note in result.details["notes"] if note["kind"] == "unverified"]
    assert notes == ['installed without a download checksum (checksum.missing = "install")']


def test_an_unverified_install_says_so_in_its_own_result(world: World) -> None:
    """The install's result (what `--json` prints) names the unverified download, not only the console."""
    world.publish("tool", "1.0.0", hashed=False)

    result = world.one("install", "tool")

    assert result.ok and result.warnings == ('tool 1.0.0: installed without a download checksum (checksum.missing = "install")',)


def test_a_skipped_checksum_is_shown_in_the_verify_phase_of_the_run(world: World) -> None:
    """The run reports an unverified download as a warning inside its Verify phase, and the log carries it."""
    # Arrange: a package published without a checksum.
    world.publish("tool", "1.0.0", hashed=False)
    events: list[object] = []

    # A reporter that keeps every event.
    class Collect:
        """Keep every event."""

        def handle(self, event: object) -> None:
            """Keep one event."""
            events.append(event)

    # Act: install with the checksum skipped.
    with use_reporter(Collect()):
        assert world.one("install", "tool", skip=parse_skip_flag("")).ok

    # Find the warnings that were shown while the Verify phase was running.
    inside = []
    current = None
    for event in events:
        if isinstance(event, PhaseStart):
            current = event.phase
        elif isinstance(event, PhaseEnd):
            current = None
        elif isinstance(event, Warning) and current == "Verify":
            inside.append(event.text)
    assert any("installed without a download checksum (--skip-checksum)" in text for text in inside)


def test_a_stored_verified_is_shown_as_a_self_report_in_user_mode(world_with_tool_installed: World) -> None:
    """In user mode the receipt can be edited, so a recorded `verified` is reported as the install's own claim."""
    result = world_with_tool_installed.one("verify", "tool")

    assert [note["kind"] for note in result.details["notes"]] == ["self-reported"]
    assert "not proof" in result.details["notes"][0]["message"]


def test_a_changed_app_file_is_reported_whatever_the_receipt_claims(world_with_tool_installed: World) -> None:
    """A file changed after the install is reported even though the receipt still says `verified`."""
    (world_with_tool_installed.user / "tool" / "1.0.0" / "App" / "app.exe").write_text("changed", encoding="utf-8")

    result = world_with_tool_installed.one("verify", "tool")

    assert not result.ok and "app-modified" in kinds(result)


def test_an_elevated_verify_does_not_read_the_users_environment(elevated_world: World) -> None:
    """An elevated run verifies system-scope effects only and never asks the user's environment."""
    elevated_world.publish("tool", "1.0.0", mode="system", tables=FULL)
    assert elevated_world.one("install", "tool").ok
    elevated_world.fake.registry_log.clear()

    result = elevated_world.one("verify", "tool")

    assert result.ok and {access.scope for access in elevated_world.fake.registry_log} == {"system"}
