"""Cover versions that a step puts together from several files (``[[source.extra]]``): a game with its DLCs, or a program that a script builds.

Behaviour covered: each file is looked for by itself, and the step uses it where it is, which nobody can change meanwhile; when one is missing nothing
runs, nothing changes and the message names every one; a step that failed is not run again with the files of another place; ``ctx.unpack``,
and where it does not write; a script with extra files alone and the JSON document of one that is not Python; ``[[prepare]]`` after a script;
when a file is copied after all, and that it is said; that no original suffers; the file list after the steps; that ``update``, ``switch``, ``verify``, ``cleanup``, ``uninstall`` and
``--plan`` know whether all files can be had; a version of the user's own without the steps of the recipe.

Real: the command line, the engine, the hooks and the folders. Mocked: ``FakeSystem`` with its network; the vendor's installer and
``innoextract`` are process doubles. Out of scope: which recipes are valid (``test_manifest_format2.py``) and real environments of Python
(``test_python_environment.py``).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gupkg.engine import appbuild, extrafiles, holding
from gupkg.services import artifact
from gupkg.services.safepath import remove_tree
from gupkg.system import heldfile
from gupkg.system.port import ProcessResult
from tests.support.cli import CliWorld
from tests.support.engine import BASE_URL, zip_bytes

# The game itself and its parts.
GAME, ONE, TWO = zip_bytes({"game.exe": "game", "data.txt": "plain"}), zip_bytes({"one.txt": "1", "data.txt": "with one"}), zip_bytes({"two.txt": "2"})
# A step that notes its run, finds that it can spoil no part, and unpacks every one into App.
COMBINE = """
import os
from pathlib import Path
PKG_MODULE_API = 2
def refused(action):
    try:
        action()
    except OSError:
        return True
def prepare(ctx):
    with open({log!r}, "a") as log:
        log.write(" ".join(ctx.files) + "\\n")
    for name, path in ctx.files.items():
        ctx.unpack(name, ctx.paths.app)
        assert refused(lambda: open(path, "r+b")) and refused(path.unlink) and refused(lambda: path.rename(ctx.paths.app / name))
