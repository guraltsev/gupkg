"""Cover where a definition and the files of a version come from, and the ways to choose it (issue 041 sections 4 to 6).

Behaviour covered: ``info`` names the origin of ``pkg.toml`` and an edit of it; ``install --refresh-definition`` takes a correction, never
over an edit, and never one for another version of the program; ``update`` names a correction and applies none; ``--from`` and ``link``
limit new versions to one source; ``pkg log`` and ``verify --against`` compare files with a published list; such a list vouches for a
download that has no hash or that the vendor packed again, and for nothing else.

Real: the command line, the engine, the settings and, in the ``process`` test, the bundled 7-Zip. Mocked: ``FakeSystem`` and the vendor.
Out of scope: the list of sources itself (``test_cli_source.py``).
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from tests.support.cli import CliWorld
from tests.support.engine import BASE_URL

# The parts of a recipe before and after the shortcut that the tests correct.
_RECIPE = f"""format = 2
description = "a tracked package"
[track]
provider = "json"
check_url = "{BASE_URL}/tool-latest.json"
version = "$.version"
[source]
download_url = "{BASE_URL}/tool-${{version}}.zip"
"""
_CHECKSUM = '[source.checksum]\nsidecar = "${download_url}.sha256"\n'
_SHORTCUT = '[[shortcut]]\nname = "Tool"\ntarget = "$App/{}"\n'


def run(world: CliWorld, *words: str, code: int = 0) -> str:
    """Run a command that must end with *code* and return everything it printed."""
    result = world.cli(*words)
    assert result.code == code, result.out + result.err
    return result.out + result.err


def publish_recipe(world: CliWorld, target: str, *, revision: str = "a" * 40, checksum: bool = True) -> Path:
    """Publish the recipe of the tool, whose shortcut starts *target*, and return the package folder in the repository's tree."""
    text = _RECIPE + (_CHECKSUM if checksum else "") + _SHORTCUT.format(target)
    return world.registry({"tool": {"tracker": text}}, revision=revision) / "trees" / revision / "pkgs" / "tool"


def publish_list(folder: Path, version: str, files: dict[str, str]) -> None:
    """Put a published list of *files* (path to content) beside the recipe."""
    (folder / version).mkdir()
    lines = [f"{hashlib.sha256(content.encode()).hexdigest()} *{name}\n" for name, content in files.items()]
    (folder / version / "App.files").write_text("".join(lines), encoding="utf-8")


def decision(world: CliWorld) -> str:
    """Return how the download of the active version was verified."""
    return world.cli("info", "tool", "--json").document()["packages"][0]["checksum"]["decision"]


@pytest.mark.unit
def test_a_correction_of_the_definition_is_named_by_update_and_taken_on_request(cli_world: CliWorld) -> None:
    """The recipe gets another shortcut: ``update`` says so and changes nothing; the command applies it and keeps the old file."""
    # Arrange: version 1.0 from the recipe, whose shortcut is then corrected.
    publish_recipe(cli_world, "app.exe")
    cli_world.announce("tool", "1.0", members={"app.exe": "x", "gui.exe": "y"})
    run(cli_world, "install", "tool")
    definition = cli_world.user / "tool" / "1.0" / "pkg.toml"
    before = definition.read_bytes()
    assert "definition: from the recipe in main" in run(cli_world, "info", "tool")
    publish_recipe(cli_world, "gui.exe", revision="b" * 40)

    # Act and assert: update names it only.
    assert "install tool --refresh-definition" in run(cli_world, "update", "tool")
    assert definition.read_bytes() == before

    # Act and assert: the command writes it, and the next look has nothing to say.
    run(cli_world, "install", "tool", "--refresh-definition")
    assert "gui.exe" in definition.read_text(encoding="utf-8")
    assert [path.read_bytes() for path in (cli_world.user / "tool" / ".gupkg" / "replaced").rglob("pkg.toml")] == [before]
    assert "edited here" not in run(cli_world, "info", "tool") and "refresh-definition" not in run(cli_world, "update", "tool")


@pytest.mark.unit
def test_an_edited_definition_is_kept_unless_the_edit_is_given_up(cli_world: CliWorld) -> None:
    """``info`` shows the edit, and only ``--discard-edits`` replaces it."""
    # Arrange: an edited definition and a correction.
    publish_recipe(cli_world, "app.exe")
    cli_world.announce("tool", "1.0", members={"app.exe": "x", "gui.exe": "y"})
    run(cli_world, "install", "tool")
    definition = cli_world.user / "tool" / "1.0" / "pkg.toml"
    definition.write_text(definition.read_text(encoding="utf-8").replace('"Tool"', '"Mine"'), encoding="utf-8")
    publish_recipe(cli_world, "gui.exe", revision="b" * 40)

    assert "edited here" in run(cli_world, "info", "tool")
    assert "--discard-edits" in run(cli_world, "install", "tool", "--refresh-definition", code=2)
    assert '"Mine"' in definition.read_text(encoding="utf-8")

    run(cli_world, "install", "tool", "--refresh-definition", "--discard-edits")
    assert '"Mine"' not in definition.read_text(encoding="utf-8")


