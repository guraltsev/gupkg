"""Cover ``gupkg pkg backup`` and the rule that every writer into a source follows.

Behaviour covered: the recipe and everything in ``src`` are copied, missing downloads are fetched and accepted only by a recorded checksum, and
the copy is used again; nothing in a source is ever replaced, and a difference stops the run with both sides as they were; each copy is read back,
and a stopped run leaves nothing that looks finished; ``--move`` deletes only what was compared, never for the active version; a source that is not
connected, leads into a root or can be changed by standard users is refused; which source is meant without ``--to``; that ``--plan`` changes nothing;
that ``pkg pack -o`` follows the same rule.

Real: the command line, the engine, the folders and, in the ``process`` tests, the bundled 7-Zip. Mocked: ``FakeSystem`` with its network.
Out of scope: where ``App`` is made from (``test_engine_places.py``), what an archive holds (``test_engine_packed.py``) and keeping downloads
after an installation (``test_cli_keep_sources.py``).
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tomllib
from pathlib import Path
from typing import Any

import pytest

from gupkg.engine import sourcefolder
from gupkg.engine.filelog import FileRecord, write_log
from gupkg.system import diskflush
from tests.support.cli import CliWorld
from tests.support.engine import BASE_URL, zip_bytes

# What the vendor offers for two versions.
OLD, NEW = zip_bytes({"app.exe": "old"}), zip_bytes({"app.exe": "new"})


def digest(data: bytes) -> str:
    """Return the SHA-256 of *data*."""
    return hashlib.sha256(data).hexdigest()


def address(version: str) -> str:
    """Return where the vendor offers a version."""
    return f"{BASE_URL}/tool-{version}.zip"


def write(folder: Path, data: bytes, *lines: str, files: dict[str, bytes] | None = None, sha256: bool = True, more: str = "") -> Path:
    """Write a version folder whose recipe has the address of the version and *lines*, with *files* in ``src``; return it."""
    folder.mkdir(parents=True, exist_ok=True)
    source = [f'download_url = "{address(folder.name)}"', *([f'sha256 = "{digest(data)}"'] if sha256 else []), *lines]
    (folder / "pkg.toml").write_text("\n".join(("format = 2", "[source]", *source, more)) + "\n", encoding="utf-8")
    for name, content in (files or {}).items():
        (folder / "src" / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / "src" / name).write_bytes(content)
    return folder


def note(file: str, url: str, data: bytes) -> bytes:
    """Return an entry of ``saved.toml`` for a download with these contents."""
    return f'[[file]]\nfile = "{file}"\nname = "{file}"\nurl = "{url}"\nsha256 = "{digest(data)}"\n'.encode()


def snapshot(folder: Path) -> dict[str, tuple[bytes, int]]:
    """Return every file below *folder* with its contents and the time of its last change, without gupkg's logs."""
    files = (path for path in folder.rglob("*") if path.is_file() and ".gupkg" not in path.parts[len(folder.parts):])
    return {path.relative_to(folder).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns) for path in files}


def run(world: CliWorld, *words: str, ok: bool = True) -> dict[str, Any]:
    """Run a command with ``--json`` and return the result of its one package."""
    found = world.cli(*words, "--json").document()["results"][0]
    assert found["ok"] is ok, found
    return found


def said(world: CliWorld, *words: str, code: int = 0) -> str:
    """Run a command that must end with *code* and return what it printed, with its line breaks as spaces."""
    result = world.cli(*words)
    assert result.code == code, result.out + result.err
    return " ".join((result.out + result.err).split())


def program(world: CliWorld) -> str:
    """Return the text of the active program."""
    return (world.user / "tool" / "current" / "App" / "app.exe").read_text(encoding="utf-8")


@pytest.fixture
def drive(cli_world: CliWorld, tmp_path: Path) -> Path:
    """Return the folder of the source ``backup``."""
    said(cli_world, "source", "add", "backup", str(tmp_path / "Backup"))
    return tmp_path / "Backup"


@pytest.fixture
def two_versions(cli_world: CliWorld) -> Path:
    """Install ``tool`` 1.0 and then 2.0 from their vendor, who is gone afterwards; return the package folder."""
    for version, data in (("1.0", OLD), ("2.0", NEW)):
        cli_world.fake.add_url(address(version), data)
        write(cli_world.user / "tool" / version, data)
        run(cli_world, "install", f"tool@{version}")
    cli_world.fake.urls.clear()
    return cli_world.user / "tool"


