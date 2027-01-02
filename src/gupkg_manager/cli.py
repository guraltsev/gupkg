"""The command line of ``gupkg-manager``: the browser, and the commands that schedules and scripts run (issue 038, section 3.5).

``gupkg-manager`` (or ``gupkg-manager tui``) opens the browser over every package. The other commands use the same words as the browser's keys and act
on named packages or on ``--all``:

- ``status [--json]``: one line per package (installed version, newest version known here, status, where its recipe is from); it never contacts a vendor;
- ``update <names>|--all [--check-only|--download-only] [--refresh-recipe]``: ask each package's vendor, download and verify the new version and
  switch to it; ``--check-only`` reports and changes nothing, ``--download-only`` prepares and switches nothing, ``--refresh-recipe`` first
  replaces each package's own update recipe with the one of its source;
- ``verify <names>|--all [--fix]``, ``repair <names>|--all``, ``install <names>``, ``uninstall <names> [--purge]``;
- ``pull``: refresh the caches of the remote sources (``sync`` is its older name).

A command that changes something says in plain words what will happen and asks once (``--yes`` answers). The program manages the scope of its own
process: an administrator's shell the system root, any other shell the user's. Every command but ``pull`` and ``status`` takes ``--json`` for one result
document on standard output (human text then goes to standard error). Everything the manager does to a package is a call to the ``gupkg`` of the same
gupkg tree. The removed spellings (``check-updates``, ``check``) are usage errors that print the new spelling.

Usage and API
-------------
Call ``main(argv)`` from Python or run ``gupkg-manager``. Exit codes follow the CLI (0 ok, 2 usage or configuration, 3 an operation failed or was
refused, 4 internal error, 5 declined or input needed, 6 a newer gupkg is needed): a batch returns the highest code of its targets.
``--settings PATH``, ``--root DIR`` and ``--sandbox DIR`` (before the command) are relayed to every ``gupkg`` call.

Implementation Approach
-----------------------
Each command reads the inventory, selects its packages (``gupkg_manager.batch``), and runs them through a ``BatchSession`` whose sink prints to the
console. A person at a terminal is asked once for the batch and once per package whose download nothing vouches for (``checksum.missing = "ask"``);
a schedule (``--yes``, no terminal, ``--json``) is never asked, so ``ask`` behaves as ``refuse`` and a batch that cannot be confirmed is exit code 5
with nothing changed.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Mapping, Sequence
from typing import TextIO

from gupkg.report.events import API_VERSION
from gupkg.report.results import dumps
from gupkg.selfmgmt.location import RunningGupkg
from gupkg.system.port import System
from gupkg_ui.console import ConsoleSink, closing_text, configure_streams, console_ask_checksum, console_confirm, outcome_document
from gupkg_ui.flows import purge_facts, run_operation
from gupkg_ui.interaction import Interaction
from gupkg_ui.plans import PackageRow
from gupkg_ui.reads import Reads
from gupkg_ui.render import literal
from gupkg_ui.session import EXIT_FAILED, EXIT_INPUT, BatchOutcome, BatchSession, Step
from gupkg_ui.startup import StartupError, UiEnvironment, add_root_options, build_environment

from .app.app import ManagerApp
from .batch import left_out, load_inventory, named, pick, repair_all, update_all, verify_all

# Program name used in messages and as the parser's ``prog``.
PROGRAM = "gupkg-manager"
# The commands that were removed (issue 038), and what to type instead. They are usage errors, never aliases.
_REMOVED = {
    "check-updates": f"`{PROGRAM} check-updates` was removed: use `{PROGRAM} update --all --download-only` (prepare, switch nothing) "
                     f"or `{PROGRAM} update --all --check-only` (report, change nothing)",
    "check": f"`{PROGRAM} check` was renamed: use `{PROGRAM} verify --all [--fix]`",
}
# The root options that take a value in the next word (``gupkg_ui.startup.add_root_options``).
_VALUE_OPTIONS = frozenset({"--settings", "--root", "--sandbox"})
# The update variants, by the option that selects them.
_MODES = {"check_only": "check-only", "download_only": "download-only"}


def main(
    argv: Sequence[str] | None = None,
    *,
    location: RunningGupkg | None = None,
    system: System | None = None,
    env: Mapping[str, str] | None = None,
    command: Sequence[str] | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    reads: Reads | None = None,
) -> int:
    """Run one ``gupkg-manager`` command line and return its exit code.

    Parameters
    ----------
    argv : sequence of str, optional
        The arguments without the program name; ``sys.argv[1:]`` by default.
    location, system, env : optional
        Where this gupkg lives, the machine boundary and the environment; the real ones by default.
    command : sequence of str, optional
        The program that stands for ``gupkg``; the sibling ``gupkg.cmd`` by default. Tests pass a double.
    stdin, stdout, stderr : TextIO, optional
        The standard streams; the process's by default.
    reads : Reads, optional
        A replacement for the in-process reads (tests pass a double that serves recorded documents).

    Returns
    -------
    int
        The exit code (0 ok, 2 usage or configuration, 3 failed or refused, 4 internal, 5 declined or input needed).
    """
    # Choose the streams; a removed spelling is a usage error that names the new one.
    out, err, source = stdout or sys.stdout, stderr or sys.stderr, stdin or sys.stdin
    configure_streams(out, err)
    words = list(sys.argv[1:] if argv is None else argv)
    removed = _REMOVED.get(_command_word(words) or "")
    if removed is not None:
        print(f"{PROGRAM}: error: {removed}", file=err)
        return 2

    # Parse the command line; a parser exit becomes a return code.
    parser = _parser()
    try:
        args = parser.parse_args(words)
    except SystemExit as stop:
        return int(stop.code or 0)
    problem = _selection_problem(args)
    if problem is not None:
        print(f"{PROGRAM}: error: {problem}", file=err)
        return 2

    # Start: find the sibling gupkg, build the run's scope and read its settings.
    try:
        environment = build_environment(args, location=location, system=system, env=env, command=command, reads=reads)
    except StartupError as error:
        print(f"{PROGRAM}: error: {error}", file=err)
        return error.code
    if args.command in (None, "tui"):
        return _tui(environment, source, out, err)

    # The commands run on the event loop of this process; every change is a child process.
    return asyncio.run(_command(args, environment, source, out, err))


# ---------------------------------------------------------------------------
# The commands
# ---------------------------------------------------------------------------


async def _command(args: argparse.Namespace, environment: UiEnvironment, stdin: TextIO, stdout: TextIO, stderr: TextIO) -> int:
    """Run one command on its packages and print the result; return the exit code."""
    # Human text goes to standard error when standard output carries the document.
    stream = stderr if args.json else stdout
    command = args.command
    if command in ("pull", "sync"):
        return await _pull(environment, stream)

    # Inventory: one read-only read, in-process; without it nothing can be selected.
    try:
        rows = await load_inventory(environment, available=command == "install")
    except Exception as error:  # noqa: BLE001 - any failure of the read is shown, never dropped
        print(f"{PROGRAM}: error: the package list could not be read: {error}", file=stderr)
        return EXIT_FAILED
    if command == "status":
        return _status(rows, stdout, json=args.json)
    chosen = named(rows, args.names) if args.names else pick(rows, command)
    passed: list[str] = []
    if command == "update" and not args.names:
        passed = left_out(rows)
    elif command == "repair":
        # A plain install may activate another version than the one in use, so that package is not repaired without its version.
        passed = left_out([row for row in chosen if row.way_back] if args.names else rows, command)
    for line in passed:
        print(line, file=stream)
    if command == "repair" and passed and (args.names or not chosen):
        print("Nothing was repaired.", file=stream)
        if args.json:
            stdout.write(dumps(outcome_document(command, BatchOutcome(problems=passed, exit_code=EXIT_FAILED))))
        return EXIT_FAILED
    if not chosen:
        print(f"No packages to {command}.", file=stream)
        if args.json:
            stdout.write(dumps(outcome_document(command, BatchOutcome())))
        return 0

    # A question is asked only when a person is at a terminal and nothing answered it in advance.
    tty = bool(getattr(stdin, "isatty", lambda: False)()) and bool(getattr(stream, "isatty", lambda: False)())
    can_ask = tty and not args.yes and not args.json
    sink = ConsoleSink(stream)
    session = BatchSession(environment.client, sink)
    if command == "update":
        mode = next((value for option, value in _MODES.items() if getattr(args, option)), "switch")
        confirm = None if args.yes else (console_confirm(stdin, stream) if can_ask else _no_answer(stream))
        ask = console_ask_checksum(stdin, stream) if can_ask else None
        interaction = Interaction(confirm=confirm, ask_checksum=ask, interactive=ask is not None)
        outcome = await update_all(environment, chosen, session=session, sink=sink, interaction=interaction, mode=mode,
                                   refresh_recipe=args.refresh_recipe)
    else:
        outcome = await _confirmed_command(args, environment, chosen, session, stdin, stream, can_ask)

    # The verdict is already the end of the printed log; the document (if asked for) goes to standard output.
    if args.json:
        stdout.write(dumps(outcome_document(command, outcome)))
    return outcome.exit_code


async def _confirmed_command(
    args: argparse.Namespace, environment: UiEnvironment, rows: list[PackageRow], session: BatchSession, stdin: TextIO, stream: TextIO, can_ask: bool,
) -> BatchOutcome:
    """Say what ``verify``, ``repair``, ``install`` or ``uninstall`` will change, ask once (``--yes`` answers), and run it."""
    count = f"{len(rows)} package{'' if len(rows) == 1 else 's'}"
    command = args.command
    # ``verify`` without ``--fix`` changes nothing, so it is not asked about.
    if command == "verify" and not args.fix:
        return await verify_all(environment, rows, session=session)
    what, after, question = {
        "verify": (f"Verify {count} and repair what is wrong: missing shortcuts, shims and PATH entries are written again and a missing App is "
                   "rebuilt.", "Versions are not changed.", f"Verify and repair {count}?"),
        "repair": (f"Repair {count}: write their shortcuts, shims and PATH entries again and rebuild a missing App.",
                   "Versions are not changed.", f"Repair {count}?"),
        "install": (f"Install {count} from the sources: download, verify and integrate them.", f"`{PROGRAM} uninstall NAME` removes one again.",
                    f"Install {count}?"),
        "uninstall": (
            (f"Uninstall {count} and DELETE their folders, every version and their data.", "This cannot be undone.",
             f"Delete {count} and all their data?")
            if args.purge else
            (f"Uninstall {count}: remove their shortcuts, shims and PATH entries.",
             f"The folders and versions stay; `{PROGRAM} install NAME` puts one back.", f"Uninstall {count}?")
        ),
    }[command]

    # Say what happens, list the packages, then what stays and how to undo it, next to the question.
    print(what, file=stream)
    print(f"  {'Package':<24} Installed", file=stream)
    for row in rows:
        print(f"  {literal(row.name, limit=60):<24} {literal(row.version_word, limit=40)}", file=stream)
    print(after, file=stream)
    # ``--yes`` was given without reading this; the run itself writes the same facts to its log.
    if command == "uninstall" and args.purge and not args.yes:
        for line in await purge_facts(environment, rows):
            print(line.plain, file=stream)
    if not args.yes and not (can_ask and console_confirm(stdin, stream)([], question)):
        print(f"not confirmed: pass --yes to {command} without a question; nothing was changed", file=stream)
        return BatchOutcome(exit_code=EXIT_INPUT)

    # Run the confirmed command in one call; ``--yes`` carries the answer.
    if command == "verify":
        return await verify_all(environment, rows, session=session, fix=True)
    if command == "repair":
        return await repair_all(environment, rows, session=session)
    options = ["--yes", *(["--purge"] if command == "uninstall" and args.purge else [])]
    return await run_operation(environment, command, rows, session=session, options=options)


def _status(rows: Sequence[PackageRow], stdout: TextIO, *, json: bool) -> int:
    """Print one line per package from what is known here (no vendor is asked); with *json*, the list document."""
    present = [row for row in rows if row.status != "available"]
    if json:
        stdout.write(dumps({"api": API_VERSION, "command": "status", "ok": True, "exit_code": 0, "packages": [row.to_data() for row in present]}))
        return 0
    if not present:
        print("No packages.", file=stdout)
        return 0
    print(f"{'Name':<24} {'Installed':<14} {'Newest known':<14} {'Status':<18} Recipe from", file=stdout)
    for row in present:
        newest = row.newest_known if row.status == "outdated" else "-"
        print(
            f"{literal(row.name, limit=24):<24} {literal(row.version_word, limit=14):<14} {literal(newest or '-', limit=14):<14} "
            f"{literal(row.status_word, limit=18):<18} {literal(row.following or '-', limit=60)}",
            file=stdout,
        )
    print(f"Known here only; `{PROGRAM} update --all --check-only` asks the vendors.", file=stdout)
    return 0


async def _pull(environment: UiEnvironment, stream: TextIO) -> int:
    """Refresh what the sources offer (``gupkg source pull``, which notes what the local ones hold too) and return its exit code."""
    session = BatchSession(environment.client, ConsoleSink(stream))
    logs = environment.settings.root / ".gupkg" / "logs"
    outcome = await session.run([Step("source pull", ("source", "pull"), (), logs)])
    return outcome.exit_code


def _no_answer(stream: TextIO):
    """Return the confirmation of a run nobody can be asked about: it declines and says how to run it without a question."""
    def _decline(lines, question: str) -> bool:
        """Say that nothing was confirmed and decline (*lines* are unused; *question* is echoed)."""
        # Print why nothing ran, so a schedule's log explains the refusal.
        print(f"{question} not confirmed: there is nobody to ask. Pass --yes to run it without a question; nothing was changed.", file=stream)
        return False
    return _decline


# ---------------------------------------------------------------------------
# The browser
# ---------------------------------------------------------------------------


def _tui(environment: UiEnvironment, stdin: TextIO, stdout: TextIO, stderr: TextIO) -> int:
    """Open the browser; print the last run's summary and log path when it closes (``[manager] keep_screen``)."""
    if not (getattr(stdin, "isatty", lambda: False)() and getattr(stdout, "isatty", lambda: False)()):
        print(f"{PROGRAM}: error: the browser needs a terminal; use `{PROGRAM} update --all --yes` or `{PROGRAM} status` in scripts", file=stderr)
        return 2
    app = ManagerApp(environment)
    app.run()
    if environment.settings.keep_screen and app.last_outcome is not None:
        for line in closing_text(app.last_outcome):
            print(line, file=stdout)
    return int(app.return_code or 0)


