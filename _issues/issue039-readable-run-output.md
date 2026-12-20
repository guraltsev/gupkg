# Issue 039: readable run output

Status: design reviewed (round 1, section 10); implemented; implementation reviewed (round 2, section 10b) and fixed.

## 1. Problem

`gupkg manager update --all` on 83 packages printed about 700 lines in which the answer ("what changed, what needs me")
could not be found. Analysis of that output (and of a reproduction on a fake machine, see section 9) found these faults:

1. The output follows the engine's internal steps, not the user's question. The outcome of each package is the last of
   eight equally weighted lines; failures scroll away; nothing gathers them.
2. Facts that are the same for the whole run are repeated per package (the root, the plan's first step, the log path).
3. Plan steps ("look for a new version at the vendor") are printed as if they were events.
4. The structure is false: the vendor query runs outside any phase, so the only phase shown is `Resolve 0.0s`. A real
   update shows `Resolve` to `Finish` twice (look, then switch) and every skipped phase with a header and a line.
5. Engine vocabulary and status codes reach the reader (`tracker`, `recipe from X (the local tracker was not copied from the
   registry)`, `version 26.06 is already known`, `up-to-date`).
6. Meaningless lines: the raw output of `git ls-remote` (`│ 3df22e… HEAD`).
7. Duplicates: the tracker's checksum note (once plain, once prefixed with the package name), `no recipe: …` (plan and
   result), the SHA-256 (Fetch and Verify).
8. Errors do not say where, why or what to do (`Invalid pkg.toml:` without the file, advice for registry authors).
9. The visual hierarchy is inverted: phases are full-width bright rules at column 0, packages are short magenta lines at
   column 0, the package outcome at column 0 looks like the next package.
10. Confirmations put the commands ("`gupkg switch NAME VERSION` goes back") above the package list, and every row says
    `installed`.
11. The closing summary repeats one line per package (83 lines) and then one `Log of X:` line per package (83 more).

## 2. Principles

1. Answer the user's question first; the engine's own story belongs in the log file.
2. Say once what holds for the whole run.
3. Keep "will happen" (plans) out of "did happen" (events).
4. Structure must be true: a phase frames the work it names.
5. Use the user's words; state the user's situation ("up to date, the vendor has 26.06").
6. Every line means something to the reader.
7. An error says where, why and what to do, for the person who sees it.
8. Hierarchy follows logic: the parent is the most prominent and least indented; children are indented under it; nothing
   inside a package starts at column 0. It reads correctly without colour.
9. Weight follows importance: outcomes and failures stand out, routine lines are quiet.
10. The end of the output gathers what needs attention and cannot scroll away.
11. Lists come first, follow-on commands last: a confirmation says what happens, lists the packages, then says what stays and
    which command undoes it, then asks.

## 3. Scope

Every human rendering of a run: the CLI on a terminal (Rich) and redirected (plain text), the `.log` text files, the run
view of `gupkg-tui` and `gupkg-manager`, the console commands of `gupkg-manager`, the confirmations, the closing summary.

Not changed: the machine contracts. The events file, `.jsonl` logs and `--json` documents stay at `api` 3; the changes to
them are additive only (section 6). `--plan` output, `list`, `info` and `status` tables are unchanged.

## 4. Architecture: one layout, several painters

Today four renderers decide independently what is shown and how it is indented: `ConsoleReporter._handle_fancy`,
`PlainFormatter` (redirected console, text logs, `LineReporter`), `gupkg_ui.render.EventRenderer` (run view and manager
console) and two summary builders (`BatchResult.summary`, `summarize_entries`). They have already drifted (`WARNING:` and
`Warning:`, `Package: x (path)` and `Package x`, `ok:` and `✓`).

New: **`gupkg.report.layout`** owns every decision about *what* is shown, *where* (indent) and *as what* (role). It reads
event records in their wire shape (`event_to_dict`), so the CLI (dataclass events) and the UI (records from the events file)
feed it the same thing. It returns `Line(indent, text, role, mark)` values. Painters only paint:

| Painter | Detail | Marks | Colour |
| --- | --- | --- | --- |
| CLI terminal (`ConsoleReporter`, Rich) | brief | Unicode | roles to styles |
| CLI redirected, `LineReporter` | brief | ASCII | none |
| `.log` text files | full | ASCII | none |
| run view and manager console (`EventRenderer`) | brief | Unicode | roles to styles, or monochrome |

One summary builder, **`gupkg.report.summary`**, turns result entries into the closing lines for both the CLI's `RunEnd`
and the UI's verdict.

