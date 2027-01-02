"""Cover ``gupkg pkg pack -o``, its levels, and the stores that older versions of it made.

Behaviour covered: a version from a store of gupkg 1.1.29 installs from there and in place after its ``App`` was deleted, without leaving
a copy of the archive in the cache; the command that made such stores is refused with the present one; what cannot be packed is refused
before anything is written; a failure or a change of ``App`` meanwhile leaves the destination and the package as they were.
``--level`` trades time for size, and ``--test`` tries every level on a sample, suggests one and packs nothing.

Real: the argument parser, the engine, real folders and, in the ``process`` tests, the bundled 7-Zip. Mocked: ``FakeSystem``, and
7-Zip itself in the ``unit`` tests.
Out of scope: which store and version an install or update takes (``test_cli_stores.py``), packing in place (``test_engine_packed.py``), the unpacker's own limits (``test_unpack*.py``) and compressing data as large as a game.
"""

from __future__ import annotations

import _winapi
import json
import os
import random
import shutil
from pathlib import Path

import pytest

from gupkg.engine import packtrial
from gupkg.engine.packed import dictionary_size
from gupkg.services.unpack.sevenzip import SevenZip
from gupkg.system.fake import ProcessCall
from gupkg.system.port import ProcessResult
from tests.support.cli import CliWorld, write_old_store

# The files of the packed App: a sub folder, and names that 7-Zip would read as an option or a list file if they were arguments.
GAME = {"game.exe": "MZ game\n", "data\\level 1.pak": "level\n" * 500, "-dash.txt": "dash\n", "@list.txt": "list\n"}


def contents(folder: Path) -> dict[str, bytes]:
    """Return the bytes of every file below *folder* by relative path."""
    return {str(path.relative_to(folder)): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


@pytest.mark.process
@pytest.mark.parametrize("elevated", [False, True], ids=["user", "elevated"])
def test_a_version_in_a_store_of_an_older_gupkg_installs_from_there_and_in_place(tmp_path: Path, elevated: bool) -> None:
    """The archive beside the version folder brings back the same files twice: into a root without the package, and after only App was deleted."""
    # Arrange: a store in the older layout, which no settings name.
    world = CliWorld(tmp_path, elevated=elevated)
    root = world.root("system" if elevated else "user")
    store = (world.system_root.parent if elevated else tmp_path) / "Store"
    stored = write_old_store(world, store, "Teardown", "v1.0", GAME)
    original = {name: text.replace("\n", os.linesep).encode() for name, text in GAME.items()}

    # Act and assert: from the folder in the store.
    fresh = world.cli("install", str(stored))
    assert fresh.code == 0, fresh.err
    folder = root / "Teardown" / "v1.0"
    assert contents(folder / "App") == original

    # Act and assert: in place, after deleting App; no copy of the archive stays in the cache.
    settings = root / ".gupkg" / "settings.toml"
    settings.write_text(f"schema = 5\n[store]\npaths = ['{store}']\n", encoding="utf-8")
    shutil.rmtree(folder / "App")
    again = world.cli("install", "Teardown@v1.0")
    assert again.code == 0, again.err
    assert contents(folder / "App") == original
    size = (store / "Teardown" / "Teardown-v1.0.7z").stat().st_size
    assert not [path for path in (root / ".gupkg").rglob("*") if path.is_file() and path.stat().st_size == size]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("words", "instead"),
    [
        pytest.param(("games\\Teardown\\v1.0",), 'gupkg --root "{root}" pkg pack games/Teardown@v1.0 -o "{store}"', id="version-folder"),
        pytest.param(("games\\Teardown\\none",), 'gupkg pkg pack NAME@VERSION -o "{store}"', id="no-version-there"),
        pytest.param((), 'gupkg pkg pack NAME@VERSION -o "{store}"', id="nothing-named"),
    ],
)
def test_packing_a_version_folder_into_a_store_names_the_present_command(
    cli_world: CliWorld, tmp_path: Path, words: tuple[str, ...], instead: str
) -> None:
    """Who types the old form is told what to type now, with the name that the version has in its root, and nothing is written."""
    folder = cli_world.publish_shipped("Teardown", "v1.0", files=GAME, root=cli_world.user / "games")
    (cli_world.user / "games" / "gupkg-dir.toml").write_text("", encoding="utf-8")
    (cli_world.user / ".gupkg").mkdir()
    store, before = tmp_path / "My Store", contents(folder)

    result = cli_world.cli("pkg", "pack", *(str(cli_world.user / word) for word in words), "-o", str(store))

    assert result.code == 2 and instead.format(root=cli_world.user, store=store) in result.err, result.err
    assert contents(folder) == before and not store.exists()


