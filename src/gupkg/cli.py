"""Run the public ``gupkg`` command line: one grammar, one machine interface and the pass-through commands to the separate programs.

Every command takes explicit targets (names or paths, design section 10.1) and options after the command. The lifecycle
commands (``install``, ``update``, ``switch``, ``uninstall``, ``verify``, ``cleanup``, ``link`` and the ``self`` aliases)
call ``gupkg.engine.lifecycle``; ``list``, ``info``, ``search``, ``logs`` and ``shell`` query the catalog;
``registry``, ``settings`` and ``pkg`` work on registries, settings files and package definitions; ``tui`` and ``manager``
start the separate programs of the same gupkg tree and pass their exit code through. The command line has no
interactive screen and no ``--all`` (decisions D11, D12): batches and interactive use belong to ``gupkg-manager``.

Usage and API
-------------
Call ``main(argv)`` from the console script or ``python -m gupkg``; it returns the exit code: 0 success, 2 user or
configuration error, 3 the operation failed, 4 internal error, 5 declined or input needed, 6 the package needs a newer gupkg.
``--json`` prints one result document on standard output (``"api": 3``) and sends human output to standard error;
``--plan`` plans without changing anything; ``--events-file NAME`` writes the event stream as JSON lines into the log
directories; ``--no-input`` never asks (a needed answer is exit code 5); ``--yes`` answers the consequential questions.

Implementation Approach
-----------------------
Argparse owns the grammar and nothing else: a parsed command is turned into ``Request`` objects, run through one session
(console and log reporters, the stop marker of the run, the engine) and rendered from the typed result. The mode of a run is
the mode of its own token (``gupkg.scope.build_scope``): gupkg never starts an elevated process (decision D49).
"""

from __future__ import annotations

import argparse
import os
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from functools import cmp_to_key
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import authoring, settingsedit
from ._version import __version__
from .authoring import AuthoringError
from .catalog.catalog import Catalog, CatalogError, ListFilter, parse_selector
from .catalog.local import GROUP_MARKER, above_groups, canonical_path, root_of_path
from .catalog.registry import cache_state, registry_cache_dir, sync_registry
from .catalog.stores import connect_stores, read_index, write_index
from .engine import lifecycle
from .engine.context import Engine, stop_marker
from .engine.errors import describe
from .engine.fingerprint import LINK_MARK
from .engine.filelog import compare_app, read_log, settled_log, skipped_paths
from .engine.packed import PackError
from .engine.packtrial import TRIAL_SECONDS
from .engine.receipts import read_receipt, receipt_checksum
from .engine.sourcefolder import require_outside_roots
from .model.checksum import ChecksumInvalid, parse_skip_flag
from .model.plan import EXIT_FAILED, EXIT_INPUT, EXIT_OK, EXIT_USER, OVERWRITE_KINDS, BatchResult, Request, parse_overwrite
from .model.scope import ModeRefused, Scope, source_folder
from .model.state import PackageView
from .model.settings import KEEP_NONE, KEEP_ROOT, LAYER_ROOT, SCHEMA_SOURCES, RegistryEntry, Settings, SettingsError, relative_folder
from .model.version import command_name, compare_versions, is_own_version, is_version_name
from .pinning import PinError, pin_hash
from .pkgcheck import check_directory
from .report import results
from .report.console import ConsoleReporter
from .report.documents import ListDocument
from .report.events import Prompt, Step, Warning, emit
from .report.logfile import list_run_logs, running_gupkg_logs_base, validate_log_file_name
from .report.session import RunSession
from .report.summary import packages_text, summary_lines
from .selfmgmt.location import RunningGupkg, locate_running_gupkg
from .selfmgmt.status import self_status
from .scope import build_scope, build_scope_and_layers, default_folders
from .services.safepath import is_connected
from .services.unpack.sevenzip import DEFAULT_PACK_LEVEL, PACK_LEVELS
from .settingsload import LayerReport, settings_file
from .system.fake import FakeSystem
from .system.port import Mode, System
from .system.windows import WindowsSystem
from .tls import enable_partial_chain_verification
from .viewdata import info_document, list_row, list_views, package_data, registry_status

# The commands that are programs of their own: ``gupkg <word> ...`` starts the launcher in the same gupkg tree.
PASS_THROUGH = {"tui": "gupkg-tui.cmd", "manager": "gupkg-manager.cmd"}

# The lifecycle commands, which run through ``gupkg.engine.lifecycle`` inside one session.
_ENGINE_COMMANDS = ("install", "update", "switch", "uninstall", "verify", "cleanup", "link")

# Spellings that issue 038 removed, with the words that name their replacement: each is a usage error that prints it.
_REMOVED_COMMANDS = {
    "check-updates": "`gupkg check-updates` was removed: `gupkg update NAME --download-only` prepares the vendor's newest "
                     "version, `gupkg update NAME --check-only` only reports it, and `gupkg update NAME` also switches to it",
    "check": "`gupkg check` was renamed: use `gupkg verify [NAME] [--fix]`",
}
_REMOVED_OPTIONS = {
    "--check-registry": "--check-registry was removed: `gupkg update` always asks the vendor with the recipe of the source",
    "--check-upstream": "--check-upstream was removed: `gupkg update` always asks the vendor with the recipe of the source",
    "--no-download": "--no-download was removed: `gupkg update NAME --check-only` reports without writing, "
                     "`--download-only` prepares without switching",
}


# ---------------------------------------------------------------------------
# The entry point
# ---------------------------------------------------------------------------


@dataclass
class _Run:
    """What one invocation needs besides its parsed arguments: the machine, the environment and the one scope of the run."""

    args: argparse.Namespace
    system: System
    env: Mapping[str, str]
    location: RunningGupkg
    scope: Scope | None
    layers: tuple[LayerReport, ...]

    @property
    def elevated(self) -> bool:
        """Return whether this run is elevated: whether its scope is the system's."""
        return self.scope is not None and self.scope.mode is Mode.SYSTEM

    @property
    def json(self) -> bool:
        """Return whether the call asked for the machine document on standard output."""
        return bool(getattr(self.args, "json", False))


class UsageError(Exception):
    """Report a command line that the grammar refuses (exit code 2)."""


def main(
    argv: Sequence[str] | None = None,
    *,
    system: System | None = None,
    env: Mapping[str, str] | None = None,
    location: RunningGupkg | None = None,
) -> int:
    """Run one gupkg command line and return its exit code.

    Parameters
    ----------
    argv : sequence of str, optional
        The arguments without the program name; ``sys.argv[1:]`` by default.
    system : System, optional
        The machine boundary; the real one by default. ``--sandbox DIR`` wraps it in a sandbox.
    env : mapping, optional
        The environment used to expand ``%NAME%`` in settings and to find the temporary folder; ``os.environ`` by default.
    location : RunningGupkg, optional
        Where this gupkg lives; found from the loaded package by default. Tests pass a stand-in tree.

    Returns
    -------
    int
        0 success, 2 user or configuration error, 3 the operation failed, 4 internal error, 5 declined or input needed,
        6 the package needs a newer gupkg.
    """
    # Older bundled interpreters otherwise reject sites whose issuing intermediate, but not newest root, is trusted.
    enable_partial_chain_verification()
    _configure_streams()
    tokens = list(sys.argv[1:] if argv is None else argv)
    machine = system or WindowsSystem()
    where = location or locate_running_gupkg()
    environment = dict(os.environ) if env is None else dict(env)

    # The programs of their own take the rest of the command line untouched, so they are found before argparse sees it.
    passed = _pass_through(tokens)
    if passed is not None:
        return _forward(passed[0], passed[1], passed[2], machine, where)

    # A removed spelling is a usage error that names its replacement, never an alias (issue 038 Q2).
    removed = _removed_spelling(tokens)
    if removed is not None:
        return _usage_error(tokens, removed)

    # Parse once; a usage error is exit code 2, with a JSON document when the caller asked for one.
    parser = _build_parser()
    try:
        args = parser.parse_args(_normalise(tokens))
    except UsageError as error:
        return _usage_error(tokens, str(error))
    except SystemExit as stop:
        return int(stop.code or 0)
    # No command given: show the help on standard error and report a usage problem.
    if args.command is None:
        parser.print_help(sys.stderr)
        return EXIT_USER
    return _run(args, tokens, machine, environment, where)


def _removed_spelling(tokens: Sequence[str]) -> str | None:
    """Return the message for a command or option that issue 038 removed, or ``None`` when the command line has none.

    The command word (also after ``self``) and every option before a bare ``--`` are looked at; a target is never one.
    """
    # The command word decides first: ``check-updates`` and ``check`` (also ``self check-updates``).
    word = _command_word(tokens)
    if word in _REMOVED_COMMANDS:
        return _REMOVED_COMMANDS[word]
    if word == "self":
        rest = list(tokens[list(tokens).index("self") + 1:])
        following = next((token for token in rest if not token.startswith("-")), None)
        if following == "check-updates":
            return "`gupkg self check-updates` was removed: use `gupkg self update --download-only` or `--check-only`"

    # Then the options; ``--name=value`` counts as its name.
    for token in tokens:
        if token == "--":
            break
        name = token.split("=", 1)[0]
        if name in _REMOVED_OPTIONS:
            return _REMOVED_OPTIONS[name]
    return None


def _configure_streams() -> None:
    """Make writing to standard output and error unable to crash, and make redirected output UTF-8.

    The launcher runs ``python -I``, so ``PYTHONIOENCODING`` and ``PYTHONUTF8`` are ignored and a pipe or a file would use
    the ANSI code page. A redirected stream is therefore UTF-8 (the UI programs read it as UTF-8); a console keeps its own
    code page. Either way a character that cannot be encoded (a lone surrogate from a file name) is replaced, never raised.
    """
    # Reconfigure each stream if it supports it: a console keeps its code page, a redirect becomes UTF-8.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            # A console keeps its code page; a redirect becomes UTF-8. Either way unencodable text is replaced.
            if stream.isatty():
                reconfigure(errors="replace")
            else:
                reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


def _needs_scope(args: argparse.Namespace) -> bool:
    """Return whether the command works on a root: ``pkg new|check|export|bundle`` and ``self status`` need none, so they build no scope."""
    if args.command == "pkg":
        return args.pkg_command in ("pin", "adopt", "pack", "backup", "persist", "log") or bool(getattr(args, "install", False))
    return not (args.command == "self" and args.self_command == "status")


def _run(args: argparse.Namespace, tokens: list[str], machine: System, env: Mapping[str, str], where: RunningGupkg) -> int:
    """Run a parsed command on the real or sandboxed machine and turn what goes wrong into an exit code."""
    # Refuse a malformed --skip-checksum before touching the machine.
    try:
        parse_skip_flag(getattr(args, "skip_checksum", None))
    except ChecksumInvalid as error:
        return _usage_error(tokens, str(error))
    if getattr(args, "discard_edits", False) and not args.refresh_definition:
        return _usage_error(tokens, "--discard-edits needs --refresh-definition")
    if getattr(args, "ignore_saved", False) and not args.refresh:
        return _usage_error(tokens, "--ignore-saved needs --refresh")
    if getattr(args, "refresh_definition", False) and args.plan:
        return _usage_error(tokens, "--refresh-definition has no --plan; `gupkg update NAME` says whether there is a correction")
    # A target never names a mode (``system:name``, ``user:name``): the mode of a run is the mode of its token.
    targets = list(getattr(args, "targets", None) or ([args.target] if getattr(args, "target", None) else []))
    if args.command == "pkg" and args.pkg_command == "pack":
        # With -o, gupkg 1.1.29 and older took a version directory, by default the current folder; whoever still types that learns the new form.
        folders = [name for name in args.names if name in (".", "..") or any(char in name for char in "\\:") or name.startswith(("./", "../"))]
        if args.output is not None and not args.all and (folders or not args.names):
            return _usage_error(tokens, _instead_of_pack_folder(folders[0] if folders else ".", args))
        if bool(args.names) == args.all:
            return _usage_error(tokens, "pkg pack needs the name of a package, or --all")
        if args.as_version is not None and (len(args.names) != 1 or "@" not in args.names[0]):
            return _usage_error(tokens, "--as takes one NAME@VERSION")
        if args.test and (args.all or args.level is not None or args.as_version is not None):
            return _usage_error(tokens, "pkg pack --test takes names of packages; it tries every level and packs nothing")
        if args.check and (args.output is None or args.test):
            return _usage_error(tokens, "--check takes names of packages and -o: it reads the copies in a source")
        if args.seconds is not None and not args.test:
            return _usage_error(tokens, "--seconds needs --test")
    if args.command == "pkg" and args.pkg_command in ("pack", "backup"):
        targets = list(args.names)
    for target in targets:
        try:
            parse_selector(target)
        except CatalogError as error:
            return _usage_error(tokens, str(error))
    # Build the machine (real or sandboxed) and the one scope of the run, unless the command needs no root.
    try:
        if args.sandbox is not None:
            args.sandbox.mkdir(parents=True, exist_ok=True)
            machine = FakeSystem.sandbox(args.sandbox, machine)
        scope, layers = None, ()

        # `pkg adopt` works on the root the version directory stands in, unless --root says otherwise: it installs there, and reads that
        # root's settings. Grouping folders between the root and the package are passed over.
        if args.command == "pkg" and args.pkg_command == "adopt" and args.root is None:
            args.root = above_groups(Path(os.path.abspath(args.directory)).parent)
        # Commands that work on a root get their scope and the settings layers behind it.
        if _needs_scope(args):
            scope, layers = build_scope_and_layers(
                system=machine, env=env, location=where, root_option=args.root, settings_path=args.settings, targets=targets,
                sandbox=args.sandbox,
            )
    except (OSError, ValueError) as error:
        return _usage_error(tokens, f"cannot set up the run{f' in --sandbox {args.sandbox}' if args.sandbox is not None else ''}: {error}")

    # Bundle everything the handler needs into one object.
    run = _Run(args, machine, env, where, scope, layers)

    # Dispatch; a settings or usage problem is the caller's to fix, anything else unexpected is exit code 4.
    handler = _HANDLERS[args.command]
    try:
        code = handler(run)
    except Exception as error:  # noqa: BLE001 - the process boundary: nothing may escape as a traceback
        code = _fail(run, args.command, error)
    return code


