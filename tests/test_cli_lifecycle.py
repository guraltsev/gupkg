"""Cover the lifecycle commands of the command line: install, update, switch, uninstall, verify, cleanup.

Behaviour covered, always through ``gupkg.cli.main`` (the real argparse grammar): a name and a path give identical
integration destinations; the mode is chosen as design 6.2 says and printed as ``system (auto: elevated)``;
``update`` asks the vendor with the package's recipe, downloads the newer version and switches to it, keeping the old one;
``--download-only`` writes a prepared version and changes nothing else, and a later ``update`` switches to it without
downloading again; ``--check-only`` reports ``update-available``, writes nothing and asks only the tracker, and refuses
``name@version``; a package with no recipe takes the registry's newer version, else only its local ones, and asks no vendor; the registry is
synchronised before the look, and one that cannot be reached is warned about while its cached copy serves;
``self update`` and ``update gupkg`` give one result document; ``verify`` reports a deleted shim as drift, ``--fix``
restores it, and with no name it covers every package; ``uninstall --purge`` and a plan with several targets are
questions that ``--yes`` answers and ``--no-input`` turns into exit code 5; ``switch`` goes back; ``cleanup`` removes old
Apps only when asked, and ``--plan`` names everything it would delete; a command that cannot create a package leaves the folder of one that is not installed missing.

Real: the argument parser, the engine, the catalog, the run session and log files, real folders and junctions below a
temporary directory. Mocked: ``FakeSystem`` (registry, Start Menu, ``PATH``, URL fixtures, elevation) and the environment
mapping, which is built by the test.
Out of scope: the document shapes (``test_cli_machine_interface.py``) and
the reading commands (``test_cli_reading.py``).
"""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path

import pytest

from gupkg.catalog.record import read_install_record
from gupkg.engine.locks import Holder, lock_path, render_lock
from gupkg.system.port import Mode
from tests.support.cli import CliWorld
from tests.support.engine import World, current

pytestmark = pytest.mark.unit

# Tables that declare a shortcut, an environment variable, a PATH entry and a shim.
FULL = """
[[shortcut]]
name = "Tool"
target = "$App\\\\app.exe"

[[shim]]
name = "tool"
target = "$App\\\\app.exe"
"""


# Address prefix of the default registry, which update synchronises once per run before it asks any vendor.
REGISTRY_SYNC = "https://github.com/guraltsev/gupkg-registry/"


def vendor_requests(world: World) -> set[str]:
    """Return the addresses the fake machine served, leaving out the registry synchronisation."""
    served = set(world.fake.fetch_log) | {item.url for item in world.fake.request_log}
    return {url for url in served if not url.startswith(REGISTRY_SYNC)}


def test_a_name_and_a_path_install_to_identical_destinations(cli_world: CliWorld) -> None:
    """Installing by name and by the package's path put the same shortcut, shim and PATH entries in place."""
    # Arrange: a published package with every kind of effect.
    cli_world.publish("tool", "1.0.0", tables=FULL)
    package = cli_world.user / "tool"

    # Describe what an install put on the machine.
    def destinations() -> tuple[list[str], list[str], set[tuple[str, str]]]:
        """Return where the install put its shortcuts and shims, and the effects its install record lists."""
        bin_dir = cli_world.fake.scope_folders(Mode.USER).bin_dir
        recorded = {
            (effect.kind, str(effect.fields.get("path") or effect.fields.get("entry")))
            for effect in read_install_record(package).record.effects
        }
        return sorted(str(path) for path in cli_world.fake.shortcuts()), sorted(path.name for path in bin_dir.glob("*.exe")), recorded

    # Act: install by name, then uninstall.
    by_name = cli_world.cli("install", "tool")
    first = destinations()
    assert by_name.code == 0, by_name.err
    assert cli_world.cli("uninstall", "tool", "--yes").code == 0 and not cli_world.fake.shortcuts()

    # Act: install the same package by its folder path.
    by_path = cli_world.cli("install", str(package))

    # Assert: both installs left the same effects.
    assert by_path.code == 0, by_path.err
    assert destinations() == first and first[0] and first[1] == ["tool.exe"]


