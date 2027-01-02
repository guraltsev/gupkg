"""The UI's row of the package list: a ``ListRow`` of ``gupkg.report.documents`` plus the target the UI hands to the CLI.

Reading the list document is the job of ``gupkg.report.documents`` (one reader, strict: a document it cannot understand raises
``DocumentError``); this module only adds what the UI needs on top of it.

Usage and API
-------------
``PackageRow.of(row)`` makes the UI row of a ``ListRow``; ``row.target`` is what the CLI is given for it and ``row.status_word`` what a person reads.

Implementation Approach
-----------------------
Warnings come from packages and the network, so they are passed through ``literal`` before anything shows them.
"""

from __future__ import annotations

from dataclasses import dataclass

from gupkg.report.documents import ListRow

from .render import literal


# The words shown for the list statuses whose CLI word reads badly (issue 038, section 3.6).
STATUS_WORDS = {"outdated": "update available", "broken": "needs repair"}


@dataclass(frozen=True)
class PackageRow(ListRow):
    """One package of the inventory: a ``ListRow`` of ``gupkg.report.documents`` plus the target the UI hands to the CLI.

    Attributes
    ----------
    target_text : str, optional
        A target to use instead of the name, such as a folder the person named.
    target : str
        The target the CLI understands for this row.
    status_word : str
        The status in the words a person uses.
    version_word : str
        The active version in the words of a table.

    Methods
    -------
    of
        Build the UI row of a ``ListRow``.
    """

    target_text: str | None = None

    @classmethod
    def of(cls, row: ListRow) -> PackageRow:
        """Return the UI row of *row*, its warnings cleaned for display (they come from packages and the network).

        Parameters
        ----------
        row : ListRow
            The typed row of the CLI's list document.

        Returns
        -------
        PackageRow
            The same row with every warning passed through ``literal``.
        """
        return cls(
            row.name, row.status, row.version, row.newest_known, row.path, row.following, tuple(literal(text) for text in row.warnings),
            row.restriction, row.restriction_reason, row.problems, row.maybe_installed, row.way_back,
        )

    @property
    def status_word(self) -> str:
        """The status in the words a person uses: ``update available`` for ``outdated``, ``needs repair`` for ``broken``."""
        return "maybe installed" if self.maybe_installed else STATUS_WORDS.get(self.status, self.status)

    @property
    def version_word(self) -> str:
        """The active version; ``unknown`` when it cannot be told, so that nobody takes a package that needs repair for uninstalled."""
        return self.version or ("unknown" if self.status == "broken" or self.maybe_installed else "-")

    @property
    def target(self) -> str:
        """The target the CLI understands: the package name (a run has one root, so a name is never ambiguous) unless the person named a folder."""
        if self.target_text is not None:
            return self.target_text
        return self.name