# ---------------------------------------------------------------------------
# Output and errors
# ---------------------------------------------------------------------------


def _human(run: _Run, text: str) -> None:
    """Print human text: on standard output, or on standard error when standard output carries the JSON document."""
    print(text, file=sys.stderr if run.json else sys.stdout)


def _document(run: _Run, document: Mapping[str, Any]) -> None:
    """Print the machine document on standard output when ``--json`` was given."""
    if run.json:
        sys.stdout.write(results.dumps(document))
        sys.stdout.flush()


def _fail(run: _Run, command: str, error: BaseException) -> int:
    """Report *error* as a structured failure (text on standard error, a document with ``--json``) and return its exit code."""
    exit_code, data = describe(error)
    print(f"error: {data['message']}", file=sys.stderr)
    if data.get("hint"):
        print(f"hint: {data['hint']}", file=sys.stderr)
    _document(run, results.error_document(command, data["code"], data["message"], exit_code, data.get("hint")))
    return exit_code


_ROOT_OPTIONS = ("--settings", "--root", "--sandbox")  # the options before the command that take a value


def _command_word(tokens: Sequence[str]) -> str:
    """Return the first word of *tokens* that is neither an option nor the value of a root option (``gupkg`` when there is none)."""
    skip = False
    for token in tokens:
        if skip:
            skip = False
        elif token in _ROOT_OPTIONS:
            skip = True
        elif not token.startswith("-"):
            return token
    return "gupkg"


def _usage_error(tokens: Sequence[str], message: str) -> int:
    """Report a usage error (exit code 2): the message on standard error and, when ``--json`` is among the arguments, a document."""
    print(f"gupkg: error: {message}", file=sys.stderr)
    if "--json" in tokens:
        command = _command_word(tokens)
        sys.stdout.write(results.dumps(results.error_document(command, "usage", message, EXIT_USER)))
    return EXIT_USER


def _version_questions(parser: argparse.ArgumentParser) -> None:
    """Add the two options that answer the questions of ``install`` and ``update`` about the package's other versions."""
    parser.add_argument("--allow-downgrade", action="store_true", help="install a version older than the active one without asking")
    parser.add_argument(
        "--allow-other-broken-versions", action="store_true",
        help="go on without asking when other version directories of the package are broken or not supported",
    )


def _overwrite_option(parser: argparse.ArgumentParser) -> None:
    """Add ``--overwrite=KINDS``: the kinds of file that no installed package owns and that this run may replace."""
    parser.add_argument(
        "--overwrite", type=_overwrite_kinds, default=(), metavar="KINDS",
        help="replace files that no installed package owns, instead of stopping; KINDS is a comma-separated list of: "
             f"{', '.join(OVERWRITE_KINDS)} (a shim, its configuration or a wrapper in bin; a Start Menu shortcut)",
    )


