"""Cover the grammar of the command line: the commands, the options after them, help and the pass-through commands.

Behaviour covered: every command and subcommand of design 10.2 parses and has an example in its help; the help lists the commands
in task order; ``config-check``, ``config-fix``, ``doctor``, ``repair-deps`` and ``update-deps`` are unknown commands, and
``--all``, ``--check``, ``--scope`` and ``--no-checksum`` are unrecognized arguments (exit 2); the spellings replaced by
``update`` and ``verify`` (``check-updates``, ``check``, ``self check-updates``, ``--check-registry``, ``--check-upstream``,
``--no-download``) are usage errors (exit 2) that print the new spelling and change nothing; ``update --check-only`` and
``--download-only`` exclude each other;
options go after the command and are never abbreviated; ``--skip-checksum`` takes no target as its reason
and accepts only the reasons ``setting`` and ``user-approved``; ``gupkg tui`` and ``gupkg manager`` start the
launchers of the same gupkg tree with the rest of the command line and return the program's exit code (an elevated shell starts them too),
and fail with a clear message when the program is not there.

Real: the argument parser and (for the pass-through commands) a real child process running fake ``.cmd`` launchers. Mocked: ``FakeSystem``
for everything else.
Out of scope: what each command does (the other ``test_cli_*`` modules) and the programs behind the pass-through commands.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from gupkg._version import __version__
from gupkg import cli
from gupkg.engine.receipts import read_receipt
from gupkg.selfmgmt.location import RunningGupkg
from gupkg.system.fake import FakeSystem
from gupkg.system.port import ProcessResult
from gupkg.system.windows import WindowsSystem
from tests.support.cli import CliWorld
from tests.support.engine import current

pytestmark = pytest.mark.unit

# Every command that the help lists.
COMMANDS = [
    "install", "update", "switch", "uninstall", "verify", "list", "info", "search", "cleanup", "link", "logs",
    "shell", "registry", "settings", "pkg", "self", "tui", "manager",
]
# The subcommands of the commands that have them.
SUBCOMMANDS = [
    ("source", "list"), ("source", "status"), ("source", "pull"), ("source", "add"), ("source", "set"), ("source", "move"), ("source", "rename"), ("source", "remove"),
    ("registry", "pull"), ("registry", "status"), ("registry", "list"), ("registry", "add"), ("registry", "remove"),
    ("pkg", "new"), ("pkg", "check"), ("pkg", "adopt"), ("pkg", "pack"), ("pkg", "pin"), ("pkg", "bundle"), ("pkg", "launchers"), ("pkg", "export"),
    ("settings", "show"), ("settings", "path"), ("settings", "init"), ("settings", "set"),
    ("self", "status"), ("self", "repair"), ("self", "update"),
]


def test_version_flag_reports_the_version(cli_world: CliWorld) -> None:
    """--version prints the running version and exits 0."""
    result = cli_world.cli("--version")

    assert result.code == 0 and result.out.strip() == f"gupkg {__version__}"


def test_no_command_prints_the_help_and_is_a_usage_error(cli_world: CliWorld) -> None:
    """Running gupkg alone shows the command list (on standard error) and exits 2."""
    result = cli_world.cli()

    assert result.code == 2 and "  update " in result.err


def test_the_help_lists_the_commands_in_task_order(cli_world: CliWorld) -> None:
    """install, update, list and info come first, then maintenance (verify among it), authoring and self."""
    text = cli_world.cli("--help").out

    order = [text.index(marker) for marker in ("  install ", "  update ", "  list ", "  info ", "maintenance:", "  verify ", "authoring:", "  pkg ", "gupkg itself:", "  self ")]
    assert order == sorted(order)
    for command in COMMANDS:
        assert f"  {command} " in text


@pytest.mark.parametrize("command", [pytest.param(name, id=name) for name in COMMANDS if name not in ("tui", "manager")])
def test_every_command_has_an_example_in_its_help(cli_world: CliWorld, command: str) -> None:
    """gupkg <command> --help shows the options and an example, and exits 0."""
    result = cli_world.cli(command, "--help")

    assert result.code == 0 and "example:" in result.out and f"gupkg {command}" in result.out


@pytest.mark.parametrize(("group", "action"), [pytest.param(*pair, id=" ".join(pair)) for pair in SUBCOMMANDS])
def test_every_subcommand_has_an_example_in_its_help(cli_world: CliWorld, group: str, action: str) -> None:
    """gupkg <group> <action> --help shows an example, and exits 0."""
    result = cli_world.cli(group, action, "--help")

    assert result.code == 0 and "example:" in result.out and f"gupkg {group} {action}" in result.out


@pytest.mark.parametrize("group", [pytest.param(name, id=name) for name in dict.fromkeys(group for group, _ in SUBCOMMANDS)])
def test_every_group_help_lists_its_actions(cli_world: CliWorld, group: str) -> None:
    """gupkg <group> --help names every action of the group, so an action can be found without reading the code."""
    result = cli_world.cli(group, "--help")

    assert result.code == 0
    for action in (action for name, action in SUBCOMMANDS if name == group):
        assert f"    {action} " in result.out


@pytest.mark.parametrize("word", [pytest.param(word, id=word.replace("-", "_")) for word in ("config-check", "config-fix", "doctor", "repair-deps", "update-deps")])
def test_the_old_commands_are_unknown(cli_world: CliWorld, word: str) -> None:
    """0.17 command names are not aliases: argparse reports an invalid choice and nothing runs."""
    result = cli_world.cli(word, ".")

    assert result.code == 2 and "invalid choice" in result.err and word in result.err


@pytest.mark.parametrize(
    "option", ["--all", "--check", "--check-only", "--scope", "--no-checksum", "--refresh-app", "--shim-linkage", "--format", "--pause", "--download-only"]
)
def test_the_other_removed_options_are_plain_unrecognized_arguments(cli_world: CliWorld, option: str) -> None:
    """Core keeps no legacy-specific code: every removed spelling is argparse's own error."""
    result = cli_world.cli("install", "tool", option)

    assert result.code == 2 and "unrecognized arguments" in result.err and option in result.err
    assert "no longer" not in result.err and "use --" not in result.err
    assert not (cli_world.user / "tool").exists()


