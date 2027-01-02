"""Cover the look of ``update``: asking the vendor, writing and preparing its new version, the hash rules and the switch.

Behaviour covered: ``update`` asks the vendor through the package's tracker and switches to its newer version in one call;
``--check-only`` reports and writes nothing; ``--download-only`` writes and prepares the version without switching, as an
administrator in the system root or in a normal shell in the user root; the version directory is rendered from the tracker
without any update-check code, with the pinned digest the tracker discovered and with launchers of its own; a bundled install
carries its gupkg forward; the registry's tracker is copied in and run; the vendor's version is taken whatever the registry pins,
and is verified by the registry's pin of that same version; a vendor that cannot be asked falls back to a newer registry pin with
a warning, and fails with the tracker's error otherwise; a hash belongs to one version: a registry pin whose file was replaced,
or a tracker checksum that disagrees with the registry's pin, is refused as ``checksum-changed``; a version nothing vouches for
follows ``checksum.missing``; a refused or failed download leaves the version written without ``App`` and the next run
finishes it; a run that would leave the package root empty fails with the way out.

Real: the engine, the json tracker provider, the catalog and real folders. Mocked: ``FakeSystem`` (URL fixtures, elevation flag).
Out of scope: the other providers, the command line.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from gupkg.engine.receipts import read_receipt
from gupkg.engine.stateio import read_track_state
from gupkg.launchers import launcher_text
from gupkg.report.events import Warning, use_reporter
from gupkg.model.checksum import parse_skip_flag
from tests.support.engine import BASE_URL, World, current, pkg_text, zip_bytes

pytestmark = pytest.mark.unit

# Table that declares an environment variable pointing at ``App``.
ENV_ONLY = '[[env]]\nname = "TOOL_HOME"\nvalue = "$App"\n'


def installed(world: World, mode: str = "user", **options) -> World:
    """Publish tool 1.0.0 with a tracker in *mode*'s root and install it."""
    world.publish("tool", "1.0.0", mode=mode, tables=ENV_ONLY)
    world.tracker("tool", mode=mode, tables=ENV_ONLY)
    assert world.one("install", "tool", **options).ok
    return world


def version_folders(world: World) -> list[str]:
    """Return the names of the version directories in the package root."""
    return sorted(item.name for item in (world.user / "tool").iterdir() if item.name not in ("_check_updates", ".gupkg"))


# ---------------------------------------------------------------------------
# Look, write, prepare, switch
# ---------------------------------------------------------------------------


def test_update_switches_to_the_vendors_newer_version_in_one_call_and_check_only_writes_nothing(world: World) -> None:
    """``--check-only`` reports the vendor's newer version and writes nothing; a plain ``update`` writes, verifies and activates it."""
    installed(world)
    world.announce("tool", "1.1.0")
    before = version_folders(world)

    looked = world.one("update", "tool", check_only=True)

    assert looked.ok and looked.status == "update-available" and looked.version == "1.1.0" and version_folders(world) == before

    updated = world.one("update", "tool")

    package = world.user / "tool"
    assert updated.ok and updated.version == "1.1.0" and current(package) == "1.1.0"
    assert read_receipt(package, "1.1.0").data["checksum"]["decision"] == "verified"


def test_a_version_written_by_update_does_not_differ_from_the_registrys_pin_of_it(world: World) -> None:
    """The registry writes the same definition with other line ends and with its defaults spelled out; that is no edit to warn about."""
    # Arrange: update writes 1.1.0; then the registry pins the same version in its own spelling.
    installed(world)
    world.announce("tool", "1.1.0")
    assert world.one("update", "tool").ok
    written = world.user / "tool" / "1.1.0"
    pin = world.base / "pin" / "tool" / "1.1.0"
    shutil.copytree(written, pin, ignore=shutil.ignore_patterns("App", "App.*"))
    text = (written / "pkg.toml").read_bytes()
    assert b"\r" not in text and b"modes = [" in text
    (pin / "pkg.toml").write_bytes(b"# pinned by the registry\n" + text)
    world.registry({"tool": {"versions": {"1.1.0": pin}}}, fingerprints=[("tool", "1.1.0")])

    results = [world.one("install", "tool@1.1.0"), world.one("verify", "tool")]

    assert all(item.ok for item in results) and not [text for item in results for text in item.warnings if "fingerprint" in text]


