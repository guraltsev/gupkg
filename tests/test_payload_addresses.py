"""Cover versions that are built from a file on a drive: ``file``, its older form ``$Src/...``, and ``"source:NAME/..."`` (issues 043, 044).

Behaviour covered: which addresses are accepted, and that each refusal says what to write; an installer in ``src`` runs from where it is,
beside its data files, and ``src`` never reaches the root; an elevated run works on a temporary copy that is gone afterwards; a source
that lacks a data file is passed over; a file in a named source is found under the name only; a missing drive is named; a wrong file is
refused; a failed installation leaves nothing, so that a corrected definition installs; an unlisted data file is named.

Real: the command line, the engine, the settings and the folders. Mocked: ``FakeSystem``; the installer is a process double.
Out of scope: a real installer, and archives of the vendor (``test_cli_stores.py`` covers the same unpacking).
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import pytest

from gupkg.engine import appbuild
from gupkg.model.manifest import ManifestError, ManifestKind, manifest_to_toml, parse_manifest
from gupkg.system.port import ProcessResult
from tests.support.cli import CliWorld

pytestmark = pytest.mark.unit

# What the pretend installer and its data file hold.
SETUP, DATA = b"MZ pretend installer", b"data of the game"


def digest(data: bytes) -> str:
    """Return the SHA-256 of *data*."""
    return hashlib.sha256(data).hexdigest()


def recipe(address: str, *, data: bytes | None = DATA, setup: bytes = SETUP) -> str:
    """Return a definition that runs the installer at *address*, with one data file unless *data* is ``None``."""
    files = f'files = {{ "setup-1.bin" = "{digest(data)}" }}\n' if data is not None else ""
    return (
        f'format = 2\n[source]\ndownload_url = "{address}"\nsha256 = "{digest(setup)}"\n'
        f'[source.installer]\nrun = ["/DIR=$Stage"]\n{files}'
    )


def package(folder: Path, text: str, *, data: bool = True) -> Path:
    """Write a version folder with its installer in ``src`` and return it."""
    (folder / "src").mkdir(parents=True)
    (folder / "pkg.toml").write_text(text, encoding="utf-8")
    (folder / "src" / "setup.exe").write_bytes(SETUP)
    if data:
        (folder / "src" / "setup-1.bin").write_bytes(DATA)
    return folder


def pretend_installer(world: CliWorld, returncode: int = 0) -> list[tuple[Path, bool]]:
    """Let ``setup.exe`` install one file; return the list of its calls: the program, and whether the data file was beside it."""
    calls: list[tuple[Path, bool]] = []

    def _run(call) -> ProcessResult:
        """Install a program whose text is that of the data file."""
        program = Path(call.argv[0])
        beside = program.parent / "setup-1.bin"
        calls.append((program, beside.is_file()))
        stage = Path(next(part for part in call.argv if part.startswith("/DIR="))[len("/DIR="):])
        (stage / "game.exe").write_text("game", encoding="utf-8")
        return ProcessResult(returncode, "")

    world.fake.processes["setup.exe"] = _run
    return calls


def run(world: CliWorld, *words: str, code: int = 0) -> str:
    """Run a command that must end with *code* and return everything it printed."""
    result = world.cli(*words)
    assert result.code == code, result.out + result.err
    return result.out + result.err


@pytest.mark.parametrize(
    ("address", "file", "payload"),
    [
        pytest.param("$Src/setup.exe", "setup.exe", None, id="src"),
        pytest.param("$Src\\\\disk 1\\\\setup.exe", "disk 1/setup.exe", None, id="src-backslash"),
        pytest.param("$Src/100% [gog] #1 $x.exe", "100% [gog] #1 $x.exe", None, id="literal-path"),
        pytest.param("source:games/Old World/setup.exe", None, ("games", "Old World/setup.exe"), id="source"),
    ],
)
def test_an_address_of_a_file_on_a_drive_is_read_literally(address: str, file: str | None, payload: tuple[str, str] | None) -> None:
    """Only the start of the address has a meaning; the rest is the path on the disk, and ``$Src/`` is the same as ``file``."""
    source = parse_manifest(recipe(address)).source
    assert (source.file, source.payload) == (file, payload)
    if file is not None:
        assert source == parse_manifest(recipe(address).replace("download_url", "file").replace("$Src/", "").replace("$Src\\\\", "").replace("\\\\", "/")).source


@pytest.mark.parametrize(
    ("lines", "message"),
    [
        pytest.param('file = "a.zip"', "needs a sha256", id="no-hash"),
        pytest.param(f'file = "a.zip"\nsha256 = "{"a" * 64}"\nscript = "pkg.local/populate.py"', "file: does not go with script", id="script"),
        pytest.param(f'file = "a.zip"\nsha256 = "{"a" * 64}"\nkind = "git"\ndownload_url = "https://x.test/a.git"\n[source.git]\nref = "main"', "the address of a repository, not a file", id="git"),
        pytest.param(f'file = "a.exe"\nsha256 = "{"a" * 64}"\ndownload_url = "https://x.test/a.exe"\n[source.installer]\nextract = true\nfiles = {{ "a.bin" = "{"a" * 64}" }}',
                     "an address offers one file only", id="data-files-beside-address"),
        pytest.param(f'file = "a.zip"\nsha256 = "{"a" * 64}"\ndownload_url = "store:Game/a.zip"', "file", id="beside-store"),
        pytest.param(f'file = "a.zip"\nsha256 = "{"a" * 64}"\ndownload_url = "$Src/b.zip"', "file", id="beside-src"),
        *(pytest.param(f'file = "{name}"\nsha256 = "{"a" * 64}"', "file", id=name) for name in ("APP.7Z", "app.certificate", "Saved.TOML", "../a.zip", "C:/a.zip", "a\\\\b.zip")),
        *(pytest.param(f'file = "{name}"\nsha256 = "{"a" * 64}"', "device", id=name) for name in ("CON", "nul.exe", "disk/COM1.zip")),
    ],
)
def test_file_is_refused_where_it_cannot_mean_one_file_in_src(lines: str, message: str) -> None:
    """A recipe that could name a file of gupkg, two files, or a file elsewhere is invalid, and the message names the key."""
    with pytest.raises(ManifestError) as caught:
        parse_manifest(f"format = 2\n[source]\n{lines}\n")

    assert any(problem.startswith("source") and message in problem for problem in caught.value.problems), caught.value.problems


def test_file_may_stand_beside_an_address_and_never_in_a_recipe_for_updates() -> None:
    """The saved file is used first and the address after it; the next version has another file, so a tracker cannot name one."""
    text = f'format = 2\n[source]\ndownload_url = "https://x.test/a.zip"\nfile = "a.zip"\nsha256 = "{"a" * 64}"\n'
    source = parse_manifest(text).source

    assert (source.file, source.download_url, source.on_drive) == ("a.zip", "https://x.test/a.zip", False)
    with pytest.raises(ManifestError, match="a tracker cannot name a file of one version"):
        parse_manifest('format = 2\n[source]\nfile = "a.zip"\n[track]\nprovider = "github"\nrepo = "a/b"\n', ManifestKind.TRACKER)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        pytest.param(recipe("${SRC}/setup.exe"), "write file = ", id="braces"),
        pytest.param(recipe("src/setup.exe"), "write file = ", id="relative"),
        pytest.param(recipe("src:setup.exe"), "write file = ", id="scheme"),
        pytest.param(recipe("$Src/"), "names no file", id="no-file"),
        pytest.param(recipe("source:setup.exe"), "source:setup.exe names no file", id="no-source-name"),
        pytest.param(recipe("$Src/../setup.exe"), "plain path", id="outside"),
        pytest.param(recipe("$Src/App.7z"), "by itself", id="own-archive"),
        pytest.param('format = 2\n[source]\ndownload_url = "$Src/tool.zip"\n', "needs a sha256", id="no-hash"),
        pytest.param(recipe("https://x.test/setup.exe"), "needs file, which names an installer in src", id="files-of-a-download"),
    ],
)
def test_a_wrong_address_is_refused_with_what_to_write(text: str, message: str) -> None:
    """The mistakes that are likely each get their own answer."""
    with pytest.raises(ManifestError) as caught:
        parse_manifest(text)

    assert any(message in problem for problem in caught.value.problems), caught.value.problems


def test_an_installer_in_src_runs_where_it_is_and_src_stays_there(cli_world: CliWorld, tmp_path: Path) -> None:
    """The folder on the drive is read and not changed, and the root gets the program and the definition only."""
    folder = package(tmp_path / "Games" / "game" / "1.0", recipe("$Src/setup.exe"))
    calls = pretend_installer(cli_world)

    run(cli_world, "install", str(folder))

    installed = cli_world.user / "game" / "1.0"
    assert calls == [(folder / "src" / "setup.exe", True)]
    assert (installed / "App" / "game.exe").is_file() and not (installed / "src").exists()
    assert (installed / "pkg.toml").read_bytes() == (folder / "pkg.toml").read_bytes()
    assert sorted(path.name for path in (folder / "src").iterdir()) == ["setup-1.bin", "setup.exe"]


@pytest.mark.parametrize("trusted", [True, False], ids=["trusted", "others-can-change"])
def test_an_elevated_run_starts_an_installer_where_it_is_or_a_copy_and_deletes_only_that(tmp_path: Path, trusted: bool) -> None:
    """Where a standard user could put a library beside it, the files are copied to where only administrators write; the drive keeps its own."""
    world = CliWorld(tmp_path / "machine", elevated=True)
    folder = package(tmp_path / "Games" / "game" / "1.0", recipe("$Src/setup.exe"))
    if not trusted:
        world.fake.untrusted_dirs.add(tmp_path / "Games")
    calls = pretend_installer(world)

    run(world, "install", str(folder))

    # The program ran with its data file beside it, and nothing of a copy is left in the root.
    (program, beside), root = calls[0], world.root("system")
    assert beside and (program == folder / "src" / "setup.exe" if trusted else program.is_relative_to(root / "game" / ".gupkg" / "work"))
    assert program.exists() is trusted
    assert (root / "game" / "1.0" / "App" / "game.exe").is_file() and not (root / "game" / "1.0" / "src").exists()
    assert not list(root.rglob("setup*"))
    assert sorted(path.name for path in (folder / "src").iterdir()) == ["setup-1.bin", "setup.exe"]


@pytest.mark.parametrize("listed", [True, False], ids=["listed", "not-listed"])
def test_an_elevated_run_unpacks_an_installer_in_place_only_when_all_its_data_files_are_checked(tmp_path: Path, listed: bool) -> None:
    """Unpacking only reads, so nothing is copied out of a folder that others can change; a data file that nobody checked is not read at all."""
    world = CliWorld(tmp_path / "machine", elevated=True)
    text = recipe("$Src/setup.exe", data=DATA if listed else None).replace('run = ["/DIR=$Stage"]', "extract = true")
    folder = package(tmp_path / "Games" / "game" / "1.0", text)
    world.fake.untrusted_dirs.add(tmp_path / "Games")
    seen: list[tuple[Path, bool]] = []

    def _unpack(call) -> ProcessResult:
        """Note the installer, and write one file where its program belongs."""
        installer = Path(call.argv[-1])
        seen.append((installer, (installer.parent / "setup-1.bin").exists()))
        program = Path(call.argv[call.argv.index("--output-dir") + 1]) / "app"
        program.mkdir()
        (program / "game.exe").write_text("game", encoding="utf-8")
        return ProcessResult(0, "")

    world.fake.processes["innoextract.exe"] = _unpack

    run(world, "install", str(folder))

    [(installer, beside)] = seen
    assert (installer == folder / "src" / "setup.exe") is listed and beside is listed


def test_a_version_is_found_by_name_in_the_source_that_has_all_its_files(cli_world: CliWorld, tmp_path: Path) -> None:
    """A half copied folder does not hide a complete one, a rebuild finds the files again, and the files of two places are never mixed."""
    # Arrange: the first source lacks the data file.
    package(tmp_path / "First" / "game" / "1.0", recipe("$Src/setup.exe"), data=False)
    whole = package(tmp_path / "Second" / "game" / "1.0", recipe("$Src/setup.exe"))
    calls = pretend_installer(cli_world)
    run(cli_world, "source", "add", "first", str(tmp_path / "First"))
    run(cli_world, "source", "add", "second", str(tmp_path / "Second"))

    # Act: install by name, rebuild the App from the root's own definition, and again with a damaged data file beside the right installer.
    run(cli_world, "install", "game")
    run(cli_world, "install", "game", "--refresh")
    own = cli_world.user / "game" / "1.0" / "src"
    own.mkdir()
    (own / "setup.exe").write_bytes(SETUP)
    (own / "setup-1.bin").write_bytes(b"damaged")
    said = run(cli_world, "install", "game", "--refresh")

    assert calls == [(whole / "src" / "setup.exe", True)] * 3
    assert str(own / "setup-1.bin") in said


def test_a_named_source_is_asked_by_its_name_and_a_missing_one_is_named(cli_world: CliWorld, tmp_path: Path) -> None:
    """The definition says which source has the file, so the message says which drive to connect, and the App stays."""
    # Arrange: a definition in the root, and the file in a collection with a layout of its own.
    collection = tmp_path / "Collection"
    package(collection / "Old Game", "")
    definition = cli_world.user / "game" / "1.0" / "pkg.toml"
    definition.parent.mkdir(parents=True)
    definition.write_text(recipe("source:distrib/Old Game/src/setup.exe"), encoding="utf-8")
    calls = pretend_installer(cli_world)

    # Act: before the source is known, with it, and with its drive gone.
    unknown = run(cli_world, "install", "game", code=3)
    run(cli_world, "source", "add", "distrib", str(collection))
    run(cli_world, "install", "game")
    collection.rename(tmp_path / "Unplugged")
    away = run(cli_world, "install", "game", "--refresh", code=3)

    # Assert
    assert "there is no local source 'distrib'" in unknown and calls == [(collection / "Old Game" / "src" / "setup.exe", True)]
    assert f"the source distrib ({collection}) is not connected" in away
    assert (definition.parent / "App" / "game.exe").is_file()


@pytest.mark.parametrize("name", [pytest.param("setup.exe", id="installer"), pytest.param("setup-1.bin", id="data-file")])
def test_a_file_that_is_not_the_right_one_never_runs(cli_world: CliWorld, tmp_path: Path, name: str) -> None:
    """The hashes of the definition decide, for the installer and for its data."""
    folder = package(tmp_path / "Games" / "game" / "1.0", recipe("$Src/setup.exe"))
    (folder / "src" / name).write_bytes(b"something else")
    calls = pretend_installer(cli_world)

    said = run(cli_world, "install", str(folder), code=3)

    assert calls == [] and "SHA-256" in said


def test_an_error_after_the_installer_ran_does_not_run_it_again_from_the_next_place(
    cli_world: CliWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It may have changed the machine already, and the file in the next place is the same one."""
    text = recipe("$Src/setup.exe", data=None)
    package(cli_world.user / "game" / "1.0", text, data=False)
    package(tmp_path / "Games" / "game" / "1.0", text, data=False)
    run(cli_world, "source", "add", "games", str(tmp_path / "Games"))
    calls = pretend_installer(cli_world)

    def _fail(*args: object) -> None:
        """Fail as a program does that the installer started and that holds a file."""
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(appbuild, "prepare_app", _fail)

    said = run(cli_world, "install", "game", code=3)

    assert len(calls) == 1 and "Access is denied" in said