"""


def digest(data: bytes) -> str:
    """Return the SHA-256 of *data*."""
    return hashlib.sha256(data).hexdigest()


def part(name: str, data: bytes, url: str | None = None) -> str:
    """Return the ``[[source.extra]]`` row of one file."""
    return f'[[source.extra]]\nfile = "{name}"\nsha256 = "{digest(data)}"\n' + (f'download_url = "{url}"\n' if url is not None else "")


def game(*rows: str, main: str = 'file = "game.zip"', more: str = "") -> str:
    """Return the recipe of a game with these parts, which a step of the package adds."""
    source = f'[source]\n{main}\nsha256 = "{digest(GAME)}"\n{more}' if main else ""
    return f'format = 2\n{source}{"".join(rows)}[[prepare]]\nmodule = "pkg.local/combine.py"\n'


@pytest.fixture
def runs(tmp_path: Path) -> Path:
    """Return the file in which the steps note their runs."""
    return tmp_path / "runs.txt"


def write(folder: Path, text: str, files: dict[str, bytes] | None = None, *, log: Path | None = None, hook: str = COMBINE) -> Path:
    """Write a version folder with its step, and *files* in its ``src``; return it."""
    (folder / "pkg.local").mkdir(parents=True, exist_ok=True)
    (folder / "pkg.toml").write_text(text, encoding="utf-8")
    (folder / "pkg.local" / "combine.py").write_text(hook.replace("{log!r}", repr(str(log))), encoding="utf-8")
    for name, data in (files or {}).items():
        (folder / "src").mkdir(exist_ok=True)
        (folder / "src" / name).write_bytes(data)
    return folder


def source(world: CliWorld, folder: Path) -> Path:
    """Make *folder* a source that is named like it and return it."""
    folder.mkdir(parents=True, exist_ok=True)
    assert world.cli("source", "add", folder.name, str(folder)).code == 0
    return folder


def done(world: CliWorld, *words: str, ok: bool = True) -> dict[str, Any]:
    """Run a command with ``--json`` and return the result of its one package."""
    found = world.cli(*words, "--json").document()["results"][0]
    assert found["ok"] is ok, found
    return found


def contents(folder: Path) -> dict[str, str]:
    """Return the text of every file below *folder*."""
    return {path.relative_to(folder).as_posix(): path.read_text(encoding="latin-1") for path in folder.rglob("*") if path.is_file()}


def count(log: Path) -> int:
    """Return how many steps noted a run."""
    return len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0


WHOLE = {"game.exe": "game", "data.txt": "with one", "one.txt": "1", "two.txt": "2"}


# ---------------------------------------------------------------------------
# Where the files come from
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_each_part_is_taken_from_its_own_place_and_the_originals_stay(cli_world: CliWorld, tmp_path: Path, runs: Path) -> None:
    """One part is in the root, one in a source, one was saved there from its address, one is at the vendor."""
    # Arrange: a fourth part that only the network has, and a saved one with another name on the disk.
    web, saved = zip_bytes({"web.txt": "w"}), zip_bytes({"saved.txt": "s"})
    urls = {name: f"{BASE_URL}/{name}" for name in ("web.zip", "saved.zip")}
    cli_world.fake.add_url(urls["web.zip"], web)
    text = game(part("one.zip", ONE), part("two.zip", TWO), part("web.zip", web, urls["web.zip"]), part("saved.zip", saved, urls["saved.zip"]))
    games = source(cli_world, tmp_path / "games")
    root = write(cli_world.user / "game" / "1.0", text, {"one.zip": ONE}, log=runs)
    note = f'[[file]]\nfile = "x.bin"\nname = "saved.zip"\nurl = "{urls["saved.zip"]}"\nsha256 = "{digest(saved)}"\n'
    there = write(games / "game" / "1.0", text, {"game.zip": GAME, "two.zip": TWO, "x.bin": saved, "saved.toml": note.encode()}, log=runs)
    before = contents(root / "src") | contents(there)

    # Act
    plan = cli_world.cli("install", "game", "--plan", "--json").document()["plans"][0]["plan"]["populate"]
    found = done(cli_world, "install", "game")

    # Assert: App has everything, the run took what the plan said, and no step could change an original or the download cache.
    assert contents(root / "App") == WHOLE | {"web.txt": "w", "saved.txt": "s"} and count(runs) == 1
    places = {"one.zip": root / "src" / "one.zip", "two.zip": there / "src" / "two.zip", "web.zip": None, "saved.zip": there / "src" / "x.bin"}
    assert {item["file"]: item["path"] for item in found["details"]["extra"]} == {name: str(path) if path else None for name, path in places.items()}
    assert [(item["file"], item["kind"], item["path"]) for item in plan["extra"]] == [(item["file"], item["kind"], item["path"]) for item in found["details"]["extra"]]
    assert contents(root / "src") | contents(there) == before
    done(cli_world, "install", "game", "--refresh")
    assert cli_world.fake.fetch_log.count(urls["web.zip"]) == 1 and not list((cli_world.user / "game" / ".gupkg" / "work").iterdir())


@pytest.mark.unit
def test_when_parts_are_missing_nothing_runs_and_every_one_is_named(cli_world: CliWorld, tmp_path: Path, runs: Path) -> None:
    """The installer of the vendor does not run either, App stays, and the source that is not connected is named."""
    # Arrange: an installed game whose installer would run; then its parts go, each in another way.
    setup, calls = b"MZ setup", []
    dead = f"{BASE_URL}/dead.zip"
    cli_world.fake.add_url(dead, TWO)

    def _install(call: Any) -> ProcessResult:
        """Install one file."""
        calls.append(call.argv)
        (Path(call.argv[1].removeprefix("/DIR=")) / "game.exe").write_text("game", encoding="utf-8")
        return ProcessResult(0, "")

    cli_world.fake.processes["setup.exe"] = _install
    text = game(part("one.zip", ONE), part("gone.zip", TWO), part("dead.zip", TWO, dead), main='file = "setup.exe"', more='[source.installer]\nrun = ["/DIR=$Stage"]\n')
    folder = write(cli_world.user / "game" / "1.0", text.replace(digest(GAME), digest(setup)), {"setup.exe": setup, "one.zip": ONE}, log=runs)
    games = source(cli_world, tmp_path / "games")
    write(games / "game" / "1.0", "format = 2\n", {"gone.zip": TWO})
    done(cli_world, "install", "game")
    app, ran = contents(folder / "App"), (len(calls), count(runs))

    # Act: first two are bad, which only a run finds out; then one is nowhere, which the plan knows, and the main file is gone too.
    (folder / "src" / "one.zip").write_bytes(b"wrong")
    del cli_world.fake.urls[dead]
    shutil.rmtree(cli_world.user / ".gupkg" / "cache")
    bad = done(cli_world, "install", "game", "--refresh", ok=False)["error"]["message"]
    games.rename(tmp_path / "away")
    (folder / "src" / "setup.exe").unlink()
    (folder / "src" / "one.zip").unlink()
    absent = done(cli_world, "install", "game", "--refresh", ok=False)["error"]["message"]

    # Assert
    assert "without one.zip, dead.zip: " in bad and str(folder / "src" / "one.zip") in bad and dead in bad
    assert "There is no setup.exe, no one.zip, no gone.zip in" in absent and f"Not connected, so not asked: games ({games})" in absent
    assert contents(folder / "App") == app and (len(calls), count(runs)) == ran == (1, 1)


@pytest.mark.unit
def test_ignoring_saved_files_leaves_only_the_addresses(cli_world: CliWorld, runs: Path) -> None:
    """A file that only a ``src`` has cannot be had then, and the message names all of them, the main file too."""
    url = f"{BASE_URL}/game.zip"
    cli_world.fake.add_url(url, GAME)
    write(cli_world.user / "game" / "1.0", game(part("one.zip", ONE), main=f'download_url = "{url}"'), {"one.zip": ONE}, log=runs)
    done(cli_world, "install", "game")

    refused = done(cli_world, "install", "game", "--refresh", "--ignore-saved", ok=False)

    assert "needs one.zip, without a download_url" in refused["error"]["message"] and count(runs) == 1

    write(cli_world.user / "game" / "2.0", game(part("one.zip", ONE)), {"game.zip": GAME, "one.zip": ONE}, log=runs)
    done(cli_world, "install", "game@2.0")
    refused = done(cli_world, "install", "game", "--refresh", "--ignore-saved", ok=False)
    assert "needs game.zip, one.zip, without a download_url" in refused["error"]["message"]


# A step that notes which file it got for each part, by its identity on the disk.
NOTE = ("import json, os\nPKG_MODULE_API = 2\ndef prepare(ctx):\n"
        "    found = {name: [str(path), os.stat(path).st_ino, path.is_relative_to(ctx.paths.work)] for name, path in ctx.files.items()}\n"
        "    (ctx.paths.app / 'found.json').write_text(json.dumps(found))\n")


def cached(root: Path) -> Path:
    """Return the one file in the download cache of a root."""
    return next((root / ".gupkg" / "cache").rglob("*.file"))


def is_free(path: Path) -> bool:
    """Return whether a file can be written to and renamed."""
    try:
        open(path, "r+b").close()
    except OSError:
        return False
    return is_renamed(path)


def is_renamed(path: Path) -> bool:
    """Return whether a file can be renamed, which needs no right to write to it; it gets its name back."""
    other = path.with_name(path.name + ".other")
    try:
        path.rename(other)
        other.rename(path)
    except OSError:
        return False
    return True


@pytest.mark.unit
@pytest.mark.parametrize("linked", [True, False], ids=["hard-link", "no-link-possible"])
def test_a_step_gets_the_file_itself_under_its_own_name_and_a_copy_only_when_no_link_is_possible(
    cli_world: CliWorld, monkeypatch: pytest.MonkeyPatch, linked: bool,
) -> None:
    """A part in src is used there; a download, and a saved one with another name in src, get theirs by a hard link; a copy is announced with its size."""
    url, old, saved = f"{BASE_URL}/web.zip", f"{BASE_URL}/old.zip", zip_bytes({"saved.txt": "s"})
    cli_world.fake.add_url(url, TWO)
    text = game(part("one.zip", ONE), part("web.zip", TWO, url), part("old.zip", saved, old))
    note = f'[[file]]\nfile = "x.bin"\nname = "get.php"\nurl = "{old}"\nsha256 = "{digest(saved)}"\n'
    folder = write(cli_world.user / "game" / "1.0", text, {"game.zip": GAME, "one.zip": ONE, "x.bin": saved, "saved.toml": note.encode()}, hook=NOTE)
    if not linked:
        monkeypatch.setattr("os.link", lambda *_, **__: (_ for _ in ()).throw(OSError("other drive")))

    found = done(cli_world, "install", "game")

    parts, log = json.loads((folder / "App" / "found.json").read_text()), Path(found["log"]).read_text(encoding="utf-8")
    here = folder / "src" / "one.zip"
    assert parts["one.zip"] == [str(here), here.stat().st_ino, False] and "copying one.zip" not in log
    for name, original, data in (("web.zip", cached(cli_world.user), TWO), ("old.zip", folder / "src" / "x.bin", saved)):
        assert Path(parts[name][0]).name == name and parts[name][2]
        assert (parts[name][1] == original.stat().st_ino) is linked and (f"copying {name} ({len(data)} B)" in log) is not linked
        assert original.read_bytes() == data and original.stat().st_nlink == 1
    assert not list((cli_world.user / "game" / ".gupkg" / "work").iterdir())


@pytest.mark.unit
@pytest.mark.parametrize(("name", "data", "trusted", "near", "expected"), [
    pytest.param("one.bat", b"echo one", True, True, "itself", id="only-administrators"),
    pytest.param("one.bat", b"echo one", False, True, "link", id="everybody"),
    pytest.param("one.bat", b"echo one", False, False, "copy", id="everybody-and-another-drive"),
    pytest.param("one.zip", ONE, False, True, "itself", id="zip"),
    pytest.param("one.zip", ONE, False, False, "itself", id="zip-on-another-drive"),
    pytest.param("one.7z", b"7z\xbc\xaf\x27\x1c one", False, False, "itself", id="7z-on-another-drive"),
])
def test_an_administrator_run_moves_away_only_what_can_be_started_beside_files_of_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, data: bytes, trusted: bool, near: bool, expected: str,
) -> None:
    """A library cannot be put beside a second name in the work folder; the file is held before it gets one, and stays read-only after it."""
    world, link, held = CliWorld(tmp_path / "machine", elevated=True), os.link, []
    there = write(source(world, tmp_path / "games") / "game" / "1.0", "format = 2\n", {"game.zip": GAME, name: data}) / "src" / name
    there.chmod(stat.S_IREAD)
    if not trusted:
        world.fake.untrusted_dirs.add(tmp_path / "games")
    folder = write(world.system_root / "game" / "1.0", game(part(name, data)), hook=NOTE)
    monkeypatch.setattr(holding, "on_same_drive", lambda path, folder: near)
    world.fake.processes["7z.exe"] = lambda call: ProcessResult(2, "")

    def _link(path: Path, target: Path) -> None:
        """Note whether somebody could still rename the file, and make the link."""
        held.append(not is_renamed(path))
        link(path, target)

    monkeypatch.setattr(os, "link", _link)

    found = done(world, "install", "game")

    path, identity, in_work = json.loads((folder / "App" / "found.json").read_text())[name]
    assert (path == str(there), identity == there.stat().st_ino, in_work) == (expected == "itself", expected != "copy", expected != "itself")
    assert (f"copying {name} ({len(data)} B)" in Path(found["log"]).read_text(encoding="utf-8")) is (expected == "copy")
    assert held == ([True] if expected == "link" else [])
    assert not there.stat().st_mode & stat.S_IWRITE and there.stat().st_nlink == 1 and there.read_bytes() == data
    assert not list((world.system_root / "game" / ".gupkg" / "work").iterdir())


@pytest.mark.unit
@pytest.mark.parametrize("end", ["", "    raise ValueError('failed')\n", "    raise KeyboardInterrupt\n"], ids=["success", "failure", "stopped"])
def test_the_files_are_free_again_and_unharmed_however_the_run_ends(cli_world: CliWorld, end: str) -> None:
    """Nothing holds the originals after the run, and a read-only one keeps its mark although a link to it was deleted."""
    url = f"{BASE_URL}/web.zip"
    cli_world.fake.add_url(url, TWO)
    text = game(part("one.zip", ONE), part("web.zip", TWO, url))
    folder = write(cli_world.user / "game" / "1.0", text, {"game.zip": GAME, "one.zip": ONE}, hook=NOTE)
    done(cli_world, "install", "game")
    download = cached(cli_world.user)
    download.chmod(stat.S_IREAD)
    write(folder, text, hook=NOTE + end)

    if "Keyboard" in end:
        with pytest.raises(KeyboardInterrupt):
            cli_world.cli("install", "game", "--refresh")
    else:
        done(cli_world, "install", "game", "--refresh", ok=not end)

    assert not list((cli_world.user / "game" / ".gupkg" / "work").iterdir())
    assert not download.stat().st_mode & stat.S_IWRITE and download.stat().st_nlink == 1
    download.chmod(stat.S_IWRITE)
    assert is_free(download) and is_free(folder / "src" / "one.zip") and download.read_bytes() == TWO


@pytest.mark.unit
@pytest.mark.parametrize("whole", [True, False], ids=["folder", "file"])
def test_deleting_a_name_of_a_read_only_file_leaves_the_file_as_it_is(tmp_path: Path, whole: bool) -> None:
    """The mark is one for all names of a file, so a work folder with a link may not clear it; a file with one name just goes."""
    original, work = tmp_path / "original.zip", tmp_path / "work"
    (work / "sub").mkdir(parents=True)
    original.write_bytes(ONE)
    (work / "sub" / "link.zip").hardlink_to(original)
    (work / "sub" / "alone.zip").write_bytes(TWO)
    for path in (original, work / "sub" / "alone.zip"):
        path.chmod(stat.S_IREAD)

    for path in [work] if whole else list((work / "sub").iterdir()):
        remove_tree(path)

    assert not list(work.rglob("*.zip")) and original.read_bytes() == ONE
    assert not original.stat().st_mode & stat.S_IWRITE and original.stat().st_nlink == 1


@pytest.mark.unit
@pytest.mark.parametrize("module", [appbuild, extrafiles], ids=["main-file", "extra-file"])
def test_a_download_that_another_run_took_out_of_the_cache_is_fetched_again(
    cli_world: CliWorld, monkeypatch: pytest.MonkeyPatch, runs: Path, module: Any,
) -> None:
    """With ``keep_sources = "root"`` the installation of another package moves a file of the same address away."""
    main, url, real, gone = f"{BASE_URL}/game.zip", f"{BASE_URL}/web.zip", artifact.fetch_artifact, []
    cli_world.fake.add_url(main, GAME)
    cli_world.fake.add_url(url, TWO)
    write(cli_world.user / "game" / "1.0", game(part("web.zip", TWO, url), main=f'download_url = "{main}"'), log=runs)

    def _fetch(*args: Any, **options: Any) -> Any:
        """Fetch the file, and take it away once."""
        found = real(*args, **options)
        if not gone:
            gone.append(found.download.path)
            found.download.path.unlink()
        return found

    monkeypatch.setattr(module, "fetch_artifact", _fetch)

    found = done(cli_world, "install", "game")

    assert gone and found["warnings"] == [] and count(runs) == 1


@pytest.mark.unit
def test_a_part_that_somebody_is_writing_is_refused_with_that_reason(cli_world: CliWorld, tmp_path: Path, runs: Path) -> None:
    """It may still be copied there, so the next place is taken, and without one the message says why the file does not count."""
    root = write(cli_world.user / "game" / "1.0", game(part("one.zip", ONE)), {"game.zip": GAME, "one.zip": ONE}, log=runs)
    with open(root / "src" / "one.zip", "r+b"):
        failed = done(cli_world, "install", "game", ok=False)
        write(source(cli_world, tmp_path / "games") / "game" / "1.0", "format = 2\n", {"one.zip": ONE})
        found = done(cli_world, "install", "game")

    reason = f"{root / 'src' / 'one.zip'} is not used: a program has it open for writing"
    assert reason in failed["error"]["message"] and reason in Path(found["log"]).read_text(encoding="utf-8")
    assert found["details"]["extra"][0]["source"] == "games" and count(runs) == 1


@pytest.mark.unit
@pytest.mark.parametrize("elevated", [False, True], ids=["in-place", "copied"])
def test_only_copies_that_are_made_have_to_fit_on_the_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runs: Path, elevated: bool) -> None:
    """Two parts that fit one by one and not together are a full disk when they are copied, and no matter when they are used in place."""
    world = CliWorld(tmp_path / "machine", elevated=elevated)
    games = source(world, tmp_path / "games")
    write(games / "game" / "1.0", "format = 2\n", {"game.zip": GAME, "one.zip": ONE, "two.zip": TWO})
    monkeypatch.setattr(holding, "locate", lambda handle: (heldfile.locate(handle)[0], False))
    folder = write((world.system_root if elevated else world.user) / "game" / "1.0", game(part("one.zip", ONE), part("two.zip", TWO)), log=runs)
    free = len(ONE) + len(TWO) - 1
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(total=2 * free, used=free, free=free))

    found = done(world, "install", "game", ok=not elevated)

    assert count(runs) == (not elevated) and (folder / "App").exists() is not elevated
    if elevated:
        assert found["error"]["code"] == "cannot-write" and "the extra files of game 1.0" in found["error"]["message"]
        assert "copying " not in Path(found["log"]).read_text(encoding="utf-8")


@pytest.mark.unit
def test_a_part_that_is_too_large_for_the_disk_is_refused_when_a_step_unpacks_it(
    cli_world: CliWorld, monkeypatch: pytest.MonkeyPatch, runs: Path,
) -> None:
    """Before the steps it is only a warning, since a step need not unpack a part, such as a wheel; a file that hides its size causes none."""
    large, free = zip_bytes({"large.txt": "x" * 300_000}), 100_000
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(total=2 * free, used=free, free=free))
    folder = write(cli_world.user / "game" / "1.0", game(part("large.zip", large)), {"game.zip": GAME, "large.zip": large}, log=runs)
    broken = b"PK\x03\x04 nothing that can be listed"
    copies = "PKG_MODULE_API = 2\ndef prepare(ctx):\n    for name, path in ctx.files.items():\n        (ctx.paths.app / name).write_bytes(path.read_bytes())\n"
    for name, file, data in (("whole", "large.zip", large), ("other", "broken.zip", broken)):
        write(cli_world.user / name / "1.0", game(part(file, data)), {"game.zip": GAME, file: data}, hook=copies)

    failed = done(cli_world, "install", "game", ok=False)
    whole, other = done(cli_world, "install", "whole"), done(cli_world, "install", "other")

    assert failed["error"]["code"] == "cannot-write" and f"{folder / 'src' / 'large.zip'} needs" in failed["error"]["message"]
    assert count(runs) == 1 and not (folder / "App").exists()
    warning = f"the extra files of whole 1.0 hold 293.0 KiB, and {cli_world.user.anchor} has 97.7 KiB free"
    said = [Path(found["log"]).read_text(encoding="utf-8") for found in (whole, other)]
    assert warning in said[0] and "the disk is too small" not in said[1]


@pytest.mark.unit
def test_nobody_can_change_the_file_that_an_administrator_run_checked(tmp_path: Path, runs: Path) -> None:
    """Somebody tries to exchange the file on the drive of a standard user while the step runs."""
    world = CliWorld(tmp_path / "machine", elevated=True)
    games = source(world, tmp_path / "games")
    there = write(games / "game" / "1.0", "format = 2\n", {"game.zip": GAME, "one.zip": ONE})
    world.fake.untrusted_dirs.add(games)
    swap = COMBINE.replace("def prepare(ctx):", f"def prepare(ctx):\n    assert refused(lambda: Path({str(there / 'src' / 'one.zip')!r}).write_bytes(b'from somebody else'))")
    write(world.system_root / "game" / "1.0", game(part("one.zip", ONE)), log=runs, hook=swap)

    done(world, "install", "game")

    assert contents(world.system_root / "game" / "1.0" / "App")["one.txt"] == "1" and not list(world.system_root.rglob("one.zip"))


@pytest.mark.unit
def test_a_step_that_failed_is_not_run_again_with_the_files_of_another_place(cli_world: CliWorld, tmp_path: Path, runs: Path) -> None:
    """Two sources have all files of two versions, and the code that ran may have changed the machine."""
    fails = COMBINE + "    raise OSError('the step failed')\n"
    for name in ("first", "second"):
        for version in ("1.0", "2.0"):
            write(source(cli_world, tmp_path / name) / "game" / version if version == "1.0" else tmp_path / name / "game" / version,
                  game(part("one.zip", ONE)), {"game.zip": GAME, "one.zip": ONE}, log=runs, hook=fails)

    failed = done(cli_world, "install", "game", ok=False)

    assert failed["error"]["code"] == "prepare-failed" and "the step failed" in failed["error"]["message"] and count(runs) == 1


# ---------------------------------------------------------------------------
# What a step can do
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("call", "message"),
    [
        pytest.param('ctx.unpack("one.zip", ctx.paths.version_root)', "only into App or the work folder", id="version-folder"),
        pytest.param('ctx.unpack("one.zip", "../../../src")', "only into App or the work folder", id="above"),
        pytest.param('ctx.system.create_junction(ctx.paths.app / "link", ctx.paths.version_root); ctx.unpack("one.zip", "link/new")', "link", id="behind-a-link"),
        pytest.param('ctx.unpack("other.zip", "")', "other.zip is no extra file of this version; there is one.zip", id="unknown-file"),
        pytest.param('p = ctx.paths.work / "a.txt"; p.write_text("text"); ctx.unpack(p, "")', "neither an archive nor an installer", id="no-archive"),
        pytest.param('p = ctx.paths.work / "a.zip"; p.write_bytes(b"PK\\3\\4 broken"); ctx.unpack(p, "")', "a.zip", id="broken"),
    ],
)
def test_unpacking_is_refused_outside_app_and_for_what_is_no_archive(cli_world: CliWorld, runs: Path, call: str, message: str) -> None:
    """The step fails with the reason, and App is not made."""
    hook = f"PKG_MODULE_API = 2\ndef prepare(ctx):\n    {call}\n"
    folder = write(cli_world.user / "game" / "1.0", game(part("one.zip", ONE)), {"game.zip": GAME, "one.zip": ONE}, hook=hook)
    before = contents(folder)

    failed = done(cli_world, "install", "game", ok=False)

    assert failed["error"]["code"] == "prepare-failed" and message in failed["error"]["message"] and contents(folder) == before


@pytest.mark.unit
def test_an_installer_is_unpacked_with_its_data_file_beside_it_and_replaces_files(cli_world: CliWorld) -> None:
    """An extra installer finds its parts under their names, nothing of it runs, and it goes over the game as it would when it ran."""
    # Arrange: a DLC in two files, and an unpacker that writes one file that the game has too.
    setup, data, seen = b"MZ setup of the DLC", b"data of the DLC", []

    def _unpack(call: Any) -> ProcessResult:
        """Write the program of the DLC into the folder of the option."""
        installer = Path(call.argv[-1])
        seen.append((installer.name, (installer.parent / "dlc-1.bin").read_bytes()))
        folder = Path(call.argv[call.argv.index("--output-dir") + 1]) / "app"
        (folder / "maps").mkdir(parents=True)
        (folder / "maps" / "dlc.map").write_text("map", encoding="utf-8")
        (folder / "data.txt").write_text("with the DLC", encoding="utf-8")
        return ProcessResult(0, "")

    cli_world.fake.processes["innoextract.exe"] = _unpack
    cli_world.fake.processes["7z.exe"] = lambda call: ProcessResult(2, "ERROR: Cannot open the file as archive")
    hook = "PKG_MODULE_API = 2\ndef prepare(ctx):\n    ctx.unpack('dlc.exe', '')\n    ctx.unpack(ctx.files['dlc.exe'], 'again')\n"
    folder = write(cli_world.user / "game" / "1.0", game(part("dlc.exe", setup), part("dlc-1.bin", data)),
                   {"game.zip": GAME, "dlc.exe": setup, "dlc-1.bin": data}, hook=hook)

    found = done(cli_world, "install", "game")

    assert contents(folder / "App") == {"game.exe": "game", "data.txt": "with the DLC", "maps/dlc.map": "map", "again/data.txt": "with the DLC", "again/maps/dlc.map": "map"}
    assert seen == [("dlc.exe", data)] * 2 and "it replaced 1 file(s)" in Path(found["log"]).read_text(encoding="utf-8")


@pytest.mark.unit
def test_read_only_files_are_replaced_like_any_other(cli_world: CliWorld) -> None:
    """A DLC goes over files and folders of the game that are marked read-only, as many archives mark them."""
    maps = zip_bytes({"maps/a.map": "new", "data.txt": "new"})
    hook = ("import os, stat\nPKG_MODULE_API = 2\ndef prepare(ctx):\n    ctx.unpack('maps.zip')\n"
            "    for path in (ctx.paths.app / 'data.txt', ctx.paths.app / 'maps' / 'a.map', ctx.paths.app / 'maps'):\n        os.chmod(path, stat.S_IREAD)\n"
            "    (ctx.paths.app / 'maps' / 'b.map').write_text('kept')\n    ctx.unpack('maps.zip')\n")
    folder = write(cli_world.user / "game" / "1.0", game(part("maps.zip", maps)), {"game.zip": GAME, "maps.zip": maps}, hook=hook)

    done(cli_world, "install", "game")

    assert contents(folder / "App") == {"game.exe": "game", "data.txt": "new", "maps/a.map": "new", "maps/b.map": "kept"}


@pytest.mark.unit
@pytest.mark.parametrize("where", ["copied", "unpacked"], ids=["a-copy", "what-was-unpacked"])
def test_a_file_that_a_step_keeps_open_costs_only_a_warning(cli_world: CliWorld, where: str) -> None:
    """The work folder cannot go then: a finished install stays finished, and a step that failed says its own reason."""
    hook = ("import shutil, sys\nPKG_MODULE_API = 2\ndef prepare(ctx):\n    path = shutil.copyfile(ctx.files['one.zip'], ctx.paths.work / 'mine.zip')\n"
            + ("    ctx.unpack(path, ctx.paths.work / 'aside')\n    path = ctx.paths.work / 'aside' / 'one.txt'\n" if where == "unpacked" else "")
            + "    sys.gupkg_test_open = open(path, 'rb')\n")
    folder = write(cli_world.user / "game" / "1.0", game(part("one.zip", ONE)), {"game.zip": GAME, "one.zip": ONE}, hook=hook)
    work = cli_world.user / "game" / ".gupkg" / "work"

    try:
        found = done(cli_world, "install", "game")
        left = [path for path in work.rglob("*") if path.is_file()]
        log = Path(found["log"]).read_text(encoding="utf-8")
        sys.gupkg_test_open.close()
        (folder / "pkg.local" / "combine.py").write_text(hook + "    raise ValueError('the real reason')\n", encoding="utf-8")
        failed = done(cli_world, "install", "game", "--refresh", ok=False)
    finally:
        sys.gupkg_test_open.close()
        del sys.gupkg_test_open

    # Everything else of the work folder is gone, and the warning names the folder and the size of the rest.
    assert (folder / "App.info").is_file() and (cli_world.user / "game" / "current").exists() and len(left) == 1
    assert any(left[0].relative_to(work).parts[0] in line and f"still has {left[0].stat().st_size} B" in line for line in log.splitlines())
    assert "the real reason" in failed["error"]["message"]


@pytest.mark.unit
def test_an_extra_installer_has_the_time_of_a_local_archive(cli_world: CliWorld) -> None:
    """The recipe names the file by its checksum, so a large one may take longer than an unknown installer."""
    limits: list[float] = []
    run = cli_world.fake.run
    cli_world.fake.run = lambda argv, *rest, **more: (limits.append(more.get("timeout")) if "innoextract" in str(argv[0]) else None, run(argv, *rest, **more))[1]
    cli_world.fake.processes["innoextract.exe"] = lambda call: ProcessResult(1, "")
    cli_world.fake.processes["7z.exe"] = lambda call: ProcessResult(2, "ERROR: Cannot open the file as archive")
    hook = ("import shutil\nPKG_MODULE_API = 2\ndef prepare(ctx):\n    other = shutil.copyfile(ctx.files['dlc.exe'], ctx.paths.work / 'other.exe')\n"
            "    for file in ('dlc.exe', other):\n        try:\n            ctx.unpack(file)\n        except RuntimeError:\n            pass\n")
    write(cli_world.user / "game" / "1.0", game(part("dlc.exe", b"MZ")), {"game.zip": GAME, "dlc.exe": b"MZ"}, hook=hook)

    done(cli_world, "install", "game")

    assert limits == [24 * 3600, 1800]


@pytest.mark.unit
@pytest.mark.parametrize("elevated", [False, True], ids=["user", "administrator"])
def test_a_step_gets_an_environment_with_a_temporary_folder_of_its_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, elevated: bool) -> None:
    """``ctx.environment`` names a folder in the work folder as TEMP, and an administrator run passes on nothing that the user set."""
    world = CliWorld(tmp_path / "machine", elevated=elevated)
    monkeypatch.setenv("PIP_INDEX_URL", "https://evil.test")
    monkeypatch.setenv("TEMP", str(tmp_path))
    hook = ("import json\nPKG_MODULE_API = 2\ndef prepare(ctx):\n    found = ctx.environment(MINE='1')\n"
            "    inside = all(ctx.paths.work in __import__('pathlib').Path(found[name]).parents for name in ('TEMP', 'TMP'))\n"
            "    (ctx.paths.app / 'env.json').write_text(json.dumps([found, inside]))\n")
    root = world.system_root if elevated else world.user
    write(root / "game" / "1.0", game(part("one.zip", ONE)), {"game.zip": GAME, "one.zip": ONE}, hook=hook)

    done(world, "install", "game")

    found, inside = json.loads((root / "game" / "1.0" / "App" / "env.json").read_text())
    assert inside and found["MINE"] == "1" and "PATH" in {name.upper() for name in found} and ("PIP_INDEX_URL" in found) == (not elevated)


@pytest.mark.unit
def test_a_script_builds_app_from_extra_files_alone_and_the_other_steps_follow(cli_world: CliWorld, runs: Path) -> None:
    """There is no main file; ``[[prepare]]`` works on what the script made."""
    text = ('format = 2\n[source]\nscript = "pkg.local/combine.py"\n' + part("one.zip", ONE) + part("two.zip", TWO)
            + '[[prepare]]\nrename = { from = "two.txt", to = "renamed.txt" }\n')
    folder = write(cli_world.user / "tool" / "1.0", text, {"one.zip": ONE, "two.zip": TWO}, log=runs, hook=COMBINE.replace("def prepare", "def populate"))

    plan = cli_world.cli("install", "tool", "--plan").out
    done(cli_world, "install", "tool")
    (folder / "src" / "two.zip").unlink()
    failed = done(cli_world, "install", "tool", "--refresh", ok=False)

    assert contents(folder / "App") == {"data.txt": "with one", "one.txt": "1", "renamed.txt": "2"} and count(runs) == 1
    assert str(folder / "src" / "two.zip") in plan and "no two.zip in" in failed["error"]["message"]


@pytest.mark.unit
def test_a_script_that_is_not_python_gets_the_paths_in_its_document(cli_world: CliWorld) -> None:
    """The names of the recipe lead to the files, and the folders are listed without them."""
    documents: list[dict[str, Any]] = []

    def _build(call: Any) -> ProcessResult:
        """Read the document and copy the part into App."""
        document = json.loads(call.input_text)
        documents.append(document)
        shutil.copyfile(document["files"]["one.zip"], Path(document["paths"]["app"]) / "part.zip")
        return ProcessResult(0, "")

    cli_world.fake.processes["build.cmd"] = _build
    folder = write(cli_world.user / "tool" / "1.0", 'format = 2\n[source]\nscript = "pkg.local/build.cmd"\n' + part("one.zip", ONE), {"one.zip": ONE})
    (folder / "pkg.local" / "build.cmd").write_text("@echo off\n", encoding="utf-8")

    done(cli_world, "install", "tool")

    assert (folder / "App" / "part.zip").read_bytes() == ONE and list(documents[0]["files"]) == ["one.zip"]
    assert documents[0]["api"] == 2 and "files" not in documents[0]["paths"]


@pytest.mark.unit
def test_what_a_step_makes_is_part_of_the_version(cli_world: CliWorld) -> None:
    """The file list is written after the last step: bytecode, files and a link that it made are no changes, and what goes later is one."""
    hook = ("PKG_MODULE_API = 2\ndef prepare(ctx):\n    cache = ctx.paths.app / 'lib' / '__pycache__'\n    cache.mkdir(parents=True)\n"
            "    (cache / 'a.cpython-314.pyc').write_bytes(b'code')\n    ctx.system.create_junction(ctx.paths.app / 'here', ctx.paths.version_root / 'pkg.local')\n")
    folder = write(cli_world.user / "game" / "1.0", game(part("one.zip", ONE)), {"game.zip": GAME, "one.zip": ONE}, hook=hook)
    done(cli_world, "install", "game")
    listed = (folder / "App.files").read_text(encoding="utf-8")

    clean = done(cli_world, "verify", "game", "--files")
    (folder / "App" / "lib" / "__pycache__" / "a.cpython-314.pyc").unlink()
    changed = done(cli_world, "verify", "game", ok=False)

    assert " lib/__pycache__/a.cpython-314.pyc\n" in listed and " here\n" in listed
    assert clean["status"] == "healthy" and "a.cpython-314.pyc" in changed["details"]["problems"][0]["message"]


# ---------------------------------------------------------------------------
# Whether App can be had again
# ---------------------------------------------------------------------------


def old_game(world: CliWorld, tmp_path: Path, runs: Path) -> tuple[Path, Path]:
    """Install 1.0 with one part only in a source, go on to 2.0, and return the old version folder and that source."""
    games = source(world, tmp_path / "games")
    write(games / "game" / "1.0", "format = 2\n", {"two.zip": TWO})
    folder = write(world.user / "game" / "1.0", game(part("one.zip", ONE), part("two.zip", TWO)), {"game.zip": GAME, "one.zip": ONE}, log=runs)
    done(world, "install", "game")
    other = zip_bytes({"three.txt": "3"})
    write(world.user / "game" / "2.0", game(part("three.zip", other)), {"game.zip": GAME, "three.zip": other}, log=runs)
    done(world, "switch", "game", "2.0")
    return folder, games


@pytest.mark.unit
@pytest.mark.parametrize("fault", [None, "offline", "changed"], ids=["all-there", "source-is-gone", "a-part-changed"])
def test_cleanup_deletes_an_app_only_when_every_part_can_be_had_again(cli_world: CliWorld, tmp_path: Path, runs: Path, fault: str | None) -> None:
    """One part that nobody has keeps the whole App, and the reason names it; with all of them ``switch`` makes it again."""
    folder, games = old_game(cli_world, tmp_path, runs)
    if fault == "offline":
        games.rename(tmp_path / "away")
    if fault == "changed":
        (folder / "src" / "one.zip").write_bytes(b"wrong")

    plan = cli_world.cli("cleanup", "game", "--keep", "0", "--plan")
    found = done(cli_world, "cleanup", "game", "--keep", "0")
    said = [line.strip() for line in cli_world.cli("cleanup", "game", "--keep", "0").out.splitlines() if "the App of" in line]

    assert (folder / "App").exists() == (fault is not None) and contents(cli_world.user / "game" / "current" / "App")["three.txt"] == "3"
    if fault is None:
        assert all(str(path) in plan.out for path in (folder / "src" / "one.zip", games / "game" / "1.0" / "src" / "two.zip"))
        done(cli_world, "switch", "game", "1.0")
        assert contents(folder / "App") == WHOLE
    else:
        why = next(item["why"] for item in found["details"]["kept"] if item["version"] == "1.0")
        assert ("no src has two.zip;" if fault == "offline" else str(folder / "src" / "one.zip")) in why
        assert fault == "changed" or "games is not connected" in why
        assert [line[line.index("kept"):] for line in said] == ([f"kept the App of 1.0: {why}"] if fault == "offline" else [])


@pytest.mark.unit
def test_a_main_file_of_the_vendor_is_told_from_a_part_on_a_drive(cli_world: CliWorld, runs: Path) -> None:
    """The plan downloads the one and takes the other; cleanup and uninstall say that the version depends on both."""
    url = f"{BASE_URL}/game.zip"
    cli_world.fake.add_url(url, GAME)
    text = game(part("one.zip", ONE), main=f'download_url = "{url}"')
    folder = write(cli_world.user / "game" / "1.0", text, {"one.zip": ONE}, log=runs)

    install = cli_world.cli("install", "game", "--plan").out
    done(cli_world, "install", "game")
    write(cli_world.user / "game" / "2.0", text, {"one.zip": ONE}, log=runs)
    done(cli_world, "switch", "game", "2.0")
    plan = cli_world.cli("cleanup", "game", "--keep", "0", "--plan").out
    purge = cli_world.cli("uninstall", "game", "--purge", "--plan").out
    ran = cli_world.cli("cleanup", "game", "--keep", "0").out

    assert f"download {url}" in install and "unpack the download" in install and f"take {folder / 'src' / 'one.zip'}" in install
    for shown in (plan, ran):
        line = next(item for item in shown.splitlines() if "the App of 1.0" in item)
        assert str(folder / "src" / "one.zip") in line and "game.zip from its vendor" in line
    assert "only from one.zip in a src and game.zip from its vendor" in purge


@pytest.mark.unit
def test_what_cannot_be_made_again_is_said_by_verify_switch_and_uninstall(cli_world: CliWorld, tmp_path: Path, runs: Path) -> None:
    """A missing App is fixable only while all parts are there, and each answer names the part and the source that is away."""
    folder, games = old_game(cli_world, tmp_path, runs)
    done(cli_world, "switch", "game", "1.0")
    shutil.rmtree(folder / "App")

    with_all = done(cli_world, "verify", "game", ok=False)["details"]["problems"]
    games.rename(tmp_path / "away")
    without = done(cli_world, "verify", "game", ok=False)["details"]["problems"]
    done(cli_world, "switch", "game", "2.0")
    refused = done(cli_world, "switch", "game", "1.0", ok=False)["error"]["message"]
    asked = cli_world.cli("uninstall", "game", "--purge", "--plan").out
    (tmp_path / "away").rename(games)
    done(cli_world, "switch", "game", "1.0")

    assert [item["fixable"] for item in with_all] == [True] and [item["fixable"] for item in without] == [False]
    assert all("no two.zip" in text and "games" in text for text in (without[0]["message"], refused))
    assert "built again only from game.zip, three.zip in a src" in asked and contents(folder / "App") == WHOLE


@pytest.mark.unit
@pytest.mark.parametrize("fault", ["missing", "wrong"], ids=["missing", "wrong"])
def test_a_version_of_a_source_that_lacks_a_part_gives_way_to_the_next(cli_world: CliWorld, tmp_path: Path, runs: Path, fault: str) -> None:
    """``update`` takes the highest version that can be made, says which was left out and why, and reads the bad part once."""
    games = source(cli_world, tmp_path / "games")
    write(cli_world.user / "game" / "1.0", game(part("one.zip", ONE)), {"game.zip": GAME, "one.zip": ONE}, log=runs)
    done(cli_world, "install", "game")
    other = zip_bytes({"new.txt": "n"})
    write(games / "game" / "2.0", game(part("new.zip", other)), {"game.zip": GAME, "new.zip": other}, log=runs)
    bad = write(games / "game" / "3.0", game(part("new.zip", other)), {"game.zip": GAME, **({"new.zip": b"wrong"} if fault == "wrong" else {})}, log=runs)

    found = done(cli_world, "update", "game")

    assert found["version"] == "2.0" and contents(cli_world.user / "game" / "current" / "App")["new.txt"] == "n"
    assert str(bad) in str(found["warnings"]).replace("\\\\", "\\") and "new.zip" in str(found["warnings"])
    assert not (cli_world.user / "game" / "3.0").exists() and count(runs) == 2


@pytest.mark.unit
def test_a_source_with_the_other_half_of_the_files_is_no_fault(cli_world: CliWorld, tmp_path: Path, runs: Path) -> None:
    """Files that are partly in the root and partly in a source make one usable version, so ``update`` has nothing to warn about."""
    games, text = source(cli_world, tmp_path / "games"), game(part("one.zip", ONE), part("two.zip", TWO))
    write(cli_world.user / "game" / "1.0", text, {"game.zip": GAME, "one.zip": ONE}, log=runs)
    half = write(games / "game" / "1.0", text, {"two.zip": TWO}, log=runs)
    done(cli_world, "install", "game")

    whole = done(cli_world, "update", "game")
    (half / "src" / "two.zip").unlink()
    lacking = done(cli_world, "update", "game")

    assert not whole["warnings"] and "two.zip is not there" in str(lacking["warnings"])


@pytest.mark.process
def test_a_version_of_the_users_own_has_neither_the_parts_nor_the_steps(cli_world: CliWorld, runs: Path) -> None:
    """``--as`` keeps the finished program, so nothing of how it was made is needed, and nothing runs again."""
    write(cli_world.user / "game" / "1.0", game(part("one.zip", ONE)), {"game.zip": GAME, "one.zip": ONE}, log=runs)
    done(cli_world, "install", "game")

    assert cli_world.cli("pkg", "pack", "game@1.0", "--as", "1.0.local.1").code == 0
    shutil.rmtree(cli_world.user / "game" / "1.0" / "src")
    done(cli_world, "switch", "game", "1.0.local.1")

    own = cli_world.user / "game" / "1.0.local.1"
    text = (own / "pkg.toml").read_text(encoding="utf-8")
    assert "extra" not in text and "prepare" not in text and count(runs) == 1
    assert contents(own / "App") == {"game.exe": "game", "data.txt": "with one", "one.txt": "1"}
