"""Cover installs that download nothing: distribution folders, registry copy-in and the origin label (design 9.2, 21.4).

Behaviour covered: a distribution folder with no registry fingerprint is installed and labelled *origin not verified*; with a
matching fingerprint it is labelled *verified against source main*; with a mismatching one the install is refused and the
machine is unchanged; after an install, changing a file of the version directory makes ``verify`` report the mismatch, except that launchers and a
``pkg.toml`` of an older gupkg are only noted, and ``verify --fix`` takes the registry's and applies them (not one that was edited here, or that
describes other program files); a ``pkg.toml`` that this gupkg cannot read is a problem; the copy
never overwrites a diverging directory; an invalid copied recipe names its file and how to get the registry's again; the Mark of the Web is not copied and the receipt records it; a registry-only package is copied in with its tracker when
the vendor cannot be asked, and with no pinned version either the install fails and leaves nothing.

Real: the engine, the distribution copy, the registry cache layout and real folders. Mocked: ``FakeSystem``.
Out of scope: bundled launchers and the bootstrap, publishing fingerprints.
"""

from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest

from gupkg.catalog.record import read_install_record
from gupkg.engine.receipts import read_receipt, update_receipt
from gupkg.launchers import write_launchers
from gupkg.services.fingerprint import fingerprint_directory
from gupkg.system.port import Mode
from tests.support.engine import World
from tests.support.mode import tree_snapshot

pytestmark = pytest.mark.unit

# Table that declares the shim of the test package.
SHIM = '[[shim]]\nname = "tool"\ntarget = "$App\\\\app.exe"\n'


def distribution(world: World, version: str = "1.0.0") -> Path:
    """Write a script-populated distribution folder outside every root and return its version folder."""
    world.publish_script("tool", version, root=world.base / "downloads", tables=SHIM)
    return world.base / "downloads" / "tool" / version


def test_a_distribution_without_a_registry_fingerprint_is_labelled_origin_not_verified(world: World) -> None:
    """With no registry entry the install is copied in, works, and carries the `origin not verified` label."""
    folder = distribution(world)

    result = world.one("install", str(folder))

    package = world.user / "tool"
    assert result.ok and (package / "1.0.0" / "App" / "app.exe").is_file() and (package / "current").is_dir()
    assert read_receipt(package, "1.0.0").data["checksum"] == {"decision": "origin-not-verified"}
    assert [note["message"] for note in world.one("verify", "tool").details["notes"] if note["kind"] == "unverified"] == ["origin not verified"]
    assert folder.is_dir()


def installed_by_an_older_gupkg(world: World, change=lambda text: text) -> Path:
    """Install tool 1.0.0 from the registry, give it the launchers and the ``pkg.toml`` (after *change*) of an older gupkg, and return its folder."""
    published = world.publish("tool", "1.0.0", root=world.base / "registry-src", tables=SHIM)
    write_launchers(published)
    world.registry({"tool": {"versions": {"1.0.0": published}}}, published_raw={"tool/1.0.0": fingerprint_directory(published)})
    assert world.one("install", "tool").ok
    package = world.user / "tool"
    version = package / "1.0.0"
    (version / "install.cmd").write_bytes(b"@echo off\r\nrem the launcher of an older gupkg\r\n")
    (version / "manage.cmd").replace(version / "gupkg-tui.cmd")
    (version / "pkg.toml").write_text(change((version / "pkg.toml").read_text(encoding="utf-8")), encoding="utf-8")
    update_receipt(package, "1.0.0", {"definition": {}})
    # That gupkg had applied only what its definition declares.
    if SHIM not in (version / "pkg.toml").read_text(encoding="utf-8"):
        assert world.one("install", "tool").ok
    return version


def without_hash(text: str) -> str:
    """Return the definition without its ``sha256`` lines."""
    return "".join(line for line in text.splitlines(keepends=True) if not line.startswith("sha256"))