def test_the_mode_is_the_tokens_and_the_resolve_line_names_mode_root_and_source(tmp_path: Path) -> None:
    """An elevated process installs in the system root, a normal shell in the user root; each prints ``<mode> root <path> (<source>)``."""
    # Arrange: an elevated machine and an ordinary one, each with the package in its own root.
    elevated = CliWorld(tmp_path / "a", elevated=True)
    elevated.publish("tool", "1.0.0", mode="system")
    normal = CliWorld(tmp_path / "b")
    normal.publish("tool", "1.0.0", mode="user")

    # Act: install on each machine, once without a flag and once with ``--no-input``.
    system_run = elevated.cli("install", "tool")
    auto_run = elevated.cli("install", "tool", "--no-input")
    user_run = normal.cli("install", "tool")

    # Assert: the resolve line names the mode, the root and where the root came from.
    assert system_run.code == 0, system_run.err
    assert f"system root {elevated.system_root} (the installed system gupkg)" in system_run.out
    assert auto_run.code == 0 and f"system root {elevated.system_root}" in auto_run.out
    assert user_run.code == 0 and f"user root {normal.user} (" in user_run.out
    assert (elevated.system_root / "tool" / "current").is_dir() and not (elevated.user / "tool" / "current").exists()


def test_an_elevated_gupkg_installs_a_registry_package_in_the_system_root_and_says_so(cli_elevated_world: CliWorld) -> None:
    """With no flag an elevated gupkg installs a package that exists nowhere yet into the system root, and prints the root and its source."""
    cli_elevated_world.registry({"tool": {"versions": {"1.0.0": None}}}, mode="system")

    result = cli_elevated_world.cli("install", "tool")

    assert result.code == 0, result.err
    assert f"system root {cli_elevated_world.system_root} (the installed system gupkg)" in result.out
    assert (cli_elevated_world.system_root / "tool" / "current").is_dir()


def test_download_only_writes_a_prepared_version_and_changes_nothing_else(cli_world: CliWorld) -> None:
    """update --download-only writes the new version with its App; current, the install record and the integration stay as they were."""
    # Arrange: an installed package and a record of the machine's state.
    cli_world.tracker("tool", tables=FULL)
    cli_world.announce("tool", "1.0.0")
    cli_world.publish("tool", "1.0.0", tables=FULL)
    assert cli_world.cli("install", "tool").code == 0
    package = cli_world.user / "tool"
    record_before = (package / ".gupkg" / "package.toml").read_text(encoding="utf-8")
    state_before = (sorted(path.name for path in cli_world.fake.shortcuts()), dict(cli_world.fake.env_values(Mode.USER)), len(cli_world.fake.registry_log))
    # A newer version appears at the vendor.
    cli_world.announce("tool", "1.1.0")

    # Act: download the update without switching to it.
    result = cli_world.cli("update", "tool", "--download-only")

    # Assert: the new version is prepared and nothing else changed.
    assert result.code == 0, result.err
    assert (package / "1.1.0" / "App" / "app.exe").is_file() and (package / "1.1.0" / "pkg.toml").is_file()
    assert current(package) == "1.0.0"
    assert (package / ".gupkg" / "package.toml").read_text(encoding="utf-8") == record_before
    assert (sorted(path.name for path in cli_world.fake.shortcuts()), dict(cli_world.fake.env_values(Mode.USER)), len(cli_world.fake.registry_log)) == state_before