# ---------------------------------------------------------------------------
# What is copied
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_a_backup_has_the_recipe_and_every_file_and_a_lost_program_comes_back_from_it(cli_world: CliWorld, drive: Path, two_versions: Path) -> None:
    """The download is taken from the download cache, because the vendor is gone; a file that no recipe names is copied too."""
    # Arrange: a script of the recipe, and a file of the user in src.
    version = write(two_versions / "1.0", OLD, files={"manual/read me.txt": b"mine"})
    (version / "pkg.local").mkdir()
    (version / "pkg.local" / "notes.py").write_text("# nothing\n", encoding="utf-8")
    before = snapshot(two_versions)

    first = run(cli_world, "pkg", "backup", "tool", "--to", "backup")
    there = snapshot(drive)
    again = run(cli_world, "pkg", "backup", "tool", "--to", "backup")

    # Assert: everything is there, the second run wrote nothing, and the root did not change.
    copy = drive / "tool" / "1.0"
    assert {name: data for name, (data, _) in there.items() if name.startswith("tool/1.0/") and "saved" not in name} == {
        "tool/1.0/pkg.toml": (version / "pkg.toml").read_bytes(), "tool/1.0/pkg.local/notes.py": (version / "pkg.local" / "notes.py").read_bytes(),
        "tool/1.0/src/manual/read me.txt": b"mine", "tool/1.0/src/tool-1.0.zip": OLD,
    }
    assert tomllib.loads((copy / "src" / "saved.toml").read_text(encoding="utf-8")) == {
        "file": [{"file": "tool-1.0.zip", "name": "tool-1.0.zip", "url": address("1.0"), "sha256": digest(OLD)}],
    }
    assert (first["status"], first["details"]["copied"], again["status"]) == ("copied", ["1.0", "2.0"], "unchanged")
    assert {**there, **snapshot(drive)} == there == snapshot(drive) and {**snapshot(two_versions), **before} == snapshot(two_versions)

    # Act and assert: a purge knows what the source has, and does not say that only the vendor is left.
    planned = said(cli_world, "uninstall", "tool", "--purge", "--plan")
    assert "1.0: backup has the files that it is made from, which were not read" in planned and "has to come from its vendor again" not in planned

    # Act and assert: without App, cache and vendor the version is made from the copy.
    shutil.rmtree(two_versions / "1.0" / "App")
    shutil.rmtree(cli_world.user / ".gupkg" / "cache")
    run(cli_world, "switch", "tool", "1.0")
    assert program(cli_world) == "old"


@pytest.mark.unit
def test_several_versions_are_copied_each_by_itself(cli_world: CliWorld, drive: Path, two_versions: Path) -> None:
    """One is named by its number and one by its folder; the one that cannot be copied does not stop the other."""
    shutil.rmtree(cli_world.user / ".gupkg" / "cache")
    write(two_versions / "1.0", OLD, files={"tool-1.0.zip": OLD})
    note = f'[[file]]\nfile = "tool-1.0.zip"\nname = "tool-1.0.zip"\nurl = "{address("1.0")}"\nsha256 = "{digest(OLD)}"\n'
    (two_versions / "1.0" / "src" / "saved.toml").write_text(note, encoding="utf-8")

    result = cli_world.cli("pkg", "backup", str(two_versions / "1.0"), "tool@2.0", "--to", str(drive), "--yes", "--json")

    found = result.document()["results"]
    assert [item["ok"] for item in found] == [True, False] and result.code != 0 and address("2.0") in found[1]["error"]["message"]
    assert (drive / "tool" / "1.0" / "src" / "tool-1.0.zip").read_bytes() == OLD and not (drive / "tool" / "2.0").exists()


@pytest.mark.unit
@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "not-recorded"])
def test_a_download_without_a_checksum_in_the_recipe_needs_the_one_of_its_installation(
    cli_world: CliWorld, drive: Path, recorded: bool,
) -> None:
    """The vendor replaced the file since; only what was installed is the file of this version."""
    cli_world.fake.add_url(address("1.0"), OLD)
    folder = write(cli_world.user / "tool" / "1.0", OLD, sha256=False)
    run(cli_world, "install", "tool")
    cli_world.fake.add_url(address("1.0"), NEW)
    shutil.rmtree(cli_world.user / ".gupkg" / "cache")
    if not recorded:
        (folder / "App.info").unlink()

    changed = run(cli_world, "pkg", "backup", "tool", "--to", "backup", ok=False)

    reason = digest(OLD) if recorded else "no download checksum is recorded"
    assert reason in changed["error"]["message"] and not (drive / "tool").exists()
    if recorded:
        cli_world.fake.add_url(address("1.0"), OLD)
        run(cli_world, "pkg", "backup", "tool", "--to", "backup")
        assert (drive / "tool" / "1.0" / "src" / "tool-1.0.zip").read_bytes() == OLD


@pytest.mark.unit
@pytest.mark.parametrize(
    ("case", "words"),
    [
        pytest.param("no-files", "gupkg pkg pack tool@1.0", id="no-files"),
        pytest.param("no-address", "setup.exe is not in", id="no-address"),
        pytest.param("wrong-file", "is not the file that is meant", id="wrong-file"),
        pytest.param("link", "is a link and is not followed", id="link"),
        pytest.param("gupkg", "gupkg itself is not copied", id="gupkg-itself"),
    ],
)
def test_what_cannot_be_copied_completely_is_refused_and_nothing_is_written(
    cli_world: CliWorld, drive: Path, tmp_path: Path, case: str, words: str,
) -> None:
    """Each refusal says why, and a version with nothing but its program names the command that packs it."""
    name = "gupkg" if case == "gupkg" else "tool"
    if case == "no-files":
        cli_world.publish_shipped("tool", "1.0", files={"app.exe": "mine"})
    else:
        folder = write(cli_world.user / name / "1.0", OLD, files={"tool-1.0.zip": OLD} if case == "gupkg" else None)
        text = (folder / "pkg.toml").read_text(encoding="utf-8")
        if case in ("no-address", "wrong-file"):
            (folder / "pkg.toml").write_text(text.replace(f'download_url = "{address("1.0")}"', 'file = "setup.exe"'), encoding="utf-8")
        if case == "wrong-file":
            write_wrong = folder / "src" / "setup.exe"
            write_wrong.parent.mkdir()
            write_wrong.write_bytes(b"wrong")
        if case == "link":
            (folder / "src").mkdir()
            (tmp_path / "elsewhere").mkdir()
            cli_world.fake.create_junction(folder / "src" / "more", tmp_path / "elsewhere")
    before = snapshot(cli_world.user / name)

    refused = run(cli_world, "pkg", "backup", f"{name}@1.0", "--to", "backup", ok=False)

    assert words in refused["error"]["message"] and not list(drive.iterdir()) and snapshot(cli_world.user / name) == before


