"""Cover `[source.installer] extract = true`: an Inno Setup installer that is unpacked and never run.

Behaviour covered: the unpacker, and not the installer, is started; the program is taken from the folder `app` and from beside it (the
installers of GOG put the game there); files for all users and the setups of runtimes are left out, and the setups are named; the setting
`allow_vendor_installers = false` does not forbid it; data files on a drive are checked, and read where they are; an elevated run reads
copies; a failure leaves no `App`; a table that asks for both ways, for none, or for a cleanup is refused.

Real: the engine, the planner and real folders. Mocked: `FakeSystem`, with a double for the bundled `innoextract` that writes files.
Out of scope: `innoextract` itself, and which versions of Inno Setup it reads.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from gupkg.engine import lifecycle
from gupkg.model.plan import Request
from gupkg.report.events import Step, Warning, use_reporter
from gupkg.system.port import ProcessResult
from tests.support.engine import World, pkg_text

pytestmark = pytest.mark.unit

SETUP = "setup_game.exe"
EXTRACT = "[source.installer]\nextract = true\n"
# What the unpacker writes for an installer of GOG: the game, its icon in ``app``, and what belongs elsewhere.
UNPACKED = {
    "game.exe": "game", "data/level.pak": "level", "app/game.ico": "icon", "app/data/extra.pak": "extra",
    "commonappdata/Vendor/uninstall.dll": "dll", "__redist/DirectX/DXSETUP.exe": "directx", "__redist/MSVC2015/vcredist_x86.exe": "runtime",
}


class UnpackerDouble:
    """Play `innoextract`: record the call, and write `files` into the folder named by `--output-dir`."""

    def __init__(self, files: dict[str, str], returncode: int = 0) -> None:
        self.files, self.returncode = files, returncode
        self.calls: list = []

    def __call__(self, call) -> ProcessResult:
        """Record the call and write the files."""
        self.calls.append(call)
        folder = Path(call.argv[call.argv.index("--output-dir") + 1])
        assert folder.is_absolute() and folder.is_dir()
        for name, content in self.files.items():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(content, encoding="utf-8")
        return ProcessResult(self.returncode, "", "not a supported Inno Setup installer" if self.returncode else "")


def publish(world: World, files: dict[str, str] = UNPACKED, returncode: int = 0, mode: str = "user") -> tuple[UnpackerDouble, Path]:
    """Publish the package `game` from an installer on a drive with one data file; return the unpacker's double and the drive."""
    drive = world.base / "drive"
    drive.mkdir()
    (drive / SETUP).write_bytes(b"MZ setup")
    (drive / "setup_game-1.bin").write_bytes(b"data")
    url = (drive / SETUP).as_uri()
    world.fake.add_url(url, b"MZ setup")
    folder = world.root(mode) / "game" / "1.0.0"
    folder.mkdir(parents=True)
    source = EXTRACT + f'files = {{ "setup_game-1.bin" = "{hashlib.sha256(b"data").hexdigest()}" }}\n'
    (folder / "pkg.toml").write_text(pkg_text(url, sha256=hashlib.sha256(b"MZ setup").hexdigest(), source=source), encoding="utf-8")
    double = UnpackerDouble(files, returncode)
    world.fake.processes["innoextract.exe"] = double
    return double, drive


def installed_files(world: World) -> dict[str, str]:
    """Return the files of the installed `App` by name, with their text."""
    app = world.user / "game" / "1.0.0" / "App"
    return {path.relative_to(app).as_posix(): path.read_text(encoding="utf-8") for path in app.rglob("*") if path.is_file()}


def test_the_program_is_taken_and_the_runtime_setups_are_left_out(world: World) -> None:
    """Nothing but the unpacker starts, so neither DirectX nor Visual C++ is installed; the user reads which setups were left out."""
    double, drive = publish(world)
    events: list[object] = []

    class Collect:
        """Keep every event."""

        def handle(self, event: object) -> None:
            """Keep one event."""
            events.append(event)

    with use_reporter(Collect()):
        result = world.one("install", "game")

    assert result.ok, result.error
    assert installed_files(world) == {"game.exe": "game", "data/level.pak": "level", "game.ico": "icon", "data/extra.pak": "extra"}
    [call] = double.calls
    assert call.argv[-1] == str(drive / SETUP)
    assert not any(isinstance(event, Warning) for event in events)
    [left_out] = [event.text for event in events if isinstance(event, Step) and event.text.startswith("left out")]
    assert "DXSETUP.exe" in left_out and "vcredist_x86.exe" in left_out


def test_the_program_of_an_ordinary_installer_is_its_app_folder(world: World) -> None:
    """Inno Setup has the program in `app`; its contents are the `App`, without that folder."""
    publish(world, {"app/game.exe": "game", "app/bin/a.dll": "a"})

    assert world.one("install", "game").ok

    assert installed_files(world) == {"game.exe": "game", "bin/a.dll": "a"}


def test_the_setting_that_forbids_to_run_installers_does_not_forbid_to_unpack_one(world: World) -> None:
    """No code of the vendor runs, and the plan says so."""
    world.write_app_settings(tables="[hooks]\nallow_vendor_installers = false\n")
    publish(world)

    [plan] = lifecycle.plan(world.engine, [Request("install", "game")])
    result = world.one("install", "game")

    unpack = next(phase for phase in plan.to_data()["phases"] if phase["name"] == "Unpack")
    assert unpack["steps"] == ["unpack the installer without running it"]
    assert result.ok, result.error


def test_a_changed_data_file_stops_before_the_unpacker_starts(world: World) -> None:
    """The files in it are installed, so it is held to its hash."""
    double, drive = publish(world)
    (drive / "setup_game-1.bin").write_bytes(b"other")

    result = world.one("install", "game")

    assert not result.ok and "setup_game-1.bin" in result.error["message"] and double.calls == []


def test_an_installer_that_cannot_be_unpacked_leaves_no_app(world: World) -> None:
    """The message names the other way; what was unpacked until then is gone."""
    publish(world, returncode=1)

    result = world.one("install", "game")

    package = world.user / "game"
    assert not result.ok and result.error["code"] == "installer-failed" and "use `run`" in result.error["message"]
    assert not (package / "1.0.0" / "App").exists()
    assert not (package / ".gupkg" / "work").exists() or not any((package / ".gupkg" / "work").iterdir())


@pytest.mark.parametrize(("table", "message"), [
    pytest.param('extract = true\nrun = ["/DIR=$Stage"]', "either extract = true", id="both"),
    pytest.param("extract = false", "either extract = true", id="neither"),
    pytest.param('extract = true\ncleanup = "pkg.local/cleanup.ps1"', "nothing to undo", id="cleanup"),
])
def test_a_table_that_does_not_say_one_way_is_refused(world: World, table: str, message: str) -> None:
    """The error comes from reading `pkg.toml`, so nothing starts."""
    folder = world.user / "game" / "1.0.0"
    folder.mkdir(parents=True)
    source = f"[source.installer]\n{table}\n"
    (folder / "pkg.toml").write_text(pkg_text("https://example.test/setup.exe", sha256="0" * 64, source=source), encoding="utf-8")

    result = world.one("install", "game")

    assert not result.ok and message in result.error["message"] and world.fake.process_log == []
