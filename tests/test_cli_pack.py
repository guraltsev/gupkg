"""Cover ``gupkg pkg pack``: the App of a shipped version becomes a 7z archive in a store, and installs from there.

Behaviour covered: the archive and the stored version folder are written, both ``pkg.toml`` files name the archive, and the version
installs from the store and in place after its ``App`` was deleted, without leaving a copy of the archive in the cache; what cannot
be packed is refused before anything is written; a failure or a change of ``App`` meanwhile leaves the store and the package as they
were. A folder that is not a store yet is named with the command that adds it. ``--level`` trades time for size, and ``--test`` tries
every level on a sample, suggests one and packs nothing.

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

from gupkg import packing
from gupkg.engine import packtrial
from gupkg.packing import dictionary_size
from gupkg.services.unpack.sevenzip import SevenZip
from gupkg.system.fake import ProcessCall
from gupkg.system.port import ProcessResult
from gupkg.tomlio import read_toml
from tests.support.cli import CliWorld

# The files of the packed App: a sub folder, and names that 7-Zip would read as an option or a list file if they were arguments.
GAME = {"game.exe": "MZ game\n", "data\\level 1.pak": "level\n" * 500, "-dash.txt": "dash\n", "@list.txt": "list\n"}


def contents(folder: Path) -> dict[str, bytes]:
    """Return the bytes of every file below *folder* by relative path."""
    return {str(path.relative_to(folder)): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


@pytest.mark.process
@pytest.mark.parametrize("elevated", [False, True], ids=["user", "elevated"])
def test_a_packed_version_installs_from_the_store_and_in_place_without_its_app(tmp_path: Path, elevated: bool) -> None:
    """The archive brings back the same files twice: after only App was deleted, and after the whole package was purged."""
    # Arrange: a shipped game whose pkg.toml has a comment.
    world = CliWorld(tmp_path, elevated=elevated)
    root = world.root("system" if elevated else "user")
    folder = world.publish_shipped("Teardown", "v1.0", mode="system" if elevated else "user", files=GAME)
    (folder / "pkg.toml").write_text((folder / "pkg.toml").read_text(encoding="utf-8") + "# my note\n", encoding="utf-8")
    store = (world.system_root.parent if elevated else tmp_path) / "Store"
    original = contents(folder / "App")

    # Act: pack it.
    packed = world.cli("pkg", "pack", str(folder), "-o", str(store), "--json")

    # Assert: the document names the archive, both definitions are the same, and App was only read.
    assert packed.code == 0, packed.err
    archive, stored = store / "Teardown" / "Teardown-v1.0.7z", store / "Teardown" / "v1.0"
    assert packed.document()["archive"] == str(archive) and packed.document()["files"] == len(GAME)
    source = read_toml(folder / "pkg.toml")["source"]
    assert source["shipped"] is True and source["download_url"] == "store:Teardown/Teardown-v1.0.7z" and source["sha256"] == packed.document()["sha256"]
    assert "# my note" in (folder / "pkg.toml").read_text(encoding="utf-8")
    assert (stored / "pkg.toml").read_bytes() == (folder / "pkg.toml").read_bytes()
    assert sorted(path.name for path in stored.iterdir()) == ["install.cmd", "manage.cmd", "pkg.toml"]
    assert sorted(path.name for path in (store / "Teardown").iterdir()) == ["Teardown-v1.0.7z", "v1.0"]
    assert contents(folder / "App") == original

    # Act and assert: in place, after deleting App; no copy of the archive stays in the cache.
    settings = root / ".gupkg" / "settings.toml"
    settings.parent.mkdir(exist_ok=True)
    settings.write_text(f"schema = 5\n[store]\npaths = ['{store}']\n", encoding="utf-8")
    shutil.rmtree(folder / "App")
    again = world.cli("install", "Teardown@v1.0")
    assert again.code == 0, again.err
    assert contents(folder / "App") == original
    assert not [path for path in (root / ".gupkg").rglob("*") if path.is_file() and path.stat().st_size == archive.stat().st_size]

    # Act and assert: from the folder in the store, after the package is gone and with no store configured.
    settings.unlink()
    assert world.cli("uninstall", "Teardown", "--purge", "--yes").code == 0
    assert not folder.exists()
    fresh = world.cli("install", str(stored))
    assert fresh.code == 0, fresh.err
    assert contents(folder / "App") == original


@pytest.mark.process
def test_an_app_that_changes_while_it_is_packed_is_refused_and_nothing_is_kept(
    cli_world: CliWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file written after the listing makes the archive a mixture, so the store stays empty and pkg.toml unchanged."""
    # Arrange: the game saves while the archive is read back.
    folder = cli_world.publish_shipped("Teardown", "v1.0", files=GAME)
    before = (folder / "pkg.toml").read_bytes()
    monkeypatch.setattr(SevenZip, "test", lambda *_: (folder / "App" / "save.dat").write_text("new", encoding="utf-8"))

    result = cli_world.cli("pkg", "pack", str(folder), "-o", str(tmp_path / "Store"))

    assert result.code != 0 and "changed while it was being packed" in result.err
    assert not list((tmp_path / "Store").iterdir()) and (folder / "pkg.toml").read_bytes() == before