# ---------------------------------------------------------------------------
# Grammar
# ---------------------------------------------------------------------------


def _command_word(words: Sequence[str]) -> str | None:
    """Return the command word of *words*: the first word that is not a root option or its value (``None`` when there is none).

    Examples
    --------
    >>> _command_word(["--root", "C:/opt", "check", "--all"]), _command_word(["--root=C:/opt"]), _command_word(["update", "check"])
    ('check', None, 'update')
    """
    index = 0
    while index < len(words):
        word = words[index]
        if not word.startswith("-"):
            return word
        # A root option given as ``--root DIR`` carries its value in the next word.
        index += 2 if word in _VALUE_OPTIONS else 1
    return None


def _selection_problem(args: argparse.Namespace) -> str | None:
    """Return why the packages of the command line cannot be selected (names and ``--all`` together, or neither), else ``None``."""
    if args.command not in ("update", "verify", "repair", "install", "uninstall"):
        return None
    if args.names and args.all:
        return f"{args.command}: name packages or pass --all, not both"
    if not args.names and not args.all:
        return f"{args.command}: name the packages, or pass --all" if args.command in ("update", "verify", "repair") else f"{args.command}: name the packages"
    return None


def _parser() -> argparse.ArgumentParser:
    """Build the grammar: root options, then ``tui``, ``status``, ``update``, ``verify``, ``repair``, ``install``, ``uninstall`` or ``pull``."""
    parser = argparse.ArgumentParser(
        prog=PROGRAM, description="The general gupkg manager: a browser over every package, and the same operations as commands for scripts and schedules.",
    )
    add_root_options(parser)
    commands = parser.add_subparsers(dest="command", metavar="<command>")
    commands.add_parser("tui", help="Open the browser (the default).", description="Open the browser (the default).")
    status = commands.add_parser(
        "status", help="One line per package from what is known here; no vendor is asked.",
        description="One line per package: installed version, newest version known here, health, recipe source. No vendor is asked.",
    )
    status.add_argument("--json", action="store_true", help="print the list as one JSON document")
    commands.add_parser("pull", help="Refresh the caches of the remote sources.", description="Refresh the caches of the remote sources (gupkg source pull).")
    # The older name still works and is not listed.
    commands.add_parser("sync", description="Older spelling of `pull`.")

    # The commands that act on packages share one shape: names or --all, --yes and --json.
    for name, text, takes_all in (
        ("update", "Ask each package's vendor for a newer version, download and verify it, and switch to it. Old versions stay. "
                   "--all takes every installed package that is not broken.", True),
        ("verify", "Verify packages: files, shortcuts, shims, PATH entries and unverified downloads. Changes nothing without --fix.", True),
        ("repair", "Write the shortcuts, shims and PATH entries of packages again and rebuild a missing App.", True),
        ("install", "Install packages from the sources.", False),
        ("uninstall", "Remove the shortcuts, shims and PATH entries of packages; their folders stay (--purge deletes them).", False),
    ):
        leaf = commands.add_parser(name, help=text, description=text)
        leaf.add_argument("names", nargs="*", metavar="NAME", help="the packages to act on")
        if takes_all:
            leaf.add_argument("--all", action="store_true", help="act on every package (update and repair: every installed package; what is left out is named)")
        leaf.add_argument("--json", action="store_true", help="print one JSON result document on standard output; human text goes to standard error")
        leaf.add_argument("--yes", action="store_true", help="answer the confirmation (and run without any question)")
        if name == "update":
            variant = leaf.add_mutually_exclusive_group()
            variant.add_argument("--check-only", action="store_true", help="only report which packages have a newer version; change nothing")
            variant.add_argument("--download-only", action="store_true", help="download and prepare the new versions; switch nothing")
            leaf.add_argument(
                "--refresh-recipe", action="store_true",
                help="replace each package's own update recipe (_check_updates) with the one of its source; the old one is saved in the package's .gupkg\\recipes",
            )
        if name == "verify":
            leaf.add_argument("--fix", action="store_true", help="repair what is wrong (asked first)")
        if name == "uninstall":
            leaf.add_argument("--purge", action="store_true", help="also delete the package folders, every version and their data")
    # Defaults for options that only some commands define, so every command can read them.
    parser.set_defaults(names=[], all=False, json=False, yes=False, fix=False, purge=False, check_only=False, download_only=False,
                        refresh_recipe=False)
    return parser
