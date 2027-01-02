"""Cover one version name for one set of files (issue 044): what may be packed, versions of the user's own, and lists nobody can trust.

Behaviour covered: gupkg makes a file list of an upstream version only when it built ``App`` itself; changed files are packed only under
``VERSION.local.N``, which has a recipe without an upstream and is taken only when it is named; an archive of other files is never
replaced, and a stopped run leaves what was there; files that an older gupkg accepted into the list survive ``cleanup`` and
``--refresh``; ``cleanup`` may rely on the file in ``src`` that ``App`` is made from, when it has the download checksum.

Real: the engine, the command line, real folders and, in the ``process`` tests, the bundled 7-Zip. Mocked: ``FakeSystem``.
Out of scope: how an archive is made and unpacked (``test_engine_packed.py``) and the order of sources (``test_cli_source.py``).
"""

from __future__ import annotations

import hashlib
import os
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest

from gupkg.catalog.catalog import Catalog
from gupkg.engine import lifecycle, packed
from gupkg.engine.appbuild import populate_version
from gupkg.engine.filelog import read_log, scan_app, write_log
from gupkg.engine.planner import needs_app
from gupkg.engine.receipts import read_receipt, update_receipt
from gupkg.model.manifest import parse_manifest
from gupkg.model.plan import PackageResult, Request
from gupkg.model.state import known_candidates
from gupkg.services.unpack.sevenzip import SevenZip
from tests.support.cli import CliWorld
from tests.support.engine import BASE_URL, World, current, pkg_text

INSTALLER = '[source.installer]\nrun = ["/S", "/D=$App"]\n'


def do(world: World, operation: str, selector: str, **options) -> PackageResult:
    """Run one request of any operation and return its result."""
    return lifecycle.run_batch(world.engine, [Request(operation, selector, **options)]).results[0]


def run(world: CliWorld, *words: str, code: int = 0) -> str:
    """Run a command that must end with *code* and return everything it printed."""
    result = world.cli(*words)
    assert result.code == code, result.out + result.err
    return result.out + result.err


def install(world: World, *versions: str, shipped: bool = False, **options) -> Path:
    """Install the versions of ``tool`` one after the other, and return the package root."""
    for version in versions:
        (world.publish_shipped if shipped else world.publish)("tool", version, **options)
        assert do(world, "install", f"tool@{version}").ok
    return world.user / "tool"


def program(package: Path, version: str) -> Path:
    """Return the path of the program of a version."""
    return package / version / "App" / "app.exe"


def accept(package: Path, version: str, text: str = "modded") -> None:
    """Change the program and write it into the file list, as ``pkg accept`` of an older gupkg did."""
    program(package, version).write_text(text, encoding="utf-8")
    write_log(package / version, scan_app(package / version / "App"))


def rewrite(file: Path, data: bytes) -> None:
    """Change a file so that its size and its time stay."""
    times = os.stat(file)
    assert times.st_size == len(data)
    file.write_bytes(data)
    os.utime(file, ns=(times.st_atime_ns, times.st_mtime_ns))


def kept_texts(package: Path) -> list[str]:
    """Return the texts of the programs that were put aside."""
    return [path.read_text(encoding="utf-8") for path in (package / ".gupkg" / "replaced").rglob("app.exe")]


def tree(folder: Path) -> dict[str, bytes]:
    """Return every file below *folder* with its content."""
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in sorted(folder.rglob("*")) if path.is_file()}


# ---------------------------------------------------------------------------
# Who writes a file list
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("operation", ["install", "switch"], ids=str)
@pytest.mark.parametrize("shipped", [False, True], ids=["upstream", "no-upstream"])
def test_a_list_of_files_that_are_found_is_made_only_without_an_upstream(world: World, operation: str, shipped: bool) -> None:
    """Files that gupkg did not install must not pass for the vendor's; the files of a version without a vendor are what it is."""
    if operation == "switch":
        install(world, "2.0")
    world.publish("tool", "1.0")
    if shipped:
        world.publish_shipped("tool", "1.0")
    package = world.user / "tool"
    program(package, "1.0").parent.mkdir(exist_ok=True)
    program(package, "1.0").write_text("whose?", encoding="utf-8")

    done = do(world, "switch", "tool", version="1.0") if operation == "switch" else do(world, "install", "tool")

    assert done.ok and current(package) == "1.0" and (package / "1.0" / "App.files").is_file() is shipped
    assert ("built" in read_receipt(package, "1.0").data) is shipped
    checked = do(world, "verify", "tool")
    assert checked.ok and ("no file list" in str(checked.to_data())) is not shipped


@pytest.mark.unit
def test_a_rebuild_with_other_files_moves_the_archive_away_with_its_own_list(world: World) -> None:
    """One list describes both copies, so an archive that the new list does not fit leaves together with the old list."""
    package = install(world, "1.0")
    folder = package / "1.0"
    (folder / "src").mkdir()
    (folder / "src" / "App.7z").write_bytes(b"archive of the first build")
    manifest = parse_manifest((folder / "pkg.toml").read_text(encoding="utf-8"))

    def build() -> None:
        """Build the version from its address, whatever its src has."""
        populate_version(world.engine, world.scope, package, folder, manifest, name="tool", version="1.0", skip=None, replace=True)

    # The same files again: the archive is as good as before.
    build()
    assert (folder / "src" / "App.7z").is_file() and not list((package / ".gupkg").rglob("App.7z"))

    # The build now gives another file.
    write_log(folder, {**read_log(folder), "dated.txt": next(iter(read_log(folder).values()))})
    first = (folder / "App.files").read_bytes()
    build()
    aside = [item for item in (package / ".gupkg" / "replaced").iterdir() if (item / "App.7z").is_file()]
    assert not (folder / "src" / "App.7z").exists() and len(aside) == 1
    assert (aside[0] / "App.7z").read_bytes() == b"archive of the first build" and (aside[0] / "App.files").read_bytes() == first
    assert read_log(folder).keys() == {"app.exe"}


# ---------------------------------------------------------------------------
# Files that an older gupkg accepted
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("trace", ["younger-list", "no-time", "packed-once"], ids=str)
def test_files_accepted_by_an_older_gupkg_survive_cleanup_and_a_refresh(world: World, trace: str) -> None:
    """They are kept until the version is built again, which makes a list that can be trusted."""
    # Arrange: an old version whose list may have been changed, by each of the signs for it.
    package = install(world, "1.0")
    accept(package, "1.0")
    install(world, "2.0")
    if trace != "younger-list":
        os.utime(package / "1.0" / "App.files", (0, 0))
        update_receipt(package, "1.0", {"built": None} if trace == "no-time" else {"packed": {"size": 1}})

    # Act and assert: cleanup keeps it, and verify of the package says which version it is.
    cleaned = do(world, "cleanup", "tool", keep=0)
    assert program(package, "1.0").read_text(encoding="utf-8") == "modded" and "may name files that you changed" in str(cleaned.details["kept"])
    noted = do(world, "verify", "tool")
    assert noted.ok and "tool 1.0: its file list may name files" in str(noted.to_data()) and "tool 2.0: its" not in str(noted.to_data())

    # A refresh puts all of the old App aside and ends the doubt.
    world.engine.yes = True
    assert do(world, "install", "tool@1.0", refresh=True).ok and kept_texts(package) == ["modded"]
    assert "may name files" not in str(do(world, "verify", "tool").to_data())
    assert do(world, "switch", "tool", version="2.0").ok and do(world, "cleanup", "tool", keep=0).details["apps"] == ["1.0"]


