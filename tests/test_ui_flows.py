"""Cover what a batch of the UI programs does through the CLI: one confirmation in plain words, one call, the follow-ups and the report.

An update says what will happen to how many packages, what stays and how to undo it, asks once ("Update 3 packages?", "Download updates of 1
package?") and runs one ``gupkg update --yes`` call that carries every target; ``--download-only`` and ``--check-only`` are relayed, and a look
for updates (check-only) changes nothing, so it asks nothing. A declined confirmation runs nothing and every target is reported as not confirmed
(exit code 5). A package the CLI skipped because nobody could be asked about its unverified download (``checksum.missing = "ask"``) is asked about
once, and a yes runs it again with ``--skip-checksum=user-approved``; under ``install`` or ``refuse``, or with nobody to answer, nobody is asked.
With ``[cleanup] auto = true`` an update that switched at least one package ends with one cleanup of the root. A name the launcher could misread
fails alone, a target the call never answered for is failed, the combined exit code is the highest failure, and cancelling reports the targets
not reached as skipped. ``update``, ``repair`` and ``verify`` select their packages by name or with ``--all`` (``gupkg_manager.batch``).

Documented in ``_issues/issue038-direct-updates-and-plain-commands.md`` sections 3.1, 3.2 and 3.6.

Real: the flows, the session, the follower and real subprocesses. Mocked: the ``gupkg`` executable (a scripted double) and the machine's settings
files (temporary). Out of scope: the screens (``test_ui_screens.py``) and the real CLI (``test_manager_real_cli.py``).
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from gupkg_manager.batch import named, pick, update_all, verify_all
from gupkg_ui.interaction import Interaction
from gupkg_ui.plans import PackageRow
from gupkg_ui.session import BatchOutcome, BatchSession
from tests.support.ui import FakeGupkg, ListSink, until, entry, make_env, result, logs_of, schedule_run

pytestmark = pytest.mark.process

# The error of a package the CLI skipped because nothing vouches for its download and nobody could be asked.
UNVERIFIED = {"code": "checksum-missing", "message": "nothing vouches for the download", "url": "https://example.org/b.zip", "skippable": True}


def rows_for(base: Path, *names: str) -> list[PackageRow]:
    """Return installed inventory rows for *names*, with package folders under the test's root."""
    return [PackageRow(name, "installed", "1.0.0", None, str(base / "roots" / "user" / name), None) for name in names]


def run_flow(coroutine_factory, env) -> tuple[BatchOutcome, ListSink]:
    """Run ``coroutine_factory(session, sink)`` to the end with a recording sink."""
    sink = ListSink()
    session = BatchSession(env.client, sink, temp_dir=None)
    return asyncio.run(coroutine_factory(session, sink)), sink


def update(env, rows, interaction: Interaction, mode: str = "switch"):
    """Return the coroutine factory of an update of *rows* in *mode*."""
    return lambda session, sink: update_all(env, rows, session=session, sink=sink, interaction=interaction, mode=mode)


def update_calls(fake: FakeGupkg) -> list[dict]:
    """Return the ``update`` calls the double received."""
    return [call for call in fake.calls() if call["key"] == "update"]


def recording(answer=True) -> tuple[list[tuple[list[str], str]], Interaction]:
    """Return the list the confirmation records into (its lines and question) and an interaction that answers *answer*."""
    asked: list[tuple[list[str], str]] = []
    return asked, Interaction(confirm=lambda lines, question: asked.append(([line.plain for line in lines], question)) or answer, interactive=True)


