"""Cover what ``uninstall --purge`` says before it deletes a package: the other copies of each version, and what is in none of them.

Behaviour covered: a copy that ``pkg pack -o`` made is certified, in the source, for every machine and after the package is gone; ``--check``
compares the checksum, certifies a copy without a certificate, and takes the certificate of a damaged one away; other files under the same version are no copy; a source that is not connected is named with
what it held; changed files of ``App``, edited markers and the files in ``data`` are named as being in no copy; the copy of a raw file is read only when
somebody is asked; ``--plan`` tells the same.

Real: the command line, the settings, the engine, real folders and the bundled 7-Zip. Mocked: ``FakeSystem``.
Out of scope: deleting the package (``test_engine_lifecycle.py``) and making the archives (``test_cli_source.py``).
"""

from __future__ import annotations

import hashlib
import tomllib
from collections.abc import Callable
from pathlib import Path

import pytest

from gupkg.engine import purging
from tests.support.cli import CliWorld
from tests.support.engine import zip_bytes

pytestmark = pytest.mark.process


def said(world: CliWorld, *words: str, code: int = 0) -> str:
    """Run a command that must end with *code* and return what it printed, with its line breaks as spaces."""
    result = world.cli(*words)
    assert result.code == code, result.out + result.err
    return " ".join((result.out + result.err).split())


def asked(world: CliWorld) -> str:
    """Return what a purge says when nobody can answer; it deletes nothing."""
    text = said(world, "uninstall", "game", "--purge", "--no-input", code=5)
    assert (world.user / "game" / "1.0" / "App" / "app.exe").is_file()
    return text


@pytest.fixture
def archive(cli_world: CliWorld, tmp_path: Path) -> Path:
    """Install a game that has no address, copy it to the source ``games``, and return the archive there."""
    cli_world.publish_shipped("game", "1.0", files={"app.exe": "game"})
    said(cli_world, "install", "game")
    said(cli_world, "source", "add", "games", str(tmp_path / "Games"))
    said(cli_world, "pkg", "pack", "game", "-o", "games")
    return tmp_path / "Games" / "game" / "1.0" / "src" / "App.7z"


def check(world: CliWorld, code: int = 0) -> str:
    """Read the copy in the source completely and return what was said."""
    return said(world, "pkg", "pack", "game", "-o", "games", "--check", code=code)