Roles: `run`, `package`, `phase`, `step`, `add`, `remove`, `ok`, `child` (child-process output), `warning`, `error`,
`hint`, `outcome-ok`, `outcome-failed`, `outcome-skipped`, `verdict-ok`, `verdict-failed`, `note`. Colour is only a
reinforcement: every role is also told by its words or mark.

## 5. Layout rules (brief detail)

Columns: package lines at 0, phase labels at 2 (a 10-character column), step text at 12, notes about a package
(warnings, errors, outcome) at 2.

```text
gupkg update  ·  system root C:\opt  ·  elevated
Warning: registry main could not be synchronised; its copy of 2026-12-19 is used
7zip                      26.06         up to date
ABBYY FineReader          16.0.14.7295  up to date · no update source, only local versions
crystaldiskinfo
  Error: the update recipe C:\opt\crystaldiskinfo\_check_updates\pkg.toml is not valid for gupkg 1.1.19:
    modes: a package is portable or not; publish a separate "<name>-portable" package
    portable: needs modes = ["portable"]
  hint: it was written for an older gupkg. If you did not edit it, delete that _check_updates folder and update again:
    gupkg then uses the registry's recipe.
  ✗ failed
ffmpeg
  Track     + new version 9.2 at the vendor (newest here: 9.1)
  Write     + wrote C:\opt\ffmpeg\9.2
  Fetch     ✓ ffmpeg-9.2.zip  74.0 MiB
  Verify    ✓ SHA-256 418b4c43… verified
  Unpack      unpacking ffmpeg-9.2.zip (zip)
  Prepare   ✓ the finished App is moved into place
  Activate  + current → 9.2
  ✓ updated 9.1 → 9.2
━━ Failed (exit code 3) ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    Failed (1):
      crystaldiskinfo  the update recipe … is not valid for gupkg 1.1.19 (log: C:\opt\crystaldiskinfo\.gupkg\logs\…)
    Updated (1):
      ffmpeg  9.1 → 9.2
    Up to date (2): 7zip, ABBYY FineReader
    Warning: registry main could not be synchronised; its copy of 2026-12-19 is used
    Run log: C:\opt\.gupkg\logs\20261220T140916Z-update.log (each package's log is linked from it)
```

Rules:

1. **Run header**, once: command, `<mode> root <path>` (from a new optional `RunStart.root`; the mode alone when absent),
   `elevated`.
2. **A package is held** until it has something visible to say: a visible step, child-process output, a finished transfer,
   a warning, an error or a question. A package that ends without one prints **one line**: name (padded to 24), version,
   outcome words, and the outcome's note. While it is held, the live line (Rich status on a terminal, the progress line of
   the run view) says `7zip: Track…`. Nothing is shown live in plain text.
3. **A package with something to say** prints its name at column 0 (bold), then its lines, then its outcome at column 2 with
   a mark and words: `✓ updated 9.1 → 9.2`, `✗ failed`, `– skipped`.
4. **Phases** have no rule and no end line. A phase's label is printed in the label column of its first visible line;
   later lines leave the column blank. A phase with no visible line is not shown (skipped phases, `Finish`, an empty
   `Resolve`). A phase that fails without a visible line shows `<Phase>  ✗ failed`.
5. **Steps** carry a mark (`✓` ok, `+` add, `−` remove, two spaces for info). Multi-line text continues at the same column.
   Child-process lines are `│ text`, dim, at column 12.
6. **Detail steps** (the new `Step.kind` value `detail`) are not shown in brief detail; they are in the `.log` file.
7. **Warnings and errors inside a package** are at column 2 with the words `Warning:` and `Error:`; their continuation
   lines and `hint:` at column 4. Outside a package they are at column 0.
8. **Transfers**: a running transfer is live only; a finished one leaves one lasting step line with its size.
9. **The verdict** is the last thing: a rule with `Done` or `Failed (exit code N)`, then the summary (section 7).
10. Volume limits are kept (`MAX_DETAIL_LINES`, line length), and outside text stays literal.

**Full detail** (the `.log` files): everything above plus detail steps, the phase list with times (`Resolve  ✓ 0.0s`,
`Fetch  – skipped`), and the package folder in the header. The log is for diagnosis, so it keeps everything, but with the
same hierarchy.

## 6. Engine and event changes

All additive to the `api` 3 contracts.

