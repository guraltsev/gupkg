"""Cover sources (issue 041): one ordered list of repositories and folders, and versions copied to a folder and taken from it.

Behaviour covered: ``gupkg source`` edits the list, keeps the comments and the older settings file, and refuses a folder in a root; a
version copied to a source installs in an empty root without a vendor, straight from the source; the order of the sources decides
between equal versions; a damaged copy falls through to the next source; files that the root misses come from a source with the same
ones; ``cleanup`` drops an ``App`` that a source has; other files under one version are refused; an unplugged source is named with the
version it held; the vendor's lower number is taken only by name.

Real: the command line, the settings files, the engine and, in the ``process`` tests, the bundled 7-Zip. Mocked: ``FakeSystem``.
Out of scope: stores in the layout of gupkg 1.1.21 (``test_cli_stores.py``) and large archives.
"""

from __future__ import annotations

import shutil
import tomllib
from pathlib import Path

import pytest

from tests.support.cli import CliWorld


def settings_text(world: CliWorld, mode: str = "user") -> str:
    """Return the settings file of the root."""
    return (world.root(mode) / ".gupkg" / "settings.toml").read_text(encoding="utf-8")


def run(world: CliWorld, *words: str, code: int = 0) -> str:
    """Run a command that must end with *code* and return everything it printed."""
    result = world.cli(*words)
    assert result.code == code, result.out + result.err
    return result.out + result.err


def text_of(world: CliWorld) -> str:
    """Return the program of the active version of the tool."""
    return (world.user / "tool" / "current" / "App" / "app.exe").read_text(encoding="utf-8")


def lose_root(world: CliWorld) -> None:
    """Delete the package from the root and everything from the vendor, as a new machine without a network has it."""
    run(world, "uninstall", "tool", "--purge", "--yes")
    world.fake.urls.clear()


@pytest.mark.unit
def test_the_list_is_edited_in_order_and_the_rest_of_the_settings_stays(cli_world: CliWorld, tmp_path: Path) -> None:
    """Registries and stores of an older settings file become one list; comments stay and the old file is kept."""
    # Arrange: a settings file of schema 5 with a comment, a store and a registry.
    file = cli_world.user / ".gupkg" / "settings.toml"
    file.parent.mkdir(parents=True, exist_ok=True)
    before = (
        "# mine\nschema = 5\n\n[store]\npaths = ['D:\\Game Store']\n\n[logs]\nkeep_runs = 7 # few\n\n"
        '[[registry]]\nname = "main"\nsource = "https://example.org/main.zip"\n'
    )
    file.write_text(before, encoding="utf-8")

    # Act: add one at the end, move it to the front, rename it, and drop the old store.
    shown = run(cli_world, "source", "add", "backup", str(tmp_path / "Backup"))
    run(cli_world, "source", "move", "backup", "--first")
    run(cli_world, "source", "rename", "backup", "vault")
    run(cli_world, "source", "remove", "Game-Store")

    # Assert: the list, everything else, and the way back to an older gupkg.
    data = tomllib.loads(settings_text(cli_world))
    assert data["schema"] == 6 and [item["name"] for item in data["source"]] == ["vault", "main"]
    assert "# mine" in settings_text(cli_world) and "keep_runs = 7 # few" in settings_text(cli_world) and "registry" not in data and "store" not in data
    assert (file.parent / "settings.schema5.toml").read_text(encoding="utf-8") == before and "schema5" in shown
    assert (tmp_path / "Backup").is_dir()
    listed = cli_world.cli("source", "list", "--json").document()["sources"]
    assert [(item["name"], item["kind"]) for item in listed] == [("vault", "folder"), ("main", "repository")]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("words", "message"),
    [
        pytest.param(("add", "main", "https://example.org/x.zip"), "already configured", id="name-taken"),
        pytest.param(("add", "inside", "{root}\\backup"), "inside the root", id="inside-the-root"),
        pytest.param(("add", "bad name", "https://example.org/x.zip"), "must be a name", id="bad-name"),
        pytest.param(("remove", "nobody"), "there is no source 'nobody'", id="unknown"),
        pytest.param(("rename", "main", "other"), "is a repository", id="rename-repository"),
    ],
)
def test_a_refused_edit_changes_no_settings(cli_world: CliWorld, words: tuple[str, ...], message: str) -> None:
    """The reason is said and no settings file is written."""
    said = run(cli_world, "source", *(word.replace("{root}", str(cli_world.user)) for word in words), code=2)

    assert message in said and not (cli_world.user / ".gupkg" / "settings.toml").exists()