@pytest.mark.parametrize(
    ("argv", "replacement"),
    [
        pytest.param(("check-updates", "tool"), "gupkg update NAME --download-only", id="check-updates"),
        pytest.param(("check", "tool", "--fix"), "gupkg verify [NAME] [--fix]", id="check"),
        pytest.param(("self", "check-updates"), "gupkg self update --download-only", id="self-check-updates"),
        pytest.param(("update", "tool", "--check-registry=false"), "`gupkg update` always asks the vendor", id="check-registry"),
        pytest.param(("update", "tool", "--check-upstream"), "`gupkg update` always asks the vendor", id="check-upstream"),
        pytest.param(("update", "tool", "--no-download"), "gupkg update NAME --check-only", id="no-download"),
    ],
)
def test_a_replaced_spelling_is_a_usage_error_that_names_the_new_one(cli_world: CliWorld, argv: tuple[str, ...], replacement: str) -> None:
    """A command or option that update and verify replaced is not an alias: exit 2, the new spelling printed, nothing run."""
    cli_world.publish("tool", "1.0.0")
    assert cli_world.cli("install", "tool").code == 0
    cli_world.publish("tool", "2.0.0")

    result = cli_world.cli(*argv, "--json")

    assert result.code == 2 and replacement in result.err
    assert result.document()["errors"][0]["code"] == "usage" and replacement in result.document()["errors"][0]["message"]
    assert current(cli_world.user / "tool") == "1.0.0"


def test_check_only_and_download_only_exclude_each_other(cli_world: CliWorld) -> None:
    """update takes at most one of --check-only and --download-only: both together are a usage error and nothing is written."""
    cli_world.tracker("tool")
    cli_world.announce("tool", "1.0.0")

    result = cli_world.cli("update", "tool", "--check-only", "--download-only")

    assert result.code == 2 and "not allowed with argument" in result.err
    assert not (cli_world.user / "tool" / "1.0.0").exists()


def test_options_go_after_the_command_and_are_not_abbreviated(cli_world: CliWorld) -> None:
    """An option before the command and an abbreviated option are refused; --mode no longer exists in any position (exit code 2)."""
    cli_world.publish("tool", "1.0.0")

    assert cli_world.cli("--yes", "install", "tool").code == 2
    assert cli_world.cli("install", "tool", "--ye").code == 2
    assert cli_world.cli("--mode", "user", "install", "tool").code == 2
    assert cli_world.cli("install", "tool", "--mode", "user").code == 2
    assert cli_world.cli("install", "tool").code == 0


def test_a_target_is_required_by_the_lifecycle_commands(cli_world: CliWorld) -> None:
    """install, update and the others take at least one target: there is no implicit 'everything' (no --all)."""
    for command in ("install", "update", "uninstall", "info"):
        assert cli_world.cli(command).code == 2, command


@pytest.mark.parametrize(
    ("flag", "accepted"),
    [
        pytest.param("--skip-checksum", True, id="bare"),
        pytest.param("--skip-checksum=cli", True, id="cli"),
        pytest.param("--skip-checksum=setting", True, id="setting"),
        pytest.param("--skip-checksum=user-approved", True, id="user-approved"),
        pytest.param("--skip-checksum=whatever", False, id="unknown-reason"),
        pytest.param("--skip-checksum=", True, id="empty-is-bare"),
    ],
)
def test_skip_checksum_takes_only_the_known_reasons(cli_world: CliWorld, flag: str, accepted: bool) -> None:
    """A reason other than cli, setting and user-approved is refused with exit code 2 and installs nothing."""
    cli_world.publish("tool", "1.0.0", hashed=False)

    result = cli_world.cli("install", "tool", flag)

    assert (result.code == 0) is accepted and ((cli_world.user / "tool" / "current").is_dir() is accepted)
    if not accepted:
        assert result.code == 2


