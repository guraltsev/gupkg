"""Cover ``install.keep_sources``: the downloads of a version are kept after it was made, in the root or in a source.

Behaviour covered: what is kept where, by ``install`` and by ``update``, with its note; that it is found again without the vendor and the download
cache by ``install --refresh``, ``switch`` and ``update``, and survives ``cleanup``; under which name a download is saved; that nothing that is there
is replaced; that a failure is a warning and the installation is good; what is not kept, and that the run says so; that ``--plan`` says it.

Real: the command line, the engine and the folders. Mocked: ``FakeSystem`` with its network. Out of scope: how a file is written and the rule for
sources (``test_cli_backup.py``), the setting itself (``test_cli_source.py``) and where ``App`` is made from (``test_engine_places.py``).
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gupkg.engine import downloads, sourcefolder
from gupkg.system.fake import FakeHttp
from tests.support.cli import CliWorld
from tests.support.engine import BASE_URL, zip_bytes

# A program, its next state at the vendor, and a further file for its steps.
TOOL, OTHER, DATA = zip_bytes({"app.exe": "tool"}), zip_bytes({"app.exe": "other"}), zip_bytes({"data.txt": "data"})
# An address that does not show what it offers.
STABLE = f"{BASE_URL}/stable"
# A step that adds the further file.
ADD = """
PKG_MODULE_API = 2
def prepare(ctx):
    for name in ctx.files:
        ctx.unpack(name, ctx.paths.app)
