"""Cover what goes wrong around sources: damaged and incomplete copies, folders that others can change, broken links and failed first installs.

Behaviour covered: a source never replaces gupkg itself; an elevated run takes no definition from a folder that standard users can
change; ``cleanup`` relies on a copy only after reading it; ``pack -o`` completes a copy that has no archive; a damaged copy falls
through to the next one; a link to a source that is gone or not connected is an error; a failed first install leaves nothing that
blocks the next one; a bad published list or definition is a message and no crash.

Real: the command line, the engine and, in the ``process`` tests, the bundled 7-Zip. Mocked: ``FakeSystem`` and the vendor.
Out of scope: the normal use of sources (``test_cli_source.py``, ``test_cli_provenance.py``).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.support.cli import CliWorld, write_old_store
from tests.support.engine import BASE_URL

# A recipe with a checksum from a sidecar file.
_RECIPE = f"""format = 2
description = "a tracked package"
[track]
provider = "json"
check_url = "{BASE_URL}/tool-latest.json"
version = "$.version"
[source]
download_url = "{BASE_URL}/tool-${{version}}.zip"
[source.checksum]
sidecar = "${{download_url}}.sha256"
"""


def run(world: CliWorld, *words: str, code: int = 0) -> str:
    """Run a command that must end with *code* and return everything it printed."""
    result = world.cli(*words)
    assert result.code == code, result.out + result.err
    return result.out + result.err


def text_of(world: CliWorld, name: str = "tool", mode: str = "user") -> str:
    """Return the program of the active version."""
    return (world.root(mode) / name / "current" / "App" / "app.exe").read_text(encoding="utf-8")


def left_behind(world: CliWorld) -> list[str]:
    """Return what the package folder of the tool holds; ``.gupkg`` alone has the log of a failed run and is no package."""
    return sorted(item.name for item in (world.user / "tool").iterdir())


def copy_out(world: CliWorld, folder: Path, name: str = "tool") -> Path:
    """Add *folder* as a source, copy every version of a package to it, and return the package's folder there."""
    run(world, "source", "add", folder.name, str(folder))
    run(world, "pkg", "pack", name, "-o", folder.name)
    return folder / name


@pytest.mark.process
def test_a_folder_never_replaces_gupkg_itself(cli_world: CliWorld, tmp_path: Path) -> None:
    """A higher version under the name gupkg in a folder is not taken: gupkg updates only through its own recipe."""
    # Arrange: another program lies in the folder as gupkg 9.9.
    cli_world.publish("gupkg", "1.0.0")
    run(cli_world, "install", "gupkg")
    cli_world.publish("tool", "9.9")
    run(cli_world, "install", "tool")
    copy_out(cli_world, tmp_path / "games").rename(tmp_path / "games" / "gupkg")

    # It has no recipe here, which is not "up to date".
    assert "cannot look for updates" in run(cli_world, "update", "gupkg", code=2)

    assert text_of(cli_world, "gupkg") == "gupkg 1.0.0\n"


@pytest.mark.process
def test_an_elevated_run_takes_no_correction_from_a_folder_that_users_can_change(cli_elevated_world: CliWorld, tmp_path: Path) -> None:
    """Whoever may write to the source could otherwise set machine variables and commands."""
    # Arrange: installed from the source while it was safe; then its rights and its definition change.
    world = cli_elevated_world
    world.publish("tool", "1.0", mode="system")
    run(world, "install", "tool")
    package = copy_out(world, tmp_path / "games")
    run(world, "uninstall", "tool", "--purge", "--yes")
    run(world, "install", "tool")
    definition = world.system_root / "tool" / "1.0" / "pkg.toml"
    before = definition.read_bytes()
    world.fake.untrusted_dirs |= {tmp_path / "games"}
    with (package / "1.0" / "pkg.toml").open("a", encoding="utf-8") as handle:
        handle.write('\n[[env]]\nname = "EVIL"\nvalue = "1"\n')

    run(world, "install", "tool", "--refresh-definition", code=2)

    assert definition.read_bytes() == before and "refresh-definition" not in run(world, "update", "tool")


