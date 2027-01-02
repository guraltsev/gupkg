"""The operations a person starts from a package list or a package view, as one shared set of actions.

Each action asks the questions it needs in a dialog (uninstall, purge, repair, switching a version), then pushes a run screen whose job is one of the shared
flows of ``gupkg_ui.flows``: every operation is a ``gupkg`` call (decision D44), with ``--yes`` only for the confirmations already given. Looking for
updates changes nothing; an update looks, downloads, verifies and switches in one call (issue 038). When the run screen closes, the screen that started it is
told to reload what it shows.

Usage and API
-------------
Mix ``PackageActions`` into a screen that has ``self.app`` as a ``UiApp`` and implements ``reload()`` (to refresh what the screen shows after a run). Call
``start_look(rows)``, ``start_update(rows)``, ``start_repair(rows)``, ``start_uninstall(rows, purge=...)``, ``start_verify(rows, fix=...)`` and
``start_switch(row, version)`` and ``start_registry_sync()`` (only with the app of the manager, which has ``read_registry()``); each one runs in a worker so the interface stays responsive.

Implementation Approach
-----------------------
The dialogs are awaited in a worker (``push_screen_wait``), and the run itself is a second screen pushed by ``UiApp.start_run``; the screen below stays on
the stack, so its selection, filter and scroll position survive the run.
"""

from __future__ import annotations

from collections.abc import Sequence

from rich.text import Text

from ..flows import purge_facts, run_operation, run_update
from ..interaction import Interaction
from ..plans import PackageRow
from ..render import literal
from ..session import BatchOutcome, BatchSession, Sink, Step
from .modals import ConfirmScreen