@pytest.mark.process
def test_accepted_files_stay_suspect_when_they_are_packed_and_unpacked(world: World) -> None:
    """Only a version name of their own, or a new build, ends it: an archive made by an older gupkg is no proof of anything."""
    # Arrange: what an older gupkg leaves: an accepted list and an archive of these files.
    package = install(world, "1.0", "2.0")
    assert do(world, "pack", "tool").ok
    (package / "1.0" / "src").rename(package / "1.0" / "first")
    accept(package, "1.0")
    refused = do(world, "pack", "tool@1.0")
    assert not refused.ok and "--as 1.0.local.1" in refused.error["message"] and "--refresh" in refused.error["message"]
    own = do(world, "pack", "tool@1.0", as_version="1.0.local.1")
    assert own.ok, own.error
    (package / "1.0" / "src").mkdir()
    (package / "1.0" / "src" / "App.7z").write_bytes((package / "1.0.local.1" / "src" / "App.7z").read_bytes())
    for item in sorted((package / "1.0" / "App").rglob("*"), reverse=True):
        item.unlink()
    (package / "1.0" / "App").rmdir()

    assert "keeps its App" not in str(do(world, "verify", "tool").to_data()), "there is no App"

    # Act: unpack it, and leave it again; cleanup may delete what the archive has.
    assert do(world, "switch", "tool", version="1.0").ok and do(world, "switch", "tool", version="2.0").ok
    again = do(world, "pack", "tool@1.0")
    assert not again.ok and "--refresh --ignore-saved" in again.error["message"], "--refresh alone would unpack the same files again"
    assert do(world, "cleanup", "tool", keep=5).details["apps"] == ["1.0"]

    assert do(world, "switch", "tool", version="1.0").ok and program(package, "1.0").read_text(encoding="utf-8") == "modded"

    # An archive of other files is no copy of them.
    accept(package, "1.0", "modded twice")
    assert do(world, "switch", "tool", version="2.0").ok and do(world, "cleanup", "tool", keep=0).details["apps"] == []
    assert program(package, "1.0").read_text(encoding="utf-8") == "modded twice"


@pytest.mark.process
def test_the_way_to_the_original_that_is_named_for_a_file_in_src_works(world: World) -> None:
    """Such a version has no address to go to, so the archive of the doubtful files has to leave ``src`` first."""
    # Arrange: a version made from a file in src, with an accepted change and an archive of it.
    package = install(world, "1.0")
    data, folder = world.fake.urls[f"{BASE_URL}/tool-1.0.zip"], package / "1.0"
    data = getattr(data, "body", data)
    (folder / "src").mkdir()
    (folder / "src" / "tool.zip").write_bytes(data)
    (folder / "pkg.toml").write_text(f'format = 2\n[source]\nfile = "tool.zip"\nsha256 = "{hashlib.sha256(data).hexdigest()}"\n', encoding="utf-8")
    accept(package, "1.0")
    (folder / "src" / "App.7z").write_bytes(b"an archive of these files")

    # Act: follow the hint.
    said = str(do(world, "verify", "tool").to_data())
    (folder / "src" / "App.7z").rename(package.parent / "App.7z")
    done = do(world, "install", "tool@1.0", refresh=True)

    assert "--ignore-saved" not in said and "move App.7z out of" in said and "install tool@1.0 --refresh" in said
    assert done.ok and program(package, "1.0").read_text(encoding="utf-8") == "tool 1.0\n"
    assert [path.read_text(encoding="utf-8") for path in (package / ".gupkg" / "replaced").rglob("app.exe")] == ["modded"]


# ---------------------------------------------------------------------------
# What is packed, and under which name
# ---------------------------------------------------------------------------


@pytest.mark.process
def test_changed_files_are_packed_only_under_a_name_of_their_own(world: World) -> None:
    """Refused as 1.0; as 1.0.local.1 they can be switched to and back, and the version that they came from is as it was."""
    package = install(world, "1.0", tables='[portable]\npersist = ["conf"]\n', members={"app.exe": "MZ", "notes/a.txt": "a"})
    assert do(world, "persist", "tool", paths=("notes",)).ok
    mod = package / "1.0" / "App" / "mod.dll"
    mod.write_text("mod", encoding="utf-8")
    before = tree(package / "1.0")

    refused = do(world, "pack", "tool@1.0")
    packed = do(world, "pack", "tool@1.0", as_version="1.0.local.1")

    # The old version, the active one and the list of 1.0 are untouched; the new recipe has no upstream and all persisted paths.
    assert not refused.ok and "added: mod.dll" in refused.error["message"] and "--as 1.0.local.1" in refused.error["message"]
    assert packed.ok and tree(package / "1.0") == before and current(package) == "1.0"
    recipe = tomllib.loads((package / "1.0.local.1" / "pkg.toml").read_text(encoding="utf-8"))
    assert "source" not in recipe and recipe["portable"]["persist"] == ["conf", "notes"]
    assert sorted(tree(package / "1.0.local.1")) == ["App.files", "pkg.toml", "src/App.7z"]

    # There and back.
    assert do(world, "switch", "tool", version="1.0.local.1").ok and do(world, "verify", "tool", full=True).ok
    assert (package / "1.0.local.1" / "App" / "mod.dll").is_file()
    assert do(world, "switch", "tool", version="1.0").ok and mod.is_file() and not (package / ".gupkg" / "hold.toml").exists()
    assert do(world, "cleanup", "tool", keep=0).details["apps"] == ["1.0.local.1"]
    assert (package / "1.0.local.1" / "src" / "App.7z").is_file() and not do(world, "pack", "tool@1.0", as_version="1.0.local.1").ok


@pytest.mark.process
def test_a_version_of_its_own_has_no_steps_that_would_run_again(world: World) -> None:
    """Its archive is the finished program: [source] and [[prepare]] leave the recipe, and everything else stays."""
    package = install(world, "1.0")
    recipe = package / "1.0" / "pkg.toml"
    recipe.write_text(
        recipe.read_text(encoding="utf-8") + '\n[[prepare]]\nmodule = "pkg.local/step.py"\n\n[[shim]]\nname = "tool"\ntarget = "$App\\\\app.exe"\n', encoding="utf-8",
    )
    (package / "1.0" / "pkg.local").mkdir()
    (package / "1.0" / "pkg.local" / "step.py").write_text("PKG_MODULE_API = 2\n\n\ndef run(ctx):\n    pass\n", encoding="utf-8")

    assert do(world, "pack", "tool@1.0", as_version="1.0.local.1").ok

    made = tomllib.loads((package / "1.0.local.1" / "pkg.toml").read_text(encoding="utf-8"))
    assert made == {key: value for key, value in tomllib.loads(recipe.read_text(encoding="utf-8")).items() if key not in ("source", "prepare")}
    assert (package / "1.0.local.1" / "pkg.local" / "step.py").is_file()