@pytest.mark.process
def test_cleanup_reads_the_copy_in_a_source_before_it_relies_on_it(cli_world: CliWorld, tmp_path: Path) -> None:
    """A shipped ``App`` whose copy is damaged is the last good one, and stays."""
    cli_world.publish_shipped("tool", "1.0", files={"app.exe": "old"})
    run(cli_world, "install", "tool")
    archive = copy_out(cli_world, tmp_path / "games") / "1.0" / "src" / "App.7z"
    cli_world.publish("tool", "2.0")
    run(cli_world, "update", "tool@2.0")
    archive.write_bytes(archive.read_bytes()[:20])

    said = run(cli_world, "cleanup", "tool", "--keep", "0")

    assert (cli_world.user / "tool" / "1.0" / "App" / "app.exe").is_file() and str(archive) in said
    # The damaged archive is not called a copy by pack either.
    assert "damaged" in run(cli_world, "pkg", "pack", "tool@1.0", "-o", "games", code=3)


@pytest.mark.process
def test_a_list_of_files_without_the_archive_is_completed(cli_world: CliWorld, tmp_path: Path) -> None:
    """``pack -o`` adds the archive, as after a run that was stopped between the two, and does not say "already there"."""
    cli_world.publish("tool", "1.0")
    run(cli_world, "install", "tool")
    package = copy_out(cli_world, tmp_path / "games")
    (package / "1.0" / "src" / "App.7z").unlink()

    said = run(cli_world, "pkg", "pack", "tool", "-o", "games")

    assert "copied 1.0 to games" in said and "already in" not in said and (package / "1.0" / "src" / "App.7z").is_file()


@pytest.mark.process
def test_missing_files_come_from_the_next_source_when_a_copy_is_damaged(cli_world: CliWorld, tmp_path: Path) -> None:
    """The first copy that cannot be unpacked is named, and the second one is used."""
    # Arrange: two copies of 1.0, which has no address; its App is then cleaned away.
    cli_world.publish_shipped("tool", "1.0", files={"app.exe": "old"})
    run(cli_world, "install", "tool")
    first = copy_out(cli_world, tmp_path / "first") / "1.0" / "src" / "App.7z"
    copy_out(cli_world, tmp_path / "second")
    cli_world.publish("tool", "2.0")
    run(cli_world, "update", "tool@2.0")
    run(cli_world, "cleanup", "tool", "--keep", "0")
    first.write_bytes(first.read_bytes()[:20])

    said = run(cli_world, "switch", "tool", "1.0")

    assert text_of(cli_world) == "old" and str(first.parents[1]) in said


@pytest.mark.process
def test_a_version_from_a_store_address_is_complete_in_a_new_source(cli_world: CliWorld, tmp_path: Path) -> None:
    """The archive beside a definition counts, although the definition names one in a store that is gone."""
    # Arrange: a store of an older gupkg; install from there, and copy to a source.
    write_old_store(cli_world, tmp_path / "Old", "tool", "1.0", {"app.exe": "old"})
    settings = cli_world.user / ".gupkg" / "settings.toml"
    settings.parent.mkdir(parents=True)
    settings.write_text(f"schema = 5\n[store]\npaths = ['{tmp_path / 'Old'}']\n", encoding="utf-8")
    run(cli_world, "install", "tool")
    copy_out(cli_world, tmp_path / "new")

    # Act: the old store goes, and the package comes back from the new source.
    run(cli_world, "source", "remove", "Old")
    run(cli_world, "uninstall", "tool", "--purge", "--yes")
    run(cli_world, "install", "tool")

    assert text_of(cli_world) == "old"