@pytest.mark.parametrize(
    ("mode", "question", "head", "relayed"),
    [
        pytest.param("switch", "Update 3 packages?", "download them and switch to them.", [], id="switch"),
        pytest.param("download-only", "Download updates of 3 packages?", "and download them.", ["--download-only"], id="download-only"),
    ],
)
def test_an_update_asks_once_in_plain_words_and_makes_one_call(fake: FakeGupkg, tmp_path: Path, mode, question, head, relayed) -> None:
    """One question that says what happens, one line per package, then what stays and how to go back, then ONE ``update --yes`` call.

    The commands come after the list, next to the question, where they are read.

    The confirmation answers the CLI's own question, so the call carries ``--yes``; a download-only update also carries ``--download-only`` and
    says that the running versions stay.
    """
    env = make_env(tmp_path, fake)
    schedule_run(fake, tmp_path, ["a", "b", "c"])
    asked, interaction = recording()

    # Act: run the update with a confirmation that records what it was shown.
    outcome, sink = run_flow(update(env, rows_for(tmp_path, "a", "b", "c"), interaction, mode), env)

    ((lines, said),) = asked
    assert said == question and lines[0].startswith("Look for new versions of 3 packages at their vendors") and lines[0].endswith(head)
    assert lines[1].split() == ["Package", "Installed"] and [line.split() for line in lines[2:5]] == [["a", "1.0.0"], ["b", "1.0.0"], ["c", "1.0.0"]]
    assert ("Old versions stay" in lines[-1]) is (mode == "switch") and ("running versions stay" in lines[-1]) is (mode == "download-only")
    assert sink.shown[:len(lines)] == lines
    (call,) = fake.calls()
    assert call["key"] == "update" and call["targets"] == ["a", "b", "c"] and "--yes" in call["options"]
    assert [option for option in call["options"] if option in ("--download-only", "--check-only")] == relayed
    assert outcome.ok and sorted(item["package"] for item in outcome.entries) == ["a", "b", "c"]


def test_a_look_for_updates_asks_nothing_and_passes_check_only(fake: FakeGupkg, tmp_path: Path) -> None:
    """Looking for updates changes nothing: no question is asked, the text says so, and the one call carries ``--check-only``."""
    env = make_env(tmp_path, fake)
    schedule_run(fake, tmp_path, ["a"], doc_entries=[entry("a", status="update-available", version="2.0.0")])
    asked, interaction = recording()

    outcome, sink = run_flow(update(env, rows_for(tmp_path, "a"), interaction, "check-only"), env)

    assert asked == [] and sink.shown[0] == "Look for a new version of 1 package at its vendor." and sink.shown[3] == "Nothing is downloaded or changed."
    (call,) = fake.calls()
    assert call["targets"] == ["a"] and "--check-only" in call["options"] and "--download-only" not in call["options"] and outcome.ok


def test_a_declined_update_runs_nothing(fake: FakeGupkg, tmp_path: Path) -> None:
    """No: the CLI is never called, every target is reported as not confirmed and left unchanged, and the exit code is 5."""
    env = make_env(tmp_path, fake)
    _, interaction = recording(answer=False)

    outcome, sink = run_flow(update(env, rows_for(tmp_path, "a", "b"), interaction), env)

    assert fake.calls() == [] and outcome.exit_code == 5
    assert {item["package"]: item["status"] for item in outcome.entries} == {"a": "cancelled", "b": "cancelled"}
    assert any("not confirmed" in line for line in sink.shown)


def test_the_confirmation_may_be_a_coroutine(fake: FakeGupkg, tmp_path: Path) -> None:
    """A dialog answers asynchronously; the flow waits for its answer before the call."""
    env = make_env(tmp_path, fake)
    schedule_run(fake, tmp_path, ["a"])

    async def yes(lines, question):
        """Answer after yielding to the loop."""
        await asyncio.sleep(0)
        return True

    outcome, _ = run_flow(update(env, rows_for(tmp_path, "a"), Interaction(confirm=yes, interactive=True)), env)

    assert outcome.ok and len(update_calls(fake)) == 1


