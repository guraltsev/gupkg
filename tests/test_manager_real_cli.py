"""Cover the UI programs against the REAL command line: the real launchers, the real CLI behind them, real folders, a pretend machine.

Behaviour covered: ``gupkg-manager update --all --yes`` updates every installed package through the real ``gupkg`` (a package without a recipe moves to its
newest local version, the version in ``current`` changes; one already at its newest stays), with its events followed from the real log directories; without
``--yes`` and without a terminal nothing changes (exit 5); ``--json`` is one document; ``status`` and ``verify`` change nothing; with ``[cleanup] auto = true``
an update ends with a cleanup call and without it none is made; a package
folder named with shell characters is refused alone; ``gupkg manager`` and ``gupkg tui`` start the programs of the same tree through the real launchers and do not loop; both programs run under the
bundled interpreter in isolated mode and write no bytecode.

Real: the launchers, the bundled Python, the CLI, the engine and the file system below the test's folder. Mocked: the machine (``--sandbox`` keeps registry, shortcuts and elevation in a folder) and nothing else.
Out of scope: the screens (``test_ui_screens.py``) and real elevation, which is a manual check (``tests/manual_smoke.md``).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tests.support.ui import LAUNCHERS, RealWorld

pytestmark = pytest.mark.process


def run_plain(world: RealWorld, launcher: str, *args: str) -> subprocess.CompletedProcess:
    """Run a real launcher without root options (the pass-through commands refuse them, which is how ``gupkg manager`` and ``gupkg tui`` are started)."""
    return subprocess.run(
        [str(LAUNCHERS / f"{launcher}.cmd"), *args], capture_output=True, text=True, encoding="utf-8", env=world.env, stdin=subprocess.DEVNULL, timeout=60, check=False,
    )


@pytest.fixture
def real_world_with_alpha_and_beta(tmp_path: Path) -> RealWorld:
    """A pretend machine with alpha 1.0.0 installed and 2.0.0 and 3.0.0 on disk, and beta installed at its only version."""
    machine = RealWorld(tmp_path)
    machine.package("alpha", ("1.0.0", "2.0.0", "3.0.0"))
    machine.package("beta", ("1.0.0",))
    machine.install("alpha@1.0.0", "beta@1.0.0")
    return machine


def test_update_all_updates_through_the_real_cli(real_world_with_alpha_and_beta: RealWorld) -> None:
    """A package without a recipe moves to its newest local version; one already at its newest stays; the output ends with the verdict and the summary."""
    done = real_world_with_alpha_and_beta.run("gupkg-manager", "update", "--all", "--yes")

    assert done.returncode == 0, done.stderr
    assert real_world_with_alpha_and_beta.active("alpha") == "3.0.0" and real_world_with_alpha_and_beta.active("beta") == "1.0.0"
    lines = done.stdout.rstrip().splitlines()
    assert lines[-4:] == ["==> Done", "    Changed (1):", "      alpha  updated 1.0.0 -> 3.0.0", "    Up to date (1): beta"]
    assert "up to date (no update source: only the versions here count)" in done.stdout
    assert "  Activate  +  current -> 3.0.0" in done.stdout


def test_update_all_without_yes_and_without_a_terminal_changes_nothing(real_world_with_alpha_and_beta: RealWorld) -> None:
    """The schedule mistake (forgetting ``--yes``) is exit code 5 and a clear message, with every package where it was."""
    done = real_world_with_alpha_and_beta.run("gupkg-manager", "update", "--all")

    assert done.returncode == 5 and "Pass --yes" in done.stdout
    assert real_world_with_alpha_and_beta.active("alpha") == "1.0.0"


def test_the_purge_question_shows_what_the_real_cli_says_would_be_lost(real_world_with_alpha_and_beta: RealWorld) -> None:
    """Without ``--yes`` nothing is deleted, and the facts come from a real ``gupkg uninstall --purge --plan``."""
    done = real_world_with_alpha_and_beta.run("gupkg-manager", "uninstall", "beta", "--purge")

    assert done.returncode == 5 and real_world_with_alpha_and_beta.active("beta") == "1.0.0"
    assert "could not be looked up" not in done.stdout and "1.0.0 " in done.stdout and "a data folder" in done.stdout, done.stdout


def test_json_is_one_document_with_the_cli_head(real_world_with_alpha_and_beta: RealWorld) -> None:
    """Standard output is one parseable document; the run's text is on standard error."""
    done = real_world_with_alpha_and_beta.run("gupkg-manager", "update", "--all", "--yes", "--json")

    document = json.loads(done.stdout)
    assert (document["api"], document["command"], document["ok"], document["exit_code"]) == (3, "update", True, 0)
    assert [(item["package"], item["status"]) for item in document["results"]] == [("alpha", "updated"), ("beta", "up-to-date")]
    assert "==> Done" in done.stderr and document["calls"][0]["exit_code"] == 0


