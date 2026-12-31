"""Cover how the files of the versions in a root are kept: ``App.7z``, the file log ``App.files``, ``persist`` and going back.

Behaviour covered: an old version is packed in place and comes back without the vendor, with the package's data; of two copies only
the one that is not needed goes, and only when the other is good, whatever a stopped run left behind; an ``App`` that differs from
its log, is in use, or cannot be fetched again is never deleted; the log of an older gupkg's version is made from its receipt only when
that still agrees; data is moved out of ``App`` without ever being in fewer than one place; ``update`` does not return to a version
that the user went back from.

Real: the engine, real folders and, in the ``process`` tests, the bundled 7-Zip. Mocked: ``FakeSystem``.
Out of scope: packing into a store (``test_cli_pack.py``) and archives as large as a game.
"""

from __future__ import annotations

import _winapi
import json
import os
import shutil
import stat
from contextlib import suppress
from pathlib import Path

import pytest

from gupkg.engine import fingerprint, lifecycle
from gupkg.engine.filelog import FileLogError, compare_app, read_log, scan_app, write_log
from gupkg.engine.fingerprint import aggregate_digest, app_files
from gupkg.engine.packed import progress_bar
from gupkg.engine.receipts import update_receipt
from gupkg.model.plan import PackageResult, Request
from gupkg.report.console import PlainFormatter
from gupkg.report.events import Progress, use_reporter
from tests.support.engine import World, current


def do(world: World, operation: str, selector: str, **options) -> PackageResult:
    """Run one request of any operation and return its result."""
    return lifecycle.run_batch(world.engine, [Request(operation, selector, **options)]).results[0]


def two_versions(world: World, **options) -> Path:
    """Install ``tool`` 1.0, update it to 2.0, and return the package root."""
    world.publish("tool", "1.0", **options)
    assert do(world, "install", "tool").ok
    world.publish("tool", "2.0", **options)
    assert do(world, "update", "tool@2.0").ok
    return world.user / "tool"


def forms(folder: Path) -> str:
    """Return which copies of its files a version folder has."""
    return "+".join(name for name in ("App", "App.7z") if (folder / name).exists() or (folder / "src" / name).exists())


# ---------------------------------------------------------------------------
# Packed versions, with the real 7-Zip
# ---------------------------------------------------------------------------


@pytest.mark.process
def test_an_old_version_is_packed_in_place_and_comes_back_without_the_vendor(world: World) -> None:
    """Pack 1.0, go back to it offline: the program is the old one, the data is today's, and the archive is gone."""
    # Arrange: a program whose log folder and settings file are data; the vendor then disappears.
    package = two_versions(world, members={"app.exe": "MZ", "sub/lib ü.dll": "lib", "saves/first.txt": "vendor's"})
    assert do(world, "persist", "tool", paths=("saves",)).ok
    (package / "2.0" / "App" / "saves" / "game.sav").write_text("mine", encoding="utf-8")
    definition = (package / "1.0" / "pkg.toml").read_bytes()
    world.fake.urls.clear()

    # Act: pack every old version, then switch back.
    packed = do(world, "pack", "tool")
    after_pack = forms(package / "1.0"), forms(package / "2.0")
    back = do(world, "switch", "tool", version="1.0")

    # Assert: only the old version changed its form, its definition did not, and going back used the archive up.
    assert packed.ok and packed.details["packed"] == ["1.0"] and after_pack == ("App.7z", "App")
    assert back.ok and current(package) == "1.0" and forms(package / "1.0") == "App" and "packed copy is gone" in back.details["note"]
    assert (package / "1.0" / "App" / "sub" / "lib ü.dll").read_text(encoding="utf-8") == "lib"
    assert (package / "1.0" / "App" / "saves" / "game.sav").read_text(encoding="utf-8") == "mine"
    assert (package / "1.0" / "pkg.toml").read_bytes() == definition
    assert do(world, "verify", "tool", full=True).ok and not list((package / ".gupkg" / "work").iterdir())


@pytest.mark.process
def test_cleanup_ends_what_a_stopped_run_left_and_never_deletes_the_last_good_copy(world: World) -> None:
    """Of two good copies the one that is not needed goes; a damaged archive goes before a good App; a changed App stays."""
    package = two_versions(world)
    old, new = package / "1.0", package / "2.0"
    assert do(world, "pack", "tool").ok
    archive = (old / "src" / "App.7z").read_bytes()

    # Stopped after the archive was made and before App was deleted: the old version keeps the archive.
    (old / "App").mkdir()
    (old / "App" / "app.exe").write_bytes(b"tool 1.0\n")
    assert do(world, "cleanup", "tool").details["apps"] == ["1.0"] and forms(old) == "App.7z"

    # Stopped after activating: the active version keeps App.
    assert do(world, "switch", "tool", version="1.0").ok
    (old / "src").mkdir(exist_ok=True)
    (old / "src" / "App.7z").write_bytes(archive)
    assert do(world, "cleanup", "tool").details["archives"] == ["1.0"] and forms(old) == "App"

    # The archive is damaged: it goes, and App of the old version stays though it is not needed.
    assert do(world, "switch", "tool", version="2.0").ok
    (old / "src").mkdir(exist_ok=True)
    (old / "src" / "App.7z").write_bytes(archive[:-20] + b"x" * 20)
    assert do(world, "cleanup", "tool", keep=1).details["archives"] == ["1.0"] and forms(old) == "App"

    # App of the old version was changed: nobody but the user knows which copy is right.
    (old / "src").mkdir(exist_ok=True)
    (old / "src" / "App.7z").write_bytes(archive)
    (old / "App" / "app.exe").write_text("modded", encoding="utf-8")
    kept = do(world, "cleanup", "tool", keep=0)
    assert forms(old) == "App+App.7z" and "changed: app.exe" in kept.warnings[0] and forms(new) == "App"


