"""The command line of the registry tool: ``update``, ``pin``, ``launchers`` and ``validate``.

Exit status: 0 on success, 1 when a package failed or the registry has problems, 2 for a usage
or registry-file error. ``update`` never commits or pushes unless ``--auto-push`` is given.

Usage and API
-------------
``main(argv, system=None, environ=None)`` runs one command; ``python -m gupkg_registry`` calls it.
``update`` takes the package names to check (default: all), ``--registry PATH`` (default: the
current folder), ``--sandbox DIR`` (default: a temporary folder removed afterwards) and
``--auto-push``.

Implementation Approach
-----------------------
Each command is a small handler that resolves its sandbox, delegates the real work to the update,
validate and publish modules, and turns their reports and errors into printed lines and an exit
status. Progress is printed as packages are checked so a long run shows where it is.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from gupkg.report.summary import packages_text
from gupkg.system.port import System
from gupkg.system.windows import WindowsSystem

from .layout import RegistryFileError
from .publish import PublishError, commit_and_push
from .update import Outcome, pin_version, sync_launchers, update_registry
from .validate import validate_registry


def main(argv: Sequence[str] | None = None, *, system: System | None = None, environ: Mapping[str, str] | None = None) -> int:
    """Run one command and return its exit status (see the module docstring).

    Parameters
    ----------
    argv : Sequence[str] or None
        Command-line arguments without the program name; ``None`` reads ``sys.argv``.
    system : System or None
        Machine access used by the commands; ``None`` uses the real Windows system.
    environ : Mapping[str, str] or None
        Environment passed to trackers; ``None`` uses ``os.environ``.

    Returns
    -------
    int
        0 on success, 1 when a package failed or the registry has problems, 2 for a usage or
        registry-file error.
    """
    args = _parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    system = system if system is not None else WindowsSystem()
    environ = os.environ if environ is None else environ
    return int(args.run(args, system, environ))


def _sandbox(args: argparse.Namespace) -> tuple[Path, bool]:
    """Return the sandbox folder and whether this run created it (and so removes it)."""
    if args.sandbox is not None:
        return args.sandbox.resolve(), False
    return Path(tempfile.mkdtemp(prefix="gupkg-registry-")).resolve(), True


def _push_options(args: argparse.Namespace) -> dict[str, object]:
    """Return the keyword arguments of ``commit_and_push`` that the command line chose."""
    return {"allow_computed": args.allow_computed, "remote": args.remote, "branch": args.branch}


def _print(outcome: Outcome) -> None:
    """Print one outcome line."""
    flag = ("  [REVIEW]" if outcome.review else "") + ("  [UNVERSIONED]" if outcome.unversioned else "")
    print(f"{outcome.status:8} {outcome.package} {outcome.version or ''}: {outcome.message}{flag}".rstrip(), flush=True)


def _print_summary(outcomes: Sequence[Outcome]) -> None:
    """Print the counts, then the packages by outcome: updated, to review, failed (with the reason) and current."""
    # One summary line with the non-zero status counts.
    counts = {status: sum(1 for o in outcomes if o.status == status) for status in ("added", "pinned", "current", "failed")}
    print("summary: " + ", ".join(f"{count} {status}" for status, count in counts.items() if count) + f" of {packages_text(len(outcomes))}", flush=True)
    # Packages that changed the registry, with the subsets that need a human look.
    written = [o for o in outcomes if o.status in ("added", "pinned")]
    if written:
        print(f"updated ({len(written)}): " + ", ".join(f"{o.package} {o.version}" for o in written))
    review = [o for o in written if o.review]
    if review:
        print(f"hash computed by the registry tool, review before pushing ({len(review)}): " + ", ".join(o.package for o in review))
    unversioned = [o for o in written if o.unversioned]
    if unversioned:
        print(f"download address has no version in it ({len(unversioned)}): " + ", ".join(o.package for o in unversioned))
    # Failures are listed with their reasons; unchanged packages come last.
    failed = [o for o in outcomes if o.status == "failed"]
    if failed:
        print(f"failed ({len(failed)}):")
        for outcome in failed:
            print(f"  {outcome.package}: {outcome.message}")
    current = [o for o in outcomes if o.status == "current"]
    if current:
        print(f"already current ({len(current)}): " + ", ".join(o.package for o in current), flush=True)


class _Progress:
    """Print ``[n/total] name ...`` when a package starts and its outcome on the same line when it ends."""

    def __init__(self) -> None:
        self.open = False

    def start(self, name: str, number: int, total: int) -> None:
        """Announce the package being checked (the outcome line completes it).

        Parameters
        ----------
        name : str
            Package name.
        number : int
            One-based position of the package in this run.
        total : int
            Number of packages in this run.
        """
        if self.open:
            print(flush=True)
        print(f"[{number}/{total}] {name} ... ", end="", flush=True)
        self.open = True

    def outcome(self, outcome: Outcome) -> None:
        """Print the outcome, finishing the open line.

        Parameters
        ----------
        outcome : Outcome
            Result for the package just announced.
        """
        self.open = False
        _print(outcome)

    def finish(self) -> None:
        """End a line left open by a package that had no tracker."""
        if self.open:
            print(flush=True)
            self.open = False


def _run_update(args: argparse.Namespace, system: System, environ: Mapping[str, str]) -> int:
    """Run the trackers; commit and push only with ``--auto-push``."""
    # Run the trackers in a sandbox that is removed afterwards if this run created it.
    sandbox, temporary = _sandbox(args)
    progress = _Progress()
    # Check the packages; a malformed registry file is a usage error, and the sandbox goes either way.
    try:
        report = update_registry(
            args.registry,
            system,
            sandbox=sandbox,
            names=args.packages or None,
            environ=environ,
            # Progress lines are printed as each package starts and finishes.
            on_start=progress.start,
            on_outcome=progress.outcome,
        )
    except RegistryFileError as error:
        progress.finish()
        print(f"error: {error}", file=sys.stderr)
        return 2
    finally:
        # Remove the sandbox only when this run created it.
        if temporary:
            shutil.rmtree(sandbox, ignore_errors=True)
    # Report, then publish only when the user asked for it and something was written.
    progress.finish()
    _print_summary(report.outcomes)
    if args.auto_push and report.written:
        try:
            commit_and_push(system, args.registry, report.outcomes, **_push_options(args))
        except PublishError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        print("committed and pushed")
    # Without --auto-push the maintainer reviews and commits by hand.
    elif report.written:
        print("new versions are written but not committed: review them, then commit and push (or use --auto-push).")
    return 0 if report.ok else 1


def _run_pin(args: argparse.Namespace, system: System, environ: Mapping[str, str]) -> int:
    """Give a version its first hash; commit and push only with ``--auto-push``."""
    # Pin in a sandbox that is removed afterwards if this run created it.
    sandbox, temporary = _sandbox(args)
    try:
        outcome = pin_version(args.registry, system, args.version, sandbox=sandbox, environ=environ)
    except RegistryFileError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    finally:
        if temporary:
            shutil.rmtree(sandbox, ignore_errors=True)
    # A failed pin is never published; otherwise push only on request.
    _print(outcome)
    if outcome.status == "failed":
        return 1
    if args.auto_push:
        try:
            commit_and_push(system, args.registry, [outcome], **_push_options(args))
        except PublishError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
    return 0


def _run_validate(args: argparse.Namespace, system: System, environ: Mapping[str, str]) -> int:
    """Validate the registry and print every problem."""
    report = validate_registry(args.registry)
    for problem in report.problems:
        print(f"problem: {problem}")
    print(
        f"{packages_text(report.packages)}, {report.versions} pinned versions, {len(report.hook_files)} hook files, "
        f"{len(report.unpinned)} unpinned: {'OK' if report.ok else str(len(report.problems)) + ' problems'}"
    )
    return 0 if report.ok else 1


def _run_launchers(args: argparse.Namespace, system: System, environ: Mapping[str, str]) -> int:
    """Write the generated launchers into the whole registry (and refresh the fingerprints they change)."""
    try:
        changed = sync_launchers(args.registry)
    except RegistryFileError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    for line in changed:
        print(line)
    print(f"{len(changed)} launcher files changed" + ("; review and commit them" if changed else ""))
    return 0


def _parser() -> argparse.ArgumentParser:
    """Build the argument parser."""
    parser = argparse.ArgumentParser(prog="gupkg-registry", description="Keep a gupkg registry's pinned versions current.")
    commands = parser.add_subparsers(dest="command", required=True)

    # Option groups shared by several subcommands.
    def common(sub: argparse.ArgumentParser) -> None:
        """Add the option every command shares.

        Parameters
        ----------
        sub : argparse.ArgumentParser
            The subparser to extend.
        """
        sub.add_argument("--registry", type=Path, default=Path.cwd(), help="the registry checkout (default: current folder)")

    # The download and publish options belong to the commands that fetch artifacts.
    def network(sub: argparse.ArgumentParser) -> None:
        """Add the options of commands that download and may publish.

        Parameters
        ----------
        sub : argparse.ArgumentParser
            The subparser to extend.
        """
        # Where downloads go, then whether and where to publish.
        sub.add_argument("--sandbox", type=Path, metavar="DIR", help="scratch folder for downloads and staging (default: temporary)")
        sub.add_argument("--auto-push", action="store_true", help="commit the written versions and push (default: write only)")
        sub.add_argument("--allow-computed", action="store_true", help="with --auto-push, also publish hashes the tool computed itself (trust on first use)")
        sub.add_argument("--remote", help="with --auto-push, the remote to push to (default: the branch's upstream)")
        sub.add_argument("--branch", help="with --auto-push, the branch to push to (default: the branch's upstream)")

    # One subparser per command, each bound to its handler through ``run``.
    update = commands.add_parser("update", help="run trackers and write new pinned versions")
    update.add_argument("packages", nargs="*", help="only these packages (default: all)")
    common(update)
    network(update)
    update.set_defaults(run=_run_update)

    # ``pin`` shares the download and publish options with ``update``.
    pin = commands.add_parser("pin", help="give a version without a hash its first one (NAME/VERSION)")
    pin.add_argument("version", help="the version directory, as name/version")
    common(pin)
    network(pin)
    pin.set_defaults(run=_run_pin)

    # ``launchers`` and ``validate`` work on the checkout alone and never touch the network.
    launchers = commands.add_parser("launchers", help="write install.cmd and manage.cmd into every version and check-updates.cmd into every tracker")
    common(launchers)
    launchers.set_defaults(run=_run_launchers)

    validate = commands.add_parser("validate", help="check the whole registry (what CI runs)")
    common(validate)
    validate.set_defaults(run=_run_validate)
    return parser
