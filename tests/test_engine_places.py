"""Cover where the ``App`` of a version is made from: ``src`` in the root, ``src`` in the local sources, then the address of the recipe.

Behaviour covered: the order of the places, and that a refused file is named and the next place is tried; that nothing changes when no place
is left; which notes of ``saved.toml`` count; what an unverified or an administrator run accepts; ``--ignore-saved``; which ``App.7z`` of a
source is accepted; that ``--plan`` names the place that the run takes; that ``cleanup`` relies on a saved file only after reading it;
which version and which recipe ``update`` takes, and that its result says whether the vendor was asked and where the files came from.

Real: the command line, the engine, the folders and, in the ``process`` tests, the bundled 7-Zip. Mocked: ``FakeSystem`` with its network.
Out of scope: reading the recipe (``test_payload_addresses.py``, ``test_manifest_format2.py``), what an installer does
(``test_engine_installer.py``), and archives that a damaged disk spoils in the root (``test_engine_packed.py``).
"""

from __future__ import annotations

import ctypes
import hashlib
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gupkg.engine import holding, lifecycle, packed
from gupkg.services import artifact
from gupkg.services.unpack import UnpackError, extract
from gupkg.system import heldfile
from gupkg.system.port import ProcessResult
from tests.support.cli import CliWorld
from tests.support.engine import BASE_URL, zip_bytes

# What the vendor offers, and the address that it does so at.
GOOD, URL = zip_bytes({"app.exe": "the vendor's"}), f"{BASE_URL}/tool-1.0.zip"


def digest(data: bytes) -> str:
    """Return the SHA-256 of *data*."""
    return hashlib.sha256(data).hexdigest()


def recipe(*lines: str, sha256: str | None = digest(GOOD)) -> str:
    """Return a definition with these lines in ``[source]``."""
    return "\n".join(("format = 2", "[source]", *lines, *((f'sha256 = "{sha256}"',) if sha256 else ()))) + "\n"