@pytest.mark.parametrize(("change", "status", "kind"), [
    pytest.param(lambda text: text, "healthy", "outdated", id="launchers"),
    pytest.param(without_hash, "healthy", "outdated", id="no-hash"),
    pytest.param(lambda text: text.replace(SHIM, ""), "healthy", "outdated", id="corrected-shim"),
    pytest.param(lambda text: text + '\n[user]\nprepare = [["remove", "x"]]\n', "healthy", "outdated", id="unknown-table"),
    pytest.param(lambda text: text.replace("[source]", 'record_manifest = "x"\n\n[source]', 1), "unhealthy", "definition", id="unreadable"),
])
def test_files_of_an_older_gupkg_are_replaced_by_verify_fix(world: World, change, status: str, kind: str) -> None:
    """Outdated files are noted (a problem only when gupkg cannot read them); --fix takes the registry's, applies them and keeps the old ones."""
    version = installed_by_an_older_gupkg(world, change)
    old = (version / "pkg.toml").read_bytes()

    # Act: verify, then verify --fix, then verify again.
    found = world.one("verify", "tool")
    fixed = world.one("verify", "tool", fix=True)
    again = world.one("verify", "tool")

    # Assert: one fixable finding; afterwards the folder is the registry's, its shim exists and the old files are kept.
    findings = [item for item in (*found.details["problems"], *found.details["notes"]) if item["fixable"] and item["kind"] != "not-applied"]
    assert found.status == status and [item["kind"] for item in findings] == [kind]
    assert fixed.ok and again.ok and not [item for item in again.details["notes"] if item["kind"] == "outdated"]
    assert (version / "manage.cmd").is_file() and not (version / "gupkg-tui.cmd").exists()
    assert (world.fake.scope_folders(Mode.USER).bin_dir / "tool.exe").is_file()
    kept = [path for path in (world.user / "tool" / ".gupkg" / "replaced").rglob("*") if path.is_file()]
    assert {"install.cmd", "gupkg-tui.cmd"} <= {path.name for path in kept}
    assert (version / "pkg.toml").read_bytes() == old or old in [path.read_bytes() for path in kept]


@pytest.mark.parametrize("change", [
    pytest.param(lambda text: text.replace("[source]", '[source]\nsubdir = "other"', 1), id="other-files"),
    pytest.param(lambda text: text.replace('sha256 = "', 'sha256 = "' + "0" * 64 + '"\n# "', 1), id="other-hash"),
])
def test_a_definition_of_other_program_files_is_not_replaced(world: World, change) -> None:
    """A pkg.toml with another source or hash than the registry's stays a mismatch, and --fix leaves it."""
    version = installed_by_an_older_gupkg(world, change)
    old = (version / "pkg.toml").read_bytes()

    result = world.one("verify", "tool", fix=True)

    assert "registry-fingerprint" in [item["kind"] for item in result.details["problems"]]
    assert (version / "pkg.toml").read_bytes() == old


def test_a_package_that_begins_to_keep_data_is_taken_over_by_verify_fix(elevated_world: World) -> None:
    """The registry's definition now keeps a settings file that the program had changed: --fix takes it, the file stays and no longer counts as damage."""
    # Arrange: an install of the definition without [portable], whose program changed its settings.
    world, package = elevated_world, elevated_world.root("system") / "tool"
    new = 'modes = ["system"]\n'
    table = '[portable]\npersist = ["app.ini"]\n\n'
    published = world.publish("tool", "1.0.0", root=world.base / "registry-src", members={"app.exe": "x", "app.ini": "default"}, top=new, tables=table + SHIM)
    write_launchers(published)
    world.registry({"tool": {"versions": {"1.0.0": published}}}, mode="system", published_raw={"tool/1.0.0": fingerprint_directory(published)})
    text = (published / "pkg.toml").read_text(encoding="utf-8")
    assert world.one("install", "tool").ok
    (package / "1.0.0" / "pkg.toml").write_text(text.replace(new, "").replace(table, ""), encoding="utf-8")
    update_receipt(package, "1.0.0", {"definition": {}})
    (package / "1.0.0" / "App" / "app.ini").write_text("my own settings", encoding="utf-8")
    assert world.one("verify", "tool").status == "unhealthy"

    fixed = world.one("verify", "tool", fix=True)

    assert fixed.ok and fixed.status == "healthy"
    assert (package / "1.0.0" / "pkg.toml").read_text(encoding="utf-8") == text
    assert (package / "1.0.0" / "App" / "app.ini").read_text(encoding="utf-8") == "my own settings"