def _overwrite_kinds(text: str) -> tuple[str, ...]:
    """Parse the value of ``--overwrite``; a bad value is a usage error that lists the valid kinds."""
    try:
        return parse_overwrite(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def _trial_seconds(text: str) -> int:
    """Parse ``--seconds``: a whole number from 1 to 3600."""
    if not text.isascii() or not text.isdigit() or not 1 <= int(text) <= 3600:
        raise argparse.ArgumentTypeError("a whole number of seconds from 1 to 3600 is needed")
    return int(text)


def _start_menu_subfolder(text: str) -> str:
    """Parse ``--prefix``: a folder below the root's Start Menu folder; a full path or a ``..`` is a usage error."""
    try:
        return relative_folder(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def _at_terminal() -> bool:
    """Return whether a person can answer on this process's console: standard input is a terminal."""
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except (OSError, ValueError):
        return False


def _ask(question: str) -> bool:
    """Ask a yes-or-no question on the terminal (the question itself was already shown as a prompt event); no answer is no."""
    sys.stderr.write("[y/N] ")
    sys.stderr.flush()
    line = sys.stdin.readline() if sys.stdin is not None else ""
    return line.strip().lower() in ("y", "yes")


# ---------------------------------------------------------------------------
# The lifecycle commands
# ---------------------------------------------------------------------------


def _engine_command(run: _Run) -> int:
    """Run ``install``, ``update``, ``switch``, ``uninstall``, ``verify``, ``cleanup`` or ``link``."""
    args, command = run.args, run.args.command
    return _lifecycle(run, command, _targets(run), _requests(args, command), sweep=_is_sweep(args))


def _lifecycle(run: _Run, command: str, targets: list[str], make: Callable[[str], Request], *, sweep: bool = False) -> int:
    """Plan or run *targets* through the engine inside one session, render the result and return its exit code."""
    args = run.args
    skip = parse_skip_flag(getattr(args, "skip_checksum", None))

    # A call with nothing to act on is not an error: say so, and report it in the document.
    if not targets:
        _human(run, "No packages.")
        _document(run, results.result_document(command, BatchResult()))
        return EXIT_OK

    # Probe the stores once for the whole call; the commands that never unpack do not wait for a slow drive.
    if command in ("install", "update", "switch", "verify", "cleanup", "pkg pack", "pkg backup"):
        run.scope = connect_stores(run.scope)

    # --from: a remote source is asked through its recipe, by the name source/package; a local one has version folders.
    only = getattr(args, "only_source", None)
    if only is not None:
        entry = next((item for item in run.scope.settings.configured if item.name.casefold() == only.casefold()), None)
        if entry is None or (entry.is_folder and only.casefold() in {run.scope.source_name(item).casefold() for item in run.scope.offline_stores}):
            return _fail(run, command, SettingsError(f"there is no source '{only}'" if entry is None else f"source {entry.name} is not connected"))
        run.scope = replace(run.scope, only_source=entry.name)
        if entry.is_folder:
            run.scope = replace(run.scope, stores=tuple(item for item in run.scope.stores if run.scope.source_name(item) == entry.name), offline_stores=())
        if not entry.is_folder:
            run.scope = replace(run.scope, stores=(), offline_stores=())
            targets = [item if parse_selector(item).kind != "name" or item.casefold().startswith(f"{entry.name}/".casefold())
                       else f"{entry.name}/{item}" for item in targets]
    stop_path = _stop_path(run)
    session = _session(run, command, stop_path)
    try:
        with session:
            # A plan changes nothing: it needs no question.
            if getattr(args, "plan", False):
                engine = _engine(run, session, stop_path)
                plans = lifecycle.plan(engine, [replace(make(item), skip=skip) for item in targets])
                document = results.plan_document(command, plans, targets)
                if sweep:
                    document["root_cleanup"] = {run.scope.mode.value: lifecycle.plan_cleanup_root(engine, run.scope, run.scope.settings)}
                # The plan is the answer, so it is shown before the closing line (a step of the run, so the log keeps it).
                # What a cleanup of the whole root leaves alone is one line.
                alone = [entry["result"] for entry in document["plans"] if entry.get("result", {}).get("status") == "active-unknown"]
                texts = [results.format_plan(entry) for entry in document["plans"] if entry.get("result") not in alone]
                emit(Step("\n".join([*texts, *(summary_lines(alone) if alone else [])])))
                for planned in document.get("root_cleanup", {}).values():
                    emit(Step(results.format_root_cleanup(run.scope.root, planned)))
                session.finish("", document["exit_code"], document)
            else:
                code, document, text = _execute(run, session, command, targets, make, skip, stop_path, sweep)
                session.finish(text, code, document)
    finally:
        _remove_marker(stop_path)
    _document(run, document)
    return document["exit_code"]


def _execute(
    run: _Run, session: RunSession, command: str, targets: list[str], make: Callable[[str], Request],
    skip: str | None, stop_path: Path | None, sweep: bool,
) -> tuple[int, dict[str, Any], str]:
    """Ask the questions a consequential call needs, run it, and return its exit code, document and summary text."""
    args = run.args

    # Consequential: a plan with several targets is confirmed once (decision D25); --yes answers, --no-input is exit code 5.
    # A verify without --fix, an update --check-only and a pack --test change nothing, so they ask nothing.
    changes = not (command == "verify" and not getattr(args, "fix", False)) and not getattr(args, "check_only", False)
    changes = changes and not getattr(args, "test", False)
    if changes and len(targets) > 1 and not args.yes:
        question = f"{command} {len(targets)} packages ({', '.join(targets[:5])}{', ...' if len(targets) > 5 else ''})?"
        if args.no_input:
            return _declined(command, f"{question} Pass --yes to confirm. Nothing was changed.")
        emit(Prompt(question))
        if not _ask(question):
            return _declined(command, "Declined. Nothing was changed.")

    # update and install read recipes and pins from the caches: the remote sources are pulled once per run, so they are not old ones.
    # A call that names only folders reads no cache.
    if command in ("update", "install") and any(parse_selector(item).kind != "path" for item in targets):
        _refresh_registries(run)

    # An update that cannot see a store may miss a newer version, so it says so once.
    if command == "update" and run.scope.offline_stores:
        emit(Warning(f"not connected, so not searched for new versions: {', '.join(map(str, run.scope.offline_stores))}"))

    # Run the batch and build the machine document; a root-wide cleanup also prunes the root's logs and registry trees.
    engine = _engine(run, session, stop_path)
    batch = lifecycle.run_batch(engine, [replace(make(item), skip=skip) for item in targets])
    document = results.result_document(command, batch)
    if sweep:
        document["root_cleanup"] = _prune_roots(run, session, command=command)
    return document["exit_code"], document, batch.summary(session.run_warnings).strip()


def _refresh_registries(run: _Run) -> None:
    """Pull the remote sources of the run's root once; one that cannot be reached is warned about and its cache is used."""
    for registry in run.scope.settings.registries:
        try:
            outcome = sync_registry(registry_cache_dir(run.scope.root, registry.name), run.scope, name=registry.name, source=registry.source)
            problem = None if outcome.ok else outcome.error
        except OSError as error:
            problem = str(error)
        if problem is not None:
            emit(Warning(f"source {registry.name} could not be pulled, so its cache is used: {problem}"))

    # Note what the folders hold, for the day when their drive is unplugged. A user who may not write there does without.
    with suppress(OSError):
        write_index(run.scope)


def _declined(command: str, message: str) -> tuple[int, dict[str, Any], str]:
    """Return the outcome of a call whose confirmation was declined or could not be asked: exit code 5, nothing changed."""
    document = results.error_document(command, "input-needed", message, EXIT_INPUT)
    return EXIT_INPUT, document, message


def _requests(args: argparse.Namespace, command: str) -> Callable[[str], Request]:
    """Return the function that turns one target into the ``Request`` of *command* from the parsed options."""
    # One request shape per command, each carrying only the options that command has.
    if command == "install":
        return lambda target: Request(
            "install", target, refresh=args.refresh, ignore_saved=args.ignore_saved, overwrite=args.overwrite, refresh_definition=args.refresh_definition,
            discard_edits=args.discard_edits,
        )
    if command == "update":
        return lambda target: Request(
            "update", target, overwrite=args.overwrite, check_only=args.check_only, download_only=args.download_only,
            refresh_recipe=getattr(args, "refresh_recipe", False),
        )
    if command == "switch":
        return lambda target: Request("switch", target, version=args.version, overwrite=args.overwrite)
    # Commands that remove or tidy up.
    if command == "uninstall":
        return lambda target: Request("uninstall", target, purge=args.purge)
    if command == "cleanup":
        return lambda target: Request("cleanup", target, keep=args.keep, bundled=args.bundled, sweep=not args.targets)
    if command == "verify":
        return lambda target: Request("verify", target, fix=args.fix, full=args.files, against=args.against)
    if command == "repair":
        return lambda target: Request("repair", target, overwrite=args.overwrite)
    return lambda target: Request("link", target, link_to=args.entry, unlink=args.unlink)


def _targets(run: _Run) -> list[str]:
    """Return the targets of the call; ``verify`` and ``cleanup`` without targets act on every package of the run's root."""
    args = run.args
    named = list(getattr(args, "targets", None) or ([args.target] if getattr(args, "target", None) else []))
    if named or args.command not in ("verify", "cleanup"):
        return named
    return [view.name for view in _catalog(run).list(ListFilter()).views]


def _is_sweep(args: argparse.Namespace) -> bool:
    """Return whether the call is a root-wide ``cleanup`` (no target named), the only case that leaves a busy package alone."""
    return args.command == "cleanup" and not args.targets


def _prune_roots(run: _Run, session: RunSession, *, command: str) -> dict[str, Any]:
    """Prune the logs and old registry trees of the run's root after a root-wide ``cleanup``; keyed by the run's mode."""
    engine = _engine(run, session, None)
    return {run.scope.mode.value: lifecycle.cleanup_root(engine, run.scope, run.scope.settings)}


# ---------------------------------------------------------------------------
# Session and engine
# ---------------------------------------------------------------------------


def _stop_path(run: _Run) -> Path | None:
    """Return a new, unique path for the run's stop marker, or ``None`` when no temporary folder is known (decision D37).

    The path is fresh for every run and announced in ``RunStart``: a caller creates a file there to stop the run after the
    package that is running. A file that already exists when the run starts is never a stop request, because the name
    is chosen after the caller could have created anything.
    """
    folder = run.env.get("TEMP") or run.env.get("TMP")
    if not folder or not Path(folder).is_dir():
        return None
    return Path(folder) / f"gupkg-stop-{uuid.uuid4().hex}"


def _remove_marker(path: Path | None) -> None:
    """Remove the stop marker when a caller created it (the run is over), ignoring a folder or a file that is in use."""
    if path is not None and os.path.lexists(path):
        try:
            os.unlink(path)
        except OSError:
            pass


def _session(run: _Run, command: str, stop_path: Path | None) -> RunSession:
    """Build the run's session: the console, the log files (retention from the settings) and the events file."""
    args = run.args
    settings = run.scope.settings

    # Human output goes to the console reporter; with --json it moves to standard error.
    console = ConsoleReporter(sys.stderr if run.json else None, problems_to_stderr=not run.json, color=settings["ui.color"])
    # The session records the run's header, retention and stop marker for the log files.
    return RunSession(
        command=command,
        argv=_argv_text(run),
        mode=run.scope.mode.value,
        scope=run.scope.describe(),
        elevated=run.elevated,
        version=__version__,
        reporters=[console],
        # Log retention comes from the settings; the stop marker lets a caller end the run.
        events_name=getattr(args, "events_file", None),
        keep_runs=settings["logs.keep_runs"],
        keep_days=settings["logs.keep_days"],
        fallback_base=running_gupkg_logs_base(root=run.scope.root),
        settings_layers=[item.name for item in run.layers if item.status == "applied"],
        stop_file=str(stop_path) if stop_path is not None else None,
    )


def _argv_text(run: _Run) -> list[str]:
    """Return the command line recorded in the log header (the parsed command and its targets, never a secret)."""
    args = run.args
    named = list(getattr(args, "targets", None) or ([args.target] if getattr(args, "target", None) else []))
    return [args.command, *named]


def _engine(run: _Run, session: RunSession, stop_path: Path | None) -> Engine:
    """Build the engine of one call: the machine, the questions it may ask and the stop marker."""
    args = run.args
    log = session.log

    def _log_path(package: Path) -> str | None:
        """Return the package's log file of this run, stored in its receipt (design 14.3)."""
        found = log.package_log(package) if log is not None else None
        return str(found) if found is not None else None

    # The engine gets the machine, the answers to questions (--yes, --no-input) and the cancel hook.
    return Engine(
        system=run.system, env=run.env, scope=run.scope, confirm=_ask, yes=bool(args.yes), no_input=bool(args.no_input),
        terminal=_at_terminal(),
        allow_downgrade=bool(getattr(args, "allow_downgrade", False)),
        allow_other_broken_versions=bool(getattr(args, "allow_other_broken_versions", False)),
        cancel=stop_marker(stop_path) if stop_path is not None else (lambda: False), log_path=_log_path,
    )


# ---------------------------------------------------------------------------
# Reading commands: list, info, search, logs, shell
# ---------------------------------------------------------------------------


def _catalog(run: _Run) -> Catalog:
    """Build the catalog of the run's scope: its root only."""
    return Catalog(run.scope, run.system)


def _cmd_list(run: _Run) -> int:
    """List the packages of the run's root, or the names for scripts, filtered by status."""
    args = run.args
    chosen = next((name for name in ("installed", "available", "outdated", "broken", "local") if getattr(args, name)), None)
    views, warnings = list_views(_catalog(run), chosen)
    # Select the packages by status and show any warnings the catalog produced.
    rows = [package_data(view, details=args.details) for view in views]
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    document = ListDocument(str(run.scope.mode), str(run.scope.root), tuple(list_row(view) for view in views), warnings)
    # --names prints only the names; otherwise the full listing is shown.
    if args.names:
        names = [row["name"] for row in rows]
        if run.json:
            _document(run, replace(document, rows=(), warnings=(), names=tuple(names)).to_data())
        else:
            print("\n".join(names))
        return EXIT_OK
    # The full listing: the machine document, or the formatted table.
    if run.json:
        _document(run, {**document.to_data(), "packages": rows} if args.details else document.to_data())
    else:
        print(results.format_listing(rows, details=args.details))
    return EXIT_OK


def _cmd_info(run: _Run) -> int:
    """Show everything known about each named package: versions, link, tracker, last check, receipts and log."""
    args = run.args
    document = info_document(_catalog(run), run.scope, args.targets)
    for item in document.errors:
        print(f"error: {item['target']}: {item['message']}", file=sys.stderr)
    if run.json:
        _document(run, document.to_data())
    else:
        print("\n\n".join(results.format_info(row.to_data()) for row in document.rows))
    return document.exit_code


def _cmd_search(run: _Run) -> int:
    """Find packages of the sources by name (pulling a remote source that was never pulled unless ``--offline``)."""
    args = run.args
    if not args.offline:
        _sync_missing(run, run.scope.settings, run.scope)
    # Keep only packages that a remote source offers, then flatten each into a row.
    catalog = _catalog(run)
    views = [
        view for view in catalog.list(ListFilter(query=args.query, registry=args.registry, include_available=True)).views
        if view.registry is not None
    ]
    rows = [
        {**package_data(view), "registry": view.registry.registry, "registry_version": _newest([item.name for item in view.registry.versions])}
        for view in views
    ]

    # Versions in local sources, as they were when these were last read.
    held = {} if args.registry else read_index(run.scope)
    here = {view.name.casefold(): view for view in catalog.list(ListFilter(query=args.query)).views}
    rows += [
        {**package_data(here.get(name.casefold(), PackageView(name, None, None))), "registry": source,
         "registry_version": _newest(versions)}
        for source, packages in held.items() for name, versions in packages.items() if args.query.casefold() in name.casefold()
    ]
    # JSON gets the rows; the text form aligns the columns.
    if run.json:
        _document(run, results.envelope("search", ok=True, exit_code=EXIT_OK, **results.scope_fields(run.scope), query=args.query, packages=rows))
    else:
        width = max((len(row["name"]) for row in rows), default=0)
        lines = [f"{row['name']:<{width}}  {row['registry']:<10} {row['registry_version'] or '-':<12} {row['status']}" for row in rows]
        print("\n".join(lines) if lines else f"No package of a source matches '{args.query}'.")
    return EXIT_OK


def _newest(versions: Sequence[str]) -> str | None:
    """Return the version that an install takes; one of the user's own, which is taken only when it is named, only if there is no other."""
    return max([item for item in versions if not is_own_version(item)] or versions, key=cmp_to_key(compare_versions), default=None)


def _sync_missing(run: _Run, settings: Settings, context: Scope) -> None:
    """Pull the remote sources that were never pulled into the root of *context*, so a first search finds something."""
    for registry in settings.registries:
        cache = registry_cache_dir(context.root, registry.name)
        try:
            known = cache_state(cache, run.scope).tree_dir is not None
        except Exception:  # noqa: BLE001 - an untrusted cache is reported by the pull below
            known = False
        if not known:
            outcome = sync_registry(cache, run.scope, name=registry.name, source=registry.source)
            if not outcome.ok:
                print(f"warning: source {registry.name} could not be pulled: {outcome.error}", file=sys.stderr)


def _cmd_logs(run: _Run) -> int:
    """List the run logs of a package (or of the root), print the newest path, or open the newest log."""
    args = run.args

    # Logs of one package when a target is named, else the logs of the root.
    if args.target:
        found = _catalog(run).resolve(args.target)
        if found.view.path is None:
            return _fail(run, "logs", ModeRefused(f"'{args.target}' is not a local package, so it has no logs"))
        logs = list_run_logs(found.view.path)
        owner = found.view.name
    else:
        context = run.scope
        logs = list_run_logs(context.root)
        owner = f"the {context.mode} root"
    # Asking for a path or to open a log when there is none is an error.
    if (args.open or args.path) and not logs:
        print(f"error: {owner} has no run logs", file=sys.stderr)
        _document(run, results.error_document("logs", "no-logs", f"{owner} has no run logs", EXIT_USER))
        return EXIT_USER
    # Open the newest log if asked, then report it in the requested form.
    if args.open:
        run.system.open_path(logs[0])
    if run.json:
        _document(run, results.envelope("logs", ok=True, exit_code=EXIT_OK, logs=[str(item) for item in logs], opened=str(logs[0]) if args.open else None))
    elif args.path:
        print(logs[0])
    elif not args.open:
        print("\n".join(str(item) for item in logs) if logs else f"No run logs for {owner}.")
    return EXIT_OK


def _cmd_shell(run: _Run) -> int:
    """Print the ``PATH`` line for a root that does not touch the environment (``integrate = "none"``)."""
    context = run.scope
    line = context.path_line()
    if run.json:
        _document(run, results.envelope("shell", ok=True, exit_code=EXIT_OK, mode=context.mode, bin=str(context.bin_dir), path_line=line))
    elif line is None:
        print(f"{context.mode} mode adds {context.bin_dir} to PATH itself; there is nothing to print.", file=sys.stderr)
    else:
        print(line)
    return EXIT_OK


# ---------------------------------------------------------------------------
# registry, source, settings
# ---------------------------------------------------------------------------


def _cmd_registry(run: _Run) -> int:
    """Run ``registry pull|status|list|add|remove`` against the cache and the settings of the run's root."""
    args = run.args
    settings, context = run.scope.settings, run.scope
    action = args.registry_command

    # Pull and edits have their own handlers; status and list are rendered here.
    if action in ("pull", "sync"):
        return _pull(run, settings, context, action)
    if action == "add" or action == "remove":
        return _registry_edit(run, settings, context)
    if action == "status":
        status = registry_status(run.scope)
        rows = [item.to_data() for item in status.registries]
    else:
        status = None
        rows = [{"name": registry.name, "source": registry.source} for registry in settings.registries]
    # Machine form first; the text form prints each source and, for ``status``, its cache state.
    if run.json:
        _document(run, status.to_data() if status is not None else results.envelope(f"registry {action}", ok=True, exit_code=EXIT_OK, mode=context.mode, registries=rows))
    else:
        # Text form: one line per source, plus the cache state for ``status``.
        for row in rows:
            print(f"{row['name']}  {row['source']}")
            if action == "status":
                print(f"    {_cache_words(row)}")
                if row["last_failure"]:
                    print(f"    last failure: {row['last_failure']}")
                for problem in row["problems"]:
                    print(f"    problem: {problem}")
        # An empty configuration gets an explicit message.
        if not rows:
            print("No remote sources are configured. Example: gupkg source add NAME ADDRESS")
    return EXIT_OK


# What a pull did, in words, for each ``status`` of its result document.
_PULL_WORDS = {"synced": "pulled", "current": "nothing new", "offline": "not asked, its cache is used", "read": "local, read directly"}


def _cache_words(row: Mapping[str, Any]) -> str:
    """Return what the cache of a remote source holds and how old it is, for ``status``."""
    if not row.get("revision"):
        return "not pulled yet: gupkg source pull"
    return f"revision {row['revision']}, pulled {row['synchronized_at'] or 'at an unknown time'}, {packages_text(row['packages'])}"


def _pull(run: _Run, settings: Settings, context: Scope, action: str) -> int:
    """Refresh the caches of the named remote sources (all by default), inside a session; *action* is ``pull`` or its older name ``sync``."""
    args = run.args
    command = f"{args.command} {action}"
    asked = [item for item in settings.configured if not args.names or item.name.casefold() in {n.casefold() for n in args.names}]
    wanted, folders = [item for item in asked if not item.is_folder], [item.name for item in asked if item.is_folder]
    unknown = [name for name in args.names if name.casefold() not in {item.name.casefold() for item in asked}]
    if unknown:
        known = ", ".join(item.name for item in settings.configured) or "none"
        return _fail(run, command, ModeRefused(f"there is no source '{', '.join(unknown)}'; configured: {known}"))

    # Pull inside a session so the run is logged; one outcome row per source.
    session = _session(run, "source pull", None)
    rows: list[dict[str, Any]] = []
    code = EXIT_OK
    with session:
        session.bind(context.root)
        # A failure of one source is reported and does not stop the others.
        for registry in wanted:
            outcome = sync_registry(
                registry_cache_dir(context.root, registry.name), run.scope, name=registry.name, source=registry.source,
                offline=args.offline,
            )
            # Keep the outcome for the document, then tell the user what happened.
            rows.append({
                "name": registry.name, "ok": outcome.ok, "status": outcome.status, "revision": outcome.revision,
                "problems": list(outcome.problems), "error": outcome.error,
            })
            # Report each outcome as it happens; a failure sets the exit code but does not stop the loop.
            if outcome.ok:
                emit(Step(f"source {registry.name}: {_PULL_WORDS.get(outcome.status, outcome.status)} (revision {(outcome.revision or '')[:12]})", "ok"))
                if outcome.problems:
                    emit(Warning(f"source {registry.name}: skipped {packages_text(len(outcome.problems))} with problems"))
            else:
                code = EXIT_FAILED
                emit(Warning(f"source {registry.name} could not be pulled, so its cache stays as it was: {outcome.error}"))

        # A local source is read directly: only what it holds is noted. One that is not connected keeps its last notes.
        if folders:
            context = run.scope = connect_stores(context)
            held = write_index(context)
            for name in folders:
                rows.append({"name": name, "ok": name in held, "status": "read" if name in held else "not connected", "packages": len(held.get(name, {}))})
                emit(Step(f"source {name} is a local folder: it is read directly and needs no pull ({packages_text(len(held[name]))})", "ok") if name in held
                     else Warning(f"source {name} is a local folder, which needs no pull, but it is not connected"))

        # Close the session with a one-line summary per source.
        document = results.envelope(command, ok=code == EXIT_OK, exit_code=code, mode=context.mode, registries=rows)
        session.finish("\n".join(f"{row['name']}: {_PULL_WORDS.get(row['status'], row['status']) or 'failed'}" for row in rows), code, document)
    _document(run, document)
    return code


def _registry_edit(run: _Run, settings: Settings, context: Scope) -> int:
    """Add or remove a ``[[registry]]`` entry in the settings file of the chosen layer."""
    args = run.args

    # Settings that have one list of sources already keep it: ``registry`` is then an older spelling of ``source``.
    if settings.has_source_list:
        run.args = argparse.Namespace(**{**vars(args), "source_command": args.registry_command, "place": getattr(args, "source", None), "first": False})
        return _cmd_source(run)

    # Edit the root's settings file; the schema rejects invalid results before anything is written.
    layer, path = _layer_file(context)
    try:
        if args.registry_command == "add":
            settingsedit.add_registry(path, layer, args.name, args.source, settings.registries)
        else:
            settingsedit.remove_registry(path, layer, args.name, settings.registries)
    except settingsedit.SettingsEditError as error:
        return _fail(run, f"registry {args.registry_command}", SettingsError(str(error)))

    # Say what changed and where, in text and in the document.
    _human(run, f"{args.registry_command}: {args.name} ({path})")
    _document(run, results.envelope(f"registry {args.registry_command}", ok=True, exit_code=EXIT_OK, file=str(path), name=args.name))
    return EXIT_OK


def _cmd_source(run: _Run) -> int:
    """Run ``source add|set|move|rename|remove|list|pull|status``: one ordered list of remote addresses and local folders."""
    args, scope = run.args, run.scope
    action, entries = args.source_command, list(scope.settings.configured)

    # Reading: the list in its order, with what is known about each source.
    if action in ("pull", "sync"):
        return _pull(run, scope.settings, scope, action)
    if action in ("list", "status"):
        scope = run.scope = connect_stores(scope)
        repositories = {item.name: item.to_data() for item in registry_status(scope).registries} if action == "status" else {}
        held, offline = read_index(scope), {scope.source_name(item) for item in scope.offline_stores}
        rows = [{
            "name": item.name, "from": item.source, "kind": "folder" if item.is_folder else "repository",
            **({"connected": item.name not in offline, "packages": len(held.get(item.name, {}))} if item.is_folder else repositories.get(item.name, {})),
        } for item in entries]
        if run.json:
            _document(run, results.envelope(f"source {action}", ok=True, exit_code=EXIT_OK, mode=scope.mode, sources=rows))
            return EXIT_OK
        for number, row in enumerate(rows, 1):
            print(f"{number}. {row['name']}  {row['from']}" + ("  (not connected)" if row.get("connected") is False else ""))
            if action == "status" and row["kind"] == "folder":
                print(f"    local folder, {packages_text(row['packages'])} when it was last read")
            elif action == "status":
                print(f"    {_cache_words(row)}")
                for problem in filter(None, (row.get("last_failure"), *row.get("problems", ()))):
                    print(f"    problem: {problem}")
        if not rows:
            print("No sources are configured. Example: gupkg source add backup E:\\gupkg-backup")
        return EXIT_OK

    # Editing: find the entry, change the list, and write it as a whole. What is left undone is said after it.
    undone: list[str] = []
    try:
        found = next((item for item in entries if item.name.casefold() == args.name.casefold()), None)
        if (found is None) != (action == "add"):
            known = ", ".join(item.name for item in entries) or "none"
            raise SettingsError(f"source '{args.name}' is already configured" if found else f"there is no source '{args.name}'; configured: {known}")
        index, keep = entries.index(found) if found is not None else len(entries), None
        is_kept_in = found is not None and scope.settings["install.keep_sources"].casefold() == found.name.casefold()
        if (new := {"add": args.name, "rename": getattr(args, "new_name", "")}.get(action, "")).casefold() in (KEEP_NONE, KEEP_ROOT):
            raise SettingsError(f"a source cannot be called {new}, because that is a value of install.keep_sources; choose another name")
        if action == "add":
            entries.insert(0 if args.first else index, _new_source(run, args.name, args.place))
        elif action == "set":
            entries[index] = _new_source(run, found.name, args.place)
            if is_kept_in and not entries[index].is_folder:
                raise SettingsError(f"downloads are kept in {found.name} (install.keep_sources), so it has to stay a local folder")
        elif action == "remove":
            if is_kept_in:
                raise SettingsError(
                    f"downloads are kept in {found.name}. First choose another place: gupkg settings set install.keep_sources none (or root, or another source)")
            del entries[index]
        elif action == "rename":
            # The name of a remote source is in the install records of the packages that follow it.
            if not found.is_folder:
                raise SettingsError(f"{found.name} is a remote source, and packages follow it by its name; add it under the new name and remove this one")
            if any(item.name.casefold() == args.new_name.casefold() for item in entries if item is not found):
                raise SettingsError(f"source '{args.new_name}' is already configured")
            if is_kept_in and (where := scope.settings.source_of("install.keep_sources")) != LAYER_ROOT:
                raise SettingsError(f"install.keep_sources names {found.name} in the {where} settings (`gupkg settings path`); change it there first")
            entries[index], keep = replace(found, name=args.new_name), args.new_name if is_kept_in else None
        else:
            entries.remove(found)
            before = next((item for item in entries if args.before is not None and item.name.casefold() == args.before.casefold()), None)
            if args.before is not None and before is None:
                raise SettingsError(f"there is no source '{args.before}'")
            entries.insert(0 if args.first else entries.index(before) if before is not None else len(entries), found)
        layer, path = _layer_file(scope)
        saved = settingsedit.edit_sources(path, layer, entries, keep)

        # What a folder holds is shown by `list` and `search` at once.
        changed = next((item for item in entries if item.name == getattr(args, "new_name", args.name) and item.is_folder), None)
        if changed is not None and action in ("add", "set", "rename"):
            folder = source_folder(scope.root, changed.source, run.env)
            try:
                write_index(connect_stores(replace(scope, stores=(folder,), offline_stores=(), store_names=((folder, changed.name),))))
            except OSError as error:
                # The source is saved; only the notes of what it holds are missing until the next pull.
                undone.append(f"WARNING: what {changed.name} holds could not be noted ({error}); run `gupkg source pull {changed.name}`")
    except (settingsedit.SettingsEditError, SettingsError, PackError, OSError) as error:
        return _fail(run, f"source {action}", SettingsError(str(error)))

    # A package that is tied to a source by its old name needs a new link.
    broken = []
    if action in ("remove", "rename"):
        broken = [view.name for view in _catalog(run).list(ListFilter()).views
                  if view.link is not None and (view.link.registry or "").casefold() == args.name.casefold()]
    ways = undone + [f"{name} takes its versions only from {args.name}; run `gupkg link {name}{' ' + args.new_name if action == 'rename' else ''}`" for name in broken]

    if run.args.settings is not None:
        ways.append(f"--settings {run.args.settings} is read after the file that was changed; sources in it replace this list")

    # Say what the list is now, because its order decides, and where the older file went.
    _human(run, "\n".join((
        f"source {action}: {args.name} ({path})", *(f"  {number}. {item.name}  {item.source}" for number, item in enumerate(entries, 1)),
        *ways,
        *((f"The settings file has schema {SCHEMA_SOURCES} now, which gupkg 1.1.21 and older cannot read. The old file is {saved}",) if saved else ()),
    )))
    _document(run, results.envelope(
        f"source {action}", ok=True, exit_code=EXIT_OK, file=str(path), name=args.name, saved=str(saved) if saved else None,
        sources=[{"name": item.name, "from": item.source} for item in entries], linked=broken, notes=ways,
    ))
    return EXIT_OK


def _new_source(run: _Run, name: str, place: str) -> RegistryEntry:
    """Return the entry for *place*; a folder must be outside every root, and is made when its drive is there."""
    if "://" in place:
        return RegistryEntry(name, place)
    if not place.strip():
        raise SettingsError("the source needs an address or a folder")
    if "." in place.split("/")[0].strip(".") and "/" in place and not Path(place).exists():
        raise SettingsError(f"{place} looks like an address; write https://{place}, or .\\{place} for a folder")
    # A relative path means the folder the user is in now, not the root, where the settings would start it.
    written = place if "%" in place else os.path.abspath(place)
    folder = source_folder(run.scope.root, written, run.env)
    require_outside_roots(folder, run.scope.root)
    twin = next((run.scope.source_name(item) for item in (*run.scope.stores, *run.scope.offline_stores)
                 if canonical_path(item) == canonical_path(folder) and run.scope.source_name(item).casefold() != name.casefold()), None)
    if twin is not None:
        raise SettingsError(f"{folder} is already the source {twin}")
    if is_connected(folder):
        folder.mkdir(parents=True, exist_ok=True)
    else:
        print(f"warning: the drive or network share of {folder} is not connected", file=sys.stderr)
    return RegistryEntry(name, written, True)


def _source_folder(run: _Run, named: str) -> Path:
    """Return the folder of ``pack -o``: that of the source called *named*, or the path as it is typed."""
    scope = run.scope
    known = next((store for store in (*scope.stores, *scope.offline_stores) if scope.source_name(store).casefold() == named.casefold()), None)
    if known is not None:
        return known
    if any(item.name.casefold() == named.casefold() for item in scope.settings.registries):
        raise PackError(f"{named} is a remote source, which has only recipes; versions are kept in a local source")
    if not any(char in named for char in "\\/:"):
        raise PackError(f"there is no source '{named}'. Add it with `gupkg source add {named} FOLDER`, or give a path")
    return Path(os.path.abspath(named))


def _backup_folder(run: _Run, named: str | None) -> Path:
    """Return the folder that ``pkg backup`` copies to: the source that ``--to`` or ``install.keep_sources`` names."""
    scope = run.scope
    if named is None and (named := scope.settings["install.keep_sources"]) in (KEEP_NONE, KEEP_ROOT):
        raise PackError(f"install.keep_sources is {named}, so say which source gets the copy: --to SOURCE (`gupkg source list` shows them)")
    folder = _source_folder(run, named)
    if folder not in (*scope.stores, *scope.offline_stores):
        raise PackError(f"{folder} is no source, so gupkg would not find the copy again; first run `gupkg source add NAME {folder}`")
    return folder


def _require_place_to_keep(run: _Run, value: str) -> None:
    """Refuse a value of ``install.keep_sources`` that names no source, or a remote one, where nothing can be kept."""
    entries = run.scope.settings.configured
    found = next((item for item in entries if item.name.casefold() == value.casefold()), None)
    if value.casefold() not in (KEEP_NONE, KEEP_ROOT) and (found is None or not found.is_folder):
        folders = ", ".join(item.name for item in entries if item.is_folder) or "there is none yet: gupkg source add backup E:\\gupkg-backup"
        problem = f"{found.name} is a remote source, which has only recipes" if found is not None else f"there is no source '{value}'"
        raise SettingsError(f"{problem}; use {KEEP_NONE}, {KEEP_ROOT} or the name of a local source ({folders})")


def _layer_file(context: Scope) -> tuple[str, Path]:
    """Return the settings layer and file that a write for *context*'s mode goes to (``<root>\\.gupkg\\settings.toml``)."""
    return LAYER_ROOT, settings_file(context.root)


def _cmd_settings(run: _Run) -> int:
    """Run ``settings show|path|init|set``: read the layers, or change the file of one layer."""
    args = run.args
    action = args.settings_command

    # ``show`` lists every effective value with its layer.
    if action == "show":
        rows = [{"key": item.key, "value": item.value, "layer": item.layer} for item in run.scope.settings.effective()]
        if run.json:
            _document(run, results.envelope("settings show", ok=True, exit_code=EXIT_OK, settings=rows))
        else:
            print("\n".join(f"{row['key']} = {row['value']!r}    ({row['layer']})" for row in rows))
        return EXIT_OK

    # ``path`` lists the settings files of every layer and whether each was applied.
    if action == "path":
        layers = [
            {"layer": item.name, "path": str(item.path) if item.path is not None else None, "status": item.status, "reason": item.reason}
            for item in run.layers
        ]
        if run.json:
            _document(run, results.envelope("settings path", ok=True, exit_code=EXIT_OK, layers=layers))
        else:
            print("\n".join(f"{row['layer']:<9} {row['path'] or '(built in)'}  [{row['status']}{': ' + row['reason'] if row['reason'] else ''}]" for row in layers))
        return EXIT_OK

    # init and set write the run's root file: the user's from a normal shell, the system's from an administrator shell.
    layer, path = _layer_file(run.scope)
    keeps = action == "set" and args.key == "install.keep_sources"
    try:
        if action == "init":
            settingsedit.init_settings(path, layer, str(run.scope.mode), force=args.force)
        else:
            if keeps:
                _require_place_to_keep(run, str(settingsedit.parse_value(args.value)))
            settingsedit.set_setting(path, layer, args.key, args.value)
    except (settingsedit.SettingsEditError, SettingsError) as error:
        return _fail(run, f"settings {action}", SettingsError(str(error)))

    # Say what was written, and what an older gupkg makes of it.
    notes = [
        f"gupkg 1.1.29 and older refuse every command while this key is in the file. After going back to one of them, delete the line "
        f"with keep_sources from {path}"
    ] if keeps else []
    _human(run, "\n".join((f"{action}: {path}" + ("" if action == "init" else f" ({args.key} set)"), *(f"WARNING: {note}" for note in notes))))
    _document(run, results.envelope(f"settings {action}", ok=True, exit_code=EXIT_OK, file=str(path), layer=layer, **({"notes": notes} if notes else {})))
    return EXIT_OK


# ---------------------------------------------------------------------------
# pkg and self
# ---------------------------------------------------------------------------


def _cmd_pkg(run: _Run) -> int:
    """Run the commands ``pkg new|adopt|check|pack|backup|persist|log|pin|launchers|bundle|export``, and say what ``pkg accept`` was replaced by."""
    args = run.args
    action = args.pkg_command
    command = f"pkg {action}"

    # Dispatch the authoring action; a refusal is reported as exit code 2 with a document.
    try:
        if action == "new":
            name, _, version = args.name.partition("@")
            written = authoring.new_package(Path(args.dir) if args.dir else Path.cwd(), name, version or None, args.track)
            _human(run, "\n".join(f"wrote {item}" for item in written))
            _document(run, results.envelope(command, ok=True, exit_code=EXIT_OK, files=[str(item) for item in written]))
            return EXIT_OK
        # The larger actions have handlers of their own.
        if action == "check":
            return _pkg_check(run)
        if action == "adopt":
            return _pkg_adopt(run)
        if action == "pack":
            names = args.names or [view.name for view in _catalog(run).list(ListFilter()).views if view.local is not None and view.name.casefold() != "gupkg"]
            # A test packs nothing, so where the archive would go does not matter.
            if args.test:
                return _lifecycle(run, command, names, lambda target: Request("pack", target, try_seconds=args.seconds or TRIAL_SECONDS))
            output = _source_folder(run, args.output) if args.output is not None else None
            code = _lifecycle(run, command, names, lambda target: Request("pack", target, output=output, as_version=args.as_version, level=args.level, check=args.check))
            # `info` and the message about an unplugged drive read these notes; a run without them has still copied everything.
            if output is not None:
                with suppress(OSError):
                    write_index(run.scope)
            return code
        if action == "backup":
            output = _backup_folder(run, args.to)
            code = _lifecycle(run, command, args.names, lambda target: Request("backup", target, output=output, move=args.move))
            if not args.plan:
                with suppress(OSError):
                    write_index(run.scope)
            return code
        if action == "log":
            return _pkg_log(run)
        if action == "accept":
            raise AuthoringError(_instead_of_accept(args.target))
        if action == "persist":
            return _lifecycle(run, command, [args.target], lambda target: Request("persist", target, paths=tuple(args.paths)))
        if action == "pin":
            return _pkg_pin(run)
        # ``launchers`` and ``export`` are short enough to run here.
        if action == "launchers":
            written = authoring.add_launchers(Path(args.directory))
            _human(run, "\n".join(f"wrote {Path(args.directory) / name}" for name in written))
            _document(run, results.envelope(command, ok=True, exit_code=EXIT_OK, launchers=written))
            return EXIT_OK
        # Export prints the SHA-256 of the ZIP it wrote.
        if action == "export":
            exported = authoring.export_distribution(Path(args.directory), Path(args.output))
            print(exported.sha256, file=sys.stderr if run.json else sys.stdout)
            _document(run, results.envelope(
                command, ok=True, exit_code=EXIT_OK, file=str(exported.path), sha256=exported.sha256, entries=exported.entries))
            return EXIT_OK
        # Whatever remains is ``bundle``.
        return _pkg_bundle(run)
    except (AuthoringError, PackError, PinError) as error:
        print(f"error: {error}", file=sys.stderr)
        _document(run, results.error_document(command, "refused", str(error), EXIT_USER))
        return EXIT_USER


def _pkg_check(run: _Run) -> int:
    """Validate a version directory, a tracker or a whole package root; ``--install`` also runs a sandboxed install."""
    args = run.args
    path = Path(args.path)

    # A folder without its own pkg.toml is treated as a package folder: check each version directory inside it.
    folders = [path]
    if not (path / "pkg.toml").is_file() and path.is_dir():
        folders = sorted(item for item in path.iterdir() if item.is_dir() and (item / "pkg.toml").is_file())

    # Check every folder and build one row per report for the document.
    reports = [check_directory(folder, strict=True) for folder in folders]
    rows = [
        {"path": str(item.path), "kind": item.kind.value if item.kind is not None else None, "ok": item.ok,
         "errors": list(item.errors), "warnings": list(item.warnings)}
        for item in reports
    ]

    # Print every problem; no folder to check is itself a failure.
    code = EXIT_OK if reports and all(item.ok for item in reports) else EXIT_USER
    for item in reports:
        for line in item.errors:
            print(f"error: {item.path}: {line}", file=sys.stderr)
        for line in item.warnings:
            print(f"warning: {item.path}: {line}", file=sys.stderr)
    if not reports:
        print(f"error: {path} holds no pkg.toml", file=sys.stderr)

    # ``--install`` additionally runs a sandboxed install of the first checked folder when the checks passed.
    extra: dict[str, Any] = {}
    if args.install and code == EXIT_OK:
        installed = _sandbox_install(run, reports[0].path)
        extra["install"] = installed
        code = max(code, installed["exit_code"])
    _human(run, "ok" if code == EXIT_OK else "failed")
    _document(run, results.envelope("pkg check", ok=code == EXIT_OK, exit_code=code, checks=rows, **extra))
    return code


def _pkg_adopt(run: _Run) -> int:
    """Write the ``pkg.toml`` of an unpacked program from its shortcuts and, unless ``--no-install``, install it where it stands."""
    args = run.args
    folder = Path(os.path.abspath(args.directory))

    # The package is named by the grouping folders below the root and its own folder, such as `Indie/Teardown`.
    names, above = [folder.parent.name], folder.parent.parent
    while canonical_path(above) != canonical_path(run.scope.root) and (above / GROUP_MARKER).is_file() and above.parent != above:
        names.insert(0, above.name)
        above = above.parent

    # Installing a path outside the run's root would copy the whole program into it: refuse before anything is written.
    if not args.no_install and canonical_path(above) != canonical_path(run.scope.root):
        raise AuthoringError(
            f"{folder} is not inside the root of this run ({run.scope.root}), so installing it would copy it there. "
            f"Run with `--root {above}`, or pass --no-install."
        )

    # The prefix of the shortcut names is --prefix when given (empty: none), else the root's `adopt.shortcut_prefix`.
    prefix = args.prefix if args.prefix is not None else run.scope.settings["adopt.shortcut_prefix"]
    # Without a shortcuts folder the links are looked for in the user's and the machine's Start Menu (the folder above `opt`).
    menus = [found.start_menu.parent for found in (default_folders(run.system, mode) for mode in (Mode.USER, Mode.SYSTEM)) if found]

    # Write pkg.toml from the shortcuts (or the Start Menu links into App).
    adopted = authoring.adopt_version(
        folder, run.system.read_shortcut, run.env,
        shortcuts=Path(args.shortcuts) if args.shortcuts else None, start_menus=menus, prefix=prefix, force=args.force,
    )

    # Report what was written, kept and skipped.
    lines = [f"searched the Start Menu: {', '.join(map(str, adopted.searched))}"] if adopted.searched else []
    lines += [f"wrote {adopted.path}"] + [
        f"  shortcut {name} (its link points into {adopted.read_from[name]}: read as this version's App)"
        if name in adopted.read_from else f"  shortcut {name}" for name in adopted.shortcuts
    ]
    if not adopted.shortcuts:
        lines.append("  no shortcut found: add [[shortcut]] rows to pkg.toml, then run `gupkg install` again")
    lines += [f"  launcher {name}" for name in adopted.launchers]
    lines += [f"  skipped {name}: {reason}" for name, reason in adopted.skipped]
    _human(run, "\n".join(lines))

    # ``--no-install`` stops here with the adopt document.
    if args.no_install:
        _document(run, results.envelope(
            "pkg adopt", ok=True, exit_code=EXIT_OK, file=str(adopted.path), shortcuts=list(adopted.shortcuts),
            launchers=list(adopted.launchers), skipped=[{"file": name, "reason": reason} for name, reason in adopted.skipped],
            searched=[str(menu) for menu in adopted.searched], read_from={name: str(path) for name, path in adopted.read_from.items()},
        ))
        return EXIT_OK

    # The install result is the run's result document (and its exit code); the adopt summary above went to the human output.
    return _lifecycle(run, "install", ["/".join(names)], lambda target: Request("install", target, overwrite=args.overwrite))


def _sandbox_install(run: _Run, version_dir: Path) -> dict[str, Any]:
    """Install *version_dir* into a throw-away root on a pretend machine and return the result document of that install.

    Files and downloads are real, the registry, Start Menu and ``PATH`` are fakes kept in a scratch folder (design section
    16), and the settings are a scratch file that names scratch roots, so nothing of the real machine changes. An elevated
    run refuses: the package's own code would run with an administrator's rights.
    """
    if run.elevated:
        raise ModeRefused("`pkg check --install` runs the package's own code: run it from a normal shell.")

    # Build a scratch root, a settings file that names it and a pretend machine, then install into that.
    with run.system.scratch_directory("gupkg-pkgcheck-") as scratch:
        scratch = Path(scratch)
        roots = {name: scratch / name for name in ("system", "user")}
        # A download with no hash is refused here whatever the author's own setting says, so the check shows it
        # (``--skip-checksum`` still lets it through).
        text = (
            'schema = 5\nregistry = []\n[checksum]\nmissing = "refuse"\n'
            f"[roots]\nsystem = '{roots['system']}'\nuser = '{roots['user']}'\n"
            f"[integration]\nbin = '{scratch / 'bin'}'\nstart_menu = '{scratch / 'menu'}'\n"
        )

        # The scratch settings are fed to the scope loader directly, so no real file is consulted.
        settings_path = scratch / "settings.toml"
        settings_path.write_text(text, encoding="utf-8")
        pretend = FakeSystem.sandbox(scratch / "machine", run.system)
        scope = build_scope(
            system=pretend, env=run.env, location=RunningGupkg("source", run.location.package_dir, ()), settings_path=settings_path,
            read_text=lambda path: text if Path(path) == settings_path else None,
        )

        # Install with every question answered and none asked.
        engine = Engine(system=pretend, env=run.env, scope=scope, yes=True, no_input=True)
        batch = lifecycle.run_batch(engine, [Request("install", str(version_dir), skip=parse_skip_flag(run.args.skip_checksum))])
    return results.result_document("install", batch)


def _instead_of_accept(target: str) -> str:
    """Return what to do instead of ``pkg accept``, which made changed files pass for those of the version that has the vendor's name."""
    name, _, version = target.partition("@")
    package, one = command_name(name), command_name(name, version or "VERSION")
    own = "" if name.casefold() == "gupkg" else (
        f"\n  to keep them for good:           gupkg pkg pack {one} --as {version or 'VERSION'}.local.N, with a number N that is free"
    )
    return (
        "`gupkg pkg accept` does not exist any more, and nothing was changed: a version name now stands for one set of files. If files of App differ:\n"
        f"  the program keeps data there:    gupkg pkg persist {package} PATH\n"
        f"  they are damaged:                gupkg install {one} --refresh\n"
        f"                                   (a version without an address needs its App.7z for that)\n"
        f"  you changed them on purpose:     nothing is needed; the program works, and `gupkg cleanup` does not delete them{own}"
    )


def _instead_of_pack_folder(directory: str, args: argparse.Namespace) -> str:
    """Return what to type instead of ``pkg pack VERSION-DIR -o STORE``, which wrote an archive in another layout."""
    folder = Path(os.path.abspath(directory))
    root = root_of_path(folder) or above_groups(folder.parent)
    # Only a real version folder has a name to fill in; a name that was simply forgotten gets the general form.
    name = command_name(folder.parent.relative_to(root).as_posix(), folder.name) if (folder / "pkg.toml").is_file() and is_version_name(folder.name) else "NAME@VERSION"
    start = f'gupkg --root "{root}"' if name != "NAME@VERSION" else "gupkg"
    output = f'"{args.output}"' if " " in args.output else args.output
    return (
        f"`gupkg pkg pack VERSION-DIR -o STORE` does not exist any more, and nothing was packed. Name the package instead: {start} pkg pack {name} -o {output}. "
        "The copy is then a version folder in that source. Archives that the old command made can still be installed"
    )


def _pkg_log(run: _Run) -> int:
    """Write the files of a version with their SHA-256, as its file list has them; refuse when ``App`` differs from it."""
    # Find the version and its log.
    selection = _catalog(run).resolve(run.args.target)
    view = selection.view
    name = selection.version or (view.installed.version if view.installed is not None else None)
    state = view.local.version(name) if view.local is not None and name is not None else None
    if state is None:
        raise AuthoringError(f"{run.args.target} is not a version of the root")
    skip = skipped_paths(state.manifest, view.local.kept)
    log, why = settled_log(view.path, state.name, skip) if state.populated else (read_log(state.path), "it has no files here")
    if log is None:
        raise AuthoringError(f"{view.name} {state.name}: {why}; `gupkg verify {command_name(view.name)}` says how to get one")
    differs = compare_app(state.path / "App", log, skip) if state.populated else None
    if differs:
        raise AuthoringError(f"the App of {view.name} {state.name} differs from its file list ({differs}); see `gupkg verify {command_name(view.name)}`")

    # Links have no content to check; an existing file is never overwritten.
    text = "".join(f"{item.sha256} *{path}\n" for path, item in log.items() if item.sha256 != LINK_MARK)
    if run.args.output is None:
        if not run.json:
            sys.stdout.write(text)
    else:
        try:
            with open(run.args.output, "x", encoding="utf-8", errors="surrogatepass", newline="\n") as handle:
                handle.write(text)
        except FileExistsError as error:
            raise AuthoringError(f"{run.args.output} exists; it is not overwritten") from error
        _human(run, f"wrote {run.args.output} ({text.count(chr(10))} files)")
    _document(run, results.envelope("pkg log", ok=True, exit_code=EXIT_OK, version=state.name, output=run.args.output,
                                    files={path: item.sha256 for path, item in log.items()}))
    return EXIT_OK


def _pkg_pin(run: _Run) -> int:
    """Show where a receipt's hash came from and, once confirmed, copy it into the version's ``pkg.toml``."""
    args = run.args

    # Find the local version and its receipt; a version without an observed hash has nothing to pin.
    resolved = _catalog(run).resolve(args.target)
    view = resolved.view
    version = resolved.version or (view.installed.version if view.installed is not None else None)
    if view.local is None or version is None or view.local.version(version) is None:
        raise PinError(f"'{args.target}' is not a local version, so there is nothing to pin")
    folder = view.local.version(version).path
    receipt = read_receipt(view.local.path, version)
    record = receipt_checksum(receipt.data) if receipt.data is not None else None
    if record is None or record.observed_sha256 is None:
        raise PinError(f"{view.name} {version} has no receipt with an observed hash (it was verified, or never installed without a download checksum)")

    # An install that was verified against a hash that pkg.toml declares has nothing to pin.
    if record.verified:
        _human(run, f"{view.name} {version} was verified against the hash that its pkg.toml declares: nothing to pin")
        _document(run, results.envelope(
            "pkg pin", ok=True, exit_code=EXIT_OK, package=view.name, version=version, changed=False, verified=True,
            sha256=record.observed_sha256, url=record.url, final_url=record.final_url, size=record.size,
        ))
        return EXIT_OK

    # Show the facts the user is about to rely on, and say plainly that the hash is only what one unverified download produced.
    built = (receipt.data or {}).get("built", {})
    # Gather the facts to display.
    facts = [
        f"package {view.name} {version}",
        f"url:       {record.url or '-'}",
        f"final url: {record.final_url or '-'}",
        f"size:      {record.size if record.size is not None else '-'} bytes",
        f"date:      {built.get('time', '-') if isinstance(built, dict) else '-'}",
        f"sha256:    {record.observed_sha256}",
        "This hash comes from a download that was NOT verified. Pinning it makes later installs fail if the file changes, "
        "but it proves nothing about the file you got the first time.",
    ]

    # Show the facts, then ask for confirmation unless --yes was given.
    for line in facts:
        print(line, file=sys.stderr if run.json else sys.stdout)
    # Ask before writing unless --yes was given; --no-input turns the question into exit code 5.
    if not args.yes:
        question = f"Write this hash into {folder / 'pkg.toml'}?"
        if args.no_input:
            print(f"error: {question} Pass --yes to confirm. Nothing was changed.", file=sys.stderr)
            _document(run, results.error_document("pkg pin", "input-needed", question, EXIT_INPUT))
            return EXIT_INPUT
        # Without --no-input, ask on the terminal; no answer is no.
        print(question, file=sys.stderr)
        if not _ask(question):
            print("Declined. Nothing was changed.", file=sys.stderr)
            _document(run, results.error_document("pkg pin", "input-needed", "Declined. Nothing was changed.", EXIT_INPUT))
            return EXIT_INPUT

    # Copy the hash into pkg.toml and report whether the file changed.
    outcome = pin_hash(folder, record)
    _human(run, "pinned" if outcome.changed else "already pinned")
    _document(run, results.envelope(
        "pkg pin", ok=True, exit_code=EXIT_OK, package=view.name, version=version, changed=outcome.changed, verified=False,
        sha256=record.observed_sha256, url=record.url, final_url=record.final_url, size=record.size,
    ))
    return EXIT_OK


def _pkg_bundle(run: _Run) -> int:
    """Copy the verified bundle of the running gupkg into a version directory and write the version's launchers beside it."""
    # Only a verified bundle may be copied; a source checkout or a damaged install is refused.
    status = self_status(run.location)
    if status.version_root is None or status.integrity is None or not status.integrity.ok:
        raise AuthoringError(
            "the running gupkg has no verified bundle to copy: "
            + ("; ".join(status.integrity.problems()) if status.integrity is not None else "it is a source checkout or its manifest is unreadable")
        )

    # Copy the bundle and report the number of files.
    copied = authoring.bundle_gupkg(Path(run.args.directory), Path(status.version_root) / "gupkg")
    _human(run, f"copied {copied} files into {Path(run.args.directory) / 'gupkg'} and wrote install.cmd and manage.cmd")
    _document(run, results.envelope(
        "pkg bundle", ok=True, exit_code=EXIT_OK, files=copied, version=status.version, launchers=["install.cmd", "manage.cmd"],
    ))
    return EXIT_OK


def _cmd_self(run: _Run) -> int:
    """Run ``self status|repair|update``; the last two are the lifecycle commands applied to ``gupkg``."""
    args = run.args
    action = args.self_command

    # ``status`` reports the interpreter and the manifest check without needing a root.
    if action == "status":
        status = self_status(run.location)
        if run.json:
            _document(run, results.envelope("self status", ok=status.ok, exit_code=EXIT_OK if status.ok else EXIT_FAILED, **status.to_data()))
        else:
            # Text form: version, interpreter, then every note and problem.
            print(f"gupkg {status.version} ({status.kind}) at {status.location}")
            print(f"interpreter: {status.interpreter} ({'bundled' if status.interpreter_bundled else 'NOT the bundled Python'})")
            for note in status.notes:
                print(f"note: {note}")
            for problem in status.problems():
                print(f"problem: {problem}")
            if status.ok:
                print("ok")
        return EXIT_OK if status.ok else EXIT_FAILED

    # The aliases are exactly the lifecycle commands on the package ``gupkg``, in the scope of this run.
    command = {"repair": "repair", "update": "update"}[action]
    root, scope = run.location.root, run.scope

    # Refuse when this gupkg is installed in a different root than the run's: the alias would look for it in the wrong place.
    if run.location.kind == "installed" and root is not None and canonical_path(root) != canonical_path(scope.root):
        if scope.mode is Mode.SYSTEM:
            hint = "the gupkg that is installed in that root"
        elif scope.system.directory_untrusted_reason(root) is None:
            hint = "an administrator shell"
        else:
            hint = f"`--root {root}` (or without `--root`, from a shell that starts this gupkg)"
        return _fail(run, f"self {action}", ModeRefused(
            f"This gupkg is installed in {root}, but the {scope.mode} root of this run is {scope.root}, so `gupkg {command} gupkg` "
            f"would look for it there. Run it from {hint}."))

    # Run the lifecycle command on the package ``gupkg``.
    args.command = command
    return _lifecycle(run, command, ["gupkg"], _requests(args, command))


# ---------------------------------------------------------------------------
# The separate programs
# ---------------------------------------------------------------------------


def _pass_through(tokens: Sequence[str]) -> tuple[str, list[str], list[str]] | None:
    """Return ``(program, arguments, root options)`` when the command is ``tui`` or ``manager``, else ``None``.

    The root options (``--settings PATH``, ``--root DIR``, ``--sandbox DIR``) may come first; everything after the command word belongs to
    the program and is passed on unchanged, ``--help`` included. ``--root`` is passed on (it goes first in the program's arguments);
    ``--settings`` and ``--sandbox`` are refused by ``_forward``.
    """
    # Collect the root options that precede the command word.
    index, root_options = 0, []
    while index < len(tokens):
        token = tokens[index]
        if token in _ROOT_OPTIONS:
            root_options += tokens[index:index + 2]
            index += 2
        # The ``--name=value`` spelling is a single token.
        elif token.startswith(("--settings=", "--root=", "--sandbox=")):
            root_options.append(token)
            index += 1
        else:
            break

    # The next word decides: a separate program, or an ordinary command.
    if index < len(tokens) and tokens[index] in PASS_THROUGH:
        return tokens[index], list(tokens[index + 1:]), root_options
    return None


def _forward(program: str, rest: list[str], root_options: list[str], system: System, location: RunningGupkg) -> int:
    """Start the program of the same gupkg tree with *root_options*' ``--root`` and *rest*; return its exit code."""
    # Only --root is passed on; --settings and --sandbox cannot be forwarded and are refused.
    forwarded: list[str] = []
    index = 0
    while index < len(root_options):
        token = root_options[index]
        if token == "--root":
            forwarded += root_options[index:index + 2]
            index += 2
        # Normalise ``--root=DIR`` to the two-token spelling.
        elif token.startswith("--root="):
            forwarded += ["--root", token[len("--root="):]]
            index += 1
        else:
            print(f"gupkg: error: --settings and --sandbox are not passed on to gupkg-{program}", file=sys.stderr)
            return EXIT_USER
    # The programs start through their own launcher, which runs bootstrap's trust check before importing anything.
    launcher = location.launcher(PASS_THROUGH[program])
    if launcher is None:
        print(
            f"gupkg: error: gupkg-{program} is not part of this gupkg ({PASS_THROUGH[program]} was not found beside "
            f"{location.package_dir}).", file=sys.stderr,
        )
        return EXIT_USER
    # Start the program and pass its exit code through.
    try:
        return system.run_foreground([str(launcher), *forwarded, *rest])
    except OSError as error:
        print(f"gupkg: error: cannot start {launcher}: {error}", file=sys.stderr)
        return EXIT_USER


# ---------------------------------------------------------------------------
# Grammar
# ---------------------------------------------------------------------------


# The handler of each command word, called with the run once the arguments are parsed.
_HANDLERS: dict[str, Callable[[_Run], int]] = {
    **{name: _engine_command for name in _ENGINE_COMMANDS},
    "list": _cmd_list, "info": _cmd_info, "search": _cmd_search, "logs": _cmd_logs, "shell": _cmd_shell,
    "registry": _cmd_registry, "source": _cmd_source, "settings": _cmd_settings, "pkg": _cmd_pkg, "self": _cmd_self,
}


class _Parser(argparse.ArgumentParser):
    """An argument parser that raises ``UsageError`` instead of exiting, and refuses abbreviated options."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("allow_abbrev", False)
        kwargs.setdefault("formatter_class", argparse.RawDescriptionHelpFormatter)
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> Any:  # type: ignore[override]
        """Raise the usage error; ``main`` prints it and returns exit code 2.

        Parameters
        ----------
        message : str
            The parser's message.

        Raises
        ------
        UsageError
            Always.
        """
        raise UsageError(message)


def _normalise(tokens: Sequence[str]) -> list[str]:
    """Spell a bare ``--skip-checksum`` as ``--skip-checksum=`` so that it never takes the next word (a target) as its reason.

    A bare ``--overwrite`` becomes ``--overwrite=`` the same way, so that its usage error names the valid kinds.
    """
    spelled = {"--skip-checksum": "--skip-checksum=", "--overwrite": "--overwrite="}
    return [spelled.get(token, token) for token in tokens]


def _update_options(parser: argparse.ArgumentParser) -> None:
    """Add ``--check-only`` and ``--download-only``, the two ways an ``update`` stops early (one at most)."""
    stops = parser.add_mutually_exclusive_group()
    stops.add_argument(
        "--check-only", action="store_true",
        help="ask the vendor and report what is newer (status update-available or up-to-date); write nothing",
    )
    stops.add_argument(
        "--download-only", action="store_true",
        help="ask the vendor, download, verify and prepare the newer version; switch nothing (`gupkg update NAME` later switches)",
    )


def _events_file_name(text: str) -> str:
    """Accept only a plain, safe file name for ``--events-file``; anything else is a usage error and nothing is written."""
    try:
        return validate_log_file_name(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def _options(
    parser: argparse.ArgumentParser, *, mutating: bool = False, plan: bool = False, skip: bool = False,
    events: bool = False,
) -> None:
    """Add the options a command shares: ``--json``, ``--no-input``, ``--yes``, ``--plan``, ``--skip-checksum``."""
    # Options every command that uses this helper has.
    parser.add_argument("--json", action="store_true", help="print one JSON result document on standard output; human text goes to standard error")
    parser.add_argument("--no-input", action="store_true", help="never ask: a question that would be asked is exit code 5")

    # Switches that only some commands take.
    if mutating:
        parser.add_argument("--yes", action="store_true", help="answer the confirmations (several targets, --purge) with yes")
    else:
        parser.set_defaults(yes=False)
    if plan:
        parser.add_argument("--plan", action="store_true", help="resolve and plan without changing anything")
    # Optional switches, each present only for the commands that take it.
    if skip:
        parser.add_argument(
            "--skip-checksum", nargs="?", const="", default=None, metavar="REASON",
            help="install a download whose version has no known SHA-256 this once, whatever the setting checksum.missing says "
                 "(https:// URLs only); the manager relays --skip-checksum=user-approved",
        )
    # ``--events-file`` is offered only where the command writes an event stream.
    if events:
        parser.add_argument(
            "--events-file", metavar="NAME", type=_events_file_name,
            help="also write the run's events as JSON lines to the plain file NAME (not a path) in the run's log directories",
        )


# The command overview shown at the end of ``gupkg --help``.
HELP_EPILOG = """\
commands, in the order of a task:
  install        install or repair a package
  update         ask the vendor for the newest version, download, verify and switch to it
                 (--check-only reports, --download-only prepares without switching)
  list           show the packages and their status
  info           show everything known about a package

maintenance:
  switch         activate another local version (rollback)
  uninstall      remove the integration (--purge deletes the package too)
  verify         health check: drift, changed files of App, unverified installs (--fix repairs)
  cleanup        remove old Apps, receipts, work folders and logs
  link           take new versions from one source only, from all again, or from none
  logs           list, print or open the logs of a package
  search         find packages in the sources
  shell          print the PATH line of an integrate = "none" root
  source         list | status | pull | add | set | move | rename | remove: where packages come from, in order
  registry       older spelling of source, for the remote sources
  settings       show | path | init | set

authoring:
  pkg            new | adopt | check | pack | backup | persist | pin | log | launchers | bundle | export

gupkg itself:
  self           status | repair | update

separate programs of this gupkg:
  tui            gupkg tui PATH starts gupkg-tui
  manager        gupkg manager ... starts gupkg-manager

Targets are names (firefox, firefox@135.0, main/firefox) or paths. Options go after the command.
Exit status: 0 ok, 2 user or configuration error, 3 the operation failed, 4 internal error, 5 declined or input needed,
6 the package needs a newer gupkg. Add --json for scripts. Run 'gupkg <command> --help' for the options of one command."""


def _shown(text: str) -> dict[str, str]:
    """Return the texts of an action of ``source`` or ``registry``; one without *text* is an older spelling, which the help does not list."""
    return {"help": text, "description": text.capitalize() + "."} if text else {"description": "Older spelling of `pull`."}


def _build_parser() -> argparse.ArgumentParser:
    """Build the whole grammar of design section 10.2 without looking at the machine."""
    parser = _Parser(
        prog="gupkg",
        description="Package manager for Windows applications that need no installer (gupkg).",
        epilog=HELP_EPILOG,
    )
    # Global options come before the command word; they choose the root, the settings file and a pretend machine.
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--settings", type=Path, metavar="PATH", help="read this settings file as the highest layer (user mode only)")
    # --root and --sandbox change where the run works, not what it does.
    parser.add_argument(
        "--root", type=Path, metavar="DIR",
        help="work on this root instead of the default one (in system mode it must be admin-only); the mode is still the mode of "
             "the process: administrator or not",
    )
    parser.add_argument(
        "--sandbox", type=Path, metavar="DIR",
        help="run against a pretend machine kept in DIR: environment variables, PATH, shortcuts and elevation are recorded "
             "in DIR instead of the Windows registry and the Start Menu; files and downloads are real, and packages go into DIR\\root unless "
             "--root, --settings or a target's path names another root",
    )
    # Every command is a sub-parser; the grammar below is the single place where commands and options are declared.
    commands = parser.add_subparsers(dest="command", metavar="<command>", parser_class=_Parser)

    def _add(name: str, text: str, example: str, **options: Any) -> argparse.ArgumentParser:
        """Add one command with its description and an example."""
        command = commands.add_parser(name, description=text, epilog=f"example:\n  {example}", **options)
        return command

    # The lifecycle commands, in the order of a task. Install and update share the questions about the package's other versions.
    sub = _add("install", "Install (or repair) packages: download App if missing, then create shortcuts, PATH entries and shims.",
              "gupkg install firefox")
    sub.add_argument("targets", nargs="+", metavar="TARGET")
    sub.add_argument("--refresh", action="store_true", help="make the App again: from src here or in a local source, else from its address or script")
    sub.add_argument("--ignore-saved", action="store_true", help="with --refresh: use no src, only the address or the script")
    sub.add_argument("--refresh-definition", action="store_true",
                     help="take corrected shortcuts, PATH entries and shims for the active version from its source; nothing is downloaded")
    sub.add_argument("--discard-edits", action="store_true", help="with --refresh-definition: also when you edited pkg.toml (the old one is kept)")
    sub.add_argument("--from", dest="only_source", metavar="SOURCE", help="take new versions from this source only, this once")
    _version_questions(sub)
    _overwrite_option(sub)
    _options(sub, mutating=True, plan=True, skip=True, events=True)

    # Update asks the vendor (with the recipe of a source), downloads, verifies and switches; NAME@VERSION switches to a local one.
    sub = _add(
        "update",
        "Ask each package's vendor for its newest version, with the recipe of the source (or the package's own copy of it), "
        "download and verify it, and switch to it. The old version stays; `gupkg switch` goes back. NAME@VERSION switches "
        "to that local version without asking the vendor.",
        "gupkg update firefox --check-only",
    )
    sub.add_argument("targets", nargs="+", metavar="TARGET")
    _update_options(sub)
    sub.add_argument("--from", dest="only_source", metavar="SOURCE", help="take new versions from this source only, this once")
    sub.add_argument(
        "--refresh-recipe", action="store_true",
        help="replace the package's own update recipe (_check_updates) with the one of the source that it follows; "
             "the old one is saved in the package's .gupkg\\recipes folder",
    )
    _version_questions(sub)
    _overwrite_option(sub)
    _options(sub, mutating=True, plan=True, skip=True, events=True)

    # Switch, uninstall and check act on installed packages.
    sub = _add("switch", "Activate another version of an installed package, normally a local one (the way back).",
              "gupkg switch firefox 134.0")
    sub.add_argument("targets", nargs=1, metavar="TARGET")
    sub.add_argument("version")
    _overwrite_option(sub)
    _options(sub, mutating=True, plan=True, events=True)

    # Uninstall removes the integration; ``--purge`` also deletes the package.
    sub = _add("uninstall", "Remove the integration of packages; --purge also deletes the package folder and its data.",
              "gupkg uninstall firefox --purge")
    sub.add_argument("targets", nargs="+", metavar="TARGET")
    sub.add_argument("--purge", action="store_true", help="also delete the package folder, including its data")
    _options(sub, mutating=True, plan=True, events=True)

    # Verify is the health check; ``--fix`` is its only change.
    sub = _add("verify", "Health check: drift, files of App that differ from the file list, unverified installs. Changes nothing without --fix.",
              "gupkg verify firefox --fix")
    sub.add_argument("targets", nargs="*", metavar="TARGET", help="packages to verify (default: every package)")
    sub.add_argument("--fix", action="store_true", help="re-apply the integration, rebuild a missing App and restore changed files from App.7z")
    sub.add_argument("--against", nargs="?", const="", metavar="FILE",
                     help="compare App with a file list that somebody gave you (App.files or sha256sum); without FILE with the one in a source")
    sub.add_argument("--files", action="store_true", help="read every file of App; otherwise only files whose size or time changed are read")
    _options(sub, mutating=True, events=True)

    # The commands that report: list, info, search, logs, shell.
    sub = _add("list", "List the packages of the run's root with their status; nothing is checked over the network.",
              "gupkg list --outdated --names")
    kinds = sub.add_mutually_exclusive_group()
    for name, text in (("installed", "installed packages"), ("available", "packages of the sources that are not installed"),
                       ("outdated", "packages with a newer known version"), ("broken", "packages that need repair"),
                       ("local", "local packages that are not installed")):
        kinds.add_argument(f"--{name}", action="store_true", help=text)
    sub.add_argument("--details", action="store_true", help="versions, tracker, link and how each package was verified")
    sub.add_argument("--names", action="store_true", help="print only the names, one per line (for scripts)")
    _options(sub)

    # Info and search report on packages without changing anything.
    sub = _add("info", "Show everything known about each package: versions, link, tracker, last check, receipts and log.",
              "gupkg info firefox")
    sub.add_argument("targets", nargs="+", metavar="TARGET")
    _options(sub)

    sub = _add("search", "Find packages in the sources by name.", "gupkg search editor")
    sub.add_argument("query", nargs="?", default="")
    sub.add_argument("--registry", metavar="NAME", help="only this remote source")
    sub.add_argument("--offline", action="store_true", help="read the caches only; never use the network")
    _options(sub)

    # Maintenance commands: cleanup and link.
    sub = _add("cleanup", "Remove old Apps, receipts, work folders, old copies in the caches and logs; never runs by itself.",
              "gupkg cleanup --keep 1")
    sub.add_argument("targets", nargs="*", metavar="TARGET", help="packages to clean (default: every package of the root)")
    sub.add_argument("--keep", type=int, default=1, metavar="N", help="older Apps to keep (default: 1)")
    sub.add_argument("--bundled", action="store_true", help="also drop bundled gupkg copies where a launcher would find another gupkg (gupkg-location or PATH)")
    _options(sub, mutating=True, plan=True, events=True)

    # Link chooses the source that a package follows.
    sub = _add("link", "Take new versions only from one source (its name, or SOURCE/NAME for a package that has another name there). Without a source: "
              "from all again. --unlink: follow no recipe but the package's own.", "gupkg link teardown games")
    sub.add_argument("target", metavar="TARGET")
    sub.add_argument("entry", nargs="?", metavar="SOURCE[/NAME]")
    sub.add_argument("--unlink", action="store_true", help="follow no source")
    _options(sub, mutating=True, plan=True, events=True)

    # Logs and shell take a target or a root and print or open.
    sub = _add("logs", "List the run logs of a package (or of the root); --path prints the newest, --open opens it.",
              "gupkg logs firefox --path")
    sub.add_argument("target", nargs="?", metavar="TARGET")
    group = sub.add_mutually_exclusive_group()
    group.add_argument("--open", action="store_true", help="open the newest log")
    group.add_argument("--path", action="store_true", help="print the path of the newest log")
    _options(sub)

    sub = _add("shell", "Print the PATH line for a root that does not touch the environment (integrate = \"none\").",
              "gupkg shell")
    _options(sub)

    # The registry command and its actions.
    sub = _add("registry", "Older spelling of `gupkg source`, for the remote sources only.", "gupkg registry status")
    actions = sub.add_subparsers(dest="registry_command", required=True, metavar="<action>", parser_class=_Parser)
    for name, text in (("pull", "refresh the caches of the remote sources"), ("sync", ""), ("status", "show what each cache holds and how old it is"),
                       ("list", "list the remote sources"), ("add", "add a remote source"), ("remove", "remove a remote source")):
        # Each action is a leaf; only some take arguments. ``sync`` is the older name of ``pull`` and is not shown.
        leaf = actions.add_parser(name, **_shown(text), epilog=f"example:\n  gupkg registry {name}" + (" main" if name == "remove" else (" extra https://example.org/registry.zip" if name == "add" else "")))
        if name in ("pull", "sync"):
            leaf.add_argument("names", nargs="*", metavar="NAME")
            leaf.add_argument("--offline", action="store_true", help="ask nobody; only report the caches")
        if name == "add":
            leaf.add_argument("name")
            leaf.add_argument("source")
        if name == "remove":
            leaf.add_argument("name")
        _options(leaf, events=name in ("pull", "sync"))

    # The source command: every place that packages come from, in one list.
    sub = _add("source", "The places that packages come from, in the order of their priority: remote sources, which have recipes, and local folders, "
               "which also keep files of versions. gupkg reads a remote source from its cache, and a pull refreshes that; a folder is read directly.", "gupkg source add backup E:\\gupkg-backup")
    actions = sub.add_subparsers(dest="source_command", required=True, metavar="<action>", parser_class=_Parser)
    for name, text, example in (
        ("list", "list the sources in their order", ""), ("status", "show what each source has, how old its cache is and what is wrong in it", ""),
        ("pull", "refresh the caches of the remote sources, or of the one that you name", ""), ("sync", "", ""),
        ("add", "add a remote address or a local folder", " backup E:\\gupkg-backup"),
        ("set", "change where a source is", " backup F:\\gupkg-backup"), ("move", "change the priority of a source (default: last)", " backup --first"),
        ("rename", "rename a local source", " backup games"), ("remove", "remove a source; its files stay", " backup"),
    ):
        leaf = actions.add_parser(name, **_shown(text), epilog=f"example:\n  gupkg source {name}{example}")
        if name in ("pull", "sync"):
            leaf.add_argument("names", nargs="*", metavar="NAME")
            leaf.add_argument("--offline", action="store_true", help="ask nobody; only report the caches")
        if name in ("add", "set", "move", "rename", "remove"):
            leaf.add_argument("name", metavar="NAME")
        if name in ("add", "set"):
            leaf.add_argument("place", metavar="FROM", help="the address of a Git repository or ZIP archive (a remote source), or a folder (a local one)")
        if name == "rename":
            leaf.add_argument("new_name", metavar="NEW-NAME")
        if name in ("add", "move"):
            leaf.add_argument("--first", action="store_true", help="make it the first one")
        if name == "move":
            leaf.add_argument("--before", metavar="OTHER", help="put it before this source")
        _options(leaf, events=name in ("pull", "sync"))

    # The settings command and its actions.
    sub = _add("settings", "Show, locate, create and change settings files.", "gupkg settings show")
    actions = sub.add_subparsers(dest="settings_command", required=True, metavar="<action>", parser_class=_Parser)
    for name, text in (("show", "show every effective setting and its layer"), ("path", "show the settings files of every layer"),
                       ("init", "create a settings file"), ("set", "set one value")):
        # Each settings action is a leaf; only some take arguments.
        leaf = actions.add_parser(name, help=text, description=text.capitalize() + ".", epilog=f"example:\n  gupkg settings {name}" + (" logs.keep_runs 20" if name == "set" else ""))
        if name == "init":
            leaf.add_argument("--force", action="store_true", help="replace an existing file")
        if name == "set":
            leaf.add_argument("key")
            leaf.add_argument("value")
        _options(leaf)

    # The authoring commands of the ``pkg`` group.
    sub = _add("pkg", "Authoring: create, validate, pack, pin, bundle and export package definitions.", "gupkg pkg check .")
    actions = sub.add_subparsers(dest="pkg_command", required=True, metavar="<action>", parser_class=_Parser)
    # Each ``pkg`` action is a leaf parser; new and check come first.
    leaf = actions.add_parser("new", help="write a starter package definition", description="Write a starter package definition.", epilog="example:\n  gupkg pkg new mytool --track github:owner/mytool")
    leaf.add_argument("name", metavar="NAME[@VERSION]")
    leaf.add_argument("--track", metavar="github:OWNER/REPO", help="write a tracker that follows the releases of a GitHub repository")
    leaf.add_argument("--dir", metavar="FOLDER", help="the folder that receives the package (default: the current folder)")
    _options(leaf)
    # Check validates definitions and can run a sandboxed install.
    leaf = actions.add_parser("check", help="validate a version directory, a tracker or a package folder", description="Validate a version directory, a tracker or a package folder.", epilog="example:\n  gupkg pkg check .\\mytool\\1.0 --install")
    leaf.add_argument("path")
    leaf.add_argument("--install", action="store_true", help="also run a sandboxed install (files and downloads are real)")
    _options(leaf, skip=True)
    # Adopt writes ``pkg.toml`` from an installer's shortcuts.
    leaf = actions.add_parser(
        "adopt",
        help="write the pkg.toml of a program already unpacked in App, then install it",
        description="Write the pkg.toml of a program that is already unpacked in App from the Start Menu shortcuts its installer made "
                    "(moved into a `shortcuts` folder beside App; without that folder, the Start Menu links into App), then install it "
                    "where it stands. Links into `current` or another version of the package are read as links into this App. "
                    "Uninstallers and links outside App are skipped. The root is two folders above VERSION-DIR unless --root is given.",
        epilog="example:\n  cd C:\\Games\\Teardown\\v1.0\n  gupkg pkg adopt",
    )
    leaf.add_argument("directory", nargs="?", default=".", metavar="VERSION-DIR", help="the version directory (default: the current folder)")
    # Adopt reads the links from a folder and can replace or skip the install step.
    leaf.add_argument("--shortcuts", metavar="FOLDER", help="the folder that holds the .lnk files (default: VERSION-DIR\\shortcuts)")
    leaf.add_argument(
        "--prefix", metavar="FOLDER", type=_start_menu_subfolder,
        help="a folder put before each shortcut name, relative to the root's Start Menu folder, never a full path "
             "(default: the setting adopt.shortcut_prefix, empty by default; --prefix \"\" means none)",
    )
    leaf.add_argument("--force", action="store_true", help="replace an existing pkg.toml (kept as pkg.toml.old)")
    leaf.add_argument("--no-install", action="store_true", help="write pkg.toml and the launchers only")
    _overwrite_option(leaf)
    _options(leaf, mutating=True)
    # Pack compresses versions where they are, or into a source.
    leaf = actions.add_parser(
        "pack", help="keep versions as App.7z, which `gupkg switch` unpacks again",
        description="Compress the App of every old version of a package, or of the version that you name, into App.7z in its folder src, and read "
                    "the archive back. Nothing is deleted: `gupkg cleanup NAME` then deletes the App of old versions that are packed, and "
                    "`gupkg switch NAME VERSION` unpacks one again, without the vendor. A version from a vendor is packed only while its files "
                    "are the installed ones. To pack files that you changed, give them a version of their own: NAME@VERSION --as VERSION.local.1. "
                    "Such a version is used only when you name it. With -o, the archive goes to a source instead. --level "
                    "chooses between time and size: store (no compression), fast, normal (the default), high, and max, which can take hours "
                    "and about 21 GB of memory (less on a smaller machine). --test tries them all on a sample of the program, packs nothing, "
                    "and suggests one.",
        epilog="example:\n  gupkg pkg pack gimp\n  gupkg pkg pack gimp@3.0\n  gupkg pkg pack gimp@3.0 --as 3.0.local.1\n  gupkg pkg pack gimp -o backup\n"
               "  gupkg pkg pack --all\n  gupkg pkg pack gimp --test\n  gupkg pkg pack gimp --level max",
    )
    leaf.add_argument("names", nargs="*", metavar="NAME[@VERSION]", help="packages whose old versions are packed, or one version, also the active one; with -o every version")
    leaf.add_argument("--all", action="store_true", help="pack the old versions of every package of the root")
    leaf.add_argument("-o", "--output", metavar="SOURCE", help="copy to this source (its name) or folder instead; the root stays as it is")
    leaf.add_argument("--level", choices=tuple(PACK_LEVELS), help=f"how hard to compress, from the fastest to the smallest (default: {DEFAULT_PACK_LEVEL})")
    leaf.add_argument("--test", action="store_true", help="only try every level on a sample, and show size, time and a suggestion")
    leaf.add_argument("--seconds", type=_trial_seconds, metavar="N", help=f"with --test: the longest time for each level (default: {TRIAL_SECONDS})")
    leaf.add_argument("--as", dest="as_version", metavar="VERSION", help="make a new version of the files as they are now, such as 3.0.local.1, here or with -o in the source")
    leaf.add_argument("--check", action="store_true", help="with -o: read a copy that is there already completely, and certify it")
    _options(leaf, mutating=True, events=True)
    leaf = actions.add_parser(
        "backup", help="copy what App is made from, the files in src, to a source",
        description="Copy the recipe of a version and everything in its folder src (downloads, installers, App.7z) to the same version folder of a "
                    "local source. A download that is not in src is taken from the download cache or from the vendor, and has to have its "
                    "recorded download checksum. Every copy is read back and compared, and nothing that is there is replaced. With --move the files are then "
                    "deleted from src in the root, except for the active version; an old version without App needs the source from then on. The "
                    "program itself is copied by `gupkg pkg pack NAME -o SOURCE`.",
        epilog="example:\n  gupkg pkg backup gimp --to backup\n  gupkg pkg backup gimp@3.0 --to backup --move",
    )
    leaf.add_argument("names", nargs="+", metavar="NAME[@VERSION]", help="packages, or one version of each; without a version every one that has something here")
    leaf.add_argument("--to", metavar="SOURCE", help="the source, by its name or folder (default: the one that the setting install.keep_sources names)")
    leaf.add_argument("--move", action="store_true", help="delete the files from src in the root when all of them are in the source")
    _options(leaf, mutating=True, plan=True, events=True)
    leaf = actions.add_parser(
        "log", help="write the file list of a version (the SHA-256 of every file of App), to give out",
        description="Write the SHA-256 of every file of App in the format of sha256sum. Others check their App with `gupkg verify NAME --against "
                    "FILE`. As <name>\\<version>\\App.files in a source it is found without naming it.",
        epilog="example:\n  gupkg pkg log teardown -o teardown.sha256",
    )
    leaf.add_argument("target", metavar="NAME[@VERSION]", help="the package (default version: the active one)")
    leaf.add_argument("-o", "--output", metavar="FILE", help="write to this new file instead of the screen")
    _options(leaf)
    # The command is gone; it stays known, so that somebody who remembers it reads what to do instead.
    leaf = actions.add_parser(
        "accept", help="removed: says what to do instead when files of App differ",
        description="This command was removed. It changes nothing, and says what to do when files of App differ from the installed ones.",
        epilog="example:\n  gupkg pkg accept teardown",
    )
    leaf.add_argument("target", metavar="NAME[@VERSION]", help="the package (default version: the active one)")
    _options(leaf, mutating=True, events=True)
    leaf = actions.add_parser(
        "persist", help="move data that a program keeps in App to the package's data folder",
        description="Move files or folders of the active version from App to <package>\\data, where every version uses them: settings, saves, "
                    "logs. A folder is replaced by a link; a file is copied, and saved again whenever its version is left. Only in the user root.",
        epilog="example:\n  gupkg pkg persist teardown saves config.ini",
    )
    leaf.add_argument("target", metavar="NAME")
    leaf.add_argument("paths", nargs="+", metavar="PATH", help="a file or folder, relative to App")
    _options(leaf, mutating=True, events=True)
    # Pin and bundle work with receipts and the running gupkg.
    leaf = actions.add_parser("pin", help="write the download checksum of an unverified install into pkg.toml", description="Write the download checksum that gupkg noted at an unverified install into the version's pkg.toml.", epilog="example:\n  gupkg pkg pin mytool@1.0")
    leaf.add_argument("target", metavar="TARGET")
    _options(leaf, mutating=True)
    # Bundle copies the running gupkg into a version directory.
    leaf = actions.add_parser("bundle", help="copy the running gupkg into a version directory", description="Copy the running gupkg's verified bundle into a version directory.", epilog="example:\n  gupkg pkg bundle .\\mytool\\1.0")
    leaf.add_argument("directory", metavar="VERSION-DIR")
    _options(leaf)
    # Launchers copies ``install.cmd`` and ``manage.cmd`` into a version directory.
    leaf = actions.add_parser(
        "launchers", help="write install.cmd and manage.cmd into a version directory", description="Copy install.cmd and manage.cmd into a version directory (replacing the ones there), so the package "
                                 "can be installed and managed from a double-click.",
        epilog="example:\n  gupkg pkg launchers C:\\Games\\Teardown\\v1.0",
    )
    leaf.add_argument("directory", nargs="?", default=".", metavar="VERSION-DIR", help="the version directory (default: the current folder)")
    _options(leaf)
    # Export writes a distribution ZIP of a version directory.
    leaf = actions.add_parser("export", help="write a distribution ZIP of a version directory", description="Write a distribution ZIP of a version directory and print its SHA-256.", epilog="example:\n  gupkg pkg export .\\mytool\\1.0 -o mytool-1.0.zip")
    leaf.add_argument("directory", metavar="VERSION-DIR")
    leaf.add_argument("-o", "--output", required=True, metavar="X.zip")
    _options(leaf)

    # The ``self`` aliases for gupkg's own maintenance.
    sub = _add("self", "Check and maintain gupkg itself; repair and update are `gupkg install gupkg` and `gupkg update gupkg`.",
              "gupkg self status")
    actions = sub.add_subparsers(dest="self_command", required=True, metavar="<action>", parser_class=_Parser)
    # Status reports the interpreter and the manifest check.
    leaf = actions.add_parser("status", help="report the interpreter and the MANIFEST.sha256 check", description="Report the interpreter and the MANIFEST.sha256 check.", epilog="example:\n  gupkg self status")
    _options(leaf)
    # Repair and update are the lifecycle commands on the package ``gupkg``; update takes its two ways to stop early.
    for name, text in (("repair", "re-apply gupkg's own integration"),
                       ("update", "look for a new gupkg release, download, verify and switch to it")):
        leaf = actions.add_parser(name, help=text, description=text.capitalize() + ".", epilog=f"example:\n  gupkg self {name}")
        if name == "update":
            _update_options(leaf)
        _overwrite_option(leaf)
        _options(leaf, mutating=True, plan=True, skip=name != "repair", events=True)
        leaf.set_defaults(targets=None, check_only=False, download_only=False)

    # The separate programs appear in the help and are started before argparse sees their arguments.
    for word, program in PASS_THROUGH.items():
        commands.add_parser(word, description=f"Start {program.removesuffix('.cmd')} of this gupkg with the same arguments.",
                            epilog=f"example:\n  gupkg {word} ...", add_help=False)
    return parser