@pytest.mark.unit
@pytest.mark.parametrize("name", ["1.0", "1.1.local.1", "1.0.dlc1", "1.0.local.", "1.0.local.x", "1.0.local.1/x"],
                         ids=["no-number", "other-version", "other-suffix", "nothing-after", "no-digit", "a-path"])
def test_a_name_that_would_sort_wrong_is_refused(world: World, name: str) -> None:
    """What stands before the marker is the packed version, and a number follows."""
    package = install(world, "1.0")

    result = do(world, "pack", "tool@1.0", as_version=name)

    assert not result.ok and "1.0.local.N" in result.error["message"] and [item.name for item in package.iterdir() if item.name.startswith("1")] == ["1.0"]


@pytest.mark.process
@pytest.mark.parametrize("where", ["root", "source"], ids=str)
def test_an_archive_of_other_files_is_never_replaced(cli_world: CliWorld, tmp_path: Path, where: str) -> None:
    """An adopted game that changed after it was packed: its number would mean two things, also when only a source has the first one."""
    # Arrange: the archive is in the root or only in a source; then a patch changes the game.
    cli_world.publish_shipped("tool", "1.0")
    run(cli_world, "install", "tool")
    run(cli_world, "source", "add", "backup", str(tmp_path / "Backup"))
    run(cli_world, "pkg", "pack", "tool@1.0", *(() if where == "root" else ("-o", "backup")))
    package = cli_world.user / "tool"
    program(package, "1.0").write_text("patched", encoding="utf-8")
    before = tree(package / "1.0"), tree(tmp_path / "Backup")

    # Act and assert: refused here and there, and everything is as it was.
    for words in ((), ("-o", "backup")):
        said = run(cli_world, "pkg", "pack", "tool@1.0", *words, code=3)
        assert "--as 1.0.local.1" in said and "other files" in said
        assert "no old version has an App" not in said, "the last lines give the reason"
    assert (tree(package / "1.0"), tree(tmp_path / "Backup")) == before
    assert "gupkg switch tool 1.0.local.1" in run(cli_world, "pkg", "pack", "tool@1.0", "--as", "1.0.local.1")
    assert "exists already" in run(cli_world, "pkg", "pack", "tool@1.0", "-o", "backup", "--as", "1.0.local.1", code=3)


@pytest.mark.process
@pytest.mark.parametrize("listed", [True, False], ids=["with-list", "without-list"])
@pytest.mark.parametrize("how", ["renamed", "swapped"], ids=str)
def test_an_archive_with_the_same_contents_under_other_names_is_another_one(world: World, how: str, listed: bool) -> None:
    """The names are a part of the files: neither pack nor cleanup may take it for a copy of ``App``."""
    world.publish_shipped("tool", "1.0", files={"app.exe": "MZ", "a.dll": "aaa", "b.dll": "bbb"})
    world.publish_shipped("tool", "2.0")
    assert do(world, "install", "tool@1.0").ok and do(world, "pack", "tool@1.0").ok
    folder = world.user / "tool" / "1.0"
    (folder / "App" / "a.dll").rename(folder / "App" / "a.dll.off")
    if how == "swapped":
        (folder / "App" / "b.dll").rename(folder / "App" / "a.dll")
        (folder / "App" / "a.dll.off").rename(folder / "App" / "b.dll")
    if not listed:
        (folder / "App.files").unlink()
    before = tree(folder)

    refused = do(world, "pack", "tool@1.0")
    assert do(world, "switch", "tool", version="2.0").ok
    cleaned = do(world, "cleanup", "tool", keep=0)

    assert not refused.ok and "other files" in refused.error["message"]
    assert cleaned.details["apps"] == [] and tree(folder) == before

    # Also when the list was made of App by somebody else, the archive itself is asked for the names.
    write_log(folder, scan_app(folder / "App"))
    assert do(world, "cleanup", "tool", keep=0).details["apps"] == [] and (folder / "App").is_dir()


@pytest.mark.process
def test_names_that_7_zip_cannot_print_are_packed_and_found_again(world: World) -> None:
    """Its listing cuts them short, so such an archive is known by its file list, and without one it is not taken for the same."""
    names = [" lead.txt", "end\u00a0", "x\u2028y.txt", "\ud800z.txt", "\u00df.txt"]
    world.publish_shipped("tool", "1.0", files={"app.exe": "MZ", **{name: f"text {number}" for number, name in enumerate(names)}})
    assert do(world, "install", "tool").ok

    packed = do(world, "pack", "tool@1.0")
    assert packed.ok, packed.error
    assert do(world, "pack", "tool@1.0").details["present"] == ["1.0"]

    (world.user / "tool" / "1.0" / "App.files").unlink()
    assert not do(world, "pack", "tool@1.0").ok


@pytest.mark.process
@pytest.mark.parametrize("listed", [True, False], ids=["with-list", "without-list"])
@pytest.mark.parametrize(
    ("before", "after", "same"),
    [
        pytest.param("stra\u00dfe.txt", "strasse.txt", False, id="sharp-s"), pytest.param("\u017f.txt", "s.txt", False, id="long-s"),
        pytest.param("K.txt", "\u212a.txt", False, id="kelvin"), pytest.param("\U00010428.txt", "\U00010400.txt", False, id="beyond-16-bits"),
        pytest.param("\u00e4.txt", "\u00c4.TXT", True, id="letter-case"),
    ],
)
def test_names_are_the_same_when_windows_says_so(world: World, before: str, after: str, same: bool, listed: bool) -> None:
    """Windows compares upper case letter by letter; whatever it takes for two files must not count as one."""
    world.publish_shipped("tool", "1.0", files={"app.exe": "MZ", before: "text"})
    world.publish_shipped("tool", "2.0")
    assert do(world, "install", "tool@1.0").ok and do(world, "pack", "tool@1.0").ok
    folder = world.user / "tool" / "1.0"
    if not listed:
        (folder / "App.files").unlink()
    assert (folder / "App" / after).exists() is same
    (folder / "App" / before).rename(folder / "App" / after)

    again = do(world, "pack", "tool@1.0")
    if not listed:
        write_log(folder, scan_app(folder / "App"))
    assert do(world, "switch", "tool", version="2.0").ok
    cleaned = do(world, "cleanup", "tool", keep=0)

    assert again.ok is same and cleaned.details["apps"] == (["1.0"] if same else [])