def test_a_definition_that_was_edited_here_is_not_replaced(world: World) -> None:
    """When gupkg recorded what it wrote and the file differs from that, the edit is the user's: --fix leaves it."""
    version = installed_by_an_older_gupkg(world, lambda text: text.replace(SHIM, ""))
    update_receipt(world.user / "tool", "1.0.0", {"definition": {"by": "version", "source": "main", "sha256": "0" * 64}})
    old = (version / "pkg.toml").read_bytes()

    world.one("verify", "tool", fix=True)

    assert (version / "pkg.toml").read_bytes() == old


def test_a_version_directory_that_differs_beyond_its_launchers_is_still_a_fingerprint_mismatch(world: World) -> None:
    """A changed launcher together with an extra file is not a launcher problem: verify reports the fingerprint mismatch, not fixable."""
    folder = distribution(world)
    write_launchers(folder)
    world.registry({"tool": {"versions": {"1.0.0": folder}}}, fingerprints=[("tool", "1.0.0")])
    assert world.one("install", str(folder)).ok
    (world.user / "tool" / "1.0.0" / "manage.cmd").write_bytes(b"@echo off\r\n")
    (world.user / "tool" / "1.0.0" / "notes.txt").write_text("added", encoding="utf-8")

    found = world.one("verify", "tool")

    assert [(item["kind"], item["fixable"]) for item in found.details["problems"]] == [("registry-fingerprint", False)]


def test_a_distribution_with_a_matching_fingerprint_is_verified_against_the_registry(world: World) -> None:
    """A fingerprint published for that package and version that matches labels the install `verified against source main`."""
    folder = distribution(world)
    world.registry({"tool": {"versions": {"1.0.0": folder}}}, fingerprints=[("tool", "1.0.0")])

    result = world.one("install", str(folder))

    record = read_receipt(world.user / "tool", "1.0.0").data["checksum"]
    assert result.ok and record == {"decision": "registry-fingerprint", "registry": "main"}
    assert not [note for note in world.one("verify", "tool").details["notes"] if note["kind"] == "unverified"]


def test_a_published_fingerprint_is_accepted_for_a_version_without_a_hash_and_one_changed_byte_is_refused(world: World) -> None:
    """A registry version that has no sha256, with the fingerprint the registry published for it.

    The engine computes the same value (`gupkg.services.fingerprint`, one implementation): the copy passes verification (the install
    then stops at the checksum rules, because this version is unpinned, has no sha256 and `checksum.missing` refuses it), and a copy with one byte changed is refused,
    naming the file, with nothing left in the root.
    """
    # Arrange: a root that refuses unhashed downloads, a registry version that publishes a fingerprint instead of a hash, and a copy of it.
    world.write_app_settings(tables='[checksum]\nmissing = "refuse"\n')
    version = world.publish("tool", "1.0.0", hashed=False, root=world.base / "registry-src", tables=SHIM)
    write_launchers(version)
    world.registry({"tool": {"versions": {"1.0.0": version}}}, published_raw={"tool/1.0.0": fingerprint_directory(version)})
    good = world.base / "downloads" / "tool" / "1.0.0"
    shutil.copytree(version, good)

    # Act: install the unchanged copy.
    accepted = world.one("install", str(good))

    # Assert: the fingerprint is accepted, so only the missing hash is reported, and the launchers are those of the registry.
    assert not accepted.ok and accepted.error["code"] == "checksum-missing"
    assert (world.user / "tool" / "1.0.0" / "install.cmd").read_bytes() == (version / "install.cmd").read_bytes()
    shutil.rmtree(world.user / "tool")

    # Arrange: a second copy with one changed byte.
    bad = world.base / "downloads2" / "tool" / "1.0.0"
    shutil.copytree(version, bad)
    launcher = bad / "install.cmd"
    launcher.write_bytes(launcher.read_bytes() + b" ")

    # Act: install the changed copy.
    refused = world.one("install", str(bad))

    # Assert: the changed copy is refused and nothing is installed.
    assert not refused.ok and refused.error["code"] == "registry-fingerprint-mismatch" and "install.cmd (changed)" in refused.error["message"]
    assert not (world.user / "tool" / "1.0.0").exists()