def test_an_administrator_downloading_a_system_package_writes_and_populates_the_version(elevated_world: World) -> None:
    """Elevated, on a system package, --download-only: the new version, populated, appears in the system root; the package stays on its old version."""
    installed(elevated_world, "system")
    elevated_world.announce("tool", "1.1.0")

    result = elevated_world.one("update", "tool", download_only=True)

    package = elevated_world.system_root / "tool"
    assert result.ok and result.status == "prepared" and result.version == "1.1.0" and result.mode == "system"
    assert (package / "1.1.0" / "App" / "app.exe").is_file() and Path(os.path.realpath(package / "current")).name == "1.0.0"


def test_a_normal_shell_writes_the_manifest_the_support_files_and_the_launchers(world: World) -> None:
    """Non-elevated, on a user package: pkg.toml, support files and the version's own launchers are written next to its App."""
    installed(world)
    (world.user / "tool" / "_check_updates" / "icons").mkdir()
    (world.user / "tool" / "_check_updates" / "icons" / "tool.ico").write_text("icon", encoding="utf-8")
    world.announce("tool", "1.1.0")

    result = world.one("update", "tool", download_only=True)

    version = world.user / "tool" / "1.1.0"
    written = sorted(item.name for item in version.iterdir() if item.name not in ("App", "App.info"))
    assert result.ok and result.details["populated"] is True and current(world.user / "tool") == "1.0.0"
    assert written == ["App.files", "icons", "install.cmd", "manage.cmd", "pkg.toml"]


def test_the_new_version_directory_is_pinned_and_carries_no_update_check_code(world: World) -> None:
    """The version is rendered from the tracker: concrete URL, discovered digest, no [track], no track hook, support files kept."""
    # Arrange: an installed package whose tracker has update-check code, and a newer version at the vendor.
    installed(world)
    local = world.user / "tool" / "_check_updates" / "pkg.local"
    local.mkdir()
    (local / "track.py").write_text("PKG_MODULE_API = 2\ndef track(ctx):\n    return None\n", encoding="utf-8")
    (local / "helper.py").write_text("PKG_MODULE_API = 2\nVALUE = 1\n", encoding="utf-8")
    world.announce("tool", "1.1.0")

    # Act: download the new version without switching to it.
    result = world.one("update", "tool", download_only=True)

    # Assert: the new version is pinned and carries only the helper, not the update-check code.
    text = (world.user / "tool" / "1.1.0" / "pkg.toml").read_text()
    assert result.ok and "[track]" not in text and "${" not in text
    assert f'download_url = "{BASE_URL}/tool-1.1.0.zip"' in text and 'sha256_from = "vendor-sums"' in text
    assert sorted(item.name for item in (world.user / "tool" / "1.1.0" / "pkg.local").iterdir()) == ["helper.py"]


def test_update_reports_up_to_date_when_the_version_is_known(world: World) -> None:
    """A tracker result that equals the active version writes nothing and says so."""
    installed(world)
    world.announce("tool", "1.0.0")
    before = sorted(item.name for item in (world.user / "tool").iterdir())

    result = world.one("update", "tool")

    assert result.ok and result.status == "up-to-date"
    assert sorted(item.name for item in (world.user / "tool").iterdir()) == before


def test_an_update_of_a_package_that_is_not_local_is_an_error_with_a_hint(world: World) -> None:
    """A registry-only name has nothing to update: the error says to install it."""
    world.registry({"tool": {"versions": {"1.0.0": {"app.exe": "x"}}}})

    result = world.one("update", "tool")

    assert not result.ok and "install" in result.error["message"]