| Change | Where | Why |
| --- | --- | --- |
| `Step.kind = "detail"` for steps that only explain (plan steps, the scope line, provenance) | `lookup.py` plan steps, `executor.py` Resolve plan steps, `artifact.py` "SHA-256 of X verified" (Verify says it), the per-package reason step | P3, P6, fault 7 |
| The tracker runs inside a `Track` phase | `lookup.py` | P4 |
| `PackageEnd.result` gains `previous` and `note` (a short phrase: "the vendor has 26.06", "no update source, only local versions") | `lifecycle._run_one`, `lookup._nothing_new` | one-line outcome |
| The tracker's notes are emitted once (the tracker emits them; `lookup` no longer emits a prefixed copy) | `lookup.py` | fault 7 |
| `git ls-remote` output is not streamed; the check is a detail step | `registrysource.py` | P6 |
| An invalid local tracker names its file, the gupkg version, and the way out | `lookup._tracker` | P7 |
| `RunStart.root` (optional) | `report/session.py`, `cli.py` | header |
| Status words come from one table (`up-to-date` → `up to date`, `prepared` → `downloaded, not switched`, …) | `report/summary.py` | P5 |

## 7. The closing summary

One builder for the CLI and the UI programs. Groups in this order, each with a count, each omitted when empty:

1. **Failed** and refused: one line per package with the first line of the reason and its log.
2. **Skipped** (stopped, not confirmed, in use): one line per package with the reason.
3. **Changed** (updated, installed, switched, repaired, uninstalled, downloaded): one line per package with
   `previous → version`.
4. **Unchanged** (up to date, healthy, update available …): names only, wrapped, under the status word.
5. Run-level warnings, repeated in one line each.
6. `Run log: <path>`; package logs are linked from the run log and named only for failed packages.

A single-package run keeps the same shape (it is short anyway).

## 8. Confirmations

What happens, the list, then consequences and commands, then the question:

```text
Update 83 packages: ask each vendor for a newer version, download it and switch to it.
  Package                   Installed
  7zip                      26.06
  …
Old versions stay; `gupkg switch NAME VERSION` (s in the package view) goes back to one.
Update 83 packages? [y/N]
```

The same order for the manager's `verify --fix`, `repair`, `install`, `uninstall` confirmations and the TUI dialogs
(they show the same lines).

## 9. Verification

- A demo world on `FakeSystem` (scratch, not committed) runs a real `gupkg update` over six packages (up to date, no
  recipe, invalid recipe, vendor down, vendor update, local update) and renders it through every painter; the before and
  after renderings are compared and shown.
- Owner tests in `tests/report` (layout rules, summary, painters) and `tests/ui` (run view wiring); old tests that assert
  the old layout are updated, not duplicated.
- `_scripts\test.cmd`, then `--process`.

## 10. Decisions after review round 1

The adversarial review (17 findings) changed the design. Where this section and sections 4 to 8 disagree, this section
holds.

1. **No package is held back on a console, and nothing is drawn live on the CLI.** A Rich status spinner would swallow the
   CLI's inline `[y/N]` questions (they are written to standard error while a Live display redirects it), and a held
   package hides which package a hung or killed run was in. Instead the package **name is written at once, without a line
   end**. If the package ends without anything else to show, its outcome is written on the same line (one line per quiet
   package). Anything else ends the open line first: a step, child output, a warning or error (also when it goes to
   standard error), a question. A killed run therefore leaves the name of the package it was in.