@pytest.mark.process
def test_a_copy_in_a_source_restores_a_package_without_vendor_and_without_a_local_copy_of_the_archive(cli_world: CliWorld, tmp_path: Path) -> None:
    """Copy the active and the packed version to a drive, lose the root, and install both from there; the source is only read."""
    # Arrange: two versions, the older one packed, and a source.
    cli_world.publish("tool", "1.0")
    run(cli_world, "install", "tool")
    cli_world.publish("tool", "2.0")
    run(cli_world, "update", "tool@2.0")
    assert "gupkg source add backup" in run(cli_world, "pkg", "pack", "tool")
    run(cli_world, "source", "add", "backup", str(tmp_path / "Backup"))

    # Act: copy, copy again (nothing to do), and start over.
    assert "copied 1.0, 2.0 to backup" in run(cli_world, "pkg", "pack", "tool", "-o", "backup")
    assert "already in backup" in run(cli_world, "pkg", "pack", "tool", "-o", "backup")
    held = sorted(path.relative_to(tmp_path / "Backup").as_posix() for path in (tmp_path / "Backup").rglob("App.*"))
    lose_root(cli_world)
    run(cli_world, "install", "tool")
    newest = text_of(cli_world)
    run(cli_world, "install", "tool@1.0", "--yes")

    # Assert: both came back, the source still has everything, and no archive was copied into the root.
    assert newest == "tool 2.0\n" and text_of(cli_world) == "tool 1.0\n"
    assert held == [f"tool/{version}/{name}" for version in ("1.0", "2.0") for name in ("App.7z", "App.certificate", "App.files")]
    assert sorted(path.relative_to(tmp_path / "Backup").as_posix() for path in (tmp_path / "Backup").rglob("App.*")) == held
    assert not list(cli_world.user.rglob("App.7z"))


@pytest.mark.process
def test_a_damaged_copy_falls_through_to_the_next_source(cli_world: CliWorld, tmp_path: Path) -> None:
    """The first source counts first; when its archive is damaged the same version of the second one is installed."""
    # Arrange: both sources have version 1.0; the first one's archive is cut.
    cli_world.publish("tool", "1.0")
    run(cli_world, "install", "tool")
    for name in ("first", "second"):
        run(cli_world, "source", "add", name, str(tmp_path / name))
        run(cli_world, "pkg", "pack", "tool", "-o", name)
    archive = tmp_path / "first" / "tool" / "1.0" / "App.7z"
    archive.write_bytes(archive.read_bytes()[:-20])
    lose_root(cli_world)

    said = run(cli_world, "install", "tool")

    assert text_of(cli_world) == "tool 1.0\n" and str(tmp_path / "second") in said


@pytest.mark.process
def test_files_that_the_root_misses_come_from_a_source_and_cleanup_relies_on_it(cli_world: CliWorld, tmp_path: Path) -> None:
    """A version that nobody could download again is dropped by ``cleanup`` once a source has it, and comes back from there."""
    # Arrange: an old version that is shipped, so it has no address, and its copy in a source.
    cli_world.publish_shipped("tool", "1.0", files={"app.exe": "old"})
    run(cli_world, "install", "tool")
    cli_world.publish("tool", "2.0")
    run(cli_world, "update", "tool@2.0")
    run(cli_world, "cleanup", "tool", "--keep", "0")
    old = cli_world.user / "tool" / "1.0" / "App"
    assert old.is_dir()
    run(cli_world, "source", "add", "backup", str(tmp_path / "Backup"))
    run(cli_world, "pkg", "pack", "tool@1.0", "-o", "backup")

    # Act and assert: now it goes, and switching back takes it from the source.
    run(cli_world, "cleanup", "tool", "--keep", "0")
    assert not old.exists()
    run(cli_world, "switch", "tool", "1.0")
    assert text_of(cli_world) == "old"