def test_the_registrys_tracker_is_copied_in_and_run(tmp_path: Path, world: World) -> None:
    """A linked package with no tracker gets the registry's tracker copied in, and it finds the vendor's new version."""
    world.publish("tool", "1.0.0", tables=ENV_ONLY)
    world.one("install", "tool")
    tracker_text = world.tracker("tool", root=tmp_path / "scratch").joinpath("pkg.toml").read_text(encoding="utf-8")
    world.registry({"tool": {"versions": {"1.0.0": {"app.exe": "x"}}, "tracker": tracker_text}})
    world.announce("tool", "1.1.0")

    result = world.one("update", "tool", download_only=True)

    package = world.user / "tool"
    assert result.ok and result.version == "1.1.0" and (package / "_check_updates" / "pkg.toml").is_file()
    assert result.details["recipe"] == "recipe from main/tool"


def test_a_bundled_install_carries_its_own_gupkg_into_the_new_version(world: World) -> None:
    """In a root with no gupkg-location the package's bundled gupkg is copied into the new directory, next to launchers written fresh."""
    installed(world)
    version = world.user / "tool" / "1.0.0"
    (version / "gupkg").mkdir()
    (version / "gupkg" / "gupkg.cmd").write_text("@echo off\n", encoding="utf-8")
    (version / "install.cmd").write_text("@echo off\n", encoding="utf-8")
    world.announce("tool", "1.1.0")

    result = world.one("update", "tool", download_only=True)

    new = world.user / "tool" / "1.1.0"
    assert result.ok and (new / "gupkg" / "gupkg.cmd").read_text(encoding="utf-8") == "@echo off\n"
    assert (new / "install.cmd").read_bytes() == launcher_text("install").encode("ascii")


def test_every_new_version_directory_gets_the_launchers_also_in_a_root_with_a_gupkg_location(world: World) -> None:
    """With an installed gupkg in the root (a gupkg-location) the new version still carries its own install.cmd and manage.cmd, and no bundled gupkg."""
    installed(world)
    (world.user / ".gupkg").mkdir(exist_ok=True)
    (world.user / ".gupkg" / "gupkg-location").write_text("gupkg\\current\\App\n", encoding="utf-8")
    world.announce("tool", "1.1.0")

    result = world.one("update", "tool", download_only=True)

    new = world.user / "tool" / "1.1.0"
    assert result.ok and not (new / "gupkg").exists()
    assert (new / "install.cmd").read_bytes() == launcher_text("install").encode("ascii")
    assert (new / "manage.cmd").read_bytes() == launcher_text("tui").encode("ascii")


def test_the_trackers_launcher_is_never_copied_into_a_version_directory(world: World) -> None:
    """`check-updates.cmd` of `_check_updates` stays there; the new version has install.cmd and manage.cmd instead."""
    installed(world)
    (world.user / "tool" / "_check_updates" / "check-updates.cmd").write_text("@echo off\n", encoding="utf-8")
    world.announce("tool", "1.1.0")

    result = world.one("update", "tool", download_only=True)

    assert result.ok and not (world.user / "tool" / "1.1.0" / "check-updates.cmd").exists()


def test_a_waived_optional_checksum_source_is_shown_returned_and_the_download_recorded_unverified(world: World) -> None:
    """`[source.checksum] optional = true` with nothing behind it: the version is written unpinned, the note reaches the events and the result, and the receipt says unverified."""
    # Arrange: an installed package whose tracker may waive its checksum source, and a newer version without one.
    world.publish("tool", "1.0.0", tables=ENV_ONLY)
    world.tracker("tool", tables="optional = true\n" + ENV_ONLY)
    assert world.one("install", "tool").ok
    world.announce("tool", "1.1.0", sidecar=False)
    seen: list[str] = []

    # A reporter that keeps the warnings.
    class Collect:
        """Keep the warnings."""

        def handle(self, event: object) -> None:
            """Keep the text of one warning."""
            if isinstance(event, Warning):
                seen.append(event.text)

    # Act: download the new version without switching to it.
    with use_reporter(Collect()):
        result = world.one("update", "tool", download_only=True)

    # Assert: the waiver is shown and returned, and the download is recorded as unverified.
    text = (world.user / "tool" / "1.1.0" / "pkg.toml").read_text(encoding="utf-8")
    assert result.ok and result.version == "1.1.0" and "sha256" not in text and "[source.checksum]" not in text
    assert len(result.warnings) == 2 and "optional checksum source" in result.warnings[0] and result.details["notes"] == list(result.warnings)
    assert result.warnings[1] == 'tool 1.1.0: installed without a download checksum (checksum.missing = "install")'
    assert any("optional checksum source" in line for line in seen)
    assert read_receipt(world.user / "tool", "1.1.0").data["checksum"]["decision"] == "skipped-setting"