# What fails after code of the vendor or of the package ran: the lines of the recipe, and the hook, which notes each of its runs.
LATE_FAILURES = {
    "require": ('require = ["missing.exe"]', "", ""),
    "prepare": ("", '[[prepare]]\nmodule = "pkg.local/step.py"\n', "prepare"),
    "script": ("script", "", "populate"),
}


@pytest.mark.parametrize("words", [("install", "game"), ("update", "game")], ids=["install", "update"])
@pytest.mark.parametrize("kind", LATE_FAILURES, ids=LATE_FAILURES)
def test_what_fails_after_a_step_ran_leads_to_no_other_source_or_version(cli_world: CliWorld, tmp_path: Path, kind: str, words: tuple[str, str]) -> None:
    """Code that ran may have changed the machine, so the failure is the answer: no second run, no lower version, no "up to date"."""
    # Arrange: two versions in each of two sources; the hook fails as the services of gupkg do when a file cannot be had.
    lines, more, entry = LATE_FAILURES[kind]
    runs = tmp_path / "runs.txt"
    for name in ("first", "second"):
        for version in ("1.0", "2.0"):
            text = recipe("$Src/setup.exe", data=None).replace("[source.installer]", f"{lines}\n[source.installer]") + more
            folder = package(tmp_path / name / "game" / version, text if kind != "script" else 'format = 2\n[source]\nscript = "pkg.local/step.py"\n')
            (folder / "pkg.local").mkdir()
            (folder / "pkg.local" / "step.py").write_text(
                f"from gupkg.services.unpack import UnpackError\nPKG_MODULE_API = 2\ndef {entry or 'unused'}(ctx):\n"
                f"    open({str(runs)!r}, 'a').write('x')\n    raise UnpackError('the part is damaged')\n", encoding="utf-8",
            )
        run(cli_world, "source", "add", name, str(tmp_path / name))
    calls = pretend_installer(cli_world)
    if words[0] == "update":
        cli_world.publish("game", "0.5")
        run(cli_world, "install", "game@0.5")

    said = run(cli_world, *words, code=3)

    ran = len(calls) if kind != "script" else len(runs.read_text())
    assert ran == 1 and ("missing.exe" if kind == "require" else "the part is damaged") in said
    assert not any((cli_world.user / "game" / version).exists() for version in ("1.0", "2.0"))


