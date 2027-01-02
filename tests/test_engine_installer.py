"""Cover vendor installers (`[source.installer]`, design 8.4): when one runs, how, and what it may not do.

Behaviour covered: an installer runs only from a download that matches a pinned sha256 (the verified-only gate: every skip
decision and `origin-not-verified` is refused, in user and elevated runs, and a version that pins no sha256 is refused by the
plan before any download, whatever `--skip-checksum` says); with `hooks.allow_vendor_installers` not false a verified `.exe` runs
with `$Stage` expanded and the `App` is the stage; the plan, the run's events and the receipt carry the label "runs vendor installer"; the child gets a
scrubbed environment and no input; `require` is judged after the installer ran; a failing, timed-out or link-leaving
installer leaves no `App`, no `current` and no work folder; with the setting false nothing is downloaded or run, and
`update --download-only` leaves the version without `App`; an argument that names a place outside the stage (`..`, another drive,
a UNC path, a relative path, a rooted one-segment path, `%VAR%`, `~`, a device name, a quoted `/D=`) is refused before
the installer starts, and a value that only starts with the stage path (`<stage>2`) is not inside it; an elevated run refuses an
installer path that is not admin-only and gives the child only admin-only `PATH` folders; a sandbox without a double reports `needs-real-run`; the installer is never executed for real. A local
installer may have data files with pinned hashes, which stay where they are. What the installer changes outside `App` is noticed: a
shortcut into the stage is deleted, the package's cleanup script gets the rest, and what is left is named.

Real: the engine, the planner, the unpack services and real folders. Mocked: `FakeSystem` (the installer is a process
double that writes files into the stage, never a real program).
Out of scope: Inno Setup itself (job 07 spike S3), the registry keys a real installer writes.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from gupkg.engine.holding import InPlace
from gupkg.engine.installer import InstallerError, expand_arguments, run_installer
from gupkg.engine.receipts import read_receipt
from gupkg.model.checksum import ChecksumRecord, parse_skip_flag
from gupkg.model.plan import Request
from gupkg.engine import lifecycle
from gupkg.report.events import Step, Warning, use_reporter
from gupkg.selfmgmt.elevation import UntrustedLocationError
from gupkg.services.artifact import FetchedArtifact
from gupkg.services.http import Download
from gupkg.system.port import ProcessResult, ShortcutSpec, Trace
from tests.support.engine import BASE_URL, World, pkg_text

pytestmark = pytest.mark.unit

# The installer arguments that ask for a silent install into the stage.
RUN = '[source.installer]\nrun = ["/VERYSILENT", "/DIR=$Stage", "/NOICONS"]\n'
# File name of the vendor installer.
SETUP = "gimp-setup-1.0.0.exe"


class InstallerDouble:
    """Play a vendor installer: record the call, and write *files* into the folder named by `/DIR=`."""

    def __init__(self, files: dict[str, str] | None = None, returncode: int = 0, timeout: bool = False, outside: Path | None = None) -> None:
        self.files = files if files is not None else {"gimp.exe": "gimp\n", "bin/gimp-2.exe": "g2\n"}
        self.returncode, self.timeout, self.outside = returncode, timeout, outside
        self.calls: list = []

    def __call__(self, call) -> ProcessResult:
        """Record the call and write the files."""
        self.calls.append(call)
        if self.timeout:
            raise TimeoutError("too slow")
        stage_text = next((part[len("/DIR="):] for part in call.argv if part.startswith("/DIR=")), "")
        stage = Path(stage_text)
        if not stage_text or not stage.is_absolute():
            # Never write relative to the process's current directory: a missing or relative stage is a test failure.
            raise AssertionError(f"the installer was not given an absolute /DIR= stage: {call.argv!r}")
        if self.returncode:
            return ProcessResult(self.returncode, "", "setup failed")
        for relative, content in self.files.items():
            target = stage / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        if self.outside is not None:
            self.outside.write_text("escaped", encoding="utf-8")
        return ProcessResult(0, "installing\nDone\n")


def publish_installer(
    world: World, *, source: str = RUN, mode: str = "user", double: InstallerDouble | None = None, version: str = "1.0.0",
    name: str = "gimp", pinned: bool = True,
) -> InstallerDouble:
    """Publish `name` `version` whose artifact is an .exe run through `[source.installer]`, with a process double for it."""
    data = b"MZ pretend installer " + version.encode()
    url = f"{BASE_URL}/{SETUP.replace('1.0.0', version)}"
    world.fake.add_url(url, data)
    folder = world.root(mode) / name / version
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "pkg.toml").write_text(pkg_text(url, sha256=hashlib.sha256(data).hexdigest() if pinned else None, source=source), encoding="utf-8")
    double = double or InstallerDouble()
    world.fake.processes[SETUP.replace("1.0.0", version).lower()] = double
    return double


def test_an_allowed_installer_runs_into_the_stage_and_becomes_the_app(world: World) -> None:
    """The verified installer runs once with `$Stage` expanded; its files are the App; the receipt records the arguments."""
    double = publish_installer(world)

    result = world.one("install", "gimp")

    package = world.user / "gimp"
    assert result.ok and (package / "1.0.0" / "App" / "gimp.exe").is_file() and (package / "1.0.0" / "App" / "bin" / "gimp-2.exe").is_file()
    [call] = double.calls
    stage = call.argv[2][len("/DIR="):]
    assert call.argv[0].endswith(SETUP) and call.argv[1] == "/VERYSILENT" and call.argv[3] == "/NOICONS"
    assert Path(stage).name == "App" and Path(stage).parent.parent.name == "work"
    assert read_receipt(package, "1.0.0").data["source"]["installer"] == ["/VERYSILENT", f"/DIR={stage}", "/NOICONS"]
    assert not (package / ".gupkg" / "work").exists() or not any((package / ".gupkg" / "work").iterdir())


def test_the_installer_gets_a_scrubbed_environment_and_no_input(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The child sees only machine-level variables (never the user's secrets), a TEMP inside the work folder and no stdin."""
    monkeypatch.setenv("MY_SECRET_TOKEN", "hunter2")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_x")
    double = publish_installer(world)

    world.one("install", "gimp")

    [call] = double.calls
    assert "MY_SECRET_TOKEN" not in call.env and "GITHUB_TOKEN" not in call.env
    assert call.input_text is None and "work" in call.env["TEMP"] and call.env["TEMP"] == call.env["TMP"]
    assert Path(call.cwd).name == "installer"