@pytest.mark.process
@pytest.mark.parametrize("where", ["root", "source"], ids=str)
@pytest.mark.parametrize("damaged", [True, False], ids=["damaged", "intact"])
def test_an_archive_without_a_list_gets_one_of_its_contents_under_its_own_name(
    cli_world: CliWorld, tmp_path: Path, where: str, damaged: bool,
) -> None:
    """There is nothing to compare it with, so all of it is read: a damaged one is no version."""
    for version in ("1.0", "2.0"):
        cli_world.publish("tool", version, members={"app.exe": version * 50, "lib/a.dll": "a"})
        run(cli_world, "install", f"tool@{version}")
    run(cli_world, "source", "add", "backup", str(tmp_path / "Backup"))
    run(cli_world, "pkg", "pack", "tool@1.0")
    run(cli_world, "cleanup", "tool")
    folder = cli_world.user / "tool" / "1.0"
    archive = folder / "src" / "App.7z"
    (folder / "App.files").unlink()
    if damaged:
        content = bytearray(archive.read_bytes())
        content[34] ^= 0xFF
        archive.write_bytes(content)

    run(cli_world, "pkg", "pack", "tool@1.0", "--as", "1.0.local.1", *(("-o", "backup") if where == "source" else ()), code=3 if damaged else 0)

    package = tmp_path / "Backup" / "tool" if where == "source" else cli_world.user / "tool"
    made = package / "1.0.local.1"
    assert made.exists() is not damaged and not list(package.glob(".pack*")) and not list((cli_world.user / "tool" / ".gupkg" / "work").iterdir())
    if not damaged:
        assert read_log(made).keys() == {"app.exe", "lib/a.dll"} and (made / "src" / "App.certificate").is_file() is (where == "source")
        run(cli_world, "switch", "tool", "1.0.local.1")


@pytest.mark.process
def test_an_archive_without_a_list_can_be_copied_to_a_source_again(cli_world: CliWorld, tmp_path: Path) -> None:
    """The list that the copy gets is made of the contents of the archive, so the root gets it too and the second run knows the copy."""
    for version in ("1.0", "2.0"):
        cli_world.publish_shipped("tool", version)
        run(cli_world, "install", f"tool@{version}")
    run(cli_world, "source", "add", "backup", str(tmp_path / "Backup"))
    run(cli_world, "pkg", "pack", "tool@1.0")
    run(cli_world, "cleanup", "tool")
    (cli_world.user / "tool" / "1.0" / "App.files").unlink()

    run(cli_world, "pkg", "pack", "tool@1.0", "-o", "backup")

    assert "already in backup" in run(cli_world, "pkg", "pack", "tool@1.0", "-o", "backup")
    assert read_log(cli_world.user / "tool" / "1.0").keys() == {"app.exe"}


@pytest.mark.process
def test_a_changed_marker_goes_into_the_recipe_of_an_own_version(world: World) -> None:
    """A marker is not in the archive but made from the recipe, so the text of today has to be there; what is no text is refused by name."""
    package = install(world, "1.0", tables='[portable]\nmarkers = ["empty.ini", "gone.ini", {path = "portable.ini", content = "default"}]\n')
    marker = package / "1.0" / "App" / "portable.ini"
    (package / "1.0" / "App" / "gone.ini").unlink()
    text = "[user]\r\nname = \"\u00e4\"\n"
    marker.write_bytes(text.encode("utf-8"))

    assert do(world, "pack", "tool@1.0", as_version="1.0.local.1").ok
    assert do(world, "switch", "tool", version="1.0.local.1").ok
    assert (package / "1.0.local.1" / "App" / "portable.ini").read_bytes() == text.encode("utf-8")
    assert (package / "1.0.local.1" / "App" / "empty.ini").read_bytes() == b""
    assert not (package / "1.0.local.1" / "App" / "gone.ini").exists(), "the user deleted it"

    # The archive of 1.0 itself does not have that text, but the own version writes it. Of another text App is the only place.
    packed = do(world, "pack", "tool@1.0")
    assert packed.ok and any(str(marker) in line and "version 1.0.local.1 already" in line and "--as" not in line for line in packed.warnings)
    marker.write_bytes(b"\xff\xfe\x00")
    refused = do(world, "pack", "tool@1.0", as_version="1.0.local.2")
    assert not refused.ok and "portable.ini" in refused.error["message"] and not (package / "1.0.local.2").exists()
    cleaned = do(world, "cleanup", "tool", keep=0)
    assert marker.is_file() and "portable.ini" in str(cleaned.details["kept"]) and "--as 1.0.local.2" in str(cleaned.details["kept"])

    marker.write_bytes(text.encode("utf-8"))
    assert do(world, "cleanup", "tool", keep=0).details["apps"] == ["1.0"]


@pytest.mark.process
def test_deleted_markers_and_folders_in_the_place_of_one_are_no_part_of_an_own_recipe(world: World) -> None:
    """With no marker left the recipe has none; a folder is named for what it is, and what the message says to do helps."""
    package = install(world, "1.0", tables='[portable]\nmarkers = ["portable.ini"]\n')
    marker = package / "1.0" / "App" / "portable.ini"
    marker.unlink()
    assert do(world, "pack", "tool@1.0", as_version="1.0.local.1").ok
    assert "markers" not in tomllib.loads((package / "1.0.local.1" / "pkg.toml").read_text(encoding="utf-8"))["portable"]

    marker.mkdir()
    (marker / "save.txt").write_text("save", encoding="utf-8")
    refused = do(world, "pack", "tool@1.0", as_version="1.0.local.2")
    assert not refused.ok and f"{marker} is a folder" in refused.error["message"] and "denied" not in refused.error["message"]

    recipe = package / "1.0" / "pkg.toml"
    recipe.write_text(recipe.read_text(encoding="utf-8").replace('markers = ["portable.ini"]', ""), encoding="utf-8")
    assert do(world, "pack", "tool@1.0", as_version="1.0.local.2").ok
    assert "portable.ini/save.txt" in read_log(package / "1.0.local.2")


@pytest.mark.process
@pytest.mark.parametrize("output", [None, "backup"], ids=["in-place", "to-a-source"])
@pytest.mark.parametrize("change", ["text", "folder"], ids=str)
def test_packing_under_the_same_name_says_which_marker_is_not_in_the_archive(cli_world: CliWorld, tmp_path: Path, change: str, output: str | None) -> None:
    """Each run that leaves an edited marker, or a folder in its place, out of the archive names it and the way to keep it, which works."""
    package = install(cli_world, "1.0", tables='[portable]\nmarkers = ["portable.ini"]\n')
    run(cli_world, "source", "add", "backup", str(tmp_path / "Backup"))
    words = ("pkg", "pack", "tool@1.0", *(("-o", output) if output else ()))
    assert "portable.ini" not in run(cli_world, *words), "the marker is the one that the recipe writes"
    marker = package / "1.0" / "App" / "portable.ini"
    if change == "folder":
        marker.unlink()
        marker.mkdir()
    (marker / "save.txt" if change == "folder" else marker).write_text("mine", encoding="utf-8")

    # The archive is there already in both runs, and the second one has the warning in its document too.
    said, document = run(cli_world, *words), cli_world.cli(*words, "--json").document()

    warning = next(text for text in document["results"][0]["warnings"] if str(marker) in text)
    assert "pkg pack tool@1.0 --as 1.0.local.1" in warning and "--as 1.0.local.1" in said and "portable.ini" in said
    assert ("out of `[portable] markers` in" in warning) is (change == "folder")

    # What the warning says to do puts the change into an own version.
    if change == "folder":
        recipe = package / "1.0" / "pkg.toml"
        recipe.write_text(recipe.read_text(encoding="utf-8").replace('markers = ["portable.ini"]', ""), encoding="utf-8")
    run(cli_world, "pkg", "pack", "tool@1.0", "--as", "1.0.local.1")
    run(cli_world, "switch", "tool", "1.0.local.1")
    kept = package / "1.0.local.1" / "App" / "portable.ini"
    assert (kept / "save.txt" if change == "folder" else kept).read_text(encoding="utf-8") == "mine"