def write(folder: Path, text: str, files: dict[str, bytes | str] | None = None) -> Path:
    """Write a version folder with *files* in its ``src`` and return it."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "pkg.toml").write_text(text, encoding="utf-8")
    for name, data in (files or {}).items():
        (folder / "src" / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / "src" / name).write_bytes(data if isinstance(data, bytes) else data.encode())
    return folder


def note(file: str = "a.zip", url: str = URL, sha256: str = digest(GOOD), name: str = "a.zip") -> str:
    """Return a ``saved.toml`` with one entry."""
    return f"[[file]]\nfile = '{file}'\nname = '{name}'\nurl = '{url}'\nsha256 = '{sha256}'\n"


def source(world: CliWorld, folder: Path) -> Path:
    """Make *folder* a source that is named like it and return it."""
    folder.mkdir(parents=True, exist_ok=True)
    assert world.cli("source", "add", folder.name, str(folder)).code == 0
    return folder


def done(world: CliWorld, *words: str, ok: bool = True) -> dict[str, Any]:
    """Run a command with ``--json`` and return the result of its one package."""
    result = world.cli(*words, "--json")
    found = result.document()["results"][0]
    assert found["ok"] is ok, found
    return found


def planned(world: CliWorld, *words: str) -> dict[str, Any]:
    """Return how the plan of a command would make the ``App``."""
    return world.cli(*words, "--plan", "--json").document()["plans"][0]["plan"]["populate"]


def program(world: CliWorld, mode: str = "user") -> str:
    """Return the text of the active program."""
    return (world.root(mode) / "tool" / "current" / "App" / "app.exe").read_text(encoding="utf-8")


def snapshot(folder: Path) -> dict[str, bytes]:
    """Return every file below *folder* with its contents."""
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


def forget_downloads(world: CliWorld) -> None:
    """Empty the download cache of the root, so that only the vendor has its files."""
    shutil.rmtree(world.user / ".gupkg" / "cache", ignore_errors=True)


def protect(folder: Path, *more: Path) -> None:
    """Give a finished version an address with other files, as 1.1.29 left many adopted versions, also in the copies *more*."""
    for item in (folder, *more):
        (item / "pkg.toml").write_text(recipe("shipped = true", f'download_url = "{URL}"'), encoding="utf-8")


# ---------------------------------------------------------------------------
# The order of the places
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("good", ["root", "first", "second", "address"], ids=["root", "first-source", "second-source", "address"])
def test_the_first_place_with_the_right_file_is_used_and_each_wrong_one_is_named(cli_world: CliWorld, tmp_path: Path, good: str) -> None:
    """The root comes before the sources in their order and the address comes last; no place is changed and nothing of it is copied in."""
    # Arrange: every place has a file of that name, and only from *good* on it is the right one.
    text, order = recipe(f'download_url = "{URL}"', 'file = "a.zip"'), ["root", "first", "second", "address"]
    cli_world.fake.add_url(URL, GOOD)
    folders = {"root": cli_world.user / "tool" / "1.0"}
    folders |= {name: source(cli_world, tmp_path / name) / "tool" / "1.0" for name in ("first", "second")}
    for name, folder in folders.items():
        write(folder, text, {"a.zip": GOOD if order.index(name) >= order.index(good) else b"wrong"})
    before = {name: snapshot(folder / "src") for name, folder in folders.items()}

    found = done(cli_world, "install", "tool")

    # Assert: what was used, what was said, and that the run read the folders only.
    path = str(folders[good] / "src" / "a.zip") if good != "address" else None
    assert program(cli_world) == "the vendor's" and found["details"]["vendor"] == "not asked"
    assert found["details"]["files"] == {"kind": "file" if path else "address", "path": path, "source": good if good in ("first", "second") else None}
    log = Path(found["log"]).read_text(encoding="utf-8")
    assert [name for name in folders if f"{folders[name] / 'src' / 'a.zip'} is not the file that is meant" in log] == order[:order.index(good)]
    assert {name: snapshot(folder / "src") for name, folder in folders.items()} == before


@pytest.mark.unit
def test_with_no_place_left_nothing_changes_and_the_message_names_the_bad_file_and_the_drive(cli_world: CliWorld, tmp_path: Path) -> None:
    """A rebuild whose saved file went bad while the drive with the other copy is away keeps the App that is there."""
    # Arrange: installed from the source; then that drive is unplugged and a wrong file lies in the root.
    text = recipe('file = "a.zip"')
    write(source(cli_world, tmp_path / "games") / "tool" / "1.0", text, {"a.zip": GOOD})
    done(cli_world, "install", "tool")
    (tmp_path / "games").rename(tmp_path / "unplugged")
    write(cli_world.user / "tool" / "1.0", text, {"a.zip": b"wrong"})
    before = snapshot(cli_world.user / "tool" / "1.0")

    bad = done(cli_world, "install", "tool", "--refresh", ok=False)
    (cli_world.user / "tool" / "1.0" / "src" / "a.zip").unlink()
    absent = done(cli_world, "install", "tool", "--refresh", ok=False)

    # Assert: both failures name the drive, the first one the file too.
    wrong = str(cli_world.user / "tool" / "1.0" / "src" / "a.zip")
    assert wrong in bad["error"]["message"] and all(f"games ({tmp_path / 'games'})" in item["error"]["message"] for item in (bad, absent))
    assert snapshot(cli_world.user / "tool" / "1.0") == {name: data for name, data in before.items() if name != "src/a.zip"}


@pytest.mark.unit
def test_a_source_that_is_the_root_or_a_remote_cache_gives_nothing_of_its_own(cli_world: CliWorld) -> None:
    """The ``src`` of the root is asked once, and one in the cache of a remote source never, although it has the right file."""
    # Arrange: the repository publishes a ``src``; the settings name the root itself as a source, which `source add` would refuse.
    done_root = cli_world.user / "other" / "1.0"
    text = recipe(f'download_url = "{URL}"', 'file = "a.zip"')
    write(done_root, text, {"a.zip": b"wrong"})
    published = write(cli_world.base / "published" / "tool" / "1.0", text, {"a.zip": GOOD})
    cli_world.registry({"tool": {"versions": {"1.0": published}}})
    cli_world.fake.add_url(URL, GOOD)
    settings = cli_world.user / ".gupkg" / "settings.toml"
    settings.write_text(
        f"schema = 6\n[[source]]\nname = 'self'\nfrom = '{cli_world.user}'\n"
        "[[source]]\nname = 'main'\nfrom = 'https://example.org/main.zip'\n", encoding="utf-8",
    )

    remote, own = done(cli_world, "install", "tool"), planned(cli_world, "install", "other")

    assert remote["details"]["files"]["kind"] == "address" and not (cli_world.user / "tool" / "1.0" / "src").exists()
    assert own["place"] == {"kind": "file", "path": str(done_root / "src" / "a.zip"), "source": None}
    log = Path(done(cli_world, "install", "other")["log"]).read_text(encoding="utf-8")
    assert log.count("a.zip  5 B") == 1, "a large file must not be read twice"
    assert "tool/1.0: its src folder is ignored" in cli_world.cli("registry", "status", "--json").out


@pytest.mark.unit
def test_gupkg_itself_is_never_made_from_a_src(cli_world: CliWorld, tmp_path: Path) -> None:
    """Whoever can write to a folder must not replace the installer, so only the address of its own recipe counts."""
    write(source(cli_world, tmp_path / "games") / "gupkg" / "1.0", recipe(f'download_url = "{URL}"', 'file = "a.zip"'), {"a.zip": GOOD})
    write(cli_world.user / "gupkg" / "1.0", recipe(f'download_url = "{URL}"', 'file = "a.zip"'), {"a.zip": GOOD})

    assert planned(cli_world, "install", "gupkg")["place"]["kind"] == "address"


# ---------------------------------------------------------------------------
# Notes about saved downloads
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("notes", "used"),
    [
        pytest.param(note(), True, id="fits"),
        pytest.param(note(url=f"{BASE_URL}/tool-2.0.zip"), False, id="other-address"),
        pytest.param(note(sha256="b" * 64), False, id="other-checksum"),
        pytest.param(note(file="../a.zip"), False, id="outside-src"),
        pytest.param(note(file="app.Certificate"), False, id="reserved-name"),
        pytest.param(note(file="../a.zip") + note(), True, id="one-bad-note"),
        pytest.param("[[file]\n", False, id="no-toml"),
        pytest.param("file = 3\n", False, id="no-tables"),
        pytest.param('[[file]]\nfile = "a.zip"\n', False, id="incomplete"),
    ],
)
def test_a_saved_download_stands_for_the_address_only_when_its_note_fits(cli_world: CliWorld, notes: str, used: bool) -> None:
    """A note of another address or checksum, or one that is damaged or names a place outside ``src``, is passed over and the address is used."""
    # Arrange: the right file is at every place that a note names, so that only the note decides.
    cli_world.fake.add_url(URL, GOOD)
    folder = write(cli_world.user / "tool" / "1.0", recipe(f'download_url = "{URL}"'), {"a.zip": GOOD, "App.certificate": GOOD, "saved.toml": notes})
    (folder / "a.zip").write_bytes(GOOD)

    found = done(cli_world, "install", "tool")

    assert found["details"]["files"]["kind"] == ("file" if used else "address") and program(cli_world) == "the vendor's"
    assert "is not used" not in Path(found["log"]).read_text(encoding="utf-8"), "a note of something else is no refused file"


@pytest.mark.unit
def test_a_program_that_is_copied_as_it_is_gets_the_vendors_name_from_the_note(cli_world: CliWorld) -> None:
    """Neither the address nor the name in ``src`` shows that this is a program, or what it is called."""
    data = b"the vendor's"
    write(cli_world.user / "tool" / "1.0", recipe(f'download_url = "{BASE_URL}/stable"', 'kind = "file"', sha256=digest(data)),
          {"download": data, "saved.toml": note("download", f"{BASE_URL}/stable", digest(data), name="app.exe")})

    done(cli_world, "install", "tool")

    assert program(cli_world) == "the vendor's"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("mode", "missing", "used"),
    [
        pytest.param("user", "install", "file", id="unverified"),
        pytest.param("user", "refuse", None, id="setting-refuses"),
        pytest.param("system", "install", "address", id="administrator"),
    ],
)
def test_without_a_checksum_in_the_recipe_a_saved_file_is_no_more_than_the_download(tmp_path: Path, mode: str, missing: str, used: str | None) -> None:
    """The note shows only that the copy did not change: the setting decides as for the download, and an elevated run does not take it."""
    world = CliWorld(tmp_path / "machine", elevated=mode == "system")
    world.fake.add_url(URL, GOOD)
    write(world.root(mode) / "tool" / "1.0", recipe(f'download_url = "{URL}"', sha256=None), {"a.zip": GOOD, "saved.toml": note()})
    settings = world.root(mode) / ".gupkg" / "settings.toml"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(f'schema = 6\n[checksum]\nmissing = "{missing}"\n', encoding="utf-8")

    found = done(world, "install", "tool", ok=used is not None)

    if used is None:
        assert found["status"] == "skipped" and not (world.root(mode) / "tool" / "1.0" / "App").exists()
    else:
        assert found["details"]["files"]["kind"] == used and any("without a download checksum" in text for text in found["warnings"])


@pytest.mark.unit
@pytest.mark.parametrize("text", [
    pytest.param('[source]\nfile = "a.zip"\nsha256 = "{digest}"\n', id="main-file"),
    pytest.param('[source]\ndownload_url = "source:drive/tool/1.0/src/a.zip"\nsha256 = "{digest}"\n', id="source-address"),
    pytest.param('[source]\nscript = "pkg.local/step.py"\n[[source.extra]]\nfile = "a.zip"\nsha256 = "{digest}"\n', id="extra-file"),
])
@pytest.mark.parametrize("trusted", [True, False], ids=["trusted", "others-can-change"])
def test_an_administrator_run_uses_the_file_that_it_checked_wherever_a_link_leads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, trusted: bool,
) -> None:
    """The source is behind a junction that somebody points elsewhere after the check; nobody can write to the file itself."""
    # Arrange: a good and a bad folder; the judgement of a folder follows links, as that of Windows does.
    world, good, bad, drive = CliWorld(tmp_path / "machine", elevated=True), tmp_path / "good", tmp_path / "bad", tmp_path / "drive"
    text = "format = 2\n" + text.replace("{digest}", digest(GOOD))
    for folder, data in ((good, GOOD), (bad, zip_bytes({"app.exe": "from somebody else"}))):
        write(folder / "tool" / "1.0", text, {"a.zip": data})
    world.fake.create_junction(drive, good)
    source(world, drive)
    version = write(world.root("system") / "tool" / "1.0", text)
    (version / "pkg.local").mkdir()
    (version / "pkg.local" / "step.py").write_text("PKG_MODULE_API = 2\ndef populate(ctx):\n    ctx.unpack('a.zip')\n", encoding="utf-8")
    if not trusted:
        world.fake.untrusted_dirs.add(good)
    real, refused = artifact.hash_file, []

    def _redirect(path: Path, *args: Any, **options: Any) -> Any:
        """Point the junction at the other folder once the file was read, and try to change the file."""
        found = real(path, *args, **options)
        drive.rmdir()
        world.fake.create_junction(drive, bad)
        with pytest.raises(PermissionError):
            (good / "tool" / "1.0" / "src" / "a.zip").write_bytes(b"changed")
        refused.append(path)
        return found

    monkeypatch.setattr(artifact, "hash_file", _redirect)

    found = done(world, "install", "tool")

    # A script could start a file, and then it must not be in a folder where somebody can put a library beside it, but no ZIP.
    assert program(world, "system") == "the vendor's" and len(refused) == 1
    assert "copying " not in Path(found["log"]).read_text(encoding="utf-8")
    assert not list(world.root("system").rglob("a.zip"))


@pytest.mark.unit
def test_an_administrator_run_names_the_wrong_file_and_not_its_link_in_the_work_folder(tmp_path: Path) -> None:
    """A file that a script gets is used under a second name, which is gone when somebody reads the warning."""
    world, right = CliWorld(tmp_path / "machine", elevated=True), b"echo right"
    text = f'format = 2\n[source]\nfile = "a.bat"\nsha256 = "{digest(right)}"\n[[prepare]]\nmodule = "pkg.local/step.py"\n'
    for name, data in (("one", b"echo wrong"), ("two", right)):
        write(source(world, tmp_path / name) / "tool" / "1.0", text, {"a.bat": data})
        world.fake.untrusted_dirs.add(tmp_path / name)
    version = write(world.root("system") / "tool" / "1.0", text)
    (version / "pkg.local").mkdir()
    (version / "pkg.local" / "step.py").write_text("PKG_MODULE_API = 2\ndef prepare(ctx):\n    pass\n", encoding="utf-8")

    said = Path(done(world, "install", "tool")["log"]).read_text(encoding="utf-8")

    assert f"{tmp_path / 'one' / 'tool' / '1.0' / 'src' / 'a.bat'} is not the file that is meant" in said and "from-drive" not in said


@pytest.mark.unit
def test_an_administrator_run_copies_a_file_that_is_not_on_a_local_drive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A server can change the file of a network share that is held open here, so the copy is what is checked and unpacked; it says why."""
    world = CliWorld(tmp_path / "machine", elevated=True)
    file = write(source(world, tmp_path / "games") / "tool" / "1.0", recipe('file = "a.zip"'), {"a.zip": GOOD}) / "src" / "a.zip"
    write(world.root("system") / "tool" / "1.0", recipe('file = "a.zip"'))
    monkeypatch.setattr(holding, "locate", lambda handle: (heldfile.locate(handle)[0], False))

    found = done(world, "install", "tool")

    assert program(world, "system") == "the vendor's" and found["details"]["files"]["path"] == str(file)
    assert f"copying a.zip ({len(GOOD)} B): {file} is not on a local NTFS drive" in Path(found["log"]).read_text(encoding="utf-8")