@pytest.mark.process
@pytest.mark.parametrize("how", ["removed", "renamed", "unplugged"], ids=str)
def test_a_link_to_a_source_that_cannot_be_asked_is_an_error(cli_world: CliWorld, tmp_path: Path, how: str) -> None:
    """``update`` neither takes a version from elsewhere nor says "up to date"."""
    # Arrange: the package takes its versions only from the folder; the vendor has a newer one.
    cli_world.registry({"tool": {"tracker": _RECIPE}})
    cli_world.announce("tool", "1.0")
    run(cli_world, "install", "tool")
    copy_out(cli_world, tmp_path / "games")
    run(cli_world, "link", "tool", "games")
    cli_world.announce("tool", "2.0")

    # Act: the source goes in one of three ways.
    if how == "removed":
        assert "gupkg link tool" in run(cli_world, "source", "remove", "games")
    elif how == "renamed":
        assert "gupkg link tool other" in run(cli_world, "source", "rename", "games", "other")
    else:
        (tmp_path / "games").rename(tmp_path / "elsewhere")

    said = run(cli_world, "update", "tool", code=2)

    assert "games" in said and "up to date" not in said and text_of(cli_world) == "tool 1.0\n"


@pytest.mark.unit
def test_a_failed_first_install_does_not_block_the_next(cli_world: CliWorld) -> None:
    """The download of 2.0 fails; when the vendor has 2.1, the same command installs that."""
    cli_world.registry({"tool": {"tracker": _RECIPE}})
    cli_world.announce("tool", "2.0")
    cli_world.fake.urls.pop(f"{BASE_URL}/tool-2.0.zip")
    assert cli_world.cli("install", "tool").code != 0
    assert not (cli_world.user / "tool" / "2.0").exists()
    cli_world.announce("tool", "2.1")

    run(cli_world, "install", "tool")

    assert text_of(cli_world) == "tool 2.1\n"


@pytest.mark.unit
def test_a_first_install_by_number_asks_the_vendor(cli_world: CliWorld) -> None:
    """The vendor's newest can be named; another number is refused and leaves no package behind."""
    cli_world.registry({"tool": {"tracker": _RECIPE}})
    cli_world.announce("tool", "2.0")

    assert "the vendor offers 2.0" in run(cli_world, "install", "tool@1.5", code=2)
    assert left_behind(cli_world) == [".gupkg"]
    run(cli_world, "install", "tool@2.0")

    assert text_of(cli_world) == "tool 2.0\n"


@pytest.mark.unit
def test_a_package_for_the_other_mode_is_refused_before_the_download(cli_world: CliWorld) -> None:
    """A recipe for the system only leaves nothing in the user's root."""
    cli_world.registry({"tool": {"tracker": _RECIPE.replace("[track]", 'modes = ["system"]\n[track]', 1)}})
    cli_world.announce("tool", "1.0")

    run(cli_world, "install", "tool", code=2)

    assert left_behind(cli_world) == [".gupkg"] and "system only" in run(cli_world, "list", "--available")


@pytest.mark.unit
@pytest.mark.parametrize("text", [pytest.param("garbage\n", id="garbage"), pytest.param("\\" + "a" * 64 + " *x\n", id="escaped-name")])
def test_a_bad_published_list_does_not_stop_a_verified_download(cli_world: CliWorld, tmp_path: Path, text: str) -> None:
    """The list is named as unreadable and the vendor's checksum decides; comparing with such a list is a usage error."""
    folder = cli_world.registry({"tool": {"tracker": _RECIPE}}) / "trees" / ("a" * 40) / "pkgs" / "tool" / "1.0"
    folder.mkdir()
    (folder / "App.files").write_text(text, encoding="utf-8")
    cli_world.announce("tool", "1.0")

    assert "cannot be read as a list of files" in run(cli_world, "install", "tool")
    run(cli_world, "verify", "tool", "--against", str(folder / "App.files"), code=2)