@pytest.mark.unit
def test_a_correction_for_a_newer_program_is_refused(cli_world: CliWorld) -> None:
    """A shortcut to a file that this version does not have is no correction of it."""
    publish_recipe(cli_world, "app.exe")
    cli_world.announce("tool", "1.0")
    run(cli_world, "install", "tool")
    before = (cli_world.user / "tool" / "1.0" / "pkg.toml").read_bytes()
    publish_recipe(cli_world, "new.exe", revision="b" * 40)

    assert "is for a newer version" in run(cli_world, "install", "tool", "--refresh-definition", code=2)
    assert (cli_world.user / "tool" / "1.0" / "pkg.toml").read_bytes() == before


@pytest.mark.process
def test_one_source_can_be_chosen_for_a_run_or_for_good(cli_world: CliWorld, tmp_path: Path) -> None:
    """The vendor has 3.0 and a folder 2.0: ``--from`` and ``link`` take 2.0, and without them 3.0 is taken."""
    # Arrange: 2.0 is in the folder, 1.0 is active.
    publish_recipe(cli_world, "app.exe")
    cli_world.announce("tool", "2.0")
    run(cli_world, "install", "tool")
    run(cli_world, "source", "add", "games", str(tmp_path / "Games"))
    run(cli_world, "pkg", "pack", "tool", "-o", "games")
    assert "in source games: 2.0" in run(cli_world, "info", "tool")
    run(cli_world, "uninstall", "tool", "--purge", "--yes")
    cli_world.announce("tool", "3.0")
    current = cli_world.user / "tool" / "current" / "App" / "app.exe"

    # Act and assert: once, then for good, then from all again.
    run(cli_world, "install", "tool", "--from", "games")
    assert current.read_text(encoding="utf-8") == "tool 2.0\n"
    run(cli_world, "link", "tool", "games")
    run(cli_world, "update", "tool")
    assert current.read_text(encoding="utf-8") == "tool 2.0\n"
    run(cli_world, "link", "tool")
    run(cli_world, "update", "tool")
    assert current.read_text(encoding="utf-8") == "tool 3.0\n"
    assert "there is no source 'nobody'" in run(cli_world, "update", "tool", "--from", "nobody", code=2)


@pytest.mark.unit
def test_an_app_is_compared_with_a_list_that_somebody_gave_out(cli_world: CliWorld, tmp_path: Path) -> None:
    """``pkg log`` writes the list; ``verify --against`` counts correct, changed and unlisted files and changes nothing."""
    # Arrange: the list of a good App.
    cli_world.publish("tool", "1.0", members={"app.exe": "x", "sub/lib.dll": "y"})
    run(cli_world, "install", "tool")
    listed = tmp_path / "tool.sha256"
    run(cli_world, "pkg", "log", "tool", "-o", str(listed))
    assert "2 files correct, 0 differ" in run(cli_world, "verify", "tool", "--against", str(listed))

    # Act: one file changes and one is added.
    app = cli_world.user / "tool" / "1.0" / "App"
    (app / "app.exe").write_text("z", encoding="utf-8")
    (app / "added.dll").write_text("z", encoding="utf-8")

    said = run(cli_world, "verify", "tool", "--against", str(listed), code=3)
    assert "1 files correct, 1 differ, 0 missing, 1 not in the log" in said and "app.exe" in said
    assert "differs from its file list" in run(cli_world, "pkg", "log", "tool", code=2)
    listed.write_text("", encoding="utf-8")
    assert "names no file" in run(cli_world, "verify", "tool", "--against", str(listed), code=2)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("listed", "expected"),
    [
        pytest.param({"app.exe": "x", "lib.dll": "y"}, "verified-files", id="all-match"),
        pytest.param({"app.exe": "x"}, "skipped-setting", id="one-unlisted"),
        pytest.param({"app.exe": "x", "lib.dll": "other"}, "skipped-setting", id="one-differs"),
    ],
)
def test_a_published_list_vouches_for_a_download_without_a_hash(cli_world: CliWorld, listed: dict[str, str], expected: str) -> None:
    """Only a list that names every file, each with its hash, makes the install verified; otherwise the setting decides as before."""
    publish_list(publish_recipe(cli_world, "app.exe", checksum=False), "1.0", listed)
    cli_world.announce("tool", "1.0", sidecar=False, members={"app.exe": "x", "lib.dll": "y"})

    run(cli_world, "install", "tool")

    assert decision(cli_world) == expected


@pytest.mark.unit
@pytest.mark.parametrize(("content", "code"), [pytest.param("x", 0, id="same-files"), pytest.param("evil", 3, id="other-files")])
def test_a_download_that_was_packed_again_needs_the_same_files(cli_world: CliWorld, content: str, code: int) -> None:
    """The recorded SHA-256 no longer fits: the same files install with a note, any other file is refused as before; neither archive is kept."""
    # Arrange: the sidecar has the hash of the first archive; the vendor then serves another one.
    publish_list(publish_recipe(cli_world, "app.exe"), "1.0", {"app.exe": "x", "lib.dll": "y"})
    first = cli_world.announce("tool", "1.0", members={"app.exe": "x", "lib.dll": "y"})
    second = cli_world.announce("tool", "1.0", sidecar=False, members={"lib.dll": "y", "app.exe": content})
    assert first != second
    run(cli_world, "settings", "set", "install.keep_sources", "root")

    said = run(cli_world, "install", "tool", code=code)

    assert (cli_world.user / "tool" / "current").exists() is (code == 0) and not (cli_world.user / "tool" / "1.0" / "src").exists()
    assert ("tool-1.0.zip was not kept: the vendor packed it again" in " ".join(said.split())) is (code == 0)
    assert ("packed the download again" if code == 0 else "the vendor changed the file") in said