def test_a_bundled_install_verifies_a_registry_copy_before_it_adds_the_bundled_gupkg(world: World) -> None:
    """Carry-forward adds the bundled gupkg folder after the copy is verified: a published fingerprint still matches, and the registry's own launchers are kept."""
    # Arrange: an installed version with a bundled gupkg.
    world.publish("tool", "1.0.0", tables=SHIM)
    assert world.one("install", "tool").ok
    installed = world.user / "tool" / "1.0.0"
    (installed / "install.cmd").write_text("@echo off\n", encoding="utf-8")
    (installed / "gupkg").mkdir()
    (installed / "gupkg" / "gupkg.cmd").write_text("@echo off\n", encoding="utf-8")
    # A newer registry version that publishes its fingerprint.
    world.publish("tool", "1.1.0", tables=SHIM, root=world.base / "registry-src")
    world.registry({"tool": {"versions": {"1.1.0": world.base / "registry-src" / "tool" / "1.1.0"}}}, fingerprints=[("tool", "1.1.0")])

    # Act: update the package to the registry's version.
    result = world.one("update", "tool@1.1.0")

    # Assert: the bundled gupkg moves to the new version, and the registry copy is verified.
    assert result.ok and result.version == "1.1.0"
    assert (world.user / "tool" / "1.1.0" / "gupkg" / "gupkg.cmd").is_file()
    assert not (world.user / "tool" / "1.1.0" / "install.cmd").exists()
    assert read_receipt(world.user / "tool", "1.1.0").data["checksum"]["decision"] == "verified"


def test_a_shipped_app_is_labelled_as_not_covered_by_the_registry_fingerprint(world: World) -> None:
    """Fingerprint v1 ignores the top-level App, so a match for a version that ships its App says `verified (App not covered)`."""
    # Arrange: a shipped App whose bytes differ from the registry's fingerprint.
    world.publish_shipped("tool", "1.0.0", root=world.base / "downloads", tables=SHIM)
    folder = world.base / "downloads" / "tool" / "1.0.0"
    world.registry({"tool": {"versions": {"1.0.0": folder}}}, fingerprints=[("tool", "1.0.0")])
    (folder / "App" / "app.exe").write_text("a different shipped App with the same fingerprint\n", encoding="utf-8")

    # Act: install the folder.
    result = world.one("install", str(folder))

    # Assert: the receipt and the check say the App was not covered by the fingerprint.
    receipt = read_receipt(world.user / "tool", "1.0.0").data
    assert result.ok and receipt["checksum"]["decision"] == "registry-fingerprint" and receipt["origin"]["app_covered"] is False
    assert any("verified (App not covered)" in warning for warning in result.warnings)
    notes = world.one("verify", "tool").details["notes"]
    assert [note["kind"] for note in notes if note["kind"] == "verified-partly"] == ["verified-partly"]
    assert "verified (App not covered)" in next(note["message"] for note in notes if note["kind"] == "verified-partly")


def test_launchers_carried_forward_into_a_local_version_do_not_make_it_look_edited(world: World) -> None:
    """A local version that received install.cmd and manage.cmd from an earlier one still matches the registry's copy without them."""
    local = world.publish("tool", "1.0.0", tables=SHIM)
    published = world.base / "published" / "1.0.0"
    shutil.copytree(local, published)
    world.registry({"tool": {"versions": {"1.0.0": published}}}, fingerprints=[("tool", "1.0.0")])
    (local / "install.cmd").write_text("@echo off\n", encoding="utf-8")
    (local / "manage.cmd").write_text("@echo off\n", encoding="utf-8")

    result = world.one("install", "tool")

    assert result.ok and result.details["label"] == "registry-fingerprint"
    assert not [warning for warning in result.warnings if "differs from the fingerprint of source main" in warning]


def test_a_real_edit_of_a_local_version_is_still_reported(world: World) -> None:
    """Any other difference (here an extra file) keeps the label `origin not verified` and is reported as differing from the registry."""
    local = world.publish("tool", "1.0.0", tables=SHIM)
    published = world.base / "published" / "1.0.0"
    shutil.copytree(local, published)
    world.registry({"tool": {"versions": {"1.0.0": published}}}, fingerprints=[("tool", "1.0.0")])
    (local / "install.cmd").write_text("@echo off\n", encoding="utf-8")
    (local / "extra.txt").write_text("my own edit\n", encoding="utf-8")

    result = world.one("install", "tool")

    assert result.ok and result.details["label"] == "origin-not-verified"
    assert any("differs from the fingerprint of source main" in warning for warning in result.warnings)


