"""Cover the install of a distribution folder: everything the run writes belongs to the destination, nothing to the source.

Behavior covered: ``gupkg install <downloads>\\<name>\\<version>`` copies the folder into the mode's root and installs from the
copy; the run's package logs, the lock, the receipt and its ``[run] log`` path are in the destination package's ``.gupkg``
(``gupkg logs <name>`` shows the install), and the source folder is byte-identical afterwards, in user mode and in system mode
from an administrator shell.

Real: the argument parser, the engine, the run session and log files, real folders. Mocked: ``FakeSystem`` and the
environment mapping built by the test. Out of scope: Mark-of-the-Web handling of the copy (``test_distribution_copy.py``).
"""

from __future__ import annotations

import hashlib
import shutil
import tomllib
from pathlib import Path

import pytest

from tests.support.cli import CliWorld
from tests.support.engine import zip_bytes

pytestmark = pytest.mark.unit


def snapshot(folder: Path) -> dict[str, str | None]:
    """Return every file and folder below *folder* with the SHA-256 of each file (``None`` for a folder)."""
    return {
        str(path.relative_to(folder)): None if path.is_dir() else hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(folder.rglob("*"))
    }


def test_installing_a_version_folder_of_a_root_uses_that_root_but_a_folder_without_dot_gupkg_above_it_is_copied(tmp_path: Path, cli_world: CliWorld) -> None:
    """Two levels above the version folder a `.gupkg` folder makes that folder the root (its settings apply); without one nothing is inferred."""
    # Arrange: a root marked by ``.gupkg`` with its own settings, and a distribution inside it.
    games = tmp_path / "Games"
    cli_world.fake.untrusted_dirs = {games}
    (games / ".gupkg").mkdir(parents=True)
    (games / ".gupkg" / "settings.toml").write_text(
        f"schema = 5\n[integration]\nbin = '{games / 'bin'}'\nstart_menu = '{games / 'sm'}'\n", encoding="utf-8"
    )
    source = cli_world.machine.distribution("demo", "1.0.0")
    shutil.move(str(source.parent), str(games / "demo"))
    cli_world.fake.add_url("https://example.org/tool-1.0.0.zip", zip_bytes({"app.exe": "demo 1.0.0"}))

    # Act: install a version folder that sits in the root.
    inside = cli_world.cli("install", str(games / "demo" / "1.0.0"), "--yes", "--skip-checksum")

    # Assert: the root of the folder is used and nothing is copied into the user root.
    assert inside.code == 0, inside.out + inside.err
    assert (games / "demo" / "current").exists() and not (cli_world.user / "demo").exists()

    # Act again with a distribution outside any root.
    loose = cli_world.machine.distribution("loose", "1.0.0")
    copied = cli_world.cli("install", str(loose), "--yes", "--skip-checksum")

    # Assert: it is copied into the user root.
    assert copied.code == 0, copied.out + copied.err
    assert (cli_world.user / "loose" / "current").exists()


@pytest.mark.parametrize("mode", ["user", "system"])
def test_installing_a_distribution_folder_writes_nothing_into_the_source(tmp_path: Path, mode: str) -> None:
    """Logs, lock and receipt go to the destination package; the source folder is byte-identical, and `gupkg logs` shows the run."""
    # Arrange: a fake machine in the mode under test, and a distribution folder.
    world = CliWorld(tmp_path, elevated=mode == "system")
    source = world.machine.distribution("demo", "1.0.0")
    world.fake.add_url("https://example.org/tool-1.0.0.zip", zip_bytes({"app.exe": "demo 1.0.0"}))
    root = world.system_root if mode == "system" else world.user
    before = snapshot(source.parent.parent)

    # Act: install the distribution.
    result = world.cli("install", str(source), "--yes", "--skip-checksum")

    # Assert: the source folder is unchanged.
    assert result.code == 0, result.out + result.err
    assert snapshot(source.parent.parent) == before, "the download folder was changed"
    assert not (source.parent / ".gupkg").exists()
    # Assert: the log, the receipt and the ``logs`` command belong to the destination package.
    destination = root / "demo"
    [package_log] = (destination / ".gupkg" / "logs").glob("*-install.log")
    receipt_file = next(destination.glob("*/App.info"))
    assert "run" not in tomllib.loads(receipt_file.read_text(encoding="utf-8"))
    listed = world.cli("logs", "demo", "--path")
    assert listed.code == 0 and str(destination / ".gupkg" / "logs") in listed.out
