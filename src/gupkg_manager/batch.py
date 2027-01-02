"""The manager's own batch logic: the inventory of every package, which packages a command acts on, and the batch commands.

``gupkg-manager`` reads the inventory in-process (the core functions behind ``gupkg list --json``) and selects the packages a command acts on: the
named ones, or with ``--all`` (``update``: every installed package that is not broken; ``repair``: every installed package,
except one whose active version is unknown and would have to be chosen;
``verify``: every package of the root). The confirmation and the
execution (one call of the CLI, in the run's scope) are the shared flows of ``gupkg_ui.flows``, which the batch functions here apply to the selection.

Usage and API
-------------
``await load_inventory(env)`` returns the ``PackageRow`` list (``available=True`` adds the registry's packages that are not installed).
``pick(rows, command)`` selects the rows of ``--all``; ``named(rows, names)`` the rows of named packages. ``await update_all``, ``await repair_all``
and ``await verify_all`` run the batch commands and return a ``BatchOutcome``.

Implementation Approach
-----------------------
Selection is a pure function of the inventory, so the browser, the non-interactive commands and the tests agree on which packages a batch holds.
A name that the inventory does not know is still passed on: the CLI is the one that says why it cannot act on it.
"""

from __future__ import annotations

from collections.abc import Sequence

from gupkg_ui.flows import run_operation, run_update
from gupkg_ui.interaction import Interaction
from gupkg_ui.plans import PackageRow
from gupkg_ui.render import literal
from gupkg_ui.session import BatchOutcome, BatchSession, Sink
from gupkg_ui.startup import UiEnvironment

# The list statuses of an installed package: what ``repair --all`` acts on.
INSTALLED = frozenset({"installed", "outdated", "broken"})
# What ``update --all`` (and the browser's U and C) act on: installed packages that are not broken (a broken one needs repair first).
UPDATABLE = frozenset({"installed", "outdated"})


async def load_inventory(env: UiEnvironment, *, available: bool = False) -> list[PackageRow]:
    """Return the packages of the run's root, plus the registry's not-yet-installed ones when *available* is true.

    The read is in-process: it calls the core functions that ``gupkg list --json`` and ``gupkg list --available --json`` use, in the run's scope; no
    subprocess is started (decision D53).

    Parameters
    ----------
    env : UiEnvironment
        The run's environment: client, scope and settings.
    available : bool
        Also include the registry's packages that are not installed.

    Returns
    -------
    list of PackageRow
        One row per package.

    Raises
    ------
    DocumentError
        If the listing cannot be read.
    Exception
        Whatever the core raises (an unreadable root, say); the caller shows it.
    """
    return await env.source.inventory(available=available)


def pick(rows: Sequence[PackageRow], command: str) -> list[PackageRow]:
    """Return the rows an ``--all`` batch of *command* acts on.

    ``update`` takes every installed package that is not broken (an update asks each one's vendor; a broken package needs repair first),
    ``repair`` every installed package except one whose active version a person has to name, and any other command every package that is in a root.

    Parameters
    ----------
    rows : Sequence of PackageRow
        The whole inventory.
    command : str
        ``update``, ``repair`` or any other command name.

    Returns
    -------
    list of PackageRow
        The rows the batch acts on, in inventory order.

    Examples
    --------
    >>> rows = [PackageRow("a", "installed", "1", None, None, None), PackageRow("b", "local", None, "1", None, None)]
    >>> [row.name for row in pick(rows, "update")], [row.name for row in pick(rows, "verify")]
    (['a'], ['a', 'b'])
    """
    if command == "update":
        return [row for row in rows if row.status in UPDATABLE]
    if command == "repair":
        return [row for row in rows if row.status in INSTALLED and row.way_back is None]
    return [row for row in rows if row.status != "available"]


