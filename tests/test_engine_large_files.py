"""Count how often a file that may be as large as a game is read and written on its way into ``App``, so that no needless pass comes back.

Behaviour covered: the reads and writes for a download, a file in ``src``, one behind a ``source:`` address, a file of ``[[source.extra]]``, a
vendor installer and an ``App.7z``, in a normal run, in an administrator run from a folder that only administrators can change, in one
from a folder that everybody can change, and in one from such a folder on another drive than the root.

Real: the command line, the engine, the folders and, for ``App.7z``, 7-Zip. Mocked: ``FakeSystem`` with its network and its judgement of
folders; the vendor's installer and ``innoextract`` are process doubles, and another drive is an answer about the one that there is. What a program reads is not seen: one pass of 7-Zip over an
``App.7z`` and its writing of ``App`` come on top.
"""

from __future__ import annotations

import builtins
import hashlib
import io
import os
import random
import shutil
import stat
from pathlib import Path
from typing import Any

import pytest

from gupkg.engine import holding
from gupkg.system.port import ProcessResult
from tests.support.cli import CliWorld
from tests.support.engine import BASE_URL, zip_bytes

# What a run can be; the last two read from a folder that standard users can change.
RUNS = ("user", "administrator", "everybody's folder", "everybody's other drive")
# A file that cannot be compressed, so that the archive and the unpacked program are as large as each other, and a second one beside it.
SIZE = 400_000
DATA = random.Random(1).randbytes(SIZE)
BIG, SECOND = zip_bytes({"game.exe": DATA}), random.Random(2).randbytes(SIZE)


class Counted:
    """A file whose bytes are counted; everything else is that of the real file."""

    def __init__(self, file: Any, totals: dict[str, int]) -> None:
        self._file, self._totals = file, totals

    def __getattr__(self, name: str) -> Any:
        """Return what the real file has."""
        return getattr(self._file, name)

    def __enter__(self) -> Counted:
        """Enter the real file and go on counting."""
        self._file.__enter__()
        return self

    def __exit__(self, *details: Any) -> Any:
        """Close the real file."""
        return self._file.__exit__(*details)

    def read(self, *size: int) -> bytes:
        """Read and count."""
        data = self._file.read(*size)
        self._totals["read"] += len(data)
        return data

    def readinto(self, buffer: Any) -> int:
        """Read into *buffer* and count."""
        size = self._file.readinto(buffer)
        self._totals["read"] += size or 0
        return size

    def write(self, data: Any) -> int:
        """Write and count; what goes into no file is not written."""
        size = self._file.write(data)
        self._totals["written"] += size if self._file.name != "nul" else 0
        return size


