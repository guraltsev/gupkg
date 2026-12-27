"""Cover the lifecycle of one package end to end on a ``FakeSystem``: install, repair, update, switch, uninstall, cleanup.

Behaviour covered: the resulting machine state of every operation (``current``, ``App``, shortcuts, shims, environment values,
``PATH``, receipt, install record), that install never runs a tracker while update asks the vendor (``--download-only``
prepares without switching; a package without a tracker updates to its newer local versions; a tracker that fails falls back
to the registry's newer pin), that nothing runs ``cleanup`` unless asked, that a
version which drops a shortcut and a shim removes both on update, that a failed population leaves the previous version
active and the machine unchanged, and that only the URLs written in ``pkg.toml`` are fetched.

Real: the engine, the catalog, the planner, the executor, real folders and junctions below a temporary directory, real zip
archives and the real HTTP client policy. Mocked: ``FakeSystem`` (registry, Start Menu, ``PATH``, URL fixtures).
Out of scope: the command line, the managers, real Windows.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path

import pytest

from gupkg.catalog.record import read_install_record
from gupkg.engine import lifecycle
from gupkg.engine.filelog import read_log
from gupkg.engine.receipts import read_receipt
from gupkg.model.plan import INSTALL_PHASES, Request
from gupkg.report.documents import read_plan, read_results
from gupkg.report.events import Error, PackageEnd, PhaseEnd, use_reporter
from gupkg.report.results import plan_document, result_document
from gupkg.system.port import Mode
from tests.support.engine import BASE_URL, World

pytestmark = pytest.mark.unit

# Tables that declare a shortcut, an environment variable, a PATH entry and a shim.
FULL = """
[[shortcut]]
name = "Tool"
target = "$App\\\\app.exe"

[[shim]]
name = "tool"
target = "$App\\\\app.exe"

[[env]]
name = "TOOL_HOME"
value = "$App"

[[path]]
value = "$App"
"""

# Table that declares an environment variable pointing at ``App``.
ENV_ONLY = """
[[env]]
name = "TOOL_HOME"
value = "$App"
"""


def bin_dir(world: World) -> Path:
    """Return the fake machine's user ``bin`` folder."""
    return world.fake.scope_folders(Mode.USER).bin_dir


def shims(world: World) -> list[str]:
    """Return the command shims in the user ``bin`` folder (the runtime companion files are not shims)."""
    folder = bin_dir(world)
    return sorted(item.name for item in folder.glob("*")) if folder.is_dir() and any(folder.glob("*.exe")) else []


def launchers(world: World) -> list[str]:
    """Return the names of the launcher ``.exe`` files in the user ``bin`` folder."""
    folder = bin_dir(world)
    return sorted(item.name for item in folder.glob("*.exe"))


def current_version(package: Path) -> str:
    """Return the version that ``<package>/current`` points at."""
    return Path(os.path.realpath(package / "current")).name


def user_path(world: World) -> list[str]:
    """Return the user ``PATH`` entries of the fake machine."""
    return [item for item in world.fake.env_values(Mode.USER).get("Path").value.split(";") if item]


def test_install_creates_the_whole_machine_state(world: World) -> None:
    """Installing a package populates its App, links `current`, applies every effect once and writes the receipt and the record."""
    world.publish("tool", "1.0.0", tables=FULL)

    result = world.one("install", "tool")

    package = world.user / "tool"
    assert result.ok and result.status == "installed" and (result.version, result.mode) == ("1.0.0", "user")
    assert current_version(package) == "1.0.0" and (package / "current" / "App" / "app.exe").is_file()
    assert [path.stem for path in world.fake.shortcuts()] == ["Tool"]
    assert launchers(world) == ["tool.exe"] and (bin_dir(world) / "tool.config.toml").is_file()
    assert world.fake.env_values(Mode.USER)["TOOL_HOME"].value == str(package / "current" / "App")
    assert str(bin_dir(world)) in user_path(world) and str(package / "current" / "App") in user_path(world)
    assert world.fake.broadcasts == 1

    # The receipt and the install record are written last and say what happened.
    record = read_install_record(package).record
    assert record.mode == "user" and sorted(effect.kind for effect in record.effects) == ["env", "path", "path", "shim", "shortcut"]
    receipt = read_receipt(package, "1.0.0").data
    assert receipt["checksum"]["decision"] == "verified" and "run" not in receipt and receipt["built"]["gupkg"]
    log = read_log(package / "1.0.0")
    assert {name: item.sha256 for name, item in log.items()} == {"app.exe": hashlib.sha256(b"tool 1.0.0\n").hexdigest()}