def test_check_only_reports_the_newer_version_writes_nothing_and_asks_only_the_tracker(cli_world: CliWorld) -> None:
    """update --check-only reports update-available, writes no version directory and requests only the tracker's addresses."""
    # Arrange: an installed package and a vendor that announces a newer version.
    cli_world.tracker("tool")
    cli_world.announce("tool", "1.0.0")
    cli_world.publish("tool", "1.0.0")
    assert cli_world.cli("install", "tool").code == 0
    # Forget everything fetched so far, so only the next command's requests count.
    cli_world.announce("tool", "1.1.0")
    cli_world.fake.fetch_log.clear()
    cli_world.fake.request_log.clear()

    # Act: look for updates without writing anything.
    result = cli_world.cli("update", "tool", "--check-only", "--json")

    # Assert: the newer version is reported, nothing was written, and only the tracker's addresses were asked for.
    package = cli_world.user / "tool"
    assert result.code == 0, result.err
    assert result.document()["results"][0]["status"] == "update-available"
    assert not (package / "1.1.0").exists() and current(package) == "1.0.0"
    requested = vendor_requests(cli_world)
    assert requested and all(url.endswith("tool-latest.json") or url.endswith(".sha256") for url in requested), requested


def test_update_after_download_only_switches_without_downloading_again(cli_world: CliWorld) -> None:
    """update switches to the version that --download-only prepared and downloads no artifact a second time."""
    # Arrange: an installed package and a newer version prepared by --download-only.
    cli_world.tracker("tool")
    cli_world.announce("tool", "1.0.0")
    cli_world.publish("tool", "1.0.0")
    assert cli_world.cli("install", "tool").code == 0
    cli_world.announce("tool", "1.1.0")
    assert cli_world.cli("update", "tool", "--download-only").code == 0
    cli_world.fake.fetch_log.clear()
    cli_world.fake.request_log.clear()

    # Act: update to it.
    result = cli_world.cli("update", "tool")

    # Assert: the prepared version is active, and no archive was fetched again.
    package = cli_world.user / "tool"
    assert result.code == 0, result.err
    assert current(package) == "1.1.0" and (package / "1.1.0" / "App" / "app.exe").is_file()
    contacted = vendor_requests(cli_world)
    assert contacted and not any(url.endswith(".zip") for url in contacted), contacted


def test_update_without_a_recipe_considers_only_local_versions_and_asks_no_vendor(cli_world: CliWorld) -> None:
    """update of a package with no recipe and nothing newer locally says so, reports up-to-date and asks no vendor."""
    cli_world.publish("tool", "1.0.0")
    assert cli_world.cli("install", "tool").code == 0
    cli_world.fake.fetch_log.clear()
    cli_world.fake.request_log.clear()

    result = cli_world.cli("update", "tool")

    assert result.code == 0 and "up to date (no update source: only the versions here count)" in result.out
    assert vendor_requests(cli_world) == set()


def test_update_without_a_recipe_takes_the_newer_version_of_the_registry(cli_world: CliWorld) -> None:
    """What ``list`` calls outdated is updated: ``--check-only`` names the registry's version, and ``update`` installs it."""
    cli_world.publish("tool", "1.0.0")
    assert cli_world.cli("install", "tool").code == 0
    cli_world.registry({"tool": {"versions": {"1.0.0": {"app.exe": "x"}, "1.2.0": {"app.exe": "from the registry"}}}})
    package = cli_world.user / "tool"
    assert "outdated -> 1.2.0" in cli_world.cli("list").out

    checked = cli_world.cli("update", "tool", "--check-only", "--json").document()["results"][0]
    assert (checked["status"], checked["version"]) == ("update-available", "1.2.0") and not (package / "1.2.0").exists()

    result = cli_world.cli("update", "tool")
    assert result.code == 0, result.err
    assert current(package) == "1.2.0" and (package / "current" / "App" / "app.exe").read_text() == "from the registry"
    assert "outdated" not in cli_world.cli("list").out


def test_update_asks_the_vendor_and_switches_to_its_newest_version(cli_world: CliWorld) -> None:
    """A plain update runs the tracker, downloads the vendor's newer version and switches to it; the old version stays."""
    cli_world.tracker("tool")
    cli_world.announce("tool", "1.0.0")
    cli_world.publish("tool", "1.0.0")
    assert cli_world.cli("install", "tool").code == 0
    cli_world.announce("tool", "2.0.0")

    result = cli_world.cli("update", "tool")

    package = cli_world.user / "tool"
    assert result.code == 0, result.err
    assert current(package) == "2.0.0" and (package / "1.0.0" / "App").is_dir()


