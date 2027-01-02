"""Cover the command line of ``gupkg-manager``: the commands that mirror the browser's keys, and the exit codes that schedules rely on.

``status`` prints one line per package from what is known here (installed version, newest version known, status in plain words, registry
entry) and never starts the CLI; ``--json`` prints the list as one document. ``update``, ``verify`` and ``repair`` act on named packages or on ``--all``
(``update``: every installed package that is not broken; ``repair``: every installed package; ``verify``: every package of the root); ``install`` and ``uninstall`` on named packages.
Naming packages and passing ``--all`` together, or neither, is a usage error (exit 2), and so are the removed spellings ``check-updates`` and
``check``, which print the new spelling. A command that changes something says in plain words what will happen and asks once: ``--yes``
answers, a person at a terminal is asked, and with nobody to ask (no terminal, or ``--json``) nothing changes and the exit code is 5.
``update --check-only`` and ``verify`` without ``--fix`` change nothing, so they ask nothing. At a terminal a package skipped because nothing
vouches for its download (``checksum.missing = "ask"``) is asked about once. ``uninstall --purge`` says that the folders and data are deleted.
``--json`` prints exactly one document with the CLI's head; the human text then goes to standard error. A batch exits with the highest code of
its targets. Documented in ``_issues/issue038-direct-updates-and-plain-commands.md`` section 3.5.

Real: the command line of ``gupkg-manager``, the batch flows and real subprocesses. Mocked: the ``gupkg`` executable (a scripted double), the
machine (``FakeSystem``) and the console streams. Out of scope: the real CLI behind the real launcher (``test_manager_real_cli.py``) and the screens.
"""

from __future__ import annotations

import io
import json
import re
from pathlib import Path

import pytest

from gupkg.report.events import API_VERSION
from gupkg.system.fake import FakeSystem
from gupkg_manager import cli
from tests.support.cli import Terminal
from tests.support.ui import FakeGupkg, entry, list_doc, logs_of, make_env, purge_plan, result, schedule_run

pytestmark = pytest.mark.process

# Colour codes a terminal stream receives; the assertions read the words.
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def manager(tmp_path: Path, fake: FakeGupkg, *argv: str, typed: str | None = None, elevated: bool = False, settings: str = ""):
    """Run ``gupkg-manager`` with the double and return ``(exit code, standard output, standard error)``; *typed* makes the streams a terminal."""
    env = make_env(tmp_path, fake, settings=settings)
    source = Terminal(typed) if typed is not None else io.StringIO("")
    out, err = (Terminal(), Terminal()) if typed is not None else (io.StringIO(), io.StringIO())
    environment = {**fake.client().env, **env.env}
    code = cli.main(
        ["--settings", str(tmp_path / "ui-settings.toml"), *argv], location=env.location, system=FakeSystem(tmp_path / "machine", elevated=elevated),
        env=environment, command=fake.client().command, stdin=source, stdout=out, stderr=err, reads=fake.reads(),
    )
    return code, ANSI.sub("", out.getvalue()), ANSI.sub("", err.getvalue())


def inventory(fake: FakeGupkg, tmp_path: Path, *rows: tuple[str, str]) -> None:
    """Schedule the package list: ``(name, status)`` rows in the user root (``installed`` ones at 1.0.0, ``outdated`` ones with 2.0.0 known)."""
    fake.respond("list", doc=list_doc([
        (name, "user", status, None if status in ("local", "available") else "1.0.0", "2.0.0" if status == "outdated" else None,
         None if status == "available" else str(tmp_path / "roots" / "user" / name))
        for name, status in rows
    ]))


def schedule(fake: FakeGupkg, tmp_path: Path, command: str, names: list[str], status: str) -> None:
    """Schedule one successful call of *command* for *names*."""
    doc = result(command, [entry(name, command, status=status) for name in names])
    fake.respond(command, doc=doc, events={"dir": logs_of(tmp_path), "result": doc, "packages": []})