@pytest.mark.parametrize("version", ["con", "NUL.txt", "1.0 ", "..", "a%b"], ids=["con", "nul-txt", "trailing-space", "dot-dot", "percent"])
def test_a_discovered_version_that_cannot_name_a_directory_writes_nothing(world: World, version: str) -> None:
    """A tracker that finds a device name or an unsafe string as a version writes no directory and activates nothing."""
    installed(world)
    world.fake.add_url(f"{BASE_URL}/tool-latest.json", f'{{"version": "{version}"}}')
    before = sorted(item.name for item in (world.user / "tool").iterdir())

    result = world.one("update", "tool")

    assert not result.ok and current(world.user / "tool") == "1.0.0"
    assert sorted(item.name for item in (world.user / "tool").iterdir()) == before


# ---------------------------------------------------------------------------
# The registry vouches for hashes; the vendor decides the version
# ---------------------------------------------------------------------------


def tracker_only_package(world: World, *registry_versions: str) -> None:
    """Make a package root that holds only its tracker and follows a registry entry pinning *registry_versions*."""
    world.tracker("tool", tables=ENV_ONLY)
    if registry_versions:
        world.registry({"tool": {"versions": {version: {"app.exe": "x"} for version in registry_versions}}})


def test_the_vendors_newer_version_is_written_without_asking_whatever_the_registry_pins(world: World) -> None:
    """The registry pins 1.0.0 and the vendor offers 2.0.0: 2.0.0 is written from the vendor and nothing is asked."""
    tracker_only_package(world, "1.0.0")
    world.announce("tool", "2.0.0")
    world.engine.confirm = lambda question: pytest.fail("there is no registry-or-vendor question")

    result = world.one("update", "tool", download_only=True)

    assert result.ok and result.version == "2.0.0" and result.details["source"] == "vendor" and version_folders(world) == ["2.0.0"]


def test_the_registrys_pin_of_the_same_version_verifies_the_vendors_download(world: World) -> None:
    """Registry and vendor offer one version with one file: it is written from the vendor and its hash agrees with the pin."""
    tracker_only_package(world, "1.0.0")
    world.announce("tool", "1.0.0", members={"app.exe": "x"})

    result = world.one("update", "tool", download_only=True)

    assert result.ok and result.details["source"] == "vendor" and (world.user / "tool" / "1.0.0" / "App" / "app.exe").is_file()
    assert read_receipt(world.user / "tool", "1.0.0").data["checksum"]["decision"] == "verified"


def test_check_only_reports_the_vendors_version_and_writes_no_version(world: World) -> None:
    """--check-only tells what the vendor offers, asks nothing and leaves the package root without a version."""
    tracker_only_package(world, "1.0.0")
    world.announce("tool", "2.0.0")
    world.engine.confirm = lambda question: pytest.fail("a check only asks nothing")

    result = world.one("update", "tool", check_only=True)

    assert result.ok and result.status == "update-available" and result.details["found"] == "2.0.0"
    assert version_folders(world) == []


def test_a_vendor_that_cannot_be_asked_falls_back_to_a_newer_registry_pin_with_a_warning(world: World) -> None:
    """The tracker fails and the registry pins 1.1.0: update installs it, verified by the pin, and the warning names the tracker's error."""
    installed(world)
    world.registry({"tool": {"versions": {"1.1.0": {"app.exe": "pinned"}}}})

    result = world.one("update", "tool")

    package = world.user / "tool"
    assert result.ok and current(package) == "1.1.0" and (package / "1.1.0" / "App" / "app.exe").read_text() == "pinned"
    assert any("could not be asked" in text and "tool-latest.json" in text for text in result.warnings), result.warnings
    assert read_receipt(package, "1.1.0").data["checksum"]["decision"] == "verified"