@pytest.mark.unit
def test_an_advice_to_install_an_old_version_again_says_that_this_makes_it_the_active_one(cli_world: CliWorld) -> None:
    """``install NAME@OLD --refresh`` also goes back to OLD, so ``verify`` and ``pkg pack`` name the way to the version that is used."""
    for version in ("1.0", "2.0"):
        cli_world.publish("tool", version)
        assert cli_world.cli("install", f"tool@{version}").code == 0
    package, back = cli_world.user / "tool", "(that makes 1.0 the active version; `gupkg switch tool 2.0` goes back to 2.0)"

    # Act: changed files of the old and of the active version, then lists that an older gupkg may have made of changed files.
    texts = []
    for version in ("1.0", "2.0"):
        (package / version / "App" / "app.exe").write_text("changed by someone", encoding="utf-8")
        texts.append(cli_world.cli("pkg", "pack", f"tool@{version}").err)
        os.utime(package / version / "App.files", (2_000_000_000, 2_000_000_000))
        texts.append(cli_world.cli("pkg", "pack", f"tool@{version}").err)
    verified = cli_world.cli("verify", "tool")

    assert "`gupkg install tool@1.0 --refresh` " + back in texts[0] and "`gupkg install tool@1.0 --refresh` " + back in texts[1], texts
    assert all("tool@2.0 --refresh" in text and "active version" not in text for text in texts[2:]), texts
    assert back in verified.out and "makes 2.0" not in verified.out + verified.err