@pytest.mark.unit
def test_a_file_that_a_program_is_still_writing_is_passed_over(cli_world: CliWorld) -> None:
    """A download that is being copied into ``src`` could change between the comparison and the use."""
    cli_world.fake.add_url(URL, GOOD)
    folder = write(cli_world.user / "tool" / "1.0", recipe(f'download_url = "{URL}"', 'file = "a.zip"'), {"a.zip": GOOD})

    with open(folder / "src" / "a.zip", "ab"):
        found = done(cli_world, "install", "tool")

    assert found["details"]["files"]["kind"] == "address"


# ---------------------------------------------------------------------------
# --refresh, with and without --ignore-saved
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_refresh_takes_the_saved_file_and_ignore_saved_goes_to_the_address(cli_world: CliWorld) -> None:
    """A vendor may replace a file without a new version number; only ``--ignore-saved`` gets it, and the plan says so before."""
    new = zip_bytes({"app.exe": "replaced"})
    cli_world.fake.add_url(URL, new)
    write(cli_world.user / "tool" / "1.0", recipe(f'download_url = "{URL}"', sha256=None), {"a.zip": GOOD, "saved.toml": note()})
    done(cli_world, "install", "tool")

    # Act and assert: each plan names the place that the run then uses.
    for words, kind, text in ((("--refresh",), "file", "the vendor's"), (("--refresh", "--ignore-saved"), "address", "replaced")):
        plan, found = planned(cli_world, "install", "tool", *words), done(cli_world, "install", "tool", *words)
        assert plan["place"] == found["details"]["files"] and plan["place"]["kind"] == kind and program(cli_world) == text
    assert cli_world.cli("install", "tool", "--ignore-saved").code == 2


@pytest.mark.unit
def test_ignore_saved_still_refuses_a_file_that_the_recipe_does_not_name(cli_world: CliWorld) -> None:
    """The ``sha256`` of the recipe decides for the download as well, and the App stays."""
    write(cli_world.user / "tool" / "1.0", recipe(f'download_url = "{URL}"', 'file = "a.zip"'), {"a.zip": GOOD})
    done(cli_world, "install", "tool")
    cli_world.fake.add_url(URL, zip_bytes({"app.exe": "replaced"}))

    refused = done(cli_world, "install", "tool", "--refresh", "--ignore-saved", ok=False)

    assert refused["error"]["code"] == "checksum-changed" and program(cli_world) == "the vendor's"


@pytest.mark.process
def test_a_build_with_other_files_moves_the_old_archive_away_with_its_list(cli_world: CliWorld) -> None:
    """One list describes ``App`` and ``App.7z``, so the archive of the old files goes to ``replaced`` when the vendor has new ones."""
    cli_world.publish("tool", "1.0", hashed=False)
    done(cli_world, "install", "tool")
    assert cli_world.cli("pkg", "pack", "tool@1.0").code == 0
    folder = cli_world.user / "tool" / "1.0"
    archive, files = (folder / "src" / "App.7z").read_bytes(), (folder / "App.files").read_bytes()
    cli_world.serve("tool", "1.0", {"app.exe": "replaced"})
    forget_downloads(cli_world)

    done(cli_world, "install", "tool", "--refresh")
    from_archive = program(cli_world)
    done(cli_world, "install", "tool", "--refresh", "--ignore-saved")

    kept = next((cli_world.user / "tool" / ".gupkg" / "replaced").rglob("App.7z"))
    assert from_archive == "tool 1.0\n" and program(cli_world) == "replaced" and not (folder / "src").exists()
    assert kept.read_bytes() == archive and files in [path.read_bytes() for path in kept.parent.parent.rglob("App.files")]


# ---------------------------------------------------------------------------
# Which App.7z is accepted
# ---------------------------------------------------------------------------


@pytest.mark.process
@pytest.mark.parametrize(
    ("change", "used"),
    [
        pytest.param("nothing", "archive", id="same-recipe"),
        pytest.param("recipe", "archive", id="other-recipe-same-list"),
        pytest.param("recipe and list", "file", id="other-recipe-other-list"),
        pytest.param("no list", "file", id="no-list"),
        pytest.param("damaged", "file", id="damaged"),
        pytest.param("untrusted", "file", id="untrusted-folder"),
    ],
)
def test_an_archive_in_a_source_is_used_only_when_it_is_known_to_be_this_package(tmp_path: Path, change: str, used: str) -> None:
    """A source knows a package by its folder name alone; when its archive is refused, the vendor's file beside it is used."""
    # Arrange: the version is packed into a source, which also has the vendor's file, and the root loses its App.
    world = CliWorld(tmp_path / "machine", elevated=change == "untrusted")
    mode = "system" if change == "untrusted" else "user"
    games = source(world, tmp_path / "games")
    own = write(world.root(mode) / "tool" / "1.0", recipe('file = "a.zip"'), {"a.zip": GOOD})
    done(world, "install", "tool")
    assert world.cli("pkg", "pack", "tool@1.0", "-o", "games").code == 0
    theirs = games / "tool" / "1.0"
    shutil.move(own / "src" / "a.zip", theirs / "src" / "a.zip")
    shutil.rmtree(own / "App")

    # Arrange: what is different about the source's folder.
    if change.startswith("recipe"):
        (theirs / "pkg.toml").write_text(recipe('file = "a.zip"') + "# corrected\n", encoding="utf-8")
    if change == "recipe and list":
        (own / "App.files").unlink()
    if change == "no list":
        (theirs / "App.files").unlink()
    if change == "damaged":
        (theirs / "src" / "App.7z").write_bytes((theirs / "src" / "App.7z").read_bytes()[:-20] + b"x" * 20)
    if change == "untrusted":
        world.fake.untrusted_dirs.add(games)

    found = done(world, "install", "tool")

    log = Path(found["log"]).read_text(encoding="utf-8")
    assert program(world, mode) == "the vendor's" and found["details"]["files"]["kind"] == used and found["details"]["files"]["source"] == "games"
    assert used == "archive" or str(theirs / "src" / "App.7z") in log or str(games) in log