@pytest.mark.parametrize(
    ("policy", "interactive", "answer", "asked", "rerun"),
    [
        pytest.param("ask", True, True, True, True, id="ask-yes-reruns-approved"),
        pytest.param("ask", True, False, True, False, id="ask-no-leaves-it-skipped"),
        pytest.param("ask", False, True, False, False, id="ask-with-nobody-is-refuse"),
        pytest.param("install", True, True, False, False, id="install-never-asks"),
        pytest.param("refuse", True, True, False, False, id="refuse-never-asks"),
    ],
)
def test_a_download_nothing_vouches_for_is_asked_about_only_under_ask(fake: FakeGupkg, tmp_path: Path, policy, interactive, answer, asked, rerun) -> None:
    """Under ``checksum.missing = "ask"`` with someone present, each package the CLI skipped for that reason is asked about once; a yes runs it again.

    The re-run carries ``--skip-checksum=user-approved`` and only the approved package; its new result replaces the skip. A skip that the flag
    cannot lift (a plain ``http://`` address, ``skippable: false``) is never asked about.
    """
    env = make_env(tmp_path, fake, settings=f'[checksum]\nmissing = "{policy}"')
    first = [entry("a"), entry("b", ok=False, status="skipped", code=3, error=UNVERIFIED),
             entry("c", ok=False, status="skipped", code=3, error={**UNVERIFIED, "skippable": False})]
    schedule_run(fake, tmp_path, ["a", "b", "c"], doc_entries=first)
    schedule_run(fake, tmp_path, ["b"])
    questions: list[tuple[str, str]] = []
    interaction = Interaction(confirm=lambda lines, question: True, ask_checksum=lambda item: questions.append((item.target, item.url)) or answer, interactive=interactive)

    # Act: update the three packages under the policy.
    outcome, _ = run_flow(update(env, rows_for(tmp_path, "a", "b", "c"), interaction), env)

    assert questions == ([("b", "https://example.org/b.zip")] if asked else [])
    calls = update_calls(fake)
    assert not any(option.startswith("--skip-checksum") for option in calls[0]["options"])
    assert [call["targets"] for call in calls[1:]] == ([["b"]] if rerun else [])
    if rerun:
        assert "--skip-checksum=user-approved" in calls[1]["options"] and "--yes" in calls[1]["options"]
    statuses = {item["package"]: item["status"] for item in outcome.entries}
    assert statuses == {"a": "updated", "b": "updated" if rerun else "skipped", "c": "skipped"} and outcome.exit_code == 3


def test_a_hostile_package_name_fails_alone_and_the_others_run(fake: FakeGupkg, tmp_path: Path) -> None:
    """A name with a character the launcher could misread is refused before any call; it never blocks the rest."""
    env = make_env(tmp_path, fake)
    schedule_run(fake, tmp_path, ["good"])

    outcome, _ = run_flow(update(env, rows_for(tmp_path, "good", "evil&calc"), Interaction()), env)

    assert [call["targets"] for call in update_calls(fake)] == [["good"]]
    evil = next(item for item in outcome.entries if item["package"] == "evil&calc")
    assert not evil["ok"] and "cannot be passed to gupkg safely" in evil["error"]["message"] and outcome.exit_code == 2


def test_one_failed_package_does_not_hide_the_others(fake: FakeGupkg, tmp_path: Path) -> None:
    """The batch continues past a failure and reports the highest exit code of the targets."""
    env = make_env(tmp_path, fake)
    schedule_run(fake, tmp_path, ["a", "b"], doc_entries=[entry("a"), entry("b", ok=False, status="failed", code=3, error={"code": "x", "message": "disk full"})])

    outcome, sink = run_flow(update(env, rows_for(tmp_path, "a", "b"), Interaction()), env)

    assert outcome.exit_code == 3 and [item["ok"] for item in outcome.entries] == [True, False]
    assert [line.strip() for line in sink.shown[-4:-2]] == ["Failed (1):", "b  disk full"]


def test_a_call_that_returns_no_entry_for_a_target_fails_that_target(fake: FakeGupkg, tmp_path: Path) -> None:
    """A target the call never answered for is failed in the report, never assumed to have worked."""
    env = make_env(tmp_path, fake)
    schedule_run(fake, tmp_path, ["a"], doc_entries=[entry("a")])

    outcome, _ = run_flow(update(env, rows_for(tmp_path, "a", "b"), Interaction()), env)

    lost = next(item for item in outcome.entries if item["package"] == "b")
    assert not lost["ok"] and outcome.exit_code == 4 and "no result for it" in lost["error"]["message"]


