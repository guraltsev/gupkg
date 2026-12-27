"""Cover ``tools/install_local.py``: installing the working tree without a release.

Behaviour covered: the local number follows every one that exists and sorts between two releases; the build takes edited and new
files of the working tree but no ignored or deleted ones, and declares the local version; the command for administrator rights keeps
paths with spaces and quotes whole and returns the exit code.

Real: Git, files and Windows PowerShell. Mocked: nothing. Out of scope: the build and the bootstrap (their own tests), and the prompt
for administrator rights (manual).
"""

from __future__ import annotations

import runpy
import subprocess
import sys
from pathlib import Path

import pytest

from gupkg.model.version import compare_versions

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import install_local  # noqa: E402


@pytest.mark.unit
def test_the_local_version_follows_the_existing_ones_and_gives_way_to_the_next_release() -> None:
    """Nothing installed is overwritten, and ``gupkg self update`` goes on to the next published version."""
    version = install_local.next_version("1.1.23", ["1.1.22.9", "1.1.23", "1.1.23.1", "current"])

    assert version == "1.1.23.2"
    assert compare_versions("1.1.23", version) < 0 < compare_versions("1.1.24", version)


@pytest.mark.unit
def test_the_update_recipe_of_gupkg_can_read_a_local_version() -> None:
    """The recipe compares the major number of the running version; one that it cannot read ends every later ``gupkg self update``."""
    version = install_local.next_version("1.1.23", [])

    assert runpy.run_path(str(ROOT / "src" / "pkg.local" / "releases.py"))["version_key"](version)[0] == 1


@pytest.mark.process
def test_the_copy_holds_the_working_tree_and_declares_the_local_version(tmp_path: Path) -> None:
    """Uncommitted edits and new files are built; an ignored file and one that was deleted are not."""
    # Arrange: a checkout with an edited, a new, an ignored and a deleted file.
    root = tmp_path / "checkout"
    package = root / "src" / "gupkg"
    package.mkdir(parents=True)
    (package / "_version.py").write_text('"""Version."""\n\n__version__ = "1.2.3"\n', encoding="utf-8")
    for name in ("edited.py", "deleted.py"):
        (package / name).write_text("old", encoding="utf-8")
    (root / ".gitignore").write_text("*.log\n", encoding="utf-8")
    for arguments in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-qm", "x"]):
        subprocess.run(["git", *arguments], cwd=root, check=True, capture_output=True)
    (package / "edited.py").write_text("new", encoding="utf-8")
    (package / "added.py").write_text("added", encoding="utf-8")
    (package / "run.log").write_text("log", encoding="utf-8")
    (package / "deleted.py").unlink()

    # Act.
    install_local.copy_source(root, tmp_path / "copy", "1.2.3.1")

    # Assert.
    copied = tmp_path / "copy" / "src" / "gupkg"
    assert sorted(item.name for item in copied.iterdir()) == ["_version.py", "added.py", "edited.py"]
    assert (copied / "edited.py").read_text(encoding="utf-8") == "new"
    assert '__version__ = "1.2.3.1"' in (copied / "_version.py").read_text(encoding="utf-8")


@pytest.mark.process
def test_the_command_for_administrator_rights_passes_paths_whole_and_returns_the_exit_code(tmp_path: Path) -> None:
    """Run without the rights themselves (``-Verb RunAs`` taken out), the command reaches the script with its arguments and its exit code."""
    # Arrange: a script in a folder with a space and a quote, which writes down what it receives and succeeds.
    folder = tmp_path / "it's a folder"
    folder.mkdir()
    script = folder / "script.ps1"
    script.write_text('param($Scope, $Source)\nSet-Content -LiteralPath "$PSScriptRoot\\out.txt" -Value "$Scope|$Source"\nexit 0\n', encoding="utf-8")
    command = install_local.bootstrap_command("system", folder / "a b.zip", "00")
    start = command.index("-File")
    command = [*command[:start], "-File", str(script), "-Scope", "system", "-Source", str(folder / "a b.zip")]

    # Act: the same command line, without the prompt and the window.
    elevated = install_local.elevated_command(command)
    elevated[-1] = elevated[-1].replace("-Verb RunAs ", "-WindowStyle Hidden ")
    done = subprocess.run(elevated, capture_output=True, text=True, timeout=60)

    # Assert.
    assert done.returncode == 0, done.stderr
    assert (folder / "out.txt").read_text(encoding="utf-8").strip() == f"system|{folder / 'a b.zip'}"