def test_install_again_is_a_repair_that_downloads_nothing(world: World) -> None:
    """A second install of an installed package writes every effect it owns again (the environment too), fetches nothing and is reported as a repair."""
    world.publish("tool", "1.0.0", tables=FULL)
    world.one("install", "tool")
    world.fake.fetch_log.clear()
    broadcasts = world.fake.broadcasts

    result = world.one("install", "tool")

    assert result.ok and result.status == "repaired" and world.fake.fetch_log == []
    assert world.fake.broadcasts == broadcasts + 1 and current_version(world.user / "tool") == "1.0.0"
    assert launchers(world) == ["tool.exe"]


def test_a_download_only_update_asks_the_vendor_and_activates_nothing(world: World) -> None:
    """update --download-only writes, downloads and verifies the vendor's newer version; current and integration stay unchanged.

    The plain update that follows switches to that prepared version without downloading it again.
    """
    # Arrange: an installed package with a tracker, and a snapshot of the machine.
    world.publish("tool", "1.0.0", tables=FULL)
    world.tracker("tool", tables=FULL)
    world.one("install", "tool")
    shortcuts, env, path = dict(world.fake.shortcuts()), dict(world.fake.env_values(Mode.USER)), user_path(world)
    world.announce("tool", "1.1.0")

    # Act: prepare the vendor's version only.
    result = world.one("update", "tool", download_only=True)

    # Assert: the new version is prepared, nothing is activated and the machine is unchanged.
    package = world.user / "tool"
    assert result.ok and result.status == "prepared" and result.version == "1.1.0"
    assert (package / "1.1.0" / "pkg.toml").is_file() and (package / "1.1.0" / "App" / "app.exe").is_file()
    assert current_version(package) == "1.0.0"
    assert (dict(world.fake.shortcuts()), dict(world.fake.env_values(Mode.USER)), user_path(world)) == (shortcuts, env, path)
    assert read_receipt(package, "1.1.0").data["checksum"]["decision"] == "verified"

    # Act again: a plain update switches to the prepared version and downloads nothing.
    world.fake.fetch_log.clear()
    updated = world.one("update", "tool")

    assert updated.ok and updated.status == "updated" and (updated.version, updated.previous) == ("1.1.0", "1.0.0")
    assert f"{BASE_URL}/tool-1.1.0.zip" not in world.fake.fetch_log and current_version(package) == "1.1.0"


def test_update_asks_the_vendor_downloads_verifies_and_switches_in_one_call(world: World) -> None:
    """A plain update finds the vendor's newer version, downloads it once, verifies it and activates it with its effects."""
    # Arrange: an installed package with a tracker and a newer version at the vendor.
    world.publish("tool", "1.0.0", tables=FULL)
    world.tracker("tool", tables=FULL)
    world.one("install", "tool")
    world.announce("tool", "1.1.0")
    world.fake.fetch_log.clear()

    # Act: update the package.
    updated = world.one("update", "tool")

    # Assert: the vendor's version was downloaded once, verified and activated.
    package = world.user / "tool"
    assert updated.ok and updated.status == "updated" and (updated.version, updated.previous) == ("1.1.0", "1.0.0")
    assert current_version(package) == "1.1.0" and (package / "1.0.0" / "App").is_dir()
    assert world.fake.fetch_log.count(f"{BASE_URL}/tool-1.1.0.zip") == 1
    assert read_receipt(package, "1.1.0").data["checksum"]["decision"] == "verified"
    assert world.fake.env_values(Mode.USER)["TOOL_HOME"].value == str(package / "current" / "App")