def test_a_vendor_that_cannot_be_asked_with_no_newer_pin_is_the_trackers_failure(world: World) -> None:
    """The tracker fails and the registry pins only an older version: the update fails with the tracker's error and writes nothing."""
    installed(world)
    world.registry({"tool": {"versions": {"0.9.0": {"app.exe": "x"}}}})

    result = world.one("update", "tool")

    assert not result.ok and "tool-latest.json" in result.error["message"]
    assert version_folders(world) == ["1.0.0", "current"]


def test_a_version_prepared_from_the_registry_can_then_be_installed(world: World) -> None:
    """A version copied in from the registry when the vendor could not be asked is an ordinary local version: install activates it."""
    tracker_only_package(world, "1.0.0")
    prepared = world.one("update", "tool", download_only=True)
    assert prepared.ok and prepared.details["source"] == "registry" and prepared.warnings

    assert world.one("install", "tool").ok and current(world.user / "tool") == "1.0.0"


def a_root_without_versions_or_recipe(world: World) -> None:
    """Leave the package root of tool with its install record only: every version directory and ``current`` are gone."""
    world.publish("tool", "1.0.0", tables=ENV_ONLY)
    assert world.one("install", "tool").ok
    os.unlink(world.user / "tool" / "current")
    shutil.rmtree(world.user / "tool" / "1.0.0")


def test_a_package_left_with_no_version_is_a_failure_that_names_the_way_out(world: World) -> None:
    """A run that ends with an empty package root never reports success: the error says how to see what the vendor offers."""
    a_root_without_versions_or_recipe(world)

    result = world.one("update", "tool", download_only=True)

    assert not result.ok and result.error["code"] == "no-version-known" and "update tool --check-only" in result.error["message"]
    assert version_folders(world) == []


def test_check_only_on_an_empty_package_is_not_a_failure(world: World) -> None:
    """Only --check-only may leave a package root without a version: it reports and succeeds."""
    a_root_without_versions_or_recipe(world)

    result = world.one("update", "tool", check_only=True)

    assert result.ok and result.status == "up-to-date" and version_folders(world) == []


# ---------------------------------------------------------------------------
# A hash belongs to one version
# ---------------------------------------------------------------------------


def test_a_registry_pin_whose_file_the_vendor_replaced_is_refused_as_changed(world: World) -> None:
    """The registry pins 1.0.0 with the hash of the old file and the vendor replaced it: install fails ``checksum-changed`` and says what to run."""
    world.registry({"tool": {"versions": {"1.0.0": {"app.exe": "old"}}}})
    world.fake.add_url(f"{BASE_URL}/tool-1.0.0.zip", zip_bytes({"app.exe": "new"}))

    result = world.one("install", "tool")

    assert not result.ok and result.exit_code == 3 and result.error["code"] == "checksum-changed"
    message = result.error["message"]
    assert "the vendor changed the file of version 1.0.0 without changing its version" in message
    assert "gupkg update tool --download-only" in message and not (world.user / "tool" / "current").exists()


def test_a_tracker_checksum_that_disagrees_with_the_registry_pin_is_refused_before_any_download(world: World) -> None:
    """The tracker's checksum of 1.1.0 is not the registry's pin of 1.1.0: ``checksum-changed``, nothing downloaded or written."""
    installed(world)
    world.registry({"tool": {"versions": {"1.1.0": {"app.exe": "registry's file"}}}})
    world.announce("tool", "1.1.0", members={"app.exe": "vendor's file"})
    world.fake.fetch_log.clear()

    result = world.one("update", "tool")

    assert not result.ok and result.exit_code == 3 and result.error["code"] == "checksum-changed"
    assert "without changing its version" in result.error["message"]
    assert f"{BASE_URL}/tool-1.1.0.zip" not in world.fake.fetch_log and version_folders(world) == ["1.0.0", "current"]


def unhashed_newer_version(world: World) -> Path:
    """Install tool 1.0.0 with a tracker that discovers no checksum, announce 1.1.0 without one; return the package root."""
    world.publish("tool", "1.0.0", tables=ENV_ONLY)
    world.tracker("tool", tables=ENV_ONLY, checksum=False)
    assert world.one("install", "tool").ok
    world.announce("tool", "1.1.0", sidecar=False)
    return world.user / "tool"