@pytest.fixture
def totals(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Return the bytes that are read and written from now on through Python's own files."""
    real, counted = builtins.open, {"read": 0, "written": 0}

    def _open(path: Any, mode: str = "r", *words: Any, **options: Any) -> Any:
        """Open the file, and count it when it is opened for bytes."""
        file = real(path, mode, *words, **options)
        return Counted(file, counted) if "b" in mode and isinstance(path, (str, os.PathLike)) else file

    monkeypatch.setattr(builtins, "open", _open)
    monkeypatch.setattr(io, "open", _open)
    return counted


def digest(data: bytes) -> str:
    """Return the SHA-256 of *data*."""
    return hashlib.sha256(data).hexdigest()


def passes(world: CliWorld, totals: dict[str, int], name: str) -> tuple[int, int]:
    """Install *name* and return how many times as much as one large file was read and written."""
    totals.update(read=0, written=0)
    found = world.cli("install", name, "--json").document()["results"][0]
    assert found["ok"], str(found["error"])
    return round(totals["read"] / SIZE), round(totals["written"] / SIZE)


def machine(tmp_path: Path, run: str) -> tuple[CliWorld, Path]:
    """Return a machine for a kind of run and the folder of its source ``games``."""
    world, games = CliWorld(tmp_path / "machine", elevated=run != "user"), tmp_path / "games"
    games.mkdir()
    assert world.cli("source", "add", "games", str(games)).code == 0
    if run.startswith("everybody"):
        world.fake.untrusted_dirs.add(games)
    return world, games


def put(folder: Path, recipe: str, files: dict[str, bytes]) -> None:
    """Write a version folder with *files* in its ``src`` and a step that unpacks the extra file, and one that could start it."""
    (folder / "src").mkdir(parents=True)
    (folder / "pkg.local").mkdir()
    (folder / "pkg.toml").write_text(f"format = 2\n{recipe}", encoding="utf-8")
    (folder / "pkg.local" / "step.py").write_text("PKG_MODULE_API = 2\ndef populate(ctx):\n    ctx.unpack('big.zip')\n", encoding="utf-8")
    (folder / "pkg.local" / "start.py").write_text("PKG_MODULE_API = 2\ndef populate(ctx):\n    (ctx.paths.app / 'a.txt').write_text('a')\nprepare = populate\n", encoding="utf-8")
    for name, data in files.items():
        (folder / "src" / name).write_bytes(data)


SUM = f'sha256 = "{digest(BIG)}"\n'
EXTRA = '[source]\nscript = "pkg.local/step.py"\n[[source.extra]]\nfile = "big.zip"\n' + SUM
START = f'[source]\nscript = "pkg.local/start.py"\n[[source.extra]]\nfile = "patch.bat"\nsha256 = "{digest(SECOND)}"\n'
MAIN = f'[source]\nfile = "patch.bat"\nsha256 = "{digest(SECOND)}"\n[[prepare]]\nmodule = "pkg.local/start.py"\n'
SETUP = f'[source]\nfile = "setup.exe"\n{SUM}[source.installer]\n%s\nfiles = {{"setup-1.bin" = "{digest(SECOND)}"}}\n'
# The recipe, the files in src, and how often a large file is read and written in each run. Every time includes the list of App: one read.
WAYS = {
    "download": (f'[source]\ndownload_url = "{BASE_URL}/big.zip"\n{SUM}', (), [(3, 2)] * 4),
    "file-in-src": (f'[source]\nfile = "big.zip"\n{SUM}', ("big.zip",), [(3, 1)] * 4),
    "source-address": (f'[source]\ndownload_url = "source:games/pay/big.zip"\n{SUM}', (), [(3, 1)] * 4),
    "extra-file": (EXTRA, ("big.zip",), [(3, 1)] * 4),
    "file-that-may-be-started": (MAIN, ("patch.bat",), [(3, 1), (3, 1), (3, 1), (3, 2)]),
    "extra-file-that-may-be-started": (START, ("patch.bat",), [(1, 0), (1, 0), (1, 0), (1, 1)]),
    "extra-download": (f'{EXTRA}download_url = "{BASE_URL}/big.zip"\n', (), [(3, 2)] * 4),
    "installer-that-runs": (SETUP % 'run = ["/DIR=$Stage"]', ("setup.exe", "setup-1.bin"), [(2, 0), (2, 0), (2, 0), (2, 2)]),
    "installer-that-is-unpacked": (SETUP % "extract = true", ("setup.exe", "setup-1.bin"), [(2, 0)] * 4),
    "downloaded-installer": (f'[source]\ndownload_url = "{BASE_URL}/setup.exe"\n{SUM}[source.installer]\nrun = ["/DIR=$Stage"]\n', (), [(1, 1)] * 4),
}


@pytest.mark.unit
@pytest.mark.parametrize("way", list(WAYS), ids=list(WAYS))
def test_a_large_file_is_read_once_for_its_checksum_and_copied_only_across_drives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, totals: dict[str, int], way: str,
) -> None:
    """Only what an administrator run may start from everybody's folder on another drive is copied, and the read-only mark of a file stays."""
    recipe, files, expected = WAYS[way]

    def _install(call: Any) -> ProcessResult:
        """Write a small program, as the installer or the unpacker."""
        words = call.argv
        folder = Path(words[words.index("--output-dir") + 1]) / "app" if "--output-dir" in words else Path(words[1].removeprefix("/DIR="))
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "game.exe").write_text("game", encoding="utf-8")
        return ProcessResult(0, "")

    found = []
    for number, run in enumerate(RUNS):
        world, games = machine(tmp_path / str(number), run)
        if "other drive" in run:
            monkeypatch.setattr(holding, "on_same_drive", lambda path, folder: False)
        world.fake.processes |= {"setup.exe": _install, "innoextract.exe": _install}
        for name in ("big.zip", "setup.exe"):
            world.fake.add_url(f"{BASE_URL}/{name}", BIG)
        (games / "pay").mkdir()
        (games / "pay" / "big.zip").write_bytes(BIG)
        for folder in (games, world.system_root if run != "user" else world.user):
            put(folder / "game" / "1.0", recipe, {name: SECOND if name in ("setup-1.bin", "patch.bat") else BIG for name in files if folder == games})
        originals = list((games / "game" / "1.0" / "src").iterdir())
        for path in originals:
            path.chmod(stat.S_IREAD)
        found.append(passes(world, totals, "game"))
        assert all(path.stat().st_nlink == 1 and not path.stat().st_mode & stat.S_IWRITE for path in originals)

    assert found == expected, f"(read, written) in {RUNS}"


@pytest.mark.unit
def test_a_download_that_is_kept_in_the_root_is_neither_read_nor_written_again(tmp_path: Path, totals: dict[str, int]) -> None:
    """It is moved there, so the numbers are those of a download that is not kept."""
    world, _ = machine(tmp_path, "user")
    world.fake.add_url(f"{BASE_URL}/big.zip", BIG)
    recipe, _, expected = WAYS["download"]
    put(world.user / "game" / "1.0", recipe, {})
    assert world.cli("settings", "set", "install.keep_sources", "root").code == 0

    assert passes(world, totals, "game") == expected[0]
    assert (world.user / "game" / "1.0" / "src" / "big.zip").stat().st_size == len(BIG)


@pytest.mark.process
@pytest.mark.parametrize("run", RUNS[:2], ids=["user", "administrator"])
def test_an_archive_of_a_source_is_not_copied_and_its_files_are_read_once(tmp_path: Path, totals: dict[str, int], run: str) -> None:
    """7-Zip reads the archive where it is; gupkg reads the unpacked files once for their list and the comparison with the other list."""
    world, games = machine(tmp_path, run)
    root = world.system_root if run != "user" else world.user
    (root / "game" / "1.0" / "App").mkdir(parents=True)
    (root / "game" / "1.0" / "App" / "game.exe").write_bytes(DATA)
    (root / "game" / "1.0" / "pkg.toml").write_text("format = 2\n", encoding="utf-8")
    assert world.cli("install", "game").code == 0 and world.cli("pkg", "pack", "game@1.0", "-o", "games").code == 0
    shutil.rmtree(root / "game")

    assert passes(world, totals, "game") == (1, 0)
    assert (root / "game" / "1.0" / "App" / "game.exe").read_bytes() == DATA