def test_a_version_without_a_shipped_app_has_no_such_label(world: World) -> None:
    """The label appears only when there is an App the fingerprint ignores."""
    folder = distribution(world)
    world.registry({"tool": {"versions": {"1.0.0": folder}}}, fingerprints=[("tool", "1.0.0")])

    world.one("install", str(folder))

    assert "app_covered" not in read_receipt(world.user / "tool", "1.0.0").data.get("origin", {})
    assert not [note for note in world.one("verify", "tool").details["notes"] if note["kind"] == "verified-partly"]


def test_a_distribution_with_a_mismatching_fingerprint_is_refused_and_nothing_changes(world: World) -> None:
    """A different fingerprint refuses the install like a checksum mismatch, naming the files that differ."""
    # Arrange: a distribution whose populate script differs from the one the registry published.
    folder = distribution(world)
    published = world.base / "published" / "1.0.0"
    shutil.copytree(folder, published)
    (published / "pkg.local" / "populate.cmd").write_text("rem the registry's script\n", encoding="utf-8")
    world.registry({"tool": {"versions": {"1.0.0": published}}}, fingerprints=[("tool", "1.0.0")])
    before = tree_snapshot(world.user / "tool")

    # Act: install the distribution.
    result = world.one("install", str(folder))

    # Assert: the install is refused, names the script and changes nothing.
    assert not result.ok and result.exit_code == 3 and result.error["code"] == "registry-fingerprint-mismatch"
    assert "populate.cmd" in result.error["message"] and "Nothing was installed" in result.error["message"]
    assert not (world.user / "tool" / "1.0.0").exists() and tree_snapshot(world.user / "tool") == before
    assert world.fake.shortcuts() == {} and world.fake.broadcasts == 0


def test_verify_reports_a_changed_file_of_the_version_directory_against_the_registry(world: World) -> None:
    """After a verified install, editing the version directory makes `verify` report the fingerprint mismatch and the file."""
    folder = distribution(world)
    world.registry({"tool": {"versions": {"1.0.0": folder}}}, fingerprints=[("tool", "1.0.0")])
    world.one("install", str(folder))
    assert world.one("verify", "tool").ok
    (world.user / "tool" / "1.0.0" / "pkg.local" / "populate.cmd").write_text("rem edited\n", encoding="utf-8")

    result = world.one("verify", "tool")

    problems = {item["kind"]: item["message"] for item in result.details["problems"]}
    assert not result.ok and "populate.cmd" in problems["registry-fingerprint"]


def test_the_copy_never_overwrites_a_directory_that_differs(world: World) -> None:
    """A different version directory already in the root is left alone and the install is refused."""
    folder = distribution(world)
    existing = world.user / "tool" / "1.0.0"
    shutil.copytree(folder, existing)
    (existing / "pkg.local" / "populate.cmd").write_text("rem local edit\n", encoding="utf-8")
    before = (existing / "pkg.local" / "populate.cmd").read_text()

    result = world.one("install", str(folder))

    assert not result.ok and "differs" in result.error["message"]
    assert (existing / "pkg.local" / "populate.cmd").read_text() == before


@pytest.mark.process
def test_copies_of_a_marked_distribution_carry_no_mark_and_the_receipt_records_it(world: World) -> None:
    """A source whose files carry the Mark of the Web is installed from unmarked copies; the receipt says the source was marked."""
    # Arrange: a distribution whose files all carry a download mark.
    folder = distribution(world)
    for item in folder.rglob("*"):
        if item.is_file():
            with open(f"{item}:Zone.Identifier", "w", encoding="ascii") as stream:
                stream.write("[ZoneTransfer]\nZoneId=3\n")

    # Act: install the distribution.
    result = world.one("install", str(folder))

    # Assert: the receipt records the mark, and the copies carry none.
    assert result.ok and read_receipt(world.user / "tool", "1.0.0").data["origin"]["source_marked"] is True
    for item in (world.user / "tool" / "1.0.0").rglob("*"):
        if item.is_file():
            with pytest.raises(OSError):
                open(f"{item}:Zone.Identifier", "rb").close()