@pytest.mark.process
@pytest.mark.parametrize("needs", ["switch", "fix"], ids=["switch-to-damaged", "fix-from-archive"])
def test_a_damaged_archive_changes_nothing_and_a_good_one_repairs_a_changed_app(world: World, needs: str) -> None:
    """A damaged archive never becomes the active version; `verify --fix` takes changed files from a good one."""
    package = two_versions(world)
    assert do(world, "pack", "tool").ok
    archive = package / "1.0" / "src" / "App.7z"
    if needs == "switch":
        archive.parent.mkdir(exist_ok=True)
        archive.write_bytes(archive.read_bytes()[:-20] + b"x" * 20)
        result = do(world, "switch", "tool", version="1.0")
        assert not result.ok and current(package) == "2.0" and forms(package / "1.0") == "App.7z" and do(world, "verify", "tool").ok
        return

    # Active, with the archive still beside it, and a file that went bad.
    content = archive.read_bytes()
    assert do(world, "switch", "tool", version="1.0").ok
    archive.parent.mkdir(exist_ok=True)
    archive.write_bytes(content)
    (package / "1.0" / "App" / "app.exe").write_text("damaged", encoding="utf-8")
    assert not do(world, "verify", "tool").ok
    assert do(world, "verify", "tool", fix=True).ok and (package / "1.0" / "App" / "app.exe").read_text(encoding="utf-8") == "tool 1.0\n"
    assert [path.read_text(encoding="utf-8") for path in (package / ".gupkg" / "replaced").rglob("app.exe")] == ["damaged"]


@pytest.mark.process
def test_an_intact_archive_with_other_files_than_the_log_is_not_activated(world: World) -> None:
    """7-Zip finds nothing wrong with an archive of other files; the comparison with the log does."""
    # Arrange: keep the archive of the first files, then make other files the right ones and pack those.
    package = two_versions(world)
    archive, program = package / "1.0" / "src" / "App.7z", package / "1.0" / "App" / "app.exe"
    assert do(world, "pack", "tool").ok
    first = archive.read_bytes()
    assert do(world, "switch", "tool", version="1.0").ok
    program.write_text("patched", encoding="utf-8")
    assert do(world, "accept", "tool@1.0").ok
    assert do(world, "switch", "tool", version="2.0").ok and do(world, "pack", "tool").ok

    # Act: the earlier, intact archive takes the place of the right one.
    archive.parent.mkdir(exist_ok=True)
    archive.write_bytes(first)
    result = do(world, "switch", "tool", version="1.0")

    # Assert
    assert not result.ok and "does not hold the files that were packed" in result.error["message"]
    assert current(package) == "2.0" and forms(package / "1.0") == "App.7z"


@pytest.mark.process
def test_pack_refuses_a_changed_app_and_what_must_stay_as_it_is(world: World) -> None:
    """A changed old App is not packed until the user accepts it; the active version and gupkg itself never are."""
    package = two_versions(world)
    (package / "1.0" / "App" / "mod.dll").write_text("mod", encoding="utf-8")

    refused, active = do(world, "pack", "tool"), do(world, "pack", "tool@2.0")

    assert refused.exit_code == 3 and "added: mod.dll" in refused.error["message"] and "pkg accept tool@1.0" in refused.error["message"]
    assert not active.ok and "active" in active.error["message"] and forms(package / "1.0") == "App"
    assert do(world, "accept", "tool@1.0").ok and do(world, "pack", "tool").ok and forms(package / "1.0") == "App.7z"
    assert do(world, "switch", "tool", version="1.0").ok and (package / "1.0" / "App" / "mod.dll").is_file()


@pytest.mark.process
def test_a_shipped_version_with_only_its_archive_is_valid_and_counts_as_here(world: World) -> None:
    """An adopted game has no address: packed, it is neither invalid nor missing, and a purge names it as lost."""
    world.publish_shipped("game", "1.0")
    assert do(world, "install", "game").ok
    world.publish_shipped("game", "2.0")
    assert do(world, "update", "game@2.0").ok and do(world, "pack", "game").ok

    purge = do(world, "uninstall", "game", purge=True)

    assert "1.0" in purge.error["message"] and "lost for good" in purge.error["message"]
    assert do(world, "switch", "game", version="1.0").ok and do(world, "verify", "game").ok


