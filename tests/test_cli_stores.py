"""Cover the stores of a root (``store.paths``): where ``install`` and ``update`` find packed versions, and which version they take.

Behaviour covered: the highest version wins whichever of the vendor and the stores has it; the same version is taken from a store
before the vendor, and from an earlier store before a later one; a damaged, missing or unconnected copy falls through to the next
store and is reported; a store alone is enough to update a package without a recipe or while its vendor is down; ``install`` prefers the
registry's own copy of a version to a packed one; an elevated run takes no definition from a folder that standard users can change; a
missing ``App`` is unpacked from the first store with the right archive, and the message names the setting when there is none.

Real: the argument parser, the settings, the engine, the catalog, real folders. Mocked: ``FakeSystem`` (the vendor's answers). The
archives are small zip files, so no 7-Zip starts.
Out of scope: making an archive (``test_cli_pack.py``) and the checksum rules of downloads (``test_checksum_fetch.py``).
"""

from __future__ import annotations

import _winapi
import hashlib
import shutil
from pathlib import Path

import pytest

from tests.support.cli import CliWorld
from tests.support.engine import BASE_URL, zip_bytes

pytestmark = pytest.mark.unit


def use_stores(world: CliWorld, *stores: str | Path, mode: str = "user") -> None:
    """Write ``store.paths`` into the settings of the root, in this order."""
    settings = world.root(mode) / ".gupkg" / "settings.toml"
    settings.parent.mkdir(parents=True, exist_ok=True)
    listed = ", ".join(f"'{store}'" for store in stores)
    settings.write_text(f"schema = 5\n[store]\npaths = [{listed}]\n", encoding="utf-8")


def put(store: Path, version: str, text: str | None = None, *, archive: bool = True, name: str = "Game") -> Path:
    """Write the packed *version* of a game into *store*, as ``pkg pack`` does; its ``game.txt`` holds *text*."""
    data = zip_bytes({"game.txt": text or f"{version} from {store.name}"})
    folder = store / name / version
    folder.mkdir(parents=True)
    (folder / "pkg.toml").write_text(
        f'format = 2\n[source]\nshipped = true\ndownload_url = "store:{name}/{name}-{version}.zip"\n'
        f'sha256 = "{hashlib.sha256(data).hexdigest()}"\nkind = "zip"\n', encoding="utf-8",
    )
    if archive:
        (store / name / f"{name}-{version}.zip").write_bytes(data)
    return folder


def active(world: CliWorld, mode: str = "user") -> str:
    """Return what the active version's game file says."""
    return (world.root(mode) / "Game" / "current" / "App" / "game.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("vendor", "stored", "expected"),
    [
        pytest.param("3.0", "2.0", "3.0 from vendor", id="vendor-newer"),
        pytest.param("2.0", "3.0", "3.0 from Store", id="store-newer"),
        pytest.param("2.0", "2.0", "2.0 from vendor", id="same-version"),
        pytest.param(None, "2.0", "2.0 from Store", id="vendor-down"),
        pytest.param("1.0", "0.9", "1.0", id="nothing-newer"),
    ],
)
def test_update_takes_the_highest_version_and_the_vendors_recipe_for_the_same_one(
    cli_world: CliWorld, tmp_path: Path, vendor: str | None, stored: str, expected: str
) -> None:
    """The version number decides first; of equals the vendor's recipe is taken, which the archive of this store does not fit."""
    # Arrange: version 1.0 is installed, its vendor offers one version (or does not answer) and the store holds another.
    cli_world.publish_shipped("Game", "1.0", files={"game.txt": "1.0"})
    assert cli_world.cli("install", "Game").code == 0
    cli_world.tracker("Game")
    if vendor is not None:
        cli_world.announce("Game", vendor, members={"game.txt": f"{vendor} from vendor"})
    else:
        cli_world.fake.add_url(f"{BASE_URL}/Game-latest.json", "the site is being rebuilt")
    use_stores(cli_world, tmp_path / "Store")
    put(tmp_path / "Store", stored)

    result = cli_world.cli("update", "Game")

    assert result.code == 0, result.err
    assert active(cli_world) == expected