@pytest.mark.process
@pytest.mark.parametrize("way", ["refresh", "fix", "browser"], ids=str)
def test_a_marker_that_differs_from_the_new_one_is_kept_and_named(cli_world: CliWorld, way: str) -> None:
    """No list, archive or vendor has the text that the user wrote into it, so a replaced ``App`` must not take it along."""
    # Arrange: changed texts in two markers, one of which is a folder of the vendor, and a broken program.
    version = "1.0-autoupdate" if way == "browser" else "1.0"
    tables = '[portable]\nmarkers = ["same.ini", {path = "sub/portable.ini", content = "default"}, "data"]\n'
    package = install(cli_world, version, tables=tables, members={"app.exe": "MZ", "data/vendor.txt": "v"})
    if way == "fix":
        run(cli_world, "pkg", "pack", "tool@1.0")
    app = package / version / "App"
    (app / "sub" / "portable.ini").write_text("USER", encoding="utf-8")
    (app / "data" / "mine.txt").write_text("MINE", encoding="utf-8")
    program(package, version).write_text("broken", encoding="utf-8")

    said = run(cli_world, *(("verify", "tool", "--fix") if way == "fix" else ("install", "tool", "--refresh")), "--yes").replace("\\", "/")

    assert program(package, version).read_text(encoding="utf-8") == "MZ" and (app / "sub" / "portable.ini").read_text(encoding="utf-8") == "default"
    kept = {name.split("/", 1)[1]: text for name, text in tree(package / ".gupkg" / "replaced").items()}
    wanted = {"sub/portable.ini": b"USER", "data/mine.txt": b"MINE"}
    if way != "browser":
        wanted["app.exe"] = b"broken"
    if way == "fix":
        wanted["data/vendor.txt"] = b"v"  # the archive holds nothing in the place of a marker
    assert kept == wanted
    line = next(item for item in said.splitlines() if "they are kept in" in item)
    assert "sub/portable.ini" in line and "data/mine.txt" in line and "same.ini" not in line


@pytest.mark.process
@pytest.mark.parametrize("case", ["vendors", "changed", "no-record", "packed", "in-a-source", "browser"], ids=str)
def test_cleanup_drops_an_app_with_the_marker_of_the_vendor(cli_world: CliWorld, tmp_path: Path, case: str) -> None:
    """It comes again with the download; unpacking would write the text of the recipe, and nobody may be blamed for a text of the vendor."""
    old = "1.0-autoupdate" if case == "browser" else "1.0"
    tables = '[portable]\nmarkers = ["portable.ini"]\n'
    package = install(cli_world, old, "2.0", tables=tables, members={"app.exe": "MZ", "portable.ini": "[vendor]"})
    marker = package / old / "App" / "portable.ini"
    if case in ("changed", "browser"):
        marker.write_text("USER", encoding="utf-8")
    if case == "no-record":
        update_receipt(package, "1.0", {"markers": None})
    if case == "in-a-source":
        run(cli_world, "source", "add", "backup", str(tmp_path / "Backup"))
    if case in ("packed", "in-a-source"):
        run(cli_world, "pkg", "pack", "tool@1.0", *(() if case == "packed" else ("-o", "backup")))

    said = run(cli_world, "cleanup", "tool", "--keep", "0")

    assert marker.exists() is (case != "vendors"), said
    if case != "vendors":
        assert str(marker) in said and f"--as {old}.local.1" in said and ("was changed" in said) is (case in ("changed", "browser"))


@pytest.mark.process
@pytest.mark.parametrize("output", [None, "backup"], ids=["in-the-root", "in-a-source"])
@pytest.mark.parametrize("change", ["changed", "accepted", "no-upstream"], ids=str)
def test_changed_files_that_an_own_version_has_are_not_packed_again_and_may_go(
    cli_world: CliWorld, tmp_path: Path, change: str, output: str | None,
) -> None:
    """Every message names the version that there is and ``cleanup``, which then deletes the App, and no further number.

    A copy in a source is used only when the user wants no other version, as for every version.
    """
    keep = ("--keep", "0") if output else ()
    package = install(cli_world, "1.0", shipped=change == "no-upstream")
    run(cli_world, "source", "add", "backup", str(tmp_path / "Backup"))
    accept(package, "1.0") if change == "accepted" else program(package, "1.0").write_text("modded", encoding="utf-8")
    where = ("-o", output) if output else ()
    run(cli_world, "pkg", "pack", "tool@1.0", "--as", "1.0.local.1", *where)
    own = (package if output is None else tmp_path / "Backup" / "tool") / "1.0.local.1"

    # Act and assert: active or not, nothing advises or makes another archive.
    told = [run(cli_world, "verify", "tool", code=0 if change == "accepted" else 3)]
    install(cli_world, "2.0")
    told.append(run(cli_world, "pkg", "pack", "tool@1.0", "--as", "1.0.local.2", code=3))
    told.append(run(cli_world, "pkg", "pack", "tool@1.0", "--as", "1.0.local.2", "-o", "backup", code=3))
    if change != "no-upstream":
        told.append(run(cli_world, "pkg", "pack", "tool@1.0", code=3))
    for said in told:
        assert f"version 1.0.local.1 already ({own})" in said and "--as 1.0.local" not in said
    assert f"`{' '.join(('gupkg', 'cleanup', 'tool', *keep))}`" in told[0] and not (package / "1.0.local.2").exists() and not (tmp_path / "Backup" / "tool" / "1.0.local.2").exists()

    # Act and assert: cleanup deletes the App, and the changed files come back under their own name.
    if output:
        said = run(cli_world, "cleanup", "tool")
        assert f"are in {own}; `gupkg cleanup tool --keep 0` deletes this App" in said and program(package, "1.0").is_file()
    assert f"once {own} is known to have its files" in run(cli_world, "cleanup", "tool", *keep, "--plan") and program(package, "1.0").is_file()
    said = run(cli_world, "cleanup", "tool", *keep)
    assert not program(package, "1.0").exists() and f"are in {own}" in said
    run(cli_world, "switch", "tool", "1.0.local.1")
    assert program(package, "current").read_text(encoding="utf-8") == "modded"