def test_update_falls_back_to_the_registrys_newer_pin_when_the_vendor_cannot_be_asked(world: World) -> None:
    """When the tracker fails, a newer version pinned by the followed registry is copied in and activated, with a warning naming the failure."""
    world.publish("tool", "1.0.0", tables=FULL)
    world.tracker("tool", tables=FULL)
    world.one("install", "tool")
    world.registry({"tool": {"versions": {"1.0.0": {"app.exe": "x"}, "1.2.0": {"app.exe": "registry 1.2.0"}}, "tables": FULL}})

    result = world.one("update", "tool")

    package = world.user / "tool"
    assert result.ok and result.version == "1.2.0" and (package / "1.2.0" / "pkg.toml").is_file()
    assert any("the vendor could not be asked" in warning and "tool-latest.json" in warning for warning in result.warnings)
    assert (package / "current" / "App" / "app.exe").read_text() == "registry 1.2.0"
    assert result.details["look"]["source"] == "registry" and current_version(package) == "1.2.0"


def test_switch_back_activates_the_older_version_and_its_effects(world: World) -> None:
    """switch activates another known version, applies its effects and removes the ones it does not declare."""
    world.publish("tool", "1.0.0", tables=FULL)
    world.one("install", "tool")
    world.publish("tool", "1.1.0", tables=ENV_ONLY)
    world.one("update", "tool")
    assert launchers(world) == [] and world.fake.shortcuts() == {}

    result = world.one("switch", "tool", version="1.0.0")

    assert result.ok and result.status == "switched" and (result.version, result.previous) == ("1.0.0", "1.1.0")
    assert current_version(world.user / "tool") == "1.0.0" and launchers(world) == ["tool.exe"]
    assert [path.stem for path in world.fake.shortcuts()] == ["Tool"]


def test_uninstall_removes_every_effect_and_keeps_the_version_directories(world: World) -> None:
    """uninstall removes shortcuts, shims, environment values and PATH entries it added, and `current`; versions stay."""
    world.publish("tool", "1.0.0", tables=FULL)
    world.one("install", "tool")

    result = world.one("uninstall", "tool")

    package = world.user / "tool"
    assert result.ok and result.status == "uninstalled"
    assert not (package / "current").exists() and (package / "1.0.0" / "App" / "app.exe").is_file()
    assert world.fake.shortcuts() == {} and launchers(world) == []
    assert "TOOL_HOME" not in world.fake.env_values(Mode.USER)
    assert str(package / "current" / "App") not in user_path(world)
    assert read_install_record(package).record.effects == ()


def test_uninstall_purge_needs_a_confirmation_and_then_deletes_the_package_root(world: World) -> None:
    """--purge deletes nothing without a confirmation (exit 5); once confirmed it deletes the root and unlinks nothing outside it."""
    # Arrange: an installed package.
    world.publish("tool", "1.0.0", tables=FULL)
    world.one("install", "tool")
    package = world.user / "tool"

    # Act: purge without confirming.
    refused = world.one("uninstall", "tool", purge=True)

    # Assert: the purge is refused and the package is untouched.
    assert not refused.ok and refused.exit_code == 5 and (package / "1.0.0" / "App").is_dir()
    assert launchers(world) == ["tool.exe"]
    # Confirm the purge and run it again.
    asked: list[str] = []
    world.engine.confirm = lambda question: asked.append(question) or True
    purged = world.one("uninstall", "tool", purge=True)
    assert purged.ok and purged.status == "purged" and not package.exists() and "data" in asked[0]
    assert world.fake.shortcuts() == {} and launchers(world) == []