@pytest.mark.parametrize(
    ("policy", "terminal", "status", "decision"),
    [
        pytest.param(None, False, "prepared", "skipped-setting", id="default-install-records-unverified"),
        pytest.param("refuse", False, "skipped", None, id="refuse"),
        pytest.param("ask", False, "skipped", None, id="ask-without-a-terminal-refuses-without-asking"),
        pytest.param("ask", True, "prepared", "user-approved", id="ask-at-a-terminal-approved"),
    ],
)
def test_a_newer_version_nothing_vouches_for_follows_checksum_missing(
    world: World, policy: str | None, terminal: bool, status: str, decision: str | None
) -> None:
    """No known hash for 1.1.0: ``checksum.missing`` installs it unverified, refuses it, or asks only a person at a terminal."""
    # Arrange: the setting, a run with or without a terminal, and a newer version with no hash.
    if policy is not None:
        world.write_app_settings(tables=f'[checksum]\nmissing = "{policy}"\n')
    asked: list[str] = []
    world.engine.confirm = lambda question: asked.append(question) or True
    world.engine.terminal = terminal
    package = unhashed_newer_version(world)

    # Act: download the new version without switching to it.
    result = world.one("update", "tool", download_only=True)

    # Assert: the status and the recorded decision; a refusal leaves the version written without App.
    assert result.status == status and result.ok == (decision is not None) and current(package) == "1.0.0"
    assert len(asked) == (1 if terminal else 0)
    if decision is None:
        assert result.error["code"] == "checksum-missing" and result.exit_code == 3
        assert (package / "1.1.0" / "pkg.toml").is_file() and not (package / "1.1.0" / "App").exists()
        assert read_track_state(package)["refused"] == "checksum-missing"
    else:
        assert read_receipt(package, "1.1.0").data["checksum"]["decision"] == decision


def test_a_refused_unhashed_version_is_installed_by_update_with_skip_checksum(world: World) -> None:
    """After ``checksum.missing = "refuse"`` left 1.1.0 without App, ``update --skip-checksum`` populates and activates it."""
    world.write_app_settings(tables='[checksum]\nmissing = "refuse"\n')
    package = unhashed_newer_version(world)
    assert not world.one("update", "tool").ok and not (package / "1.1.0" / "App").exists()

    allowed = world.one("update", "tool", skip=parse_skip_flag(""))

    assert allowed.ok and current(package) == "1.1.0" and (package / "1.1.0" / "App" / "app.exe").is_file()
    assert read_receipt(package, "1.1.0").data["checksum"]["decision"] == "skipped-cli"


def test_download_only_with_skip_checksum_records_the_approval(world: World) -> None:
    """With the manager's approval the unhashed https download is populated, the receipt records it and pkg.toml stays unpinned."""
    package = unhashed_newer_version(world)

    result = world.one("update", "tool", download_only=True, skip=parse_skip_flag("user-approved"))

    assert result.ok and (package / "1.1.0" / "App" / "app.exe").is_file()
    assert read_receipt(package, "1.1.0").data["checksum"]["decision"] == "user-approved"
    assert "sha256" not in (package / "1.1.0" / "pkg.toml").read_text()


# ---------------------------------------------------------------------------
# A version written without App is finished by the next run
# ---------------------------------------------------------------------------


def a_version_that_lost_its_download(world: World) -> str:
    """Leave version 1.0.0 written without its App because the download failed; return the address that failed, served again."""
    tracker_only_package(world)
    world.announce("tool", "1.0.0")
    url = f"{BASE_URL}/tool-1.0.0.zip"
    served = world.fake.urls.pop(url)
    failed = world.one("update", "tool", download_only=True)
    assert not failed.ok and not (world.user / "tool" / "1.0.0" / "App").exists()
    world.fake.urls[url] = served
    return url