# ---------------------------------------------------------------------------
# What cleanup keeps, the file log
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("case", "reason"),
    [
        pytest.param("changed", "changed: app.exe", id="changed-file"),
        pytest.param("no-log", "no file log", id="no-log"),
        pytest.param("no-hash", "no checksum", id="no-checksum"),
        pytest.param("in-use", "in use", id="in-use"),
        pytest.param("nothing", None, id="unchanged"),
    ],
)
def test_cleanup_deletes_an_old_app_only_when_it_is_unused_and_can_come_back(world: World, case: str, reason: str | None) -> None:
    """Each fault keeps the whole App and is named; without one the App goes."""
    package = two_versions(world, hashed=case != "no-hash", members={"app.exe": "MZ", "lib/a.dll": "a"})
    app = package / "1.0" / "App"
    if case == "changed":
        (app / "app.exe").write_text("other", encoding="utf-8")
    if case == "no-log":
        (package / "1.0" / "App.files").unlink()
    # A running program lets others read its file and nobody write it.
    share_read = 1
    handle = _winapi.CreateFile(str(app / "app.exe"), _winapi.GENERIC_READ, share_read, 0, _winapi.OPEN_EXISTING, 0, 0) if case == "in-use" else None
    try:
        result = do(world, "cleanup", "tool", keep=0)
    finally:
        if handle is not None:
            _winapi.CloseHandle(handle)

    if reason is None:
        assert result.details["apps"] == ["1.0"] and not app.exists()
    else:
        assert reason in str(result.details["kept"]) and (app / "app.exe").is_file() and (app / "lib" / "a.dll").is_file()


@pytest.mark.unit
@pytest.mark.parametrize("recorded", ["list", "digest"], ids=["file-list", "one-digest"])
@pytest.mark.parametrize("changed", [False, True], ids=["unchanged", "changed"])
def test_a_version_of_an_older_gupkg_gets_a_log_only_when_its_receipt_still_agrees(world: World, recorded: str, changed: bool) -> None:
    """The first verify writes the log of an unchanged App; a changed one is reported and never becomes the reference."""
    # Arrange: the state that an older gupkg leaves: hashes in the receipt and no App.files.
    world.publish("tool", "1.0")
    assert do(world, "install", "tool").ok
    folder = world.user / "tool" / "1.0"
    files = app_files(folder / "App")
    section = {"recorded": True, "count": len(files), "fingerprint": aggregate_digest(files)}
    update_receipt(world.user / "tool", "1.0", {"app": {**section, **({"files": files} if recorded == "list" else {"files_omitted": True})}})
    (folder / "App.files").unlink()
    if changed:
        (folder / "App" / "app.exe").write_text("changed", encoding="utf-8")

    results = [do(world, "verify", "tool"), do(world, "install", "tool"), do(world, "verify", "tool")]

    assert [item.ok for item in results] == [not changed, True, not changed]
    assert (folder / "App.files").is_file() is not changed