def test_cleanup_drops_old_recoverable_apps_and_keeps_current_and_one_previous(world: World) -> None:
    """cleanup removes the App of older versions beyond --keep, never the current one, and keeps their pkg.toml."""
    # Arrange: an installed package.
    world.publish("tool", "1.0.0", tables=ENV_ONLY)
    world.one("install", "tool")
    # Update twice, so two older versions remain.
    for version in ("1.1.0", "1.2.0"):
        world.publish("tool", version, tables=ENV_ONLY)
        assert world.one("update", "tool").version == version
    package = world.user / "tool"

    # Act: clean up the package.
    result = world.one("cleanup", "tool")

    # Assert: the oldest app goes, the current and the previous stay.
    assert result.ok and result.details["apps"] == ["1.0.0"]
    assert not (package / "1.0.0" / "App").exists() and (package / "1.0.0" / "pkg.toml").is_file()
    assert (package / "1.1.0" / "App").is_dir() and (package / "1.2.0" / "App").is_dir()
    assert current_version(package) == "1.2.0"


def test_cleanup_removes_leftover_work_folders_and_keeps_the_receipt_of_a_version_that_exists(world: World) -> None:
    """Anything old left in .gupkg\\work goes; the receipt (App.info) of a version that exists stays."""
    # Arrange: a package with two versions, the first of which is installed.
    world.publish("tool", "1.0.0", tables=ENV_ONLY)
    world.one("install", "tool")
    world.publish("tool", "1.1.0", tables=ENV_ONLY)
    world.one("update", "tool")
    package = world.user / "tool"
    # Remove the old version and leave a stale work folder.
    shutil.rmtree(package / "1.0.0")
    leftover = package / ".gupkg" / "work" / "populate-crashed"
    leftover.mkdir(parents=True)
    (leftover / "half.bin").write_text("x", encoding="utf-8")
    old = leftover.stat().st_mtime - 3 * 24 * 3600
    os.utime(leftover, (old, old))

    # Act: clean up the package.
    result = world.one("cleanup", "tool")

    # Assert: the leftovers go and the receipt of the existing version stays.
    assert result.ok and result.details["receipts"] == [] and result.details["work"] == ["populate-crashed"]
    assert (package / "1.1.0" / "App.info").is_file()
    assert not leftover.exists()


def test_cleanup_root_prunes_logs_beyond_retention_and_registry_trees_that_are_not_active(world: World) -> None:
    """The root's logs and every package's, also in a grouping folder, keep `[logs] keep_runs` runs; only the active registry revision stays."""
    # Arrange: a short log retention and an installed package.
    world.write_app_settings(tables="[logs]\nkeep_runs = 2\nkeep_days = 3650\n")
    world.publish("tool", "1.0.0", tables=ENV_ONLY)
    world.one("install", "tool")
    context = world.mode_context()
    # Fill the root and the package with run logs of four days.
    grouped = world.user / "Group" / "other" / ".gupkg" / "logs"
    grouped.mkdir(parents=True)
    (world.user / "Group" / "gupkg-dir.toml").write_text("", encoding="utf-8")
    for logs in (context.log_dir, world.user / "tool" / ".gupkg" / "logs", grouped):
        logs.mkdir(parents=True, exist_ok=True)
        for day in (10, 11, 12, 13):
            for suffix in ("log", "jsonl"):
                (logs / f"202610{day}T000000Z-install.{suffix}").write_text("x", encoding="utf-8")
    # A registry cache with the active tree and a stale one.
    cache = world.registry({"tool": {"versions": {"1.0.0": {"app.exe": "x"}}}})
    (cache / "trees" / ("b" * 40)).mkdir()
    (cache / "trees" / ("b" * 40) / "leftover.txt").write_text("old", encoding="utf-8")
    settings = world.scope.settings

    # Act: clean up the root.
    done = lifecycle.cleanup_root(world.engine, context, settings)

    # Assert: only the newest logs and the active registry tree stay.
    assert sorted(item.name for item in context.log_dir.glob("*.log")) == ["20261012T000000Z-install.log", "20261013T000000Z-install.log"]
    assert sorted(item.name for item in (world.user / "tool" / ".gupkg" / "logs").glob("*.log")) == [
        "20261012T000000Z-install.log", "20261013T000000Z-install.log"]
    assert len(list(grouped.glob("*.log"))) == 2
    assert [path.name for path in (cache / "trees").iterdir()] == ["a" * 40]
    assert done["registry_trees"] == [str(cache / "trees" / ("b" * 40))] and len(done["logs"]) == 3