def test_the_certificate_is_in_the_source_and_outlives_the_package(cli_world: CliWorld, archive: Path) -> None:
    """It is about the packing, so a package that was purged and installed again from the copy has a certified copy at once."""
    certificate = tomllib.loads(archive.with_name("App.certificate").read_text(encoding="utf-8"))
    fresh = asked(cli_world)
    said(cli_world, "uninstall", "game", "--purge", "--yes")
    said(cli_world, "install", "game", "--from", "games")
    again = asked(cli_world)

    assert certificate["archive"]["sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    assert not list(cli_world.user.rglob("App.certificate"))
    for text in (fresh, again):
        assert "to compare the checksum of the archive too" in text
        assert "1.0 has a certified copy in games" in text and "lost for good" not in text


def test_check_compares_the_checksum_and_a_damaged_archive_loses_its_certificate(cli_world: CliWorld, archive: Path) -> None:
    """A flipped byte leaves the size as it was: only reading the archive finds it, and then it counts as certified no more."""
    whole = archive.read_bytes()
    intact = check(cli_world)
    archive.write_bytes(whole[:40] + bytes([whole[40] ^ 255]) + whole[41:])
    refused = check(cli_world, code=3)
    damaged = asked(cli_world)
    archive.write_bytes(whole)
    proven = check(cli_world)

    assert "is unchanged since it was certified" in intact and "damaged" in refused
    assert "it has no certificate that it was packed correctly" in damaged and "but it is not certified" in damaged
    assert "is certified now" in proven and "1.0 has a certified copy in games" in asked(cli_world)


def test_a_certificate_for_another_archive_does_not_count(cli_world: CliWorld, archive: Path) -> None:
    """An archive that was cut off has another size than its certificate says."""
    archive.write_bytes(archive.read_bytes()[:-1])

    text = asked(cli_world)

    assert "has another size than its certificate says" in text and "has a certified copy" not in text and "--check" in text


def test_what_is_in_no_copy_is_named(cli_world: CliWorld, archive: Path) -> None:
    """A save game in ``App`` and settings in ``data`` came after the copy, or were never part of it."""
    before = asked(cli_world)
    package = cli_world.user / "game"
    (package / "1.0" / "App" / "save.dat").write_text("level 9", encoding="utf-8")
    (package / "data").mkdir(exist_ok=True)
    (package / "data" / "options.ini").write_text("x", encoding="utf-8")

    after = asked(cli_world)
    plan = cli_world.cli("uninstall", "game", "--purge", "--plan", "--json").document()

    assert "no files in a data folder" in before and "in no copy: added" not in before
    assert "in no copy: added: save.dat" in after and "has 1 file changed, added or deleted" in after and "data folder (1 file, 1 B) is in no copy" in after
    facts = plan["plans"][0]["plan"]["purge"]
    assert facts["data_files"] == 1 and facts["versions"][0]["changed"] == "added: save.dat"
    assert [(copy["source"], copy["kind"], bool(copy["certified"])) for copy in facts["versions"][0]["copies"]] == [("games", "same", True)]


@pytest.mark.parametrize(
    ("case", "words"),
    [
        pytest.param("other-files", "has other files under this version number", id="other-files"),
        pytest.param("no-archive", "has no App.7z", id="no-archive"),
        pytest.param("unplugged", "not connected, so not checked; it had 1.0 when it was last read", id="unplugged"),
    ],
)
def test_what_is_no_known_copy_leaves_the_version_lost(cli_world: CliWorld, archive: Path, case: str, words: str) -> None:
    """A folder with the right number is not enough, and a drive that is away is not counted."""
    if case == "other-files":
        log = archive.parents[1] / "App.files"
        text = log.read_text(encoding="utf-8").splitlines()
        log.write_text("\n".join((text[0], "0" * 64 + text[1][64:])) + "\n", encoding="utf-8", newline="\n")
    elif case == "no-archive":
        archive.unlink()
    else:
        archive.parents[3].rename(archive.parents[4] / "Away")

    text = asked(cli_world)

    assert words in text and "lost for good" in text and "certified copy" not in text


def test_the_same_files_under_another_number_are_a_copy(cli_world: CliWorld, tmp_path: Path) -> None:
    """A copy made with ``--as`` keeps the files as well as any other."""
    cli_world.publish_shipped("game", "1.0", files={"app.exe": "game"})
    said(cli_world, "install", "game")
    said(cli_world, "source", "add", "games", str(tmp_path / "Games"))
    said(cli_world, "pkg", "pack", "game@1.0", "-o", "games", "--as", "1.0.local.1")

    text = asked(cli_world)

    assert "games as version 1.0.local.1" in text and "1.0 has a certified copy in games" in text


@pytest.mark.parametrize(
    "words", [pytest.param(("game", "--check"), id="no-source"), pytest.param(("game", "-o", "games", "--check", "--test"), id="with-test")],
)
def test_check_needs_a_source_to_read(cli_world: CliWorld, words: tuple[str, ...]) -> None:
    """Without a source there is no copy to check."""
    assert "--check takes names of packages and -o" in said(cli_world, "pkg", "pack", *words, code=2)


def test_the_files_in_src_are_named_before_they_are_deleted(cli_world: CliWorld) -> None:
    """An installer that the user keeps in the root is in no copy that gupkg knows of."""
    cli_world.publish_shipped("game", "1.0", files={"app.exe": "game"})
    said(cli_world, "install", "game")
    src = cli_world.user / "game" / "1.0" / "src"
    src.mkdir()
    (src / "setup.exe").write_text("installer", encoding="utf-8")

    text = asked(cli_world)

    assert f"{src} (1 file," in text and "gupkg knows of no copy of it" in text


@pytest.mark.parametrize(
    ("there", "words"),
    [
        pytest.param(lambda data: data, "the same file is in games, compared now", id="same-file"),
        pytest.param(lambda data: data[::-1], "gupkg knows of no copy of it", id="other-file-of-the-size"),
        pytest.param(lambda data: None, "gupkg knows of no copy of it", id="no-file"),
    ],
)
def test_a_raw_file_in_a_source_is_compared_when_somebody_is_asked_and_else_only_named(
    cli_world: CliWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, there: Callable[[bytes], bytes | None], words: str,
) -> None:
    """Reading 80 GB is worth it for an answer, and not for a plan, for ``--yes`` or when nobody can answer."""
    # Arrange: an installed game whose download is in src, and perhaps in a source.
    data = zip_bytes({"app.exe": "game"})
    folder, games, copy = cli_world.user / "game" / "1.0", tmp_path / "Games", there(data)
    (folder / "src").mkdir(parents=True)
    (folder / "pkg.toml").write_text(f'format = 2\n[source]\nfile = "game.zip"\nsha256 = "{hashlib.sha256(data).hexdigest()}"\n', encoding="utf-8")
    (folder / "src" / "game.zip").write_bytes(data)
    said(cli_world, "install", "game")
    said(cli_world, "source", "add", "games", str(games))
    if copy is not None:
        (games / "game" / "1.0" / "src").mkdir(parents=True)
        (games / "game" / "1.0" / "src" / "game.zip").write_bytes(copy)
    read: list[Path] = []
    monkeypatch.setattr(purging, "hash_file", lambda path, real=purging.hash_file, **options: (read.append(path), real(path, **options))[1])

    # Act and assert: nobody is asked, so nothing is read.
    silent = [asked(cli_world), said(cli_world, "uninstall", "game", "--purge", "--plan")]
    assert not read and all(("games has a file of this name and size, which was not read" in text) is (copy is not None) for text in silent)

    # Act and assert: somebody is asked, and declines.
    declined = cli_world.cli("uninstall", "game", "--purge", stdin="n\n", tty=True)
    text = " ".join((declined.out + declined.err).split())
    assert declined.code == 5 and words in text and len(read) == (copy is not None)
    assert ("1.0: games has the files that it is made from" in text) is (copy is not None) and ("1.0: no copy in a connected source" in text) is (copy is None)
    assert ("each file has a copy in a source, compared now" in text) is (copy == data)
    assert folder.is_dir()


def test_a_marker_of_a_portable_program_that_was_edited_is_in_no_copy(cli_world: CliWorld, tmp_path: Path) -> None:
    """An archive has no markers, so an install from the copy writes the text of the recipe again."""
    marker = '[portable]\nmarkers = [{ path = "portable.ini", content = "a=1" }]\n'
    cli_world.publish_shipped("game", "1.0", files={"app.exe": "game", "portable.ini": "a=1"}, tables=marker)
    said(cli_world, "install", "game")
    said(cli_world, "source", "add", "games", str(tmp_path / "Games"))
    said(cli_world, "pkg", "pack", "game", "-o", "games")
    before, ini = asked(cli_world), cli_world.user / "game" / "1.0" / "App" / "portable.ini"
    ini.write_text("a=2", encoding="utf-8")

    after = asked(cli_world)

    assert "portable.ini" not in before and f"{ini} was changed, and that is in no copy" in after


@pytest.mark.parametrize("vendor", [True, False], ids=["vendor", "no-vendor"])
@pytest.mark.parametrize("output", ["games", None], ids=["in-a-source", "in-the-root"])
def test_changes_that_are_in_an_own_version_in_a_source_are_in_a_copy(
    cli_world: CliWorld, tmp_path: Path, output: str | None, vendor: bool,
) -> None:
    """An own version in the root does not count: the purge deletes it too."""
    tables = '[portable]\nmarkers = [{ path = "portable.ini", content = "a=1" }]\n'
    if vendor:
        cli_world.publish("game", "1.0", tables=tables)
    else:
        cli_world.publish_shipped("game", "1.0", files={"app.exe": "game", "portable.ini": "a=1"}, tables=tables)
    said(cli_world, "install", "game")
    said(cli_world, "source", "add", "games", str(tmp_path / "Games"))
    app = cli_world.user / "game" / "1.0" / "App"
    (app / "app.exe").write_text("modded", encoding="utf-8")
    (app / "portable.ini").write_text("a=2", encoding="utf-8")
    said(cli_world, "pkg", "pack", "game@1.0", "--as", "1.0.local.1", *(("-o", output) if output else ()))

    text = asked(cli_world)

    saved = "1.0 as it is now is in games as version 1.0.local.1" in text
    assert saved is (output is not None) and ("compared by size and time" in text) is saved and ("in no copy" in text) is (output is None)
    assert ("The App of 1.0 cannot be rebuilt" in text) is (output is None and not vendor)
    facts = cli_world.cli("uninstall", "game", "--purge", "--plan", "--json").document()["plans"][0]["plan"]["purge"]["versions"][0]
    assert facts["changed"] == "changed: app.exe"
    assert facts["changed_in"] == (str(tmp_path / "Games" / "game" / "1.0.local.1") if output else None)


def test_an_archive_behind_a_link_is_no_copy(cli_world: CliWorld, archive: Path) -> None:
    """The link may lead to the very files that the purge deletes."""
    src, moved = archive.parent, archive.parents[4] / "Elsewhere"
    src.rename(moved)
    cli_world.fake.create_junction(src, moved)

    text = asked(cli_world)

    assert "lost for good" in text and "has a copy" not in text and "certified copy" not in text


def test_a_source_that_leads_into_the_root_has_no_copy(cli_world: CliWorld, tmp_path: Path) -> None:
    """The package would be its own copy, and the purge deletes both."""
    cli_world.publish_shipped("game", "1.0", files={"app.exe": "game"})
    said(cli_world, "install", "game")
    said(cli_world, "pkg", "pack", "game@1.0")
    (cli_world.user / "game" / "1.0" / "src" / "setup.exe").write_text("installer", encoding="utf-8")
    said(cli_world, "source", "add", "games", str(tmp_path / "Games"))
    (tmp_path / "Games").rmdir()
    cli_world.fake.create_junction(tmp_path / "Games", cli_world.user)

    text = asked(cli_world)

    assert "games does not count as a copy" in text and "lost for good" in text and "has a copy in games" not in text