def test_cancelling_during_the_call_skips_the_packages_not_reached(fake: FakeGupkg, tmp_path: Path) -> None:
    """The stop marker is created while the call waits after package one; package two is skipped by the CLI and the run says it stopped."""
    env = make_env(tmp_path, fake)
    stopped = result("update", [entry("a"), entry("b", status="skipped", version=None, previous=None, code=5)])
    # The double stops after package a once it sees the stop marker.
    fake.respond("update", doc=stopped, events={
        "dir": logs_of(tmp_path), "stop_after": 0, "result": stopped,
        "packages": [{"name": name, "path": str(tmp_path / "roots" / "user" / name), "records": []} for name in ("a", "b")],
    })

    async def scenario():
        """Run the update, cancel once package a has ended in the log, and return the outcome."""
        sink = ListSink()
        session = BatchSession(env.client, sink)
        task = asyncio.ensure_future(update_all(env, rows_for(tmp_path, "a", "b"), session=session, sink=sink, interaction=Interaction()))
        await until(lambda: any("updated" in line for line in sink.shown), "package a to end")
        session.request_cancel()
        return await task

    # Act: run the scenario, which cancels after the first package.
    outcome = asyncio.run(scenario())

    assert [call["targets"] for call in update_calls(fake)] == [["a", "b"]] and fake.stop_events()[0]["saw_stop"]
    assert {item["package"]: item["status"] for item in outcome.entries} == {"a": "updated", "b": "skipped"}
    assert outcome.cancelled and outcome.exit_code == 5


@pytest.mark.parametrize(
    ("auto", "mode", "status", "cleanups"),
    [
        pytest.param(True, "switch", "updated", 1, id="auto-after-a-switch"),
        pytest.param(False, "switch", "updated", 0, id="setting-off"),
        pytest.param(True, "switch", "up-to-date", 0, id="nothing-switched"),
        pytest.param(True, "download-only", "prepared", 0, id="download-only"),
    ],
)
def test_cleanup_ends_only_an_update_that_switched_something(fake: FakeGupkg, tmp_path: Path, auto, mode, status, cleanups) -> None:
    """With ``[cleanup] auto = true`` an update that switched a package ends with one ``cleanup --yes`` of the root; otherwise old versions stay."""
    env = make_env(tmp_path, fake, settings=f"[cleanup]\nauto = {str(auto).lower()}")
    schedule_run(fake, tmp_path, ["a", "c"], doc_entries=[entry("a", status=status), entry("c", status=status)])
    fake.respond("cleanup", doc=result("cleanup", [entry("a", "cleanup", status="cleaned", version=None, previous=None)]))

    run_flow(update(env, rows_for(tmp_path, "a", "c"), Interaction(), mode), env)

    made = [call for call in fake.calls() if call["key"] == "cleanup"]
    assert len(made) == cleanups and all(call["options"][:1] == ["--yes"] for call in made)


def test_verify_is_one_call_and_fix_is_passed_only_when_asked(fake: FakeGupkg, tmp_path: Path) -> None:
    """Verifying is one call for every package; ``--fix`` (with the ``--yes`` of the confirmation already given) only when asked."""
    env = make_env(tmp_path, fake)
    doc = result("verify", [entry("a", "verify", status="ok"), entry("c", "verify", status="ok")])
    fake.respond("verify", doc=doc, events={"dir": logs_of(tmp_path), "result": doc, "packages": []})
    rows = rows_for(tmp_path, "a", "c")

    # Act: verify without and then with the fix option.
    run_flow(lambda session, sink: verify_all(env, rows, session=session), env)
    run_flow(lambda session, sink: verify_all(env, rows, session=session, fix=True), env)

    plain, fixing = fake.calls()
    assert plain["targets"] == fixing["targets"] == ["a", "c"]
    assert "--fix" not in plain["options"] and "--yes" not in plain["options"] and {"--fix", "--yes"} <= set(fixing["options"])


def test_all_selects_installed_packages_for_update_and_repair_and_every_package_for_the_rest() -> None:
    """``update --all`` takes the installed packages that are not broken; ``repair --all`` the broken ones too; ``verify --all`` every package of the root.

    Named packages are taken in the order given, once each; a name the inventory does not know is still passed on, so the CLI says why.
    """
    rows = [
        PackageRow(name, status, version, newest, None, None)
        for name, status, version, newest in (
            ("a", "outdated", "1", "2"), ("b", "installed", "1", None), ("c", "broken", "1", None), ("d", "local", None, "1"), ("e", "available", None, None),
        )
    ]

    assert [row.name for row in pick(rows, "update")] == ["a", "b"] and [row.name for row in pick(rows, "repair")] == ["a", "b", "c"]
    assert [row.name for row in pick(rows, "verify")] == ["a", "b", "c", "d"]
    assert [(row.name, row.status) for row in named(rows, ["c", "zz", "C"])] == [("c", "broken"), ("zz", "unknown")]