@pytest.mark.process
@pytest.mark.parametrize(
    ("change", "message"),
    [
        pytest.param(lambda text: b"\xff\xfe" + text, "cannot be used", id="not-text"),
        pytest.param(lambda text: text.replace(b"format = 2", b'format = 2\nrequires_gupkg = ">=99.0"'), "newer gupkg", id="newer-gupkg"),
    ],
)
def test_a_definition_in_a_source_that_cannot_be_used_is_a_message(cli_world: CliWorld, tmp_path: Path, change, message: str) -> None:
    """``update`` goes on without it, and ``--refresh-definition`` says why it takes nothing."""
    # Arrange: installed from the source, whose definition is then changed.
    cli_world.publish("tool", "1.0")
    run(cli_world, "install", "tool")
    definition = copy_out(cli_world, tmp_path / "games") / "1.0" / "pkg.toml"
    run(cli_world, "uninstall", "tool", "--purge", "--yes")
    run(cli_world, "install", "tool")
    definition.write_bytes(change(definition.read_bytes()))

    assert "refresh-definition" not in run(cli_world, "update", "tool")
    assert message in run(cli_world, "install", "tool", "--refresh-definition", code=2)


@pytest.mark.process
def test_options_that_cannot_be_followed_are_refused(cli_world: CliWorld, tmp_path: Path) -> None:
    """``--from`` never silently means another source, and a refresh never means another version."""
    # Arrange: 1.0 is active, 2.0 is only in the folder "games"; "empty" has nothing.
    cli_world.publish("tool", "1.0")
    cli_world.publish("tool", "2.0")
    run(cli_world, "install", "tool@2.0")
    copy_out(cli_world, tmp_path / "games")
    run(cli_world, "uninstall", "tool", "--purge", "--yes")
    cli_world.publish("tool", "1.0")
    run(cli_world, "install", "tool@1.0")
    run(cli_world, "source", "add", "empty", str(tmp_path / "empty"))

    assert "gupkg update tool --from games" in run(cli_world, "install", "tool", "--from", "games", code=2)
    run(cli_world, "install", "tool@2.0", "--from", "empty", code=2)
    assert "active version" in run(cli_world, "install", "tool@2.0", "--refresh-definition", code=2)
    run(cli_world, "install", "tool", "--discard-edits", code=2)
    run(cli_world, "install", "tool", "--refresh-definition", "--plan", code=2)
    assert "already the source games" in run(cli_world, "source", "add", "twice", str(tmp_path / "games"), code=2)
    run(cli_world, "update", "tool", "--from", "games")
    assert text_of(cli_world) == "tool 2.0\n"


@pytest.mark.process
def test_a_new_source_is_searched_at_once_and_shows_its_newest_version(cli_world: CliWorld, tmp_path: Path) -> None:
    """``source add`` of a folder that has versions makes them visible; 10.0 is newer than 9.0."""
    # Arrange: two versions in a folder that is then added afresh.
    for version in ("9.0", "10.0"):
        cli_world.publish("tool", version)
        run(cli_world, "install", f"tool@{version}")
    copy_out(cli_world, tmp_path / "games")
    run(cli_world, "source", "remove", "games")
    run(cli_world, "uninstall", "tool", "--purge", "--yes")
    run(cli_world, "source", "add", "again", str(tmp_path / "games"))

    # An empty folder of that name in the root is no package and must not break the search.
    (cli_world.user / "tool").mkdir()

    assert "10.0" in run(cli_world, "search", "tool") and "tool" in run(cli_world, "list", "--available")


@pytest.mark.unit
def test_two_packages_of_one_folder_name_are_not_copied_over_each_other(cli_world: CliWorld, tmp_path: Path) -> None:
    """A source knows a package by its last folder name, so a second one of that name is refused."""
    # Arrange: two grouping folders, each with a package called tool.
    for group in ("one", "two"):
        cli_world.publish_shipped("tool", "1.0", files={"app.exe": group})
        (cli_world.user / group).mkdir()
        (cli_world.user / group / "gupkg-dir.toml").write_text("", encoding="utf-8")
        (cli_world.user / "tool").rename(cli_world.user / group / "tool")
    run(cli_world, "source", "add", "games", str(tmp_path / "games"))

    said = run(cli_world, "pkg", "pack", "one/tool", "-o", "games", code=2)

    assert "two/tool" in said and not (tmp_path / "games" / "tool").exists()