def test_update_of_a_named_version_with_check_only_is_refused(cli_world: CliWorld) -> None:
    """--check-only asks the vendor for its newest version, so name@version with it is refused and nothing changes."""
    cli_world.publish("tool", "1.0.0")
    cli_world.publish("tool", "2.0.0")
    assert cli_world.cli("install", "tool@1.0.0").code == 0

    result = cli_world.cli("update", "tool@2.0.0", "--check-only", "--json")

    assert result.code == 2, result.out + result.err
    assert "--check-only" in result.document()["results"][0]["error"]["message"]
    assert current(cli_world.user / "tool") == "1.0.0"


def test_self_update_and_update_gupkg_give_the_same_result_document(tmp_path: Path) -> None:
    """The self alias is the lifecycle command applied to the package gupkg: the two result documents are equal."""
    # Arrange: two machines, each with an installed gupkg and a newer version announced.
    first, second = CliWorld(tmp_path / "a", installed=False), CliWorld(tmp_path / "b", installed=False)
    # Install gupkg on both machines and announce its next version.
    for world in (first, second):
        world.tracker("gupkg")
        world.announce("gupkg", "1.0.0")
        world.publish("gupkg", "1.0.0")
        assert world.cli("install", "gupkg").code == 0
        world.announce("gupkg", "1.1.0")

    # Act: prepare the update through both spellings.
    alias = first.cli("self", "update", "--download-only", "--json")
    direct = second.cli("update", "gupkg", "--download-only", "--json")

    # Assert: the two spellings give the same result.
    assert alias.code == direct.code == 0, (alias.err, direct.err)

    def comparable(document: dict, base: Path) -> str:
        """Return the document as text with the test's own folder replaced, so two machines can be compared."""
        return json.dumps(document, sort_keys=True).replace(str(base).replace("\\", "\\\\"), "<base>")

    # Remove the fields that differ from run to run, then compare the documents.
    one, two = alias.document(), direct.document()
    for document in (one, two):
        for item in document["results"]:
            item.pop("log"), item.pop("receipt")
    assert comparable(one, tmp_path / "a") == comparable(two, tmp_path / "b")
    assert one["command"] == "update" and one["results"][0]["status"] == "prepared"


def test_verify_reports_a_deleted_shim_as_drift_and_fix_restores_it(cli_world: CliWorld) -> None:
    """verify names the deleted shim and changes nothing; verify --fix puts it back and then reports healthy."""
    # Arrange: an installed package.
    cli_world.publish("tool", "1.0.0", tables=FULL)
    assert cli_world.cli("install", "tool").code == 0
    shim = cli_world.fake.scope_folders(Mode.USER).bin_dir / "tool.exe"
    shim.unlink()

    # Act: verify after the shim was deleted.
    report = cli_world.cli("verify", "tool")

    assert report.code == 3 and "tool.exe" in report.out + report.err
    assert not shim.exists()
    # Repair the drift and verify again.
    fixed = cli_world.cli("verify", "tool", "--fix", "--yes")
    assert fixed.code == 0, fixed.err
    assert shim.is_file()
    assert cli_world.cli("verify", "tool").code == 0


def test_verify_without_targets_verifies_every_package(cli_world: CliWorld) -> None:
    """With no target verify covers every package of the root and reports one result per package."""
    cli_world.publish("one", "1.0.0")
    cli_world.publish("two", "1.0.0")
    assert cli_world.cli("install", "one", "two", "--yes").code == 0

    result = cli_world.cli("verify", "--json")

    assert result.code == 0
    assert result.document()["command"] == "verify"
    assert sorted(item["package"] for item in result.document()["results"]) == ["one", "two"]


def test_purge_is_a_question_that_yes_answers_and_no_input_refuses(cli_world: CliWorld) -> None:
    """uninstall --purge --no-input exits 5 with a structured error and deletes nothing; --yes proceeds without reading stdin."""
    cli_world.publish("tool", "1.0.0")
    assert cli_world.cli("install", "tool").code == 0
    package = cli_world.user / "tool"

    refused = cli_world.cli("uninstall", "tool", "--purge", "--no-input", "--json")

    assert refused.code == 5 and package.is_dir()
    entry = refused.document()["results"][0]
    assert entry["ok"] is False and entry["error"]["code"] == "input-needed"

    answered = cli_world.cli("uninstall", "tool", "--purge", "--yes", "--no-input")
    assert answered.code == 0 and not package.exists()