"""


def digest(data: bytes) -> str:
    """Return the SHA-256 of *data*."""
    return hashlib.sha256(data).hexdigest()


def serve(world: CliWorld, name: str = "setup.zip", data: bytes = TOOL, url: str = STABLE) -> None:
    """Offer *data* at an address, under the name that the vendor gives it."""
    world.fake.add_url(url, FakeHttp(data, headers={"Content-Disposition": f'attachment; filename="{name}"'}))


def write(world: CliWorld, version: str = "1.0", *, sha256: bytes | None = TOOL, extra: dict[str, bytes] | None = None, main: str = f'download_url = "{STABLE}"',
          name: str = "tool", mode: str = "user") -> Path:
    """Write a version folder in the root: *main* in ``[source]``, and a step with an address for each file of *extra*; return it."""
    folder = world.root(mode) / name / version
    (folder / "pkg.local").mkdir(parents=True)
    lines = ["format = 2", "[source]", main, *([f'sha256 = "{digest(sha256)}"'] if sha256 is not None else [])]
    for file, data in (extra or {}).items():
        world.fake.add_url(f"{BASE_URL}/parts/{file}", data)
        lines += ["[[source.extra]]", f'file = "{file}"', f'sha256 = "{digest(data)}"', f'download_url = "{BASE_URL}/parts/{file}"']
    if extra:
        lines += ["[[prepare]]", 'module = "pkg.local/add.py"']
        (folder / "pkg.local" / "add.py").write_text(ADD, encoding="utf-8")
    (folder / "pkg.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return folder


def run(world: CliWorld, *words: str, ok: bool = True) -> dict[str, Any]:
    """Run a command with ``--json`` and return the result of its one package."""
    found = world.cli(*words, "--json").document()["results"][0]
    assert found["ok"] is ok, found["error"] or found
    return found


def keep(world: CliWorld, place: str) -> None:
    """Set ``install.keep_sources``."""
    assert world.cli("settings", "set", "install.keep_sources", place).code == 0


def lose(world: CliWorld, mode: str = "user") -> None:
    """Let the vendor go away and empty the download cache."""
    world.fake.urls.clear()
    shutil.rmtree(world.root(mode) / ".gupkg" / "cache")


def files(folder: Path) -> dict[str, bytes]:
    """Return what is in ``src`` of a version folder beside the notes."""
    return {path.relative_to(folder / "src").as_posix(): path.read_bytes() for path in (folder / "src").rglob("*") if path.is_file() and path.name != "saved.toml"}


def notes(folder: Path) -> list[dict[str, str]]:
    """Return the notes in ``src`` of a version folder."""
    return tomllib.loads((folder / "src" / "saved.toml").read_text(encoding="utf-8"))["file"]


def refuse_to_move(monkeypatch: pytest.MonkeyPatch, number: int) -> None:
    """Let Windows refuse to rename a file of the download cache into a ``src`` with this error."""
    real = os.rename

    def _rename(old: Path, new: Path) -> None:
        """Refuse that one, and rename everything else."""
        if Path(old).suffix == ".file" and Path(old).parent.name == "cache":
            raise OSError(None, "refused", str(old), number)
        real(old, new)

    monkeypatch.setattr(os, "rename", _rename)


@pytest.fixture
def drive(cli_world: CliWorld, tmp_path: Path) -> Path:
    """Keep the downloads in the source ``backup`` and return its folder."""
    assert cli_world.cli("source", "add", "backup", str(tmp_path / "Backup")).code == 0
    keep(cli_world, "backup")
    return tmp_path / "Backup"


# ---------------------------------------------------------------------------
# What is kept, and that it is found again
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("sha256", [TOOL, None], ids=["with-checksum", "without-checksum"])
@pytest.mark.parametrize("place", ["root", "backup"], ids=str)
def test_every_download_is_kept_and_makes_the_version_again_without_the_vendor(cli_world: CliWorld, drive: Path, place: str, sha256: bytes | None) -> None:
    """The address does not show the vendor's name, which says what kind of file it is; the copy is no link to the download cache."""
    keep(cli_world, place)
    serve(cli_world)
    version = write(cli_world, sha256=sha256, extra={"dlc/one.zip": DATA})
    planned = cli_world.cli("install", "tool", "--plan").out
    said = cli_world.cli("install", "tool", "--json")
    kept = said.document()["results"][0]["details"]["kept"]

    # In the root it left the download cache by a rename; the progress of a copy has the vendor's name of the file.
    cached = sorted(path.suffix for path in (cli_world.user / ".gupkg" / "cache").iterdir())
    assert cached == ([] if place == "root" else [".file", ".file", ".json", ".json"])
    assert ("copying setup.zip" in said.err and "reading setup.zip back" in said.err) is (place == "backup"), said.err

    # Assert: both files and both notes are there, and with a source the recipe too.
    there = version if place == "root" else drive / "tool" / "1.0"
    assert files(there) == {"setup.zip": TOOL, "dlc/one.zip": DATA}
    assert sorted(notes(there), key=lambda note: note["file"]) == [
        {"file": "dlc/one.zip", "name": "one.zip", "url": f"{BASE_URL}/parts/dlc/one.zip", "sha256": digest(DATA)},
        {"file": "setup.zip", "name": "setup.zip", "url": STABLE, "sha256": digest(TOOL)},
    ]
    assert (there / "pkg.toml").read_bytes() == (version / "pkg.toml").read_bytes() and (there / "src" / "setup.zip").stat().st_nlink == 1
    assert (version / "src").exists() is (place == "root")
    assert (kept["place"], kept["folder"], sorted(kept["files"])) == (place, str(there), ["dlc/one.zip", "setup.zip"])
    assert "keep what was downloaded in " + ("src of the version folder" if place == "root" else "the source backup") in planned

    # Act and assert: the program comes again from what was kept, and nothing is copied a second time.
    lose(cli_world)
    again = run(cli_world, "install", "tool", "--refresh")
    assert again["details"]["files"]["path"] == str(there / "src" / "setup.zip") and again["details"]["kept"]["files"] == []
    shutil.rmtree(version / "App")
    run(cli_world, "install", "tool")
    assert (version / "App" / "data.txt").read_text(encoding="utf-8") == "data"