def calls_of(fake: FakeGupkg, key: str) -> list[dict]:
    """Return the calls of the double whose command word is *key*."""
    return [call for call in fake.calls() if call["key"] == key]


# -- update -----------------------------------------------------------------------------


def test_update_all_with_yes_updates_every_installed_package_in_one_call(fake: FakeGupkg, tmp_path: Path) -> None:
    """The schedule form: the plain-words text, no question, one call with ``--yes`` for every installed package, the verdict last, exit 0."""
    inventory(fake, tmp_path, ("a", "installed"), ("b", "outdated"), ("c", "local"))
    schedule_run(fake, tmp_path, ["a", "b"])

    code, out, err = manager(tmp_path, fake, "update", "--all", "--yes")

    assert code == 0 and "Look for new versions of 2 packages at their vendors, download them and switch to them." in out
    assert out.rstrip().splitlines()[-3:] == ["    Changed (2):", "      a  updated 1.0.0 -> 2.0.0", "      b  updated 1.0.0 -> 2.0.0"]
    (call,) = fake.calls()
    assert call["targets"] == ["a", "b"] and {"--yes", "--no-input"} <= set(call["options"])


@pytest.mark.parametrize(
    ("option", "code", "runs"),
    [
        pytest.param(None, 5, False, id="switch-is-not-confirmed"),
        pytest.param("--download-only", 5, False, id="download-only-is-not-confirmed"),
        pytest.param("--check-only", 0, True, id="check-only-needs-no-answer"),
    ],
)
def test_update_with_nobody_to_ask_runs_only_what_changes_nothing(fake: FakeGupkg, tmp_path: Path, option, code, runs) -> None:
    """Without ``--yes`` and without a terminal an update is not confirmed (exit 5, the output says to pass ``--yes``); a look runs with ``--check-only``."""
    inventory(fake, tmp_path, ("a", "installed"))
    schedule_run(fake, tmp_path, ["a"])

    result_code, out, _ = manager(tmp_path, fake, "update", "a", *([option] if option else []))

    assert result_code == code and ("Pass --yes" in out) is not runs
    assert [call["targets"] for call in fake.calls()] == ([["a"]] if runs else [])
    assert all("--check-only" in call["options"] for call in fake.calls())


@pytest.mark.parametrize(("typed", "code", "runs"), [pytest.param("y\n", 0, True, id="yes"), pytest.param("n\n", 5, False, id="no"), pytest.param("", 5, False, id="closed-input")])
def test_at_a_terminal_an_update_is_asked_once(fake: FakeGupkg, tmp_path: Path, typed: str, code: int, runs: bool) -> None:
    """A person gets one question for the whole batch ("Update 2 packages?"); yes runs it, anything else leaves everything unchanged."""
    inventory(fake, tmp_path, ("a", "installed"), ("b", "installed"))
    schedule_run(fake, tmp_path, ["a", "b"])

    result_code, out, _ = manager(tmp_path, fake, "update", "--all", typed=typed)

    assert result_code == code and out.count("Update 2 packages? [y/N]") == 1
    assert bool(calls_of(fake, "update")) is runs


def test_at_a_terminal_an_unverified_download_is_asked_about_and_run_again_when_approved(fake: FakeGupkg, tmp_path: Path) -> None:
    """Under ``checksum.missing = "ask"`` the package the CLI skipped is shown with its address and asked about once; yes re-runs it as user-approved."""
    inventory(fake, tmp_path, ("a", "installed"))
    skipped = entry("a", ok=False, status="skipped", code=3, error={"code": "checksum-missing", "message": "no checksum", "url": "https://example.org/a.zip", "skippable": True})
    schedule_run(fake, tmp_path, ["a"], doc_entries=[skipped])
    schedule_run(fake, tmp_path, ["a"])

    code, out, _ = manager(tmp_path, fake, "update", "a", typed="y\ny\n", settings='[checksum]\nmissing = "ask"')

    assert code == 0 and out.count("Install it once unverified? [y/N]") == 1 and "url: https://example.org/a.zip" in out
    first, again = calls_of(fake, "update")
    assert "--skip-checksum=user-approved" not in first["options"] and "--skip-checksum=user-approved" in again["options"]