def test_a_plan_with_several_targets_is_a_question_too(cli_world: CliWorld) -> None:
    """install of two packages asks once; --no-input is exit code 5 and installs nothing, --yes installs both."""
    cli_world.publish("one", "1.0.0")
    cli_world.publish("two", "1.0.0")

    refused = cli_world.cli("install", "one", "two", "--no-input", "--json")

    assert refused.code == 5 and refused.document()["errors"][0]["code"] == "input-needed"
    assert not (cli_world.user / "one" / "current").exists() and not (cli_world.user / "two" / "current").exists()
    accepted = cli_world.cli("install", "one", "two", "--yes", "--no-input")
    assert accepted.code == 0 and (cli_world.user / "one" / "current").is_dir() and (cli_world.user / "two" / "current").is_dir()


def test_the_several_target_question_can_be_answered_on_the_terminal(cli_world: CliWorld) -> None:
    """Without --yes and --no-input the question is asked on standard input; yes installs, anything else declines."""
    cli_world.publish("one", "1.0.0")
    cli_world.publish("two", "1.0.0")

    declined = cli_world.cli("install", "one", "two", stdin="n\n")
    assert declined.code == 5 and not (cli_world.user / "one" / "current").exists()

    accepted = cli_world.cli("install", "one", "two", stdin="y\n")
    assert accepted.code == 0 and (cli_world.user / "one" / "current").is_dir()


def test_an_install_never_rewrites_a_path_that_cannot_be_read(cli_world: CliWorld) -> None:
    """An unreadable registry PATH fails the install (exit 3, naming the path effect) and nothing is written to the registry."""
    cli_world.publish("tool", "1.0.0", tables='\n[[path]]\nvalue = "$App"\n')
    cli_world.fake.failures["get_env"] = PermissionError("denied")

    result = cli_world.cli("install", "tool", "--json")

    assert result.code == 3, result.out + result.err
    assert "path " in result.document()["results"][0]["error"]["message"] and "denied" in result.document()["results"][0]["error"]["message"]
    assert [access for access in cli_world.fake.registry_log if access.operation != "read"] == []


def test_a_plan_is_printed_before_the_closing_line(cli_world: CliWorld) -> None:
    """The plan text comes first and `==> Done` last, so the answer is not buried under a finished-looking line."""
    cli_world.publish("tool", "1.0.0")

    result = cli_world.cli("install", "tool", "--plan")

    assert result.code == 0, result.err
    lines = result.out.splitlines()
    done = lines.index("==> Done")
    assert any("tool" in line and "1.0.0" in line for line in lines[:done]) and not any("1.0.0" in line for line in lines[done:])


def test_no_input_never_asks_even_when_standard_input_holds_an_answer(cli_world: CliWorld) -> None:
    """--no-input is exit code 5 with a structured error for the several-target question and for --purge, although stdin says yes."""
    cli_world.publish("one", "1.0.0")
    cli_world.publish("two", "1.0.0")
    assert cli_world.cli("install", "one", "--yes").code == 0

    several = cli_world.cli("install", "one", "two", "--no-input", "--json", stdin="y\ny\n")
    purge = cli_world.cli("uninstall", "one", "--purge", "--no-input", "--json", stdin="y\ny\n")

    assert several.code == 5 and several.document()["errors"][0]["code"] == "input-needed"
    assert not (cli_world.user / "two" / "current").exists()
    assert purge.code == 5 and purge.document()["results"][0]["error"]["code"] == "input-needed"
    assert (cli_world.user / "one" / "current").is_dir()