def left_out(rows: Sequence[PackageRow], command: str = "update") -> list[str]:
    """Return why an update or a repair passes over some of *rows*, one sentence per reason; a repair names each way back.

    Parameters
    ----------
    rows : Sequence of PackageRow
        The packages that were listed.
    command : str, default="update"
        ``update`` or ``repair``.

    Returns
    -------
    list of str
        Nothing when no package is passed over that may be installed.

    Examples
    --------
    >>> left_out([PackageRow("a", "broken", None, "1", None, None), PackageRow("b", "local", None, "1", None, None)])
    ['Left out, needs repair: a']
    """
    repair = command == "repair"
    choose = [row for row in rows if repair and row.way_back]
    broken = [literal(row.name, limit=60) for row in rows if row.status == "broken" and not repair]
    unknown = [literal(row.name, limit=60) for row in rows if row.maybe_installed and row not in choose]
    lines = [f"Left out, not known which version was active: {literal(row.name, limit=60)}: {literal(row.way_back)}" for row in choose]
    return lines + [f"Left out, {why}: {', '.join(names)}" for why, names in (
        ("needs repair", broken), ("not known whether installed (`gupkg info NAME` says what to do)", unknown),
    ) if names]


def named(rows: Sequence[PackageRow], names: Sequence[str]) -> list[PackageRow]:
    """Return one row per name, in the order given: the inventory's row, or a bare row the CLI will judge.

    Parameters
    ----------
    rows : Sequence of PackageRow
        The inventory (with the registry's packages, for ``install``).
    names : Sequence of str
        The names the person gave; a repeated name is kept once.

    Returns
    -------
    list of PackageRow
        The rows to act on.

    Examples
    --------
    >>> [(row.name, row.status) for row in named([PackageRow("a", "installed", "1", None, None, None)], ["a", "zz", "a"])]
    [('a', 'installed'), ('zz', 'unknown')]
    """
    by_name = {row.name.casefold(): row for row in rows}
    chosen: dict[str, PackageRow] = {}
    for name in names:
        chosen.setdefault(name.casefold(), by_name.get(name.casefold()) or PackageRow(name, "unknown", None, None, None, None))
    return list(chosen.values())


async def update_all(
    env: UiEnvironment, rows: Sequence[PackageRow], *, session: BatchSession, sink: Sink, interaction: Interaction, mode: str = "switch",
    refresh_recipe: bool = False,
) -> BatchOutcome:
    """Confirm once and run the update of *rows*, ending with a cleanup when ``[cleanup] auto`` is on and something was switched.

    Parameters
    ----------
    env : UiEnvironment
        The run's environment: client, scope and settings.
    rows : Sequence of PackageRow
        The packages to act on.
    session : BatchSession
        The batch session that runs the calls and reports to its sink.
    sink : Sink
        Where the batch writes its log lines.
    interaction : Interaction
        How the batch is confirmed and missing checksums are asked about.
    mode : str
        ``switch``, ``download-only`` or ``check-only`` (see ``gupkg_ui.flows.run_update``).
    refresh_recipe : bool
        Replace each package's own update recipe with its registry's (``--refresh-recipe``).

    Returns
    -------
    BatchOutcome
        The exit code and the per-package results.
    """
    return await run_update(env, rows, session=session, sink=sink, interaction=interaction, mode=mode, refresh_recipe=refresh_recipe)


async def repair_all(env: UiEnvironment, rows: Sequence[PackageRow], *, session: BatchSession) -> BatchOutcome:
    """Install *rows* again (the browser's "install or repair"): every shortcut, shim and PATH entry is written again, a missing App rebuilt.

    The caller confirmed the batch, so the call passes ``--yes``.

    Parameters
    ----------
    env : UiEnvironment
        The run's environment: client, scope and settings.
    rows : Sequence of PackageRow
        The packages to act on.
    session : BatchSession
        The batch session that runs the calls and reports to its sink.

    Returns
    -------
    BatchOutcome
        The exit code and the per-package results.
    """
    return await run_operation(env, "install", rows, session=session, options=["--yes"])


async def verify_all(env: UiEnvironment, rows: Sequence[PackageRow], *, session: BatchSession, fix: bool = False) -> BatchOutcome:
    """Verify *rows* (``fix`` also repairs what is wrong, which the caller confirmed: it passes ``--yes``).

    Parameters
    ----------
    env : UiEnvironment
        The run's environment: client, scope and settings.
    rows : Sequence of PackageRow
        The packages to act on.
    session : BatchSession
        The batch session that runs the calls and reports to its sink.
    fix : bool
        Also repair what the verification finds.

    Returns
    -------
    BatchOutcome
        The exit code and the per-package results.
    """
    options = ["--fix", "--yes"] if fix else []
    return await run_operation(env, "verify", rows, session=session, options=options)
