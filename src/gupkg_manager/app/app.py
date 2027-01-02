"""The ``gupkg-manager`` application: the browser over the packages of the run's scope, with the scope, the counts and the registry state in the status line.

One application, many screens (design section 15): the browser is the first screen, the package view and the run view are pushed on top of it and popped
back, and the program never exits and restarts to switch. The status line shows the scope (``system · <root>`` or ``user · <root>``, also the window title), the counts (updates available, packages that need repair), the revision of each remote source and how long ago it was
pulled, and the path of the latest log.

Usage and API
-------------
``ManagerApp(env).run()`` opens the browser; ``last_outcome`` holds the outcome of the latest run for the summary printed after the program closes.

Implementation Approach
-----------------------
The registry state is queried in-process (the core behind ``gupkg registry status --json``); a failed query puts ``ERROR: ...`` in the status line and its full text in
a notification and in ``problems``, so nothing the program cannot load is dropped silently.
"""

from __future__ import annotations

from datetime import datetime, timezone

from gupkg.report.summary import packages_text
from gupkg_ui.app import UiApp
from gupkg_ui.plans import PackageRow
from gupkg_ui.render import literal
from gupkg_ui.startup import UiEnvironment

from .browser import BrowserScreen

# Help text shown by the ``?`` key, one line per entry.
HELP = [
    "Browser",
    "  The status line starts with the scope this program manages: system when it runs in an administrator shell, user otherwise.",
    "  Up/Down move, Enter opens the package, / filters, a shows packages of the sources that are not installed (marked system only or user only when this scope cannot install them), s pulls the remote sources: refreshes gupkg's local copies, the caches (do it first), r reloads.",
    "  u updates the selected package: asks its vendor for a newer version, downloads and verifies it, and switches to it. Old versions stay.",
    "  U updates every listed installed package the same way, after one confirmation. What needs repair is left out, and named.",
    "  c looks for a newer version of the selected package and changes nothing; C looks for every listed installed package that does not need repair.",
    "  v verifies the selected package (files, shortcuts, shims, PATH, unverified downloads) and changes nothing.",
    "  i installs or repairs (writes shortcuts, shims and PATH entries again), x uninstalls (the folder stays), l shows the log.",
    "Package view",
    "  u update, c look for updates (changes nothing), v verify (changes nothing), V verify and repair what is wrong,",
    "  r repair, s switch to another local version (the way back after an update), x uninstall (X also deletes the data), l logs, g reload.",
    "While something runs",
    "  Esc asks whether to cancel after the current package; the package that runs finishes cleanly and the rest is skipped.",
    "Everywhere: ? help, Esc back. q quits; in the log, the version list and this help it only goes back.",
]


def age(stamp: str | None, now: datetime | None = None) -> str:
    """Return how long ago the ISO time *stamp* was (``2h ago``), ``never`` when there is none and ``?`` when it cannot be parsed.

    Parameters
    ----------
    stamp : str or None
        An ISO 8601 time; a missing zone means UTC.
    now : datetime, optional
        The current time; the clock by default.

    Returns
    -------
    str
        ``<n>m ago``, ``<n>h ago`` or ``<n>d ago``, ``never`` or ``?``.

    Examples
    --------
    Basic usage:

    >>> from datetime import datetime, timezone
    >>> now = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    >>> age('2026-01-01T10:00:00+00:00', now)
    '2h ago'
    >>> age('2025-12-30T12:00:00+00:00', now)
    '2d ago'

    Edge cases:

    >>> age(None)
    'never'
    >>> age('garbage', now)
    '?'
    """
    # Parse the stamp as an aware time.
    if not stamp:
        return "never"
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return "?"
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    # Pick the largest unit that keeps the number small.
    seconds = max(0, int(((now or datetime.now(timezone.utc)) - moment).total_seconds()))
    for limit, unit, size in ((3600, "m", 60), (86400, "h", 3600)):
        if seconds < limit:
            return f"{max(seconds // size, 0)}{unit} ago"
    return f"{seconds // 86400}d ago"


