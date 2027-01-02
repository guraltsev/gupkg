"""Cover what gupkg does with a package of which nobody can say which version is in use: nothing is deleted, and the way back works.

Behaviour covered: a lost ``current`` beside every state that an installation, an uninstall and an older gupkg leave; the file that tells an
uninstalled package from one that lost its ``current``, and who writes and deletes it; the commands that the messages name; a ``cleanup`` of the
whole root, which goes on with the other packages.

Real: the command line, the engine and the folders. Mocked: ``FakeSystem`` with its network. Out of scope: a ``current`` that cannot be read or is
a folder (``test_cli_backup.py``, ``test_catalog_security.py``).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path

import pytest

from tests.support.cli import CliWorld
from tests.support.engine import BASE_URL, zip_bytes

pytestmark = pytest.mark.unit

# A shim, so that the install record has something in it.
SHIM = '[[shim]]\nname = "tool"\ntarget = "$App/app.exe"\n'


def write(world: CliWorld, name: str = "tool", versions: tuple[str, ...] = ("1.0", "2.0"), more: str = "", mode: str = "user") -> Path:
    """Write versions with an address and a checksum, which ``cleanup --keep 0`` deletes when they are not active; return the package."""
    package = world.root(mode) / name
    for version in versions:
        data, url = zip_bytes({"app.exe": f"{name} {version}"}), f"{BASE_URL}/{name}-{version}.zip"
        world.fake.add_url(url, data)
        (package / version).mkdir(parents=True)
        text = f'format = 2\n[source]\ndownload_url = "{url}"\nsha256 = "{hashlib.sha256(data).hexdigest()}"\n{more}'
        (package / version / "pkg.toml").write_text(text, encoding="utf-8")
    return package


def install(world: CliWorld, *names: str) -> None:
    """Install packages or versions one after the other."""
    for name in names:
        found = world.cli("install", name)
        assert found.code == 0, found.err


def apps(package: Path) -> list[str]:
    """Return the versions that have an ``App``."""
    return sorted(path.parent.name for path in package.glob("*/App") if path.parent.name != "current")


def marker(package: Path) -> Path:
    """Return the file that says that the package is not installed."""
    return package / ".gupkg" / "state" / "uninstalled"


def snapshot(folder: Path) -> dict[str, bytes]:
    """Return every file below *folder* without the logs."""
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in folder.rglob("*") if path.is_file() and "logs" not in path.parts}


@pytest.mark.parametrize(("left", "words"), [
    pytest.param("record", "nothing says that the package was uninstalled", id="record-without-effects"),
    pytest.param("effects", "the install record says that the package is installed", id="record-with-effects"),
    pytest.param("receipt", "so is the install record", id="receipt-alone"),
    pytest.param("log", "so is the install record", id="log-alone"),
    pytest.param("old-marker", "nothing says that the package was uninstalled", id="marker-older-than-the-record"),
])
def test_nothing_is_deleted_when_current_is_lost_and_both_commands_settle_it(cli_world: CliWorld, tmp_path: Path, left: str, words: str) -> None:
    """The ``App`` that is in use looks like any other then; ``install`` is for a package that is used, ``uninstall`` for one that is not."""
    package, backup = write(cli_world, more=SHIM if left == "effects" else ""), tmp_path / "backup"
    backup.mkdir()
    assert cli_world.cli("source", "add", "backup", str(backup)).code == 0
    install(cli_world, "tool@1.0", "tool@2.0")
    (package / "current").rmdir()
    if left in ("receipt", "log"):
        (package / ".gupkg" / "package.toml").unlink()
        for path in [*package.glob("*/App.info")] if left == "log" else [package / ".gupkg" / "logs"]:
            shutil.rmtree(path) if path.is_dir() else path.unlink()
    if left == "old-marker":
        marker(package).parent.mkdir(exist_ok=True)
        marker(package).touch()
        os.utime(marker(package), (1, 1))

    for command in (("cleanup", "tool", "--keep", "0"), ("pkg", "backup", "tool", "--to", "backup", "--move")):
        refused = cli_world.cli(*command)
        assert refused.code == 2 and words in refused.err and "gupkg install tool@VERSION" in refused.err and "gupkg uninstall tool" in refused.err
        assert apps(package) == ["1.0", "2.0"]

    before = snapshot(package)
    assert cli_world.cli("uninstall", "tool").code == 0 and apps(package) == ["1.0", "2.0"]
    changed = {name for name, data in snapshot(package).items() if before.get(name) != data}
    assert changed <= {".gupkg/package.toml", ".gupkg/state/uninstalled"} and marker(package).is_file()
    # Without a receipt nobody knows whether the files were changed, which keeps them for another reason.
    assert cli_world.cli("cleanup", "tool", "--keep", "0").code == 0 and apps(package) == (["1.0", "2.0"] if left == "log" else [])


@pytest.mark.parametrize("left", ["effects", "nothing"], ids=str)
def test_every_reading_command_says_the_same_about_a_lost_current(cli_world: CliWorld, left: str) -> None:
    """Shims on the machine prove that the package is installed, so it needs repair; without them it may as well be what gupkg 1.1.29 uninstalled."""
    package = write(cli_world, more=SHIM if left == "effects" else "")
    install(cli_world, "tool@1.0")
    # The older gupkg left the record without effects, and no note.
    if left == "effects":
        (package / "current").rmdir()
    else:
        assert cli_world.cli("uninstall", "tool").code == 0
        marker(package).unlink()

    texts = [cli_world.cli(*words) for words in (("list",), ("info", "tool"), ("verify", "tool"))]
    (row,) = json.loads(cli_world.cli("list", "--json").out)["packages"]

    assert all('"current" is missing' in text.out or "`current` is missing" in text.out + text.err for text in texts[1:]), texts
    both = ("gupkg install tool@VERSION", "gupkg uninstall tool")
    if left == "effects":
        assert row["status"] == "broken" and row["problems"] and "maybe_installed" not in row and [item.code for item in texts] == [0, 0, 3]
        assert "broken" in texts[0].out and all(word in texts[2].out + texts[2].err for word in both)
        return
    assert row["status"] == "local" and row["problems"] == [] and [item.code for item in texts] == [0, 0, 0]
    assert all("not known whether it is installed" in text.out and all(word in text.out for word in both) for text in texts), texts

    # Both ways settle it.
    assert cli_world.cli("uninstall", "tool").code == 0 and "not known" not in cli_world.cli("list").out
    marker(package).unlink()
    install(cli_world, "tool@1.0")
    assert "not known" not in cli_world.cli("list").out


@pytest.mark.parametrize(("case", "command"), [("one", None), ("two", "gupkg install tool@VERSION"), ("own", "gupkg install tool@1.0.local.1"), ("newer-in-source", None)], ids=str)
def test_the_list_says_when_a_repair_needs_a_choice_of_version(cli_world: CliWorld, case: str, command: str | None) -> None:
    """The manager repairs by itself only a package whose install takes its one local version, which comes before a newer one of a source."""
    if case == "newer-in-source":
        package = cli_world.publish("tool", "1.0").parent
        install(cli_world, "tool")
        cli_world.registry({"tool": {"versions": {"1.0": {"app.exe": "x"}, "2.0": {"app.exe": "newer"}}}})
    else:
        versions = {"one": ("1.0",), "two": ("1.0", "2.0"), "own": ("1.0.local.1",)}[case]
        package = write(cli_world, versions=versions, more=SHIM)
        install(cli_world, f"tool@{versions[0]}")
    (healthy,) = json.loads(cli_world.cli("list", "--json").out)["packages"]
    (package / "current").rmdir()

    (row,) = json.loads(cli_world.cli("list", "--json").out)["packages"]

    assert "way_back" not in healthy and healthy["status"] in ("installed", "outdated")
    assert (row.get("way_back") is None) if command is None else command in row["way_back"]
    # What the manager would run.
    assert ("switch current to 1.0" in cli_world.cli("install", "tool", "--plan").out) is (command is None)


@pytest.mark.parametrize("before", ["never-installed", "uninstalled"], ids=str)
@pytest.mark.parametrize("command", [
    ("link", "tool", "--unlink"), ("install", "tool@1.0"), ("update", "tool", "--download-only"), ("verify", "tool"), ("cleanup", "tool"),
], ids=lambda words: words[0])
def test_a_package_that_is_not_installed_stays_known_as_such(
    cli_world: CliWorld, monkeypatch: pytest.MonkeyPatch, command: tuple[str, ...], before: str,
) -> None:
    """A note of a link, a download and an installation that failed leave a record, a receipt or a log too; they make no package look lost."""
    package = write(cli_world)
    if before == "uninstalled":
        install(cli_world, "tool@1.0")
        assert cli_world.cli("uninstall", "tool").code == 0
    else:
        for version in ("1.0", "2.0"):
            (package / version / "App").mkdir()
            (package / version / "App" / "app.exe").write_text("put there by hand", encoding="utf-8")
    if command[0] == "install":
        cli_world.fake.failures["create_junction"] = OSError("no junction today")

    code = cli_world.cli(*command).code
    cli_world.fake.failures.clear()

    assert (code != 0) is (command[0] == "install") and not (package / "current").exists()
    found = cli_world.cli("cleanup", "tool")
    assert found.code == 0, found.err


def test_the_note_is_deleted_before_current_is_made_and_written_after_it_is_gone(cli_world: CliWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """A run that is stopped in between leaves a package that nothing is deleted of."""
    package, seen = write(cli_world), []
    create, remove = cli_world.fake.create_junction, cli_world.fake.remove_link
    monkeypatch.setattr(cli_world.fake, "create_junction", lambda link, target: (seen.append(("create", marker(package).exists())), create(link, target)))
    monkeypatch.setattr(cli_world.fake, "remove_link", lambda link: (seen.append(("remove", marker(package).exists())), remove(link)))

    install(cli_world, "tool@1.0")
    assert cli_world.cli("uninstall", "tool").code == 0 and marker(package).is_file()
    install(cli_world, "tool@1.0")

    assert set(seen) == {("create", False), ("remove", False)} and not marker(package).exists()


@pytest.mark.parametrize("name", ["tool", "gupkg"], ids=str)
def test_a_note_that_cannot_be_deleted_or_written_stops_neither_an_installation_nor_gupkg(cli_world: CliWorld, name: str) -> None:
    """It is outdated by the new install record, so a ``current`` that is lost later is noticed all the same."""
    package = write(cli_world, name)
    marker(package).mkdir(parents=True)
    (marker(package) / "in the way").write_text("x", encoding="utf-8")

    install(cli_world, f"{name}@1.0", f"{name}@2.0")
    (package / "current").rmdir()

    assert cli_world.cli("cleanup", name, "--keep", "0").code == 2 and apps(package) == ["1.0", "2.0"]
    removed = cli_world.cli("uninstall", name)
    assert removed.code == 0 and "that could not be noted" in removed.err


def test_an_uninstall_that_left_something_is_to_be_run_again(cli_world: CliWorld) -> None:
    """Its effects stay in the record, so the package is not noted as uninstalled, and the message names that command too."""
    package = write(cli_world, more='[[env]]\nname = "TOOL_HOME"\nvalue = "$App"\n')
    install(cli_world, "tool@1.0")
    cli_world.fake.failures["delete_env"] = OSError("locked")
    assert cli_world.cli("uninstall", "tool").code == 3 and not marker(package).exists()
    cli_world.fake.failures.clear()

    refused = cli_world.cli("cleanup", "tool")
    assert refused.code == 2 and "`gupkg uninstall tool`" in refused.err

    assert cli_world.cli("uninstall", "tool").code == 0 and cli_world.cli("cleanup", "tool").code == 0


def test_a_current_that_leads_to_a_deleted_version_is_repaired_by_the_command_that_is_named(cli_world: CliWorld) -> None:
    """Every command that stops at it says what is wrong, and names the one version that is left."""
    package = write(cli_world, more=SHIM)
    install(cli_world, "tool@1.0", "tool@2.0")
    shutil.rmtree(package / "2.0")

    for command in (("verify", "tool"), ("verify", "tool", "--fix"), ("update", "tool"), ("switch", "tool", "1.0"), ("cleanup", "tool")):
        text = cli_world.cli(*command).err
        assert f'"current" target is missing: {package / "2.0"}' in text and "`gupkg install tool@1.0`" in text and "--fix" not in text, command
    install(cli_world, "tool@1.0")

    assert cli_world.cli("verify", "tool").code == 0 and cli_world.cli("cleanup", "tool").code == 0


@pytest.mark.parametrize("plan", [(), ("--plan",)], ids=["run", "plan"])
def test_a_cleanup_of_the_root_names_what_it_leaves_alone_in_one_line_and_goes_on(cli_elevated_world: CliWorld, plan: tuple[str, ...]) -> None:
    """An older gupkg left every uninstalled package without the note; that is no failure of the run."""
    world = cli_elevated_world
    lost = [write(world, f"lost{number}", mode="system") for number in range(3)]
    good = write(world, "zlib", mode="system")
    install(world, *(f"{package.name}@{version}" for package in (*lost, good) for version in ("1.0", "2.0")))
    for package in lost:
        (package / "current").rmdir()

    said = world.cli("cleanup", "--keep", "0", "--yes", *plan)

    assert said.code == 0 and said.err == ""
    assert [line.strip() for line in said.out.splitlines() if "lost0" in line and "lost2" in line] == [
        "Left alone: not known which version is in use, see `gupkg cleanup NAME` (3): lost0, lost1, lost2"]
    assert all(apps(package) == ["1.0", "2.0"] for package in lost) and apps(good) == (["1.0", "2.0"] if plan else ["2.0"])