def test_json_prints_one_document_and_the_human_text_goes_to_standard_error(fake: FakeGupkg, tmp_path: Path) -> None:
    """A script reads standard output as one document with the CLI's head, one entry per target and the calls that were made."""
    inventory(fake, tmp_path, ("a", "installed"), ("b", "installed"))
    schedule_run(fake, tmp_path, ["a", "b"])

    code, out, err = manager(tmp_path, fake, "update", "--all", "--yes", "--json")

    document = json.loads(out)
    assert code == 0 and (document["api"], document["command"], document["ok"], document["exit_code"]) == (API_VERSION, "update", True, 0)
    assert [item["package"] for item in document["results"]] == ["a", "b"] and len(document["calls"]) == 1
    assert "Look for new versions" in err and "==> Done" in err


def test_json_without_yes_never_asks_even_at_a_terminal(fake: FakeGupkg, tmp_path: Path) -> None:
    """``--json`` is for scripts: it asks nothing, so an update without ``--yes`` is exit code 5 with a document that says so."""
    inventory(fake, tmp_path, ("a", "installed"))

    code, out, _ = manager(tmp_path, fake, "update", "--all", "--json", typed="y\n")

    assert code == 5 and json.loads(out)["exit_code"] == 5 and fake.calls() == []


def test_a_failed_target_gives_the_cli_exit_code(fake: FakeGupkg, tmp_path: Path) -> None:
    """The highest failure code of the targets is the exit code, and the failure is named."""
    inventory(fake, tmp_path, ("a", "installed"), ("b", "installed"))
    schedule_run(fake, tmp_path, ["a", "b"], doc_entries=[entry("a"), entry("b", ok=False, status="failed", code=3, error={"code": "x", "message": "disk full"})])

    code, out, _ = manager(tmp_path, fake, "update", "--all", "--yes")

    assert code == 3 and "    Failed (1):\n      b  disk full\n" in out


def test_nothing_to_update_is_success(fake: FakeGupkg, tmp_path: Path) -> None:
    """With no installed package the command says so and exits 0 without calling the CLI."""
    inventory(fake, tmp_path, ("a", "local"))

    code, out, _ = manager(tmp_path, fake, "update", "--all", "--yes")

    assert code == 0 and "No packages to update" in out and fake.read_calls() == ["list"] and fake.calls() == []


# -- selection and grammar --------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "says"),
    [
        pytest.param(("update",), "update: name the packages, or pass --all", id="update-neither"),
        pytest.param(("verify", "a", "--all"), "verify: name packages or pass --all, not both", id="verify-both"),
        pytest.param(("repair",), "repair: name the packages, or pass --all", id="repair-neither"),
        pytest.param(("uninstall",), "uninstall: name the packages", id="uninstall-without-names"),
        pytest.param(("check-updates", "--all"), "update --all --download-only", id="removed-check-updates"),
        pytest.param(("--root", "x", "check", "--all"), "verify --all [--fix]", id="removed-check-after-a-root-option"),
    ],
)
def test_a_selection_or_a_removed_command_that_cannot_run_is_a_usage_error(fake: FakeGupkg, tmp_path: Path, argv, says) -> None:
    """Names and ``--all`` together, neither, or a removed spelling: exit 2, the message says what to type, nothing is read or called."""
    code, _, err = manager(tmp_path, fake, *argv)

    assert code == 2 and says in err and fake.read_calls() == [] and fake.calls() == []