@pytest.mark.unit
@pytest.mark.parametrize("place", ["root", "backup"], ids=str)
def test_an_update_keeps_its_download_and_old_versions_come_back_after_cleanup(cli_world: CliWorld, drive: Path, place: str) -> None:
    """Cleanup deletes the old program and nothing in ``src``; update makes a version whose program was lost from what was kept."""
    keep(cli_world, place)
    cli_world.tracker("tool")
    cli_world.publish("tool", "1.0")
    first = run(cli_world, "install", "tool")["details"]["kept"]["files"]
    cli_world.announce("tool", "2.0")
    second = run(cli_world, "update", "tool", "--download-only")["details"]["kept"]["files"]
    lose(cli_world)
    cli_world.fake.add_url(f"{BASE_URL}/tool-latest.json", FakeHttp(status=404))
    package = cli_world.user / "tool"
    shutil.rmtree(package / "2.0" / "App")
    there = package if place == "root" else drive / "tool"
    before = {number: files(there / number) for number in ("1.0", "2.0")}

    # Act and assert: the vendor cannot be asked, and the new version is made and activated.
    updated = run(cli_world, "update", "tool")
    assert (package / "current" / "App" / "app.exe").read_text(encoding="utf-8") == "tool 2.0\n" and updated["details"]["vendor"] == "unreachable"

    # Act and assert: the old one goes, and comes back from its file.
    run(cli_world, "cleanup", "tool", "--keep", "0")
    assert (first, second) == (["tool-1.0.zip"], ["tool-2.0.zip"]) and {number: files(there / number) for number in before} == before
    assert not (package / "1.0" / "App").exists()
    run(cli_world, "switch", "tool", "1.0")
    assert (package / "current" / "App" / "app.exe").read_text(encoding="utf-8") == "tool 1.0\n"


@pytest.mark.unit
@pytest.mark.parametrize(("name", "extra", "there", "saved"), [
    pytest.param("App.7z", {}, False, "vendor-App.7z", id="name-of-the-archive"),
    pytest.param("SAVED.TOML", {}, False, "vendor-SAVED.TOML", id="name-of-the-notes"),
    pytest.param("One.zip", {"one.zip": DATA}, False, "vendor-One.zip", id="name-of-another-download"),
    pytest.param("One.zip", {"one.zip": DATA}, True, "vendor-One.zip", id="name-of-a-file-in-src"),
])
def test_a_download_gets_another_name_when_its_own_is_taken(cli_world: CliWorld, name: str, extra: dict[str, bytes], there: bool, saved: str) -> None:
    """The note has the vendor's name, and the file is found under the other one."""
    keep(cli_world, "root")
    # What is no archive for its name is unpacked for its recipe.
    serve(cli_world, name)
    version = write(cli_world, extra=extra, main=f'download_url = "{STABLE}"\nkind = "zip"')
    for file, data in extra.items() if there else ():
        (version / "src").mkdir()
        (version / "src" / file).write_bytes(data)

    run(cli_world, "install", "tool")

    assert files(version) == {saved: TOOL, **extra}
    assert {"file": saved, "name": name, "url": STABLE, "sha256": digest(TOOL)} in notes(version)
    lose(cli_world)
    run(cli_world, "install", "tool", "--refresh")


@pytest.mark.unit
def test_a_version_that_updates_itself_is_kept_like_any_other(cli_world: CliWorld) -> None:
    """What the vendor offered when it was installed is what a refresh starts from; the file is moved there and not copied."""
    keep(cli_world, "root")
    serve(cli_world)
    version = write(cli_world, "1.0-autoupdate")

    said = cli_world.cli("install", "tool")

    assert said.code == 0 and "copying" not in said.out and "reading" not in said.out, said.out
    assert files(version) == {"setup.zip": TOOL}