@pytest.mark.process
def test_verify_fix_takes_changed_files_from_the_archive_of_a_source(cli_world: CliWorld, tmp_path: Path) -> None:
    """A version without an upstream is repaired although its root has no archive; without the drive nothing changes and the drive is named."""
    cli_world.publish_shipped("tool", "1.0")
    done(cli_world, "install", "tool")
    games = source(cli_world, tmp_path / "games")
    assert cli_world.cli("pkg", "pack", "tool@1.0", "-o", "games").code == 0
    file = cli_world.user / "tool" / "1.0" / "App" / "app.exe"
    good = file.read_bytes()

    # Act: without the drive, and with it.
    file.write_bytes(b"broken")
    games.rename(tmp_path / "away")
    alone = done(cli_world, "install", "tool", "--refresh", ok=False)
    left = file.read_bytes()
    (tmp_path / "away").rename(games)
    done(cli_world, "verify", "tool", "--fix")

    assert "Not connected, so not asked: games" in alone["error"]["message"] and left == b"broken"
    assert file.read_bytes() == good and [path.read_bytes() for path in (cli_world.user / "tool" / ".gupkg" / "replaced").rglob("app.exe")] == [b"broken"]


# ---------------------------------------------------------------------------
# What cleanup relies on
# ---------------------------------------------------------------------------


def old_version(world: CliWorld, tmp_path: Path, text: str) -> tuple[Path, Path]:
    """Install 1.0 from a file in a source, go on to 2.0, and return the old ``App`` and that file."""
    file = write(source(world, tmp_path / "games") / "tool" / "1.0", text, {"a.zip": GOOD}) / "src" / "a.zip"
    done(world, "install", "tool")
    world.publish("tool", "2.0")
    done(world, "update", "tool@2.0")
    return world.user / "tool" / "1.0" / "App", file


@pytest.mark.unit
@pytest.mark.parametrize("fault", [None, "changed", "gone"], ids=["good", "changed", "gone-after-the-plan"])
def test_cleanup_deletes_an_app_only_after_reading_the_file_that_it_can_be_made_from(
    cli_world: CliWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str | None,
) -> None:
    """No vendor has the file, so a copy with another checksum, or on a drive that was pulled out meanwhile, keeps the App."""
    app, file = old_version(cli_world, tmp_path, recipe('file = "a.zip"'))
    if fault == "changed":
        file.write_bytes(b"wrong")
    if fault == "gone":
        run = lifecycle.execute_cleanup

        def _unplugged(*args: Any, **options: Any) -> Any:
            """Pull the drive out between the plan and the deletion."""
            (tmp_path / "games").rename(tmp_path / "away")
            return run(*args, **options)

        monkeypatch.setattr(lifecycle, "execute_cleanup", _unplugged)

    found = done(cli_world, "cleanup", "tool", "--keep", "0")

    assert app.exists() == (fault is not None) and bool(found["warnings"]) == (fault is not None)
    if fault is None:
        assert cli_world.cli("switch", "tool", "1.0").code == 0 and program(cli_world) == "the vendor's"


@pytest.mark.unit
@pytest.mark.parametrize("connected", [True, False], ids=["connected", "not-connected"])
def test_cleanup_says_which_source_was_not_asked_when_only_the_vendor_is_left(cli_world: CliWorld, tmp_path: Path, connected: bool) -> None:
    """An address in the recipe lets the App go, though a drive that is not plugged in may have a better copy."""
    for version in ("1.0", "2.0"):
        cli_world.publish("tool", version)
        done(cli_world, "install", f"tool@{version}")
    backup = source(cli_world, tmp_path / "backup")
    if not connected:
        backup.rename(tmp_path / "away")

    plan = cli_world.cli("cleanup", "tool", "--keep", "0", "--plan")
    said = cli_world.cli("cleanup", "tool", "--keep", "0")

    line = "this version depends on the vendor still having it" + ("" if connected else "; backup is not connected, so not asked")
    for text, start in ((plan, "from then on"), (said, "from now on")):
        found = [item.strip() for item in (text.out + text.err).splitlines() if "depends on the vendor" in item]
        assert len(found) == 1 and found[0].endswith(f"{start} {line}")
    assert not (cli_world.user / "tool" / "1.0" / "App").exists()


# ---------------------------------------------------------------------------
# Versions and updates
# ---------------------------------------------------------------------------


def installed(world: CliWorld) -> None:
    """Install 1.0 of a tool whose vendor is asked by ``update``."""
    world.publish("tool", "1.0")
    done(world, "install", "tool")
    world.tracker("tool")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("vendor", "source_kind", "vendor_said", "files"),
    [
        pytest.param("same", "vendor", "asked", "file", id="equal-versions"),
        pytest.param("no download", "store", "asked", "file", id="download-fails"),
        pytest.param("down", "store", "unreachable", "file", id="vendor-unreachable"),
        pytest.param("down, no file", "store", "unreachable", "address", id="only-an-address-in-the-source"),
    ],
)
def test_update_says_whether_the_vendor_was_asked_and_where_the_files_came_from(
    cli_world: CliWorld, tmp_path: Path, vendor: str, source_kind: str, vendor_said: str, files: str,
) -> None:
    """Of equal versions the vendor's recipe is taken with the files of the source; the source's recipe counts when the vendor cannot deliver."""
    # Arrange: a source with 2.0, saved from the vendor's address, and the vendor in one of its states.
    installed(cli_world)
    members = {"app.exe": "tool 2.0"}
    url, data = f"{BASE_URL}/tool-2.0.zip", zip_bytes(members)
    saved = {"kept.zip": data, "saved.toml": note("kept.zip", url, digest(data), "tool-2.0.zip")} if vendor != "down, no file" else {}
    write(source(cli_world, tmp_path / "games") / "tool" / "2.0", recipe(f'download_url = "{url}"', 'strip = 0', sha256=digest(data)), saved)
    cli_world.announce("tool", "2.0", members=members)
    if vendor == "no download":
        # The note is for the address of the source's recipe, and the vendor moved its file to one that does not answer.
        text = (tmp_path / "games" / "tool" / "2.0" / "pkg.toml")
        text.write_text(text.read_text(encoding="utf-8").replace(url, f"{BASE_URL}/old/tool-2.0.zip"), encoding="utf-8")
        notes = tmp_path / "games" / "tool" / "2.0" / "src" / "saved.toml"
        notes.write_text(notes.read_text(encoding="utf-8").replace(url, f"{BASE_URL}/old/tool-2.0.zip"), encoding="utf-8")
        del cli_world.fake.urls[url]
    elif vendor.startswith("down"):
        del cli_world.fake.urls[f"{BASE_URL}/tool-latest.json"]

    found = done(cli_world, "update", "tool")

    look = found["details"]["look"]
    assert found["version"] == "2.0" and program(cli_world) == "tool 2.0"
    assert (look["source"], look["vendor"], look["files"]["kind"], found["details"]["vendor"]) == (source_kind, vendor_said, files, vendor_said)
    assert ("strip = 0" in (cli_world.user / "tool" / "2.0" / "pkg.toml").read_text(encoding="utf-8")) == (source_kind == "store")
    assert bool(found["warnings"]) == (vendor != "same")


@pytest.mark.unit
def test_a_saved_file_never_decides_which_version_update_takes(cli_world: CliWorld) -> None:
    """The file of 1.0 in ``src`` stands for 1.0 only, and the vendor is asked all the same."""
    installed(cli_world)
    write(cli_world.user / "tool" / "1.0", (cli_world.user / "tool" / "1.0" / "pkg.toml").read_text(encoding="utf-8"), {"a.zip": GOOD, "saved.toml": note()})
    cli_world.announce("tool", "2.0")

    found = done(cli_world, "update", "tool")

    assert found["version"] == "2.0" and found["details"]["look"]["vendor"] == "asked"