# ---------------------------------------------------------------------------
# The rule for writing into a source
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("move", [(), ("--move",)], ids=["copy", "move"])
@pytest.mark.parametrize(
    "case", ["other-file", "same-size", "other-recipe", "other-script", "folder-in-the-way", "linked-src"],
    ids=["other-file", "same-size", "other-recipe", "other-script", "folder-in-the-way", "linked-src"],
)
def test_a_difference_in_the_source_stops_the_run_and_neither_side_changes(
    cli_world: CliWorld, drive: Path, two_versions: Path, tmp_path: Path, case: str, move: tuple[str, ...],
) -> None:
    """Whatever is there was put there by somebody, so the message names it and the user decides."""
    folder = write(two_versions / "1.0", OLD, files={"a.bin": b"first", "z.bin": b"last"})
    there = write(drive / "tool" / "1.0", OLD)
    named = there
    if case in ("other-file", "same-size"):
        named = there / "src" / "z.bin"
        write(there, OLD, files={"z.bin": b"else" if case == "same-size" else b"something else"})
    elif case == "other-recipe":
        write(there, OLD, more='[[env]]\nname = "TOOL"\nvalue = "1"')
    elif case == "other-script":
        (there / "pkg.local").mkdir()
        (there / "pkg.local" / "hook.py").write_text("# other\n", encoding="utf-8")
    elif case == "folder-in-the-way":
        named = there / "src" / "a.bin"
        named.mkdir(parents=True)
    else:
        named = there / "src"
        (tmp_path / "elsewhere").mkdir()
        cli_world.fake.create_junction(named, tmp_path / "elsewhere")
    before = snapshot(drive), snapshot(two_versions)

    refused = run(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup", *move, ok=False)

    assert str(named) in refused["error"]["message"] and (snapshot(drive), snapshot(two_versions)) == before


@pytest.mark.unit
def test_a_folder_with_the_same_recipe_gets_only_what_it_lacks(cli_world: CliWorld, drive: Path, two_versions: Path) -> None:
    """Comments, the order and a ``shipped`` without effect are no difference; the source keeps its own text, files and notes."""
    write(two_versions / "1.0", OLD, files={"a.bin": b"first", "z.bin": b"last"})
    there = write(drive / "tool" / "1.0", OLD, files={"a.bin": b"first", "own.txt": b"of the owner"})
    (there / "pkg.toml").write_text(f'# mine\n[source]\nsha256 = "{digest(OLD)}"\ndownload_url = "{address("1.0")}"\n', encoding="utf-8")
    (there / "pkg.toml").write_text("format = 2\n" + (there / "pkg.toml").read_text(encoding="utf-8"), encoding="utf-8")
    (there / "src" / "saved.toml").write_text('# by hand\n[[file]]\nfile = "x"\n', encoding="utf-8")
    before = snapshot(drive)

    found = run(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup")

    after = snapshot(drive)
    notes = after.pop("tool/1.0/src/saved.toml")[0].decode()
    assert notes.startswith(before.pop("tool/1.0/src/saved.toml")[0].decode()) and digest(OLD) in notes
    assert {name: after[name] for name in before} == before and after.keys() - before.keys() == {"tool/1.0/src/z.bin", "tool/1.0/src/tool-1.0.zip"}
    assert found["details"]["versions"][0]["present"] == ["a.bin"]


@pytest.mark.unit
@pytest.mark.parametrize("existing", [False, True], ids=["new-folder", "existing-folder"])
def test_a_copy_that_reads_back_wrong_is_deleted_and_the_original_stays(
    cli_world: CliWorld, drive: Path, two_versions: Path, monkeypatch: pytest.MonkeyPatch, existing: bool,
) -> None:
    """The disk answers with another byte than was written, and --move must not delete the only good file."""
    folder = write(two_versions / "1.0", OLD, files={"a.bin": b"first file"})
    if existing:
        write(drive / "tool" / "1.0", OLD)
    before, flush = snapshot(drive), os.fsync

    def spoil(handle: int) -> None:
        """Change the first byte of the large file, as a bad disk would."""
        if os.fstat(handle).st_size == len(b"first file"):
            os.write(handle, b"X")
        flush(handle)

    monkeypatch.setattr(os, "fsync", spoil)

    refused = run(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup", "--move", ok=False)

    assert "reads back differently" in refused["error"]["message"] and snapshot(drive) == before
    assert (folder / "src" / "a.bin").read_bytes() == b"first file"


@pytest.mark.unit
def test_a_stopped_run_keeps_every_original_and_the_next_one_finishes(
    cli_world: CliWorld, drive: Path, two_versions: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Of two files one was finished; the unfinished copies of a process that was killed are deleted by the next run."""
    folder = write(two_versions / "1.0", OLD, files={"a.bin": b"first", "z.bin": b"last"})
    there, rename = write(drive / "tool" / "1.0", OLD), os.rename

    def unplug(source: Path, target: Path) -> None:
        """Fail from the second file on."""
        if Path(target).name == "z.bin":
            raise OSError("the device is not ready")
        rename(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", unplug)
        stopped = run(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup", "--move", ok=False)
    halfway = {path.name for path in (there / "src").iterdir()}
    killed = drive / "tool" / ".copying-0123456789ab"
    (killed / "1.0").mkdir(parents=True)
    (killed / "1.0" / "z.bin").write_bytes(b"la")
    (killed / "in-use").touch()

    finished = run(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup", "--move")

    assert "not ready" in stopped["error"]["message"] and halfway == {"a.bin"}
    assert finished["details"]["versions"][0]["deleted"] == ["a.bin", "z.bin"] and not (folder / "src").exists() and not killed.exists()
    assert {path.name: path.read_bytes() for path in (there / "src").glob("*.bin")} == {"a.bin": b"first", "z.bin": b"last"}


@pytest.mark.unit
def test_a_run_leaves_the_unfinished_copy_of_another_one_alone(
    cli_world: CliWorld, drive: Path, two_versions: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two roots, or two computers, may copy versions of one package at once; the first must not finish a folder that the second emptied."""
    # Arrange: another root with the same package, and the work folders of an older gupkg, of which one is from a run long ago.
    kept, other = {"tool-1.0.zip": OLD, "saved.toml": note("tool-1.0.zip", address("1.0"), OLD)}, tmp_path / "other"
    write(two_versions / "1.0", OLD, files={"a.bin": b"first", "z.bin": b"last", **kept})
    write(other / "tool" / "1.0", OLD, files={"b.bin": b"more", **kept})
    said(cli_world, "--root", str(other), "source", "add", "backup", str(drive))
    young, old = drive / "tool" / ".pack-0123456789ab", drive / "tool" / ".pack-ba9876543210"
    for folder in (young, old):
        folder.mkdir(parents=True)
    os.utime(old, (0, 0))
    copy, second = sourcefolder.copy_proven, []

    def _copy(original: Path, target: Path, sha256: str | None = None, *, name: str | None = None) -> str:
        """Let the other run start and end when one of the two files is finished."""
        if name == "z.bin" and not second:
            second.append(None)
            second[0] = cli_world.cli("--root", str(other), "pkg", "backup", "tool@1.0", "--to", "backup")
        return copy(original, target, sha256, name=name)

    monkeypatch.setattr(sourcefolder, "copy_proven", _copy)

    first = cli_world.cli("pkg", "backup", "tool@1.0", "--to", "backup")

    # Assert: the other one was first, so this one did not replace its folder; a further run adds what is missing.
    assert second[0].code == 0 and "another run may be writing there" in second[0].out and first.code != 0, first.out + first.err
    assert young.is_dir() and not old.exists()
    said(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup")
    there = drive / "tool" / "1.0"
    assert {path.name for path in (there / "src").iterdir()} == {"a.bin", "b.bin", "z.bin", *kept} and (there / "pkg.toml").is_file()


@pytest.mark.unit
def test_a_copy_is_read_back_from_the_disk_and_a_drive_that_cannot_do_that_is_no_error(
    cli_world: CliWorld, drive: Path, two_versions: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows forgets what it has of a file in memory when somebody opens the file without buffering."""
    write(two_versions / "1.0", OLD, files={"a.bin": b"first"})
    opened: list[int] = []

    def _refuse(path: str, access: int, share: int, security: int, disposition: int, flags: int, template: int) -> int:
        """Note how the file is opened, and fail as some drives do."""
        opened.append(flags)
        raise OSError(87, "The parameter is incorrect", path)

    monkeypatch.setattr(diskflush, "CreateFile", _refuse)

    run(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup")

    assert opened == [0x20000000] * 2 and (drive / "tool" / "1.0" / "src" / "a.bin").read_bytes() == b"first"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("case", "words"),
    [
        pytest.param("unplugged", "not connected", id="unplugged"),
        pytest.param("into-a-root", "outside every gupkg root", id="into-a-root"),
        pytest.param("no-source", "is no source", id="no-source"),
        pytest.param("repository", "is a remote source", id="remote"),
    ],
)
def test_a_place_that_is_no_usable_source_is_refused(
    cli_world: CliWorld, drive: Path, two_versions: Path, tmp_path: Path, case: str, words: str,
) -> None:
    """Above all nothing is written to the folder where a drive would be, or into a root that a junction leads to."""
    write(two_versions / "1.0", OLD, files={"a.bin": b"first"})
    to = {"no-source": str(tmp_path / "Other"), "repository": "main"}.get(case, "backup")
    if case in ("unplugged", "into-a-root"):
        drive.rename(tmp_path / "away")
    if case == "into-a-root":
        (tmp_path / "root" / ".gupkg").mkdir(parents=True)
        cli_world.fake.create_junction(drive, tmp_path / "root")

    text = said(cli_world, "pkg", "backup", "tool@1.0", "--to", to, "--move", code=3 if case in ("unplugged", "into-a-root") else 2)

    assert words in text and (two_versions / "1.0" / "src" / "a.bin").is_file()
    assert not (drive / "tool").exists() and not (tmp_path / "Other").exists()


@pytest.mark.unit
def test_an_administrator_run_writes_only_where_users_cannot(cli_elevated_world: CliWorld) -> None:
    """The message names the way to an ordinary drive."""
    world = cli_elevated_world
    write(world.system_root / "tool" / "1.0", OLD, files={"a.bin": b"first"})
    drive = world.system_root.parent / "Backup"
    said(world, "source", "add", "backup", str(drive))
    world.fake.untrusted_dirs.add(drive)

    refused = run(world, "pkg", "backup", "tool@1.0", "--to", "backup", ok=False)

    assert "install.keep_sources root" in refused["error"]["message"] and str(drive) in refused["error"]["message"] and not list(drive.iterdir())


@pytest.mark.unit
def test_a_large_file_is_read_and_written_once_and_read_back_once(
    cli_world: CliWorld, drive: Path, two_versions: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file of 50 GB takes long enough; when it is there already, a copy compares only what is on record, and a move reads both."""
    write(two_versions / "1.0", OLD, files={"large.bin": b"large"})
    with_sum = f'[[file]]\nfile = "large.bin"\nname = "large.bin"\nurl = "x"\nsha256 = "{digest(b"large")}"\n'
    (two_versions / "1.0" / "src" / "saved.toml").write_text(with_sum, encoding="utf-8")
    passes: list[tuple[bool, bool]] = []
    for module in (sourcefolder, __import__("gupkg.engine.backup", fromlist=["hash_file"])):
        def counted(path: Path, copy_to: Path | None = None, *, task: str | None = None, real: Any = module.hash_file) -> tuple[str, int]:
            """Note whether the original is read and whether a copy is written."""
            if path.stat().st_size == len(b"large"):
                passes.append((path.is_relative_to(two_versions), copy_to is not None))
            return real(path, copy_to, task=task)

        monkeypatch.setattr(module, "hash_file", counted)

    seen = []
    for words in ((), (), ("--move",)):
        passes.clear()
        run(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup", *words)
        seen.append(list(passes))

    original, copy = (True, False), (False, False)
    assert seen == [[(True, True), copy], [], [copy, original]]


# ---------------------------------------------------------------------------
# Moving
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_a_moved_version_needs_its_source_and_switch_names_it(cli_world: CliWorld, drive: Path, two_versions: Path, tmp_path: Path) -> None:
    """Only ``src`` is emptied; after ``cleanup`` the drive has to be there, and then the version works again."""
    # Arrange: the download is in src of the old version, whose recipe has no address.
    folder = write(two_versions / "1.0", OLD, 'file = "tool.zip"', files={"tool.zip": OLD})
    text = (folder / "pkg.toml").read_text(encoding="utf-8").replace(f'download_url = "{address("1.0")}"\n', "")
    (folder / "pkg.toml").write_text(text, encoding="utf-8")
    kept = {name: data for name, data in snapshot(folder).items() if not name.startswith("src/")}

    moved = run(cli_world, "pkg", "backup", "tool", "--to", "backup", "--move")
    assert (moved["status"], moved["details"]["moved"]) == ("moved", ["1.0"]) and snapshot(folder) == kept
    assert not (drive / "tool" / "2.0").exists()

    # Act and assert: without the drive cleanup keeps App, because nothing else can make it.
    drive.rename(tmp_path / "away")
    run(cli_world, "cleanup", "tool", "--keep", "0")
    assert program(cli_world) == "new" and (folder / "App").is_dir()
    (tmp_path / "away").rename(drive)
    run(cli_world, "cleanup", "tool", "--keep", "0")
    assert not (folder / "App").exists()

    # Act and assert: switch.
    drive.rename(tmp_path / "away")
    absent = run(cli_world, "switch", "tool", "1.0", ok=False)
    assert f"backup ({drive})" in absent["error"]["message"] and program(cli_world) == "new"
    (tmp_path / "away").rename(drive)
    run(cli_world, "switch", "tool", "1.0")
    assert program(cli_world) == "old"


@pytest.mark.unit
def test_moving_a_version_without_its_app_says_that_the_source_is_needed(cli_world: CliWorld, drive: Path, two_versions: Path) -> None:
    """The files that the source had already are compared and deleted too."""
    folder = write(two_versions / "1.0", OLD, files={"a.bin": b"first"})
    run(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup")
    shutil.rmtree(folder / "App")

    text = said(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup", "--move")

    assert "has no App here, so it needs backup now" in text and not (folder / "src").exists()


@pytest.mark.unit
@pytest.mark.parametrize(("version", "words"), [("2.0", "is active"), ("3.0", "waits to be activated")], ids=["active", "waiting"])
def test_the_files_of_a_version_that_is_used_or_next_are_not_moved(
    cli_world: CliWorld, drive: Path, two_versions: Path, version: str, words: str,
) -> None:
    """They can still be copied."""
    folder = write(two_versions / version, NEW, files={"a.bin": b"first"})
    cli_world.fake.add_url(address("3.0"), NEW)

    refused = run(cli_world, "pkg", "backup", f"tool@{version}", "--to", "backup", "--move", ok=False)
    assert words in refused["error"]["message"] and (folder / "src" / "a.bin").is_file() and not (drive / "tool").exists()
    run(cli_world, "pkg", "backup", f"tool@{version}", "--to", "backup")
    assert (folder / "src" / "a.bin").is_file() and (drive / "tool" / version / "src" / "a.bin").is_file()


@pytest.mark.unit
def test_a_move_that_leaves_every_version_here_is_no_success_and_says_how_to_copy(cli_world: CliWorld, drive: Path, two_versions: Path) -> None:
    """Who asks for a copy and sees no failure believes that there is one."""
    shutil.rmtree(two_versions / "1.0")
    write(two_versions / "2.0", NEW, files={"a.bin": b"only here"})

    planned = said(cli_world, "pkg", "backup", "tool", "--to", "backup", "--move", "--plan")
    done = run(cli_world, "pkg", "backup", "tool", "--to", "backup", "--move", ok=False)

    for text in (planned, done["error"]["message"]):
        assert "nothing was copied" in text and "2.0 is active or next in line" in text and "`gupkg pkg backup tool --to backup`" in text
    assert done["status"] == "failed" and done["details"]["left"] == ["2.0"] and not (drive / "tool").exists()

    # With another version to move, that one is done and the other one is named.
    write(two_versions / "1.0", OLD, files={"b.bin": b"old"})
    moved = run(cli_world, "pkg", "backup", "tool", "--to", "backup", "--move")
    assert moved["details"]["moved"] == ["1.0"] and moved["details"]["left"] == ["2.0"] and "2.0 is active or next in line" in moved["details"]["note"]


@pytest.mark.unit
@pytest.mark.parametrize("plan", [(), ("--plan",)], ids=["run", "plan"])
@pytest.mark.parametrize("case", ["download", "archive"], ids=str)
def test_a_version_is_not_moved_behind_other_files_in_an_earlier_source(
    cli_world: CliWorld, tmp_path: Path, case: str, plan: tuple[str, ...],
) -> None:
    """An installation asks the sources in their order, so it would take those and not the moved ones; the message names that source."""
    # Arrange: two sources, and the first has other files under this version, which its recipe does not forbid.
    for name in ("first", "second"):
        said(cli_world, "source", "add", name, str(tmp_path / name))
    url, folders = address("1.0"), {cli_world.user / "tool" / "1.0": OLD, tmp_path / "first" / "tool" / "1.0": NEW}
    for folder, data in folders.items():
        files = {"App.7z": data} if case == "archive" else {"t.zip": data, "saved.toml": note("t.zip", url, data)}
        write(folder, data, files=files, sha256=False)
        write_log(folder, {"app.exe": FileRecord(digest(data), 0, len(data), 0)})
    mine, theirs = folders
    before = snapshot(mine)

    text = said(cli_world, "pkg", "backup", "tool@1.0", "--to", "second", "--move", *plan, code=0 if plan else 3)

    assert str(theirs / "src") in text and "first is asked before second" in text and "gupkg source move second --before first" in text
    assert snapshot(mine) == before and not (tmp_path / "second" / "tool").exists()
    if case == "download" and not plan:
        # What the message says to do helps, and a source with the same file is no obstacle.
        said(cli_world, "source", "move", "second", "--before", "first")
        assert run(cli_world, "pkg", "backup", "tool@1.0", "--to", "second", "--move")["details"]["moved"] == ["1.0"]
        assert cli_world.cli("install", "tool@1.0").code == 0 and program(cli_world) == "old"


@pytest.mark.unit
def test_a_version_is_moved_when_an_earlier_source_has_the_same_file(cli_world: CliWorld, tmp_path: Path) -> None:
    """Whichever of the two is taken, it is the same program."""
    for name in ("first", "second"):
        said(cli_world, "source", "add", name, str(tmp_path / name))
    for folder in (cli_world.user / "tool" / "1.0", tmp_path / "first" / "tool" / "1.0"):
        write(folder, OLD, files={"t.zip": OLD, "saved.toml": note("t.zip", address("1.0"), OLD)}, sha256=False)

    done = run(cli_world, "pkg", "backup", "tool@1.0", "--to", "second", "--move")

    assert done["details"]["moved"] == ["1.0"] and (tmp_path / "second" / "tool" / "1.0" / "src" / "t.zip").read_bytes() == OLD


@pytest.mark.unit
@pytest.mark.parametrize("why", ["unreadable", "missing", "folder"], ids=str)
def test_nothing_is_deleted_when_it_is_not_known_which_version_is_active(
    cli_world: CliWorld, drive: Path, two_versions: Path, monkeypatch: pytest.MonkeyPatch, why: str,
) -> None:
    """Every version would look inactive, the one that the user runs too; the message says what is wrong and what to do."""
    # Arrange: both versions could go, by a move, or because their archive has the same files.
    for version, data in (("1.0", OLD), ("2.0", NEW)):
        write(two_versions / version, data, files={f"tool-{version}.zip": data})
    record = two_versions / ".gupkg" / "package.toml"
    record.write_text(record.read_text(encoding="utf-8") + '[[effect]]\nkind = "shim"\npath = "x"\n', encoding="utf-8")
    current, before = two_versions / "current", snapshot(two_versions)
    if why in ("missing", "folder"):
        current.rmdir()
    if why == "folder":
        current.mkdir()
    real = os.readlink

    def _read(path: Path, **options) -> str:
        """Fail for the one junction."""
        if Path(path) == current:
            raise PermissionError(5, "Access is denied", str(path))
        return real(path, **options)

    with monkeypatch.context() as patch:
        if why == "unreadable":
            patch.setattr(os, "readlink", _read)

        # Act and assert: each command that deletes what is not active.
        for words in (("cleanup", "tool", "--keep", "0"), ("pkg", "backup", "tool", "--to", "backup", "--move"), ("pkg", "backup", "tool@2.0", "--to", "backup", "--move")):
            text = said(cli_world, *words, code=2)
            assert "nothing was deleted, because gupkg cannot tell which version is active" in text and "To go on" in text
        text = said(cli_world, "switch", "tool", "1.0", code=2)
        assert "has no active version that gupkg can find" in text
    after = snapshot(two_versions)
    assert {name: data for name, data in after.items() if "current" not in name} == {name: data for name, data in before.items() if "current" not in name}


@pytest.mark.unit
@pytest.mark.parametrize("move", [(), ("--move",)], ids=["copy", "move"])
@pytest.mark.parametrize("case", ["entry-without-its-file", "other-download"], ids=str)
def test_a_source_that_says_something_else_about_a_download_gets_nothing(
    cli_world: CliWorld, drive: Path, two_versions: Path, case: str, move: tuple[str, ...],
) -> None:
    """Otherwise the version would be made from the other file, or from none."""
    other = zip_bytes({"app.exe": "wrong"})
    write(two_versions / "1.0", OLD, sha256=False, files={"new.zip": OLD, "saved.toml": note("new.zip", address("1.0"), OLD)})
    there = write(drive / "tool" / "1.0", OLD, sha256=False, files={
        "saved.toml": note("new.zip" if case == "entry-without-its-file" else "old.zip", address("1.0"), other),
    })
    if case == "other-download":
        (there / "src" / "old.zip").write_bytes(other)
    before = snapshot(drive), snapshot(two_versions)

    refused = run(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup", *move, ok=False)
    planned = said(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup", *move, "--plan")

    for text in (refused["error"]["message"], planned):
        assert str(there / "src" / ("saved.toml" if case == "entry-without-its-file" else "old.zip")) in text and "Nothing there is replaced" in text
    assert (snapshot(drive), snapshot(two_versions)) == before


@pytest.mark.unit
def test_a_file_whose_entry_was_lost_in_the_source_is_not_deleted_here(
    cli_world: CliWorld, drive: Path, two_versions: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another computer wrote its entries at the same moment; without this one nobody would find the file there."""
    folder = write(two_versions / "1.0", OLD, files={"tool-1.0.zip": OLD, "saved.toml": note("tool-1.0.zip", address("1.0"), OLD)})
    add, theirs = sourcefolder.add_notes, note("b.zip", "https://example.org/b", b"b")
    monkeypatch.setattr(sourcefolder, "add_notes", lambda src, notes: (add(src, notes), (src / "saved.toml").write_bytes(theirs)))

    refused = run(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup", "--move", ok=False)["error"]["message"]

    assert "would not find it there" in refused and "nothing was deleted" in refused and (folder / "src" / "tool-1.0.zip").read_bytes() == OLD


@pytest.mark.unit
def test_two_downloads_from_one_address_keep_their_order(cli_world: CliWorld, drive: Path, two_versions: Path) -> None:
    """The one that was noted last is the program, whatever the names of the files are."""
    other = zip_bytes({"app.exe": "other"})
    folder = write(two_versions / "1.0", OLD, sha256=False, files={
        "z.zip": other, "a.zip": OLD, "saved.toml": note("z.zip", address("1.0"), other) + note("a.zip", address("1.0"), OLD),
    })

    run(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup", "--move")
    shutil.rmtree(folder / "App")
    run(cli_world, "switch", "tool", "1.0")

    assert program(cli_world) == "old" and not (folder / "src").exists()


@pytest.mark.unit
def test_an_original_that_is_another_file_than_is_recorded_is_not_deleted(cli_world: CliWorld, drive: Path, two_versions: Path) -> None:
    """The source has the right file, so the one in the root may be something that the user put there."""
    note = f'[[file]]\nfile = "a.bin"\nname = "a.bin"\nurl = "x"\nsha256 = "{digest(b"first")}"\n'
    folder = write(two_versions / "1.0", OLD, files={"a.bin": b"first", "saved.toml": note.encode()})
    run(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup")
    (folder / "src" / "a.bin").write_bytes(b"other")

    refused = run(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup", "--move", ok=False)

    assert str(folder / "src" / "a.bin") in refused["error"]["message"] and (folder / "src" / "a.bin").read_bytes() == b"other"


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_a_plan_names_the_files_and_changes_nothing(cli_world: CliWorld, drive: Path, two_versions: Path) -> None:
    """It says what is copied, fetched, compared and deleted, each with its size."""
    write(two_versions / "1.0", OLD, files={"a.bin": b"first", "z.bin": b"last"})
    write(drive / "tool" / "1.0", OLD, files={"z.bin": b"last"})
    before = snapshot(drive), snapshot(two_versions)

    text = said(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup", "--move", "--plan")

    for words in ("copy a.bin (5 B) to", "z.bin (4 B) is there already; it is read and compared", f"{address('1.0')} is not in src: take it from", "delete from", "a.bin, z.bin"):
        assert words in text
    assert (snapshot(drive), snapshot(two_versions)) == before


@pytest.mark.unit
def test_without_a_source_the_one_of_the_setting_is_used(cli_world: CliWorld, drive: Path, two_versions: Path) -> None:
    """While the setting names none, the command says so and copies nothing."""
    unset = said(cli_world, "pkg", "backup", "tool@1.0", code=2)
    said(cli_world, "settings", "set", "install.keep_sources", "backup")
    run(cli_world, "pkg", "backup", "tool@1.0")

    assert "install.keep_sources is none" in unset and "--to SOURCE" in unset and (drive / "tool" / "1.0" / "src" / "tool-1.0.zip").is_file()


# ---------------------------------------------------------------------------
# Archives
# ---------------------------------------------------------------------------


@pytest.mark.process
@pytest.mark.parametrize("existing", [False, True], ids=["new-folder", "folder-with-raw-files"])
def test_a_packed_version_is_moved_with_its_list_and_a_certificate(
    cli_world: CliWorld, drive: Path, two_versions: Path, existing: bool,
) -> None:
    """With an archive nothing is fetched; afterwards the version comes back from the source alone."""
    shutil.rmtree(cli_world.user / ".gupkg" / "cache")
    if existing:
        write(drive / "tool" / "1.0", OLD, files={"a.bin": b"first"})
    run(cli_world, "pkg", "pack", "tool")
    run(cli_world, "cleanup", "tool")
    folder, there = two_versions / "1.0", drive / "tool" / "1.0"
    archive = (folder / "src" / "App.7z").read_bytes()

    run(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup", "--move")

    certificate = tomllib.loads((there / "src" / "App.certificate").read_text(encoding="utf-8"))
    assert (there / "src" / "App.7z").read_bytes() == archive and certificate["archive"]["sha256"] == digest(archive)
    assert certificate["files"]["sha256"] == digest((there / "App.files").read_bytes()) and not (folder / "src").exists()
    run(cli_world, "switch", "tool", "1.0")
    assert program(cli_world) == "old"


@pytest.mark.process
@pytest.mark.parametrize("case", ["copied", "copied-beside-a-comment", "there-without-a-list"], ids=str)
def test_an_archive_without_a_file_list_is_moved_only_when_it_is_used_from_the_source(
    cli_world: CliWorld, drive: Path, two_versions: Path, case: str,
) -> None:
    """A copy is unpacked once to make the list, which then says in the root too which files these are."""
    shutil.rmtree(cli_world.user / ".gupkg" / "cache")
    run(cli_world, "pkg", "pack", "tool@1.0")
    run(cli_world, "cleanup", "tool")
    folder, there = two_versions / "1.0", drive / "tool" / "1.0"
    (folder / "App.files").unlink()
    if case == "there-without-a-list":
        shutil.copytree(folder, there)
    if case == "copied-beside-a-comment":
        write(there, OLD)
        (there / "pkg.toml").write_text("# mine\n" + (there / "pkg.toml").read_text(encoding="utf-8"), encoding="utf-8")

    found = run(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup", "--move", ok=case != "there-without-a-list")

    if case == "there-without-a-list":
        assert "would not use it from there, so nothing was deleted" in found["error"]["message"] and (folder / "src" / "App.7z").is_file()
    else:
        assert not (folder / "src").exists() and (folder / "App.files").read_bytes() == (there / "App.files").read_bytes()
        run(cli_world, "switch", "tool", "1.0")
        assert program(cli_world) == "old"


@pytest.mark.process
def test_an_archive_in_the_source_is_read_completely_before_the_one_here_is_deleted(
    cli_world: CliWorld, drive: Path, two_versions: Path,
) -> None:
    """A change there in the contents of a file, which the table of contents does not show, keeps the archive here."""
    run(cli_world, "pkg", "pack", "tool")
    run(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup")
    copy, own = drive / "tool" / "1.0" / "src" / "App.7z", two_versions / "1.0" / "src" / "App.7z"
    whole = copy.read_bytes()
    assert b"old" in whole, "a file this small is stored as it is"
    copy.write_bytes(whole.replace(b"old", b"odl", 1))

    refused = run(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup", "--move", ok=False)
    assert "damaged" in refused["error"]["message"] and own.is_file()
    copy.write_bytes(whole)
    run(cli_world, "pkg", "backup", "tool@1.0", "--to", "backup", "--move")
    assert not own.exists() and copy.read_bytes() == whole


@pytest.mark.process
@pytest.mark.parametrize("case", ["raw-files", "other-recipe", "stopped"], ids=["raw-files", "other-recipe", "stopped"])
def test_packing_into_a_source_follows_the_same_rule(cli_world: CliWorld, drive: Path, two_versions: Path, case: str) -> None:
    """A folder with raw files gets the archive, one with another recipe is refused, and a list without an archive is completed."""
    there = write(drive / "tool" / "1.0", OLD, files={"a.bin": b"first"}, more='[[env]]\nname = "TOOL"\nvalue = "1"' if case == "other-recipe" else "")
    if case == "stopped":
        shutil.copyfile(two_versions / "1.0" / "App.files", there / "App.files")
    before = snapshot(drive)

    found = run(cli_world, "pkg", "pack", "tool@1.0", "-o", "backup", ok=case != "other-recipe")

    if case == "other-recipe":
        assert str(there) in found["error"]["message"] and "another recipe" in found["error"]["message"] and snapshot(drive) == before
    else:
        assert {name: data for name, data in snapshot(drive).items() if name in before} == before
        assert {path.name for path in (there / "src").iterdir()} == {"a.bin", "App.7z", "App.certificate"} and (there / "App.files").is_file()
        assert "is unchanged since it was certified" in said(cli_world, "pkg", "pack", "tool@1.0", "-o", "backup", "--check")
