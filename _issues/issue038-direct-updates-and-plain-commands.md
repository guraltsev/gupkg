# Issue 038: Direct updates from the vendor, one `update` command, and plain words in the manager

Date: 2026-12-16
Priority: High
Builds on: issue 031 (registry 2), issue 030 (gupkg-manager program), `_docs/rehaul_design.md` §9.1 (checksums)

> **Status:** Implemented in gupkg 1.1.18 (2026-12-19): phases 1–5 are done; the registry's launchers were regenerated from
> the new templates. The note was accepted on 2026-12-16, including the proposed answers to Q1–Q4. The inconsistency in §6
> (the run log of a user-mode run in `C:\opt\.gupkg\logs`) was not part of this work and was not rechecked.

## 1. Objective

The owner's requirements and decisions, 2026-12-16:

1. **Updates come straight from the vendor.** gupkg should not wait for the registry to pin a version.
2. **The registry is a book of recipes.** By default an update uses the registry's recipe (its tracker) to ask the vendor for
   the newest version. When the registry cannot be reached, it uses the copy of the recipe kept in the package folder.
3. **A download with no checksum is installed and recorded as unverified.** A setting in `settings.toml` can change this
   to `ask` or `refuse`.
4. **A hash belongs to one version.** When the tracker reports a new version, no older hash applies to it: if nothing else
   vouches for it, it is an unchecked download (rule 3). When the version has **not** changed but the file's hash has, gupkg
   refuses and complains loudly.
5. **One `update` command looks, downloads, verifies and switches.** `--check-only` only reports and `--download-only`
   prepares without switching. The health check is renamed (`verify`), so "check" no longer means two things.
6. **Three programs stay** (`gupkg`, `gupkg-tui`, `gupkg-manager`). `gupkg-manager` gets a full command line that mirrors
   its screen, the way package managers usually work: one command per action, the same words as the screen keys, and an
   overview command.
7. **The registry's pinned versions vouch for hashes only.** When the registry pins the same version the vendor offers,
   the registry's SHA-256 verifies the download. There is no longer a "registry or upstream" choice, and no question when
   they differ.
8. **The manager says what each action does.** Today the owner cannot tell from the screen what "check" or "update all"
   means.

## 2. State today (gupkg 1.1.17, checked read-only on 2026-12-16)

- `check_updates.sources` defaults to `registry`. The tracker runs only with `--check-upstream`, or when the registry pins
  nothing. On the owner's machine the setting is at its default, so every check asks only the registry.
- `check-updates` finds a version, writes it and by default downloads and unpacks it, but never activates it. `update`
  activates the newest version that is already known and never runs a tracker, so `gupkg update X` can say "up to date"
  while the vendor has a newer release.