class ManagerApp(UiApp):
    """The browser application of ``gupkg-manager``.

    Parameters
    ----------
    env : UiEnvironment
        The client, the settings and the scope of the program.

    Methods
    -------
    help_lines
        The text of the help screen.
    set_inventory
        Remember the loaded inventory for the status line.
    report_problem
        Record and show a failed read.
    read_registry
        Refresh the registry state shown in the status line.
    status_parts
        The pieces of the status line.

    Attributes
    ----------
    rows : list of PackageRow
        The inventory last loaded.
    inventory_error : str or None
        One-line text of the last failed inventory read.
    registry : str
        The registry part of the status line.
    registry_error : str or None
        One-line text of the last failed registry read.
    registry_unsynced : bool
        Whether a configured registry has not been downloaded yet.
    problems : list of str
        Full text of every failed read in this session.
    """

    TITLE = "gupkg-manager"

    def __init__(self, env: UiEnvironment) -> None:
        super().__init__(env)
        self.rows: list[PackageRow] = []
        self.inventory_error: str | None = None
        self.registry: str = ""
        self.registry_error: str | None = None
        self.registry_unsynced = False
        self.problems: list[str] = []

    def on_mount(self) -> None:
        """Open the browser."""
        self.push_screen(BrowserScreen())

    def help_lines(self) -> list[str]:
        """Return the help text.

        Returns
        -------
        list of str
            The lines of the help screen.
        """
        return HELP

    def set_inventory(self, rows: list[PackageRow], error: str | None) -> None:
        """Remember the loaded inventory for the status line.

        Parameters
        ----------
        rows : list of PackageRow
            The packages just loaded.
        error : str or None
            One-line text of a failed load, shown in the status line.
        """
        self.rows, self.inventory_error = rows, error
        self.refresh_status()

    def report_problem(self, what: str, error: BaseException) -> str:
        """Keep the full text of a failed read in ``problems``, show it in a notification and return the one-line form for the status line.

        Parameters
        ----------
        what : str
            What was being read.
        error : BaseException
            The failure.

        Returns
        -------
        str
            A one-line, length-limited text for the status line.
        """
        # Keep the full text, show it once, and hand back the short form.
        full = f"{what}: {type(error).__name__}: {error}"
        self.problems.append(full)
        self.notify(literal(full, limit=2000), title="Read failed", severity="error", timeout=20, markup=False)
        return f"{what}: {literal(str(error), limit=100)}"

    async def read_registry(self) -> None:
        """Refresh the registry revision and age in-process (what ``gupkg registry status`` reports); a failed read is shown in the status line, never left out silently."""
        # Query the registry state; a failure becomes a visible error, not a missing field.
        self.registry_error = None
        try:
            document = await self.env.source.registry()
        except Exception as error:  # noqa: BLE001 - every failure of the read is shown
            self.registry = ""
            self.registry_error = self.report_problem("sources unreadable", error)
            return
        # One status part per remote source, marking any that was never pulled.
        parts = []
        unpulled = []
        # Describe each registry by its short revision and age.
        for item in document.registries:
            name = literal(item.name, limit=30)
            if item.revision:
                parts.append(f"source {name} @ {literal(item.revision[:7], limit=12)} (pulled {age(item.synchronized_at)})")
            else:
                unpulled.append(f"source {name}: NOT PULLED YET, press s")
        # With no source configured, say how to add one.
        if not document.registries:
            parts.append("no remote source (gupkg source add NAME ADDRESS)")
        self.registry = " · ".join([*unpulled, *parts])
        self.registry_unsynced = bool(unpulled)

    def status_parts(self) -> list[str]:
        """Return the counts, the registry state and any inventory error.

        Returns
        -------
        list of str
            The pieces of the status line: errors first, then a source that was never pulled.
        """
        # Count the packages by status.
        outdated = sum(row.status == "outdated" for row in self.rows)
        broken = sum(row.status == "broken" for row in self.rows)
        available = sum(row.status == "available" for row in self.rows)
        parts = [
            packages_text(len(self.rows) - available), f"{outdated} update{'' if outdated == 1 else 's'} available",
            f"{broken} need{'s' if broken == 1 else ''} repair",
        ]
        if available:
            parts.append(f"{available} available from the sources (i installs)")
        # Errors lead the line so they cannot be missed.
        if self.inventory_error:
            parts.insert(0, f"ERROR: {literal(self.inventory_error, limit=120)}")
        if self.registry_error:
            parts.insert(1 if self.inventory_error else 0, f"ERROR: {literal(self.registry_error, limit=140)}")
        # So does a source that was never pulled, which a narrow line would cut off.
        parts.insert(0 if self.registry_unsynced else len(parts), self.registry)
        return parts