def test_an_unmarked_distribution_is_recorded_as_unmarked(world: World) -> None:
    """The receipt records that the source carried no mark."""
    folder = distribution(world)

    world.one("install", str(folder))

    assert read_receipt(world.user / "tool", "1.0.0").data["origin"]["source_marked"] is False


def test_a_registry_only_package_is_copied_in_with_its_tracker(world: World) -> None:
    """While the vendor cannot be asked, a registry-only name gets the newest pinned version and the tracker."""
    tracker = world.tracker("tool", root=world.base / "scratch").joinpath("pkg.toml").read_text(encoding="utf-8")
    world.registry({"tool": {"versions": {"1.0.0": {"app.exe": "old"}, "1.1.0": {"app.exe": "new"}}, "tracker": tracker, "tables": SHIM}})

    result = world.one("install", "tool")

    package = world.user / "tool"
    assert result.ok and result.version == "1.1.0" and (package / "_check_updates" / "pkg.toml").is_file()
    assert not (package / "1.0.0").exists() and (package / "current" / "App" / "app.exe").read_text() == "new"
    assert read_receipt(package, "1.1.0").data["origin"] == {"kind": "registry", "copied_from": "main"}


def test_the_registrys_tracker_is_refreshed_when_it_changed_and_kept_when_the_local_copy_was_edited(world: World) -> None:
    """A copied tracker follows the registry while it is unedited (the hash recorded at copy time says so), and an edited one is never replaced."""
    # Arrange: install from a registry that publishes a tracker for the package.
    first = world.tracker("tool", root=world.base / "scratch", tables="# first\n").joinpath("pkg.toml").read_text(encoding="utf-8")
    world.registry({"tool": {"versions": {"1.0.0": {"app.exe": "x"}}, "tracker": first, "tables": SHIM}}, revision="a" * 40)
    assert world.one("install", "tool").ok
    local = world.user / "tool" / "_check_updates" / "pkg.toml"
    assert local.read_text(encoding="utf-8") == first
    link = read_install_record(world.user / "tool").record.link
    assert link.tracker_sha256 and link.revision == "a" * 40

    # A changed registry tracker replaces the unedited local copy.
    second = first + "# second\n"
    world.registry({"tool": {"versions": {"1.0.0": {"app.exe": "x"}}, "tracker": second, "tables": SHIM}}, revision="b" * 40)
    assert world.one("install", "tool").ok
    assert local.read_text(encoding="utf-8") == second

    # A local edit survives the next change of the registry tracker.
    local.write_text(second + "# my edit\n", encoding="utf-8")
    third = second + "# third\n"
    world.registry({"tool": {"versions": {"1.0.0": {"app.exe": "x"}}, "tracker": third, "tables": SHIM}}, revision="c" * 40)
    assert world.one("install", "tool").ok

    assert local.read_text(encoding="utf-8").endswith("# my edit\n")


def test_an_invalid_recipe_names_its_file_and_refreshing_it_brings_the_registrys_recipe_back(world: World) -> None:
    """A copied recipe with no recorded hash that this gupkg rejects fails with its file named and a hint that offers both
    ways out; ``--refresh-recipe`` puts the registry's recipe in its place and saves the old one in the package's .gupkg."""
    # Arrange: a package that follows a registry recipe, whose local copy has no recorded hash and is invalid now.
    recipe = world.tracker("tool", root=world.base / "scratch").joinpath("pkg.toml").read_text(encoding="utf-8")
    world.registry({"tool": {"versions": {"1.0.0": {"app.exe": "x"}}, "tracker": recipe, "tables": SHIM}}, revision="a" * 40)
    assert world.one("install", "tool").ok
    package = world.user / "tool"
    record = package / ".gupkg" / "package.toml"
    record.write_text("".join(line for line in record.read_text(encoding="utf-8").splitlines(keepends=True)
                              if not line.startswith("tracker_sha256")), encoding="utf-8")
    local = package / "_check_updates" / "pkg.toml"
    invalid = recipe.replace("format = 2", 'format = 2\nmodes = ["system", "user", "portable"]', 1)
    local.write_text(invalid, encoding="utf-8")

    # Act: update, then do what the hint says.
    failed = world.one("update", "tool")
    world.one("update", "tool", refresh_recipe=True)

    # Assert: the error names the file, the hint offers both ways out, the registry's recipe is back and the old one is saved.
    message, hint = failed.error["message"], failed.error.get("hint") or ""
    assert not failed.ok and f"{local} is not valid for gupkg" in message and "modes:" in message
    assert f'gupkg pkg check "{package / "_check_updates"}"' in hint and "`gupkg update tool --refresh-recipe`" in hint
    assert local.read_text(encoding="utf-8") == recipe
    saved = list((package / ".gupkg" / "recipes").glob("*/pkg.toml"))
    assert len(saved) == 1 and saved[0].read_text(encoding="utf-8") == invalid