@pytest.mark.process
@pytest.mark.parametrize("case", ["damaged", "changed-since", "other-marker", "other-list"], ids=str)
def test_an_own_version_that_does_not_have_all_of_the_files_saves_nothing(cli_world: CliWorld, case: str) -> None:
    """The archive and every file of App are read before the deletion; a list and a time that look right are not enough."""
    package = install(cli_world, "1.0", tables='[portable]\nmarkers = ["portable.ini"]\n')
    program(package, "1.0").write_text("modded", encoding="utf-8")
    (package / "1.0" / "App" / "portable.ini").write_text("mine", encoding="utf-8")
    run(cli_world, "pkg", "pack", "tool@1.0", "--as", "1.0.local.1")
    install(cli_world, "2.0")
    own, file = package / "1.0.local.1", program(package, "1.0")
    if case == "damaged":
        archive = own / "src" / "App.7z"
        data = archive.read_bytes()
        archive.write_bytes(data[:34] + bytes([data[34] ^ 255]) + data[35:])
    elif case == "changed-since":
        rewrite(file, b"MODDED")
    else:
        name, old, new = ("pkg.toml", "mine", "other") if case == "other-marker" else ("App.files", "app.exe", "app2.exe")
        (own / name).write_text((own / name).read_text(encoding="utf-8").replace(old, new), encoding="utf-8", newline="\n")
    before = tree(package / "1.0" / "App")

    said = run(cli_world, "cleanup", "tool", "--keep", "0")

    assert tree(package / "1.0" / "App") == before and "tool 1.0: nothing was deleted" in said
    assert {"damaged": "is damaged", "changed-since": f"not those of {own} any more"}.get(case, "--as 1.0.local.2") in said
    assert "1.0.local.1 already" not in said

    # What the message says can be done: the files of today are packed as another version, and nothing is packed a second time.
    if case == "changed-since":
        assert "gupkg pkg pack tool@1.0 --as 1.0.local.2" in said
        run(cli_world, "pkg", "pack", "tool@1.0", "--as", "1.0.local.2")
        run(cli_world, "cleanup", "tool")
        assert not file.exists() and (package / "1.0.local.2" / "src" / "App.7z").is_file()
    elif case == "damaged":
        said = run(cli_world, "pkg", "pack", "tool@1.0", "--as", "1.0.local.2", code=3)
        assert f"If its App.7z is damaged, move {own} away" in said
        own.rename(package.parent / "Elsewhere")
        run(cli_world, "pkg", "pack", "tool@1.0", "--as", "1.0.local.2")


@pytest.mark.process
def test_a_change_that_keeps_size_and_time_is_not_said_to_be_in_an_own_version(cli_world: CliWorld) -> None:
    """The own version has the files as they were installed, and App has another one now: only reading it shows that."""
    package = install(cli_world, "1.0")
    run(cli_world, "pkg", "pack", "tool@1.0", "--as", "1.0.local.1")
    install(cli_world, "2.0")
    file = program(package, "1.0")
    rewrite(file, file.read_bytes().swapcase())

    said = run(cli_world, "cleanup", "tool", "--keep", "0")

    assert file.is_file() and "differ from the installed ones" in said
    assert "1.0.local.1 already" not in said and "--as 1.0.local.2" in said


@pytest.mark.process
@pytest.mark.parametrize("own", [True, False], ids=["own-version", "same-version"])
def test_a_marker_that_changes_while_the_archive_is_read_is_kept(cli_world: CliWorld, monkeypatch: pytest.MonkeyPatch, own: bool) -> None:
    """A program that still runs can write its settings then, and no list has such a file."""
    package = install(cli_world, "1.0", tables='[portable]\nmarkers = ["portable.ini"]\n')
    if own:
        program(package, "1.0").write_text("modded", encoding="utf-8")
    run(cli_world, "pkg", "pack", "tool@1.0", *(("--as", "1.0.local.1") if own else ()))
    install(cli_world, "2.0")
    marker, real = package / "1.0" / "App" / "portable.ini", SevenZip.test

    def read(*args: object, **options: object) -> object:
        """Read the archive, and let the program write meanwhile."""
        done = real(*args, **options)
        marker.write_text("mine now", encoding="utf-8")
        return done

    monkeypatch.setattr(SevenZip, "test", read)
    said = run(cli_world, "cleanup", "tool")

    assert marker.read_text(encoding="utf-8") == "mine now" and "portable changed while the other copy was read" in said


@pytest.mark.process
def test_the_suggested_name_is_free_in_the_root_and_in_the_sources(cli_world: CliWorld, tmp_path: Path) -> None:
    """Whoever copies the command from a message must not be refused; the command is in the last lines too, which are cut."""
    names = {f"a file with a long name, number {number}.txt": "x" for number in range(9)}
    cli_world.publish("tool", "1.0", members={"app.exe": "MZ", **names})
    run(cli_world, "install", "tool")
    run(cli_world, "source", "add", "backup", str(tmp_path / "Backup"))
    run(cli_world, "pkg", "pack", "tool@1.0", "-o", "backup", "--as", "1.0.local.1")
    (cli_world.user / "tool" / "1.0.local.2").mkdir()
    for name in names:
        (cli_world.user / "tool" / "1.0" / "App" / name).write_text("changed", encoding="utf-8")

    for words in (("pkg", "pack", "tool@1.0"), ("pkg", "pack", "tool@1.0", "-o", "backup"), ("verify", "tool")):
        said = run(cli_world, *words, code=3)
        assert "gupkg pkg pack tool@1.0 --as 1.0.local.3" in said.split("==> Failed")[1] and "1.0.local.1" not in said


@pytest.mark.process
@pytest.mark.parametrize("words", [(), ("--as", "1.0.local.1")], ids=["same-name", "own-name"])
def test_a_pack_that_is_stopped_before_the_end_leaves_what_was_there(
    world: World, monkeypatch: pytest.MonkeyPatch, words: tuple[str, ...],
) -> None:
    """Ctrl-C while the archive is read back: the old list still fits the old, damaged archive, and no folder looks like a version."""
    package = install(world, "1.0", shipped=True)
    (package / "1.0" / "src").mkdir()
    (package / "1.0" / "src" / "App.7z").write_bytes(b"junk")
    program(package, "1.0").write_text("patched", encoding="utf-8")
    before = tree(package / "1.0")

    def stopped(*_args: object, **_options: object) -> None:
        """Stop like Ctrl-C."""
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("gupkg.services.unpack.sevenzip.SevenZip.test", stopped)
        with pytest.raises(KeyboardInterrupt):
            do(world, "pack", "tool@1.0", as_version=words[1] if words else None)

    assert tree(package / "1.0") == before and not (package / "1.0.local.1").exists()

    # Run again, it is done; the damaged archive was of other files, so it is put aside.
    assert do(world, "pack", "tool@1.0", as_version=words[1] if words else None).ok
    aside = [path.read_bytes() for path in (package / ".gupkg").rglob("App.7z")]
    assert aside == ([] if words else [b"junk"]) and do(world, "verify", "tool", full=True).ok is not bool(words)


@pytest.mark.process
@pytest.mark.parametrize("words", [(), ("--as", "1.0.local.1")], ids=["same-name", "own-name"])
def test_a_pack_whose_last_rename_fails_leaves_what_was_there(world: World, words: tuple[str, ...]) -> None:
    """A file that is in use is reported; the version, its list and its damaged archive of other files are as they were."""
    package = install(world, "1.0", shipped=True)
    (package / "1.0" / "src").mkdir()
    (package / "1.0" / "src" / "App.7z").write_bytes(b"junk")
    program(package, "1.0").write_text("patched", encoding="utf-8")
    before = tree(package / "1.0")

    def in_use(source: Path, _destination: Path) -> None:
        """Refuse like Windows does for an open file."""
        raise PermissionError(13, "in use", str(source))

    request = Request("pack", "tool@1.0", as_version=words[1] if words else None)
    result = lifecycle.run_batch(replace(world.engine, replace=in_use), [request]).results[0]

    assert not result.ok and "in use" in result.error["message"]
    assert tree(package / "1.0") == before and not (package / "1.0.local.1").exists()
    assert not [path for path in (package / ".gupkg" / "work").iterdir()]