@pytest.mark.process
def test_ctrl_c_while_the_result_is_published_takes_the_archive_back(
    cli_world: CliWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An archive without its version folder would block the next pack, so an interrupt between the two renames keeps neither."""
    folder = cli_world.publish_shipped("Teardown", "v1.0", files=GAME)
    rename = os.rename

    def interrupted(source: Path, target: Path) -> None:
        """Rename files, and press Ctrl-C at the version folder."""
        if Path(source).is_dir():
            raise KeyboardInterrupt
        rename(source, target)

    monkeypatch.setattr(packing.os, "rename", interrupted)
    try:
        code = cli_world.cli("pkg", "pack", str(folder), "-o", str(tmp_path / "Store")).code
    except KeyboardInterrupt:
        code = None

    assert code != 0 and not list((tmp_path / "Store").iterdir())


@pytest.mark.process
def test_a_work_folder_that_cannot_be_deleted_is_a_warning_and_the_pack_is_complete(
    cli_world: CliWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The archive is stored by then, so the version's own pkg.toml must still get it as its source."""
    folder = cli_world.publish_shipped("Teardown", "v1.0", files=GAME)

    def in_use(path: Path) -> None:
        """Fail like a folder that a scanner holds open."""
        raise PermissionError(13, "in use", str(path))

    monkeypatch.setattr(packing, "remove_tree", in_use)
    result = cli_world.cli("pkg", "pack", str(folder), "-o", str(tmp_path / "Store"))

    assert result.code == 0 and "could not be deleted" in result.out + result.err
    assert read_toml(folder / "pkg.toml")["source"]["kind"] == "7z"


@pytest.mark.process
def test_names_that_the_unpacker_cannot_tell_apart_are_refused(cli_world: CliWorld, tmp_path: Path) -> None:
    """A leading space is lost in 7-Zip's listing, so an install would refuse the archive after App was deleted."""
    folder = cli_world.publish_shipped("Teardown", "v1.0", files={"a.txt": "one", " a.txt": "two"})

    result = cli_world.cli("pkg", "pack", str(folder), "-o", str(tmp_path / "Store"))

    assert result.code == 2 and "more than once" in result.err and not list((tmp_path / "Store").iterdir())


@pytest.mark.process
def test_the_printed_way_back_works_for_a_version_in_a_grouping_folder(cli_world: CliWorld, tmp_path: Path) -> None:
    """The root is the one above the grouping folder, so the command names the package by its path there and makes no second root."""
    # Arrange: a used root with a marked grouping folder that holds the game.
    group = cli_world.user / "games"
    folder = cli_world.publish_shipped("Teardown", "v1.0", files=GAME, root=group)
    (group / "gupkg-dir.toml").write_text("", encoding="utf-8")
    (cli_world.user / ".gupkg").mkdir(exist_ok=True)

    (tmp_path / "Store").mkdir()
    assert cli_world.cli("--root", str(cli_world.user), "settings", "set", "store.paths", f"['Z:\\no', '{tmp_path / 'Store'}']").code == 0
    packed = cli_world.cli("pkg", "pack", str(folder), "-o", str(tmp_path / "Store"))
    shutil.rmtree(folder / "App")
    back = cli_world.cli("--root", str(cli_world.user), "install", "games/Teardown@v1.0")

    assert f'gupkg --root "{cli_world.user}" install "games/Teardown@v1.0"' in packed.out
    assert back.code == 0 and (folder / "App" / "game.exe").exists() and not (group / ".gupkg").exists()


@pytest.mark.unit
def test_an_elevated_pack_refuses_a_package_folder_in_the_store_that_users_can_change(cli_elevated_world: CliWorld) -> None:
    """The store is admin-only but its Teardown folder is not: the archive could be swapped before it is hashed."""
    world = cli_elevated_world
    folder = world.publish_shipped("Teardown", "v1.0", mode="system", files=GAME)
    loose = world.system_root.parent / "Store" / "Teardown"
    loose.mkdir(parents=True)
    world.fake.untrusted_dirs.add(loose)

    result = world.cli("pkg", "pack", str(folder), "-o", str(loose.parent))

    assert result.code != 0 and str(loose) in result.err and not list(loose.iterdir())


@pytest.mark.unit
def test_a_file_that_a_program_holds_open_for_writing_is_refused_before_compressing(cli_world: CliWorld, tmp_path: Path) -> None:
    """7-Zip cannot read such a file and says so only at its end, so pack asks first."""
    folder = cli_world.publish_shipped("Teardown", "v1.0", files=GAME)

    with open(folder / "App" / "game.exe", "ab"):
        result = cli_world.cli("pkg", "pack", str(folder), "-o", str(tmp_path / "Store"))

    assert result.code == 2 and "is the program running?" in result.err and not (tmp_path / "Store").exists()


@pytest.mark.unit
def test_a_failed_compression_leaves_the_store_and_the_package_as_they_were(tmp_path: Path) -> None:
    """7-Zip's status 1 (a file was skipped) fails the command, and its message is shown."""
    # Arrange: a 7-Zip that skips a file.
    world = CliWorld(tmp_path)
    world.fake.processes["7z"] = lambda call: ProcessResult(1, stderr="WARNING: a.pak is in use")
    folder = world.publish_shipped("Teardown", "v1.0", files=GAME)
    before = contents(folder)

    result = world.cli("pkg", "pack", str(folder), "-o", str(tmp_path / "Store"))

    assert result.code != 0 and "a.pak is in use" in result.err
    assert not list((tmp_path / "Store").iterdir()) and contents(folder) == before


@pytest.mark.unit
@pytest.mark.parametrize(
    ("case", "message"),
    [
        pytest.param("vendor-source", "already has a source", id="vendor-source"),
        pytest.param("prepare", "[[prepare]]", id="prepare"),
        pytest.param("link", "is a link", id="link"),
        pytest.param("no-app", "App", id="no-app"),
        pytest.param("store-in-root", "outside every gupkg root", id="store-in-root"),
        pytest.param("no-drive", "not connected", id="no-drive"),
        pytest.param("exists", "never overwrites", id="exists"),
        pytest.param("published", "registry main publishes", id="published"),
    ],
)
def test_what_could_not_be_installed_again_is_refused_before_anything_is_written(
    cli_world: CliWorld, tmp_path: Path, case: str, message: str
) -> None:
    """Each refusal names its reason, and neither the store nor the package changes."""
    # Arrange: a version that could be packed, with the one fault of the case.
    tables = '[[prepare]]\nremove = ["data"]\n' if case == "prepare" else ""
    folder = cli_world.publish_shipped("Teardown", "v1.0", files=GAME, download=case == "vendor-source", tables=tables)
    store = tmp_path / "Store"
    if case == "link":
        (tmp_path / "outside").mkdir()
        _winapi.CreateJunction(str(tmp_path / "outside"), str(folder / "App" / "saves"))
    if case == "no-app":
        shutil.rmtree(folder / "App")
    if case == "exists":
        (store / "Teardown" / "v1.0").mkdir(parents=True)
    if case == "published":
        cli_world.registry({"Teardown": {"versions": {"v1.0": folder}}})
    free = next(letter for letter in "ZYXWVUTSRQPONM" if f"{letter}:\\" not in os.listdrives())
    target = {"no-drive": f"{free}:\\Store", "store-in-root": str(cli_world.user / "Store")}.get(case, str(store))
    before = contents(folder)

    result = cli_world.cli("pkg", "pack", str(folder), "-o", target)

    assert result.code == 2 and message in result.err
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
