"""Run the operations of the UI programs through the CLI: one confirmation in plain words, one call, one report (design section 13.2, issue 038).

Neither UI program changes anything itself. An update says in plain words what will happen to how many packages, what stays and how to undo it, asks
**once**, and runs ``gupkg update <targets> --yes`` (with ``--check-only`` or ``--download-only`` for the variants) in one call of the CLI, which acts in
the run's own scope (``gupkg_ui.steps``). The CLI applies ``checksum.missing`` itself; a package it skipped because nobody could be asked
(``checksum.missing = "ask"``, the CLI always runs with ``--no-input``) is asked about here, once, and run again with ``--skip-checksum=user-approved``
when the answer is yes. The combined result is the end of the log. With ``[cleanup] auto = true`` an update that switched something ends with a
cleanup (decision D43). One package is a batch of one, so ``gupkg-tui`` and ``gupkg-manager`` share these flows.

Usage and API
-------------
``await run_update(env, rows, ..., mode=...)`` and ``await run_operation(env, command, rows, ...)`` run a batch and return the ``BatchOutcome``; the
screens and the console commands call them with their own ``Sink`` and question callbacks (``Interaction``). ``update_lines(rows, mode)`` returns the
confirmation text, and ``await purge_facts(env, rows)`` what a purge would destroy.

Implementation Approach
-----------------------
Every question is a callback (a dialog in the Textual app, a prompt on the console, ``None`` for a schedule), so the same code serves all of them.
The look at the vendor is the slow part of an update, so nothing is planned before the call: the confirmation names the packages and what will
happen to them, and the CLI's result reports what did. A call that fails and a target that gets no answer are failed targets in the report, never
silent successes.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Sequence

from rich.text import Text

from gupkg.model.checksum import SKIP_FLAG, SKIP_REASON_OF, USER_APPROVED

from .client import ClientError, targets_after_options
from .interaction import Interaction, MissingChecksum
from .plans import PackageRow
from .render import Note, literal
from .session import EXIT_INPUT, BatchOutcome, BatchSession, FollowUp, Sink, Step, synthetic_entry
from .startup import UiEnvironment
from .steps import Subject, events_dir_for, make_steps, safe_subjects, subject_of

# The three ways to run an update, and the option each relays to ``gupkg update``.
UPDATE_MODES = {"switch": (), "download-only": ("--download-only",), "check-only": ("--check-only",)}
# The argument that relays a person's approval of one unverified download.
APPROVED = f"{SKIP_FLAG}={SKIP_REASON_OF[USER_APPROVED]}"

# ---------------------------------------------------------------------------
# Update
# ---------------------------------------------------------------------------


async def run_update(
    env: UiEnvironment, rows: Sequence[PackageRow], *, session: BatchSession, sink: Sink, interaction: Interaction, mode: str = "switch",
    auto_cleanup: bool | None = None, refresh_recipe: bool = False,
) -> BatchOutcome:
    """Confirm an update of *rows* once, in plain words, and run it in one call.

    Parameters
    ----------
    env : UiEnvironment
        The client, the settings and the scope of the run.
    rows : sequence of PackageRow
        The packages to update.
    session : BatchSession
        Runs the calls and writes the verdict.
    sink : Sink
        Where the confirmation text is shown before the question.
    interaction : Interaction
        Who can answer.
    mode : str
        ``switch`` (look, download and switch), ``download-only`` (look and prepare, switch nothing) or ``check-only`` (look, change
        nothing, so nothing is asked).
    auto_cleanup : bool, optional
        Whether a ``switch`` ends with a cleanup; the ``[cleanup] auto`` setting by default.
    refresh_recipe : bool, optional
        Pass ``--refresh-recipe``: each package's own update recipe is replaced with its registry's (the old one is saved).

    Returns
    -------
    BatchOutcome
        The combined result of the whole batch, including targets that were declined or could not be passed on.

    Raises
    ------
    ValueError
        If *mode* is not one of ``UPDATE_MODES``.
    """
    if mode not in UPDATE_MODES:
        raise ValueError(f"unknown update mode {mode!r}; expected one of {', '.join(UPDATE_MODES)}")
    subjects, unsafe = safe_subjects("update", [subject_of(row) for row in rows])
    by_target = {row.target: row for row in rows}

    # Say what will happen, then ask once for the whole of it; a look that changes nothing is not asked about.
    lines, question = update_lines([by_target[item.target] for item in subjects], mode)
    sink.lines(lines)
    if subjects and mode != "check-only" and interaction.confirm is not None:
        answer = interaction.confirm(lines, question)
        if inspect.isawaitable(answer):
            answer = await answer
        if answer is not True:
            declined = [synthetic_entry(item.target, "update", "cancelled", EXIT_INPUT, "not confirmed; left unchanged", ok=True) for item in subjects]
            return await session.run([], extra_entries=[*unsafe, *declined])

    # Run: one call for every target; the confirmation answers the CLI's own question (--yes).
    options = ["--yes", *UPDATE_MODES[mode], *(["--refresh-recipe"] if refresh_recipe else [])]
    steps = make_steps("update", subjects, settings=env.settings, options=options)
    retry = approval_follow_up(env, subjects, interaction, options) if mode != "check-only" else None
    cleanup = env.settings.cleanup_auto if auto_cleanup is None else auto_cleanup
    follow = chain(retry, cleanup_follow_up(env, subjects) if cleanup and mode == "switch" else None)
    return await session.run(steps, extra_entries=unsafe, follow_up=follow)


def update_lines(rows: Sequence[PackageRow], mode: str) -> tuple[list[Text], str]:
    """Return what an update of *rows* will do, in plain words, and the one question that confirms it.

    Parameters
    ----------
    rows : sequence of PackageRow
        The packages of the update.
    mode : str
        ``switch``, ``download-only`` or ``check-only``.

    Returns
    -------
    tuple of (list of Text, str)
        The lines (what happens, a heading and one line per package, then what stays and how to undo it) and the question:
        the commands come last, next to the question, where they are read.

    Examples
    --------
    >>> from gupkg_ui.plans import PackageRow
    >>> lines, question = update_lines([PackageRow("tool", "installed", "1.0", None, None, None)], "switch")
    >>> question
    'Update 1 package?'
    >>> print(lines[0].plain)
    Look for a new version of 1 package at its vendor, download it and switch to it.
    """
    count = len(rows)
    one = count == 1
    what = f"{count} package{'' if one else 's'} at {'its vendor' if one else 'their vendors'}"
    it = "it" if one else "them"
    if mode == "check-only":
        head, after, question = f"Look for {'a new version' if one else 'new versions'} of {what}.", "Nothing is downloaded or changed.", ""
    elif mode == "download-only":
        head = f"Look for {'a new version' if one else 'new versions'} of {what} and download {it}."
        after = f"Nothing is switched: the running version{'' if one else 's'} stay{'s' if one else ''}; update again to switch to {it}."
        question = f"Download updates of {count} package{'' if one else 's'}?"
    else:
        head = f"Look for {'a new version' if one else 'new versions'} of {what}, download {it} and switch to {it}."
        after = "Old versions stay: `gupkg switch NAME VERSION` (s in the package view) goes back to one."
        question = f"Update {count} package{'' if one else 's'}?"
    lines = [Text(head, style="bold"), Text(f"  {'Package':<24} Installed", style="dim")]
    lines += [Text(f"  {literal(row.name, limit=60):<24} {literal(row.version or '-', limit=40)}") for row in rows]
    lines.append(Note(after))
    return lines, question


def approval_follow_up(
    env: UiEnvironment, subjects: Sequence[Subject], interaction: Interaction, options: Sequence[str],
) -> Callable[[BatchOutcome], Awaitable[FollowUp | None]] | None:
    """Return the follow-up that asks about each package the CLI skipped for a missing checksum and runs the approved ones again.

    Only ``checksum.missing = "ask"`` leads here: the CLI runs with ``--no-input``, so it skips such a package, and the question is asked by
    the UI program instead, once per package. Each approved package runs again with ``--skip-checksum=user-approved``.

    Parameters
    ----------
    env : UiEnvironment
        The client, the settings and the scope of the run.
    subjects : sequence of Subject
        The packages of the batch.
    interaction : Interaction
        Who can answer; without ``ask_checksum`` there is no follow-up.
    options : sequence of str
        The options of the first call, repeated in the re-run.

    Returns
    -------
    callable or None
        An async function from the ``BatchOutcome`` to the re-run ``FollowUp`` (or ``None``); ``None`` when nobody can be asked or the
        setting is not ``ask``.
    """
    if interaction.ask_checksum is None or not interaction.interactive or env.settings.checksum_policy != "ask":
        return None
    offered: set[str] = set()

    async def _retry(outcome: BatchOutcome) -> FollowUp | None:
        """Ask once about every package skipped for a missing checksum, and return the re-run of the approved ones."""
        approved: list[Subject] = []
        for entry in outcome.entries:
            # Only a skip for a missing checksum that --skip-checksum can lift, and only once per package.
            error = entry.get("error") if isinstance(entry.get("error"), dict) else {}
            subject = next((item for item in subjects if item.target == entry.get("package")), None)
            if error.get("code") != "checksum-missing" or error.get("skippable") is not True or subject is None or subject.target in offered:
                continue
            offered.add(subject.target)
            question = MissingChecksum(subject.target, subject.name, entry.get("version"), str(error.get("url") or "?"))
            answer = interaction.ask_checksum(question)
            if inspect.isawaitable(answer):
                answer = await answer
            if answer is True:
                approved.append(subject)
        if not approved:
            return None
        steps = make_steps("update", approved, settings=env.settings, options=[*options, APPROVED])
        return FollowUp(tuple(steps), frozenset(item.name for item in approved))
    return _retry


def chain(*follow_ups: Callable[[BatchOutcome], Awaitable[FollowUp | None]] | None) -> Callable[[BatchOutcome], Awaitable[FollowUp | None]] | None:
    """Return one follow-up that runs *follow_ups* in order: each one is asked until it has nothing more, then the next.

    Parameters
    ----------
    *follow_ups : callable or None
        The follow-ups; ``None`` entries are left out.

    Returns
    -------
    callable or None
        The combined follow-up, or ``None`` when there is none.
    """
    present = [item for item in follow_ups if item is not None]
    if not present:
        return None

    async def _next(outcome: BatchOutcome) -> FollowUp | None:
        """Return the first follow-up that still has steps to run."""
        while present:
            more = await present[0](outcome)
            if more is not None:
                return more
            present.pop(0)
        return None
    return _next


# ---------------------------------------------------------------------------
# Other operations
# ---------------------------------------------------------------------------


async def run_operation(
    env: UiEnvironment, command: str, rows: Sequence[PackageRow], *, session: BatchSession, options: Sequence[str] = (),
    trailing: Sequence[str] = (),
) -> BatchOutcome:
    """Run one more command (``verify``, ``install``, ``uninstall``, ``cleanup``, ``switch`` ...) on *rows* in one call.

    The caller has already asked the questions the command needs (the options carry ``--yes``), because the CLI is always called with ``--no-input``.

    Parameters
    ----------
    env : UiEnvironment
        The client, the settings and the scope of the run.
    command : str
        The command word.
    rows : sequence of PackageRow
        The packages to run it on.
    session : BatchSession
        Runs the calls and writes the verdict.
    options : sequence of str
        Options of the command, placed before the targets.
    trailing : sequence of str
        Arguments placed after the targets.

    Returns
    -------
    BatchOutcome
        The combined result of the call.
    """
    subjects, unsafe = safe_subjects(command, [subject_of(row) for row in rows])
    steps = make_steps(command, subjects, settings=env.settings, options=options, trailing=trailing)
    return await session.run(steps, extra_entries=unsafe)


async def purge_facts(env: UiEnvironment, rows: Sequence[PackageRow]) -> list[Text]:
    """Ask the CLI what a purge of *rows* would destroy and which other copies there are (``gupkg uninstall --purge --plan``).

    Parameters
    ----------
    env : UiEnvironment
        The client, the settings and the scope of the run.
    rows : sequence of PackageRow
        The packages.

    Returns
    -------
    list of Text
        For each package what would be lost, then the details; or why that is not known. Nothing was changed.
    """
    subjects, _ = safe_subjects("uninstall", [subject_of(row) for row in rows])
    lines: list[Text] = []
    try:
        document = await env.client.query(["uninstall", *targets_after_options("uninstall", ["--purge", "--plan"], [item.target for item in subjects])])
        for item in document["plans"]:
            if "plan" not in item:
                lines.append(Text(f"{literal(item['target'])}: it is not known what would be lost: {literal((item['result'].get('error') or {}).get('message'))}"))
                continue
            plan = item["plan"]
            details = [step for phase in plan["phases"] if phase["name"] == "Other copies" for step in phase["steps"]]
            lines.append(Text(literal(plan["package"]), style="bold"))
            lines += [Text(f"  {literal(verdict)}") for verdict in plan["purge"]["verdicts"]]
            lines += [Text(f"  - {literal(step)}") for step in details]
    except (ClientError, KeyError, TypeError, AttributeError) as error:
        lines = [Text(f"Other copies could not be looked up, so it is not known what would be lost: {literal(error)}")]
    return lines


def cleanup_follow_up(env: UiEnvironment, subjects: Sequence[Subject]) -> Callable[[BatchOutcome], Awaitable[FollowUp | None]]:
    """Return the follow-up that ends an update with a cleanup of the run's root when a package was updated (never after a cancel).

    A run has one scope, so the cleanup is one call, made only when something was updated.

    Parameters
    ----------
    env : UiEnvironment
        The client, the settings and the scope of the run.
    subjects : sequence of Subject
        The packages of the update; the first one names the root to clean.

    Returns
    -------
    callable
        An async function from the ``BatchOutcome`` to the cleanup ``FollowUp``, or ``None`` when nothing was updated or the cleanup was already offered.
    """
    made: list[bool] = []

    async def _follow(outcome: BatchOutcome) -> FollowUp | None:
        """Return the cleanup step once, when at least one package was updated (``None`` otherwise)."""
        if made:
            return None
        made.append(True)

        # Clean up only when a package was really updated, never after a cancel or a failure.
        if not subjects or not any(entry.get("ok") is True and entry.get("status") == "updated" for entry in outcome.entries):
            return None
        step = Step("cleanup of the root", targets_after_options("cleanup", ["--yes"], []), (), events_dir_for(subjects[0], env.settings))
        return FollowUp((step,))
    return _follow