def test_a_rerun_after_a_failed_download_finishes_the_version(world: World) -> None:
    """A version written without its App is not "nothing newer": the next run downloads it and says so."""
    a_version_that_lost_its_download(world)

    result = world.one("update", "tool", download_only=True)

    assert result.ok and result.status == "prepared" and result.version == "1.0.0" and result.details["populated"] is True
    assert result.details["source"] == "local" and (world.user / "tool" / "1.0.0" / "App" / "app.exe").is_file()
    assert read_receipt(world.user / "tool", "1.0.0") is not None


def test_a_rerun_whose_download_fails_again_is_a_failure(world: World) -> None:
    """A run that cannot finish the version fails each time; it never reports that all is well."""
    url = a_version_that_lost_its_download(world)
    del world.fake.urls[url]

    result = world.one("update", "tool", download_only=True)

    assert not result.ok and result.exit_code != 0 and not (world.user / "tool" / "1.0.0" / "App").exists()


def test_check_only_says_the_newest_version_has_no_app(world: World) -> None:
    """A run that must not download leaves the version alone, and still says what is wrong with it."""
    a_version_that_lost_its_download(world)

    result = world.one("update", "tool", check_only=True)

    assert result.ok and result.status == "update-available" and any("1.0.0 has no App" in text for text in result.warnings)
    assert not (world.user / "tool" / "1.0.0" / "App").exists()


def test_a_version_that_ships_its_app_is_not_downloaded_again(world: World) -> None:
    """A version with nothing to populate it from is left alone: there is no download to retry."""
    world.publish_shipped("tool", "1.0.0")
    world.tracker("tool")
    world.announce("tool", "1.0.0")
    shutil.rmtree(world.user / "tool" / "1.0.0" / "App")

    result = world.one("update", "tool", download_only=True)

    assert result.ok and result.status == "up-to-date" and not result.warnings


# --- hash rules found by review: fail closed, never hide a vendor's checksum problem ---


def pin_in_registry(world: World, version: str, sha256: str | None) -> None:
    """Publish a registry ``main`` that pins *version* of ``tool``, then rewrite the pin's hash as given (``None``: no hash)."""
    cache = world.registry({"tool": {"versions": {version: {"app.exe": "pinned"}}}})
    (manifest,) = cache.rglob(f"pkgs/tool/{version}/pkg.toml")
    lines = [line for line in manifest.read_text(encoding="utf-8").splitlines() if not line.startswith("sha256")]
    if sha256 is not None:
        at = lines.index("[source]") + 1
        lines.insert(at, f'sha256 = "{sha256}"')
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_a_vendor_checksum_problem_is_the_failure_not_a_reason_to_fall_back(world: World) -> None:
    """A vendor sums file with a malformed digest fails the package; the registry's older pin is not installed instead."""
    installed(world)
    world.announce("tool", "1.3.0", sidecar=False)
    world.fake.add_url(f"{BASE_URL}/tool-1.3.0.zip.sha256", "nothex  tool-1.3.0.zip\n")
    world.registry({"tool": {"versions": {"1.0.0": {"app.exe": "x"}, "1.2.0": {"app.exe": "registry 1.2.0"}}}})

    result = world.one("update", "tool")

    assert not result.ok and current(world.user / "tool") == "1.0.0" and not (world.user / "tool" / "1.2.0").exists()


def test_the_fallback_never_installs_a_registry_pin_without_a_hash(world: World) -> None:
    """The vendor cannot be asked and the registry pins a newer version with no hash: the tracker's failure stands."""
    installed(world)
    pin_in_registry(world, "1.2.0", None)

    result = world.one("update", "tool")

    assert not result.ok and current(world.user / "tool") == "1.0.0" and not (world.user / "tool" / "1.2.0").exists()


def test_an_update_that_installs_unverified_says_so_in_its_result(world: World) -> None:
    """A new version nothing vouches for, installed under the default ``checksum.missing``, is named in the update's own result."""
    world.publish("tool", "1.0.0", tables=ENV_ONLY)
    world.tracker("tool", tables=ENV_ONLY, checksum=False)
    assert world.one("install", "tool").ok
    world.announce("tool", "1.1.0", sidecar=False)

    result = world.one("update", "tool")

    assert result.ok and any("installed without a download checksum" in text for text in result.warnings)
