# gupkg

**Install and update Windows programs from a small text file, with nothing hidden.**

`gupkg` manages self-contained applications that live in ordinary folders. You
describe a program once in a short `pkg.toml`; `gupkg` downloads and verifies
it, then creates the Start Menu shortcuts, environment variables, PATH entries,
and command-line wrappers it needs. Every version stays side by side, updates
are staged before they switch over, and any command can be repeated safely to
repair a machine.

```bat
gupkg install pandoc                   :: download, verify, install, wire up Windows
gupkg update pandoc --check-only       :: ask the vendor whether there is a newer release; change nothing
gupkg update pandoc                    :: ask the vendor, download and verify the new release, switch to it; the old one stays
gupkg switch pandoc 3.6.1              :: roll back
gupkg-manager update --all --yes       :: the same for every package you manage (the separate manager program)
```

**Why use it**

- **Minimal friction.** One folder per program, one readable file per folder.
  No installers to click through, no registry archaeology.
- **Safe by construction.** Every SHA-256 that names a version is checked, and a vendor that
  replaced a file without changing its version is refused loudly. A download that nothing
  vouches for is installed and recorded as unverified, or asked about, or refused, as the
  setting `checksum.missing` says. Every version is built in a separate folder; the working
  version is never modified in place. A failed update changes nothing.
- **Repairable.** `install` re-applies shortcuts, PATH, and wrappers without
  re-downloading. `verify` finds drift and `verify --fix` repairs it.
- **Built for administration.** `--plan` shows what a call would do, `--yes` and
  `--no-input` for unattended runs, stable exit codes, and `--json` for
  scripts. A failing package never blocks the others.
- **Transparent.** Plain files and folders, an NTFS junction, standard
  registry values. Nothing runs in the background.

## Documentation