def test_the_help_names_every_command(capsys: pytest.CaptureFixture[str]) -> None:
    """``--help`` lists the browser and every command; the removed spellings are not offered."""
    assert cli.main(["--help"]) == 0

    text = capsys.readouterr().out
    assert all(word in text for word in ("tui", "status", "pull", "update", "verify", "repair", "install", "uninstall"))
    assert "check-updates" not in text and " check " not in text


# -- status and sync --------------------------------------------------------------------


def test_status_prints_one_line_per_package_from_what_is_known_here(fake: FakeGupkg, tmp_path: Path) -> None:
    """Installed version, newest version known and the status in plain words; no vendor is asked and the CLI is not started."""
    inventory(fake, tmp_path, ("a", "outdated"), ("b", "broken"), ("c", "available"))

    code, out, _ = manager(tmp_path, fake, "status")

    lines = out.splitlines()
    assert code == 0 and lines[0].split()[:4] == ["Name", "Installed", "Newest", "known"]
    assert lines[1].split()[:5] == ["a", "1.0.0", "2.0.0", "update", "available"]
    assert lines[2].split()[:5] == ["b", "1.0.0", "-", "needs", "repair"]
    assert len(lines) == 4 and "update --all --check-only` asks the vendors" in lines[3] and fake.calls() == []


def test_status_json_is_the_list_of_the_root(fake: FakeGupkg, tmp_path: Path) -> None:
    """``status --json`` prints one document with the CLI's head and the packages of the root (the registry's uninstalled ones left out)."""
    inventory(fake, tmp_path, ("a", "installed"), ("c", "available"))

    code, out, _ = manager(tmp_path, fake, "status", "--json")

    document = json.loads(out)
    assert code == 0 and (document["api"], document["command"], document["exit_code"]) == (API_VERSION, "status", 0)
    assert [(row["name"], row["status"]) for row in document["packages"]] == [("a", "installed")] and fake.calls() == []


@pytest.mark.parametrize("word", [pytest.param("pull", id="pull"), pytest.param("sync", id="older-name")])
def test_pull_is_one_source_pull_call(fake: FakeGupkg, tmp_path: Path, word: str) -> None:
    """``pull`` (a schedule may still say ``sync``) refreshes the caches with one ``gupkg source pull`` call; it reads no package list."""
    doc = result("source pull", [])
    fake.respond("source", doc=doc, events={"dir": logs_of(tmp_path), "result": doc, "packages": []})

    code, _, _ = manager(tmp_path, fake, word)

    (call,) = fake.calls()
    assert code == 0 and call["key"] == "source" and "pull" in call["argv"] and call["targets"] == [] and fake.read_calls() == []


# -- verify, repair, install, uninstall -------------------------------------------------


def test_verify_without_fix_changes_nothing_and_is_not_asked(fake: FakeGupkg, tmp_path: Path) -> None:
    """Verifying needs neither ``--yes`` nor a terminal: one call for every package of the root, without ``--fix`` or ``--yes``."""
    inventory(fake, tmp_path, ("a", "installed"), ("d", "local"))
    schedule(fake, tmp_path, "verify", ["a", "d"], "ok")

    code, out, _ = manager(tmp_path, fake, "verify", "--all")

    (call,) = fake.calls()
    assert code == 0 and call["targets"] == ["a", "d"] and not {"--fix", "--yes"} & set(call["options"]) and "[y/N]" not in out


