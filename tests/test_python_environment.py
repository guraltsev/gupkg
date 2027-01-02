"""Cover the recipe of the cookbook for a Python program in an environment of its own, with a real Python.

Behaviour covered: the environment that the script makes from a wheel without a network still works after gupkg moved ``App`` into place; using it adds
no file to ``App``; it works again after ``cleanup`` and ``switch``, made anew from the wheel and unpacked from ``App.7z``.

Real: the recipe as the cookbook prints it, a complete Python with its ``venv`` and ``pip``, 7-Zip, the command line and the folders. Mocked:
``FakeSystem``, which hands the calls of Python to the real one. Out of scope: what a step gets and what is refused (``test_engine_extra_files.py``).
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from gupkg.system.fake import ProcessCall
from gupkg.system.port import ProcessResult
from tests.support.cli import CliWorld

COOKBOOK = Path(__file__).resolve().parent.parent / "_docs" / "cookbook.md"
# The program says whether it runs in the environment; the template is no valid Python, as in some real packages.
PROGRAM = "import json, sys\nprint('tool', sys.prefix != sys.base_prefix)\n"
TEMPLATE = "class {{ name }}:\n"


@pytest.fixture(scope="module")
def python() -> Path:
    """Return the Python that runs the tests, without its environment, if it can make one; it is only read."""
    found = Path(sys.base_prefix) / "python.exe"
    probe = [str(found), "-I", "-B", "-c", "import venv, ensurepip; assert ensurepip.version()"]
    if not found.is_file() or subprocess.run(probe, capture_output=True, timeout=60, check=False).returncode:
        pytest.skip(f"no Python with venv and ensurepip at {found}")
    return found


def write_wheel(folder: Path) -> tuple[str, str]:
    """Write a wheel of the program into *folder*; return its name and SHA-256."""
    info = "tool-1.0.dist-info"
    files = {
        "tool/__init__.py": "", "tool/__main__.py": PROGRAM, "tool/template.py": TEMPLATE,
        f"{info}/METADATA": "Metadata-Version: 2.1\nName: tool\nVersion: 1.0\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: tests\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record = "".join(f"{name},,\n" for name in [*files, f"{info}/RECORD"])
    path = folder / "tool-1.0-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as wheel:
        for name, text in {**files, f"{info}/RECORD": record}.items():
            wheel.writestr(name, text)
    return path.name, hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.process
def test_the_environment_recipe_of_the_cookbook_works_after_the_move_and_after_every_way_back(cli_world: CliWorld, python: Path) -> None:
    """The program runs from the environment and ``verify --files`` finds nothing changed: after the install, a rebuild and an unpacking."""
    # The recipe and the script are those of the cookbook; only the names, the checksum and the Python are filled in.
    guide = COOKBOOK.read_text(encoding="utf-8").partition("\n## Install a Python program into an environment of its own\n")[2]
    recipe, script = (re.search(rf"```{kind}\n(.*?)```", guide, re.DOTALL).group(1) for kind in ("toml", "python"))
    named = 'ctx.scope.root / "python-full" / "current" / "App" / "python.exe"'
    assert named in script

    def real(call: ProcessCall) -> ProcessResult:
        """Run the call of a Python for real; its temporary files are in the work folder, where no other user can plant code."""
        assert all(".gupkg" in Path(call.env[name]).parts for name in ("TEMP", "TMP"))
        ended = subprocess.run(call.argv, cwd=call.cwd, env=call.env, capture_output=True, text=True, timeout=300, check=False)
        return ProcessResult(ended.returncode, ended.stdout + ended.stderr)

    cli_world.fake.processes["python.exe"] = real
    old, new = (cli_world.user / "tool" / version for version in ("1.0", "2.0"))
    for folder in (old / "pkg.local", old / "src", new / "App"):
        folder.mkdir(parents=True)
    wheel, sha256 = write_wheel(old / "src")
    (old / "pkg.toml").write_text(recipe.replace("tool-2.1-py3-none-any.whl", wheel).replace("0" * 64, sha256), encoding="utf-8")
    (old / "pkg.local" / "environment.py").write_text(script.replace(named, f"Path({str(python)!r})").replace(
        "import os\n", "import os\nfrom pathlib import Path\n"), encoding="utf-8")
    # Another version to switch to.
    (new / "pkg.toml").write_text("format = 2\n", encoding="utf-8")
    (new / "App" / "readme.txt").write_text("2.0", encoding="utf-8")

    def works() -> None:
        """Check the program as its shim starts it, and then that using it left no trace in ``App``."""
        program = cli_world.user / "tool" / "current" / "App" / ".venv" / "Scripts" / "python.exe"
        # No -B here: Python would write bytecode into App if the recipe had not compiled every module.
        used = subprocess.run([program, "-I", "-m", "tool"], capture_output=True, text=True, timeout=60, check=False)
        assert (used.returncode, used.stdout) == (0, "tool True\n"), used.stderr
        checked = cli_world.cli("verify", "tool", "--files")
        assert checked.code == 0, checked.out + checked.err

    def leave_and_return() -> None:
        """Go to the other version, let ``cleanup`` delete the environment, and come back."""
        assert cli_world.cli("install", "tool@2.0").code == 0
        assert cli_world.cli("cleanup", "tool", "--keep", "0").code == 0 and not (old / "App").exists()
        assert cli_world.cli("switch", "tool", "1.0").code == 0

    # Made in the work folder and moved into place.
    installed = cli_world.cli("install", "tool@1.0")
    assert installed.code == 0, installed.out + installed.err
    works()

    # Made again from the wheel.
    leave_and_return()
    works()

    # Unpacked from App.7z, without the wheel.
    assert cli_world.cli("pkg", "pack", "tool@1.0").code == 0
    (old / "src" / wheel).unlink()
    leave_and_return()
    works()