@pytest.mark.process
def test_files_that_became_data_after_an_installation_do_not_block_packing(cli_world: CliWorld, tmp_path: Path) -> None:
    """The list and a copy from before `pkg persist` still name them; that is no difference in the program."""
    cli_world.publish("tool", "1.0", members={"app.exe": "MZ", "saves/first.txt": "vendor's"})
    run(cli_world, "install", "tool")
    run(cli_world, "source", "add", "backup", str(tmp_path / "Backup"))
    run(cli_world, "pkg", "pack", "tool@1.0")
    run(cli_world, "pkg", "pack", "tool@1.0", "-o", "backup")
    run(cli_world, "pkg", "persist", "tool", "saves")

    assert "with the same files already" in run(cli_world, "pkg", "pack", "tool@1.0")
    assert "already in backup" in run(cli_world, "pkg", "pack", "tool@1.0", "-o", "backup", "--check")


@pytest.mark.process
def test_unpacking_keeps_in_the_list_what_the_archive_still_has(world: World) -> None:
    """Other file times are noted, but the list goes on naming what became data, or it would no longer fit the archive."""
    package = install(world, "1.0", members={"app.exe": "MZ", "saves/first.txt": "vendor's"})
    assert do(world, "pack", "tool@1.0").ok and do(world, "persist", "tool", paths=("saves",)).ok
    install(world, "2.0")
    assert do(world, "cleanup", "tool").details["apps"] == ["1.0"]
    log = read_log(package / "1.0")
    write_log(package / "1.0", {path: replace(item, mtime_ns=item.mtime_ns + 1) for path, item in log.items()})
    os.utime(package / "1.0" / "App.files", (0, 0))  # a younger list would look like an accepted one

    assert do(world, "switch", "tool", version="1.0").ok and do(world, "switch", "tool", version="2.0").ok

    after = read_log(package / "1.0")
    assert after.keys() == log.keys() and after["app.exe"] == log["app.exe"]
    assert do(world, "pack", "tool@1.0").details["present"] == ["1.0"]
    assert do(world, "cleanup", "tool").details["apps"] == ["1.0"]


@pytest.mark.process
@pytest.mark.parametrize(("name", "version"), [("msys2", "1.0"), ("fox", "1.0-autoupdate")], ids=["package", "version-name"])
def test_a_program_that_updates_itself_is_packed_as_it_is(world: World, name: str, version: str) -> None:
    """Its files are never the vendor's for long, so they need no name of their own; the archive then allows its old App to go."""
    world.publish(name, version)
    assert do(world, "install", name).ok
    program(world.user / name, version).write_text("updated itself", encoding="utf-8")
    world.publish(name, "2.0")
    assert do(world, "update", f"{name}@2.0").ok

    assert do(world, "pack", name).ok and do(world, "cleanup", name).details["apps"] == [version]
    assert do(world, "switch", name, version=version).ok and program(world.user / name, version).read_text(encoding="utf-8") == "updated itself"


@pytest.mark.unit
def test_gupkg_itself_is_never_packed(world: World) -> None:
    """A failed update goes back to its old versions without gupkg's help."""
    world.publish("gupkg", "1.0")
    assert do(world, "install", "gupkg").ok

    for options in ({}, {"as_version": "1.0.local.1"}):
        result = do(world, "pack", "gupkg@1.0", **options)
        assert not result.ok and "gupkg itself is not packed" in result.error["message"]


@pytest.mark.unit
def test_pkg_accept_names_the_ways_out_and_changes_nothing(cli_world: CliWorld) -> None:
    """Somebody who remembers the command must not believe that it still did something."""
    cli_world.publish("tool", "1.0")
    run(cli_world, "install", "tool")
    package = cli_world.user / "tool"
    program(package, "1.0").write_text("modded", encoding="utf-8")
    before = tree(package)

    said = run(cli_world, "pkg", "accept", "tool@1.0", code=2)

    assert "nothing was changed" in said and tree(package) == before
    assert "pkg persist tool PATH" in said and "install tool@1.0 --refresh" in said and "pack tool@1.0 --as 1.0.local.N" in said


@pytest.mark.unit
def test_nobody_is_told_to_pack_gupkg_itself(cli_world: CliWorld) -> None:
    """It is refused, so neither a changed file nor a missing list nor the old command leads there."""
    cli_world.publish("gupkg", "1.0")
    run(cli_world, "install", "gupkg")
    program(cli_world.user / "gupkg", "1.0").write_text("changed", encoding="utf-8")
    changed = run(cli_world, "verify", "gupkg", code=3)
    (cli_world.user / "gupkg" / "1.0" / "App.files").unlink()
    unknown = run(cli_world, "verify", "gupkg")
    gone = run(cli_world, "pkg", "accept", "gupkg", code=2)

    for said in (changed, unknown, gone):
        assert "--refresh" in said and "pkg pack" not in said


# ---------------------------------------------------------------------------
# A version of the user's own is taken only when it is named
# ---------------------------------------------------------------------------


def own(world: World, version: str) -> None:
    """Put a version of the user's own into the root, as ``pkg pack --as`` leaves it after it was used once."""
    world.publish_shipped("tool", version)


@pytest.mark.unit
def test_update_and_the_lists_pass_over_a_version_of_the_users_own(world: World) -> None:
    """It is newer by its number, and still no update; `pkg pack` and `cleanup` do not treat it as one that is waiting."""
    package = install(world, "1.0")
    own(world, "1.0.local.1")

    view = Catalog(world.scope, world.fake).describe("tool")
    updated = do(world, "update", "tool")

    assert view.status == "installed" and updated.status == "up-to-date" and current(package) == "1.0"
    # A vendor that is asked and has nothing new changes nothing about it.
    world.tracker("tool")
    world.announce("tool", "1.0")
    assert [do(world, "update", "tool", check_only=check).status for check in (True, False)] == ["up-to-date"] * 2
    assert not needs_app(view, "1.0.local.1"), "an own version is packed and cleaned like an old one"
    assert do(world, "update", "tool@1.0.local.1").ok and current(package) == "1.0.local.1"


@pytest.mark.unit
@pytest.mark.parametrize("active", ["1.0", "1.0.local.1"], ids=["vendors", "own"])
def test_a_version_of_the_users_own_hides_no_version_of_the_vendor(world: World, active: str) -> None:
    """Whether 1.0.local.1 is active or 3.0.local.1 only lies there, the vendor's 2.0 is offered and taken."""
    package = install(world, "1.0")
    for version in ("1.0.local.1", "3.0.local.1"):
        own(world, version)
    assert do(world, "switch", "tool", version=active).ok
    world.tracker("tool")
    world.announce("tool", "2.0")
    world.serve("tool", "2.0")

    result = do(world, "update", "tool")

    assert result.ok and current(package) == "2.0", result