def test_headers_of_an_older_recipe_for_a_file_in_src_are_dropped() -> None:
    """gupkg 1.1.29 accepted them, although nothing is requested; a recipe in the new form may not have them."""
    old = parse_manifest(recipe("$Src/setup.exe").replace("sha256", 'headers = { A = "b" }\nsha256', 1))

    assert old.source.file == "setup.exe" and not old.source.headers and parse_manifest(manifest_to_toml(old)) == old
    with pytest.raises(ManifestError, match="nothing is requested for a file in src"):
        parse_manifest(recipe("").replace('download_url = ""', 'file = "setup.exe"\nheaders = { A = "b" }'))


@pytest.mark.parametrize("target", ["game", "game@2.0"], ids=["newest", "named"])
def test_a_version_of_a_source_whose_installer_failed_leaves_nothing_and_no_other_is_tried(cli_world: CliWorld, tmp_path: Path, target: str) -> None:
    """The installer may have changed the machine, so the user decides what is next; the definition does not stay to be chosen again."""
    for version in ("1.0", "2.0"):
        package(tmp_path / "Games" / "game" / version, recipe("$Src/setup.exe"))
    run(cli_world, "source", "add", "games", str(tmp_path / "Games"))
    calls = pretend_installer(cli_world, returncode=5)

    said = run(cli_world, "install", target, code=3)

    assert "status 5" in said and len(calls) == 1 and not (cli_world.user / "game" / "2.0").exists()