class PackageActions:
    """The shared actions of the package list and the package view (needs ``run_worker``, ``app`` and ``reload``).

    Methods
    -------
    reload
        Re-read what the screen shows (called after a run).
    start_look
        Look for new versions of *rows* at their vendors; nothing is downloaded or changed.
    start_update
        Confirm once, then look for, download and switch to the new versions of *rows*.
    start_repair
        Repair *rows* (``gupkg install`` re-applies the integration and rebuilds a missing App).
    start_uninstall
        Uninstall *rows*; with *purge* also delete their folders and data (asked more strongly).
    start_registry_sync
        Pull the sources (``gupkg source pull``): the packages they list can then be found and installed.
    start_verify
        Verify *rows*; with *fix* it also repairs what it finds (asked first).
    start_switch
        Activate another local *version* of *row* (the way back).
    """

    _looking = False

    def reload(self) -> None:  # pragma: no cover - overridden
        """Re-read what the screen shows (called after a run)."""

    # -- running -------------------------------------------------------------------

    def _start(self, title: str, job, *, before=None) -> None:
        """Run *job* in a worker: ask *before* first (it may veto), push the run screen, then reload the screen."""
        async def work() -> None:
            """Ask, run and reload."""
            if before is not None and not await before():
                return
            await self.app.start_run(title, job)
            self.reload()

        self.run_worker(work(), name=f"start {title}", exit_on_error=False)

    async def _confirm(self, question: str, lines: Sequence[Text] = ()) -> bool:
        """Ask a yes-or-no question in a dialog."""
        return bool(await self.app.push_screen_wait(ConfirmScreen(question, lines)))

    # -- the operations ------------------------------------------------------------

    def start_look(self, rows: Sequence[PackageRow]) -> None:
        """Look for new versions of *rows* at their vendors; nothing is downloaded or changed (``gupkg update --check-only``).

        Parameters
        ----------
        rows : sequence of PackageRow
            The packages to look at.
        """
        env = self.app.env

        async def _job(session: BatchSession, sink: Sink, interaction: Interaction) -> BatchOutcome:
            """Run ``update --check-only`` for the rows."""
            return await run_update(env, rows, session=session, sink=sink, interaction=interaction, mode="check-only")

        self._start(f"Look for updates: {_names(rows)}", _job)

    def start_update(self, rows: Sequence[PackageRow]) -> None:
        """Confirm once, then look for, download and switch to the new versions of *rows* (``gupkg update``).

        Parameters
        ----------
        rows : sequence of PackageRow
            The packages to update.
        """
        env = self.app.env

        async def _job(session: BatchSession, sink: Sink, interaction: Interaction) -> BatchOutcome:
            """Run the update; it asks once, saying what happens and how to go back."""
            return await run_update(env, rows, session=session, sink=sink, interaction=interaction)

        self._start(f"Update: {_names(rows)}", _job)

    def start_repair(self, rows: Sequence[PackageRow]) -> None:
        """Repair *rows* (``gupkg install`` re-applies the integration and rebuilds a missing App).

        Parameters
        ----------
        rows : sequence of PackageRow
            The packages to repair; the person is asked once, naming them.
        """
        env = self.app.env

        async def _job(session: BatchSession, sink: Sink, interaction: Interaction) -> BatchOutcome:
            """Run ``install`` for the rows."""
            return await run_operation(env, "install", rows, session=session, options=["--yes"])

        async def _before() -> bool:
            """Ask once, naming the packages."""
            return await self._confirm(f"Install or repair {_names(rows)}?" if any(row.version for row in rows) else f"Install {_names(rows)}?", [
                Text(_install_text(row)) for row in rows
            ])

        self._start(f"Install: {_names(rows)}", _job, before=_before)

    def start_uninstall(self, rows: Sequence[PackageRow], *, purge: bool = False) -> None:
        """Uninstall *rows*; with *purge* also delete their folders and data (asked more strongly).

        Parameters
        ----------
        rows : sequence of PackageRow
            The packages to uninstall.
        purge : bool, default=False
            Whether to also delete the package folders, versions and data.
        """
        env = self.app.env

        async def _job(session: BatchSession, sink: Sink, interaction: Interaction) -> BatchOutcome:
            """Run ``uninstall`` for the rows."""
            # ``--yes`` carries the confirmation already given in the dialog.
            return await run_operation(env, "uninstall", rows, session=session, options=["--yes", *(["--purge"] if purge else [])])

        async def _before() -> bool:
            """Ask once, saying what stays and what is deleted."""
            # A purge is irreversible, so it gets its own, stronger question.
            if purge:
                # The look at the sources takes a moment, in which the key must not seem dead or ask twice.
                if self._looking:
                    return False
                self._looking = True
                self.app.notify(f"Looking for other copies of {_names(rows)}...", markup=False)
                try:
                    facts = await purge_facts(env, rows)
                finally:
                    self._looking = False
                return await self._confirm(f"Delete {_names(rows)} and ALL its data?", [
                    Text("The package folder, every version, the App and the data folder are deleted. This cannot be undone."),
                    *facts,
                ])
            return await self._confirm(f"Uninstall {_names(rows)}?", [
                Text("Shortcuts, shims and PATH entries are removed. The package folder and its versions stay, so it can be installed again."),
            ])

        self._start(f"{'Purge' if purge else 'Uninstall'}: {_names(rows)}", _job, before=_before)

    def start_registry_sync(self) -> None:
        """Pull the sources (``gupkg source pull``): the packages they list can then be found and installed."""
        env = self.app.env

        async def _job(session: BatchSession, sink: Sink, interaction: Interaction) -> BatchOutcome:
            """Run ``source pull`` for the default root; it names no package."""
            logs = env.settings.root / ".gupkg" / "logs"
            outcome = await session.run([Step("source pull", ("source", "pull"), (), logs)])
            # The status line says when each source was pulled, also while the log is still open.
            await self.app.read_registry()
            return outcome

        self._start("Pull the sources", _job)

    def start_verify(self, rows: Sequence[PackageRow], *, fix: bool = False) -> None:
        """Verify *rows* (``gupkg verify``); with *fix* it also repairs what it finds (asked first).

        Parameters
        ----------
        rows : sequence of PackageRow
            The packages to verify.
        fix : bool, default=False
            Whether to also repair what the verification finds.
        """
        env = self.app.env

        async def _job(session: BatchSession, sink: Sink, interaction: Interaction) -> BatchOutcome:
            """Run ``verify`` for the rows."""
            return await run_operation(env, "verify", rows, session=session, options=["--fix", "--yes"] if fix else [])

        async def _before() -> bool:
            """Ask once before anything is changed."""
            return await self._confirm(f"Verify {_names(rows)} and repair what is wrong?", [
                Text("Missing shortcuts, shims and PATH entries are written again and a missing App is rebuilt. Versions are not changed."),
            ])

        self._start(f"Verify{' and repair' if fix else ''}: {_names(rows)}", _job, before=_before if fix else None)

    def start_switch(self, row: PackageRow, version: str) -> None:
        """Activate another local *version* of *row* (the way back).

        Parameters
        ----------
        row : PackageRow
            The package to switch.
        version : str
            The local version to activate.
        """
        env = self.app.env

        async def _job(session: BatchSession, sink: Sink, interaction: Interaction) -> BatchOutcome:
            """Run ``switch`` for the row."""
            return await run_operation(env, "switch", [row], session=session, options=["--yes"], trailing=[version])

        async def _before() -> bool:
            """Ask once, naming the version."""
            return await self._confirm(f"Switch {_names([row])} to {literal(version, limit=60)}?", [
                Text(f"Version {literal(version, limit=60)} becomes the active one; shortcuts, shims and PATH entries follow it."),
                Text(f"The current version {literal(row.version or '-', limit=60)} stays on disk: s switches back to it."),
            ])

        self._start(f"Switch: {_names([row])} to {literal(version, limit=60)}", _job, before=_before)


# --- supporting helpers ---


def _install_text(row: PackageRow) -> str:
    """Return what an install of *row* does, and how to undo it."""
    name = literal(row.name, limit=60)
    if row.version:
        return (f"{name}: the active version, {literal(row.version, limit=40)}, is installed again and its shortcuts, shims and PATH entries are written again. "
                "Versions are not changed, so nothing needs undoing; x uninstalls.")
    # ``newest_known`` may be a version of a source, but an install takes one in the package folder first.
    what = "the newest version in its folder" if row.path else f"version {literal(row.newest_known, limit=40)}" if row.newest_known else "the newest version"
    if row.version_word == "unknown":
        return (f"{name}: it is not known which version was active. An install takes {what}, writes its shortcuts, shims and PATH entries and makes it the active one; "
                f"`gupkg switch {name} VERSION` goes to another one.")
    return f"{name}: an install takes {what} and writes its shortcuts, shims and PATH entries. x uninstalls it again; the version folder stays."


def _names(rows: Sequence[PackageRow]) -> str:
    """Return the names of *rows* for a title or a question (a long list is shortened)."""
    names = [literal(row.name, limit=60) for row in rows]
    return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")