def test_a_package_without_a_recipe_is_updated_from_the_newest_version_of_all_stores(cli_world: CliWorld, tmp_path: Path) -> None:
    """The stores are the update source; ``--check-only`` reports the version and writes nothing."""
    # Arrange: the later store has the newer version, and both have 2.0.
    cli_world.publish_shipped("Game", "1.0", files={"game.txt": "1.0"})
    assert cli_world.cli("install", "Game").code == 0
    use_stores(cli_world, tmp_path / "First", tmp_path / "Second")
    put(tmp_path / "First", "2.0")
    put(tmp_path / "Second", "2.0")
    put(tmp_path / "Second", "2.10")

    # Act and assert: the check names the newest one and writes no version.
    checked = cli_world.cli("update", "Game", "--check-only", "--json")
    assert checked.document()["results"][0]["status"] == "update-available" and checked.document()["results"][0]["version"] == "2.10"
    assert not (cli_world.user / "Game" / "2.10").exists()

    # Act and assert: the update installs it; the version both have comes from the first store.
    assert cli_world.cli("update", "Game").code == 0
    assert active(cli_world) == "2.10 from Second"
    assert cli_world.cli("install", "Game@2.0", "--yes").code == 0
    assert active(cli_world) == "2.0 from First"


@pytest.mark.parametrize("damage", ["changed", "missing", "offline"], ids=["changed", "missing", "offline"])
def test_a_bad_copy_in_the_first_store_falls_through_to_the_next(cli_world: CliWorld, tmp_path: Path, damage: str) -> None:
    """A new root installs by name from the second store when the first one's archive is damaged or gone."""
    # Arrange: both stores hold the same packed version; the first one's archive is unusable.
    first, second = tmp_path / "First", tmp_path / "Second"
    use_stores(cli_world, first, second)
    put(first, "2.0", "the game", archive=damage != "missing")
    put(second, "2.0", "the game")
    if damage == "changed":
        (first / "Game" / "Game-2.0.zip").write_bytes(b"other bytes")
    if damage == "offline":
        shutil.rmtree(first)

    result = cli_world.cli("install", "Game")

    assert result.code == 0, result.err
    assert active(cli_world) == "the game"
    assert ("changed or is damaged" in result.out + result.err) == (damage == "changed")


def test_install_prefers_the_registrys_copy_of_a_version_and_update_takes_the_packed_one(cli_world: CliWorld, tmp_path: Path) -> None:
    """A new install takes the version that the registry vouches for; ``update`` takes the same version from the store, which has the files."""
    # Arrange: the registry publishes the version that the store also has.
    published = cli_world.publish("Game", "2.0", members={"game.txt": "2.0 from registry"})
    cli_world.registry({"Game": {"versions": {"2.0": published}}})
    shutil.rmtree(cli_world.user / "Game")
    use_stores(cli_world, tmp_path / "Store")
    put(tmp_path / "Store", "2.0")

    # Act and assert: a new install takes the registry's.
    fresh = cli_world.cli("install", "Game")
    assert fresh.code == 0, fresh.err
    assert active(cli_world) == "2.0 from registry"

    # Act and assert: an older installed version without a recipe is updated from the store.
    assert cli_world.cli("uninstall", "Game", "--purge", "--yes").code == 0
    cli_world.publish_shipped("Game", "1.0", files={"game.txt": "1.0"})
    assert cli_world.cli("install", "Game@1.0").code == 0
    updated = cli_world.cli("update", "Game")
    assert updated.code == 0, updated.err
    assert active(cli_world) == "2.0 from Store"


def test_an_elevated_run_takes_no_version_from_a_store_that_users_can_change(cli_elevated_world: CliWorld, tmp_path: Path) -> None:
    """The definition decides what runs as administrator, so it must come from an admin-only folder."""
    world = cli_elevated_world
    store = world.system_root.parent / "Store"
    use_stores(world, store, mode="system")
    put(store, "2.0")
    world.fake.untrusted_dirs.add(store)

    refused = world.cli("install", "Game")
    world.fake.untrusted_dirs.clear()
    accepted = world.cli("install", "Game")

    assert refused.code == 2 and str(store) in refused.out + refused.err
    assert accepted.code == 0, accepted.err
    assert active(world, "system") == "2.0 from Store"
    assert not list((world.system_root / ".gupkg" / "cache").glob("*store*"))


def test_an_app_that_no_store_can_restore_names_the_setting_and_a_relative_store_starts_at_the_root(
    cli_world: CliWorld, tmp_path: Path
) -> None:
    """The definition says nothing about places: correcting ``store.paths`` is all that a moved store needs."""
    # Arrange: installed from a store that then moved beside the root.
    use_stores(cli_world, tmp_path / "Store")
    put(tmp_path / "Store", "2.0")
    assert cli_world.cli("install", "Game").code == 0
    assert str(tmp_path) not in (cli_world.user / "Game" / "2.0" / "pkg.toml").read_text(encoding="utf-8")
    shutil.rmtree(cli_world.user / "Game" / "2.0" / "App")
    shutil.move(tmp_path / "Store", cli_world.user.parent / "Moved")

    lost = cli_world.cli("install", "Game")
    use_stores(cli_world, "..\\Moved")
    found = cli_world.cli("install", "Game")

    assert lost.code == 3 and "Not connected" in lost.err and "gupkg source list" in lost.err
    assert found.code == 0, found.err
    assert active(cli_world) == "2.0 from Store"