@pytest.mark.process
def test_other_files_under_the_same_version_are_refused_and_can_have_a_number_of_their_own(cli_world: CliWorld, tmp_path: Path) -> None:
    """A modded copy never replaces the original; under ``--as`` it is a version that only its name brings back."""
    # Arrange: the original is in the source; then the program is changed on purpose.
    cli_world.publish("tool", "1.0")
    run(cli_world, "install", "tool")
    run(cli_world, "source", "add", "backup", str(tmp_path / "Backup"))
    run(cli_world, "pkg", "pack", "tool", "-o", "backup")
    (cli_world.user / "tool" / "1.0" / "App" / "app.exe").write_text("modded", encoding="utf-8")
    run(cli_world, "pkg", "accept", "tool")

    # Act: refused under the same number, accepted under another one.
    assert "--as 1.0.local.1" in run(cli_world, "pkg", "pack", "tool", "-o", "backup", code=3)
    run(cli_world, "pkg", "pack", "tool@1.0", "-o", "backup", "--as", "1.0.local.1")

    # Assert: a bare name takes the original, the full name the modded one.
    lose_root(cli_world)
    run(cli_world, "install", "tool")
    original = text_of(cli_world)
    run(cli_world, "install", "tool@1.0.local.1")
    assert original == "tool 1.0\n" and text_of(cli_world) == "modded"


@pytest.mark.process
def test_an_unplugged_source_is_named_with_the_version_that_it_held(cli_world: CliWorld, tmp_path: Path) -> None:
    """``update`` does not say "up to date" and leave the user to wonder where the newer version went."""
    # Arrange: version 2.0 is only in the source, which was read once and is then gone.
    cli_world.publish("tool", "1.0")
    run(cli_world, "install", "tool")
    cli_world.publish("tool", "2.0")
    run(cli_world, "install", "tool@2.0")
    run(cli_world, "source", "add", "games", str(tmp_path / "Games"))
    run(cli_world, "pkg", "pack", "tool@2.0", "-o", "games")
    run(cli_world, "source", "sync", "games")
    run(cli_world, "install", "tool@1.0", "--yes")
    shutil.rmtree(cli_world.user / "tool" / "2.0")
    (cli_world.user / "tool" / ".gupkg" / "hold.toml").unlink(missing_ok=True)
    (tmp_path / "Games").rename(tmp_path / "Unplugged")

    assert "2.0 is in games, which is not connected" in run(cli_world, "update", "tool")
    assert "it had 2.0" in run(cli_world, "install", "tool@3.0", code=2)
    assert "(not connected)" in run(cli_world, "source", "status")


@pytest.mark.unit
def test_a_lower_number_of_the_vendor_is_taken_only_by_name(cli_world: CliWorld) -> None:
    """A vendor that numbers anew (2024.1, then 5.0) is no update; the command that takes it is named and works."""
    # Arrange: 2024.1 is active and the vendor offers 5.0.
    cli_world.publish("tool", "2024.1")
    run(cli_world, "install", "tool")
    cli_world.tracker("tool")
    cli_world.announce("tool", "5.0")

    said = run(cli_world, "update", "tool")
    assert "gupkg install tool@5.0" in said and text_of(cli_world) == "tool 2024.1\n"

    run(cli_world, "install", "tool@5.0", "--yes")
    assert text_of(cli_world) == "tool 5.0\n"
