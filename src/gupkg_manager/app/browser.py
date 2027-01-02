"""The browser: a table of every package with filter, selection and the operations on keys.

The browser lists every package of the run's root (name, version, status, where its recipe comes from). Up and Down move, Enter opens the package view, ``/`` filters by text,
and the operations are keys: update (``u``: look at the vendor, download and switch; every listed installed package with ``U``), look for updates
without changing anything (``c``, every listed installed package with ``C``), verify (``v``), install or repair (``i``), uninstall (``x``), logs (``l``), toggle the packages of the sources that are not installed (``a``; one this mode cannot install is marked ``system only`` or ``user only``), pull the sources (``s``), reload (``r``). Opening a package, running an operation
and coming back never restarts the program: the browser stays below, so its filter and selection are kept, and it reloads the inventory after a run.

Usage and API
-------------
``BrowserScreen`` is the first screen of ``ManagerApp``; it loads the inventory in-process (the core behind ``gupkg list --json``) through ``load_inventory``.

Implementation Approach
-----------------------
Cells are ``Text`` objects (a ``DataTable`` would otherwise parse a string as markup). Rows are keyed by the qualified target, so the selection can be restored
after a reload, and the filter is applied to the rows already loaded.
"""

from __future__ import annotations

from pathlib import Path

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.widgets import DataTable, Input

from gupkg_ui.plans import PackageRow
from gupkg_ui.render import literal
from gupkg_ui.screens.actions import PackageActions
from gupkg_ui.screens.frame import FrameScreen
from gupkg_ui.screens.logview import LogScreen
from gupkg_ui.screens.package import PackageScreen

from ..batch import UPDATABLE, left_out, load_inventory