# ---------------------------------------------------------------------------
# A version that is what its files are
# ---------------------------------------------------------------------------


def other_build(tmp_path: Path, files: dict[str, str]) -> Path:
    """Return the packed ``tool\\1.0`` of another machine, whose recipe is the same as here and whose files are *files*."""
    world = CliWorld(tmp_path / "other")
    world.publish_shipped("tool", "1.0", files=files)
    done(world, "install", "tool")
    source(world, tmp_path / "their")
    assert world.cli("pkg", "pack", "tool@1.0", "-o", "their").code == 0
    return tmp_path / "their" / "tool" / "1.0"


def spoil(archive: Path) -> None:
    """Change the end of an archive, so that 7-Zip cannot read it."""
    archive.write_bytes(archive.read_bytes()[:-20] + b"x" * 20)


@pytest.mark.process
@pytest.mark.parametrize("way", ["fix", "refresh", "named-folder", "missing-app"], ids=["fix", "refresh", "named-folder", "missing-app"])
def test_without_an_upstream_only_an_archive_with_the_same_list_replaces_the_files(cli_world: CliWorld, tmp_path: Path, way: str) -> None:
    """Recipes without an upstream are often alike, and the files here may be the only ones there are."""
    # Arrange: the same recipe with other files, in a source or in a folder that is named by its path.
    app = cli_world.publish_shipped("tool", "1.0", files={"app.exe": "mine", "only-copy.dat": "mine", "settings.ini": "x"}) / "App"
    done(cli_world, "install", "tool")
    folder = (tmp_path / "usb" if way == "named-folder" else source(cli_world, tmp_path / "games")) / "tool" / "1.0"
    shutil.copytree(other_build(tmp_path, {"app.exe": "theirs"}), folder)
    (app / "settings.ini").write_text("edited", encoding="utf-8")
    if way == "missing-app":
        shutil.rmtree(app)
    before = snapshot(app.parent)

    words = {"fix": ("verify", "tool", "--fix"), "named-folder": ("install", str(folder), "--refresh"), "missing-app": ("install", "tool")}
    found = done(cli_world, *words.get(way, ("install", "tool", "--refresh")), ok=False)

    assert snapshot(app.parent) == before and not (cli_world.user / "tool" / ".gupkg" / "replaced").exists()
    if way == "fix":
        assert not any(item["fixable"] for item in found["details"]["problems"])
    else:
        assert str(folder / "src" / "App.7z") in found["error"]["message"]


@pytest.mark.unit
def test_a_rebuild_keeps_the_old_files_that_the_new_build_does_not_have(cli_world: CliWorld) -> None:
    """The list names files that were installed, which does not mean that anybody still has them."""
    cli_world.publish("tool", "1.0", members={"app.exe": "old", "gone.dat": "old", "same.txt": "same"}, hashed=False)
    done(cli_world, "install", "tool")
    cli_world.serve("tool", "1.0", {"app.exe": "new", "same.txt": "same"})
    forget_downloads(cli_world)

    done(cli_world, "install", "tool", "--refresh")

    kept = {path.name: path.read_text(encoding="utf-8") for path in (cli_world.user / "tool" / ".gupkg" / "replaced").rglob("*") if path.is_file()}
    assert program(cli_world) == "new" and kept == {"app.exe": "old", "gone.dat": "old"}


@pytest.mark.process
def test_an_archive_without_a_list_is_taken_only_from_the_root(cli_world: CliWorld, tmp_path: Path) -> None:
    """In a folder that is named by its path, nothing says what such an archive should hold."""
    folder = other_build(tmp_path, {"app.exe": "theirs"})
    (folder / "App.files").unlink()

    refused = done(cli_world, "install", str(folder), ok=False)
    shutil.copytree(folder, cli_world.user / "tool" / "1.0")
    done(cli_world, "install", "tool")

    assert str(folder / "src" / "App.7z") in refused["error"]["message"] and program(cli_world) == "theirs"


@pytest.mark.process
@pytest.mark.parametrize("words", [("install", "tool", "--refresh"), ("verify", "tool", "--fix")], ids=["refresh", "fix"])
def test_a_damaged_archive_of_a_protected_app_does_not_lead_to_the_vendor(cli_world: CliWorld, words: tuple[str, ...]) -> None:
    """``shipped = true`` beside an address says that the vendor has other files than these, which no vendor brings back."""
    cli_world.fake.add_url(URL, GOOD)
    folder = cli_world.publish_shipped("tool", "1.0", files={"app.exe": "mine", "data.txt": "mine"})
    done(cli_world, "install", "tool")
    assert cli_world.cli("pkg", "pack", "tool@1.0").code == 0
    protect(folder)
    spoil(folder / "src" / "App.7z")
    (folder / "App" / "data.txt").write_text("changed", encoding="utf-8")
    before = snapshot(folder)

    result = cli_world.cli(*words, "--json")

    assert snapshot(folder) == before and str(folder / "src" / "App.7z") in result.out.replace("\\\\", "\\")


@pytest.mark.process
@pytest.mark.parametrize("same", [True, False], ids=["same-list", "other-list"])
def test_verify_offers_to_repair_a_protected_app_only_from_an_archive_that_the_repair_takes(cli_world: CliWorld, tmp_path: Path, same: bool) -> None:
    """What ``verify`` calls fixable is what ``verify --fix`` repairs."""
    cli_world.fake.add_url(URL, GOOD)
    folder = cli_world.publish_shipped("tool", "1.0", files={"app.exe": "mine"})
    done(cli_world, "install", "tool")
    games = source(cli_world, tmp_path / "games")
    assert cli_world.cli("pkg", "pack", "tool@1.0", "-o", "games").code == 0
    if not same:
        shutil.rmtree(games / "tool" / "1.0")
        shutil.copytree(other_build(tmp_path, {"app.exe": "theirs"}), games / "tool" / "1.0")
    protect(folder, games / "tool" / "1.0")
    (folder / "App" / "app.exe").write_text("changed", encoding="utf-8")

    checked = done(cli_world, "verify", "tool", ok=False)
    done(cli_world, "verify", "tool", "--fix", ok=same)

    assert [item["fixable"] for item in checked["details"]["problems"] if item["kind"] == "app-modified"] == [same]
    assert program(cli_world) == ("mine" if same else "changed")


# ---------------------------------------------------------------------------
# A version in a source that cannot be made
# ---------------------------------------------------------------------------


def unusable(store: Path, version: str, kind: str) -> Path:
    """Write a version into a source that looks usable and is not: a dead address, a wrong file or a damaged archive."""
    if kind == "dead-address":
        return write(store / "tool" / version, recipe(f'download_url = "{BASE_URL}/dead.zip"'))
    if kind == "wrong-file":
        return write(store / "tool" / version, recipe('file = "a.zip"'), {"a.zip": b"wrong"})
    folder = write(store / "tool" / version, "format = 2\n", {"App.7z": b"damaged"})
    (folder / "App.files").write_text("format = 1\n", encoding="utf-8")
    return folder


KINDS = ("dead-address", "wrong-file", "damaged-archive")
WAYS = ("install", "registry", "update", "vendor-down", "named")