@pytest.mark.process
def test_an_app_that_changes_while_it_is_packed_is_refused_and_nothing_is_kept(
    cli_world: CliWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file written after the listing makes the archive a mixture, so the destination gets no version and the root no archive."""
    # Arrange: the game saves while the archive is read back.
    folder = cli_world.publish_shipped("Teardown", "v1.0", files=GAME)
    monkeypatch.setattr(SevenZip, "test", lambda *_: (folder / "App" / "save.dat").write_text("new", encoding="utf-8"))

    result = cli_world.cli("pkg", "pack", "Teardown", "-o", str(tmp_path / "Store"))

    assert result.code != 0 and "changed while it was being packed" in result.out + result.err
    assert not list((tmp_path / "Store").rglob("*.7z")) and not list(folder.rglob("*.7z"))


@pytest.mark.process
@pytest.mark.parametrize("words", [(), ("-o", "STORE"), ("-o", "STORE", "--as", "1.0.local.1")], ids=["in-place", "to-a-folder", "under-a-new-name"])
@pytest.mark.parametrize("length", [259, 260], ids=["fits", "too-long"])
def test_a_path_that_is_too_long_while_it_is_unpacked_is_named(cli_world: CliWorld, tmp_path: Path, words: tuple[str, ...], length: int) -> None:
    """The path in the work folder is longer than the one in App, so a program without long paths fails only at the next install."""
    staged = cli_world.user / "tool" / ".gupkg" / "work" / "unpack-0123456789ab" / ".unpack-0123456789" / "raw"
    name = "n" * (length - len(str(staged)) - 1)
    cli_world.publish_shipped("tool", "1.0", files={"app.exe": "MZ", name: "long"})

    result = cli_world.cli("pkg", "pack", "tool@1.0", *(str(tmp_path / "Store") if word == "STORE" else word for word in words))

    assert result.code == 0, result.out + result.err
    assert (f"{name} has a path of 260 characters" in (result.out + result.err).replace("\n", "")) is (length == 260), result.out + result.err


@pytest.mark.process
def test_names_that_the_unpacker_cannot_tell_apart_are_refused(cli_world: CliWorld, tmp_path: Path) -> None:
    """A leading space is lost in 7-Zip's listing, so an install would refuse the archive after App was deleted."""
    cli_world.publish_shipped("Teardown", "v1.0", files={"a.txt": "one", " a.txt": "two"})

    result = cli_world.cli("pkg", "pack", "Teardown", "-o", str(tmp_path / "Store"))

    assert result.code != 0 and "more than once" in result.out + result.err and not list((tmp_path / "Store").rglob("*.7z"))


@pytest.mark.unit
def test_an_elevated_pack_refuses_a_package_folder_in_the_store_that_users_can_change(cli_elevated_world: CliWorld) -> None:
    """The store is admin-only but its Teardown folder is not: the archive could be swapped after it was proved."""
    world = cli_elevated_world
    world.publish_shipped("Teardown", "v1.0", mode="system", files=GAME)
    loose = world.system_root.parent / "Store" / "Teardown"
    loose.mkdir(parents=True)
    world.fake.untrusted_dirs.add(loose)

    result = world.cli("pkg", "pack", "Teardown", "-o", str(loose.parent))

    assert result.code != 0 and str(loose) in result.out + result.err and not list(loose.iterdir())


@pytest.mark.unit
def test_a_file_that_a_program_holds_open_for_writing_is_refused_before_compressing(cli_world: CliWorld, tmp_path: Path) -> None:
    """7-Zip cannot read such a file and says so only at its end, so pack asks first."""
    folder = cli_world.publish_shipped("Teardown", "v1.0", files=GAME)

    with open(folder / "App" / "game.exe", "ab"):
        result = cli_world.cli("pkg", "pack", "Teardown", "-o", str(tmp_path / "Store"))

    assert result.code != 0 and "is the program running?" in result.out + result.err and not (tmp_path / "Store" / "Teardown" / "v1.0").exists()


@pytest.mark.unit
def test_a_failed_compression_leaves_the_store_and_the_app_as_they_were(tmp_path: Path) -> None:
    """7-Zip's status 1 (a file was skipped) fails the command, and its message is shown."""
    # Arrange: a 7-Zip that skips a file.
    world = CliWorld(tmp_path)
    world.fake.processes["7z"] = lambda call: ProcessResult(1, stderr="WARNING: a.pak is in use")
    folder = world.publish_shipped("Teardown", "v1.0", files=GAME)
    before = contents(folder / "App")

    result = world.cli("pkg", "pack", "Teardown", "-o", str(tmp_path / "Store"))

    assert result.code != 0 and "a.pak is in use" in result.out + result.err
    assert not (tmp_path / "Store" / "Teardown" / "v1.0").exists() and contents(folder / "App") == before and not list(folder.rglob("*.7z"))


@pytest.mark.unit
@pytest.mark.parametrize(
    ("case", "message"),
    [
        pytest.param("link", "is a link", id="link"),
        pytest.param("no-app", "no files here", id="no-app"),
        pytest.param("store-in-root", "outside every gupkg root", id="store-in-root"),
        pytest.param("no-drive", "not connected", id="no-drive"),
    ],
)
def test_what_could_not_be_installed_again_is_refused_before_anything_is_written(
    cli_world: CliWorld, tmp_path: Path, case: str, message: str
) -> None:
    """Each refusal names its reason, and neither the store nor the package changes."""
    # Arrange: a version that could be packed, with the one fault of the case.
    folder = cli_world.publish_shipped("Teardown", "v1.0", files=GAME)
    store = tmp_path / "Store"
    if case == "link":
        (tmp_path / "outside").mkdir()
        _winapi.CreateJunction(str(tmp_path / "outside"), str(folder / "App" / "saves"))
    if case == "no-app":
        shutil.rmtree(folder / "App")
    free = next(letter for letter in "ZYXWVUTSRQPONM" if f"{letter}:\\" not in os.listdrives())
    target = {"no-drive": f"{free}:\\Store", "store-in-root": str(cli_world.user / "Store")}.get(case, str(store))
    before = contents(folder)

    result = cli_world.cli("pkg", "pack", "Teardown@v1.0", "-o", target)

    assert result.code != 0 and message in result.out + result.err, result.out
    assert contents(folder) == before
    assert not (cli_world.user / "Store").exists() and not [path for path in store.rglob("*") if path.is_file()]


@pytest.mark.unit
def test_the_dictionary_is_halved_until_compressing_fits_in_the_memory() -> None:
    """2048 MB needs about 21 GB, so a 16 GiB machine gets 1024; data smaller than the dictionary needs less."""
    gib = 1024**3

    assert dictionary_size(60 * gib, 32 * gib, 2048) == 2048
    assert dictionary_size(60 * gib, 16 * gib, 2048) == 1024
    assert dictionary_size(gib, 16 * gib, 2048) == 2048


# ---------------------------------------------------------------------------
# Levels, and trying them
# ---------------------------------------------------------------------------


@pytest.mark.process
def test_every_level_makes_an_archive_that_installs_again(cli_world: CliWorld, tmp_path: Path) -> None:
    """Pack one version with each level: ``store`` keeps the size, the others shrink it, each copy brings back the same files, and ``normal`` is the default."""
    folder = cli_world.publish_shipped("Teardown", "v1.0", files=GAME)
    original, sizes = contents(folder / "App"), {}
    unnamed = cli_world.cli("pkg", "pack", "Teardown", "-o", str(tmp_path / "unnamed"))
    assert "level normal:" in unnamed.out + unnamed.err

    # No command finds the copy in a folder that is no source, so the line that makes it one is there, and only until it is.
    add = f'gupkg source add backup "{tmp_path / "unnamed"}"'
    assert add in unnamed.out + unnamed.err
    assert cli_world.cli("source", "add", "backup", str(tmp_path / "unnamed")).code == 0
    again = cli_world.cli("pkg", "pack", "Teardown", "-o", str(tmp_path / "unnamed"))
    assert again.code == 0 and "is no source" not in again.out + again.err

    for level in ("store", "fast", "normal", "high", "max"):
        packed = cli_world.cli("pkg", "pack", "Teardown", "-o", str(tmp_path / level), "--level", level)
        assert packed.code == 0 and f"level {level}:" in packed.out + packed.err, packed.out + packed.err
        sizes[level] = (tmp_path / level / "Teardown" / "v1.0" / "src" / "App.7z").stat().st_size
        shutil.rmtree(folder)
        restored = cli_world.cli("install", str(tmp_path / level / "Teardown" / "v1.0"))
        assert restored.code == 0, restored.err
        assert contents(folder / "App") == original

    assert sizes["store"] > sum(map(len, original.values())) > max(sizes[level] for level in ("fast", "normal", "high", "max"))


@pytest.mark.process
@pytest.mark.parametrize(
    ("compressible", "suggested"), [pytest.param(False, {"store"}, id="packed-data"), pytest.param(True, {"fast", "normal", "high", "max"}, id="text")],
)
def test_a_test_measures_every_level_and_changes_nothing(cli_world: CliWorld, compressible: bool, suggested: set[str]) -> None:
    """Data that is compressed already is only worth storing, text is worth compressing, and the package stays as it was."""
    chooser = random.Random(0)
    data = "".join(chooser.choices("abcdefgh" if compressible else [chr(code) for code in range(256)], k=1_500_000))
    folder = cli_world.publish_shipped("Teardown", "v1.0", files=GAME)
    (folder / "App" / "level 2.pak").write_bytes(data.encode("latin-1"))
    before = contents(folder)

    result = cli_world.cli("pkg", "pack", "Teardown", "--test", "--json")

    assert result.code == 0, result.err
    details = json.loads(result.out)["results"][0]["details"]
    assert [row["level"] for row in details["levels"]] == ["store", "fast", "normal", "high", "max"]
    assert all(row["ratio"] and row["bytes_per_second"] for row in details["levels"])
    assert details["suggested"] in suggested and f"--level {details['suggested']}" in result.err
    assert contents(folder) == before and not list((folder.parent / ".gupkg" / "work").iterdir())


@pytest.mark.unit
def test_the_fastest_level_that_is_nearly_as_small_is_suggested(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``normal`` wins over ``high``, which saves only 1% more; ``max`` does not finish in time, so it has no size and does not count."""
    # Arrange: a 7-Zip whose archives have fixed sizes, and a clock that only it moves.
    world, now = CliWorld(tmp_path), [0.0]
    world.publish_shipped("Teardown", "v1.0", files={"a.pak": "x" * 100_000})
    monkeypatch.setattr(packtrial.time, "monotonic", lambda: now[0])

    def seven_zip(call: ProcessCall) -> ProcessResult:
        """Write an archive of the size of the level, and take 61 seconds for the slowest."""
        words = " ".join(call.argv)
        percent = 100 if "-mx=0" in words else 60 if "-mx=1" in words else 50 if "-mx=5" in words else 49 if "-mmt=2" in words else 40
        now[0] += 61 if percent == 40 else 1
        Path(call.argv[-2]).write_bytes(b"x" * (percent * 1000))
        return ProcessResult(0)

    world.fake.processes["7z"] = seven_zip

    result = world.cli("pkg", "pack", "Teardown", "--test")

    assert result.code == 0, result.err
    said = result.out + result.err
    assert "suggestion: --level normal" in said
    assert any(line.split()[:2] == ["max", "?"] and "not finished in time" in line for line in said.splitlines())


@pytest.mark.unit
@pytest.mark.parametrize(
    ("words", "message"),
    [
        pytest.param(("Teardown", "--test", "--level", "fast"), "tries every level", id="test-with-a-level"),
        pytest.param(("--all", "--test"), "tries every level", id="test-of-all"),
        pytest.param(("Teardown", "--seconds", "5"), "--seconds needs --test", id="seconds-without-test"),
        pytest.param(("Teardown", "--test", "--seconds", "0"), "from 1 to 3600", id="no-time"),
    ],
)
def test_options_that_contradict_a_test_are_usage_errors(cli_world: CliWorld, words: tuple[str, ...], message: str) -> None:
    """A test tries every level of named packages, so options that say otherwise are refused before anything runs."""
    result = cli_world.cli("pkg", "pack", *words)

    assert result.code == 2 and message in result.err