def test_a_recipe_an_update_copies_in_is_refreshed_when_the_registrys_changes(world: World) -> None:
    """An installed package that gets its recipe from an update (not from its install) records the recipe's hash, so the
    registry's next recipe replaces the unedited copy."""
    # Arrange: a package installed before its registry entry had a recipe; then the registry publishes one.
    recipe = world.tracker("tool", root=world.base / "scratch").joinpath("pkg.toml").read_text(encoding="utf-8")
    world.publish("tool", "1.0.0", tables=SHIM)
    assert world.one("install", "tool").ok
    world.announce("tool", "1.0.0")
    world.registry({"tool": {"versions": {"1.0.0": {"app.exe": "x"}}, "tracker": recipe, "tables": SHIM}}, revision="a" * 40)
    assert world.one("update", "tool").ok

    # Act: the registry changes the recipe, and the package is updated again.
    second = recipe + "# second\n"
    world.registry({"tool": {"versions": {"1.0.0": {"app.exe": "x"}}, "tracker": second, "tables": SHIM}}, revision="b" * 40)
    assert world.one("update", "tool").ok

    # Assert: the copy follows the registry, and the record names the new recipe's revision.
    assert (world.user / "tool" / "_check_updates" / "pkg.toml").read_text(encoding="utf-8") == second
    assert read_install_record(world.user / "tool").record.link.revision == "b" * 40


@pytest.mark.parametrize("location", [False, True], ids=["bundled-install", "root-with-a-gupkg-location"])
def test_a_registry_version_copied_into_a_bundled_install_carries_the_packages_own_gupkg(world: World, location: bool) -> None:
    """Without a gupkg-location in the root the package's own gupkg goes into the version that is copied in; with one it does not."""
    # Arrange: an installed version with its own gupkg and launcher.
    world.publish("tool", "1.0.0", tables=SHIM)
    world.one("install", "tool")
    active = world.user / "tool" / "1.0.0"
    (active / "gupkg").mkdir()
    (active / "gupkg" / "gupkg.cmd").write_text("@echo off\n", encoding="utf-8")
    (active / "install.cmd").write_text("@echo off\n", encoding="utf-8")
    # A location file says whether a gupkg is installed in the root.
    if location:
        (world.user / ".gupkg").mkdir(exist_ok=True)
        (world.user / ".gupkg" / "gupkg-location").write_text("gupkg\\current\\App\n", encoding="utf-8")
    # A newer version appears in the registry.
    world.registry({"tool": {"versions": {"1.0.0": {"app.exe": "x"}, "1.2.0": {"app.exe": "new"}}, "tables": SHIM}})

    # Act: update the package to the registry's version.
    result = world.one("update", "tool@1.2.0")

    # Assert: the new version carries the package's own gupkg exactly when no root gupkg exists.
    new = world.user / "tool" / "1.2.0"
    assert result.ok and result.version == "1.2.0"
    assert (new / "gupkg" / "gupkg.cmd").is_file() == (not location) and not (new / "install.cmd").exists()


def test_a_first_install_that_can_ask_nobody_fails_and_leaves_no_package(world: World) -> None:
    """Case R with no pinned version and no vendor: the error is the vendor's, and the copied tracker is taken back."""
    tracker = world.tracker("tool", root=world.base / "scratch").joinpath("pkg.toml").read_text(encoding="utf-8")
    world.registry({"tool": {"versions": {}, "tracker": tracker}})

    result = world.one("install", "tool")

    assert not result.ok and result.error["code"] == "track-failed" and not (world.user / "tool").exists()