2. **The run view holds** (it has a live line and asks questions in dialogs): a quiet package is one line written at its
   end, and the live line says `7zip: Track…` meanwhile. A held package is closed as `name  ✗ did not finish (see its log)`
   on `run_start`, `package_start`, `run_end`, an unreadable record and at the end of each call. Sinks declare whether they
   have a live line (`Sink.live`); `ConsoleSink` (the manager's console commands) uses the open-line form of point 1.
3. **Problems on standard error carry the package name** (`crystaldiskinfo: ERROR: …`), and the open line on standard
   output is ended and flushed before they are written.
4. **The CLI keeps `WARNING:` and `ERROR:`** (README documents them for scripts); the UI programs keep `Warning:` and
   `Error:` (style guide). This existing inconsistency is recorded, not changed.
5. **Marks.** Unicode on a terminal: `✓ + − ✗ – │ →`. ASCII on every stream that is not a terminal and in `.log` files,
   for the CLI and the manager alike: `ok + - x - | ->`, each padded to two columns. Outcome lines of a package that
   showed detail repeat the package name, so `findstr` finds a named line.
6. **The invalid-recipe hint** offers "delete the folder; the registry's recipe is then used" only when the package
   follows a registry that has a recipe and the local one was never copied from it; otherwise it says to fix the file
   (`gupkg pkg check <folder>`). It never guesses the cause.
7. **Detail steps.** Only the scope line and the copy line of the executor's Resolve, the update look's plan steps, the
   "SHA-256 of X verified" line of Fetch, and the steps that restate a quiet outcome (`X is up to date`, the look's reason,
   `already written here`, `--check-only`'s `available`) become `detail`. The `a -> b` line and the effect notes stay
   visible. The kind changes where the step is emitted, never in `PlanStep` (`--plan` is unchanged). An unknown kind is
   shown as `info`.
8. **Git output** of the registry check and of vendor git trackers is not streamed (it is data, not progress);
   `git fetch` and `checkout` of a git source still are.
9. **Step texts lose their `name:` prefix** where the package header already names it (`lookup.py` steps); warnings,
   errors and results keep it.
10. **One outcome table** maps `(ok, status, error code)` to a group and words, used by the summary, the run view's status
    line (`outcome_words`) and the one-line outcomes. Groups: Failed; Needs repair (`unhealthy`); Not done (refused,
    skipped, stopped, in use, not confirmed: with the reason); Changed (updated, installed, switched, repaired,
    uninstalled, cleaned: `previous → version`); Downloaded, not switched (`prepared`); Unchanged by word (up to date,
    healthy, update available, not installed …).
11. **Warnings are gathered**: the summary has a "Warnings" group, one line per package with its first warning and a count
    of the rest, plus the run-level warnings. The text "without a checksum" is kept, because `outcome_words` counts it.
12. **One summary builder** (`gupkg.report.summary`) takes result entries and run-level warnings; it replaces
    `BatchResult.summary`, `summarize_entries` and `closing_text`'s lines. Results gain an additive `note` (the short
    reason of a quiet or failed outcome). Package logs are named only for failed packages; the run log links the rest.
13. **The run log's link lines and failure reasons** go through the layout (full detail), and a failed package's
    `PackageEnd` carries the first line of its error as `note`.
14. **Width.** A one-line outcome is `name` padded to 24, `version` padded to 14, then words; a longer name or version
    pushes the rest right. Rich painters wrap with a hanging indent (continuation lines start under the text, never at
    column 0) and fold long paths instead of cutting them.
15. **Header**: `gupkg <command>  ·  <scope text>  ·  elevated`, where the scope text is the existing
    `<mode> root <path> (<settings source>)` (new optional `RunStart.scope`). The run view drops its `▶ label` line,
    which repeated it.
16. Phase labels count per `PhaseStart` (an update runs Resolve to Finish twice in one package scope). The detail limit
    applies to the run view only and counts only shown lines. Ctrl+C ends the package with the note `interrupted`.
17. Verification adds Textual pilot renders of the run view at 80x24 and 200x50 with the hint and status lines, and the
    documentation listed by the review (README output section, rehaul design 14.1 to 14.2, TUI style guide, `Step` docs)
    is updated in the same change.

## 10b. Decisions after review round 2 (of the implementation)

The second review (11 findings, 9 reproduced) led to these changes. Where they disagree with section 10, they hold.

1. **A step is never cut short.** A plan of several packages is one step; its lines were cut at 50. Now every line is kept
   (each cut at the line limit), up to 5,000 lines with a count of the rest.
2. **An unreadable record no longer closes the open package** (amends 10.2): the warning is shown under it and the package
   goes on to its real outcome. A `package_end` whose start was not seen still shows its outcome under the name it gives.
3. **A joined outcome on a terminal is drawn again from column 0** as one whole line, so it wraps under its own text; the
   plain path is unchanged.
4. **Confirmation notes stay in view.** The console prints the note (what stays, how to undo it) after the list, next to
   the question; the dialog, whose question is at the top and whose list scrolls, pins it under the question (`Note`).
5. **Problem lines are named whenever the two streams are not the same terminal** (amends 10.3: before, only when standard
   error itself was redirected). Because they are named there, and the summary names the package of every warning, the
   vendor-fallback warning loses its `name:` prefix (amends 10.9).
6. **Effect lines carry no sign in their text** in the plan and the executor alike: the step's kind draws `+` or `−`; an
   update says `updated`, an unchanged one `unchanged`, a removal `stale, removed`. This changes `--plan` text and the
   plan document's step texts (amends 10.7); README says so.
7. **The invalid-recipe hint never states a cause** (amends 10.6): it says to fix the file (path quoted for `gupkg pkg
   check`), or, *if you did not write or edit it*, to move the folder out of the package's folder and update again, which
   copies the registry's recipe (reproduced: the next update copies it back).
8. Smaller: the ASCII fallback of a terminal goes on from the line that failed; the manager console draws Unicode only with
   colour (as the CLI); a call that fails before its own header is named by its label; the run view keeps room for its
   scroll bar from the first line.

## 11. Out of scope (reported, not fixed here)

- A package whose folder is absent has its events dropped from the run log (`logfile.py`, `log: False`); its one-line
  outcome then has no reason. Predates this change.

- The local tracker is never refreshed from the registry when the install record has no recorded tracker hash
  (`catalog.tracker_sync` "keep"), which is why crystaldiskinfo's recipe went stale. Its error now says what to do.