def test_yes_never_reads_standard_input(cli_world: CliWorld) -> None:
    """--yes answers every consequential question: a standard input that fails when read is never touched."""
    cli_world.publish("one", "1.0.0")
    cli_world.publish("two", "1.0.0")

    several = cli_world.cli("install", "one", "two", "--yes", stdin=None)
    purge = cli_world.cli("uninstall", "one", "--purge", "--yes", stdin=None)

    assert several.code == 0 and purge.code == 0, several.err + purge.err
    assert (cli_world.user / "two" / "current").is_dir() and not (cli_world.user / "one").exists()


def test_a_failing_target_does_not_stop_the_rest_and_the_exit_code_is_the_failure(cli_world: CliWorld) -> None:
    """The run continues past a failure: the other package is installed, the summary names the failure, exit code 2 or 3."""
    cli_world.publish("one", "1.0.0")
    cli_world.publish("two", "1.0.0", source='require = ["missing.exe"]\n')
    cli_world.publish("three", "1.0.0")

    result = cli_world.cli("install", "one", "two", "three", "--yes", "--json")

    assert result.code == 3
    assert [item["ok"] for item in result.document()["results"]] == [True, False, True]
    assert (cli_world.user / "three" / "current").is_dir() and not (cli_world.user / "two" / "current").exists()
    assert "two" in result.err + result.out


def test_switch_goes_back_to_another_local_version(cli_world: CliWorld) -> None:
    """switch activates an older local version, and a plain update does not undo that; the newer version is taken by name."""
    cli_world.publish("tool", "1.0.0")
    cli_world.publish("tool", "2.0.0")
    assert cli_world.cli("install", "tool@1.0.0").code == 0
    assert cli_world.cli("update", "tool").code == 0 and current(cli_world.user / "tool") == "2.0.0"

    result = cli_world.cli("switch", "tool", "1.0.0")

    assert result.code == 0, result.err
    assert current(cli_world.user / "tool") == "1.0.0"
    assert cli_world.cli("update", "tool").code == 0 and current(cli_world.user / "tool") == "1.0.0"
    assert cli_world.cli("update", "tool@2.0.0").code == 0 and current(cli_world.user / "tool") == "2.0.0"


def test_cleanup_removes_old_apps_only_when_asked(cli_world: CliWorld) -> None:
    """install and update leave old Apps alone; cleanup --keep 0 removes the non-current App and keeps the version directory."""
    cli_world.publish("tool", "1.0.0")
    cli_world.publish("tool", "2.0.0")
    assert cli_world.cli("install", "tool@1.0.0").code == 0
    assert cli_world.cli("update", "tool").code == 0
    package = cli_world.user / "tool"
    assert (package / "1.0.0" / "App").is_dir()

    result = cli_world.cli("cleanup", "tool", "--keep", "0")

    assert result.code == 0, result.err
    assert not (package / "1.0.0" / "App").exists() and (package / "1.0.0" / "pkg.toml").is_file()
    assert (package / "2.0.0" / "App").is_dir()


def test_cleanup_plan_names_everything_that_cleanup_deletes(cli_world: CliWorld) -> None:
    """``--plan`` lists the old App, leftover work, old logs and old registry copies, with why the rest stays, and deletes nothing."""
    # Arrange: an old App, a leftover of a crashed run, a log beyond the retention time and a registry copy nothing reads.
    cli_world.publish("tool", "1.0.0")
    cli_world.publish("tool", "2.0.0")
    assert cli_world.cli("install", "tool@1.0.0").code == 0
    assert cli_world.cli("update", "tool").code == 0
    package = cli_world.user / "tool"
    leftover, log = package / ".gupkg" / "work" / "unpack-crashed", package / ".gupkg" / "logs" / "20200101T000000Z-install.log"
    tree = cli_world.registry({}) / "trees" / ("b" * 40)
    for folder in (leftover, tree):
        folder.mkdir(parents=True)
    os.utime(leftover, (0, 0))
    log.write_text("old", encoding="utf-8")
    doomed = [package / "1.0.0" / "App", leftover, log, tree]

    # Act and assert: the plan names all of it and deletes nothing.
    planned = cli_world.cli("cleanup", "--keep", "0", "--plan")
    assert planned.code == 0, planned.err
    for line in ("remove the App of 1.0.0", "remove the leftover work folder unpack-crashed", "keep the App of 2.0.0: current",
                 f"remove 1 old log file in {log.parent}", f"remove the old registry copy {tree}"):
        assert line in planned.out
    assert all(path.exists() for path in doomed)

    # Act and assert: the run deletes what the plan named.
    assert cli_world.cli("cleanup", "--keep", "0").code == 0
    assert not any(path.exists() for path in doomed)