def test_the_installer_can_find_the_usual_folders(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without these variables Windows cannot name the folder for all users, and Inno Setup ends with status 4."""
    monkeypatch.setenv("SystemDrive", "C:")
    monkeypatch.setenv("APPDATA", "C:\\Users\\me\\AppData\\Roaming")
    double = publish_installer(world)

    world.one("install", "gimp")

    [call] = double.calls
    assert call.env["SystemDrive"] == "C:" and call.env["APPDATA"] == "C:\\Users\\me\\AppData\\Roaming"


def test_the_label_is_in_the_plan_the_events_and_the_receipt(world: World) -> None:
    """`runs vendor installer` shows in --plan data, in the run's Unpack phase and as a warning that names the risk."""
    # Arrange: publish a version that runs a vendor installer.
    publish_installer(world)

    # Act: plan the install, then run it while keeping the events.
    plans = lifecycle.plan(world.engine, [Request("install", "gimp")])
    data = plans[0].to_data()
    events: list[object] = []

    # A reporter that keeps every event.
    class Collect:
        """Keep every event."""

        def handle(self, event: object) -> None:
            """Keep one event."""
            events.append(event)

    # Run the install.
    with use_reporter(Collect()):
        assert world.one("install", "gimp").ok

    # Assert: the label is in the plan, in the events and in the receipt.
    assert data["populate"]["label"] == "runs vendor installer" and data["populate"]["installer"][0] == "/VERYSILENT"
    unpack = next(phase for phase in data["phases"] if phase["name"] == "Unpack")
    assert unpack["steps"] == ["runs vendor installer: /VERYSILENT /DIR=$Stage /NOICONS"]
    texts = [event.text for event in events if isinstance(event, (Step, Warning))]
    assert any(text.startswith("runs vendor installer:") for text in texts) and any("outside" in text for text in texts if "vendor installer" in text)


def test_require_is_judged_after_the_installer_ran(world: World) -> None:
    """A required path the installer did not create fails the install; one it created passes."""
    publish_installer(world, source='require = ["gimp-3.exe"]\n' + RUN)

    result = world.one("install", "gimp")

    package = world.user / "gimp"
    assert not result.ok and result.error["code"] == "installer-failed" and "gimp-3.exe" in result.error["message"]
    assert not (package / "1.0.0" / "App").exists() and not (package / "current").exists()


@pytest.mark.parametrize(
    ("double", "code", "text"),
    [
        pytest.param(InstallerDouble(returncode=3), "installer-failed", "status 3", id="failing"),
        pytest.param(InstallerDouble(timeout=True), "installer-failed", "did not finish", id="timeout"),
    ],
)
def test_a_failing_or_timed_out_installer_leaves_nothing(world: World, double: InstallerDouble, code: str, text: str) -> None:
    """Exit status 3: no App, no current, no work folder, no integration."""
    publish_installer(world, double=double)

    result = world.one("install", "gimp")

    package = world.user / "gimp"
    assert not result.ok and result.exit_code == 3 and result.error["code"] == code and text in result.error["message"]
    assert not (package / "1.0.0" / "App").exists() and not (package / "current").exists()
    assert not (package / ".gupkg" / "work").exists() or not any((package / ".gupkg" / "work").iterdir())
    assert not (package / ".gupkg" / "package.toml").exists()


def test_an_installer_that_leaves_a_link_in_the_app_is_refused(world: World) -> None:
    """A junction or symlink in the staged App could point anywhere; the whole App is refused."""
    # Arrange: a folder outside the app.
    outside = world.base / "elsewhere"
    outside.mkdir()

    # An installer that leaves a junction behind in the stage.
    class Linker(InstallerDouble):
        """Create a link next to the files."""

        def __call__(self, call) -> ProcessResult:
            result = super().__call__(call)
            stage = Path(next(part for part in call.argv if part.startswith("/DIR="))[len("/DIR="):])
            world.fake.create_junction(stage / "link", outside)
            return result

    # Publish an installer that leaves such a junction.
    publish_installer(world, double=Linker())

    # Act: install it.
    result = world.one("install", "gimp")

    # Assert: the install is refused and the junction target is untouched.
    assert not result.ok and "link" in result.error["message"] and not (world.user / "gimp" / "1.0.0" / "App").exists()
    assert outside.is_dir()


def symlink_or_skip(target: str, link: Path) -> None:
    """Create a real symbolic link to a file, or skip where this account may not create one."""
    try:
        os.symlink(target, link)
    except OSError:
        pytest.skip("this account cannot create symbolic links")


@pytest.mark.process
def test_a_link_to_a_file_of_the_same_app_becomes_a_copy(world: World) -> None:
    """AutoHotkey's setup links `v2/AutoHotkey.exe` to `AutoHotkey64.exe` next to it: the App gets a plain copy and installs."""
    double = publish_installer(world, double=InstallerDouble({"gimp.exe": "g", "v2/AutoHotkey64.exe": "ahk\n"}))

    def link_leaving(call) -> ProcessResult:
        """Install the files, then add the relative link the real setup adds."""
        result = double(call)
        symlink_or_skip("AutoHotkey64.exe", Path(call.argv[2][len("/DIR="):]) / "v2" / "AutoHotkey.exe")
        return result

    world.fake.processes[SETUP.lower()] = link_leaving

    result = world.one("install", "gimp")

    assert result.ok, result.error
    folder = world.user / "gimp" / "1.0.0" / "App" / "v2"
    assert not (folder / "AutoHotkey.exe").is_symlink()
    assert (folder / "AutoHotkey.exe").read_bytes() == (folder / "AutoHotkey64.exe").read_bytes()


@pytest.mark.process
@pytest.mark.parametrize("target", ["outside", "missing.exe", "itself.exe"], ids=["outside", "dangling", "loop"])
def test_a_link_that_is_not_to_a_file_of_the_app_is_refused(world: World, target: str) -> None:
    """A link out of the App, a dangling one and a loop still refuse the whole App, and an outside file is left alone."""
    outside = world.base / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    double = publish_installer(world)

    def link_leaving(call) -> ProcessResult:
        """Install the files, then add the bad link."""
        result = double(call)
        symlink_or_skip(str(outside) if target == "outside" else target, Path(call.argv[2][len("/DIR="):]) / "itself.exe")
        return result

    world.fake.processes[SETUP.lower()] = link_leaving

    result = world.one("install", "gimp")

    assert not result.ok and "left a link" in result.error["message"]
    assert not (world.user / "gimp" / "1.0.0" / "App").exists() and outside.read_text(encoding="utf-8") == "secret"


def test_with_the_setting_false_nothing_is_downloaded_or_run(world: World) -> None:
    """hooks.allow_vendor_installers = false: the plan refuses before a byte is requested and the installer never starts."""
    world.write_app_settings(tables="[hooks]\nallow_vendor_installers = false\n")
    double = publish_installer(world)
    world.fake.fetch_log.clear()

    result = world.one("install", "gimp")

    assert not result.ok and result.exit_code == 2 and "allow_vendor_installers" in result.error["message"]
    assert double.calls == [] and world.fake.fetch_log == [] and world.fake.process_log == []


def test_an_installed_version_is_not_touched_when_the_setting_is_false(world: World) -> None:
    """An App that already exists needs no installer, so a repair works with the setting false."""
    publish_installer(world)
    assert world.one("install", "gimp").ok
    world.write_app_settings(tables="[hooks]\nallow_vendor_installers = false\n")

    assert world.one("install", "gimp").ok


def tracked(world: World) -> InstallerDouble:
    """Install gimp 1.0.0, give it a tracker whose versions run the installer, and announce 1.1.0; return the installer's double."""
    publish_installer(world, version="1.0.0")
    assert world.one("install", "gimp").ok
    world.tracker("gimp", tables=RUN, suffix="exe")
    world.announce("gimp", "1.1.0", suffix="exe")
    double = InstallerDouble()
    world.fake.processes["gimp-1.1.0.exe"] = double
    return double


def test_download_only_runs_the_installer_into_the_new_version_when_allowed(world: World) -> None:
    """The version written by `update --download-only` is populated by the installer; nothing is activated."""
    double = tracked(world)

    result = world.one("update", "gimp", download_only=True)

    package = world.user / "gimp"
    assert result.ok and len(double.calls) == 1 and (package / "1.1.0" / "App" / "gimp.exe").is_file()
    assert (package / "current").resolve().name == "1.0.0"


def test_download_only_with_the_setting_false_writes_the_version_without_its_app(world: World) -> None:
    """`update --download-only` never runs the installer when it is forbidden; it warns and leaves the version unpopulated."""
    # Arrange: a tracked package, and a setting that forbids vendor installers.
    double = tracked(world)
    world.write_app_settings(tables="[hooks]\nallow_vendor_installers = false\n")
    texts: list[str] = []

    # A reporter that keeps the warnings.
    class Collect:
        """Keep the warnings."""

        def handle(self, event: object) -> None:
            """Keep the text of one warning."""
            if isinstance(event, Warning):
                texts.append(event.text)

    # Act: download the vendor's newer version without switching to it.
    with use_reporter(Collect()):
        result = world.one("update", "gimp", download_only=True)

    # Assert: the version is written without its app, the installer never ran, the setting is named, and the result does not
    # claim the version was prepared (a full update would otherwise go on to switch to a version with no App).
    package = world.user / "gimp"
    assert not result.ok and result.status == "skipped" and result.error["code"] == "installer-not-allowed" and result.exit_code == 3
    assert double.calls == [] and (package / "1.1.0" / "pkg.toml").is_file() and not (package / "1.1.0" / "App").exists()
    assert any("allow_vendor_installers" in text for text in texts)


@pytest.mark.parametrize(
    "argument",
    [
        "/DIR=C:\\Windows\\System32",
        "/DIR=D:\\other",
        "/DIR=\\\\server\\share\\x",
        "/DIR=$Stage\\..\\..\\evil",
        "/DIR=..\\evil",
        "/DIR=sub\\dir",
        "C:\\Users\\Public\\x",
        "/LOG=$Stage\\..\\install.log",
        "/D=C:\\elsewhere",
        "-dir:C:\\elsewhere",
        "/DIR=\\Windows",
        "/DIR=/Windows",
        "/LOG=\\x",
        "-oC:\\x",
        "/LOG=con",
        "/DIR=nul",
        "/DIR=NUL.txt",
        "/LOG=COM1",
        "/DIR=%TEMP%",
        "/DIR=%TEMP%\\x",
        "/DIR=~\\x",
        "/DIR=~",
        "/DIR=$Stage:evil",
        "/DIR=$Stage\\x:stream",
        '/DIR="C:\\Windows"',
        "/DIR=a/b",
        "/DIR=..",
        "/LOG=x..\\y",
        "/DIR=D:$Stage",
        "/LOG=$Stage\\con",
        "/LOG=$Stage\\nul.txt",
        "/DIR=$Stage\\sub\\COM1",
        '/D="$Stage"',
        '/d="$Stage"',
    ],
)
def test_an_argument_that_names_a_place_outside_the_stage_is_refused_before_the_installer_starts(world: World, argument: str) -> None:
    """Hostile `run` arguments end the install with the code installer-failed, and the installer never starts."""
    escaped = argument.replace("\\", "\\\\").replace('"', '\\"')
    double = publish_installer(world, source=f'[source.installer]\nrun = ["/VERYSILENT", "{escaped}", "/DIR=$Stage"]\n')

    result = world.one("install", "gimp")

    assert not result.ok and result.error["code"] == "installer-failed" and double.calls == []
    assert not (world.user / "gimp" / "1.0.0" / "App").exists()


@pytest.mark.parametrize("argument", ["/DIR=${Stage}2", "/DIR=${Stage}-evil", "/LOG=${Stage}x\\y", "/DIR=${Stage}:", "/DIR=${Stage}~1"])
def test_a_value_that_only_starts_with_the_stage_path_is_not_inside_it(tmp_path: Path, argument: str) -> None:
    """`<stage>2` and `<stage>-evil` are sibling folders: the prefix must end at a separator (the braced form can append text)."""
    with pytest.raises(InstallerError):
        expand_arguments([argument], tmp_path / "work" / "App")


@pytest.mark.parametrize(
    "argument",
    ["/VERYSILENT", "/NORESTART", "/DIR=$Stage", '/DIR="$Stage"', "/DIR=$Stage\\sub", "/LOG=install.log", "/MERGETASKS=!desktopicon", "$$HOME"],
)
def test_ordinary_arguments_and_paths_inside_the_stage_are_accepted(tmp_path: Path, argument: str) -> None:
    """Flags, plain file names and absolute paths inside the stage pass; `$Stage` expands to the stage."""
    stage = tmp_path / "work" / "App"

    [expanded] = expand_arguments([argument], stage)

    assert "$Stage" not in expanded and (str(stage) in expanded) == ("Stage" in argument)


def fetched_for(path: Path, name: str = SETUP, decision: str = "verified") -> FetchedArtifact:
    """Return a download of the file *path* named *name*, with the checksum *decision* (verified by default)."""
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    download = Download(path, len(data), digest, f"{BASE_URL}/{name}", name, False, False)
    return FetchedArtifact(download, ChecksumRecord(decision, f"{BASE_URL}/{name}", f"{BASE_URL}/{name}", digest, len(data)))


def direct_world(tmp_path: Path, **kwargs) -> tuple[World, Path, Path, Path]:
    """Return a world, a cached installer file, a work folder and a stage for a direct `run_installer` call."""
    world = World(tmp_path, **kwargs)
    cache = tmp_path / "cache"
    cache.mkdir()
    cached = cache / "download.bin"
    cached.write_bytes(b"MZ pretend installer")
    work = tmp_path / "work"
    work.mkdir()
    return world, cached, work, work / "App"


def test_an_elevated_run_refuses_an_installer_path_that_is_not_admin_only(tmp_path: Path) -> None:
    """In an elevated run the folder the installer is copied to must be admin-only, judged before it starts."""
    world, cached, work, stage = direct_world(tmp_path, elevated=True)
    double = InstallerDouble()
    world.fake.processes[SETUP.lower()] = double
    world.fake.untrusted_dirs = {Path(os.path.abspath(work / "installer"))}

    with pytest.raises(UntrustedLocationError):
        run_installer(world.engine, fetched_for(cached), ["/DIR=$Stage"], stage, work, (), "gimp", "1.0.0")

    assert double.calls == []


def test_a_normal_run_does_not_judge_the_folder(tmp_path: Path) -> None:
    """The admin-only rule belongs to elevated runs: the same untrusted folder is fine for a normal one."""
    world, cached, work, stage = direct_world(tmp_path)
    double = InstallerDouble()
    world.fake.processes[SETUP.lower()] = double
    world.fake.untrusted_dirs = {Path(os.path.abspath(work / "installer"))}

    run_installer(world.engine, fetched_for(cached), ["/DIR=$Stage"], stage, work, (), "gimp", "1.0.0")

    assert len(double.calls) == 1


@pytest.mark.parametrize("linked", [True, False], ids=["hard-link", "no-link-possible"])
def test_nobody_can_change_a_downloaded_installer_while_it_runs(world: World, monkeypatch: pytest.MonkeyPatch, linked: bool) -> None:
    """It is the file that was verified, under its own name; neither that name nor the one in the download cache can be written to."""
    double, install = publish_installer(world), world.fake.processes[SETUP.lower()]
    if not linked:
        monkeypatch.setattr("os.link", lambda *_, **__: (_ for _ in ()).throw(OSError("other drive")))

    def _attack(call: Any) -> Any:
        """Try to change the installer under both names, then install."""
        [cached] = (world.user / ".gupkg" / "cache").glob("*.file")
        for name in (cached, *([Path(call.argv[0])] if linked else [])):
            with pytest.raises(PermissionError):
                name.write_bytes(b"MZ something else entirely")
        return install(call)

    world.fake.processes[SETUP.lower()] = _attack

    result = world.one("install", "gimp")

    assert result.ok and len(double.calls) == 1, result.error


def test_a_file_that_cannot_be_linked_and_changed_since_is_not_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its copy is compared while it is made."""
    world, cached, work, stage = direct_world(tmp_path)
    double = InstallerDouble()
    world.fake.processes[SETUP.lower()] = double
    fetched = fetched_for(cached)
    cached.write_bytes(b"MZ something else entirely")
    monkeypatch.setattr("os.link", lambda *_, **__: (_ for _ in ()).throw(OSError("other drive")))

    with pytest.raises(InstallerError, match="changed after it was verified"):
        run_installer(world.engine, fetched, ["/DIR=$Stage"], stage, work, (), "gimp", "1.0.0")

    assert double.calls == []


def test_an_artifact_that_is_not_an_exe_is_refused(tmp_path: Path) -> None:
    """Only a downloaded .exe is run; a zip or msi named in an installer step is refused."""
    world, cached, work, stage = direct_world(tmp_path)

    with pytest.raises(InstallerError, match="not an .exe"):
        run_installer(world.engine, fetched_for(cached, "tool.zip"), ["/DIR=$Stage"], stage, work, (), "gimp", "1.0.0")


def test_a_sandbox_without_a_double_reports_needs_a_real_run(world: World) -> None:
    """Under the fake machine an installer with no process double is not started: the result says `needs-real-run`."""
    publish_installer(world)
    world.fake.processes.clear()

    result = world.one("install", "gimp")

    assert not result.ok and result.error["code"] == "needs-real-run" and not (world.user / "gimp" / "1.0.0" / "App").exists()


@pytest.mark.parametrize("decision", ["skipped-cli", "skipped-setting", "user-approved", "origin-not-verified"])
@pytest.mark.parametrize("elevated", [False, True], ids=["user", "elevated"])
def test_an_installer_never_runs_from_a_download_that_was_not_verified(tmp_path: Path, decision: str, elevated: bool) -> None:
    """Every skip decision (and an unverified origin) is refused by `run_installer`, in user and elevated runs; nothing starts."""
    world, cached, work, stage = direct_world(tmp_path, elevated=elevated)
    double = InstallerDouble()
    world.fake.processes[SETUP.lower()] = double

    with pytest.raises(InstallerError, match="no verified sha256") as raised:
        run_installer(world.engine, fetched_for(cached, decision=decision), ["/DIR=$Stage"], stage, work, (), "gimp", "1.0.0")

    assert "gupkg pkg pin" in str(raised.value) and SETUP in str(raised.value) and double.calls == [] and not (work / "installer").exists()


@pytest.mark.parametrize("decision", ["verified", "registry-fingerprint"])
def test_a_verified_download_still_runs(tmp_path: Path, decision: str) -> None:
    """A checked hash (or a matching registry fingerprint) is what an installer needs."""
    world, cached, work, stage = direct_world(tmp_path)
    double = InstallerDouble()
    world.fake.processes[SETUP.lower()] = double
    fetched = fetched_for(cached, decision="verified")
    if decision == "registry-fingerprint":
        fetched = FetchedArtifact(fetched.download, ChecksumRecord(decision, registry="main", observed_sha256=fetched.record.observed_sha256))

    run_installer(world.engine, fetched, ["/DIR=$Stage"], stage, work, (), "gimp", "1.0.0")

    assert len(double.calls) == 1


@pytest.mark.parametrize("elevated", [False, True], ids=["user", "elevated"])
def test_an_unpinned_installer_is_refused_before_any_download_even_with_skip_checksum(tmp_path: Path, elevated: bool) -> None:
    """The plan refuses a version that pins no sha256, because --skip-checksum is for archives only, and nothing is fetched or run."""
    world = World(tmp_path, elevated=elevated)
    mode = "system" if elevated else "user"
    double = publish_installer(world, pinned=False, mode=mode)
    world.fake.fetch_log.clear()

    result = world.one("install", "gimp", skip=parse_skip_flag(""))

    assert not result.ok and result.exit_code == 2 and "gupkg pkg pin" in result.error["message"]
    assert double.calls == [] and world.fake.fetch_log == [] and world.fake.process_log == []


def test_an_update_refuses_an_unpinned_installer_before_the_download(world: World) -> None:
    """A tracker that discovers no checksum for an installer version leaves it unpopulated: the installer is neither fetched nor run."""
    publish_installer(world, version="1.0.0")
    assert world.one("install", "gimp").ok
    world.tracker("gimp", tables=RUN, suffix="exe", checksum=False)
    world.announce("gimp", "1.1.0", suffix="exe", sidecar=False)
    double = InstallerDouble()
    world.fake.processes["gimp-1.1.0.exe"] = double
    world.fake.fetch_log.clear()

    result = world.one("update", "gimp", download_only=True, skip=parse_skip_flag(""))

    assert not result.ok and result.error["code"] == "installer-failed" and double.calls == []
    assert not any(url.endswith("gimp-1.1.0.exe") for url in world.fake.fetch_log)


def test_an_elevated_installer_gets_only_admin_only_folders_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The process PATH can hold the user's own folders; the elevated child gets the admin-only ones only."""
    trusted, writable = tmp_path / "windows" / "system32", tmp_path / "users" / "me" / "bin"
    trusted.mkdir(parents=True)
    writable.mkdir(parents=True)
    monkeypatch.setenv("PATH", os.pathsep.join([str(writable), str(trusted)]))
    world, cached, work, stage = direct_world(tmp_path, elevated=True, untrusted={writable})
    double = InstallerDouble()
    world.fake.processes[SETUP.lower()] = double

    run_installer(world.engine, fetched_for(cached), ["/DIR=$Stage"], stage, work, (), "gimp", "1.0.0")

    [call] = double.calls
    assert call.env["PATH"] == str(trusted)


def test_a_normal_installer_keeps_the_process_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only an elevated run narrows PATH."""
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    monkeypatch.setenv("PATH", os.pathsep.join([str(first), str(second)]))
    world, cached, work, stage = direct_world(tmp_path, untrusted={first})
    double = InstallerDouble()
    world.fake.processes[SETUP.lower()] = double

    run_installer(world.engine, fetched_for(cached), ["/DIR=$Stage"], stage, work, (), "gimp", "1.0.0")

    assert double.calls[0].env["PATH"] == os.pathsep.join([str(first), str(second)])


def install_with_warnings(world: World) -> tuple[object, list[str]]:
    """Install gimp and return the result and the texts of the warnings."""
    texts: list[str] = []

    class Collect:
        """Keep the warnings."""

        def handle(self, event: object) -> None:
            """Keep the text of one warning."""
            if isinstance(event, Warning):
                texts.append(event.text)

    with use_reporter(Collect()):
        result = world.one("install", "gimp")
    return result, texts


# What an installer leaves in the list of installed apps.
ENTRY = Trace("program", "HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\Gimp_is1")

# A variable that is there before and that the installer changes.
VARIABLE = Trace("environment", "HKCU:\\Environment\\Path")


class Littering(InstallerDouble):
    """Play an installer that also makes a shortcut and an entry in the list of installed apps, and changes a variable."""

    def __init__(self, world: World, **options) -> None:
        super().__init__(**options)
        self.world = world
        self.link, self.foreign = world.base / "Desktop" / "Gimp.lnk", world.base / "Desktop" / "Shop.lnk"
        world.fake.traces[VARIABLE] = "C:\\Windows"

    def __call__(self, call) -> ProcessResult:
        """Litter, then install."""
        stage = next(part for part in call.argv if part.startswith("/DIR="))[len("/DIR="):]
        self.world.fake.write_shortcut(self.link, ShortcutSpec(f"{stage}\\gimp.exe"))
        self.world.fake.write_shortcut(self.foreign, ShortcutSpec("C:\\Shop\\shop.exe"))
        self.world.fake.traces[ENTRY] = "GIMP 1.0"
        self.world.fake.traces[VARIABLE] = "C:\\Windows;C:\\secret"
        return super().__call__(call)


def test_changes_outside_the_app_are_noticed(world: World) -> None:
    """A shortcut into the stage would lead nowhere and is deleted; every other change stays and is named in a warning."""
    world.fake.traces[Trace("folder", "C:\\Old")] = ""
    double = publish_installer(world, double=Littering(world))

    result, texts = install_with_warnings(world)

    assert result.ok and double.link not in world.fake.shortcuts() and double.foreign in world.fake.shortcuts()
    [report] = [text for text in texts if "changed while the installer" in text]
    assert "HKCU:\\Environment\\Path" in report and "secret" not in report
    assert "Gimp_is1 (GIMP 1.0)" in report and "Shop.lnk" in report and "Old" not in report and "Gimp.lnk" not in report


@pytest.mark.parametrize("returncode", [pytest.param(0, id="succeeds"), pytest.param(3, id="fails")])
def test_the_cleanup_script_gets_the_changes_and_what_it_undoes_is_not_reported(world: World, returncode: int) -> None:
    """It runs after a failed installer too, because that leaves things behind as well."""
    # Arrange: a package whose cleanup script undoes everything that it is told of.
    publish_installer(world, double=Littering(world, returncode=returncode), source=RUN + 'cleanup = "pkg.local/cleanup.ps1"\n')
    script = world.user / "gimp" / "1.0.0" / "pkg.local" / "cleanup.ps1"
    script.parent.mkdir()
    script.write_text("# played by the double", encoding="utf-8")
    seen: list[dict] = []

    def _clean(call) -> ProcessResult:
        """Undo every change."""
        seen.append(json.loads(call.input_text)["options"])
        for change in seen[-1]["changes"]:
            world.fake.traces.pop(Trace(change["kind"], change["where"]), None)
            if not change["new"]:
                world.fake.traces[VARIABLE] = "C:\\Windows"
            if change["kind"] == "shortcut":
                world.fake.delete_shortcut(Path(change["where"]))
        return ProcessResult(0, "")

    world.fake.processes["cleanup.ps1"] = _clean

    # Act.
    result, texts = install_with_warnings(world)

    # Assert: it knew how the installer ended and what changed, and nothing is left to report.
    assert result.ok == (returncode == 0)
    [report] = seen
    assert report["succeeded"] == (returncode == 0)
    assert {"kind": "program", "where": ENTRY.where, "detail": "GIMP 1.0", "new": True} in report["changes"]
    assert {"kind": "environment", "where": VARIABLE.where, "detail": "C:\\Windows;C:\\secret", "new": False} in report["changes"]
    assert not any("changed while the installer" in text for text in texts)


def test_an_installer_that_needs_administrator_rights_is_explained(world: World) -> None:
    """Windows only gives a number, and gupkg never elevates itself."""
    publish_installer(world)

    def _refuse(call) -> ProcessResult:
        """Fail as Windows does."""
        raise OSError(22, "The requested operation requires elevation", None, 740)

    world.fake.processes[SETUP] = _refuse

    result = world.one("install", "gimp")

    assert not result.ok and "administrator rights" in result.error["message"]


def test_a_python_cleanup_script_that_fails_is_a_warning(world: World) -> None:
    """The program is complete, so it is installed; the user reads what the script said and what is left."""
    publish_installer(world, double=Littering(world), source=RUN + 'cleanup = "pkg.local/cleanup.py"\n')
    script = world.user / "gimp" / "1.0.0" / "pkg.local" / "cleanup.py"
    script.parent.mkdir()
    script.write_text(
        "PKG_MODULE_API = 2\n\n\ndef cleanup(ctx):\n    raise RuntimeError(str(len(ctx.options['changes'])) + ' are too many')\n", encoding="utf-8",
    )

    result, texts = install_with_warnings(world)

    assert result.ok, result.error
    assert any("3 are too many" in text for text in texts) and any("Gimp_is1" in text for text in texts)


def publish_local(world: World) -> tuple[InstallerDouble, Path]:
    """Publish gimp from an installer on a drive that has a data file beside it; return the installer's double and the drive."""
    drive = world.base / "drive with space"
    drive.mkdir()
    (drive / SETUP).write_bytes(b"MZ setup")
    (drive / "setup-1.bin").write_bytes(b"data")
    url = (drive / SETUP).as_uri()
    world.fake.add_url(url, b"MZ setup")
    folder = world.user / "gimp" / "1.0.0"
    folder.mkdir(parents=True)
    source = RUN + f'files = {{ "setup-1.bin" = "{hashlib.sha256(b"data").hexdigest()}" }}\ntimeout_minutes = 90\n'
    (folder / "pkg.toml").write_text(pkg_text(url, sha256=hashlib.sha256(b"MZ setup").hexdigest(), source=source), encoding="utf-8")
    double = InstallerDouble()
    world.fake.processes[SETUP] = double
    return double, drive


def test_an_installer_with_data_files_runs_beside_them(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Tens of gigabytes are not copied first; the longer limit of the package applies."""
    double, drive = publish_local(world)
    limits: list[float | None] = []
    real = world.fake.run
    monkeypatch.setattr(world.fake, "run", lambda *args, **options: (limits.append(options.get("timeout")), real(*args, **options))[1])

    result = world.one("install", "gimp")

    assert result.ok, result.error
    assert double.calls[0].argv[0] == str(drive / SETUP) and limits == [90 * 60]


@pytest.mark.parametrize("fault", ["changed", "missing"], ids=["changed", "missing"])
def test_a_data_file_that_is_not_the_pinned_one_stops_the_install(world: World, fault: str) -> None:
    """Its contents are installed too, so it is held to its hash like the installer."""
    double, drive = publish_local(world)
    if fault == "changed":
        (drive / "setup-1.bin").write_bytes(b"other")
    else:
        (drive / "setup-1.bin").unlink()

    result = world.one("install", "gimp")

    assert not result.ok and "setup-1.bin" in result.error["message"] and double.calls == []


@pytest.mark.parametrize(("line", "where"), [
    pytest.param('files = { "a.bin" = "12" }', "files.a.bin", id="bad-hash"),
    pytest.param(f'files = {{ "../a.bin" = "{"0" * 64}" }}', "'../a.bin'", id="outside"),
    pytest.param(f'files = {{ "a.bin" = "{"0" * 64}" }}', "needs file", id="not-local"),
    pytest.param("timeout_minutes = 0", "timeout_minutes", id="no-time"),
    pytest.param("timeout_minutes = 1201", "timeout_minutes", id="too-long"),
    pytest.param('cleanup = "C:/x.ps1"', "source.installer.cleanup", id="script-elsewhere"),
])
def test_a_wrong_installer_table_is_refused(world: World, line: str, where: str) -> None:
    """The message names the key, and the installer is not started."""
    double = publish_installer(world, source=RUN + line + "\n")

    result = world.one("install", "gimp")

    assert not result.ok and where in result.error["message"] and double.calls == []


def test_only_folders_around_a_deleted_shortcut_are_deleted(world: World, tmp_path: Path) -> None:
    """A new folder that is empty may be the user's own, made while a long installation ran."""
    # Arrange: the installer makes a group with a shortcut, and the user makes a folder.
    group, own = tmp_path / "Menu" / "Gimp", tmp_path / "Menu" / "My folder"
    double = publish_installer(world)

    def _install(call) -> ProcessResult:
        """Install, and make both folders."""
        group.mkdir(parents=True)
        own.mkdir()
        for folder in (group, own):
            world.fake.traces[Trace("shortcut", str(folder))] = ""
        stage = next(part for part in call.argv if part.startswith("/DIR="))[len("/DIR="):]
        world.fake.write_shortcut(group / "Gimp.lnk", ShortcutSpec(f"{stage}\\gimp.exe"))
        return double(call)

    world.fake.processes[SETUP] = _install

    # Act.
    assert world.one("install", "gimp").ok

    # Assert.
    assert not group.exists() and own.is_dir()


def test_a_look_that_fails_does_not_hide_how_the_installer_ended(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The user needs the reason of the installer; that the changes are unknown is a warning."""
    double = publish_installer(world, double=InstallerDouble(timeout=True))
    real = world.fake.footprint

    def _footprint() -> dict[Trace, str]:
        """Fail once the installer has run."""
        if double.calls:
            raise OSError("unreadable")
        return real()

    monkeypatch.setattr(world.fake, "footprint", _footprint)

    result, texts = install_with_warnings(world)

    assert not result.ok and "did not finish" in result.error["message"]
    assert any("unreadable" in text for text in texts)


def test_an_elevated_run_checks_and_runs_copies_of_the_data_files(tmp_path: Path) -> None:
    """The originals stay on a drive where a standard user could exchange them after the check, so they are not what runs."""
    world, cached, work, stage = direct_world(tmp_path, elevated=True)
    double = InstallerDouble()
    world.fake.processes[SETUP.lower()] = double
    drive = tmp_path / "drive"
    drive.mkdir()
    (drive / "setup-1.bin").write_bytes(b"data")

    run_installer(
        world.engine, fetched_for(cached), ["/DIR=$Stage"], stage, work, (), "gimp", "1.0.0",
        beside=InPlace((drive / SETUP, drive / "setup-1.bin"), "standard users can change it"),
        files={"setup-1.bin": hashlib.sha256(b"data").hexdigest()},
    )

    assert Path(double.calls[0].argv[0]) == work / "installer" / SETUP
    assert (work / "installer" / "setup-1.bin").read_bytes() == b"data"