def test_an_administrator_installs_a_distribution_system_wide_from_an_admin_only_copy(elevated_world: World) -> None:
    """From an admin shell the folder in Downloads is only read and copied into the system root; the install runs from the copy."""
    folder = distribution(elevated_world)

    result = elevated_world.one("install", str(folder))

    package = elevated_world.system_root / "tool"
    assert result.ok and result.mode == "system" and (package / "1.0.0" / "pkg.local" / "populate.cmd").is_file()
    assert (package / "current" / "App" / "app.exe").is_file()
    assert read_receipt(package, "1.0.0").data["origin"]["copied_from"] == str(folder)
    assert not (elevated_world.user / "tool").exists()


def test_a_distribution_copied_by_an_elevated_run_is_taken_back_when_the_install_cannot_be_planned(elevated_world: World) -> None:
    """The elevated run copies before it can read the manifest; when the plan then fails the copy and its package folder are removed."""
    folder = distribution(elevated_world)
    manifest = folder / "pkg.toml"
    manifest.write_text(manifest.read_text(encoding="utf-8") + '\n[[shortcut]]\nname = "..\\\\..\\\\evil"\ntarget = "$App\\\\a.exe"\n', encoding="utf-8")

    result = elevated_world.one("install", str(folder))

    assert not result.ok and "outside" in result.error["message"]
    assert not (elevated_world.system_root / "tool").exists()


def test_a_source_that_changes_between_the_plan_and_the_copy_is_refused_and_the_copy_removed(world: World) -> None:
    """The plan was made from the source folder; the copy is what gets installed, so a different pkg.toml in the copy stops the install."""
    # Arrange: a distribution folder.
    folder = distribution(world)
    changed: list[bool] = []

    # The executor asks for the time after the plan, so the source is changed there.
    def clock():
        """The executor reads the clock when it starts, after the plan and before the copy: change the source there, as a user could."""
        if not changed:
            changed.append(True)
            text = (folder / "pkg.toml").read_text(encoding="utf-8")
            (folder / "pkg.toml").write_text(text + '\n[[env]]\nname = "SNEAKY"\nvalue = "1"\n', encoding="utf-8")
        return datetime.now(timezone.utc)

    # Install the changing clock.
    world.engine.clock = clock

    # Act: install the distribution.
    result = world.one("install", str(folder))

    # Assert: the change is noticed, the install is refused and nothing is left.
    assert not result.ok and "changed while it was being copied" in result.error["message"]
    assert not (world.user / "tool" / "1.0.0").exists() and "SNEAKY" not in world.fake.env_values(Mode.USER)


def test_a_hostile_distribution_is_refused_before_anything_is_installed(world: World) -> None:
    """A junction inside the folder is never copied or followed, and the root is left as it was."""
    folder = distribution(world)
    secret = world.base / "secret"
    secret.mkdir()
    (secret / "secret.txt").write_text("private", encoding="utf-8")
    world.fake.create_junction(folder / "linked", secret)
    before = tree_snapshot(world.user)

    result = world.one("install", str(folder))

    assert not result.ok and result.exit_code == 2 and "link or junction" in result.error["message"]
    assert tree_snapshot(world.user) == before and not (world.user / "tool").exists()


def test_a_vendor_installer_step_on_a_zip_artifact_is_refused_instead_of_being_ignored(world: World) -> None:
    """`[source.installer]` runs only an .exe: a zip is refused with a message, never unpacked as if the step were absent."""
    world.publish("tool", "1.0.0", source='[source.installer]\nrun = ["/VERYSILENT", "/DIR=$Stage"]\n')

    result = world.one("install", "tool")

    assert not result.ok and "vendor installer" in result.error["message"]
    assert not (world.user / "tool" / "1.0.0" / "App").exists()


def test_the_fingerprint_of_a_version_directory_ignores_a_downloaded_app(world: World) -> None:
    """A downloaded App is a product of the version, so populating it does not change the version's fingerprint."""
    world.publish("tool", "1.0.0", tables=SHIM)
    folder = world.user / "tool" / "1.0.0"
    before = fingerprint_directory(folder)

    world.one("install", "tool")

    assert (folder / "App" / "app.exe").is_file() and fingerprint_directory(folder) == before