def test_nothing_runs_cleanup_unless_asked(world: World) -> None:
    """After install, update and uninstall the old version directories and their App folders are still present."""
    world.publish("tool", "1.0.0", tables=ENV_ONLY)
    world.one("install", "tool")
    world.publish("tool", "1.1.0", tables=ENV_ONLY)
    world.one("update", "tool")
    world.one("uninstall", "tool")

    package = world.user / "tool"
    assert (package / "1.0.0" / "App" / "app.exe").is_file() and (package / "1.1.0" / "App" / "app.exe").is_file()


def test_a_version_that_drops_a_shortcut_and_a_shim_removes_both_on_update(world: World) -> None:
    """Updating to a version that no longer declares a shortcut and a shim removes both from the system."""
    world.publish("tool", "1.0.0", tables=FULL)
    world.one("install", "tool")
    world.publish("tool", "1.1.0", tables=ENV_ONLY)
    assert launchers(world) == ["tool.exe"] and len(world.fake.shortcuts()) == 1

    result = world.one("update", "tool")

    assert result.ok
    assert launchers(world) == [] and not (bin_dir(world) / "tool.config.toml").exists()
    assert world.fake.shortcuts() == {}
    assert [effect.kind for effect in read_install_record(world.user / "tool").record.effects] == ["env"]


def test_the_download_script_fetches_only_the_urls_written_in_pkg_toml(world: World) -> None:
    """Installing a version populated by the built-in download script, with no hooks, requests nothing but its own URL."""
    folder = world.publish("tool", "1.0.0", tables=FULL)
    world.tracker("tool")
    world.fake.fetch_log.clear()
    world.fake.request_log.clear()

    assert world.one("install", "tool").ok

    assert world.fake.fetch_log == [f"{BASE_URL}/tool-1.0.0.zip"]
    assert [item.url for item in world.fake.request_log] == [f"{BASE_URL}/tool-1.0.0.zip"]
    assert folder.is_dir()


def test_install_never_asks_the_vendor(world: World) -> None:
    """A package with only a _check_updates tracker is not installed by install, which makes no request and names `update --download-only`."""
    world.tracker("tool")
    world.fake.fetch_log.clear()

    refused = world.one("install", "tool")

    assert not refused.ok and "gupkg update tool --download-only" in refused.error["message"] and world.fake.fetch_log == []


def test_a_failed_population_leaves_the_previous_version_and_the_machine_unchanged(world: World) -> None:
    """When the unpack fails after the download, `current`, the effects and the install record are exactly as before."""
    # Arrange: an installed package and a newer version that cannot be populated.
    world.publish("tool", "1.0.0", tables=FULL)
    world.one("install", "tool")
    world.publish("tool", "1.1.0", tables=ENV_ONLY, source='require = ["missing.exe"]\n')
    package = world.user / "tool"
    # Remember the state of the machine and of the install record.
    before = (
        dict(world.fake.shortcuts()), dict(world.fake.env_values(Mode.USER)), launchers(world), world.fake.broadcasts,
        (package / ".gupkg" / "package.toml").read_text(),
    )

    # Act: update the package.
    result = world.one("update", "tool")

    # Assert: the update fails and everything is as it was.
    assert not result.ok and result.exit_code == 3 and result.error["code"] == "unpack-failed"
    assert current_version(package) == "1.0.0" and not (package / "1.1.0" / "App").exists()
    assert before == (
        dict(world.fake.shortcuts()), dict(world.fake.env_values(Mode.USER)), launchers(world), world.fake.broadcasts,
        (package / ".gupkg" / "package.toml").read_text(),
    )
    assert not (package / ".gupkg" / "work").exists() or list((package / ".gupkg" / "work").iterdir()) == []