@pytest.mark.unit
def test_an_own_version_that_a_registry_pins_is_no_update_and_hides_none(world: World) -> None:
    """A repository may hold changed copies too, and the newest other version is the one that it offers."""
    world.registry({"tool": {"versions": {version: {"app.exe": version} for version in ("1.0", "2.0", "2.0.local.1")}}})
    assert do(world, "install", "tool@1.0").ok

    assert [item.version for item in known_candidates(Catalog(world.scope, world.fake).describe("tool"))] == ["2.0"]
    assert do(world, "update", "tool").ok and current(world.user / "tool") == "2.0"
    assert do(world, "update", "tool").status == "up-to-date"


@pytest.mark.unit
def test_an_install_without_a_version_names_the_own_ones_instead_of_taking_one(world: World) -> None:
    """A root that has nothing else says what to type."""
    own(world, "1.0.local.1")

    result = do(world, "install", "tool")

    assert not result.ok and "gupkg install tool@1.0.local.1" in result.error["message"]
    assert do(world, "install", "tool@1.0.local.1").ok


@pytest.mark.unit
def test_leaving_an_own_version_for_the_one_it_was_made_from_is_no_step_back(world: World) -> None:
    """1.0.local.1 to 1.0 holds nothing back; 2.0.local.1 to 1.0 goes back from 2.0."""
    package = install(world, "1.0")
    for version in ("1.0.local.1", "2.0.local.1"):
        own(world, version)
    hold = package / ".gupkg" / "hold.toml"

    assert do(world, "switch", "tool", version="1.0.local.1").ok and do(world, "switch", "tool", version="1.0").ok and not hold.exists()
    assert do(world, "switch", "tool", version="2.0.local.1").ok and do(world, "switch", "tool", version="1.0").ok
    assert tomllib.loads(hold.read_text(encoding="utf-8"))["left"] == "2.0"


# ---------------------------------------------------------------------------
# The file in src that App is made from
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("case", "reason"),
    [
        pytest.param("good", None, id="right-checksum"), pytest.param("other", "download checksum", id="other-file"),
        pytest.param("gone", "came from a drive", id="no-file"), pytest.param("installer", "came from a drive", id="installer-that-runs"),
    ],
)
def test_cleanup_relies_on_the_file_in_src_only_when_it_has_the_download_checksum(world: World, case: str, reason: str | None) -> None:
    """The file is read in this run, and an installer that runs is no copy, because nobody knows what it does the next time."""
    # Arrange: an old version that names a file in its src, and --keep as a limit for it.
    package = install(world, "1.0", "2.0")
    file = package / "1.0" / "src" / "tool.zip"
    file.parent.mkdir()
    file.write_bytes(b"the file")
    digest = hashlib.sha256(b"the file").hexdigest()
    (package / "1.0" / "pkg.toml").write_text(
        pkg_text("$Src/tool.zip", sha256=digest, tables=INSTALLER if case == "installer" else ""), encoding="utf-8")
    if case == "other":
        file.write_bytes(b"another file")
    if case == "gone":
        file.unlink()
    assert do(world, "cleanup", "tool", keep=1).details["apps"] == [] and program(package, "1.0").is_file()

    result = do(world, "cleanup", "tool", keep=0)

    assert program(package, "1.0").is_file() is (reason is not None) and file.is_file() is (case != "gone")
    assert reason is None and result.details["apps"] == ["1.0"] or reason in str(result.details["kept"]), result.details


@pytest.mark.unit
def test_an_own_version_newer_than_the_active_one_stays_and_takes_no_place_of_an_older_one(world: World) -> None:
    """``--keep`` counts the versions to go back to; only ``--keep 0`` says that none is wanted."""
    package = install(world, "1.0", "2.0")
    world.publish("tool", "2.0.local.1")
    assert do(world, "install", "tool@2.0.local.1").ok and do(world, "switch", "tool", version="2.0").ok

    cleaned = do(world, "cleanup", "tool", keep=1)

    assert cleaned.details["apps"] == [] and program(package, "1.0").is_file() and program(package, "2.0.local.1").is_file()
    assert "newer than current" in str(cleaned.details["kept"])
    assert sorted(do(world, "cleanup", "tool", keep=0).details["apps"]) == ["1.0", "2.0.local.1"]


@pytest.mark.process
@pytest.mark.parametrize("vendor", [False, True], ids=["no-vendor", "vendor"])
def test_an_app_stays_when_the_copy_that_the_plan_relied_on_is_gone(
    cli_world: CliWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vendor: bool,
) -> None:
    """The drive is pulled out between the plan and the deletion: only a version that the vendor still has may go then."""
    publish = cli_world.publish if vendor else cli_world.publish_shipped
    for version in ("1.0", "2.0"):
        publish("tool", version)
        run(cli_world, "install", f"tool@{version}")
    run(cli_world, "source", "add", "backup", str(tmp_path / "Backup"))
    run(cli_world, "pkg", "pack", "tool@1.0", "-o", "backup")
    real = lifecycle.plan_cleanup

    def pulled_out(*arguments: object) -> object:
        """Plan, and lose the drive right after."""
        plan = real(*arguments)
        (tmp_path / "Backup").rename(tmp_path / "gone")
        return plan

    monkeypatch.setattr(lifecycle, "plan_cleanup", pulled_out)
    said = run(cli_world, "cleanup", "tool", "--keep", "0")

    assert program(cli_world.user / "tool", "1.0").is_file() is not vendor
    assert ("depends on the vendor" if vendor else "nothing was deleted") in said


@pytest.mark.process
@pytest.mark.parametrize("place", ["source", "src"], ids=str)
@pytest.mark.parametrize("event", ["copy-goes", "app-changes"], ids=str)
def test_nothing_is_deleted_when_a_copy_changes_while_the_other_is_read(
    cli_world: CliWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, place: str, event: str,
) -> None:
    """The other copy is read after ``App`` and right before the deletion, and what ``App`` got meanwhile is noticed."""
    # Arrange: an old version whose files are also in a source, or are made from the file in its src.
    package = install(cli_world, "1.0", "2.0")
    if place == "source":
        run(cli_world, "source", "add", "backup", str(tmp_path / "Backup"))
        run(cli_world, "pkg", "pack", "tool@1.0", "-o", "backup")
        copy = tmp_path / "Backup" / "tool" / "1.0" / "src" / "App.7z"
    else:
        copy = package / "1.0" / "src" / "tool.zip"
        copy.parent.mkdir()
        copy.write_bytes(b"the file")
        (package / "1.0" / "pkg.toml").write_text(pkg_text("$Src/tool.zip", sha256=hashlib.sha256(b"the file").hexdigest()), encoding="utf-8")
    real = packed.edited_markers

    def and_then(*arguments: object) -> object:
        """End the look at ``App``; then the drive is pulled out, or the program writes a file."""
        result = real(*arguments)
        if event == "copy-goes":
            copy.unlink(missing_ok=True)
        else:
            (package / "1.0" / "App" / "save.txt").write_text("save", encoding="utf-8")
        return result

    monkeypatch.setattr(packed, "edited_markers", and_then)

    assert "nothing was deleted" in run(cli_world, "cleanup", "tool", "--keep", "0") and program(package, "1.0").is_file()