@pytest.mark.unit
def test_verify_compares_the_files_even_where_it_may_not_write_the_log(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A standard user may read a system root only: verify still judges its App, and leaves the log to a run that may write it."""
    # Arrange: the state that an older gupkg leaves, in a folder that refuses new files.
    world.publish("tool", "1.0")
    assert do(world, "install", "tool").ok
    folder = world.user / "tool" / "1.0"
    files = app_files(folder / "App")
    update_receipt(world.user / "tool", "1.0", {"app": {"recorded": True, "count": len(files), "fingerprint": aggregate_digest(files), "files": files}})
    (folder / "App.files").unlink()

    def refuse(*_args: object) -> None:
        """Refuse like Windows does."""
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr("gupkg.engine.filelog.write_bytes_atomic", refuse)

    unchanged = do(world, "verify", "tool")
    (folder / "App" / "app.exe").write_text("changed", encoding="utf-8")
    changed = do(world, "verify", "tool")

    assert unchanged.ok and not changed.ok and "app.exe" in changed.error["message"]


@pytest.mark.unit
def test_the_quick_check_trusts_size_and_time_and_the_full_one_reads_every_file(world: World) -> None:
    """A change that keeps size and time is found by `verify --files` only, which shows that the quick check does not read the file."""
    world.publish("tool", "1.0", members={"app.exe": "aaaa", "b.dll": "bbbb"})
    assert do(world, "install", "tool").ok
    app = world.user / "tool" / "1.0" / "App"
    times = os.stat(app / "app.exe")
    (app / "app.exe").write_text("cccc", encoding="utf-8")
    os.utime(app / "app.exe", ns=(times.st_atime_ns, times.st_mtime_ns))

    quick = do(world, "verify", "tool")
    full = do(world, "verify", "tool", full=True)

    assert quick.ok and not full.ok and "app.exe" in full.error["message"]


@pytest.mark.unit
def test_the_log_keeps_every_name_that_windows_allows(tmp_path: Path) -> None:
    """Spaces, a line separator and text that is no valid Unicode survive; a log that is cut off is an error, not a shorter log."""
    app = tmp_path / "App"
    app.mkdir()
    for name in (" a  b.txt", "line\u2028sep.txt", "half\ud800.txt", "empty"):
        (app / name).write_bytes(b"" if name == "empty" else name.encode("utf-8", "surrogatepass"))

    write_log(tmp_path, scan_app(app))
    log = read_log(tmp_path)
    (tmp_path / "App.files").write_bytes((tmp_path / "App.files").read_bytes()[:-9])

    assert log == scan_app(app) and not compare_app(app, log, full=True)
    with pytest.raises(FileLogError):
        read_log(tmp_path)


@pytest.mark.unit
def test_a_self_updating_program_is_never_reported_as_changed(world: World) -> None:
    """A version named `-autoupdate` replaces its own files by design."""
    world.publish("fox", "1.0-autoupdate")
    assert do(world, "install", "fox").ok
    (world.user / "fox" / "1.0-autoupdate" / "App" / "app.exe").write_text("updated itself", encoding="utf-8")

    assert do(world, "verify", "fox", full=True).ok


@pytest.mark.unit
def test_a_refresh_keeps_the_files_that_only_the_old_app_had(world: World) -> None:
    """Files that were added or changed are put aside; the rest of the old App goes."""
    world.publish("tool", "1.0", members={"app.exe": "MZ", "b.dll": "b"})
    assert do(world, "install", "tool").ok
    package = world.user / "tool"
    (package / "1.0" / "App" / "save" / "deep").mkdir(parents=True)
    (package / "1.0" / "App" / "save" / "deep" / "game.sav").write_text("mine", encoding="utf-8")

    assert do(world, "install", "tool", refresh=True).ok

    kept = [path for path in (package / ".gupkg" / "replaced").rglob("*") if path.is_file()]
    assert [path.read_text(encoding="utf-8") for path in kept] == ["mine"] and do(world, "verify", "tool").ok


# ---------------------------------------------------------------------------
# Progress of reading a large App
# ---------------------------------------------------------------------------


class _Seen:
    """Collect the progress events of a run."""

    def __init__(self) -> None:
        self.events: list[Progress] = []

    def handle(self, event: object) -> None:
        """Remember *event* when it is progress."""
        if isinstance(event, Progress):
            self.events.append(event)


@pytest.mark.unit
def test_reading_a_large_app_reports_what_is_done_and_how_far_it_is(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The first install of a shipped App and a full verify count files, then bytes, and each report ends exactly once."""
    monkeypatch.setattr(fingerprint, "SILENT_SECONDS", 0.0)
    monkeypatch.setattr(fingerprint, "INTERVAL_SECONDS", 0.0)
    world.publish_shipped("game", "1.0", files={"game.exe": "MZ", "data/a.pak": "a" * 100})

    for operation, options, task in (("install", {}, "recording checksums"), ("verify", {"full": True}, "checking files")):
        seen = _Seen()
        with use_reporter(seen):
            assert do(world, operation, "game", **options).ok

        assert {"listing files", task} <= {event.task for event in seen.events}
        reading = [event for event in seen.events if event.task == task]
        assert reading[0].done < 102 and [event.done for event in reading if event.done >= event.total] == [102]


@pytest.mark.unit
def test_short_work_is_silent_and_a_file_that_grew_does_not_end_the_report(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing is shown for work of a moment; more than the expected bytes never look like the end before the end."""
    seen = _Seen()
    with use_reporter(seen):
        quick = fingerprint.WorkProgress("quick", 10)
        quick.add(10)
        quick.finish()
        monkeypatch.setattr(fingerprint, "SILENT_SECONDS", 0.0)
        monkeypatch.setattr(fingerprint, "INTERVAL_SECONDS", 0.0)
        grown = fingerprint.WorkProgress("grown", 10)
        grown.add(25)
        grown.finish()

    assert [(event.task, event.done, event.total) for event in seen.events] == [("grown", 9, 10), ("grown", 10, 10)]


# ---------------------------------------------------------------------------
# Data that a program keeps in App
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_persist_moves_data_out_of_app_for_this_and_every_later_version(world: World) -> None:
    """verify names the saves, persist moves them, verify is content, and the next version finds them."""
    world.publish("game", "1.0", members={"game.exe": "MZ"})
    assert do(world, "install", "game").ok
    package = world.user / "game"
    (package / "1.0" / "App" / "saves").mkdir()
    (package / "1.0" / "App" / "saves" / "a.sav").write_text("a", encoding="utf-8")
    (package / "1.0" / "App" / "config.ini").write_text("volume=1", encoding="utf-8")
    before = do(world, "verify", "game")

    moved = do(world, "persist", "game", paths=("saves\\", "config.ini"))
    after = do(world, "verify", "game", full=True)
    (package / "1.0" / "App" / "config.ini").write_text("volume=2", encoding="utf-8")
    world.publish("game", "2.0", members={"game.exe": "MZ2"})
    updated = do(world, "update", "game@2.0")

    assert not before.ok and "pkg persist game PATH" in before.error["message"]
    assert moved.ok and after.ok and updated.ok
    app = package / "2.0" / "App"
    assert (app / "saves" / "a.sav").read_text(encoding="utf-8") == "a" and (app / "config.ini").read_text(encoding="utf-8") == "volume=2"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("case", "message"),
    [
        pytest.param("other-data", "already holds something else", id="other-data"),
        pytest.param("outside", "below App", id="outside-app"),
        pytest.param("missing", "does not exist", id="missing"),
        pytest.param("link-fails", "no link today", id="link-fails"),
    ],
)
def test_a_persist_that_cannot_be_done_leaves_the_data_where_it_was(
    world: World, monkeypatch: pytest.MonkeyPatch, case: str, message: str
) -> None:
    """Whatever stops it, App still has the data and nothing is recorded."""
    world.publish("game", "1.0", members={"game.exe": "MZ", "saves/a.sav": "a"})
    assert do(world, "install", "game").ok
    package = world.user / "game"
    if case == "other-data":
        (package / "data" / "saves").mkdir(parents=True)
        (package / "data" / "saves" / "a.sav").write_text("another", encoding="utf-8")
    if case == "link-fails":
        def _fail(link: Path, target: Path) -> None:
            raise OSError("no link today")
        monkeypatch.setattr(world.fake, "create_junction", _fail)

    result = do(world, "persist", "game", paths=({"outside": "..\\pkg.toml", "missing": "nothing"}.get(case, "saves"),))

    assert not result.ok and message in result.error["message"]
    assert (package / "1.0" / "App" / "saves" / "a.sav").read_text(encoding="utf-8") == "a"
    assert not (package / ".gupkg" / "persist.toml").exists() and do(world, "verify", "game").ok


@pytest.mark.process
def test_packing_leaves_out_what_a_pattern_names_and_keeps_the_newer_data(world: World) -> None:
    """The profiles of an old version are not packed, and the older one in its ``App`` does not replace the one in ``data``."""
    package = two_versions(world, members={"app.exe": "MZ"}, tables='[portable]\npersist = ["*.dcp"]\n')
    (package / "1.0" / "App" / "job.dcp").write_text("old", encoding="utf-8")
    write(package / "data" / "job.dcp", "newest")

    assert do(world, "pack", "tool").ok

    assert forms(package / "1.0") == "App.7z" and (package / "data" / "job.dcp").read_text(encoding="utf-8") == "newest"
    assert do(world, "switch", "tool", version="1.0").ok
    assert (package / "1.0" / "App" / "job.dcp").read_text(encoding="utf-8") == "newest"


@pytest.mark.unit
def test_persist_works_in_the_system_root(elevated_world: World) -> None:
    """A program that runs as administrator keeps its data beside itself in the system root too."""
    elevated_world.publish("game", "1.0", mode="system")
    assert do(elevated_world, "install", "game").ok

    result = do(elevated_world, "persist", "game", paths=("app.exe",))

    assert result.ok and (elevated_world.root("system") / "game" / "data" / "app.exe").is_file()
    assert do(elevated_world, "verify", "game").ok


@pytest.mark.unit
def test_a_list_of_persisted_paths_that_cannot_be_read_stops_everything_that_replaces_files(world: World) -> None:
    """Without the list, data would be taken for the program: nothing is switched, refreshed or deleted."""
    package = two_versions(world)
    (package / ".gupkg" / "persist.toml").write_text("format = 9\n", encoding="utf-8")

    results = [do(world, "switch", "tool", version="1.0"), do(world, "install", "tool", refresh=True), do(world, "verify", "tool")]

    assert [item.ok for item in results] == [False] * 3 and all("persist.toml" in item.error["message"] for item in results)
    do(world, "cleanup", "tool", keep=0)
    assert forms(package / "1.0") == "App" and current(package) == "2.0"


@pytest.mark.process
def test_a_packed_folder_kept_elsewhere_installs_into_a_root_without_the_package(world: World, tmp_path: Path) -> None:
    """A copy of a packed version folder brings the version back after the package is gone, also when nothing can be downloaded."""
    package = two_versions(world)
    assert do(world, "pack", "tool").ok
    backup = tmp_path / "backup" / "tool" / "1.0"
    shutil.copytree(package / "1.0", backup)
    world.engine.yes = True
    assert do(world, "uninstall", "tool", purge=True).ok
    world.fake.urls.clear()
    good = (backup / "src" / "App.7z").read_bytes()

    # A damaged copy leaves nothing in the root.
    (backup / "src").mkdir(exist_ok=True)
    (backup / "src" / "App.7z").write_bytes(good[:-20] + b"x" * 20)
    assert not do(world, "install", str(backup)).ok and not package.exists()

    # A good one is unpacked from where it is, stays there, and may be installed again.
    (backup / "src").mkdir(exist_ok=True)
    (backup / "src" / "App.7z").write_bytes(good)
    for attempt in ("first", "again"):
        result = do(world, "install", str(backup))
        assert result.ok, (attempt, result.error)
        assert current(package) == "1.0" and forms(package / "1.0") == "App" and (backup / "src" / "App.7z").read_bytes() == good
    assert (package / "1.0" / "App" / "app.exe").read_bytes() == b"tool 1.0\n" and forms(backup) == "App.7z"


@pytest.mark.unit
def test_update_says_that_it_waits_because_the_user_went_back(world: World) -> None:
    """`up to date` alone would hide that a newer version is here."""
    two_versions(world)
    assert do(world, "switch", "tool", version="1.0").ok

    result = do(world, "update", "tool")

    assert result.status == "up-to-date" and "went back from version 2.0" in result.details["note"]


# ---------------------------------------------------------------------------
# Going back
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_update_waits_for_something_newer_than_the_version_the_user_went_back_from(world: World) -> None:
    """Going back twice keeps the highest version left; uninstalling does not forget it; a newer version ends the wait."""
    package = two_versions(world)
    world.publish("tool", "3.0")
    assert do(world, "update", "tool@3.0").ok
    assert do(world, "switch", "tool", version="2.0").ok and do(world, "switch", "tool", version="1.0").ok
    world.tracker("tool")
    world.announce("tool", "3.0")

    waiting = do(world, "update", "tool")
    reinstalled = do(world, "uninstall", "tool").ok and do(world, "install", "tool").version
    world.announce("tool", "3.1")
    newer = do(world, "update", "tool")

    assert waiting.status == "up-to-date" and reinstalled == "1.0"
    assert newer.ok and current(package) == "3.1" and not (package / ".gupkg" / "hold.toml").exists()


@pytest.mark.unit
def test_a_vendor_that_numbers_anew_supersedes_the_higher_old_numbers(world: World) -> None:
    """After going to the vendor's newest, 5.0, the old 2024.1 is no update, and 5.1 is one."""
    world.publish("tool", "2024.1")
    world.tracker("tool")
    assert do(world, "install", "tool").ok
    world.publish("tool", "5.0")
    world.announce("tool", "5.0")
    package = world.user / "tool"

    first = do(world, "update", "tool")
    assert first.status == "up-to-date" and current(package) == "2024.1"
    assert do(world, "switch", "tool", version="5.0").ok and do(world, "update", "tool").status == "up-to-date"
    world.announce("tool", "5.1")

    assert do(world, "update", "tool").ok and current(package) == "5.1"


# ---------------------------------------------------------------------------
# What an interruption or an odd case must not lose (review of issue 041 step 1)
# ---------------------------------------------------------------------------


def replaced(package: Path) -> list[str]:
    """Return the texts of the files that were put aside."""
    return sorted(path.read_text(encoding="utf-8") for path in (package / ".gupkg" / "replaced").rglob("*") if path.is_file())


def write(path: Path, text: str) -> None:
    """Write a file with its folders."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def portable(*persist: str, **options) -> dict:
    """Return the options of ``World.publish`` for a portable package that persists *persist*."""
    return {"top": 'modes = ["portable"]', "tables": f"[portable]\npersist = {json.dumps(persist)}", **options}


@pytest.mark.unit
@pytest.mark.parametrize("then", ["cleanup", "switch", "refresh"], ids=str)
def test_persist_puts_aside_what_older_versions_have_under_the_same_path(world: World, then: str) -> None:
    """Older saves are not the data of today, and no later command may delete the only copy of them."""
    # Arrange: both versions wrote saves into their own App; 1.0 also shipped one.
    world.publish("game", "1.0", members={"game.exe": "MZ", "saves/demo.sav": "vendor"})
    assert do(world, "install", "game").ok
    package = world.user / "game"
    write(package / "1.0" / "App" / "saves" / "old.sav", "old")
    world.publish("game", "2.0", members={"game.exe": "MZ2"})
    assert do(world, "update", "game@2.0").ok
    write(package / "2.0" / "App" / "saves" / "new.sav", "new")

    # Act
    persisted = do(world, "persist", "game", paths=("saves",))
    world.engine.yes = True
    after = {
        "cleanup": lambda: do(world, "cleanup", "game", keep=0), "switch": lambda: do(world, "switch", "game", version="1.0"),
        "refresh": lambda: do(world, "install", "game@1.0", refresh=True),
    }[then]()

    # Assert: the user's file is kept, the vendor's is not worth it, and the data is that of the active version.
    assert persisted.ok and after.ok and replaced(package) == ["old"]
    assert [path.name for path in (package / "data" / "saves").iterdir()] == ["new.sav"]


@pytest.mark.process
def test_saves_inside_an_archive_are_put_aside_when_their_folder_became_data(world: World) -> None:
    """The archive was made before `persist`, so unpacking finds files that the shared data does not have."""
    package = two_versions(world)
    write(package / "1.0" / "App" / "saves" / "old.sav", "old")
    assert do(world, "accept", "tool@1.0").ok and do(world, "pack", "tool").ok
    write(package / "2.0" / "App" / "saves" / "new.sav", "new")
    assert do(world, "persist", "tool", paths=("saves",)).ok

    assert do(world, "switch", "tool", version="1.0").ok

    assert replaced(package) == ["old"] and [path.name for path in (package / "data" / "saves").iterdir()] == ["new.sav"]


@pytest.mark.process
@pytest.mark.parametrize("case", ["old-with-additions", "active-damaged", "same-size-and-time"], ids=str)
def test_cleanup_keeps_both_copies_when_app_is_not_what_the_archive_holds(world: World, case: str) -> None:
    """Also for a program that installs into its own App, and when size and time say nothing is wrong."""
    # Arrange: an archive that could not be deleted when its version was activated.
    name = "tool" if case == "same-size-and-time" else "msys2"
    world.publish(name, "1.0")
    assert do(world, "install", name).ok
    world.publish(name, "2.0")
    assert do(world, "update", f"{name}@2.0").ok and do(world, "pack", name).ok
    package = world.user / name
    archive, app = package / "1.0" / "src" / "App.7z", package / "1.0" / "App"
    content = archive.read_bytes()
    assert do(world, "switch", name, version="1.0").ok
    archive.parent.mkdir(exist_ok=True)
    archive.write_bytes(content)

    # What happened to App since.
    program = app / "app.exe"
    times = program.stat()
    if case == "old-with-additions":
        write(app / "home" / "thesis.txt", "mine")
        assert do(world, "switch", name, version="2.0").ok
    else:
        program.write_bytes(b"\0" * times.st_size)
        os.utime(program, ns=(times.st_atime_ns, times.st_mtime_ns if case == "same-size-and-time" else 0))

    # Act and assert
    result = do(world, "cleanup", name)
    assert forms(package / "1.0") == "App+App.7z" and "differ from the installed ones" in result.warnings[0]


@pytest.mark.unit
def test_a_refresh_keeps_what_the_user_has_in_a_program_that_installs_into_itself(world: World) -> None:
    """msys2 is not compared by `verify`, but its home folder is not the vendor's."""
    world.publish("msys2", "1.0")
    assert do(world, "install", "msys2").ok
    write(world.user / "msys2" / "1.0" / "App" / "home" / "thesis.txt", "mine")

    assert do(world, "install", "msys2", refresh=True).ok and replaced(world.user / "msys2") == ["mine"]


@pytest.mark.unit
@pytest.mark.parametrize("moment", ["comparing", "between-the-renames"], ids=str)
def test_an_interrupted_refresh_leaves_the_users_files_where_nothing_deletes_them(
    world: World, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    """Ctrl-C while the old App is read or replaced: App is there, and a later cleanup does not take the save away."""
    # Arrange
    world.publish("tool", "1.0")
    assert do(world, "install", "tool").ok
    package = world.user / "tool"
    save = package / "1.0" / "App" / "game.sav"
    write(save, "mine")
    real = world.engine.replace

    def _interrupt(*_args, **_options) -> None:
        raise KeyboardInterrupt

    def _interrupt_second(source: Path, target: Path) -> None:
        # The new App takes the place of the old one.
        if Path(target) == package / "1.0" / "App" and "populate" in str(source):
            raise KeyboardInterrupt
        real(source, target)

    # Act: interrupt, then clean up long after.
    with monkeypatch.context() as patch:
        if moment == "comparing":
            patch.setattr("gupkg.engine.discard.compare_app", _interrupt)
        else:
            patch.setattr(world.engine, "replace", _interrupt_second)
        with pytest.raises(KeyboardInterrupt):
            do(world, "install", "tool", refresh=True)
    for entry in (package / ".gupkg" / "work").iterdir():
        os.utime(entry, (0, 0))
    do(world, "cleanup", "tool")

    # Assert
    kept = [path for path in (save, *(package / ".gupkg" / "replaced").rglob("game.sav")) if path.is_file()]
    assert [path.read_text(encoding="utf-8") for path in kept] == ["mine"] and (package / "1.0" / "App" / "app.exe").is_file()


@pytest.mark.unit
def test_a_save_that_was_interrupted_is_not_taken_for_the_data(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A kill while a folder is copied to `data` for the first time leaves no half copy under the folder's name."""
    # Arrange: the program made its folder of saves itself.
    options = portable("saves")
    world.publish("tool", "1.0", **options)
    assert do(world, "install", "tool").ok
    package = world.user / "tool"
    for name in ("a", "b"):
        write(package / "1.0" / "App" / "saves" / name, f"content of {name}")
    world.publish("tool", "2.0", **options)

    half_copies = []

    def _killed(source: Path, target: Path, **_options) -> None:
        half_copies.append(Path(target).name)
        write(Path(target) / "a", "con")
        raise KeyboardInterrupt

    # Act: killed in the middle of the first file; then the update is run again and the old version cleaned up.
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copytree", _killed)
        with pytest.raises(KeyboardInterrupt):
            do(world, "update", "tool@2.0")
    assert do(world, "update", "tool@2.0").ok and do(world, "cleanup", "tool", keep=0).ok

    # Assert: a power cut runs no clean-up, so the half copy must never have had the name of the data.
    assert half_copies and "saves" not in half_copies
    saves = package / "data" / "saves"
    assert {path.name: path.read_text(encoding="utf-8") for path in saves.iterdir()} == {name: f"content of {name}" for name in ("a", "b")}


@pytest.mark.unit
def test_a_version_that_persists_a_folder_around_a_persisted_one_gets_all_of_it(world: World) -> None:
    """`profile/cache` was persisted by the user, then the package persists `profile`: one link, and no default is lost."""
    world.publish("tool", "1.0", members={"app.exe": "x", "profile/cache/a": "a", "profile/b": "b"})
    assert do(world, "install", "tool").ok and do(world, "persist", "tool", paths=("profile/cache",)).ok
    package = world.user / "tool"
    write(package / "1.0" / "App" / "profile" / "cache" / "a", "mine")

    world.publish("tool", "2.0", **portable("profile", members={"app.exe": "x", "profile/cache/a": "a", "profile/b": "b"}))
    updated = do(world, "update", "tool@2.0")

    assert updated.ok, updated.error
    profile = package / "2.0" / "App" / "profile"
    assert (profile / "cache" / "a").read_text(encoding="utf-8") == "mine" and (profile / "b").read_text(encoding="utf-8") == "b"
    assert do(world, "verify", "tool", full=True).ok and do(world, "uninstall", "tool").ok


@pytest.mark.process
@pytest.mark.parametrize("item", ["./saves", "saves/", "a//b"], ids=["dot", "trailing", "doubled"])
def test_a_persisted_path_means_the_same_however_it_is_written(world: World, item: str) -> None:
    """The comparison, the archive and the link must agree on which folder is data."""
    two_versions(world, **portable(item, members={"app.exe": "x", "saves/d": "d", "a/b/c": "c"}))

    assert do(world, "verify", "tool", full=True).ok and do(world, "pack", "tool").ok


@pytest.mark.unit
def test_a_read_only_file_can_be_persisted_and_saved_again(world: World) -> None:
    """The copy in `data` is replaced whenever the version is left."""
    world.publish("tool", "1.0", members={"app.exe": "x", "c.ini": "v"})
    assert do(world, "install", "tool").ok
    os.chmod(world.user / "tool" / "1.0" / "App" / "c.ini", stat.S_IREAD)
    assert do(world, "persist", "tool", paths=("c.ini",)).ok

    world.publish("tool", "2.0")

    assert do(world, "update", "tool@2.0").ok and do(world, "uninstall", "tool").ok


@pytest.mark.unit
def test_an_unreadable_hold_file_is_only_a_warning(world: World) -> None:
    """No data depends on it, so nothing stops; and it is not overwritten, because a newer gupkg may have written it."""
    package = two_versions(world)
    hold = package / ".gupkg" / "hold.toml"
    hold.write_text("format = 2\n", encoding="utf-8")

    results = [do(world, "verify", "tool"), do(world, "update", "tool"), do(world, "switch", "tool", version="1.0"), do(world, "uninstall", "tool")]

    assert all(item.ok for item in results) and hold.read_text(encoding="utf-8") == "format = 2\n"
    assert any("hold.toml" in warning for warning in results[1].warnings)


@pytest.mark.process
def test_pack_replaces_a_damaged_archive(world: World) -> None:
    """`packed` must mean that there is an archive afterwards."""
    package = two_versions(world)
    (package / "1.0" / "src").mkdir(exist_ok=True)
    (package / "1.0" / "src" / "App.7z").write_bytes(b"junk")

    assert do(world, "pack", "tool").details["packed"] == ["1.0"] and forms(package / "1.0") == "App.7z"


@pytest.mark.unit
def test_persist_refuses_a_folder_that_holds_a_link(world: World, tmp_path: Path) -> None:
    """A copy would follow the link; nothing is left in `data` that would block the next attempt."""
    world.publish("tool", "1.0", members={"app.exe": "x", "saves/a": "a"})
    assert do(world, "install", "tool").ok
    package, elsewhere = world.user / "tool", tmp_path / "elsewhere"
    write(elsewhere / "e", "e")
    link = package / "1.0" / "App" / "saves" / "j"
    _winapi.CreateJunction(str(elsewhere), str(link))

    refused = do(world, "persist", "tool", paths=("saves",))

    assert not refused.ok and str(link) in refused.error["message"] and not (package / "data" / "saves").exists()
    os.rmdir(link)
    assert do(world, "persist", "tool", paths=("saves",)).ok


@pytest.mark.unit
@pytest.mark.parametrize("fails", [pytest.param(False, id="done"), pytest.param(True, id="failed")])
def test_only_work_that_failed_is_logged_as_not_completed(fails: bool) -> None:
    """The bar stays below 100% while 7-Zip runs, and ends when it succeeded; a failure leaves how far it got."""
    log = PlainFormatter()
    lines: list[str] = []

    class Log:
        """Collect the lines of the log."""

        def handle(self, event: object) -> None:
            """Write one event."""
            lines.extend(log.feed(event))

    with use_reporter(Log()), suppress(OSError), progress_bar("compressing", 1000) as show:
        show(100)
        if fails:
            raise OSError("the disk is full")
    lines += log.finish()

    assert any("did not complete" in line for line in lines) is fails, lines


@pytest.mark.process
def test_an_archive_in_the_old_place_goes_with_the_new_one_and_other_files_in_src_stay(world: World) -> None:
    """Once all of ``App`` was compared, neither archive is needed; what the user put into ``src`` is not gupkg's."""
    # Arrange: a packed version with its archive in both places and an installer beside the new one.
    package = two_versions(world)
    assert do(world, "pack", "tool").ok
    old = package / "1.0"
    (old / "App.7z").write_bytes((old / "src" / "App.7z").read_bytes())
    (old / "src" / "setup.exe").write_bytes(b"mine")

    assert do(world, "switch", "tool", version="1.0").ok

    assert not (old / "App.7z").exists() and [item.name for item in (old / "src").iterdir()] == ["setup.exe"]