def test_a_download_only_update_prepares_the_version_and_changes_no_integration(world: World) -> None:
    """Without a recipe, update --download-only populates the newest local version and stops; a plain update then switches to it.

    Current, effects and install record are unchanged by the first call; the switch downloads nothing again.
    """
    # Arrange: an installed package with no tracker and a newer local version.
    world.publish("tool", "1.0.0", tables=FULL)
    world.one("install", "tool")
    world.publish("tool", "1.1.0", tables=ENV_ONLY)
    package = world.user / "tool"
    record = (package / ".gupkg" / "package.toml").read_text()
    shortcuts = dict(world.fake.shortcuts())

    # Act: update with the download only.
    result = world.one("update", "tool", download_only=True)

    # Assert: the version is prepared and nothing else changed.
    assert result.ok and result.status == "prepared" and current_version(package) == "1.0.0"
    assert (package / "1.1.0" / "App" / "app.exe").is_file() and (package / ".gupkg" / "package.toml").read_text() == record
    assert dict(world.fake.shortcuts()) == shortcuts
    # A plain update then activates it without downloading it again.
    world.fake.fetch_log.clear()
    assert world.one("update", "tool").status == "updated" and world.fake.fetch_log == []


def test_switching_to_a_version_without_an_app_rebuilds_it_from_its_source(world: World) -> None:
    """switch to a version whose App was dropped by cleanup downloads and populates it first."""
    world.publish("tool", "1.0.0", tables=ENV_ONLY)
    world.one("install", "tool")
    world.publish("tool", "1.1.0", tables=ENV_ONLY)
    world.one("update", "tool")
    world.one("cleanup", "tool", keep=0)
    package = world.user / "tool"
    assert not (package / "1.0.0" / "App").exists()

    result = world.one("switch", "tool", version="1.0.0")

    assert result.ok and (package / "1.0.0" / "App" / "app.exe").is_file() and current_version(package) == "1.0.0"


def test_install_with_a_version_activates_that_version_of_an_installed_package(world: World) -> None:
    """`install name@version` activates the named version even when another one is installed."""
    world.publish("tool", "1.0.0", tables=ENV_ONLY)
    world.one("install", "tool")
    world.publish("tool", "1.1.0", tables=ENV_ONLY)

    result = world.one("install", "tool@1.1.0")

    assert result.ok and result.version == "1.1.0" and result.previous == "1.0.0" and current_version(world.user / "tool") == "1.1.0"


def test_a_failed_effect_is_reported_and_recorded_truthfully_and_a_repeat_converges(world: World) -> None:
    """When the shortcut cannot be written the others are applied, the failure is named, the record lists only what exists, and install again completes it."""
    # Arrange: a package whose shortcut cannot be written.
    world.publish("tool", "1.0.0", tables=FULL)
    world.fake.failures["write_shortcut"] = OSError("access denied")

    # Act: install it.
    failed = world.one("install", "tool")

    # Assert: the failure is reported and the other effects are recorded.
    package = world.user / "tool"
    assert not failed.ok and failed.exit_code == 3 and failed.error["code"] == "integrate-failed"
    assert "access denied" in failed.error["message"] and len(failed.details["failed"]) == 1
    assert failed.details["failed"][0].startswith("shortcut Tool.lnk: ") and len(failed.details["applied"]) == 4
    assert sorted(effect.kind for effect in read_install_record(package).record.effects) == ["env", "path", "path", "shim"]
    assert current_version(package) == "1.0.0" and launchers(world) == ["tool.exe"] and world.fake.shortcuts() == {}

    # Act again, with the failure gone.
    repeated = world.one("install", "tool")

    # Assert: the install repairs the missing shortcut.
    assert repeated.ok and repeated.status == "repaired" and [path.stem for path in world.fake.shortcuts()] == ["Tool"]