@pytest.mark.parametrize(
    "address",
    [
        pytest.param("store:../Game.zip", id="parent"), pytest.param("store:C:/Game.zip", id="drive"),
        pytest.param("store://nas/Game.zip", id="host"), pytest.param("store:Game\\\\Game.zip", id="backslash"),
    ],
)
def test_an_archive_address_cannot_leave_the_store(cli_world: CliWorld, tmp_path: Path, address: str) -> None:
    """A definition that names a place outside the store is not valid, so it is never opened."""
    use_stores(cli_world, tmp_path / "Store")
    folder = put(tmp_path / "Store", "2.0")
    text = (folder / "pkg.toml").read_text(encoding="utf-8")
    (folder / "pkg.toml").write_text(text.replace("store:Game/Game-2.0.zip", address), encoding="utf-8")

    result = cli_world.cli("pkg", "check", str(folder))

    assert result.code == 2 and "below a store" in result.out + result.err
    assert cli_world.cli("install", "Game").code == 2


def test_a_name_that_starts_with_v_is_not_newer_than_a_higher_number(cli_world: CliWorld, tmp_path: Path) -> None:
    """``v2.0`` in a store is no update of 3.0, and ``v4.0`` is one."""
    cli_world.publish_shipped("Game", "3.0", files={"game.txt": "3.0"})
    assert cli_world.cli("install", "Game").code == 0
    use_stores(cli_world, tmp_path / "Store")
    put(tmp_path / "Store", "v2.0")

    older = cli_world.cli("update", "Game")
    assert older.code == 0 and active(cli_world) == "3.0", older.out
    put(tmp_path / "Store", "v4.0")
    assert cli_world.cli("update", "Game").code == 0
    assert active(cli_world) == "v4.0 from Store"


def test_store_paths_can_be_set_again_whatever_form_the_old_list_has(cli_world: CliWorld) -> None:
    """The second ``settings set`` replaces the whole list, also one written by hand over several lines."""
    settings = cli_world.user / ".gupkg" / "settings.toml"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text('schema = 5\n[store]\npaths = [\n  "A", # old\n  "B",\n] # mine\n\n[ui]\ncolor = "never"\n', encoding="utf-8")

    for value in ("['C', 'D']", "['E', 'F']"):
        changed = cli_world.cli("settings", "set", "store.paths", value)
        assert changed.code == 0, changed.err

    assert settings.read_text(encoding="utf-8") == 'schema = 5\n[store]\npaths = ["E", "F"] # mine\n\n[ui]\ncolor = "never"\n'


@pytest.mark.parametrize("damage", ["changed", "missing"], ids=["changed", "missing"])
def test_a_version_packed_twice_is_installed_from_the_other_pack(cli_world: CliWorld, tmp_path: Path, damage: str) -> None:
    """Two packs of one version have different hashes; each store's own definition vouches for its archive."""
    first, second = tmp_path / "First", tmp_path / "Second"
    use_stores(cli_world, first, second)
    put(first, "2.0", archive=damage != "missing")
    put(second, "2.0")
    if damage == "changed":
        (first / "Game" / "Game-2.0.zip").write_bytes(b"other bytes")

    result = cli_world.cli("install", "Game")

    assert result.code == 0, result.err
    assert active(cli_world) == "2.0 from Second"
    assert "another pack of this version" in result.out + result.err


@pytest.mark.parametrize("operation", ["update", "install"], ids=["update", "install"])
def test_a_damaged_archive_gives_way_to_the_next_best_version(cli_world: CliWorld, tmp_path: Path, operation: str) -> None:
    """The copied folder is removed again: left without its ``App`` it would be chosen by every later run."""
    # Arrange: the store's newest version is damaged; its next one is good. An update starts from 1.0, an install from nothing.
    use_stores(cli_world, tmp_path / "Store")
    if operation == "update":
        cli_world.publish_shipped("Game", "1.0", files={"game.txt": "1.0"})
        assert cli_world.cli("install", "Game").code == 0
    put(tmp_path / "Store", "2.0")
    put(tmp_path / "Store", "3.0")
    (tmp_path / "Store" / "Game" / "Game-3.0.zip").write_bytes(b"other bytes")

    result = cli_world.cli(operation, "Game")

    assert result.code == 0, result.err
    assert active(cli_world) == "2.0 from Store"
    assert not (cli_world.user / "Game" / "3.0").exists()
    assert "changed or is damaged" in result.out + result.err