def test_a_root_wide_cleanup_leaves_a_busy_package_alone_but_a_named_one_fails(cli_world: CliWorld) -> None:
    """Only a cleanup that names no package skips a package another run holds; naming it is package-busy (exit 3)."""
    cli_world.publish("tool", "1.0.0")
    assert cli_world.cli("install", "tool").code == 0
    lock = lock_path(cli_world.user / "tool")
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(render_lock(Holder(424242, socket.gethostname(), "update", "2026-10-24T10:00:00", "othertoken")), encoding="utf-8")
    cli_world.fake.live_pids.add(424242)

    named = cli_world.cli("cleanup", "tool", "--json")
    sweep = cli_world.cli("cleanup", "--json")

    assert named.code == 3 and named.document()["results"][0]["error"]["code"] == "package-busy"
    assert sweep.code == 0 and sweep.document()["results"][0]["status"] == "locked"


def test_a_path_that_is_no_package_is_a_user_error_that_names_it(cli_world: CliWorld, tmp_path: Path) -> None:
    """install of a folder that is not a package is exit code 2 with a message naming the path, and nothing is created."""
    result = cli_world.cli("install", str(tmp_path / "nothing-here"), "--json")

    entry = result.document()["results"][0]
    assert result.code == 2 and entry["error"]["code"] == "not-found" and "nothing-here" in entry["error"]["message"]
    assert not (cli_world.user / "nothing-here").exists()


def test_a_populate_hook_that_needs_an_unavailable_module_fails_naming_it_and_starts_no_process(cli_world: CliWorld) -> None:
    """A hook that imports a module that is not there fails the install (exit 3) with the module's name; no process starts, nothing is installed."""
    folder = cli_world.user / "tool" / "1.0.0"
    (folder / "pkg.local").mkdir(parents=True)
    hook = "PKG_MODULE_API = 2\nimport gupkg_absent_module_for_tests\ndef populate(ctx):\n    pass\n"
    (folder / "pkg.local" / "populate.py").write_text(hook, encoding="utf-8")
    manifest = 'format = 2\n[source]\nscript = "pkg.local/populate.py"\n'
    (folder / "pkg.toml").write_text(manifest, encoding="utf-8")

    result = cli_world.cli("install", "tool", "--json")

    entry = result.document()["results"][0]
    assert result.code == 3 and entry["error"]["code"] == "hook-error" and "gupkg_absent_module_for_tests" in entry["error"]["message"]
    assert cli_world.fake.process_log == [] and not (cli_world.user / "tool" / "current").exists()


def test_a_registry_that_cannot_be_reached_is_warned_about_and_its_copy_is_used(cli_world: CliWorld) -> None:
    """update synchronises the registry first; when that fails the user is told and the cached recipe still serves."""
    cli_world.tracker("tool")
    cli_world.registry({"tool": {"versions": {"1.0.0": {"app.exe": "x"}}}})
    cli_world.announce("tool", "2.0.0")

    result = cli_world.cli("update", "tool", "--download-only")

    assert result.code == 0, result.out + result.err
    assert "could not be synchronised" in result.err and (cli_world.user / "tool" / "2.0.0" / "App").is_dir()


def test_an_update_plan_writes_nothing_and_synchronises_nothing(cli_world: CliWorld) -> None:
    """update --download-only --plan shows the look at the vendor and a skipped switch; it writes no version and syncs no registry."""
    cli_world.tracker("tool")
    cli_world.registry({"tool": {"versions": {"1.0.0": {"app.exe": "x"}}}})
    cli_world.announce("tool", "2.0.0")

    planned = cli_world.cli("update", "tool", "--download-only", "--plan")

    assert planned.code == 0, planned.out + planned.err
    assert "look for a new version at the vendor" in planned.out and "Activate (skipped)" in planned.out
    assert "synchronised" not in planned.err
    assert not (cli_world.user / "tool" / "2.0.0").exists()