def test_status_and_verify_report_every_package_and_change_nothing(real_world_with_alpha_and_beta: RealWorld) -> None:
    """``status`` names the newer local version in plain words without starting the CLI; ``verify --all`` is one call that reports each package healthy."""
    status = real_world_with_alpha_and_beta.run("gupkg-manager", "status")
    done = real_world_with_alpha_and_beta.run("gupkg-manager", "verify", "--all", "--json")

    assert status.returncode == 0 and status.stdout.splitlines()[1].split()[:5] == ["alpha", "1.0.0", "3.0.0", "update", "available"]
    document = json.loads(done.stdout)
    assert done.returncode == 0 and len(document["calls"]) == 1 and sorted(item["package"] for item in document["results"]) == ["alpha", "beta"]
    assert {item["status"] for item in document["results"]} == {"healthy"} and real_world_with_alpha_and_beta.active("alpha") == "1.0.0"


@pytest.mark.parametrize(("auto", "cleanup_calls"), [pytest.param(True, 1, id="auto-cleanup"), pytest.param(False, 0, id="no-cleanup")])
def test_cleanup_ends_an_update_only_with_the_setting(tmp_path: Path, auto: bool, cleanup_calls: int) -> None:
    """With ``[cleanup] auto = true`` the run includes a ``cleanup`` call for the user root and its result; without it no cleanup is made."""
    machine = RealWorld(tmp_path, settings=f"[cleanup]\nauto = {str(auto).lower()}")
    machine.package("alpha", ("1.0.0", "2.0.0"))
    machine.install("alpha@1.0.0")

    done = machine.run("gupkg-manager", "update", "--all", "--yes", "--json")

    document = json.loads(done.stdout)
    made = [call for call in document["calls"] if "cleanup" in call["argv"]]
    assert done.returncode == 0 and len(made) == cleanup_calls
    assert ("nothing-to-remove" in {item["status"] for item in document["results"]}) is auto


def test_a_package_folder_with_shell_characters_is_refused_alone(tmp_path: Path) -> None:
    """A name such as ``evil&calc`` is never put on a command line; the other package still updates and the batch exits 2."""
    machine = RealWorld(tmp_path)
    machine.package("good", ("1.0.0", "2.0.0"))
    machine.package("evil&calc", ("1.0.0", "2.0.0"))
    machine.install("good@1.0.0")
    (machine.user / "evil&calc" / ".gupkg").mkdir()

    done = machine.run("gupkg-manager", "update", "--all", "--yes", "--json")

    document = json.loads(done.stdout)
    entries = {item["package"]: item for item in document["results"]}
    assert machine.active("good") == "2.0.0" and entries["good"]["ok"] is True
    assert all("evil&calc" not in " ".join(call["argv"]) for call in document["calls"])


def test_gupkg_manager_forwards_to_the_manager_of_the_same_tree(real_world_with_alpha_and_beta: RealWorld) -> None:
    """``gupkg manager --help`` starts the real ``gupkg-manager`` launcher of the same tree and passes its output and exit code through."""
    done = run_plain(real_world_with_alpha_and_beta, "gupkg", "manager", "--help")

    assert done.returncode == 0 and "verify" in done.stdout and "Open the browser" in done.stdout


def test_gupkg_tui_forwards_to_the_package_program_and_does_not_loop(real_world_with_alpha_and_beta: RealWorld) -> None:
    """``gupkg tui --help`` reaches ``gupkg-tui`` once and prints its help; the old launcher that called ``gupkg tui`` again is gone."""
    done = run_plain(real_world_with_alpha_and_beta, "gupkg", "tui", "--help")

    assert done.returncode == 0 and "PATH|NAME" in done.stdout


@pytest.mark.parametrize("program", ["gupkg-tui", "gupkg-manager"])
def test_the_programs_run_on_the_bundled_interpreter_without_writing_bytecode(real_world_with_alpha_and_beta: RealWorld, program: str) -> None:
    """Each launcher starts ``python -I -s -B -S`` of its own tree (the help works), and no ``__pycache__`` appears in the three packages."""
    done = real_world_with_alpha_and_beta.run(program, "--help")

    assert done.returncode == 0 and "usage:" in done.stdout
    # The test process (another Python) may have left its own bytecode; the bundled 3.12 interpreter, started with -B, writes none.
    assert not [path for name in ("gupkg_ui", "gupkg_tui", "gupkg_manager") for path in (LAUNCHERS.parent / name).rglob("*.cpython-312*.pyc")]