def test_a_junction_that_cannot_be_switched_leaves_the_previous_version_active(world: World) -> None:
    """Replacing a junction removes the old one first; when creating the new one fails the old one is put back."""
    world.publish("tool", "1.0.0", tables=ENV_ONLY)
    world.one("install", "tool")
    world.publish("tool", "1.1.0", tables=ENV_ONLY)
    world.fake.failures["create_junction"] = RuntimeError("Windows refused")

    result = world.one("update", "tool")

    package = world.user / "tool"
    assert not result.ok and "could not be switched" in result.error["message"]
    assert current_version(package) == "1.0.0" and (package / "1.1.0" / "App" / "app.exe").is_file()


def test_a_failed_removal_stays_in_the_record_and_uninstall_can_be_repeated(world: World) -> None:
    """If an environment value cannot be deleted the uninstall reports it, keeps that effect recorded and succeeds on the next run."""
    world.publish("tool", "1.0.0", tables=FULL)
    world.one("install", "tool")
    world.fake.failures["delete_env"] = OSError("locked")

    failed = world.one("uninstall", "tool")

    package = world.user / "tool"
    assert not failed.ok and "TOOL_HOME" in failed.error["message"]
    assert [effect.kind for effect in read_install_record(package).record.effects] == ["env"]
    assert world.one("uninstall", "tool").ok and read_install_record(package).record.effects == ()
    assert "TOOL_HOME" not in world.fake.env_values(Mode.USER)


def test_a_refused_environment_broadcast_is_a_warning_not_a_failure(world: World) -> None:
    """The change is made; only the notification failed, so the install succeeds and says that new programs see it later."""
    world.publish("tool", "1.0.0", tables=ENV_ONLY)
    world.fake.failures["broadcast_environment_change"] = OSError("refused")

    result = world.one("install", "tool")

    assert result.ok and any("could not be broadcast" in warning for warning in result.warnings)
    assert world.fake.env_values(Mode.USER)["TOOL_HOME"].value.endswith("App")


class Collect:
    """A reporter that keeps every event."""

    def __init__(self) -> None:
        self.events: list[object] = []

    def handle(self, event: object) -> None:
        """Keep one event."""
        self.events.append(event)


def test_an_install_reports_its_phases_in_order_and_skipped_ones_as_skipped(world: World) -> None:
    """The event stream has a start and an end for each phase of design 13.1, in order, inside one package scope."""
    # Arrange: a published package.
    world.publish("tool", "1.0.0", tables=FULL)
    collected = Collect()

    # Act: install it twice, keeping the events.
    with use_reporter(collected):
        world.one("install", "tool")
        world.one("install", "tool")

    # Assert: the first install runs every phase and the second skips the unchanged ones.
    ends = [(event.phase, event.status) for event in collected.events if isinstance(event, PhaseEnd)]
    first, second = ends[:8], ends[8:]
    assert [name for name, _ in first] == list(INSTALL_PHASES) and {status for _, status in first} == {"ok"}
    assert dict(second) == {"Resolve": "ok", "Fetch": "skipped", "Verify": "skipped", "Unpack": "skipped", "Prepare": "skipped",
                            "Activate": "skipped", "Integrate": "ok", "Finish": "ok"}
    kinds = [type(event).__name__ for event in collected.events]
    assert kinds[0] == "PackageStart" and kinds.count("PackageStart") == kinds.count("PackageEnd") == 2


def test_a_failure_is_reported_as_an_error_event_and_the_package_scope_is_closed(world: World) -> None:
    """A failing package emits an Error event and still ends its scope; a target that cannot be resolved emits an Error too."""
    world.publish("tool", "1.0.0", tables=ENV_ONLY, source='require = ["missing.exe"]\n')
    collected = Collect()

    with use_reporter(collected):
        failed = world.one("install", "tool")
        unknown = world.one("install", "nothing-here")

    assert not failed.ok and not unknown.ok
    tail = [event for event in collected.events if isinstance(event, (Error, PackageEnd))]
    assert [type(event).__name__ for event in tail] == ["Error", "PackageEnd", "Error"]
    assert "missing.exe" in tail[0].text and tail[1].result["ok"] is False and "nothing-here" in tail[2].text