class BrowserScreen(PackageActions, FrameScreen):
    """The table of every package.

    Methods
    -------
    key_hints
        The key hints of the top line.
    status_text
        The status line, with the restriction of the selected package.
    reload
        Load the inventory again.
    selected_target
        The target under the cursor.
    selected_row
        The package under the cursor.
    """

    DEFAULT_CSS = """
    BrowserScreen #filter { height: 1; padding: 0 1; display: none; }
    BrowserScreen #filter.on { display: block; }
    BrowserScreen DataTable { height: 1fr; }
    """
    BINDINGS = [
        Binding("slash", "filter", "Filter"), Binding("escape", "escape", "Back"), Binding("q", "quit", "Quit"), Binding("question_mark", "help", "Help"),
        Binding("u", "update", "Update"), Binding("U", "update_all", "Update all"), Binding("c", "look", "Look for updates"),
        Binding("C", "look_all", "Look for updates of all"), Binding("v", "verify", "Verify"),
        Binding("i", "install", "Install"), Binding("x", "uninstall", "Uninstall"), Binding("l", "logs", "Logs"),
        Binding("a", "available", "Available"), Binding("s", "sync_registry", "Pull the sources"), Binding("r", "reload", "Reload"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[PackageRow] = []
        self.filter_text = ""
        self.available = False
        self.error: str | None = None
        self.loaded = False
        self.hinted = False

    # -- frame ---------------------------------------------------------------------

    def key_hints(self) -> str:
        """Return the keys of the browser.

        Returns
        -------
        str
            The hint line; it points at the pull when a remote source was never pulled.
        """
        shown = "a hide" if self.available else "a avail"
        if getattr(self.app, "registry_unsynced", False):
            return f"s PULL THE SOURCES  {shown}  u update  c look only  ? help  q quit"
        return f"Enter open  u update  U all  c look only  v verify  {shown}  ? help  q quit"

    def status_text(self) -> str:
        """Return the program's scope, counts and registry state; on a package this mode cannot install, its restriction and the reason follow the scope.

        Returns
        -------
        str
            The status line text.
        """
        row = self.selected_row() if self.loaded else None
        own = f"{literal(row.name, limit=60)} is {literal(row.restriction, limit=20)}: {literal(row.restriction_reason or '', limit=300)}" if row is not None and row.restriction else ""
        return str(getattr(self.app, "status_line", lambda own="": own)(own))

    def compose_body(self) -> ComposeResult:
        """Yield the filter line (hidden until ``/``) and the table."""
        yield Input(placeholder="filter by name or status (Enter keeps it, Esc clears it)", id="filter", compact=True)
        table = DataTable(cursor_type="row", zebra_stripes=False)
        table.add_columns("Name", "Version", "Status", "Recipe from")
        yield table

    def on_mount(self) -> None:
        """Focus the table and load the inventory."""
        self.query_one(DataTable).focus()
        self.reload()

    # -- the inventory -------------------------------------------------------------

    def reload(self) -> None:
        """Load the inventory again in a worker; the selection and filter are kept."""
        self.run_worker(self._load(), name="inventory", exclusive=True, exit_on_error=False)

    async def _load(self) -> None:
        """Load the inventory and the registry state in-process, then show the rows; a read that fails shows ``ERROR:`` in the status line and its full text in a notification."""
        # Load the inventory; any failure is shown, never dropped.
        try:
            self.rows = await load_inventory(self.app.env, available=self.available)
            self.error = None
        except Exception as error:  # noqa: BLE001 - every failure of the read is shown, never dropped
            self.error = self.app.report_problem("package list unreadable", error)
        # Refresh the registry state and the table, and point a new user at the pull once.
        self.loaded = True
        await self.app.read_registry()
        self.app.set_inventory(self.rows, self.error)
        self._fill()
        if self.app.registry_unsynced and not self.hinted:
            self.hinted = True
            self.notify(
                "A remote source was not pulled yet. Press s to pull it, then a to list its packages and i to install one.",
                title="Sources", timeout=15, markup=False,
            )

    def _visible(self) -> list[PackageRow]:
        """Return the rows that match the filter text (name, status or registry entry, any case)."""
        needle = self.filter_text.casefold()
        return [
            row for row in self.rows
            if not needle or needle in " ".join((row.name, row.status, row.status_word, row.restriction or "", row.following or "")).casefold()
        ]

    def _fill(self) -> None:
        """Rebuild the table from the visible rows and put the cursor back on the row that was selected."""
        # Compute every cell first so the column widths can be set from them.
        table = self.query_one(DataTable)
        keep = self.selected_target()
        cells = []
        for row in self._visible():
            newer = f" → {row.newest_known}" if row.status == "outdated" and row.newest_known else ""
            cells.append((row.target, (
                literal(row.name, limit=60), literal(row.version_word, limit=30),
                literal(row.status_word + newer + (f" ({row.restriction})" if row.restriction else ""), limit=60), literal(row.following or "-", limit=60),
            )))

        # The column widths are set here from the cells: Textual measures them on an idle event, which a fast in-process read can outrun (the table then stays at header width).
        table.clear(columns=True)
        for index, label in enumerate(("Name", "Version", "Status", "Recipe from")):
            table.add_column(label, width=max([len(label), *(len(texts[index]) for _, texts in cells)]))
        for target, texts in cells:
            table.add_row(*(Text(text) for text in texts), key=target)
        # Restore the selection when its row is still visible.
        if keep is not None and keep in [target for target, _ in cells]:
            table.move_cursor(row=table.get_row_index(keep))
        self.refresh_frame()

    def selected_target(self) -> str | None:
        """Return the target of the row under the cursor, or ``None`` when the table is empty.

        Returns
        -------
        str or None
            The qualified target of the selected row.
        """
        table = self.query_one(DataTable)
        if table.row_count == 0:
            return None
        return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value

    def selected_row(self) -> PackageRow | None:
        """Return the package under the cursor.

        Returns
        -------
        PackageRow or None
            The selected package, or ``None`` when the table is empty.
        """
        target = self.selected_target()
        return next((row for row in self.rows if row.target == target), None)

    # -- keys ----------------------------------------------------------------------

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """Moving the cursor refreshes the status line (it names the restriction of a package this mode cannot install).

        Parameters
        ----------
        event : DataTable.RowHighlighted
            The Textual event (unused).
        """
        self.refresh_frame()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        """Enter opens the package view of the selected package (the browser stays below).

        Parameters
        ----------
        event : DataTable.RowSelected
            The Textual event (unused; the selection is read from the table).
        """
        row = self.selected_row()
        if row is not None:
            self.app.push_screen(PackageScreen(row.target, row), lambda _result: self.reload())

    def action_filter(self) -> None:
        """Show the filter line and focus it."""
        box = self.query_one(Input)
        box.add_class("on")
        box.focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        """Filter as the person types.

        Parameters
        ----------
        event : Input.Changed
            The Textual event carrying the new filter text.
        """
        self.filter_text = event.value
        self._fill()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Enter keeps the filter and returns to the table.

        Parameters
        ----------
        event : Input.Submitted
            The Textual event (unused).
        """
        self.query_one(DataTable).focus()

    def action_escape(self) -> None:
        """Escape clears an active filter; with none it leaves the program."""
        box = self.query_one(Input)
        if self.filter_text or box.has_class("on"):
            box.value = ""
            self.filter_text = ""
            box.remove_class("on")
            self.query_one(DataTable).focus()
            self._fill()
        else:
            self.app.exit(0)

    def _one(self) -> list[PackageRow] | None:
        """Return the selected package as a list, or ``None`` when nothing is selected."""
        row = self.selected_row()
        return [row] if row is not None else None

    def action_look(self) -> None:
        """Look for a new version of the selected package; nothing is downloaded or changed."""
        if (rows := self._one()) is not None:
            self.start_look(rows)

    def action_look_all(self) -> None:
        """Look for new versions of every listed installed package; nothing is downloaded or changed."""
        rows = self._installed()
        self._say_left_out()
        if rows:
            self.start_look(rows)
        else:
            self.notify("No installed package is listed.", markup=False)

    def action_update(self) -> None:
        """Update the selected package."""
        if (rows := self._one()) is not None:
            self.start_update(rows)

    def action_update_all(self) -> None:
        """Update every listed installed package: each one's vendor is asked, and one confirmation covers them all."""
        rows = self._installed()
        self._say_left_out()
        if rows:
            self.start_update(rows)
        else:
            self.notify("No installed package that is not broken is listed.", markup=False)

    def _say_left_out(self) -> None:
        """Name the listed packages that U and C pass over although they may be installed."""
        for line in left_out(self._visible()):
            self.notify(line, severity="warning", markup=False)

    def _installed(self) -> list[PackageRow]:
        """Return the listed packages an update or a look acts on: installed and not broken (a broken one needs repair first)."""
        return [row for row in self._visible() if row.status in UPDATABLE]

    def action_install(self) -> None:
        """Install or repair the selected package."""
        if (rows := self._one()) is not None:
            self.start_repair(rows)

    def action_uninstall(self) -> None:
        """Uninstall the selected package."""
        if (rows := self._one()) is not None:
            self.start_uninstall(rows)

    def action_verify(self) -> None:
        """Verify the selected package (``gupkg verify``); it changes nothing."""
        if (rows := self._one()) is not None:
            self.start_verify(rows)

    def action_logs(self) -> None:
        """Show the log of the selected package."""
        row = self.selected_row()
        if row is not None:
            self.run_worker(self._show_log(row), name="logs", exit_on_error=False)

    async def _show_log(self, row: PackageRow) -> None:
        """Find the package's log through the in-process ``info`` query and show it."""
        # Ask for the package's info; a failure is reported, not dropped.
        try:
            info = await self.app.env.source.info(row.target)
        except Exception as error:  # noqa: BLE001 - every failure of the read is shown
            self.app.report_problem(f"package {literal(row.name, limit=60)} unreadable", error)
            return
        self.app.push_screen(LogScreen(info.log, Path(row.path) if row.path else None, row.name))

    def action_sync_registry(self) -> None:
        """Pull the sources, so that ``a`` has packages to show."""
        self.start_registry_sync()

    def action_available(self) -> None:
        """Show or hide the packages of the sources that are not installed."""
        self.available = not self.available
        if self.available and self.app.registry_unsynced:
            self.notify("A remote source was not pulled yet, so its packages are not listed. Press s to pull it.", severity="warning", markup=False)
        self.reload()

    def action_reload(self) -> None:
        """Load the inventory again."""
        self.reload()

    def action_help(self) -> None:
        """Show the keys of the program."""
        self.app.action_help()

    def action_quit(self) -> None:
        """Leave the program."""
        self.app.exit(0)