def test_a_bare_skip_checksum_does_not_swallow_the_next_word(cli_world: CliWorld) -> None:
    """`install --skip-checksum tool` installs `tool` unverified: the flag takes no target as its reason."""
    cli_world.publish("tool", "1.0.0", hashed=False)

    result = cli_world.cli("install", "--skip-checksum", "tool")

    assert result.code == 0 and (cli_world.user / "tool" / "current").is_dir()


def test_the_recorded_decision_names_who_allowed_the_skip(cli_world: CliWorld) -> None:
    """The receipt records skipped-cli for the bare flag and skipped-setting / user-approved for the manager's reasons, and the warning says the same in words."""
    setting = 'because the setting checksum.missing = "install" allows it'
    for index, (flags, decision, why) in enumerate(((["--skip-checksum"], "skipped-cli", "because --skip-checksum was given"),
                                                    (["--skip-checksum=setting"], "skipped-setting", setting), ([], "skipped-setting", setting),
                                                    (["--skip-checksum=user-approved"], "user-approved", "because you allowed it"))):
        name = f"tool{index}"
        cli_world.publish(name, "1.0.0", hashed=False)
        installed = cli_world.cli("install", name, *flags)
        assert installed.code == 0 and why in installed.out + installed.err, (flags, installed)
        assert read_receipt(cli_world.user / name, "1.0.0").data["checksum"]["decision"] == decision


def test_a_missing_checksum_under_refuse_is_a_structured_error_and_never_asked_about(cli_world: CliWorld) -> None:
    """With checksum.missing = refuse and no flag, a download with no hash fails (exit 3, checksum-missing with its URL), even interactively."""
    cli_world.publish("tool", "1.0.0", hashed=False)
    assert cli_world.cli("settings", "set", "checksum.missing", "refuse").code == 0

    result = cli_world.cli("install", "tool", "--json", stdin="y\n")

    error = result.document()["results"][0]["error"]
    assert result.code == 3 and error["code"] == "checksum-missing" and error["url"].endswith("tool-1.0.0.zip")


# ---------------------------------------------------------------------------
# The pass-through commands
# ---------------------------------------------------------------------------


def stand_in(tmp_path: Path, **launchers: str) -> tuple[RunningGupkg, Path]:
    """Write a gupkg tree with fake launchers (each records its arguments and exits with its code) and describe it."""
    tree = tmp_path / "tree"
    tree.mkdir()
    record = tmp_path / "record.txt"
    for name, code in launchers.items():
        (tree / f"{name}.cmd").write_text(f'@echo off\r\n>> "{record}" echo {name} %*\r\nexit /b {code}\r\n', encoding="ascii")
    return RunningGupkg("source", tree / "gupkg", (tree,)), record


@pytest.mark.process
@pytest.mark.parametrize(
    ("argv", "recorded", "code"),
    [
        pytest.param(("tui", "C:\\opt\\tool\\1.0"), "gupkg-tui C:\\opt\\tool\\1.0", 7, id="tui"),
        pytest.param(("manager", "tui"), "gupkg-manager tui", 3, id="manager-tui"),
        pytest.param(("manager", "update", "--all", "--yes"), "gupkg-manager update --all --yes", 0, id="manager-update"),
        pytest.param(("manager", "--help"), "gupkg-manager --help", 0, id="help-goes-to-the-program"),
    ],
)
def test_the_pass_through_commands_start_the_launcher_with_the_arguments_and_pass_the_exit_code(
    tmp_path: Path, argv: tuple[str, ...], recorded: str, code: int
) -> None:
    """gupkg <program> <args> runs <program>.cmd of the same tree with those arguments and returns its exit code."""
    location, record = stand_in(tmp_path, **{"gupkg-tui": code, "gupkg-manager": code})

    result = cli.main(list(argv), system=WindowsSystem(), env={}, location=location)

    assert result == code
    assert record.read_text(encoding="ascii").strip() == recorded


def test_a_pass_through_command_records_the_launcher_and_passes_the_exit_code_on_the_fake_machine(tmp_path: Path) -> None:
    """On the fake machine the launcher path and arguments are recorded and a double's exit status is returned."""
    location, _ = stand_in(tmp_path, **{"gupkg-tui": 0})
    system = FakeSystem(tmp_path / "machine", processes={"gupkg-tui.cmd": lambda call: ProcessResult(9)})

    code = cli.main(["tui", "somewhere"], system=system, env={}, location=location)

    assert code == 9 and system.foreground_log == [[str(location.launcher_dirs[0] / "gupkg-tui.cmd"), "somewhere"]]