@pytest.mark.process
@pytest.mark.parametrize("kind", KINDS, ids=KINDS)
@pytest.mark.parametrize("way", WAYS, ids=WAYS)
def test_a_version_of_a_source_that_cannot_be_made_gives_way_to_the_next(cli_world: CliWorld, tmp_path: Path, kind: str, way: str) -> None:
    """One bad folder on a drive must not keep a package from being installed or updated, and nothing of it stays in the root."""
    # Arrange: a newer version that cannot be made, and the one that is next, in another place each time.
    if way in ("update", "vendor-down"):
        installed(cli_world)
    bad = unusable(source(cli_world, tmp_path / "games"), "2.0" if way == "named" else "3.0", kind)
    if way == "registry":
        cli_world.registry({"tool": {"versions": {"2.0": cli_world.publish("tool", "2.0", root=cli_world.base / "published")}}})
    elif way == "update":
        cli_world.announce("tool", "2.0")
    else:
        write(source(cli_world, tmp_path / "backup") / "tool" / "2.0", recipe('file = "a.zip"'), {"a.zip": GOOD})

    found = done(cli_world, "update" if way in ("update", "vendor-down") else "install", "tool@2.0" if way == "named" else "tool")

    assert found["version"] == "2.0" and program(cli_world) == ("tool 2.0\n" if way in ("registry", "update") else "the vendor's")
    assert not (cli_world.user / "tool" / "3.0").exists()

    # Of one version with one recipe, only a file is passed over and not the version; that is in the log.
    said = Path(found["log"]).read_text(encoding="utf-8") if (way, kind) == ("named", "wrong-file") else str(found["warnings"]).replace("\\\\", "\\")
    assert str(bad) in said


@pytest.mark.process
@pytest.mark.parametrize("kind", KINDS, ids=KINDS)
def test_without_another_version_the_first_reason_is_the_answer(cli_world: CliWorld, tmp_path: Path, kind: str) -> None:
    """Of two bad versions the newer one is the failure of an installation; for an update the active version is the next best."""
    store = source(cli_world, tmp_path / "games")
    bad = unusable(store, "3.0", kind)
    unusable(store, "2.0", "dead-address" if kind != "dead-address" else "wrong-file")

    first = done(cli_world, "install", "tool", ok=False)["error"]["message"]
    absent = [item.name for item in (cli_world.user / "tool").iterdir()] == [".gupkg"]
    installed(cli_world)
    cli_world.announce("tool", "1.0")
    cli_world.publish_shipped("other", "1.0")
    done(cli_world, "install", "other")
    stays = [cli_world.cli("update", *names, "--json") for names in (("tool",), ("tool", "other", "--yes"))]

    assert absent and not any((cli_world.user / "tool" / version).exists() for version in ("2.0", "3.0"))
    assert (f"{BASE_URL}/dead.zip" if kind == "dead-address" else str(bad)) in first
    for result in stays:
        found = result.document()["results"][0]
        assert result.code == 0 and (found["status"], found["version"]) == ("up-to-date", "1.0") and any(f"source games: {bad} is left out: " in text for text in found["warnings"])


@pytest.mark.unit
def test_an_update_that_the_vendor_offers_and_does_not_deliver_is_an_error_beside_a_bad_source(cli_world: CliWorld, tmp_path: Path) -> None:
    """The active version is the next best only when nobody else has something newer."""
    installed(cli_world)
    cli_world.announce("tool", "2.0")
    del cli_world.fake.urls[f"{BASE_URL}/tool-2.0.zip"]
    unusable(source(cli_world, tmp_path / "games"), "3.0", "wrong-file")

    failed = done(cli_world, "update", "tool", ok=False)

    assert failed["status"] == "failed" and not (cli_world.user / "tool" / "3.0").exists()


@pytest.mark.unit
def test_equal_versions_that_cannot_be_downloaded_leave_nothing_behind(cli_world: CliWorld, tmp_path: Path) -> None:
    """Neither the vendor's recipe nor that of the source stays, or the next run would judge the vendor by it."""
    installed(cli_world)
    cli_world.announce("tool", "2.0")
    del cli_world.fake.urls[f"{BASE_URL}/tool-2.0.zip"]
    unusable(source(cli_world, tmp_path / "games"), "2.0", "dead-address")

    for _ in range(2):
        failed = done(cli_world, "update", "tool", ok=False)
        assert f"{BASE_URL}/tool-2.0.zip" in failed["error"]["message"] and not (cli_world.user / "tool" / "2.0").exists()


@pytest.mark.unit
def test_a_definition_that_was_in_the_root_stays_when_its_files_cannot_be_had(cli_world: CliWorld, tmp_path: Path) -> None:
    """Somebody put it there, and the same version in a source is no reason to delete it."""
    text = recipe(f'download_url = "{BASE_URL}/dead.zip"')
    folder = write(cli_world.user / "tool" / "2.0", text)
    unusable(source(cli_world, tmp_path / "games"), "2.0", "wrong-file")

    for words in (("install", "tool"), ("install", "tool@2.0")):
        done(cli_world, *words, ok=False)
        assert (folder / "pkg.toml").read_text(encoding="utf-8") == text


@pytest.mark.unit
@pytest.mark.parametrize("words", [("install", "tool"), ("install", "tool@3.0"), ("update", "tool")], ids=["install", "named", "update"])
def test_a_damaged_archive_is_read_once_in_a_run(cli_world: CliWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, words: tuple[str, str]) -> None:
    """Every source is asked for the same version, and an archive of many gigabytes on a slow drive is as damaged the second time."""
    # Arrange: two versions in each of three sources, with the same recipes; no archive can be unpacked.
    if words[0] == "update":
        installed(cli_world)
        cli_world.announce("tool", "1.0")
    stores = [source(cli_world, tmp_path / name) for name in ("first", "second", "third")]
    folders = [unusable(store, version, "damaged-archive") for store in stores for version in ("2.0", "3.0")]
    for folder in folders:
        (folder / "App.files").write_bytes(b"gupkg-files 1\n")
    read: list[Path] = []

    def _unpack(system: Any, archive: Path, *args: Any, **options: Any) -> None:
        """Note the archive and fail as 7-Zip does."""
        read.append(archive)
        raise UnpackError("it is no archive")

    monkeypatch.setattr(packed, "unpack_artifact", _unpack)

    done(cli_world, *words, ok=words[0] == "update")

    wanted = [folder / "src" / "App.7z" for folder in folders if words[1] == "tool" or folder.name == "3.0"]
    assert sorted(read) == sorted(wanted)


@pytest.mark.unit
@pytest.mark.parametrize("files", [{"note.txt": "mine"}, {"src/mine.txt": "mine", "note.txt": "mine"}], ids=["a-note", "src-and-a-note"])
def test_a_folder_in_the_way_of_a_new_version_is_named_and_left_alone(cli_world: CliWorld, tmp_path: Path, files: dict[str, str]) -> None:
    """Without a recipe it is no version: an App in it would be one that no later run can use, and what the user put there stays."""
    # Arrange: a source and the vendor have 2.0, whose folder is in the root already.
    installed(cli_world)
    cli_world.announce("tool", "1.0")
    offered = write(source(cli_world, tmp_path / "games") / "tool" / "2.0", recipe('file = "a.zip"'), {"a.zip": GOOD})
    folder = cli_world.user / "tool" / "2.0"
    folder.mkdir()
    for name, text in files.items():
        (folder / name).parent.mkdir(exist_ok=True)
        (folder / name).write_text(text, encoding="utf-8")
    before = snapshot(folder)

    # Act: with the version in the source, and with one that only the vendor has.
    failed = [done(cli_world, *words, ok=False) for words in (("update", "tool"), ("install", "tool@2.0"), ("switch", "tool", "2.0"))]
    shutil.rmtree(offered)
    cli_world.announce("tool", "2.0")
    failed.append(done(cli_world, "update", "tool", ok=False))

    assert all(f"{folder} is in the way: it has no pkg.toml" in item["error"]["message"] for item in failed), failed
    assert folder.is_dir() and snapshot(folder) == before and program(cli_world) == "tool 1.0\n"