def test_every_result_and_plan_is_json_ready(world: World) -> None:
    """The result document of every operation, and the plan document, survive `json.dumps` (the machine interface of design 10.4)."""
    # Arrange: a package with a tracker and a newer version.
    world.publish("tool", "1.0.0", tables=FULL)
    world.tracker("tool")
    world.announce("tool", "1.1.0")
    # Run every operation and keep its document.
    documents = []
    for operation, options in (
        ("install", {}), ("verify", {}), ("update", {"download_only": True}), ("update", {}), ("cleanup", {"keep": 0}),
        ("switch", {"version": "1.0.0"}),
        ("uninstall", {}),
    ):
        batch = world.run(operation, "tool", **options)
        documents.append(batch.to_data())
        assert batch.summary()
    # Plans are documents too.
    plans = lifecycle.plan(world.engine, [Request("install", "tool"), Request("update", "tool"), Request("cleanup", "tool")])
    documents += [item.to_data() for item in plans]

    # Assert: every document survives a round trip through JSON.
    assert all(json.loads(json.dumps(document)) == document for document in documents)


def test_the_typed_readers_accept_what_the_engine_makes(world: World) -> None:
    """``read_results`` and ``read_plan`` read the live documents of every operation, so the readers cannot drift from the writers."""
    # Arrange: a package with a tracker and a newer version.
    world.publish("tool", "1.0.0", tables=FULL)
    world.tracker("tool")
    world.announce("tool", "1.1.0")
    # Run every operation and read its document back.
    for operation, options in (
        ("install", {}), ("verify", {}), ("update", {"download_only": True}), ("update", {}), ("cleanup", {"keep": 0}),
        ("switch", {"version": "1.0.0"}),
        ("uninstall", {}),
    ):
        # The typed reader accepts the document of the operation.
        batch = world.run(operation, "tool", **options)
        document = json.loads(json.dumps(result_document(operation, batch)))

        read = read_results(document)

        assert (read.ok, read.exit_code) == (batch.ok, batch.exit_code), operation
        assert [(entry.package, entry.ok, entry.exit_code) for entry in read.results] == [(item.package, item.ok, item.exit_code) for item in batch.results], operation
    # Plans are read back as well.
    requests = [Request("install", "tool"), Request("update", "tool"), Request("cleanup", "tool")]
    plans = lifecycle.plan(world.engine, requests)
    document = json.loads(json.dumps(plan_document("install", plans, ["tool"] * len(plans))))

    planned = read_plan(document)

    # Assert: every plan became an entry.
    assert len(planned.items) == len(plans)
    assert all(item.plan is not None or item.result is not None for item in planned.items)


def test_requests_refuse_an_unknown_operation_and_a_negative_keep() -> None:
    """The request is validated when it is built, so a front end cannot send nonsense to the engine."""
    with pytest.raises(ValueError, match="unknown operation"):
        Request("explode", "tool")
    with pytest.raises(ValueError, match="keep"):
        Request("cleanup", "tool", keep=-1)


def test_update_of_a_package_that_is_not_installed_is_refused(world: World) -> None:
    """update never installs: a local package with no `current` is refused with a hint."""
    world.publish("tool", "1.0.0", tables=ENV_ONLY)

    result = world.one("update", "tool")

    assert not result.ok and result.error["code"] == "not-installed" and "install" in result.error["message"]
    assert not (world.user / "tool" / "current").exists()


@pytest.mark.parametrize("spelling", ["", "\\", "\\."])
def test_install_with_the_path_of_a_local_version_directory_activates_that_version(world: World, spelling: str) -> None:
    """`install <root>\\tool\\20261017-local` (with or without a trailing separator or dot) activates that version; it does not repair the active one."""
    world.publish("tool", "2026.3.7")
    world.publish("tool", "20261017-local")
    world.one("install", "tool@2026.3.7")
    folder = world.user / "tool" / "20261017-local"

    result = world.one("install", str(folder) + spelling)

    assert result.ok and result.version == "20261017-local" and result.status == "installed"
    assert current_version(world.user / "tool") == "20261017-local"