def test_after_a_failed_installation_the_corrected_definition_installs(cli_world: CliWorld, tmp_path: Path) -> None:
    """A recipe takes several tries: the first copy must not stay in the root and refuse the next."""
    folder = package(tmp_path / "Games" / "game" / "1.0", recipe("$Src/setup.exe"))
    pretend_installer(cli_world, returncode=5)

    said = run(cli_world, "install", str(folder), code=3)
    left = (cli_world.user / "game" / "1.0").exists()
    pretend_installer(cli_world)
    (folder / "pkg.toml").write_text(recipe("$Src/setup.exe") + "# corrected\n", encoding="utf-8")
    run(cli_world, "install", str(folder))

    assert "status 5" in said and not left
    assert "# corrected" in (cli_world.user / "game" / "1.0" / "pkg.toml").read_text(encoding="utf-8")


def test_a_data_file_that_nobody_listed_is_named(cli_world: CliWorld, tmp_path: Path) -> None:
    """It would be installed without a check, and one of fifteen is easily forgotten."""
    folder = package(tmp_path / "Games" / "game" / "1.0", recipe("$Src/setup.exe", data=None))
    shutil.copyfile(folder / "src" / "setup-1.bin", folder / "src" / "other-1.bin")
    pretend_installer(cli_world)

    said = run(cli_world, "install", str(folder))

    assert "setup-1.bin beside setup.exe is not in" in said and "other-1.bin" not in said


