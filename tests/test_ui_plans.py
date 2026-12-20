"""Cover the UI's row of the package list: the words a person reads for a status and the target the CLI is given.

The list statuses whose CLI word reads badly are shown in plain words (``outdated`` is ``update available``, ``broken`` is ``needs repair``);
every other status is shown as the CLI says it. A row is handed to the CLI by its package name, unless the person named a folder.
Documented in ``_issues/issue038-direct-updates-and-plain-commands.md`` section 3.6.
"""

from __future__ import annotations

import pytest

from gupkg_ui.plans import PackageRow

pytestmark = pytest.mark.unit


def test_a_row_shows_its_status_in_plain_words_and_is_targeted_by_name() -> None:
    """``outdated`` reads ``update available`` and ``broken`` reads ``needs repair``; a named folder replaces the name as the target."""
    words = [PackageRow("p", status, "1", None, None, None).status_word for status in ("outdated", "broken", "installed", "available")]

    assert words == ["update available", "needs repair", "installed", "available"]
    assert PackageRow("p", "installed", "1", None, None, None).target == "p"
    assert PackageRow("p", "installed", "1", None, None, None, target_text="C:\\opt\\p").target == "C:\\opt\\p"