- `gupkg check` (the manager's `h`, `gupkg-manager check`) is a health check, unrelated to `check-updates` (`c`).
- All 110 registry packages have a tracker. 61 use the `github` provider. 43 trackers declare a checksum source; the
  others give no SHA-256 for a version they discover.
- A tracker can never carry a fixed hash. `render_pinned` drops `[source.checksum]` and writes `sha256` only from a checksum
  the tracker discovered (`src/gupkg/model/manifest.py`, `render_pinned`). Hashes are already per version; the address is
  what can be shared between versions.
- Example of the stale-hash failure (**hypothesis, not reproduced yet**): `autoruns` downloads the unversioned
  `https://download.sysinternals.com/files/Autoruns.zip`. The registry pins `20260617` with the hash of that day's file.
  Once Sysinternals replaces the file, every download of `20260617` (install, update to the pin, repair of a lost `App`)
  fails with a fatal mismatch.
- The recipe already has a local copy: `<package>\_check_updates\`. It is copied from the followed registry and refreshed
  while unedited; once edited it is kept (`TrackerSync` `keep`, `src/gupkg/catalog/catalog.py`). A failed registry sync
  already falls back to the cached registry with a warning.
- The checksum policy for missing hashes exists only for the manager: `[manager] checksum_missing = ask | refuse | skip`
  (`src/gupkg/model/manager_policy.py`). The command line refuses unless `--skip-checksum` is given. Receipts record
  `skipped-cli`, `skipped-setting` or `user-approved`.
- `gupkg-manager`'s command line has `check-updates`, `update`, `repair` and `check`, each with a mandatory `--all`, and
  nothing that prints an overview.

## 3. Design

### 3.1 `update`

`gupkg update <name>...` (and `gupkg-manager update <names>|--all`) runs these steps for each package:

1. **Recipe.** Synchronise the registry once per run. Offline, use the cached registry; with no cache, or for a package
   whose recipe was edited locally, use `<package>\_check_updates\`. The run states which recipe it used.
2. **Ask the vendor.** Run the tracker. Compare its version with the installed version and the local version directories.
3. **Pick the version to install**: the newest of the vendor's version and any newer local version that is already prepared
   (one left by `--download-only`, or a manually added version directory).
4. **Write and prepare** the version directory, as `check-updates` does today, applying the hash rules of §3.2.
5. **Switch** `current` and integrate, as `update` does today. The old version stays and `switch` rolls back.

Variants:

- `--check-only` runs steps 1–3, reports what is newer and writes nothing (status `update-available` or `up-to-date`).
- `--download-only` runs steps 1–4 and never switches. This is today's `check-updates`, kept for overnight preparation.
- A package with no recipe (authored locally, shipped) only takes step 3 with local versions. The output says "no recipe:
  only local versions are considered".
- If the vendor cannot be reached or the tracker fails, and the registry pins a version newer than the installed one, that version is
  installed (verified by the registry's hash) with a warning that names the tracker's error. Otherwise the package fails with the
  tracker's error (Q1).

`install` is unchanged except that, like `update`, it uses the hash rules of §3.2.

### 3.2 Hashes and unchecked downloads

For the version \(V\) that is about to be downloaded, the **known hashes** are those that name \(V\) itself: the
checksum the tracker discovered for \(V\), the registry's pin of \(V\), and the `sha256` of an existing local version
directory \(V\). No hash of any other version is ever used.

| Situation | Result |
| --- | --- |
| At least one known hash, and the download matches it | Verified. The receipt names the source of the hash. |
| Two known hashes disagree, or the download matches none | **Refused, loudly**: "the vendor changed the file of version \(V\) without changing its version". Nothing is installed. Exit code 3, error code `checksum-changed`. |
| No known hash | Unchecked: the setting `checksum.missing` decides. |

`checksum.missing` is a root setting (schema 5) that applies to `gupkg`, `gupkg-tui` and `gupkg-manager` alike:

- `install` (default): install and record it as unverified, with the observed SHA-256 and reason `setting`.
  `gupkg verify`, `list` and the manager show it as unverified.
- `ask`: ask once per package at a terminal. With no terminal (schedules, `--no-input`) it acts as `refuse` and reports the
  package as skipped.
- `refuse`: never install it. `--skip-checksum` still overrides for one call.

What stays as today: an unchecked download is allowed over `https://` only, never for a vendor installer, and a malformed
declared hash is never skippable.

A repair or reinstall of an old version whose file has since been replaced hits the "matches none" row. The message adds:
"this version can no longer be downloaded; run `gupkg update <name>` to get the vendor's current version".

For an unversioned address, the tracker's version (a file date for `last_modified`, a redirect target, and so on) is what
detects a replaced file. That is why the rule is keyed on the version and not on the address.

### 3.3 The registry

- It provides recipes and package definitions for first installs, and vouches for the hashes of the versions it pins (§3.2).
- `check_updates.sources`, `--check-registry` and `--check-upstream` go away, along with the question asked when registry and
  upstream offer different versions.
- `registry sync` stays as an explicit command. `update` and `install` synchronise automatically, once per run.
- `link` / `unlink` stay as advanced command-line commands for following another registry entry, and are removed from the
  manager's screen and key hints. Messages say "recipe from `main/firefox`", not "follows".

### 3.4 Commands

| Today | After |
| --- | --- |
| `gupkg check-updates X` | `gupkg update X --download-only` (prepare), or `gupkg update X --check-only` (report) |
| `gupkg update X` (activate known only) | `gupkg update X` (look, download, verify, switch) |
| `gupkg check [X] [--fix]` | `gupkg verify [X] [--fix]` |
| `gupkg-manager check-updates --all` | `gupkg-manager update --all --check-only` / `--download-only` |
| `gupkg-manager check --all` | `gupkg-manager verify --all [--fix]` |
| `--check-registry`, `--check-upstream`, `check_updates.sources` | removed (§3.3) |
| `[manager] checksum_missing` | `checksum.missing` (§3.2) |

The machine interface becomes `"api": 3`. The removed spellings are not aliases: each is a usage error (exit 2) that prints
the new spelling (Q2). `gupkg` keeps its rule of no `--all`:
batches belong to `gupkg-manager`.

### 3.5 `gupkg-manager` on the command line

The commands mirror the screen, use the same words as its keys, and work on named packages or `--all`. A batch shows its
plan and asks once, as `update --all` does today.

```text
gupkg-manager                                  open the screen (unchanged)
gupkg-manager status [--json]                  one line per package: installed, newest available, health, recipe source
gupkg-manager update  <names>|--all [--check-only|--download-only] [--yes]
gupkg-manager verify  <names>|--all [--fix] [--yes]
gupkg-manager repair  <names>|--all [--yes]
gupkg-manager install <names> [--yes]          from the registry
gupkg-manager uninstall <names> [--purge] [--yes]
gupkg-manager sync                             refresh the registry's recipes
```

`status` reports only what is known locally plus the cached registry. It never contacts a vendor (that is
`update --all --check-only`).

### 3.6 Plain words on the screen

The screens follow `_docs/tui_style_guide.md`, plus these rules:

- Every key in the hint line has a verb that says what changes: `u Update (look + install)`, `U Update all`, `v Verify`,
  `c Look for updates (changes nothing)`.
- `?` lists every key with one sentence on what it does and what it changes.
- Before any action that changes something, a confirmation states in plain words what will happen to how many packages,
  what stays (old versions), and how to undo it. For example: "Look for new versions of 12 packages at their vendors,
  download them and switch to them. Old versions stay; `s` switches back."
- After every action the status line says what happened: updated, already current, refused (and why), unverified.
- Package statuses use words a user would use: `update available`, `up to date`, `unverified`, `needs repair`.

## 4. Questions for the owner (answered 2026-12-16: every proposal accepted)

- **Q1. Vendor unreachable.** If the tracker fails but the registry pins a newer, hashed version, should `update` install the
  registry's version? *Proposed: yes, with a warning that names the tracker's error.*
- **Q2. Removed spellings.** `check-updates`, `check`, `--check-registry` and `--check-upstream` will break scheduled tasks.
  The project's rule is no aliases. *Proposed: no aliases, but a usage error (exit 2) that prints the new spelling.*
- **Q3. `gupkg update gupkg`.** Self-update follows the same flow, under the rules for self-update and activation
  (AGENTS.md rule 6). *Proposed: no change in what is safe today; only the source of the version changes.*
- **Q4. Settings migration.** Schema 5 removes two keys. *Proposed: refuse schema 4 with a message that names the change,
  as the 3 → 4 step did.*

## 5. Phases

Each phase ends with the area's tests and a walk of the affected workflows on an installed layout (AGENTS.md rule 12).

1. **Hash rules and `checksum.missing`** (§3.2): the known-hash collection, `checksum-changed` and the setting (schema 5).
   Reproduce the autoruns failure first.
2. **`update` flow** (§3.1, §3.3): merge check and activate; recipe fallback; remove sources and the choice question.
3. **Command line** (§3.4): `verify`, flags, removed spellings, `"api": 3`.
4. **`gupkg-manager`** (§3.5, §3.6): command line and screen wording, shown with rendered screens (rule 8).
5. **Docs**: README, getting started, cookbook, operations, troubleshooting, `--help`.

## 6. Inconsistencies found while writing this

- From a normal shell, with the `gupkg` on `PATH` installed in `C:\opt`, a run that involves no package in the user root
  tries to write its run log to `C:\opt\.gupkg\logs` and warns `Permission denied`. Seen with
  `gupkg check-updates ripgrep --check-upstream --plan` (ripgrep is not in the user root). The README says such a run logs in
  the root of the installed gupkg, which a user-mode run cannot write.