@pytest.mark.unit
@pytest.mark.parametrize("words", [("update", "tool"), ("install", "tool@2.0"), ("switch", "tool", "2.0")], ids=["update", "named", "switch"])
@pytest.mark.parametrize("files", [{}, {"a.zip": GOOD, "mine.txt": b"mine"}], ids=["empty", "only-src"])
def test_a_folder_with_no_more_than_a_src_gets_the_recipe_of_the_source(
    cli_world: CliWorld, tmp_path: Path, files: dict[str, bytes], words: tuple[str, ...],
) -> None:
    """The user puts a file into ``src`` before the version is there; it is used, and it stays when the version cannot be made."""
    installed(cli_world)
    cli_world.announce("tool", "1.0")
    offered = write(source(cli_world, tmp_path / "games") / "tool" / "2.0", recipe('file = "a.zip"', 'require = ["app.exe"]'), {} if files else {"a.zip": GOOD})
    folder = cli_world.user / "tool" / "2.0"
    folder.mkdir()
    for name, data in files.items():
        (folder / "src").mkdir(exist_ok=True)
        (folder / "src" / name).write_bytes(data)
    good = (offered / "pkg.toml").read_text(encoding="utf-8")

    # A recipe that fails takes back what it wrote, and nothing else.
    (offered / "pkg.toml").write_text(good.replace("app.exe", "nowhere.exe"), encoding="utf-8")
    cli_world.cli(*words)
    after = snapshot(folder) if folder.exists() else {}
    (offered / "pkg.toml").write_text(good, encoding="utf-8")
    plan = cli_world.cli(*words, "--plan")
    done(cli_world, *words)

    assert after == {f"src/{name}": data for name, data in files.items()} and plan.code == 0
    assert program(cli_world) == "the vendor's" and {name: data for name, data in snapshot(folder).items() if name.startswith("src/")} == after


@pytest.mark.unit
def test_a_src_without_a_recipe_anywhere_is_named(cli_world: CliWorld) -> None:
    """Nobody has the version, so the message says what the folder lacks."""
    installed(cli_world)
    cli_world.announce("tool", "1.0")
    write(cli_world.user / "tool" / "2.0", "", {"a.zip": GOOD})
    (cli_world.user / "tool" / "2.0" / "pkg.toml").unlink()

    for words in (("install", "tool@2.0"), ("switch", "tool", "2.0")):
        message = done(cli_world, *words, ok=False)["error"]["message"]
        assert f"{cli_world.user / 'tool' / '2.0'} has no pkg.toml" in message, message


@pytest.mark.unit
def test_update_goes_past_a_folder_in_the_way_to_the_next_version(cli_world: CliWorld, tmp_path: Path) -> None:
    """The obstacle is named as a warning by the look, the plan and the run, and the lower version is taken."""
    installed(cli_world)
    cli_world.announce("tool", "1.0")
    games = source(cli_world, tmp_path / "games")
    for version in ("2.0", "3.0"):
        write(games / "tool" / version, recipe('file = "a.zip"'), {"a.zip": GOOD})
    folder = cli_world.user / "tool" / "3.0"
    folder.mkdir()
    (folder / "note.txt").write_text("mine", encoding="utf-8")
    named = f"{folder} is in the way"

    looked = done(cli_world, "update", "tool", "--check-only")
    plan = cli_world.cli("update", "tool", "--plan").out
    found = done(cli_world, "update", "tool")

    assert looked["version"] == "2.0" and found["version"] == "2.0" and [item.name for item in folder.iterdir()] == ["note.txt"]
    assert all(any(named in text for text in item["warnings"]) for item in (looked, found)) and named in plan


@pytest.mark.unit
@pytest.mark.parametrize("version", ["1.0", "2.0"], ids=["active", "newer"])
def test_update_names_a_version_whose_recipe_cannot_be_read(cli_world: CliWorld, version: str) -> None:
    """"Up to date" alone would hide that the version is passed over; the exit status stays."""
    installed(cli_world)
    cli_world.announce("tool", "1.0")
    folder = cli_world.user / "tool" / version
    folder.mkdir(exist_ok=True)
    (folder / "pkg.toml").write_text("format = [", encoding="utf-8")

    found = cli_world.cli("update", "tool", "--json")

    entry = found.document()["results"][0]
    assert found.code == 0 and entry["status"] == "up-to-date" and any(str(folder / "pkg.toml") in text for text in entry["warnings"])


# ---------------------------------------------------------------------------
# What is refused, and what the message says
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_a_saved_file_that_only_a_note_vouches_for_and_that_is_no_archive_is_passed_over(cli_world: CliWorld) -> None:
    """The checksum of the note says that the file did not change, so a broken download that was saved is broken still."""
    cli_world.fake.add_url(URL, GOOD)
    junk = b"PK\x03\x04 a download that broke off"
    folder = write(cli_world.user / "tool" / "1.0", recipe(f'download_url = "{URL}"', sha256=None), {"a.zip": junk, "saved.toml": note(sha256=digest(junk))})

    found = done(cli_world, "install", "tool")

    assert program(cli_world) == "the vendor's" and f"{folder / 'src' / 'a.zip'} cannot be used" in Path(found["log"]).read_text(encoding="utf-8")


@pytest.mark.process
def test_the_error_names_every_archive_that_was_refused(cli_world: CliWorld, tmp_path: Path) -> None:
    """The message of 7-Zip alone does not say which of two files it is about."""
    folder = cli_world.publish_shipped("tool", "1.0")
    done(cli_world, "install", "tool")
    games = source(cli_world, tmp_path / "games")
    assert cli_world.cli("pkg", "pack", "tool@1.0", "-o", "games").code == 0 and cli_world.cli("pkg", "pack", "tool@1.0").code == 0
    archives = [folder / "src" / "App.7z", games / "tool" / "1.0" / "src" / "App.7z"]
    for archive in archives:
        spoil(archive)
    shutil.rmtree(folder / "App")

    message = done(cli_world, "install", "tool", ok=False)["error"]["message"]

    assert all(f"{archive} cannot be used" in message for archive in archives)


def seven_zip_fails(world: CliWorld, monkeypatch: pytest.MonkeyPatch, number: int) -> None:
    """Let 7-Zip fail to write with an error of Windows, as the bundled one prints it: the last line has no reason in it."""
    run = world.fake.run

    def _run(argv: list[str], *args: Any, **options: Any) -> ProcessResult:
        """Fail while an archive is unpacked; listing it works."""
        if argv[1] != "x":
            return run(argv, *args, **options)
        where = next(part[2:] for part in argv if part.startswith("-o"))
        text = f"ERROR: Cannot open output file : {ctypes.FormatError(5)} : {where}\\app.exe" if number == 5 else f"System ERROR:\n{ctypes.FormatError(number)}"
        return ProcessResult(2, f"{text}\n\nSub items Errors: 1\n")

    monkeypatch.setattr(world.fake, "run", _run)


@pytest.mark.process
@pytest.mark.parametrize("number", [112, 39, 5], ids=["disk-full", "handle-disk-full", "access-denied"])
def test_an_archive_that_cannot_be_written_here_leads_neither_to_the_vendor_nor_to_another_version(
    cli_world: CliWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, number: int,
) -> None:
    """The copy is good, so every other one would fail too, or the user would get a version that is not the newest."""
    # Arrange: 1.0 with its archive and the vendor behind it; 3.0 packed in a source, and 2.0 at the vendor.
    installed(cli_world)
    cli_world.announce("tool", "2.0")
    assert cli_world.cli("pkg", "pack", "tool@1.0").code == 0
    packed_version = other_build(tmp_path, {"app.exe": "three"})
    shutil.copytree(packed_version, source(cli_world, tmp_path / "games") / "tool" / "3.0")
    before = snapshot(cli_world.user / "tool" / "1.0")
    seven_zip_fails(cli_world, monkeypatch, number)

    failed = [done(cli_world, *words, ok=False) for words in (("install", "tool", "--refresh"), ("update", "tool"))]

    said = "GiB free" if number != 5 else "gupkg cannot write to"
    assert all(item["error"]["code"] == "cannot-write" and said in item["error"]["message"] for item in failed)
    assert all((tmp_path.drive if number != 5 else str(cli_world.user / "tool")) in item["error"]["message"] for item in failed)
    assert snapshot(cli_world.user / "tool" / "1.0") == before
    assert not any((cli_world.user / "tool" / version).exists() for version in ("2.0", "3.0"))