def test_a_command_on_a_registry_package_that_is_not_installed_creates_no_package_folder(cli_world: CliWorld) -> None:
    """update, uninstall, verify, cleanup and link of a package only the registry knows report it and leave its folder missing."""
    cli_world.registry({"tool": {"versions": {"1.0.0": {"app.exe": "x"}}}})

    # Act: every command that cannot create a package, on the package that is not installed.
    results = [cli_world.cli(*argv) for argv in (
        ("update", "tool"), ("update", "tool", "--check-only"), ("uninstall", "tool"), ("verify", "tool"), ("cleanup", "tool"), ("link", "tool", "--unlink"),
    )]

    # Assert: each says the package is not installed, and the root holds no folder for it (not even a log folder).
    assert all("not installed" in result.out + result.err or "not-installed" in result.out + result.err for result in results)
    assert not (cli_world.user / "tool").exists()


def test_the_run_log_keeps_the_report_of_a_package_that_has_no_folder(cli_world: CliWorld) -> None:
    """A package that is not installed keeps no log of its own, so its steps and its error go to the run log."""
    cli_world.registry({"tool": {"versions": {"1.0.0": {"app.exe": "x"}}}})

    # Act: an update of a package only the registry knows, which ends with an error.
    result = cli_world.cli("update", "tool")

    # Assert: the error printed on screen is also in the run log, which is the only log of this run.
    logs = list((cli_world.user / ".gupkg" / "logs").glob("*-update-tool.log"))
    assert len(logs) == 1 and result.code != 0
    error = next(line for line in result.err.splitlines() if "not installed" in line)
    assert "ERROR: " + error.split("ERROR: ", 1)[-1] in [line.strip() for line in logs[0].read_text(encoding="utf-8").splitlines()]


def test_a_recipe_gupkg_did_not_record_is_warned_about_and_refresh_recipe_replaces_it(cli_world: CliWorld) -> None:
    """A package's recipe that differs from its registry's and has no recorded hash is kept with a warning that names
    ``--refresh-recipe``; that option replaces it, saves the old one, and the next update is quiet."""
    # Arrange: an installed package whose recipe differs from the registry's, with no recorded hash (as an older gupkg left it).
    recipe = cli_world.tracker("tool", root=cli_world.base / "scratch").joinpath("pkg.toml").read_text(encoding="utf-8")
    cli_world.publish("tool", "1.0.0")
    assert cli_world.cli("install", "tool").code == 0
    cli_world.announce("tool", "1.0.0")
    cli_world.registry({"tool": {"versions": {"1.0.0": {"app.exe": "x"}}, "tracker": recipe}})
    package = cli_world.user / "tool"
    (package / "_check_updates").mkdir()
    (package / "_check_updates" / "pkg.toml").write_text(recipe + "# an older copy\n", encoding="utf-8")

    # Act: update, update with the option the warning names, and update again.
    warned = cli_world.cli("update", "tool")
    refreshed = cli_world.cli("update", "tool", "--refresh-recipe")
    quiet = cli_world.cli("update", "tool")

    # Assert: the warning names the command; the option puts the registry's recipe in place and saves the old one.
    assert warned.code == 0 and "`gupkg update tool --refresh-recipe` replaces it" in warned.err
    assert refreshed.code == 0 and "replaced the package's update recipe" in refreshed.out
    assert (package / "_check_updates" / "pkg.toml").read_text(encoding="utf-8") == recipe
    saved = [path.read_text(encoding="utf-8") for path in (package / ".gupkg" / "recipes").glob("*/pkg.toml")]
    assert saved == [recipe + "# an older copy\n"]
    assert quiet.code == 0 and "--refresh-recipe" not in quiet.out + quiet.err