@pytest.mark.unit
@pytest.mark.parametrize("case", ["other-drive", "being-read", "being-read-by-one-that-lets-nobody-write", "link-in-app", "same-download-twice"], ids=str)
def test_a_download_that_cannot_be_moved_into_the_root_is_copied(cli_world: CliWorld, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """The saved file shares no contents with the App, where the program can change its own files."""
    keep(cli_world, "root")
    serve(cli_world)
    version = write(cli_world, extra={"one.zip": DATA})
    if case in ("other-drive", "being-read"):
        refuse_to_move(monkeypatch, 17 if case == "other-drive" else 32)
    if case == "being-read-by-one-that-lets-nobody-write":
        monkeypatch.setattr(downloads, "flush", lambda path: open(path / "not there", "rb"))
    if case == "link-in-app":
        (version / "pkg.local" / "add.py").write_text("import os\n" + ADD + "        os.link(ctx.files[name], ctx.paths.app / name)\n", encoding="utf-8")
    if case == "same-download-twice":
        text = (version / "pkg.toml").read_text(encoding="utf-8")
        row = text[text.index("[[source.extra]]"):text.index("[[prepare]]")]
        (version / "pkg.toml").write_text(text.replace(row, row + row.replace('file = "one.zip"', 'file = "two.zip"')), encoding="utf-8")

    found = run(cli_world, "install", "tool")
    if case == "link-in-app":
        (version / "App" / "one.zip").write_bytes(b"changed by the program")

    assert files(version) == {"setup.zip": TOOL, "one.zip": DATA, **({"two.zip": DATA} if case == "same-download-twice" else {})}
    assert found["warnings"] == [] and len(notes(version)) == len(files(version))
    assert all(path.stat().st_nlink == 1 for path in (version / "src").iterdir())


@pytest.mark.unit
def test_a_run_that_is_stopped_right_after_the_move_leaves_a_file_that_is_found(cli_world: CliWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """The only copy of the download has left the cache then, so its note is there before it."""
    keep(cli_world, "root")
    serve(cli_world)
    version, real = write(cli_world), os.rename

    def _rename(old: Path, new: Path) -> None:
        """Move the download and stop the run."""
        real(old, new)
        if Path(new).name == "setup.zip":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(os, "rename", _rename)
        cli_world.cli("install", "tool")
    lose(cli_world)
    found = run(cli_world, "install", "tool", "--refresh")

    assert files(version) == {"setup.zip": TOOL} and found["details"]["files"]["path"] == str(version / "src" / "setup.zip")


@pytest.mark.unit
def test_what_a_stopped_writing_of_the_notes_left_goes_with_the_next_notes(cli_world: CliWorld) -> None:
    """A young one may belong to another machine that writes at the moment."""
    keep(cli_world, "root")
    serve(cli_world)
    src = write(cli_world) / "src"
    src.mkdir()
    for name in ("old", "new"):
        (src / f".saved.toml.{name}.tmp").write_text("half", encoding="utf-8")
    os.utime(src / ".saved.toml.old.tmp", (0, 0))

    run(cli_world, "install", "tool")

    assert {path.name for path in src.iterdir()} == {"saved.toml", "setup.zip", ".saved.toml.new.tmp"}


# ---------------------------------------------------------------------------
# What is there already, and what goes wrong
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("case", ["cannot-be-copied", "notes-cannot-be-read"], ids=str)
def test_a_download_that_cannot_be_kept_stays_in_the_cache(cli_world: CliWorld, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """The installation is good, and the next run needs no download."""
    keep(cli_world, "root")
    serve(cli_world)
    version = write(cli_world)
    if case == "cannot-be-copied":
        refuse_to_move(monkeypatch, 32)
        monkeypatch.setattr(sourcefolder, "copy_proven", lambda *_, **__: (_ for _ in ()).throw(OSError("the disk is gone")))
    else:
        (version / "src").mkdir()
        (version / "src" / "saved.toml").write_text("file = 1\n", encoding="utf-8")

    found = run(cli_world, "install", "tool")

    assert (version / "App" / "app.exe").read_text(encoding="utf-8") == "tool"
    assert len(found["warnings"]) == 1 and "setup.zip was not kept" in found["warnings"][0], found["warnings"]
    assert not (version / "src" / "setup.zip").exists() and (version / "src").exists() is (case != "cannot-be-copied")
    [cached] = (cli_world.user / ".gupkg" / "cache").glob("*.file")
    assert cached.read_bytes() == TOOL


@pytest.mark.unit
@pytest.mark.parametrize("place", ["root", "backup"], ids=str)
def test_a_file_with_other_contents_stays_and_the_others_are_kept(cli_world: CliWorld, drive: Path, place: str) -> None:
    """The warning names the file that is in the way, also in the result."""
    keep(cli_world, place)
    serve(cli_world)
    version = write(cli_world, extra={"one.zip": DATA})
    there = version if place == "root" else drive / "tool" / "1.0"
    if place == "backup":
        shutil.copytree(version, there)
    (there / "src").mkdir()
    (there / "src" / "setup.zip").write_bytes(b"mine")

    found = run(cli_world, "install", "tool")

    assert files(there) == {"setup.zip": b"mine", "one.zip": DATA} and [note["file"] for note in notes(there)] == ["one.zip"]
    assert found["details"]["kept"]["files"] == ["one.zip"] and len(found["warnings"]) == 1
    assert "setup.zip was not kept" in found["warnings"][0] and str(there / "src" / "setup.zip") in found["warnings"][0]


@pytest.mark.unit
@pytest.mark.parametrize("name", ["setup.zip", "new.zip"], ids=["same-name", "other-name"])
@pytest.mark.parametrize("place", ["root", "backup"], ids=str)
def test_a_file_that_the_vendor_replaced_is_kept_beside_the_old_one_and_used_from_then_on(
    cli_world: CliWorld, drive: Path, place: str, name: str,
) -> None:
    """Only the user notices that the vendor did so when no checksum says it; a refresh names the file that it used."""
    keep(cli_world, place)
    serve(cli_world)
    version = write(cli_world, sha256=None)
    run(cli_world, "install", "tool")
    there = version if place == "root" else drive / "tool" / "1.0"
    before = notes(there)
    serve(cli_world, name, OTHER)

    # Act: a plain refresh takes the saved file and says so; then the vendor's new one is asked for.
    plain = cli_world.cli("install", "tool", "--refresh")
    first = (version / "App" / "app.exe").read_text(encoding="utf-8")
    run(cli_world, "install", "tool", "--refresh", "--ignore-saved")
    lose(cli_world)
    run(cli_world, "install", "tool", "--refresh")

    # Assert
    saved = "vendor-setup.zip" if name == "setup.zip" else name
    assert first == "tool" and str(there / "src" / "setup.zip") in plain.out and "--refresh --ignore-saved" in plain.out
    assert files(there) == {"setup.zip": TOOL, saved: OTHER} and notes(there)[:1] == before
    assert (version / "App" / "app.exe").read_text(encoding="utf-8") == "other"

    # Act and assert: the vendor goes back to the first file, which is there already.
    serve(cli_world)
    run(cli_world, "install", "tool", "--refresh", "--ignore-saved")
    lose(cli_world)
    run(cli_world, "install", "tool", "--refresh")
    assert (version / "App" / "app.exe").read_text(encoding="utf-8") == "tool" and files(there) == {"setup.zip": TOOL, saved: OTHER}


@pytest.mark.unit
def test_an_old_file_in_the_root_that_comes_before_the_kept_one_is_named(cli_world: CliWorld, drive: Path) -> None:
    """The root is asked before every source, so the new file would never be used."""
    keep(cli_world, "root")
    serve(cli_world)
    version = write(cli_world, sha256=None)
    run(cli_world, "install", "tool")
    keep(cli_world, "backup")
    serve(cli_world, data=OTHER)

    found = run(cli_world, "install", "tool", "--refresh", "--ignore-saved")

    assert files(drive / "tool" / "1.0") == {"setup.zip": OTHER}
    assert any(f"{version / 'src' / 'setup.zip'}, an older download, is asked first" in text for text in found["warnings"]), found["warnings"]


@pytest.mark.unit
def test_an_old_entry_does_not_keep_a_file_out_that_the_recipe_names(cli_world: CliWorld) -> None:
    """Such a file is found by its name, and the entry stays as it is."""
    keep(cli_world, "root")
    version = write(cli_world, main=f'file = "tool.zip"\ndownload_url = "{STABLE}"')
    serve(cli_world)
    (version / "src").mkdir()
    (version / "src" / "saved.toml").write_text(f'[[file]]\nfile = "tool.zip"\nname = "x"\nurl = "{STABLE}"\nsha256 = "{digest(OTHER)}"\n', encoding="utf-8")
    before = notes(version)

    found = run(cli_world, "install", "tool")

    assert files(version) == {"tool.zip": TOOL} and notes(version) == before and found["warnings"] == []
    lose(cli_world)
    run(cli_world, "install", "tool", "--refresh")


@pytest.mark.unit
@pytest.mark.parametrize("fails", [False, True], ids=["switched", "not-switched"])
def test_an_update_switches_first_and_keeps_then(cli_world: CliWorld, drive: Path, monkeypatch: pytest.MonkeyPatch, fails: bool) -> None:
    """Copying a game to a slow drive must not keep the user from the new version; when the switch fails the file is kept all the same."""
    cli_world.tracker("tool")
    cli_world.publish("tool", "1.0")
    run(cli_world, "install", "tool")
    cli_world.announce("tool", "2.0")
    current, seen, copy = cli_world.user / "tool" / "current", [], sourcefolder.copy_proven

    def _copy(*args: Any, **options: Any) -> str:
        """Note which version is active while the file is copied."""
        seen.append(Path(os.readlink(current)).name)
        return copy(*args, **options)

    monkeypatch.setattr(sourcefolder, "copy_proven", _copy)
    if fails:
        cli_world.fake.failures["create_junction"] = RuntimeError("Windows refused")

    found = run(cli_world, "update", "tool", ok=not fails)

    assert seen == ["1.0" if fails else "2.0"] and files(drive / "tool" / "2.0").keys() == {"tool-2.0.zip"}
    assert fails or found["details"]["look"]["kept"]["files"] == ["tool-2.0.zip"]


@pytest.mark.unit
@pytest.mark.parametrize("case", ["unplugged", "full", "no-source", "another-recipe"], ids=str)
def test_a_failure_to_keep_is_a_warning_and_the_program_is_installed(
    cli_world: CliWorld, drive: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    """Nothing unfinished is left in the source, and the message names what to do or where."""
    serve(cli_world)
    version = write(cli_world)
    words = {"unplugged": "not connected", "full": "Free some space", "no-source": "no such local source", "another-recipe": "another recipe"}[case]
    if case == "unplugged":
        drive.rename(tmp_path / "away")
    if case == "full":
        real = shutil.disk_usage
        monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=10) if Path(path).is_relative_to(drive) else real(path))
    if case == "no-source":
        settings = cli_world.user / ".gupkg" / "settings.toml"
        settings.write_text(settings.read_text(encoding="utf-8").replace('"backup"', '"gone"', 1).replace('keep_sources = "backup"', 'keep_sources = "lost"'), encoding="utf-8")
    if case == "another-recipe":
        (drive / "tool" / "1.0").mkdir(parents=True)
        (drive / "tool" / "1.0" / "pkg.toml").write_text('format = 2\n[source]\ndownload_url = "https://example.org/x.zip"\n', encoding="utf-8")
    before = sorted(tmp_path.glob("Backup/**/*"))

    found = run(cli_world, "install", "tool")

    assert (version.parent / "current" / "App" / "app.exe").read_text(encoding="utf-8") == "tool"
    assert len(found["warnings"]) == 1 and "setup.zip was not kept" in found["warnings"][0] and words in found["warnings"][0], found["warnings"]
    assert found["details"]["kept"]["files"] == [] and found["details"]["kept"]["not_kept"] == found["warnings"]
    assert sorted(tmp_path.glob("Backup/**/*")) == before


@pytest.mark.unit
def test_an_administrator_run_keeps_in_the_root_and_not_on_an_ordinary_drive(cli_elevated_world: CliWorld) -> None:
    """The warning names the way that is left."""
    world, drive = cli_elevated_world, cli_elevated_world.system_root.parent / "Backup"
    assert world.cli("source", "add", "backup", str(drive)).code == 0
    world.fake.untrusted_dirs.add(drive)
    serve(world)
    version = write(world, mode="system")
    keep(world, "backup")
    refused = run(world, "install", "tool")
    keep(world, "root")
    run(world, "install", "tool", "--refresh")

    assert "install.keep_sources root" in refused["warnings"][0] and not list(drive.iterdir()) and files(version) == {"setup.zip": TOOL}


# ---------------------------------------------------------------------------
# What is not kept
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_what_a_script_downloads_by_itself_is_named_as_not_kept(cli_world: CliWorld) -> None:
    """The files that the recipe names for the script are kept."""
    keep(cli_world, "root")
    version = write(cli_world, main='script = "pkg.local/populate.py"', sha256=None, extra={"one.zip": DATA})
    (version / "pkg.local" / "populate.py").write_text("PKG_MODULE_API = 2\ndef populate(ctx):\n    (ctx.paths.app / 'app.exe').write_text('made')\n", encoding="utf-8")

    found = run(cli_world, "install", "tool")

    assert files(version) == {"one.zip": DATA} and found["warnings"] == []
    assert "what pkg.local/populate.py, pkg.local/add.py downloads by itself is not kept" in found["details"]["kept"]["not_kept"][0]


@pytest.mark.unit
@pytest.mark.parametrize("command", [("switch", "gupkg", "1.1.29"), ("install", "gupkg@1.1.29", "--yes")], ids=["switch", "install"])
def test_going_back_to_a_gupkg_that_refuses_the_setting_warns_before_it_is_done(cli_world: CliWorld, command: tuple[str, ...]) -> None:
    """Every command of gupkg 1.1.29 would fail at the key, so its line is named while the present gupkg still works; nothing is refused."""
    for version in ("1.1.29", "1.9.0", "1.9.1"):
        cli_world.publish("gupkg", version)
    cli_world.publish("tool", "1.1.29")
    assert cli_world.cli("install", "gupkg@1.9.1").code == 0
    says = f"Delete the line with keep_sources from {cli_world.user / '.gupkg' / 'settings.toml'}"
    assert says not in cli_world.cli("switch", "gupkg", "1.1.29").err and cli_world.cli("install", "gupkg@1.9.1").code == 0

    # Act: the same way back with the setting, and ways on which nothing is wrong.
    assert cli_world.cli("settings", "set", "install.keep_sources", "root").code == 0
    fine = [cli_world.cli("switch", "gupkg", "1.9.0"), cli_world.cli("install", "tool")]
    planned = cli_world.cli(*command, "--plan") if command[0] == "install" else None
    cli_world.fake.failures["create_junction"] = OSError("no junction today")
    stopped = cli_world.cli(*command)
    cli_world.fake.failures.clear()
    back = cli_world.cli(*command)

    assert all(item.code == 0 and says not in item.out + item.err for item in fine)
    assert planned is None or says in planned.out
    assert stopped.code != 0 and says in stopped.err, "the warning comes before the switch"
    assert back.code == 0 and "gupkg 1.1.29 refuses the setting" in back.err and says in back.err, back
    assert (cli_world.user / "gupkg" / "current").resolve().name == "1.1.29"


@pytest.mark.unit
@pytest.mark.parametrize("case", ["not-set", "gupkg", "from-src"], ids=str)
def test_nothing_is_kept_without_a_download_or_of_gupkg_itself(cli_world: CliWorld, case: str) -> None:
    """Without the setting everything is as before; gupkg never takes itself from a folder; what lies in ``src`` is there already."""
    if case != "not-set":
        keep(cli_world, "root")
    serve(cli_world)
    name = "gupkg" if case == "gupkg" else "tool"
    version = write(cli_world, "2.0", name=name, main=f'download_url = "{STABLE}"' + ('\nfile = "mine.zip"' if case == "from-src" else ""))
    if case == "from-src":
        (version / "src").mkdir()
        (version / "src" / "mine.zip").write_bytes(TOOL)

    found = run(cli_world, "install", name)

    assert (version / "src").exists() is (case == "from-src") and not (version / "src" / "saved.toml").exists()
    assert ("kept" in found["details"]) is (case == "from-src") and found["warnings"] == []