@pytest.mark.parametrize("command", [pytest.param("install", id="install"), pytest.param("update", id="update")])
def test_an_app_beside_the_installer_in_a_source_is_never_taken(cli_world: CliWorld, tmp_path: Path, command: str) -> None:
    """Nothing says where that ``App`` came from, so the version is built from the files that have a hash."""
    folder = package(tmp_path / "Games" / "game" / "2.0", recipe("$Src/setup.exe"))
    (folder / "App").mkdir()
    (folder / "App" / "game.exe").write_text("unknown", encoding="utf-8")
    calls = pretend_installer(cli_world)
    if command == "update":
        cli_world.publish("game", "1.0")
        run(cli_world, "install", "game")
    run(cli_world, "source", "add", "games", str(tmp_path / "Games"))

    run(cli_world, command, "game")

    assert len(calls) == 1
    assert (cli_world.user / "game" / "current" / "App" / "game.exe").read_text(encoding="utf-8") == "game"


def test_after_a_failed_update_the_corrected_definition_is_taken(cli_world: CliWorld, tmp_path: Path) -> None:
    """The failed copy must not stay in the root and hide the definition that was corrected in the source."""
    # Arrange: version 1.0 is installed, and the installer of 2.0 in the source fails.
    cli_world.publish("game", "1.0")
    run(cli_world, "install", "game")
    folder = package(tmp_path / "Games" / "game" / "2.0", recipe("$Src/setup.exe"))
    run(cli_world, "source", "add", "games", str(tmp_path / "Games"))
    pretend_installer(cli_world, returncode=5)
    run(cli_world, "update", "game", code=3)
    left = (cli_world.user / "game" / "2.0").exists()

    # Act: correct the definition and update again.
    (folder / "pkg.toml").write_text(recipe("$Src/setup.exe") + "# corrected\n", encoding="utf-8")
    pretend_installer(cli_world)
    run(cli_world, "update", "game")

    assert not left and "# corrected" in (cli_world.user / "game" / "current" / "pkg.toml").read_text(encoding="utf-8")


def test_a_missing_data_file_is_named_by_the_check_and_by_the_installation(cli_world: CliWorld, tmp_path: Path) -> None:
    """The installer itself is there, so a message about it would send the user the wrong way."""
    folder = package(tmp_path / "Games" / "game" / "1.0", recipe("$Src/setup.exe"), data=False)
    pretend_installer(cli_world)

    checked = run(cli_world, "pkg", "check", str(folder))
    said = run(cli_world, "install", str(folder), code=2)

    assert "setup-1.bin is not here" in checked
    assert f"{folder / 'src' / 'setup.exe'} is there, but beside it is no setup-1.bin" in said


def test_a_purge_says_which_file_the_version_can_be_built_from(cli_world: CliWorld, tmp_path: Path) -> None:
    """No vendor has it, so the question names the file."""
    folder = package(tmp_path / "Games" / "game" / "1.0", recipe("$Src/setup.exe"))
    pretend_installer(cli_world)
    run(cli_world, "install", str(folder))

    said = run(cli_world, "uninstall", "game", "--purge", "--no-input", code=5)

    assert "1.0 can be built again only from setup.exe in a src" in said and "vendor again" not in said