@pytest.mark.unit
@pytest.mark.parametrize("step", ["download", "unpack", "copy"], ids=["download", "unpack", "copy"])
def test_a_full_disk_does_not_lead_to_a_lower_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    """Neither while a file is downloaded, nor unpacked, nor copied for an administrator."""
    # Arrange: two versions in a source; the newer one has only an address, or its file in src.
    world = CliWorld(tmp_path / "machine", elevated=True)
    world.fake.add_url(URL, GOOD)
    games = source(world, tmp_path / "games")
    write(games / "tool" / "1.0", recipe('file = "a.zip"'), {"a.zip": GOOD})
    write(games / "tool" / "2.0", recipe(f'download_url = "{URL}"' if step == "download" else 'file = "a.zip"'), {} if step == "download" else {"a.zip": GOOD})
    calls: list[str] = []

    def _fail(*args: Any, **options: Any) -> None:
        """Fail as Python does on a full disk."""
        calls.append(step)
        raise OSError(28, "No space left on device")

    if step == "copy":
        monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(total=10, used=9, free=1))
    else:
        monkeypatch.setattr(*{"download": (world.fake, "http_download"), "unpack": (extract, "_extract_zip")}[step], _fail)

    found = done(world, "install", "tool", ok=False)

    assert found["error"]["code"] == "cannot-write" and "GiB free" in found["error"]["message"] and len(calls) == (step != "copy")
    assert not any((world.system_root / "tool" / version).exists() for version in ("1.0", "2.0"))


@pytest.mark.process
def test_an_archive_that_does_not_fit_on_the_disk_changes_nothing(cli_world: CliWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """The message says that there is too little space and for which file, and the App that is there stays."""
    folder = cli_world.publish_shipped("tool", "1.0")
    done(cli_world, "install", "tool")
    assert cli_world.cli("pkg", "pack", "tool@1.0").code == 0
    before = snapshot(folder)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(total=10, used=9, free=1))

    message = done(cli_world, "install", "tool", "--refresh", ok=False)["error"]["message"]

    assert "GiB free" in message and str(folder / "src" / "App.7z") in message and snapshot(folder) == before


@pytest.mark.process
def test_a_forbidden_installer_in_a_src_gives_way_to_a_finished_app(cli_world: CliWorld, tmp_path: Path) -> None:
    """The setting forbids to run it, and the archive in the next place needs no installer."""
    # Arrange: the root has the installer only, and a source the finished program.
    cli_world.publish_shipped("tool", "1.0", files={"app.exe": "finished"})
    done(cli_world, "install", "tool")
    folder, games = cli_world.user / "tool" / "1.0", source(cli_world, tmp_path / "games")
    assert cli_world.cli("pkg", "pack", "tool@1.0", "-o", "games").code == 0
    text = recipe('file = "setup.exe"') + '[source.installer]\nrun = ["/S", "/D=$Stage"]\n'
    write(folder, text, {"setup.exe": GOOD})
    (games / "tool" / "1.0" / "pkg.toml").write_text(text, encoding="utf-8")
    shutil.rmtree(folder / "App")
    settings = cli_world.user / ".gupkg" / "settings.toml"
    settings.write_text(settings.read_text(encoding="utf-8") + "\n[hooks]\nallow_vendor_installers = false\n", encoding="utf-8")

    # Act: with the archive, and without it.
    done(cli_world, "install", "tool")
    made = program(cli_world)
    shutil.rmtree(folder / "App")
    shutil.rmtree(games / "tool")
    refused = done(cli_world, "install", "tool", ok=False)["error"]["message"]

    assert made == "finished" and str(folder / "src" / "setup.exe") in refused and "allow_vendor_installers" in refused


@pytest.mark.process
@pytest.mark.parametrize("trusted", [True, False], ids=["trusted", "others-can-write"])
def test_an_administrator_install_from_a_folder_leaves_no_archive_in_the_root(tmp_path: Path, trusted: bool) -> None:
    """The archive is unpacked from where it is; ``src`` is never brought along."""
    folder = tmp_path / "usb" / "tool" / "1.0"
    shutil.copytree(other_build(tmp_path, {"app.exe": "theirs"}), folder)
    before = snapshot(folder)
    world = CliWorld(tmp_path / "machine", elevated=True)
    if not trusted:
        world.fake.untrusted_dirs.add(tmp_path / "usb")

    done(world, "install", str(folder))

    assert program(world, "system") == "theirs" and not (world.system_root / "tool" / "1.0" / "src").exists()
    assert not list(world.system_root.rglob("App.7z")) and snapshot(folder) == before


@pytest.mark.process
def test_an_administrator_install_reads_no_archive_through_a_link_that_appears_late(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A link could lead to files that only administrators may read, and the program in the root can be read by everybody."""
    # Arrange: the folder is exchanged for a junction after it was checked, just before the archive is held.
    folder, private = tmp_path / "usb" / "tool" / "1.0", tmp_path / "private"
    shutil.copytree(other_build(tmp_path, {"app.exe": "secret"}), folder)
    world = CliWorld(tmp_path / "machine", elevated=True)
    hold = packed.holding

    def _swap(*args: Any, **options: Any) -> Any:
        """Exchange the folder, then hold the archive."""
        (folder / "src").rename(private)
        world.fake.create_junction(folder / "src", private)
        return hold(*args, **options)

    monkeypatch.setattr(packed, "holding", _swap)

    message = done(world, "install", str(folder), ok=False)["error"]["message"]

    assert "is a link or junction" in message and not (world.system_root / "tool" / "1.0").exists()


@pytest.mark.process
@pytest.mark.parametrize("late", [False, True], ids=["before-it-is-held", "after-it-is-held"])
def test_an_administrator_install_unpacks_the_archive_that_it_judged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late: bool) -> None:
    """Its list alone vouches for an archive of a source: one behind a redirected junction is refused, or the archive that is held is used."""
    world, good, bad, drive = CliWorld(tmp_path / "machine", elevated=True), tmp_path / "good", tmp_path / "bad", tmp_path / "drive"
    for folder, text in ((good, "the vendor's"), (bad, "from somebody else")):
        shutil.copytree(other_build(folder / "made", {"app.exe": text}), folder / "tool" / "1.0")
    world.fake.create_junction(drive, good)
    source(world, drive)
    world.fake.untrusted_dirs.add(bad)
    hold, read = packed.holding, packed.read_log

    def _redirect() -> None:
        """Point the junction at the folder that everybody can change."""
        drive.rmdir()
        world.fake.create_junction(drive, bad)

    if late:
        monkeypatch.setattr(packed, "read_log", lambda folder: (_redirect(), read(folder))[1])
    else:
        monkeypatch.setattr(packed, "holding", lambda *args, **options: (_redirect(), hold(*args, **options))[1])

    found = done(world, "install", "tool", ok=late)

    if late:
        assert program(world, "system") == "the vendor's"
    else:
        assert "the source" in found["error"]["message"] and not (world.system_root / "tool" / "1.0" / "App").exists()


@pytest.mark.unit
def test_refresh_definition_says_that_the_recipe_has_the_new_form(cli_world: CliWorld, tmp_path: Path) -> None:
    """gupkg 1.1.29 cannot read ``file``, so the user learns that it was written and where the old recipe is."""
    old = recipe('download_url = "$Src/a.zip"')
    folder = write(source(cli_world, tmp_path / "games") / "tool" / "1.0", old, {"a.zip": GOOD})
    done(cli_world, "install", "tool")
    (folder / "pkg.toml").write_text(old + '[[shim]]\nname = "other"\ntarget = "app.exe"\n', encoding="utf-8")

    said = cli_world.cli("install", "tool", "--refresh-definition")

    assert said.code == 0 and "which gupkg 1.1.29 and older cannot read" in said.out + said.err
    assert 'file = "a.zip"' in (cli_world.user / "tool" / "1.0" / "pkg.toml").read_text(encoding="utf-8")