@pytest.mark.parametrize(
    ("argv", "says", "key", "options"),
    [
        pytest.param(("verify", "--all", "--fix"), "Verify 1 package and repair what is wrong", "verify", ["--fix", "--yes"], id="verify-fix"),
        pytest.param(("repair", "--all"), "Repair 1 package: write their shortcuts", "install", ["--yes"], id="repair"),
        pytest.param(("uninstall", "a"), "The folders and versions stay", "uninstall", ["--yes"], id="uninstall"),
        pytest.param(("uninstall", "a", "--purge"), "DELETE their folders, every version and their data", "uninstall", ["--yes", "--purge"], id="uninstall-purge"),
    ],
)
def test_a_change_says_what_happens_and_needs_a_yes(fake: FakeGupkg, tmp_path: Path, argv, says, key, options) -> None:
    """Without ``--yes`` and a terminal the change is shown and not made (exit 5); with ``--yes`` it is one call carrying ``--yes``."""
    inventory(fake, tmp_path, ("a", "installed"))
    schedule(fake, tmp_path, key, ["a"], "ok")

    refused, shown, _ = manager(tmp_path, fake, *argv)
    code, _, _ = manager(tmp_path, fake, *argv, "--yes")

    assert refused == 5 and says in shown and "nothing was changed" in shown
    # A purge that is not confirmed yet first asks what would be lost, which changes nothing.
    (call,) = [item for item in fake.calls() if "--plan" not in item["options"]]
    assert code == 0 and call["key"] == key and call["targets"] == ["a"] and [option for option in call["options"] if option in ("--fix", "--yes", "--purge")] == options


def test_a_purge_at_a_terminal_asks_whether_to_delete_the_data(fake: FakeGupkg, tmp_path: Path) -> None:
    """The irreversible question comes after what would be lost and where other copies are; no runs nothing."""
    inventory(fake, tmp_path, ("a", "installed"))
    fake.respond("uninstall:plan", doc=purge_plan("a"))

    code, out, _ = manager(tmp_path, fake, "uninstall", "a", "--purge", typed="n\n")

    assert code == 5 and out.index("1.0 has a certified copy in games.") < out.index("Delete 1 package and all their data? [y/N]")
    assert [call["key"] for call in fake.calls()] == ["uninstall:plan"]


def test_a_purge_says_when_the_copies_could_not_be_looked_up(fake: FakeGupkg, tmp_path: Path) -> None:
    """A question without the facts must not look like one that found nothing to worry about."""
    inventory(fake, tmp_path, ("a", "installed"))
    fake.respond("uninstall:plan", raw="no document", exit=1)

    code, out, _ = manager(tmp_path, fake, "uninstall", "a", "--purge", typed="n\n")

    assert code == 5 and "could not be looked up, so it is not known what would be lost" in " ".join(out.split())


def test_install_takes_named_packages_from_the_registry(fake: FakeGupkg, tmp_path: Path) -> None:
    """``install NAME --yes`` reads the registry's packages too and installs the named one in one call."""
    inventory(fake, tmp_path, ("a", "installed"))
    fake.respond("list --available", doc=list_doc([("copyq", "user", "available", None, "9.0", None)]))
    schedule(fake, tmp_path, "install", ["copyq"], "installed")

    code, out, _ = manager(tmp_path, fake, "install", "copyq", "--yes")

    (call,) = fake.calls()
    assert code == 0 and "Install 1 package from the sources" in out and call["targets"] == ["copyq"] and fake.read_calls() == ["list", "list --available"]


def test_update_all_names_the_packages_that_it_passes_over(fake: FakeGupkg, tmp_path: Path) -> None:
    """A package that needs repair, and one that may be installed, are left out with the reason; one that is not installed is not mentioned."""
    document = list_doc([(name, "user", status, None, "1.0", str(tmp_path / name)) for name, status in (("lost", "broken"), ("old", "local"), ("spare", "local"))])
    document["packages"][1]["maybe_installed"] = "it is not known whether it is installed"
    fake.respond("list", doc=document)

    code, out, _ = manager(tmp_path, fake, "update", "--all", "--yes")
    _, status, _ = manager(tmp_path, fake, "status")

    assert code == 0 and "Left out, needs repair: lost\n" in out and "not known whether installed (`gupkg info NAME` says what to do): old\n" in out
    assert "spare" not in out and fake.calls() == []
    assert [line.split()[:4] for line in status.splitlines()[1:4]] == [["lost", "unknown", "-", "needs"], ["old", "unknown", "-", "maybe"], ["spare", "-", "-", "local"]]


