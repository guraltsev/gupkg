"""Say what a run did, in the words a person reads: the outcome of each package and the closing summary of a run.

One table maps a result (``ok``, ``status`` and the error code) to a group and its words. Every human rendering uses it: the
one-line outcome of a package, the closing summary of the CLI and of the UI programs, and the status line of the run view, so
the same result is never called two different things.

The closing summary gathers what needs attention, so it cannot scroll away in a long run. It lists, each group only when it
has members: the failures with their reason and log, the packages that need repair, the packages that were not done and why,
the packages that changed (``previous → version``), the versions downloaded but not switched, the unchanged packages by name
under their status word, and the warnings (one line per package with its first warning, then those of the run itself).

Usage and API
-------------
``outcome(entry)`` returns the ``Outcome`` of one result entry. ``summary_lines(entries, run_warnings)`` returns the summary.
``count_words(entries)`` returns the counts in words for a status line (``2 updated, 1 up to date``). Entries are the
per-target entries of a result document, or the ``result`` of a ``package_end`` event; both name the package (``package`` or
``name``), ``ok``, ``status``, ``version``, ``previous``, ``error``, ``warnings``, ``note`` and ``log``. Every field may be
missing or of the wrong type (an events file is untrusted): the functions never raise on it.

Implementation Approach
-----------------------
Pure functions of the entries; the text is cleaned of control characters, and the arrow is a parameter so that ASCII output
can use ``->``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .events import clean_line

# The groups of the closing summary, in the order they are shown: what needs attention first.
FAILED, REPAIR, NOT_DONE, CHANGED, DOWNLOADED, UNCHANGED = "failed", "repair", "not-done", "changed", "downloaded", "unchanged"
# The heading of each group in the closing summary.
GROUP_TITLES = {
    FAILED: "Failed", REPAIR: "Needs repair", NOT_DONE: "Not done", CHANGED: "Changed", DOWNLOADED: "Downloaded, not switched",
}
# The statuses of a success that changed the machine; the word is the status itself.
CHANGING = frozenset({"updated", "installed", "switched", "repaired", "uninstalled", "cleaned", "linked", "unlinked", "copied", "moved", "purged", "packed", "persisted"})
# The words of the other statuses, where the status itself is not plain English.
WORDS = {
    "up-to-date": "up to date", "update-available": "update available", "not-installed": "not installed",
    "unhealthy": "needs repair", "prepared": "downloaded, not switched", "cancelled": "not confirmed", "locked": "left alone (in use)",
    "active-unknown": "left alone: not known which version is in use, see `gupkg cleanup NAME`",
}
# The longest text taken from an entry field.
LIMIT = 300


@dataclass(frozen=True)
class Outcome:
    """How one result reads: its group, its words and the mark that goes with them.

    Attributes
    ----------
    group : str
        One of the group constants (``failed``, ``changed``, ``unchanged`` ...).
    words : str
        What happened, in words (``updated``, ``up to date``, ``refused (no download checksum)``).
    mark : str
        ``ok``, ``fail`` or ``skip``: the mark a renderer draws before the words.
    """

    group: str
    words: str
    mark: str


def outcome(entry: Mapping[str, Any]) -> Outcome:
    """Return how the result *entry* reads.

    Parameters
    ----------
    entry : mapping
        A result entry (``ok``, ``status`` and ``error`` are read).

    Returns
    -------
    Outcome
        The group, words and mark.

    Examples
    --------
    >>> outcome({"ok": True, "status": "up-to-date"})
    Outcome(group='unchanged', words='up to date', mark='ok')
    >>> outcome({"ok": False, "status": "skipped", "error": {"code": "checksum-missing"}}).words
    'refused (no download checksum)'
    >>> outcome({"ok": False, "status": "failed"}).group
    'failed'
    """
    status = entry.get("status") if isinstance(entry.get("status"), str) else ""
    error = entry.get("error") if isinstance(entry.get("error"), Mapping) else {}
    ok = entry.get("ok", True) is not False

    # What was not done says why: a download nothing vouched for, a stop request, a question nobody confirmed, a lock.
    if status == "skipped":
        if error.get("code") == "checksum-missing":
            return Outcome(NOT_DONE, "refused (no download checksum)", "skip")
        if error.get("code") == "installer-not-allowed":
            return Outcome(NOT_DONE, "not downloaded (vendor installers are not allowed)", "skip")
        return Outcome(NOT_DONE, "skipped (stopped)", "skip")
    if status == "refused":
        return Outcome(NOT_DONE, "refused (no download checksum)", "skip")
    if status in ("cancelled", "locked"):
        return Outcome(NOT_DONE, WORDS[status], "skip")

    # A verification that found problems needs repair; any other failure is a failure.
    if status == "unhealthy":
        return Outcome(REPAIR, WORDS[status], "fail")
    if not ok:
        return Outcome(FAILED, "failed", "fail")

    # A success either changed the machine, prepared a version, or left the package as it was.
    if status in CHANGING:
        return Outcome(CHANGED, status, "ok")
    if status == "prepared":
        return Outcome(DOWNLOADED, WORDS[status], "ok")
    return Outcome(UNCHANGED, WORDS.get(status, status.replace("-", " ") or "done"), "ok")


def version_text(entry: Mapping[str, Any], *, arrow: str = "→") -> str:
    """Return the version of *entry*, as ``previous → version`` when it changed.

    Parameters
    ----------
    entry : mapping
        A result entry (``version`` and ``previous`` are read).
    arrow : str, default="→"
        The arrow; ASCII output passes ``->``.

    Returns
    -------
    str
        The version text, or an empty string when the entry names none.

    Examples
    --------
    >>> version_text({"version": "2.0", "previous": "1.0"})
    '1.0 → 2.0'
    >>> version_text({"version": "2.0", "previous": "2.0"}), version_text({})
    ('2.0', '')
    """
    version, previous = _text(entry.get("version"), 60), _text(entry.get("previous"), 60)
    if version and previous and previous != version:
        return f"{previous} {arrow} {version}"
    return version or previous


def reason(entry: Mapping[str, Any]) -> str:
    """Return the short reason of *entry*: its note, otherwise the first line of its error message.

    Parameters
    ----------
    entry : mapping
        A result entry.

    Returns
    -------
    str
        One line, or an empty string.
    """
    note = _text(entry.get("note"), LIMIT)
    if note:
        return note
    error = entry.get("error") if isinstance(entry.get("error"), Mapping) else {}
    message = error.get("message") if isinstance(error.get("message"), str) else ""
    return _text(message.strip().splitlines()[0] if message.strip() else "", LIMIT).rstrip(":")


def summary_lines(entries: Sequence[Mapping[str, Any]], run_warnings: Sequence[str] = (), *, arrow: str = "→", width: int = 100) -> list[str]:
    """Return the closing summary of a run: what needs attention first, then what changed, then what stayed.

    Parameters
    ----------
    entries : sequence of mapping
        The per-target result entries.
    run_warnings : sequence of str
        Warnings of the run itself (not of a package), repeated at the end.
    arrow : str, default="→"
        The arrow of a version change.
    width : int, default=100
        The width at which the names of unchanged packages wrap.

    Returns
    -------
    list of str
        The summary lines, without indentation of their own; ``nothing to do`` when there is nothing.

    Examples
    --------
    >>> summary_lines([
    ...     {"package": "a", "ok": True, "status": "updated", "version": "2", "previous": "1"},
    ...     {"package": "b", "ok": True, "status": "up-to-date", "version": "5"},
    ...     {"package": "c", "ok": False, "status": "failed", "error": {"message": "boom\\nmore"}, "log": "c.log"},
    ... ])
    ['Failed (1):', '  c  boom', '     log: c.log', 'Changed (1):', '  a  updated 1 → 2', 'Up to date (1): b']
    >>> summary_lines([])
    ['nothing to do']
    """
    # Sort the entries into their groups, keeping the order of the run within each group.
    groups: dict[str, list[tuple[str, Mapping[str, Any], Outcome]]] = {}
    for entry in entries:
        name = _text(entry.get("package") or entry.get("name") or "?", 80)
        result = outcome(entry)
        groups.setdefault(result.group, []).append((name, entry, result))
    pad = max((len(name) for members in groups.values() for name, _, _ in members), default=0)
    lines: list[str] = []

    # Failures, packages that need repair and packages that were not done: one line each with the reason (and a failure's log).
    for group in (FAILED, REPAIR, NOT_DONE):
        members = groups.get(group, [])
        if members:
            lines.append(f"{GROUP_TITLES[group]} ({len(members)}):")
        for name, entry, result in members:
            why = reason(entry)
            words = why if group == FAILED else f"{result.words}: {why}" if why else result.words
            lines.append(f"  {name:<{pad}}  {words}".rstrip())
            log = _text(entry.get("log"), LIMIT)
            if group == FAILED and log:
                lines.append(f"  {'':<{pad}}  log: {log}")

    # Packages that changed, and versions downloaded but not switched: one line each with the version change.
    for group in (CHANGED, DOWNLOADED):
        members = groups.get(group, [])
        if members:
            lines.append(f"{GROUP_TITLES[group]} ({len(members)}):")
        for name, entry, result in members:
            words = [result.words] if group == CHANGED else []
            lines.append(f"  {name:<{pad}}  " + " ".join([*words, version_text(entry, arrow=arrow)]).strip())

    # Unchanged packages: names only, under their status word, wrapped.
    by_word: dict[str, list[str]] = {}
    for name, _, result in groups.get(UNCHANGED, []):
        by_word.setdefault(result.words, []).append(name)
    for word, names in by_word.items():
        lines.extend(_wrapped(f"{word[:1].upper()}{word[1:]} ({len(names)}): ", names, width))

    # Warnings: the first of each package (with a count of the rest), then the run's own.
    warned = [(name, entry) for members in groups.values() for name, entry, _ in members if _warnings(entry)]
    if warned or run_warnings:
        lines.append(f"Warnings ({len(warned) + len(run_warnings)}):")
    for name, entry in warned:
        found = _warnings(entry)
        more = f" (and {len(found) - 1} more)" if len(found) > 1 else ""
        lines.append(f"  {name:<{pad}}  {found[0]}{more}")
    lines.extend(f"  {_text(item, LIMIT)}" for item in run_warnings)
    return lines or ["nothing to do"]


def packages_text(count: int) -> str:
    """Return a number of packages in words.

    Parameters
    ----------
    count : int
        The number.

    Returns
    -------
    str
        The words.

    Examples
    --------
    >>> packages_text(1), packages_text(2)
    ('1 package', '2 packages')
    """
    return f"{count} package{'' if count == 1 else 's'}"


def last_check_text(check: Mapping[str, Any]) -> str:
    """Return what the last look for updates of a package found, as ``gupkg info`` and the package view show it.

    Parameters
    ----------
    check : mapping
        The ``last_check`` of an info document.

    Returns
    -------
    str
        When it was, the version that was found and the outcome.

    Examples
    --------
    >>> last_check_text({"checked": "2026-01-02T03:04:05Z", "found": "2.0", "outcome": "newer"})
    '2026-01-02T03:04:05Z, found 2.0 (newer)'
    """
    return f"{check.get('checked', '?')}, found {check.get('found', '?')} ({check.get('outcome', '?')})"


def count_words(entries: Sequence[Mapping[str, Any]]) -> str:
    """Return what a batch did, counted in words (``2 updated, 1 up to date, 1 unverified``), for a status line.

    An install or update whose download nothing vouched for is also counted as ``unverified``, so it is never mistaken for a
    verified one.

    Parameters
    ----------
    entries : sequence of mapping
        The per-target result entries.

    Returns
    -------
    str
        The counts in the order of the summary's groups; ``nothing to do`` for no entries.

    Examples
    --------
    >>> count_words([{"ok": True, "status": "updated"}, {"ok": True, "status": "up-to-date"}, {"ok": False, "status": "failed"}])
    '1 failed, 1 updated, 1 up to date'
    >>> count_words([])
    'nothing to do'
    """
    order = (FAILED, REPAIR, NOT_DONE, CHANGED, DOWNLOADED, UNCHANGED)
    counts: dict[tuple[int, str], int] = {}
    for entry in entries:
        result = outcome(entry)
        key = (order.index(result.group), result.words)
        counts[key] = counts.get(key, 0) + 1
        # A download that went through without a checksum is counted once more.
        if any("without a download checksum" in str(text) for text in _warnings(entry)):
            counts[(len(order), "unverified")] = counts.get((len(order), "unverified"), 0) + 1
    return ", ".join(f"{counts[key]} {key[1]}" for key in sorted(counts, key=lambda key: key[0])) or "nothing to do"


def hang_of(line: str) -> int:
    """Return the column where a summary line continues when it wraps: under the text after a package's name column.

    Parameters
    ----------
    line : str
        One summary line, as drawn (with its indent).

    Returns
    -------
    int
        The column of the text after a run of two or more spaces that follows the first word, or two columns past the
        indent when the line has no such column.

    Examples
    --------
    >>> hang_of("      ffmpeg           updated 1 → 2")
    23
    >>> hang_of("    Up to date (2): a, b")
    6
    """
    indent = len(line) - len(line.lstrip(" "))
    match = _COLUMN.match(line)
    return match.end() if match and match.end() < len(line) else indent + 2


# --- supporting helpers ---

# The first word of a summary line followed by the spaces that pad it to the name column.
_COLUMN = re.compile(r" *\S+ {2,}")


def _text(value: Any, limit: int) -> str:
    """Return *value* as one cleaned line of at most *limit* characters, cut after a word; anything that is not text is empty."""
    if not isinstance(value, str):
        return ""
    text = clean_line(value).replace("\n", " ").strip()
    return text if len(text) <= limit else (text[: limit - 1].rpartition(" ")[0] or text[: limit - 2]) + " …"


def _warnings(entry: Mapping[str, Any]) -> list[str]:
    """Return the warnings of *entry* as cleaned lines."""
    items = entry.get("warnings")
    return [text for text in (_text(item, LIMIT) for item in items) if text] if isinstance(items, (list, tuple)) else []


def _wrapped(head: str, names: Sequence[str], width: int) -> list[str]:
    """Return *head* followed by *names*, separated by commas and wrapped at *width* under the first name."""
    lines, line = [], head
    for index, name in enumerate(names):
        piece = name + ("," if index < len(names) - 1 else "")
        if line != head and len(line) + 1 + len(piece) > width:
            lines.append(line)
            line = "  " + piece
        else:
            line = line + piece if line == head else f"{line} {piece}"
    lines.append(line)
    return lines