def test_a_damaged_archive_gives_way_to_the_vendors_copy_or_to_the_active_version(cli_world: CliWorld, tmp_path: Path) -> None:
    """With nothing else on offer the package is up to date, and the run names the archive and its problem."""
    cli_world.publish_shipped("Game", "1.0", files={"game.txt": "1.0"})
    assert cli_world.cli("install", "Game").code == 0
    use_stores(cli_world, tmp_path / "Store")
    put(tmp_path / "Store", "2.0")
    (tmp_path / "Store" / "Game" / "Game-2.0.zip").write_bytes(b"other bytes")

    # Act and assert: no other source.
    alone = cli_world.cli("update", "Game")
    assert alone.code == 0 and "changed or is damaged" in alone.err and "up to date" in alone.out
    assert active(cli_world) == "1.0" and not (cli_world.user / "Game" / "2.0").exists()

    # Act and assert: the vendor offers the same version.
    cli_world.tracker("Game")
    cli_world.announce("Game", "2.0", members={"game.txt": "2.0 from vendor"})
    helped = cli_world.cli("update", "Game")
    assert helped.code == 0, helped.err
    assert active(cli_world) == "2.0 from vendor"


@pytest.mark.parametrize("line", ['modes = ["system"]', 'requires_gupkg = ">=99"'], ids=["other-mode", "newer-gupkg"])
def test_a_version_this_run_cannot_install_does_not_hide_a_lower_one(cli_world: CliWorld, tmp_path: Path, line: str) -> None:
    """``install`` takes the highest version that works here and names the one it left out."""
    use_stores(cli_world, tmp_path / "Store")
    put(tmp_path / "Store", "2.0")
    definition = put(tmp_path / "Store", "3.0") / "pkg.toml"
    definition.write_text(definition.read_text(encoding="utf-8").replace("format = 2", f"format = 2\n{line}"), encoding="utf-8")

    result = cli_world.cli("install", "Game")

    assert result.code == 0, result.err
    assert active(cli_world) == "2.0 from Store"
    assert "3.0 is left out" in result.out + result.err


def test_a_store_that_was_not_searched_is_named_when_nothing_is_found(cli_world: CliWorld, tmp_path: Path) -> None:
    """An undefined variable or an unplugged drive stops no command, but it may be why a package is not found."""
    use_stores(cli_world, "%GUPKG_NOPE%\\Store", tmp_path / "Gone")

    assert cli_world.cli("list").code == 0
    result = cli_world.cli("install", "Game")

    assert result.code != 0
    assert "GUPKG_NOPE" in result.err and str(tmp_path / "Gone") in result.err and "not connected" in result.err


def test_an_elevated_run_checks_the_version_folder_too(cli_elevated_world: CliWorld) -> None:
    """A version folder that standard users can change is refused below a trusted store."""
    world = cli_elevated_world
    store = world.system_root.parent / "Store"
    use_stores(world, store, mode="system")
    world.fake.untrusted_dirs.add(put(store, "2.0"))

    assert world.cli("install", "Game").code == 2
    assert not (world.system_root / "Game" / "2.0").exists()


def test_a_new_package_takes_the_stores_spelling_and_the_typed_group(cli_world: CliWorld, tmp_path: Path) -> None:
    """The letter case typed by the user does not become the folder's name."""
    use_stores(cli_world, tmp_path / "Store")
    put(tmp_path / "Store", "2.0")
    (cli_world.user / "tools").mkdir()
    (cli_world.user / "tools" / "gupkg-dir.toml").write_text("", encoding="utf-8")

    result = cli_world.cli("install", "tools/gAME")

    assert result.code == 0, result.err
    assert [item.name for item in (cli_world.user / "tools").iterdir() if item.is_dir()] == ["Game"]


def test_a_linked_package_folder_in_a_store_is_named_and_not_followed(cli_world: CliWorld, tmp_path: Path) -> None:
    """A link is passed over like everywhere in gupkg, but not silently."""
    put(tmp_path / "Elsewhere", "2.0")
    (tmp_path / "Store").mkdir()
    _winapi.CreateJunction(str(tmp_path / "Elsewhere" / "Game"), str(tmp_path / "Store" / "Game"))
    use_stores(cli_world, tmp_path / "Store")

    result = cli_world.cli("install", "Game")

    assert result.code != 0 and "is a link and is not followed" in result.err