@pytest.mark.parametrize("words", [("--all",), ("lost",)], ids=["all", "named"])
@pytest.mark.parametrize("others", [True, False], ids=["with-others", "nothing-else"])
def test_a_repair_leaves_out_what_would_need_a_choice_of_version(fake: FakeGupkg, tmp_path: Path, words: tuple[str, ...], others: bool) -> None:
    """A plain install may activate another version than the one in use, so the way back is named; nothing repaired is no success."""
    names = ("tool", "single") if others else ()
    document = list_doc([("lost", "user", "broken", None, "2.0", str(tmp_path / "roots" / "user" / "lost")), *(
        (name, "user", "broken", "1.0" if name == "tool" else None, None, str(tmp_path / "roots" / "user" / name)) for name in names)])
    document["packages"][0]["way_back"] = "run `gupkg install lost@VERSION` with the version that you use"
    fake.respond("list", doc=document)
    schedule(fake, tmp_path, "install", list(names), "repaired")

    code, out, _ = manager(tmp_path, fake, "repair", *words, "--yes")
    repaired = [call["targets"] for call in fake.calls()]
    _, text, _ = manager(tmp_path, fake, "repair", *words, "--yes", "--json")

    assert "Left out, not known which version was active: lost: run `gupkg install lost@VERSION`" in " ".join(out.split())
    if others and words == ("--all",):
        assert code == 0 and repaired == [["tool", "single"]] and "single unknown" in " ".join(out.split())
    else:
        assert code == 3 and repaired == [] and "Nothing was repaired" in out
        assert json.loads(text)["ok"] is False and json.loads(text)["exit_code"] == 3 and "lost@VERSION" in json.loads(text)["errors"][0]["message"]


# -- refusals ---------------------------------------------------------------------------


def test_an_elevated_run_from_a_gupkg_tree_that_standard_users_can_change_is_refused(fake: FakeGupkg, tmp_path: Path) -> None:
    """An elevated run trusts only an admin-only gupkg tree (exit 2, before any call); the elevated shell itself is no reason."""
    code, _, err = manager(tmp_path, fake, "update", "--all", "--yes", elevated=True)

    assert code == 2 and "admin-only" in err and fake.calls() == []


def test_an_unreadable_package_list_is_a_failure(fake: FakeGupkg, tmp_path: Path) -> None:
    """If the listing cannot be read (a document the reader refuses) the command fails with exit 3 and says why; nothing is called."""
    fake.respond("list", doc={"garbage": True})

    code, _, err = manager(tmp_path, fake, "update", "--all", "--yes")

    assert code == 3 and "package list could not be read" in err and fake.calls() == []


def test_the_browser_needs_a_terminal(fake: FakeGupkg, tmp_path: Path) -> None:
    """Without a terminal the browser does not start (exit 2) and points to the commands for scripts."""
    code, _, err = manager(tmp_path, fake)

    assert code == 2 and "needs a terminal" in err and "update --all --yes" in err


def test_update_relays_refresh_recipe_to_the_one_call(fake: FakeGupkg, tmp_path: Path) -> None:
    """``update --all --refresh-recipe --yes`` makes one ``gupkg update`` call that carries ``--refresh-recipe``; without it, the call does not."""
    inventory(fake, tmp_path, ("a", "installed"))
    schedule_run(fake, tmp_path, ["a"])
    schedule_run(fake, tmp_path, ["a"])

    manager(tmp_path, fake, "update", "--all", "--yes", "--refresh-recipe")
    manager(tmp_path, fake, "update", "--all", "--yes")

    assert [("--refresh-recipe" in call["options"], call["targets"]) for call in fake.calls()] == [(True, ["a"]), (False, ["a"])]