@pytest.mark.parametrize("word", [pytest.param(word, id=f"gupkg-{word}") for word in ("tui", "manager")])
def test_a_missing_program_is_a_clear_message_and_exit_2(tmp_path: Path, word: str, capsys: pytest.CaptureFixture[str]) -> None:
    """When the launcher is not in the gupkg tree the command says which file is missing, and starts nothing."""
    location, _ = stand_in(tmp_path)
    system = FakeSystem(tmp_path / "machine")

    code = cli.main([word, "x"], system=system, env={}, location=location)

    assert code == 2 and f"gupkg-{word}.cmd was not found" in capsys.readouterr().err
    assert system.foreground_log == []


def test_a_sandbox_that_is_an_existing_file_is_a_usage_error_not_a_traceback(cli_world: CliWorld, tmp_path: Path) -> None:
    """--sandbox naming a file cannot be made a folder: exit code 2 with a message (and a document under --json), never exit 1."""
    sandbox = tmp_path / "a-file"
    sandbox.write_text("x", encoding="utf-8")

    plain = cli_world.cli("--sandbox", str(sandbox), "list")
    machine = cli_world.cli("--sandbox", str(sandbox), "list", "--json")

    assert plain.code == 2 and "cannot set up the run in --sandbox" in plain.err and "Traceback" not in plain.err
    assert machine.code == 2 and machine.document()["errors"][0]["code"] == "usage"


@pytest.mark.parametrize("word", ["tui", "manager"])
def test_each_ui_pass_through_command_starts_from_an_elevated_shell_and_does_not_refuse(tmp_path: Path, capsys: pytest.CaptureFixture[str], word: str) -> None:
    """An elevated shell runs the program in system mode: the pass-through command starts the launcher and passes its exit code on."""
    location, _ = stand_in(tmp_path, **{f"gupkg-{word}": 0})
    system = FakeSystem(tmp_path / "machine", elevated=True, processes={f"gupkg-{word}.cmd": lambda call: ProcessResult(7)})

    code = cli.main([word, "x"], system=system, env={}, location=location)

    assert code == 7 and capsys.readouterr().err == ""
    assert system.foreground_log == [[str(location.launcher_dirs[0] / f"gupkg-{word}.cmd"), "x"]]


@pytest.mark.parametrize("word", ["tui", "manager"])
@pytest.mark.parametrize("spelling", [("--root", "D:\\r"), ("--root=D:\\r",)], ids=["separate", "equals"])
def test_root_before_a_pass_through_command_reaches_the_program_as_its_first_argument(tmp_path: Path, spelling: tuple[str, ...], word: str) -> None:
    """``gupkg --root DIR tui|manager ...`` starts the program with ``--root DIR`` before the rest of the command line."""
    location, _ = stand_in(tmp_path, **{f"gupkg-{word}": 0})
    system = FakeSystem(tmp_path / "machine", processes={f"gupkg-{word}.cmd": lambda call: ProcessResult(0)})

    code = cli.main([*spelling, word, "x"], system=system, env={}, location=location)

    assert code == 0
    assert system.foreground_log == [[str(location.launcher_dirs[0] / f"gupkg-{word}.cmd"), "--root", "D:\\r", "x"]]


@pytest.mark.parametrize(("before", "word"), [(("--settings", "X"), "manager"), (("--sandbox", "D"), "tui"), (("--root", "D:\\r", "--sandbox", "D"), "tui")])
def test_settings_and_sandbox_before_a_pass_through_command_stay_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str], before: tuple[str, ...], word: str) -> None:
    """They belong to the program (``gupkg-manager --settings PATH``): refused with a message that does not name ``--root``, nothing started."""
    location, _ = stand_in(tmp_path, **{f"gupkg-{word}": 0})
    system = FakeSystem(tmp_path / "machine")

    code = cli.main([*before, word], system=system, env={}, location=location)

    error = capsys.readouterr().err
    assert code == 2 and "--settings and --sandbox are not passed on" in error and "--root" not in error and system.foreground_log == []


def test_root_options_are_not_passed_to_a_forwarded_program(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """--settings and --sandbox before a pass-through command would silently not reach the program, so they are refused."""
    location, _ = stand_in(tmp_path, **{"gupkg-manager": 0})
    system = FakeSystem(tmp_path / "machine")

    code = cli.main(["--sandbox", str(tmp_path / "sb"), "manager", "tui"], system=system, env={}, location=location)

    assert code == 2 and "not passed on" in capsys.readouterr().err and system.foreground_log == []