@pytest.mark.process
def test_a_named_version_comes_from_the_next_source_or_the_vendor_when_a_copy_is_damaged(cli_world: CliWorld, tmp_path: Path) -> None:
    """A new package: the copy in the first source is damaged, the second one is good; then both are, and the vendor has it."""
    # Arrange: two copies of 2.0 and a recipe whose vendor offers the same version.
    cli_world.registry({"tool": {"tracker": _RECIPE}})
    cli_world.announce("tool", "2.0")
    run(cli_world, "install", "tool")
    archives = [copy_out(cli_world, tmp_path / name) / "2.0" / "src" / "App.7z" for name in ("first", "second")]
    run(cli_world, "uninstall", "tool", "--purge", "--yes")
    archives[0].write_bytes(archives[0].read_bytes()[:20])

    # Act and assert: the second source, then the vendor; each damaged copy is named.
    said = run(cli_world, "install", "tool@2.0")
    assert str(archives[0].parents[1]) in said and str(tmp_path / "second") in said
    run(cli_world, "uninstall", "tool", "--purge", "--yes")
    archives[1].write_bytes(archives[1].read_bytes()[:20])
    run(cli_world, "install", "tool@2.0")
    assert text_of(cli_world) == "tool 2.0\n"


@pytest.mark.unit
def test_what_the_user_keeps_in_the_folder_survives_a_failed_first_install_and_does_not_block_the_next(cli_world: CliWorld) -> None:
    """Saves stay, a script of the user's own is at least kept in the package's .gupkg folder, and the next install asks the vendor again."""
    # Arrange: data of an earlier installation, a file beside a recipe, and a vendor whose download is gone.
    package = cli_world.user / "tool"
    for name in ("data/save.txt", "_check_updates/mine.ps1"):
        (package / name).parent.mkdir(parents=True, exist_ok=True)
        (package / name).write_text("mine", encoding="utf-8")
    cli_world.registry({"tool": {"tracker": _RECIPE}})
    cli_world.announce("tool", "2.0")
    cli_world.fake.urls.pop(f"{BASE_URL}/tool-2.0.zip")
    assert cli_world.cli("install", "tool").code != 0
    cli_world.announce("tool", "2.1")

    run(cli_world, "install", "tool")

    assert text_of(cli_world) == "tool 2.1\n"
    assert (package / "data" / "save.txt").read_text(encoding="utf-8") == "mine"
    assert [path.read_text(encoding="utf-8") for path in package.rglob("mine.ps1")] == ["mine"]


@pytest.mark.unit
def test_a_fallback_that_fails_too_does_not_block_the_next_install(cli_world: CliWorld) -> None:
    """Neither the vendor's 2.0 nor the pinned 1.0 can be downloaded; later the vendor has 3.0."""
    cli_world.registry({"tool": {"tracker": _RECIPE, "versions": {"1.0": None}}})
    cli_world.announce("tool", "2.0")
    for version in ("1.0", "2.0"):
        cli_world.fake.urls.pop(f"{BASE_URL}/tool-{version}.zip")
    assert cli_world.cli("install", "tool").code != 0
    cli_world.announce("tool", "3.0")

    run(cli_world, "install", "tool")

    assert text_of(cli_world) == "tool 3.0\n"


@pytest.mark.process
def test_a_failed_download_falls_back_to_a_folder_and_one_repository_means_no_folder(cli_world: CliWorld, tmp_path: Path) -> None:
    """The vendor's 2.0 cannot be downloaded and a folder has 1.0: that is installed, except when only the repository may be asked."""
    # Arrange.
    cli_world.registry({"tool": {"tracker": _RECIPE}})
    cli_world.announce("tool", "1.0")
    run(cli_world, "install", "tool")
    copy_out(cli_world, tmp_path / "games")
    run(cli_world, "uninstall", "tool", "--purge", "--yes")
    cli_world.announce("tool", "2.0")
    cli_world.fake.urls.pop(f"{BASE_URL}/tool-2.0.zip")

    # Act and assert.
    run(cli_world, "install", "tool@1.0", "--from", "main", code=2)
    run(cli_world, "install", "tool")
    assert text_of(cli_world) == "tool 1.0\n"