| I want to... | Read |
| --- | --- |
| Install my first program in five minutes | [Getting started](_docs/getting_started.md) |
| Do a specific task (nightly updates, rollback, CI checks, ...) | [Cookbook](_docs/cookbook.md) |
| Fix an error message | [Troubleshooting](_docs/troubleshooting.md) |
| Run gupkg for many machines: settings, registries, schedules, recovery | [Operations guide](_docs/operations.md) |
| Look up every `pkg.toml` field | [`pkg.toml` reference](#pkgtoml-reference-format-2) below |
| Look up every command and option | `gupkg --help` and `gupkg <command> --help`, or [Commands and options](#commands-and-options) below |
| Understand or change the code | [Development guide](_docs/development_guide.md) |

Requires Windows. gupkg ships as one self-contained release ZIP that includes its
own Python, so no Python needs to be installed (and none is ever used besides
the bundled one). Git is needed only for Git-based packages; network access only
when a package contacts its source.

## Installing gupkg

`gupkg` is a self-contained tool that is deployed as a folder; it is not distributed as a
package on a Python package index. Pick the route that fits:

- **Bootstrap script (recommended).** Download `gupkg-bootstrap.cmd` from this
  repository and run it. If `gupkg-bootstrap.ps1` is not beside it, the command
  shows the address and asks before downloading the script from the official
  repository (set `GUPKG_BOOTSTRAP_YES=1` to skip the question, or
  `GUPKG_BOOTSTRAP_URL` to use another address):

  ```bat
  gupkg-bootstrap.cmd                  :: auto: all users if elevated, otherwise just you
  gupkg-bootstrap.cmd -Scope user      :: just you (refused from an elevated shell: gupkg never acts on your folders as administrator)
  gupkg-bootstrap.cmd -Scope system    :: all users (needs an elevated shell)
  ```

  The script is thin: it downloads the newest release ZIP
  (`gupkg-<version>-win-amd64.zip`, which `RELEASES.md` lists with its SHA-256),
  checks the download against that digest, unpacks it and runs the
  `install.cmd` of the version directory it holds. That launcher starts the gupkg
  bundled in the ZIP, which installs the `gupkg` package like any other: it copies
  the bundled tree into `App` (checking every file against `MANIFEST.sha256`; a
  modified, missing or extra file stops the install), creates `current`, the
  `gupkg`, `gupkg-tui` and `gupkg-manager` commands, their `PATH` entry and the
  Start Menu entry, and writes the root data folder `<root>\.gupkg\` with the
  one-line file `gupkg-location` through which the package launchers of that
  root find the installed gupkg. In user scope the ZIP is unpacked to a staging folder and the
  result is `%USERPROFILE%\opt\gupkg\<version>`. In system scope the script
  creates `C:\opt` owned by Administrators and writable by nobody else (it refuses
  an existing `C:\opt` that is not like that), unpacks straight into it and runs
  `C:\opt\gupkg\<version>\install.cmd` elevated, which first checks that
  everything it will run is admin-only. It is safe to repeat. The only downloads are `RELEASES.md` and
  the ZIP. Use `-Source` with a ZIP (URL or path) and `-Sha256` to install a vetted
  release from your own share, or the distribution of another program in user
  scope (that installs only that program, never gupkg); `-SkipInstall` only
  verifies and unpacks. Nothing needs to be installed first: the ZIP carries its
  own Python, the locked dependencies and the native launchers.

  A ZIP downloaded with a browser (and extracted with Explorer) has the Mark of
  the Web on every file, so Windows asks before it runs the first `install.cmd`
  ("Open File - Security Warning"): click Run, or tick Unblock in the ZIP's
  Properties before extracting it. Files that gupkg copies into a root carry no
  mark, so later launchers do not ask. See the
  [troubleshooting guide](_docs/troubleshooting.md#a-security-warning-when-running-installcmd-or-smartscreen-and-smart-app-control).
- **Release ZIP by hand.** The ZIP built by `tools\build_standalone.py` (and
  attached to each GitHub release) is the only distribution. Give it to the
  bootstrap script as `-Source`, or unzip it and run
  `gupkg\<version>\install.cmd`: with no installed gupkg in reach, the launcher
  runs the gupkg bundled beside it. Every distribution made with
  `gupkg pkg export` installs the same way, and installs only its program.
- **From a source checkout (development).** `src\gupkg.cmd install PATH` runs
  on the Python committed at `src\gupkg\python`, like every other launch: no
  system Python, `PATH` lookup or download is ever used. Fetching or refreshing
  that runtime, updating the locked dependencies and building the release ZIP
  are maintainer tasks that live in `tools\` and `_scripts\` (see the
  [development guide](_docs/development_guide.md)); none of them ships.

If a release is damaged or its Python is missing, gupkg does not repair it at
run time. The fix is always the same: install the release ZIP again
(`gupkg-bootstrap.cmd`).

Then open a new terminal and check it with `gupkg --version`. The [operations guide](_docs/operations.md)
covers release build inputs, manager setup, the registry, and recovery commands,
and [Getting started](_docs/getting_started.md) installs a first program.

## What gupkg manages

`gupkg` manages self-contained Windows applications that live on disk rather than in a central package store. A package
author puts an application's files, its version number (the folder name) and a small `pkg.toml` in one directory. From that
definition, `gupkg` makes the application available to Windows: Start Menu shortcuts, environment variables, `PATH`
entries and command-line shims. It can fetch the application's files when they are not present, and it finds, downloads
and prepares new versions when you ask it to.

The model is repair-friendly: running `install` again re-applies the declared Windows integration without downloading an
application whose files are already there, and `verify` finds what drifted.

## At a glance

- Windows only. The release ZIP carries its own Python; nothing else needs to be installed.
- **One scope per run.** A run works in one *scope*: a mode and one root. The mode is that of the process: an elevated
  shell is `system` (all users, `C:\opt`), any other shell is `user` (`%USERPROFILE%\opt`). There is no mode option and no
  setting that selects one, and gupkg never starts an elevated copy of itself: to manage system packages, start gupkg or
  `gupkg-manager` from an administrator shell (or the Start Menu entry "gupkg manager (administrator)"). `--root DIR`
  chooses another root of the same mode. A package says which modes it allows (`modes`). That a package is **portable**
  is another matter: it keeps its settings beside itself, and gupkg keeps them across updates (`[portable]`), in either mode.
- **Format 2 `pkg.toml`.** One `[source]` per version, a separate `[track]` table in a tracker folder, built-in services
  instead of scripts (version discovery, unpacking, checksum discovery, post-unpack steps), and `snake_case` everywhere.
- **One `update`.** `update NAME` asks the package's vendor (through its recipe, the tracker), writes the new version as a
  pinned directory, downloads and verifies it, and switches to it. `--check-only` only reports, `--download-only` prepares and
  switches nothing. The old version stays, and `switch` goes back to it.
- **Checksums.** Every hash that names the version being downloaded is checked: the one the vendor publishes, the registry's
  pin and the local version's `pkg.toml`. If they disagree, or the download matches none, the install is refused with
  `checksum-changed`. A download that nothing vouches for follows `checksum.missing` (`install`, the default, records it as
  unverified; `ask`; `refuse`). A plain `http://` download and a vendor installer are never installed unverified.
- **One command line, three programs.** `gupkg` (no screens, no `--all`), `gupkg-tui` (one package) and `gupkg-manager`
  (every package, batches, schedules); the last two only ever call `gupkg`.
- Everything gupkg owns lives in the root: settings, logs, state, the registry cache and `gupkg-location` are in
  `<root>\.gupkg\`; nothing is written to `AppData` or `ProgramData`, and the Windows registry is only ever written to.

## On-disk layout

A root (the run's root; each mode has its own) holds package folders. A package folder holds immutable **version directories** and a
`current` junction that points to the active one:

```text
<root>\                                # C:\opt or %USERPROFILE%\opt
  .gupkg\                              # root data: settings.toml, state.toml, logs\, registry\, gupkg-location
  <name>\                              # the package folder: its name is the package's identity
    current\                           # NTFS junction to the active version
    _check_updates\                    # optional tracker (never installed): pkg.toml with [track], pkg.local\, support files
    1.2.3\                             # a pinned version directory
      pkg.toml
      App\                             # the payload: the files that run (empty or absent until populated)
      src\                             # optional: what App can be made from; an installation never copies it
        App.7z                         # instead of App: the files of an old version, packed (`gupkg pkg pack`)
      App.files                        # the size, time and SHA-256 of every file of App, written by gupkg
      pkg.local\                       # optional trusted hook modules and populate scripts
      install.cmd, manage.cmd         # package launchers (double-click installs / opens this version)
      gupkg\                           # optional: a bundled gupkg (bundled mode)
    1.2.4\                             # pinned, not populated yet: status "available"
    data\                              # persistent state: what `persist` names (portable packages, `gupkg pkg persist`)
    .gupkg\                            # package.toml (install record), logs\, locks\, work\, state\   (each <version>\App.info records how its App was built)
```

A **version directory** is any child of the package folder that is not reserved and contains a `pkg.toml`; the folder name
is the version (any valid folder name: `1.2.3`, `2024-05`, `nightly`; text after the first `.local.` is a local revision).
Versions order by dotted segments, numbers numerically and text alphabetically, and a version without a local revision
sorts before the same version with one. Reserved names are `current`, `_check_updates`, `data` and anything starting with
`.` or `_` (0.17's `_bootstrap` is just such a reserved name now). The package name is the folder name; a version's number
is never repeated inside `pkg.toml`. Population is atomic: `App` is built in `.gupkg\work` and renamed into place, and
`current` is switched only after a successful population. Old versions stay until `gupkg cleanup` is run.

`App` is the payload, and gupkg never invents a layout in it. Shortcuts, `PATH` entries, environment values and shims
normally point at files beneath `App`. How `App` is filled is the version's `[source]` (see below): **downloaded**
(recoverable at any time), **script-populated**, or **shipped** (already in the folder; gupkg never drops or replaces it,
and `uninstall --purge` is the only thing that deletes it). Every install records the SHA-256 of every file of `App` in the
receipt, and `gupkg verify` reports modified, missing and extra files.

You may give `gupkg` a package name, a version directory, a package folder or its `current` junction. A package folder
without `current` is accepted when it holds exactly one version.

**Package launchers.** Each version directory holds `install.cmd` and `manage.cmd` (a tracker folder holds
`check-updates.cmd`, which runs `gupkg update NAME --download-only`), so that a double-click works without gupkg on `PATH`. A launcher runs the first gupkg it finds, in this
order: the gupkg bundled in its own version directory (`gupkg\`); the folder named by the one-line file
`<root>\.gupkg\gupkg-location` (written when the `gupkg` package is installed into the root, removed when it is uninstalled,
and ignored when it is missing, empty or names a folder without `gupkg.cmd`); `gupkg.cmd` or `gupkg.exe` on the `PATH` of the
process. Run elevated, a launcher first checks that everything it will run (the version directory, the package folder, the root,
`.gupkg\gupkg-location`, and the whole gupkg tree it selected) is writable by Administrators and SYSTEM only, takes only
`PATH` entries whose folder passes that check (it never reads the registry), and otherwise refuses. A gupkg that cannot handle the
package (exit code 6) makes the launcher try the next one.

## Commands and options

One grammar serves people, scripts and the UI programs. Options go **after** the command; the only options
before it are `--version`, `--help`, `--settings PATH`, `--root DIR` and `--sandbox DIR`. A target is a package name
(`firefox`, `firefox@135.0`, `main/firefox`) or a path (anything with a `\` or `/`, or starting with
`.`). A target never names a mode (a `user:` or `system:` prefix is refused): the mode is that of the process. Several targets in one call run one after another and the run continues past a failure. The command line has
no `--all` and no interactive screen: `gupkg-manager` is the program for batches and interactive use.

```text
gupkg install  <target>... [--from SOURCE] [--skip-checksum] [--refresh | --refresh-definition [--discard-edits]] [--yes] [--allow-downgrade] [--allow-other-broken-versions]
gupkg update   <target>... [--from SOURCE] [--check-only | --download-only] [--refresh-recipe] [--skip-checksum] [--yes] [--allow-downgrade] [--allow-other-broken-versions]
                                                        ask the vendor, download and verify the new version, switch to it
gupkg switch   <target> <version>                       activate another local version (rollback)
gupkg uninstall <target>... [--purge] [--yes]           remove the integration; --purge also deletes the package folder and its data
gupkg verify   [<target>...] [--fix] [--files] [--against [FILE]]
                                                        drift, changed files of App, registry fingerprint, unverified installs
gupkg list     [--installed|--available|--outdated|--broken|--local] [--details] [--names]
gupkg info     <target>...
gupkg search   <query> [--registry R] [--offline]
gupkg cleanup  [<target>...] [--keep N] [--bundled]     old Apps, receipts, work folders, registry trees, logs (only when asked)
gupkg link     <target> [<source>[/<name>]] [--unlink]  new versions from one source only, from all again, or by no recipe but its own
gupkg source list|status|sync|add|set|move|rename|remove   the places that packages come from (see Sources)
gupkg logs     [<target>] [--open | --path]
gupkg shell                                             the PATH line of a root with integrate = "none"
gupkg registry sync|status|list|add|remove              the repositories among the sources, as older versions call them
gupkg settings show|path|init|set KEY VALUE
gupkg pkg new|adopt|check|pack|log|accept|persist|pin|launchers|bundle|export
gupkg self status|repair|update [--check-only | --download-only]
gupkg tui <target> | gupkg manager ...     start gupkg-tui, gupkg-manager of this gupkg
```

`gupkg update NAME` runs these steps for each package:

1. **Recipe.** The registries are synchronised once per run (offline, the last synchronised copy is used, with a warning).
   The recipe is the registry entry's tracker, or the package's own `_check_updates` folder when no registry has one or it
   was edited locally. The result says which (`recipe from main/firefox`). The registry's recipe is copied into the
   package, and the install record keeps its hash: while the copy is unedited it follows the registry's changes. A copy
   that was edited, or that gupkg did not record (an older gupkg did not), is kept; when it differs from the registry's,
   the run warns and names `gupkg update NAME --refresh-recipe`, which replaces it with the registry's and saves the old
   one in `<root>\<name>\.gupkg\recipes\`. `gupkg-manager update --all --refresh-recipe` does it for every package.
2. **Ask the vendor.** The tracker runs and its version is compared with the installed one and the local version directories.
3. **Pick** the newest of the vendor's version (without a recipe, the registry's newest version), the packed versions in the folder sources (see Sources) and any newer local version that is already prepared (one left by
   `--download-only`, or a version directory you added by hand).
4. **Write and prepare** the version directory (`<root>\<name>\<version>\`): download, verify (see Checksums) and unpack.
5. **Switch** `current` and re-apply the integration. The old version stays; `gupkg switch NAME OLD` goes back.

`--check-only` stops after step 3 and writes nothing (status `update-available` or `up-to-date`). `--download-only` stops
after step 4 (status `prepared`); a later `gupkg update NAME` switches to the prepared version. A package with no recipe
has no vendor to ask: it takes the highest of the local versions, those that the registry has of it and those in the folder
sources, and says so. When the vendor cannot be asked (offline, a tracker error) and the registry pins a
version newer than the installed one, or a folder source has one, the higher of these is installed, verified by its hash, with a warning
that names the tracker's error; otherwise the package fails with that error. `NAME@VERSION` switches to that version, from the root, the registry or a
folder source; the vendor is asked only when none of them has it.

A version whose download failed or was refused stays written without its `App`; the next `update` downloads it again.

Every command takes `--json`. Every mutating command takes `--yes`. The mode comes from the process and from nothing
else: an elevated process is in `system` mode and works on the system root, any other process is in `user` mode and works on
the user's root. gupkg never starts an elevated copy of itself and has no mode option, no setting that selects a mode and no mode
prefix on a target. A call that needs the other mode is refused with the exact command to run (a system-only package
from a normal shell: use the Start Menu entry "gupkg manager (administrator)" or an administrator shell). Scheduled callers pass
a unique `--events-file NAME` and treat a missing `run_end` line as a failure; a call with several targets needs `--yes` under
`--no-input` (the question "run this on N packages?" is exit code 5 otherwise). Redirected output is UTF-8 and the `--json`
document is pure ASCII, whatever the code page.
### Scopes and install modes

A run's scope is the mode of its process plus one root. `--root DIR` (before the command) works on another root of the same
mode; in system mode the folder must be admin-only. Without `--root`, targets given as paths select the root they stand in (a folder that
holds `.gupkg`), so `gupkg info D:\Games\mygame` and a package's own `manage.cmd` work on the root `D:\Games`. A root the run's mode may not use is
refused, and so are targets in different roots: run gupkg once for each root. The root otherwise comes from a fixed chain, first match wins: in system
mode the root of the installed system gupkg, `[roots].system` of `$App\settings.toml`, `C:\opt`; in user mode `[roots].user` of
`--settings PATH`, the root the running gupkg is installed in (when that root is not admin-only), `[roots].user` of
`$App\settings.toml`, `%USERPROFILE%\opt`. With `--sandbox DIR` a root that the command does not name is `DIR\root\user` or
`DIR\root\system`, never a real one ([sandbox runs](_docs/operations.md#sandbox-runs)). A root's own `settings.toml` never names a root. The Resolve phase prints the root and
where it came from. A run reads and writes only its own root: nothing under the other mode's root is read, and a path into it
is refused as "not inside this scope's root".

| Mode | Root (default) | Start Menu | Environment and `PATH` | Shims |
| --- | --- | --- | --- | --- |
| `user` | `%USERPROFILE%\opt` | `%APPDATA%\Microsoft\Windows\Start Menu\opt` | `HKCU\Environment` | `%APPDATA%\bin` |
| `system` | `C:\opt` (admin-only) | `%ProgramData%\Microsoft\Windows\Start Menu\opt` | `HKLM` environment | `C:\bin` |

`gupkg install firefox` and `gupkg install %USERPROFILE%\opt\firefox` put the same shortcuts, shims and `PATH` entries in place. A
version directory outside the root (an unzipped distribution) is copied into the root first, and the install runs from the copy;
nothing is installed in place, and no other folder becomes a root on the fly. To keep a folder where it is, make it the root of its own user scope:
`gupkg install <folder> --root <folder above the package name>`. Any other path outside the root is refused. With
`integrate = "none"` in the root's `[integration]` table, an install touches neither the registry nor the Start Menu, its shims go
to `<root>\bin`, and `gupkg shell` prints the line that puts `<root>\bin` on `PATH`; that is how a portable root on a stick works
(`--root E:\opt`).

A package says which modes it allows with `modes`. A package that does not allow the run's mode is refused before any work, and
the message says "This package installs only for a single user. Run gupkg without administrator rights." or "This package installs only system-wide. Run gupkg as administrator: use the Start Menu entry "gupkg manager (administrator)", or run in an administrator shell: gupkg <command> <name>" and names nothing of the other mode. An `update` of a package that is already installed in the user root, to a version that allows only the system, says "<name> <version> installs only system-wide, so it cannot be installed in this user root. The installed version <installed> keeps working." and gives no administrator advice. `uninstall`, `verify` and `cleanup` are never refused this way. `list --available`
also shows packages the mode cannot install, marked `system only` or `user only`. A package folder whose install record names the
other mode is `broken` ("moved between scopes") and is repaired by reinstalling it.

`install` and `update` ask before two things, and `--yes` answers both: installing a version **older than the active one**
(`--allow-downgrade` answers only that), and installing while **other version directories of the package are broken or not
supported** by the mode or this gupkg (`--allow-other-broken-versions` answers only that). With `--no-input`, or with nobody to ask,
either question is exit code 5 and nothing is changed. `switch` (the explicit way back) and a repair of the active version ask nothing.

### The machine interface

The documents and options below are a public, versioned contract (`"api": 3`); `gupkg-manager` and scripts rely on them. `list`, `list --names`, `info` and `search` documents carry `mode` and `root` once, at the top.

| Option | Meaning |
| --- | --- |
| `--json` | One result document on standard output (`api`, `command`, `ok`, `exit_code`, then `results` with one entry per target: `package`, `operation`, `ok`, `status`, `version`, `previous`, `mode`, `exit_code`, `receipt`, `log`, `warnings`, `details` for what the operation did, `note` (when there is one: why nothing changed, in words), and, on failure, `error` with `code`, `message`, `hint` (only when there is one) and what it carries (`invalid-checksum` carries the `version` and the `field`), such as the `url` of `checksum-missing`). Human output goes to standard error. |
| `--plan` | `install`, `update`, `uninstall`, `switch`, `cleanup`, `link` and `self ...` resolve and plan without changing anything (except the run's log files). The plan document has one entry per target with the chosen version, the mode, `sha256` (`present` or `missing`; a malformed declared hash makes the version invalid, so that target has no plan: it is a failed entry with the stable error code `invalid-checksum` (plus `version` and `field`), exit code 2, which `--skip-checksum` never overrides), the source `url` and the `effects` to add or remove. |
| `--events-file NAME` | The run's event stream as JSON lines, flushed per event, under the plain file name `NAME` in the log directories: `<root>\.gupkg\logs\NAME` (global events) and `<root>\<name>\.gupkg\logs\NAME` (one package's events). `run_start` names the run's stop marker; the last line, `run_end`, carries the result document. `NAME` with a separator, `..`, a drive or a device name is a usage error. |
| `--no-input` | Never asks. A question that would be asked (`uninstall --purge`, a call with several targets) is exit code 5 with a structured error and nothing changed. `--yes` answers those questions. Under `checksum.missing = "ask"` the package whose download nothing vouches for is reported `skipped` (code `checksum-missing`). |
| `--skip-checksum[=REASON]` | Installs a download that nothing vouches for, this once, whatever `checksum.missing` says, over `https://` only. Bare, the receipt records `skipped-cli`; the manager relays `=user-approved`; any other value is a usage error. |

A stop request is a file: `run_start.stop_file` is the path of a marker that is unique to the run; creating a file there
makes the run finish the package it is working on and skip the rest (exit code 5).

Exit status: `0` success, `2` user or configuration error (including usage errors), `3` the operation failed,
`4` internal error, `5` declined or input needed, `6` the package needs a newer gupkg (an unknown `pkg.toml` `format`, or an
unmet `requires_gupkg`: a package launcher then runs its bundled gupkg).

The spellings removed in issue 038 are usage errors (exit code 2) that print the new spelling: `check-updates` (use
`update NAME --download-only` or `--check-only`), `check` (use `verify`), `self check-updates`, `--check-registry`, `--check-upstream`
and `--no-download`. The setting `check_updates.sources` and `[manager] checksum_missing` are gone: a settings file with
`schema = 4` is refused with a message that names the change (write `schema = 5`, remove those keys, and set `[checksum] missing`
if the default `install` is not what you want).

0.17 spellings are not aliases: `config-check`, `config-fix`, `doctor`, `repair-deps` and `update-deps` are unknown
commands, and every other 0.17 option is an unrecognized argument. `gupkg tui` and `gupkg manager` are pass-through commands: they
start `gupkg-tui` and `gupkg-manager` of the same gupkg and return their exit code. The programs run in the scope of their own process
(an administrator shell manages the system root), and `--root DIR` names the root of the run for them as for every command: `gupkg --root DIR tui` and `gupkg --root DIR manager` pass it on (it must come before `tui`/`manager`; an elevated run needs an admin-only root, else the program stops with exit code 2). `--settings` and `--sandbox` before `tui`/`manager` are refused: start `gupkg-manager --settings PATH` (or `gupkg-tui --settings PATH`) directly, or start them from the gupkg that is installed in the root. With `--root` both before and after the command (`gupkg --root A manager --root B`) the last one wins.

### The UI programs: `gupkg-tui` and `gupkg-manager`

Two separate programs (one Textual application each, sharing the library `gupkg_ui`) sit beside `gupkg` in the same gupkg
tree. They never change anything themselves: every operation is a call to the `gupkg.cmd` of **their own tree** (never one on
`PATH`) through the machine interface above (`--json`, `--plan`, `--events-file`, `--no-input`), whose `"api"` they check.
Each runs in one scope, the mode of its own process: started from a normal shell it manages the user root, started from an
administrator shell (or the Start Menu entry "gupkg manager (administrator)") it manages the system root. There is no key and no
prompt that switches scope, and the programs never ask for administrator rights. The left of the status line shows the mode and the root
(`user · C:\…\opt`).

```text
gupkg-tui PATH|NAME                        the package view of one package (versions, link, data folder, receipt, log)
gupkg-manager [tui]                        the browser over every package
gupkg-manager status [--json]                                  one line per package, from what is known here; asks no vendor
gupkg-manager update  <names>|--all [--check-only|--download-only] [--refresh-recipe] [--yes] [--json]
gupkg-manager verify  <names>|--all [--fix] [--yes] [--json]
gupkg-manager repair  <names>|--all [--yes] [--json]
gupkg-manager install <names> [--yes] [--json]                  from the registry
gupkg-manager uninstall <names> [--purge] [--yes] [--json]
gupkg-manager sync                                             refresh the registry's recipes
```

`update --all`, `verify --all` and `repair --all` act on every installed package (`verify --all` on every package of the root).
`gupkg-manager check-updates` and `gupkg-manager check` are usage errors that print the new spelling.

Every screen has a key-hint line on top and a status line at the bottom. Browser keys: `Enter` open, `/` filter, `u` update
(ask the vendor, download, switch; `U` every listed installed package), `c` look for updates and change nothing (`C` every listed
installed package), `v` verify, `i` install or repair, `x` uninstall, `l` log, `a` registry packages (those this mode cannot install
are marked `system only` or `user only`), `s` synchronise the registry, `r` reload, `?` help. The package view has `u c v r s x l`
(`V` verifies and repairs, `s` switches version, `X` purges, `g` reloads). Statuses read `update available` and `needs repair`. The
hint line names the main keys only; `?` lists them all with what each changes. After a run the status line says what happened
(`Finished: 2 updated, 1 already current`). While something runs, Escape asks "Cancel after the current package?"; yes asks the
CLI to stop after the package it is working on and skips the rest.

A command that changes something says in plain words what will happen to how many packages, what stays and how to undo it
("Look for new versions of 12 packages at their vendors, download them and switch to them. Old versions stay: switch (s in the
package view) goes back to one."), then asks **once** (`--yes` answers; with no terminal and no `--yes`, or with `--json`, it asks
nothing and exits 5 with nothing changed). `update --check-only` and `verify` without `--fix` change nothing and ask nothing. The
CLI applies `checksum.missing` itself; under `ask` a person at a terminal is asked once per package that nothing vouches for, and an
approved package runs again with `--skip-checksum=user-approved`; in a schedule `ask` behaves as `refuse`. A malformed declared
checksum and a plain `http://` URL are never installed unverified; in a system-mode run `--settings` is refused, so only the system
root's settings count. With `[cleanup] auto = true` an update that switched something ends with `gupkg cleanup` for the root. Exit codes follow the CLI: the highest code of a target, where a
refused package counts 3 and a skipped or declined one 5. `--json` prints one document (the CLI's head, one entry per target and the
calls made) and sends the text to standard error. When a program closes, the summary of the last run and the log path are printed
(`[manager] keep_screen`). `--settings PATH`, `--root DIR` and `--sandbox DIR` (before the command) are relayed to every call; `--root` is the root of the run (the status line shows it).

A scheduled task works on the root of the account it runs as: a task that runs as a normal user manages that user's root; a task with "Run with highest privileges"
manages the system root, and then needs a gupkg installed in an admin-only folder (an elevated run refuses any other gupkg tree, exit 2). If the program is closed, its window
is closed or Ctrl-C is pressed while a call runs, the call is first asked to stop after its current package and then its whole process tree is ended, so
nothing keeps running unseen. A call that does not exit
after it wrote its result is stopped after 15 seconds and its result is still used (with a warning); a cancelled call that does not stop is killed after 30 seconds.

gupkg runs only on its bundled Python: `python -m gupkg` or `bootstrap.py` on any other interpreter, or without `-I`, exits
with `Start gupkg through gupkg.cmd or gupkg.exe; it runs only on its bundled Python.` In a source checkout use
`_scripts\run.cmd`. `src\gupkg\gupkg.cmd` runs only `python\python.exe` from its own folder, as
`python.exe -I -s -B -S bootstrap.py`; when it is missing it exits with status 1 and tells you to reinstall gupkg from a
release ZIP.

The `gupkg`, `gupkg-tui` and `gupkg-manager` commands that the gupkg package puts in `bin` are shims that start that same
`python\python.exe` directly, with the same flags (`-I -s -B -S bootstrap.py`, and `--gupkg-program=tui|manager` for the other two),
not a `.cmd` file: Windows runs a `.cmd` target through `cmd /c`, which mangles an argument that holds `=`, `,`, `;`, `&`, `|`, `%` or `^`.
Every argument reaches gupkg as typed. With the bundled Python gone the shim prints `Could not create target <path>: Windows error 3.` and exits 1;
reinstall gupkg from a release ZIP. A root installed with 1.1.1 keeps its old `.cmd` shims until the new release is installed. Run that update through the `.cmd`, not through the running `bin\gupkg.exe`: 1.1.1 cannot replace a running shim `.exe` (it only warns, and the shim stays on the `.cmd` target). Use `<root>\gupkg\current\App\gupkg.cmd update gupkg`, or update from the manager started with `gupkg-manager.cmd`; then run `gupkg self repair` from the new gupkg if a shim still targets a `.cmd`.

### Settings, registries and authoring

`gupkg settings show` lists every effective setting with the layer it came from; `settings path` names the file of each
layer; `settings init` and `settings set KEY VALUE` write `<root>\.gupkg\settings.toml` of the run's root (the user's from a
normal shell, the system root's from an administrator shell) after the schema accepted the value. The settings schema is `schema = 5`, or `6`
with a list of sources (see Sources); an older file is refused with a message that says what to change. `gupkg registry add NAME SOURCE` and `remove NAME` edit
the sources the same way; `registry sync` notes what the folders hold and downloads the registries into `<root>\.gupkg\registry\<name>`.

`gupkg pkg new NAME[@VERSION] [--track github:OWNER/REPO]` writes a starter; `pkg check PATH [--install]` validates a
version directory, a tracker or a whole package folder (`--install` also installs into a throw-away root on a pretend
machine; the registry's CI can run `gupkg pkg check <path> --json` in place of calling `gupkg.pkgcheck.check_directory`);
`pkg pin TARGET` copies the hash that a receipt observed for an install made with `--skip-checksum` into `pkg.toml`, after
it shows the URL, the final URL, the size and the date and says that the hash comes from an unverified download;
`pkg launchers [VERSION-DIR]` copies `install.cmd` and `manage.cmd` (the files of the `templates` folder of the gupkg tree) into a
version directory, replacing the ones there; `pkg export VERSION-DIR -o X.zip` writes a distribution ZIP and prints its SHA-256; `pkg bundle VERSION-DIR` copies the
running gupkg's verified bundle into a version directory.

`gupkg pkg adopt [VERSION-DIR] [--shortcuts FOLDER] [--prefix FOLDER] [--force] [--no-install]` turns a program that an
installer already unpacked into `<root>\<name>\<version>\App` into a package: it reads the `.lnk` files in
`<version>\shortcuts` (default; the Start Menu shortcuts the installer made, moved there), writes a format 2 `pkg.toml`
(`[source] shipped = true`, `record_manifest = false`, one `[[shortcut]]` per link, named after the link; every other key of
the format is listed too, commented out with its explanation and an example, so the file documents what can be added) and writes the launchers `install.cmd` and `manage.cmd` the folder lacks, and installs it where it stands. The shortcuts go into the root's
`integration.start_menu` folder (`...\Start Menu\opt` by default; a root can set its own in `<root>\.gupkg\settings.toml`). A
folder put before each name comes from the setting `adopt.shortcut_prefix` (empty by default) or `--prefix FOLDER` for one call;
it is relative to `integration.start_menu`, `--prefix ""` means none, and a full path or `..` is refused. Targets, working directory (the program's folder when the link had none), icon and description
are kept, with paths inside `App` written as `$App`; uninstallers, links to files that are not programs, links outside `App`
and links to missing files are skipped and listed. Without `--root` the root is the folder two levels above `VERSION-DIR`; a
`--root` that is not that folder is refused, because installing would copy the program. An existing `pkg.toml` is replaced only
with `--force` and kept as `pkg.toml.old`. The `.lnk` files are only read. `--json` prints the install's result document, or
the adopt document with `--no-install`. Under `--sandbox` the fake machine cannot read real `.lnk` files.

**`App` holds the program and nothing else.** gupkg lists the files of every `App` it finishes in `App.files`, beside `App`. A
difference is reported by `verify` as a fault, with three ways out:

- The program keeps data there: `gupkg pkg persist NAME PATH...` moves the files or folders to `<package>\data`, for this and
  every later version. A folder becomes a link; a file is copied, and saved again when its version is left.
- You changed it on purpose (a mod, a patch): `gupkg pkg accept NAME[@VERSION]` takes the files as they are now as the right ones.
- It is damaged: `gupkg install NAME --refresh` installs the program again. Files that differed are kept in
  `<package>\.gupkg\replaced`.

`verify` reads only files whose size or time changed; `verify --files` reads all. Programs that update themselves in `App` are not
compared: a version whose name ends in `-autoupdate`, `msys2` and `latex-toolkit`.

`gupkg pkg pack NAME[@VERSION]... | --all` packs the old versions of a package where they are: `App` becomes `src\App.7z`, and `pkg.toml`
stays as it is. `gupkg switch NAME VERSION` unpacks it, without the vendor, and deletes the archive afterwards. The active version,
a newer one that waits to be activated and gupkg itself are not packed, and an `App` with changed files is refused. `App` is deleted only
after the archive was read back and compared with `App.files`. The archives are on the same disk as the program: copy the version folders
elsewhere (`E:\Backup\<name>\<version>`) to survive a broken disk. `gupkg install E:\Backup\<name>\<version>` brings one back: the archive
is unpacked from where it is and stays there. (An administrator run copies it first, up to 8 GB.) Settings in `data` are not in them.

`gupkg pkg pack NAME[@VERSION]... -o SOURCE` copies versions, the active one included, to a source (its name) or a folder. The root stays as it is, and a
version that is there already is not copied again. Files that you changed on purpose get a number of their own:
`gupkg pkg pack teardown@2.0 -o games --as 2.0.local.1`. Such a `.local.` version is installed only by its full name.
Every new copy is read back completely and compared with `App.files`. That it was packed correctly is then *certified* in `App.certificate`, beside the archive in the
source, with the SHA-256 of the archive; so writing a copy ends with reading the archive twice. `--check` reads a copy that is there already: it compares the
checksum with the certificate, or proves and certifies a copy without one (made by gupkg 1.1.27 or older). A damaged copy loses its certificate.

`gupkg uninstall NAME --purge` looks for other copies before it asks. For every version it says which sources have the same files, whether that copy is certified,
which files of `App` changed since they were recorded (those changes are in no copy), which sources are not connected, and what is in `data`.
`--plan` shows the same and asks nothing. The manager shows it in its question.

`--level` chooses between time and size:

| Level | 7-Zip settings (solid 7z) | Memory to pack |
| --- | --- | --- |
| `store` | no compression | little |
| `fast` | LZMA2 level 1, dictionary 1 MB, all processors | little |
| `normal` (default) | LZMA2 level 5, dictionary 32 MB, up to 8 threads | about 2 GB |
| `high` | LZMA2 Ultra, dictionary 256 MB, two threads | about 3 GB |
| `max` | LZMA2 Ultra, dictionary 2048 MB, one thread; hours for a large game | about 21 GB |

The dictionary is halved until packing fits in 80% of the machine's memory. An `App.7z` that exists already is kept or copied as it is.

`gupkg pkg pack NAME[@VERSION] --test` packs nothing. It compresses the same sample, taken from all over `App`, with every level (at most
60 seconds each, `--seconds N` changes that), shows the size and time to expect for the whole program, and suggests the fastest level
that is within 2% of the smallest. A level that does not finish the sample in time has no size. Repeated data that is far apart, which `high`
and `max` find, does not show in a sample.

`gupkg pkg log NAME [-o FILE]` writes the SHA-256 of every file of a version, in the format of `sha256sum`, to give to others.
`gupkg verify NAME --against FILE` compares an installed `App` with such a list and changes nothing. Without `FILE` it takes the `App.files` that a source has for
the version.

**Sources.** The settings have one list of the places that packages come from. Its order is their priority:

```toml
schema = 6

[[source]]
name = "backup"
from = 'E:\gupkg-backup'       # a folder: absolute, relative to the root, or with %NAME%

[[source]]
name = "main"                  # in the default settings
from = "https://github.com/guraltsev/gupkg-registry.git"
```

- A **repository** has recipes: how to find and install the vendor's newest version. This is what `registry` means in this document and in the older commands.
- A **folder** has packed versions, laid out like a root: `<name>\<version>\` with `pkg.toml`, `App.files` and the folder `src`, which has `App.7z` and its
  certificate, or the installer that `download_url` names. It may be on an external drive or a share, but not inside a gupkg root.

`gupkg source add|set|move|rename|remove|list|sync|status` edits and shows the list. The first edit turns an older settings file (`schema = 5`, with
`[[registry]]` and `store.paths`) into this form and keeps the old file as `settings.schema5.toml`; a gupkg before this version needs that one.

How a version is chosen:

1. **The highest version wins**, wherever it is, and `update` never goes back to a lower one. When the vendor's newest has a lower number than yours, `update`
   names the command that installs it.
2. **For one and the same version** the root comes first, then the sources in their order, then the vendor.
3. **The first `install NAME`** gets the vendor's newest through the recipe, or a higher version from a folder. When the vendor cannot be reached, what the
   sources have is installed, with a warning.
4. **A copy that cannot be used does not hide a good one**: a drive that is not connected, a damaged archive or a version for another mode is named, and the
   next source is asked.
5. **You can choose.** `--from SOURCE` with `install` or `update` takes new versions from one source, this once. `gupkg link NAME SOURCE` does so for good, and
   `gupkg link NAME` ends that. While that source is gone or not connected, `update` of the package is an error and not "up to date". `NAME@VERSION` names a version directly.

An archive in a source is unpacked from where it is, straight into the root, so it needs no space for a copy. The files are compared with `App.files` while
nothing is activated yet. `cleanup` deletes an old `App` that only a source can restore, but reads the archive there completely first. Nothing in a source is ever changed or deleted by an install or by `cleanup`. An administrator run takes versions only from a folder
that standard users cannot change, and copies the archive first (up to 8 GB).

**Where a definition came from.** `gupkg info NAME` shows which source wrote the `pkg.toml` of the active version and whether you edited it. When the source corrects
something that does not concern the files (a shortcut, `PATH`, a shim, a variable), `update` says so and changes nothing.
`gupkg install NAME --refresh-definition` takes the correction without a download. An edited `pkg.toml` is replaced only with `--discard-edits`; the old one is kept in
`<package>\.gupkg\replaced`.

gupkg itself is never taken from a folder. A source knows a package by its last folder name, so of two packages of one name in different grouping folders
neither is copied.

**Files on a drive.** Three addresses name a file that gupkg reads from where it is:

| `download_url` | The file |
| --- | --- |
| `"$Src/setup.exe"` | `src\setup.exe` of the version folder. When the root does not have it, the same version folder in each folder source is asked. |
| `"source:games/Old World/setup.exe"` | a file in the folder source `games`, in any layout of yours |
| `"file:///E:/Installers/setup.exe"` | a fixed path. An archive or installer without data files is copied to the download cache first. |

The first two need a `sha256`, are written with `/`, and everything after `$Src/` or the name of the source is the path as it is on the disk. **`src` is never copied into a
root or to another source**: the installed version has `App` and `pkg.toml`, and needs the drive only to be rebuilt. An administrator run copies the files into
`.gupkg\work` of the package, because a standard user can change the drive, and deletes the copies afterwards. The originals are never changed or deleted.
`cleanup` keeps an old `App` that was made from such a file, unless a source has it packed. `uninstall --purge` deletes a `src` that you put into the root yourself, and names it before.

gupkg 1.1.28 and older look for `App.7z` beside `pkg.toml` and do not see one in `src`. Do not use such a version on a root or source with new packs: its
`uninstall --purge` deletes them without naming them. An archive in the old place still works and stays where it is.

**Stores of gupkg 1.1.21** still work: folders in the setting `store.paths`, and `gupkg pkg pack VERSION-DIR -o STORE`, which writes
`STORE\<name>\<name>-<version>.7z` and gives the version the address `store:<name>/...`.

### Output and logs

A run reports what it does as events: phases (`Track`, `Resolve`, `Write`, `Fetch`, `Verify`, `Unpack`, `Prepare`,
`Activate`, `Integrate`, `Finish`), steps, download progress, the lines that `git` and package scripts print, warnings and
errors. The console shows them per package:

```text
gupkg update  ·  system root C:\opt  ·  elevated
7zip                     26.06          up to date (the vendor's newest is 26.06)
crystaldiskinfo
  Track     ✗  failed
  ERROR: the update recipe C:\opt\crystaldiskinfo\_check_updates\pkg.toml is not valid for gupkg 1.2.0:
      modes: unknown mode 'users'; did you mean 'user'?
    hint: fix C:\opt\crystaldiskinfo\_check_updates\pkg.toml (`gupkg pkg check ...` lists its problems); or replace it
          with the recipe of registry main: `gupkg update crystaldiskinfo --refresh-recipe` (the old one is saved)
  ✗  crystaldiskinfo failed
ffmpeg
  Track     +  new version 9.2 at the vendor (newest here: 9.1)
  Fetch     ✓  ffmpeg-9.2.zip  41.2 MiB
  Activate  +  current -> 9.2
  ✓  ffmpeg updated 9.1 → 9.2
━━ Failed (exit code 3) ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    Failed (1):
      crystaldiskinfo  the update recipe C:\opt\crystaldiskinfo\_check_updates\pkg.toml is not valid for gupkg 1.2.0
                       log: C:\opt\crystaldiskinfo\.gupkg\logs\20261220T140916Z-update.log
    Changed (1):
      ffmpeg           updated 9.1 → 9.2
    Up to date (1): 7zip
    Run log: C:\opt\.gupkg\logs\20261220T140916Z-update.log (it names the log of each package)
```

The first line names the command, the scope and whether it runs elevated, once. A package with nothing to show is one line:
its name, version and outcome. A package that does something gets its name on a line of its own and its steps indented under
it, each with its phase in a column (`Fetch`, `Verify` ...), a mark (`✓` done, `+` added, `−` removed, `✗` failed, `│` a
program's output) and the text; its outcome ends the block. Planning detail (what will be looked at, which recipe and scope)
is left to the logs. On a terminal a download shows a live bar that leaves one line with the size. The closing
summary is always last: failures with their reason and log, then what was not done and why, what changed, what is up to date,
and every warning once more, so nothing that needs attention scrolls away. When output is redirected, or `NO_COLOR` is set,
the same lines print as plain ASCII (`ok`, `x`, `->`, `==> Done`) with no colour codes and no carriage returns.

Every run that acts on a package leaves, in that package's `<root>\<name>\.gupkg\logs\`, a
`<UTC yyyymmddThhmmssZ>-<command>.log` (plain text, flushed per line) and a `.jsonl` file with the same events. The run as a
whole leaves a log in `<root>\.gupkg\logs\` that holds only global information and the paths of the package logs it links to.
The package logs hold everything: every step, each phase with its time, and which recipe and scope were used. The closing
summary names the run log (or, without one, each package log) and the log of every failed package; the receipt (`App.info`) describes only the App, not the runs, and `gupkg logs <target>` lists,
prints (`--path`) or opens (`--open`) them. A run that involves no package, started by a bundled gupkg, logs in its own
package's `.gupkg\logs\`; one started by an installed gupkg logs in its root's `.gupkg\logs\`. `latest.log` in each log
folder is a copy of the newest text log. `[logs] keep_runs` and `keep_days` of the settings (default 50 runs, 90 days) are
applied when a run starts. gupkg never logs to AppData or ProgramData, and a failure to write a log produces one warning
and never fails the operation. `list`, `info`, `search`, `logs`, `shell`, `settings` and `pkg` read or edit and leave no
log; the lifecycle commands, `registry sync` and `self` do.

Details that scripts and maintainers may rely on:

- **Streams.** Without `--json`, warnings and errors go to standard error and everything else (phases, steps, progress, the
  summary) to standard output; when standard error is redirected, each of its lines starts with the package's name
  (`crystaldiskinfo: ERROR: ...`) whenever the two streams are not the same terminal. The `--plan` steps of `Integrate` name
  an effect without a sign (`shortcut  Tool.lnk`); one that changes or stays says `updated` or `unchanged`, and one removed
  says `stale, removed`. With `--json`, all human output goes to standard error.
- **Text from packages is cleaned for display.** Escape sequences and control characters in step, warning, error and
  child-process text are removed on the console and in the text log. The JSONL logs keep step, warning and error text verbatim
  (JSON escapes it); child-process lines are cleaned where they are captured.
- **Event contract.** Each `.jsonl` line is `{"event": <name>, <fields>, "ts": <UTC>}` (`"api": 3` in `run_start`), plus the
  `log_link` record in run logs. `package_end.result` carries `previous` and `note` when there are such. `run_start.scope` describes the scope (`system root C:\opt`) or is `null`; a step's
  `kind` is `info`, `ok`, `add`, `remove` or `detail` (shown only in the logs). `subprocess_line.stream` is always `"output"` in this release.
- **Events file names.** `--events-file` accepts ASCII letters, digits and `._+-` only. A name that ends in `.log`, starts with
  `latest.`, or looks like a run's own file is refused, and an existing hard link, link or directory under the name is never
  opened (a stale plain file is replaced).

## `pkg.toml` reference (format 2)

Every `pkg.toml` starts with `format = 2`. Who installs a package is not stopped by an unknown top-level key, or one in
`[portable]`, `[[shortcut]]`, `[[env]]`, `[[path]]` or `[[shim]]`: gupkg ignores it with a warning, because a newer gupkg may have added it. A
package that needs it says so with `requires_gupkg`. For authors (`gupkg pkg check`), and everywhere in `[source]`, `[track]` and
`[[prepare]]`, the format is strict: an unknown key, a key from the 0.17 format, or a second
`[source]` is an error that names the key. A version directory and a tracker use the same format; a tracker additionally
has `[track]`. All keys are `snake_case`. `gupkg pkg check PATH` validates a version directory, a tracker or a whole
package folder and reports every problem at once.

The version is the folder name and the package name is the package folder's name; neither appears inside the file.
`pkg.toml` is optional only for nothing: a version directory without one is not a version.

```toml
format = 2
description = "Fast text search"                       # information only
project_url = "https://github.com/BurntSushi/ripgrep"  # information only, never fetched
modes = ["system", "user"]                             # the modes it may be installed in (default: both)
requires_gupkg = ">=1.0"                               # minimum gupkg; an older one exits with code 6
record_manifest = true                                 # read by gupkg up to 1.1; newer ones always write App.files

[source]
download_url = "https://github.com/BurntSushi/ripgrep/releases/download/14.1.0/ripgrep-14.1.0-x86_64-pc-windows-msvc.zip"
sha256 = "<64 hex digits>"
sha256_from = "github-digest"                          # provenance, informational
strip = 1                                              # drop one wrapper folder

[[shortcut]]
name = "Ripgrep"
target = "$App\\rg.exe"

[[env]]
name = "RIPGREP_HOME"
value = "$App"

[[path]]
value = "$App"

[[shim]]
name = "rg"
target = "$App\\rg.exe"
```

Top-level keys are exactly: `format`, `description`, `project_url`, `modes`, `requires`, `requires_gupkg`,
`record_manifest`, `source`, `track`, `prepare`, `portable`, `shortcut`, `env`, `path` and `shim`. There is no `version`, `localVersion`, `name`, `homepage`,
`only_portable`, `[origin]`, `[update]`, `[[bin]]`, `[[environment]]`, `ignore_checksum`, a root-level launcher table, `[user]` or `[system]` step table,
and no `$Data` variable.

Three URLs, three names. `project_url` is for people and is never fetched. `[source] download_url` is the artifact of
*this* version. `[track] check_url` (and `repo`/`repo_url` for `github`, `gitlab` and `git`) is the page that is read to
discover newer versions, and only `gupkg update` (which asks the vendor) reads it.

### `[source]`: how a version's `App` is filled

A version has exactly one `[source]`, and one of these kinds:

| Kind | `[source]` | Meaning |
| --- | --- | --- |
| Downloaded | `download_url` | The built-in download script downloads, verifies and unpacks the artifact and runs the `[[prepare]]` steps. `App` can be deleted and rebuilt at any time. |
| Script-populated | `script = "pkg.local/populate.py"` | A custom script fills `App`: a Python hook, or a `.ps1`, `.cmd`, `.bat` or executable that gets the context as JSON on standard input. |
| Shipped | `shipped = true` | `App` is already in the version directory. Nothing populates it and gupkg never drops it. With a `download_url` as well, the URL is used only to recover a missing `App`. |

`shipped` defaults to `false` with a `download_url` or `script` and to `true` otherwise. A `download_url` and a `script`
together are invalid. A version whose `App` is missing and cannot be recovered fails with `App is missing and no way to
recover it.`

| Key | Meaning |
| --- | --- |
| `sha256`, `sha256_from` | The artifact's SHA-256 (64 hex digits) and where it came from (`github-digest`, `vendor-sums`, `registry`, `manual`). A mismatch is always fatal; a malformed value makes the version invalid. |
| `kind` | `zip`, `7z`, `tar` (`.tar.xz`, `.tar.gz`, ...), `sfx`, `nsis`, `msi`, `exe`/`file` (copied as is) or `git`. Inferred from the file; a declared value must agree with it. There is no `inno` kind. |
| `strip = N` or `"auto"` | Remove N levels of a single wrapper folder (`auto`: while the root holds exactly one folder). |
| `subdir` | Keep only this subtree of the archive. |
| `require = ["firefox.exe"]` | Files that must exist after unpacking. |
| `verify_manifest = "path"` | A `<sha256>  <relative path>` manifest inside the artifact; every unpacked file must match it. |
| `headers` | Request headers for the download (a table; `Host`, `Content-Length` and similar are refused). |
| `[[source.nested]]` | Unpack an inner archive: `path`, `dest`, `replace`. |
| `[[source.extract]]` | Glob-mapped partial extraction: `src`, `dest`. |
| `[source.installer]` | Make `App` from a vendor installer. `extract = true` unpacks an Inno Setup installer (also those of GOG) without running it. `run = ["/VERYSILENT", "/DIR=$Stage"]` runs it into the stage. Needs a pinned `sha256`, is never skippable, and is labelled "runs vendor installer"; `[hooks] allow_vendor_installers = false` forbids to run one. `files` pins the data files beside a local installer, `timeout_minutes` allows more than 30 minutes, and `cleanup` names a script that undoes what the installer changed outside `App`; gupkg notices and reports the usual changes. Guide: [_docs/installers.md](_docs/installers.md). |
| `[source.git]` | For `kind = "git"`: `ref` and the pinned `commit`, which is the integrity anchor. |
| `[source.checksum]` | Trackers only: how to find the hash of a discovered version (`sidecar`, `sums_file` + `entry`, `json` + `path`, `page_match`, `optional`). A pinned version carries none. |

Unpacking is safe by construction: no path escapes `App`, no links, no device or stream names, limits on entries and
sizes, and a failed unpack leaves no `App` and no scratch folder.

### `[[prepare]]`: steps after unpacking

Run in order against the staged `App`; each row has exactly one of these keys, and every path is confined to `App`:

```toml
[[prepare]]
remove = ["uninstall.exe", "$PLUGINSDIR"]                   # globs allowed; a missing path is ignored
[[prepare]]
rename = { from = "setup_*.exe", to = "tool.exe" }          # exactly one match; never overwrites
[[prepare]]
copy = { from = "shim.exe", to = ["node.exe", "npm.exe"] }
[[prepare]]
write = { path = "portable.ini", content = "..." }
[[prepare]]
module = "pkg.local/fix.py"                                 # escape hatch (hook API 2)
```

### Integration tables

- **`[[shortcut]]`**: `name`, `target` (required), `arguments`, `working_dir`, `icon_location`, `description`. A `.lnk`
  suffix is added to `name`. `run_as_admin = true` sets the "Run as administrator" flag of the link, so that Windows shows the
  UAC prompt when the shortcut is opened (gupkg itself contains no elevation code; gupkg's own "gupkg manager (administrator)"
  entry is made this way). `modes = ["system"]` (a non-empty subset of the package's `modes`, never `portable`) creates the
  shortcut only in those modes; without it the shortcut belongs to every mode of the package.
- **`[[env]]`**: `name`, `value` (exact case). Written as expandable registry strings. Reserved system variables (`Path`,
  `SystemRoot`, ...) are refused.
- **`[[path]]`**: one `value`; added to `PATH` only when not already present. An entry that starts with an environment variable (`%LOCALAPPDATA%\Voltain`) is valid only in a package whose `modes`
  does not list `system`: it differs for every user and a user could redirect it, so the machine `PATH` never takes one, and
  `gupkg pkg check` rejects the file. Prefer a `[[shim]]` to a `PATH` entry.
- **`[[shim]]`**: `name` and `target`, with `type = "console"` (default) or `"gui"`, `arguments` (fixed, before the caller's),
  `forward_args = true` (default), `elevate = false` and `working_dir`. The shim is `<name>.exe` with a
  `<name>.config.toml` in the mode's `bin` folder and starts the target directly, without a shell. With
  `search_path = true` the target is a bare program name, such as `"python"`, that the shim looks up on the caller's
  `PATH` each time it starts (`.com`, `.exe`, `.bat`, `.cmd`; never the current folder, never the shim itself);
  `skip_app_execution_aliases = true` also passes over WindowsApps aliases. `prefer_targets` lists paths tried first;
  the first that exists runs. A Python tool uses it to prefer its own venv when one has been made and fall back to the
  `python` on `PATH` (where an activated venv comes first): `prefer_targets = ["$App\\.venv\\Scripts\\python.exe"]`,
  `target = "python"`, `search_path = true`. gupkg never creates the venv or installs dependencies: in system mode the
  administrator makes `$App\.venv` with a system-wide Python, in user mode the user does, and a missing or broken venv or
  dependency is an error of the tool when it runs. The venv is inside `App`, so it is per version (an update needs a
  new one), and `verify` reports its files as added until `gupkg pkg accept` takes them. A `.bat` or
  `.cmd` target runs through `cmd.exe` with every argument passed as text. For shell behaviour
  write a content shim instead, `content = "@echo off\r\n..."` with a name such as `tool.cmd`; `content` cannot be combined
  with the other shim options. Names may not be device names, streams or end in a dot or space.
- **Names belong to one package.** A shim, wrapper, shortcut or environment variable that another installed package of the
  root already provides is refused (`name-conflict`) before anything is changed: uninstall the other package, or use a
  definition with a different name. A file or shortcut that already exists where a package would write one, and that no
  installed package owns, is refused too (`file-exists`): move it away, or run the command again with
  `--overwrite=orphaned-bin-files` (shims and wrappers in `bin`) or `--overwrite=orphaned-shortcuts`, or both separated by a comma.
- **`modes`** says where the package may be installed: `["system", "user"]` (the default), `["system"]` or `["user"]`.
  A package whose `modes` lack the mode of the run is refused before any work.
- **`[portable]`** makes a package portable: the program keeps its settings beside itself, and gupkg keeps them across updates. It
  says nothing about where the package installs. `persist` lists the files and folders that are kept in `<package>\data` and put into
  every version's `App`; the last part of a path may have `*` and `?`, as in `"*.ini"`, which also covers files that the program
  creates later. `markers` are files that switch the program to portable mode. In the system root only an administrator can change the
  data, so there it suits a program that always runs as administrator. The older `modes = ["portable"]` is still read: it means
  `modes = ["user"]` and requires this table. There are no
  per-mode step tables: the install-time steps of every package are its `[[prepare]]` rows
  (`remove`, `rename`, `copy`, `write`, `module`).

### Variables

| Variable | Meaning |
| --- | --- |
| `$App` | The active version's `App`. |
| `$VersionRoot` | The version directory. |
| `$PackageRoot` | The package folder. |
| `$Bin` | The mode's shim folder. |
| `$Stage` | The staging folder (`[source.installer]` only). |
| `$Src` | The folder `src` of the version, here or in a folder source. Only at the start of `download_url`. |
| `${version}` | The version, with filters: `${version\|replace:.:-}`, `${version\|major}`. |
| `${name}` | A named capture from `[track]`. |
| `${ENV}` | A braced environment variable; it must resolve. |
| `$$` | A literal dollar sign. |

In `content` shims an unbraced token such as `%NAME%` stays literal; elsewhere an unknown `$NAME` is an error.

## Trackers: how `update` asks the vendor

A package that can discover newer versions has a recipe: a `_check_updates` folder holding a tracker, a `pkg.toml` that is a
template for new versions plus a `[track]` table. A tracker is never installed. `gupkg update NAME` runs it (the registry entry's
copy, or the package's own when no registry has one or it was edited locally):

```toml
format = 2
description = "Pandoc, a universal document converter"
project_url = "https://pandoc.org"

[track]
provider = "github"
repo = "jgm/pandoc"
asset_pattern = 'pandoc-(?P<version>[\d.]+)-windows-x86_64\.zip'

[source]
download_url = "${asset_url}"
strip = "auto"
# sha256 comes from GitHub's asset digest when GitHub publishes one

[[path]]
value = "$App"

[[shim]]
name = "pandoc"
target = "$App\\pandoc.exe"
```

1. **Ask.** The `[track]` provider returns a version and captures (for example the asset URL and its digest).
2. **Compare.** gupkg compares the version with the local versions, not with the registry's; a hook never decides whether
   something is current.
3. **Write the version directory** `<package>\<version>\`: the support files are copied (never update-check code), `pkg.toml`
   is rendered with every template expanded and `[track]` removed, `sha256` is filled only from a hash the tracker
   *discovered* (`sha256_from` says how), and the version's own `install.cmd` and `manage.cmd` launchers are written.
4. **Populate it**: download, verify, unpack and prepare, with the checksum rules below. When they refuse the download the
   directory stays without `App` and the refusal is reported.
5. **Switch** to it, unless `--download-only` (then the package shows as `update available` and `current`, shortcuts, shims and
   the environment are unchanged until the next `gupkg update NAME`).

gupkg never computes a hash after a download and writes it into `pkg.toml`; the hash it observed goes into the receipt only
(`gupkg pkg pin` copies it into `pkg.toml` on request, after showing where it came from). `update` writes into the run's own
root, so for a system package it runs from an administrator shell.

**Providers** (`[track].provider`):

| Provider | Key fields |
| --- | --- |
| `github` | `repo`, `asset` or `asset_pattern` (regex with `(?P<version>...)`), `version_from = "tag"\|"asset"`, `tag_pattern`, `tag_prefix`, `release = "latest"\|"newest-matching"`, `prerelease` |
| `gitlab` | `project`, `link_name` or `asset_pattern` |
| `page` | `check_url`, `match` (regex with named groups), `select = "max"\|"first"\|"unique"`, `version`, `download`, `headers` |
| `index` | `check_url`, ordered `[[track.level]]` (`match`, `select`, `key`, `next`, `probe`) |
| `redirect` | `check_url`, `match`, `unwrap_query` |
| `json` | `check_url`, `version` (JSONPath subset), `download`, `filter`, `records`, `match`, `checksum`, `captures` |
| `last_modified` | `check_url`, `format = "%Y.%m.%d"` |
| `rss` | `check_url`, `match` |
| `git` | `repo_url`, `ref`; the version is `YYYYMMDD-HHMMSS-<short sha>` and the commit is the integrity anchor |
| `chain` | ordered `[[track.fetch]]` steps whose captures feed the next URL |
| `module` | `pkg.local/track.py` with `track(ctx) -> TrackResult` |

All providers share one HTTP client (User-Agent, timeout, retries, TLS, the `GITHUB_TOKEN` header for GitHub only). Matches
of a manifest's regular expression against fetched text run in a worker process under a deadline; a pattern that is too slow
is an error, never "no version found".

## Checksums

For the version \(V\) that is about to be downloaded, the **known hashes** are those that name \(V\) itself: the checksum
the tracker discovered for \(V\), the registry's pin of \(V\), and the `sha256` of an existing local version directory \(V\).
A hash of another version is never used.

| Situation | Result |
| --- | --- |
| At least one known hash, and the download matches it | Verified; the receipt names where the hash came from. |
| Two known hashes disagree, or the download matches none | Refused: "the vendor changed the file of version \(V\) without changing its version" (for a packed version's `store:` archive: it "changed or is damaged"). Nothing is installed; exit code 3, error code `checksum-changed`. A repair of an old version whose file was replaced adds how to get the vendor's current version. |
| No known hash | The setting `checksum.missing` decides. |
| No known hash, or another one, and the repository of the recipe has a list of the files (`<name>\<version>\App.files`) | Every unpacked file is compared with the list. When all match and none is unlisted, it is verified (`verified-files`). Otherwise the rows above apply. |

`checksum.missing` (in `[checksum]`, schema 5) applies to `gupkg`, `gupkg-tui` and `gupkg-manager` alike:

- `install` (the default): install it and record it as unverified (`skipped-setting`, with the observed SHA-256); `verify`,
  `info` and `list --details` show it;
- `ask`: ask once per package at a terminal; with no terminal or `--no-input` it acts as `refuse` and the package is reported
  `skipped`;
- `refuse`: never install it.

`--skip-checksum` overrides the setting for one call (`skipped-cli` in the receipt). A download over plain `http://`, a version
with `[source.installer]` and a malformed declared hash are never installed unverified; a git source is verified by its pinned
commit.

`gupkg pkg pin NAME@VERSION` copies the hash that a skipped install observed into `pkg.toml`, after showing the URL, the final
URL, the size and the date.

A list of files is no proof for a vendor installer, for a version with a script in `pkg.local`, or over plain `http://`; and an administrator run refuses a download whose hash is not
the recorded one, whatever the list says.

Installs with no download at all are labelled "origin not verified" unless a registry
fingerprint matches (then "verified against registry"); a mismatch against the registry refuses the install.

## Hooks

`pkg.local\` holds trusted package-local Python modules (`PKG_MODULE_API = 2`): `track(ctx)` in a tracker, and `populate`,
`unpack`, `prepare` and `cleanup` (after a vendor installer) entry points elsewhere. A hook receives a typed context (`package`, `version`, `paths`, `http`,
`options`, `captures`, `reporter`) and may import only the standard library, what the gupkg bundle ships, `gupkg.hooklib`
and its own `pkg.local` folder; gupkg installs nothing for a hook. Version-directory scripts may use the network, because
Python cannot sandbox trusted code; an elevated run refuses a version directory or `pkg.local` that is not admin-only
before it imports anything.

## Development

Implementation and test guidance is in [_docs/development_guide.md](_docs/development_guide.md); the design that 1.0
implements is [_docs/rehaul_design.md](_docs/rehaul_design.md). The module overview is in
[src/gupkg/README.md](src/gupkg/README.md).