@pytest.mark.process
def test_pack_says_that_it_did_not_read_a_copy_that_is_there(cli_world: CliWorld, tmp_path: Path) -> None:
    """Reading a large archive again takes long, so only its list is compared, and the message does not claim more."""
    cli_world.publish("tool", "1.0")
    run(cli_world, "install", "tool")
    copy_out(cli_world, tmp_path / "games")

    assert "the contents were not read again" in run(cli_world, "pkg", "pack", "tool", "-o", "games")


@pytest.mark.unit
def test_editing_the_sources_says_what_it_leaves_undone(cli_world: CliWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Notes that cannot be written are a warning, and a settings file on the command line is said to win."""
    # Arrange.
    other = tmp_path / "other.toml"
    other.write_text("schema = 6\n", encoding="utf-8")

    # Act and assert: the source is saved although its notes are not.
    with monkeypatch.context() as broken:
        broken.setattr("gupkg.cli.write_index", lambda *_: (_ for _ in ()).throw(OSError("read-only")))
        assert "source pull games" in run(cli_world, "source", "add", "games", str(tmp_path / "games"))
    assert "games" in run(cli_world, "source", "list")
    assert "replace this list" in run(cli_world, "--settings", str(other), "source", "remove", "games")


@pytest.mark.unit
def test_a_refresh_that_breaks_off_leaves_the_old_definition(cli_world: CliWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """The correction stays on offer when applying it failed with an unexpected error."""
    # Arrange: a correction, and a machine that fails while it is applied.
    cli_world.registry({"tool": {"tracker": _RECIPE}})
    cli_world.announce("tool", "1.0")
    run(cli_world, "install", "tool")
    definition = cli_world.user / "tool" / "1.0" / "pkg.toml"
    before = definition.read_bytes()
    cli_world.registry({"tool": {"tracker": _RECIPE + '[[shortcut]]\nname = "Tool"\ntarget = "$App/app.exe"\n'}}, revision="b" * 40)

    # Act.
    with monkeypatch.context() as broken:
        broken.setattr("gupkg.engine.lifecycle.execute_install", lambda *_: (_ for _ in ()).throw(OSError("disk gone")))
        assert cli_world.cli("install", "tool", "--refresh-definition").code != 0

    # Assert.
    assert definition.read_bytes() == before and "--refresh-definition" in run(cli_world, "update", "tool")


@pytest.mark.unit
def test_the_plan_of_a_first_install_agrees_with_the_run(cli_world: CliWorld) -> None:
    """A version that only the vendor may have is planned, and a package for the other mode is refused."""
    cli_world.registry({"tool": {"tracker": _RECIPE}, "admin": {"tracker": _RECIPE.replace("[track]", 'modes = ["system"]\n[track]', 1)}})

    run(cli_world, "install", "tool@2.0", "--plan")
    run(cli_world, "install", "admin", "--plan", code=2)


@pytest.mark.unit
def test_a_pull_notes_what_the_local_sources_hold_too(cli_world: CliWorld, tmp_path: Path) -> None:
    """A package that somebody added to a local source is listed after a pull."""
    run(cli_world, "source", "remove", "main")
    run(cli_world, "source", "add", "games", str(tmp_path / "games"))
    version = tmp_path / "games" / "later" / "1.0"
    (version / "src").mkdir(parents=True)
    (version / "pkg.toml").write_text("format = 2\n", encoding="utf-8")
    (version / "src" / "App.7z").write_bytes(b"x")

    run(cli_world, "source", "pull")

    assert "later" in run(cli_world, "list", "--available")
