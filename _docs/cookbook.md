# Cookbook

Short recipes for common administration tasks. Each one is self-contained.
Commands assume `gupkg` is on `PATH`; in scheduled tasks use the full path.

## Conventions used by every command

- **Exit status:** `0` success, `2` you or the configuration need to change
  something (including usage errors), `3` the operation failed, `4` internal error,
  `5` declined or input needed, `6` the package needs a newer gupkg. Scripts can rely
  on these alone.
- **`--json`:** prints exactly one JSON document on standard output (human text goes
  to standard error) with `api`, `command`, `ok`, `exit_code` and one entry per
  target. `--plan` shows what a call would do without doing it.
- **Options go after the command**, except `--version`, `--help`, `--settings PATH`,
  `--root DIR` and `--sandbox DIR`.
- **Safe to repeat:** `install`, `update` and `verify --fix` can be
  rerun at any time; work already done is recognised and skipped.
- **Targets** are names (`firefox`, `firefox@135.0`, `main/firefox`)
  or paths. The command line has no `--all`; `gupkg-manager` is the program for
  batches.

## Install a program from the official source

```bat
gupkg source pull                      :: once, then whenever you want to see new packages
gupkg search editor
gupkg install vscode
```

The source `main` is the separate repository
[`gupkg-registry`](https://github.com/guraltsev/gupkg-registry). `--offline` on
`search` uses only its cache, as the last pull left it.

## Install a program from GitHub Releases

Create `<root>\<name>\_check_updates\pkg.toml` with a tracker (see
[Getting started](getting_started.md)), then `gupkg update <name> --download-only` (ask
the vendor, download and prepare the version) followed by `gupkg install <name>`. `gupkg pkg new <name> --track github:OWNER/REPO --dir <root>` writes the
starter.

## User, system and portable installs

```bat
gupkg install tool                   :: normal shell: user mode, %USERPROFILE%\opt, Start Menu and PATH of your account
gupkg install tool                   :: administrator shell: system mode, C:\opt, all users
gupkg install tool-portable          :: a portable package: state in <package>\data, for one user
gupkg --root E:\opt install tool-portable   :: a root on a stick (user mode)
```

The mode is that of the shell, and a run never touches the other mode's root: use a normal
shell for your packages and an administrator shell for the all-users ones (the Start Menu entry
"gupkg manager (administrator)" opens the manager that way). A portable package is a package of
its own (`<name>-portable`, `modes = ["portable"]`) and installs for a single user only. A root
with `integrate = "none"` in its own `.gupkg\settings.toml` touches neither the Windows registry nor the
Start Menu; `gupkg --root E:\opt shell` prints the `PATH` line to use.

## Install from a distribution folder or ZIP

A folder made by `gupkg pkg export` (or any `<name>\<version>\` folder with `pkg.toml`
and `install.cmd`) installs without gupkg being installed first, when it carries its own
gupkg:

```bat
<name>\<version>\install.cmd           :: double-click, or run; user mode
gupkg install C:\share\tool\1.0        :: with an installed gupkg: system mode from an admin shell, user mode otherwise
```

The installed gupkg copies the folder into the run's root (dropping the Mark of the
Web) and installs from the copy. Nothing is installed in place: to install where the folder stands,
make it a root of its own, `gupkg install <folder> --root <folder above the package name>`.

## See everything at a glance

```bat
gupkg list                         :: every package, version and status
gupkg list --outdated              :: a newer version is known here
gupkg list --broken --details      :: problems, with the App kind and notes on unverified installs
gupkg info firefox                 :: everything known about one package
gupkg verify                       :: health: drift, changed files of App, fingerprint of the source, unverified installs
gupkg-manager status               :: one line per package from what is known here
```

`list`, `info`, `verify` and `gupkg-manager status` read only the local disk, with the caches of the
remote sources, and are instant. Asking the vendors is `gupkg update NAME --check-only`, or
`gupkg-manager update --all --check-only` for every installed package.

## Update everything

```bat
gupkg-manager update --all --check-only   :: which packages have a newer version? changes nothing
gupkg-manager update --all                :: say what will happen, ask once, then ask each vendor, download, verify and switch
gupkg-manager update --all --yes          :: no questions (for scripts)
```

A failing package never stops the others; each package's outcome is reported and the
exit status is the worst one. Re-running after fixing a failure picks up what is left.
For a handful of packages, name them: `gupkg update a b c`. The remote sources are pulled
once per run; offline, their caches are used as they are, with a warning.

## Update unattended every night

Run the commands in Task Scheduler as the account whose packages they manage; a task that runs as a
normal user manages that user's root. The first prepares new versions every night and switches
nothing; the second switches once a week (it asks the vendors again and switches to the newest
version, whether it was prepared or not):

```bat
schtasks /Create /TN "gupkg prepare" /SC DAILY /ST 03:00 ^
  /TR "C:\bin\gupkg-manager.exe update --all --download-only --yes --json"
schtasks /Create /TN "gupkg update" /SC WEEKLY /D SUN /ST 04:00 ^
  /TR "C:\bin\gupkg-manager.exe update --all --yes --json"
```

`C:\bin` holds the system root's shims; for a user root use its own `bin` (`%APPDATA%\bin` by default).

For **system** packages (`C:\opt`) create the task with "Run with highest privileges": it then
works in system mode on the system root, and needs the gupkg installed in `C:\opt` (an elevated
run refuses any other gupkg tree). gupkg never asks for administrator rights itself.
gupkg never updates anything on its own; only a task you create does. A download that nothing
vouches for is installed and recorded as unverified under the default `checksum.missing = "install"`;
under `ask` it is skipped in a schedule (`ask` behaves as `refuse`); see
[the policy for download checksums](operations.md#download-checksum-policy).

## Prepare now, switch during a maintenance window

```bat
gupkg-manager update --all --download-only --yes   :: now: download and verify; nothing changes yet
gupkg-manager update --all --yes                   :: later: switch to the newest version (prepared ones are used)
```

## Alert on problems from a script or CI job

```bat
gupkg verify || echo gupkg found problems
gupkg list --outdated --json > outdated.json
```

## Roll back an update

```bat
gupkg switch <name> <older-version>
```

`switch` activates another local version and repairs the integration for it. Old
versions are kept until `gupkg cleanup`. The version you switch away from stays, and
`gupkg update` does not go back to it: it waits for something newer. `gupkg update <name>@<version>`
takes it again. If the older version is packed (`App.7z`), `switch` unpacks it first and keeps the archive.

## Repair a machine

```bat
gupkg install <name>                  :: re-create shortcuts, PATH, shims without downloading
gupkg install <name> --refresh        :: also rebuild the program files: from src here or in a source, else from the vendor
gupkg install <name> --refresh --ignore-saved  :: the same, but from the vendor and from no src
gupkg verify --fix                    :: repair what verify reported
gupkg self repair                     :: gupkg's own launch metadata
```

## Adopt a program you already have

1. Put the files where gupkg expects them: `<root>\<name>\<version>\App\...`
   (for example `%USERPROFILE%\opt\notepad2\4.2\App`).
2. `gupkg pkg new notepad2@4.2 --dir %USERPROFILE%\opt` writes a starter `pkg.toml` beside `App`. `--dir` is the root (`C:\opt` for all users);
   without it, the file goes into the folder that you are in.
3. Delete its `[source]` table, because the files are in `App` already. Edit it to add shortcuts, `PATH` entries or shims, run `gupkg pkg check <folder>`,
   then `gupkg install <name>`.

## Adopt a program that an installer unpacked (games)

1. Run the program's installer with `<root>\<name>\<version>\App` as the install folder (for example
   `C:\Games\Teardown\v1.0\App`).
2. Optionally, move the Start Menu shortcuts it made into `<root>\<name>\<version>\shortcuts\` (a folder inside the version
   directory, beside `App`; sub folders are fine). Without that folder, adopt searches your and the machine's Start Menu for
   links into this `App` and ignores the rest; when it finds none, `pkg.toml` is written without shortcuts for you to add.
3. In the version directory:

```bat
cd C:\Games\Teardown\v1.0
gupkg pkg adopt                        :: writes pkg.toml from the links, then installs in place
gupkg pkg adopt --no-install           :: only write pkg.toml; look at it, then `gupkg --root C:\Games install Teardown`
gupkg pkg adopt --force                :: replace an old-format pkg.toml (kept as pkg.toml.old)
```

The written `pkg.toml` lists every key of the format: what adopt found is active, everything else is commented out with an
explanation and an example, so adding a shim or a `PATH` entry means removing the leading `#` of its lines. The shortcuts go into the root's Start Menu folder, `integration.start_menu` (default `...\Start Menu\opt`). Give the games root
its own once, `gupkg --root C:\Games settings set integration.start_menu "%APPDATA%\Microsoft\Windows\Start Menu\Games"`. A
folder before each name is `adopt.shortcut_prefix` (empty by default) or `--prefix` for one call.

The root is the folder above the package, or above the grouping folders (marked with `gupkg-dir.toml`) that it is in, so
nothing is copied: `C:\Games\Indie\Teardown\v1.0` becomes the package `Indie/Teardown` of the root `C:\Games`. Uninstallers, links that point outside `App` and links to
missing files are skipped, and each skip is listed with its reason. A link into `current\App` or into the `App` of another
version of the same package is read as a link into this `App`, and the output says so for each such shortcut. Links that start
the same program with the same arguments make one shortcut (the first found); the others are listed as skipped. The root must
be writable by your account, because
gupkg keeps its state in `<root>\.gupkg`.

## Install a program from its installer, also from an external drive

Write a `pkg.toml` with `[source.installer]` and the hashes of the installer's files. `extract = true` unpacks an Inno Setup or GOG installer without
running it; others are run with their silent arguments, and a script cleans up after them. Put the installer into the folder `src` beside
`pkg.toml` and name it with `file = "setup.exe"`; the folder may also be in a local source on the drive.
[installers.md](installers.md) has the recipe, step by step.

## Put a game together from several files (DLCs, patches)

Name every further file as `[[source.extra]]`, and write a step that puts them where they belong. This is `D:\games\Teardown\2.0\pkg.toml`:

```toml
format = 2
description = "Teardown with its DLCs"

[source]
file = "teardown.7z"
sha256 = "0000000000000000000000000000000000000000000000000000000000000000"

[[source.extra]]
file = "dlc1.zip"
sha256 = "1111111111111111111111111111111111111111111111111111111111111111"

[[source.extra]]
file = "setup_dlc2.exe"
sha256 = "2222222222222222222222222222222222222222222222222222222222222222"

[[prepare]]
module = "pkg.local/combine.py"

[[shortcut]]
name = "Teardown"
target = "$App\\teardown.exe"
```

and this `pkg.local\combine.py` beside it:

```python
PKG_MODULE_API = 2

def prepare(ctx):
    for name in ctx.files:                 # in the order of pkg.toml
        ctx.unpack(name)                   # into App; a file that is there already is replaced
```

- Put each file into the folder `src` of the version, in the root or in the same version folder of any local source. Each one is looked for by itself, so
  one DLC may be in the root and the other on a drive. Only an installer and its `.bin` parts must lie in the same `src`. `certutil -hashfile FILE SHA256` prints the download checksum.
- Nothing runs and nothing changes until all files are there and have their download checksums. The message names every file that is missing.
- `ctx.unpack(name, folder)` unpacks archives and Inno Setup installers, also those of GOG, without running them; the folder is meant below `App`.
  `ctx.files[name]` is the path of the file itself, which the step can read, run and copy from, but not change or move. A patch program is run with `ctx.run([ctx.files["patch.exe"], ctx.paths.app])`.
- A version with other DLCs, or with one more, is a version of its own: a new folder with its own `pkg.toml`.
- `cleanup` deletes the old `App` only when it is packed or every one of the files can still be had. A packed version needs none of them.

## Install a Python program into an environment of its own

A populate script makes the environment in `App` and installs wheels into it, without a network. The Python that makes it is a package of the same root,
here `python-full`. It must be a complete Python: the package `python` of the source `main` is the embeddable one, which has neither `venv` nor `pip`.

```toml
format = 2
description = "A Python tool in its own environment"
requires = ["python-full"]

[source]
script = "pkg.local/environment.py"

[[source.extra]]
file = "tool-2.1-py3-none-any.whl"
sha256 = "0000000000000000000000000000000000000000000000000000000000000000"

[[shim]]
name = "tool"
target = "$App\\.venv\\Scripts\\python.exe"
arguments = ["-P", "-m", "tool"]
```

`pkg.local\environment.py`:

```python
import os
from gupkg.hooklib import HookError

PKG_MODULE_API = 2

def populate(ctx):
    python = ctx.scope.root / "python-full" / "current" / "App" / "python.exe"
    if not python.is_file():
        raise HookError(f"{python} is missing. Install the package python-full first.")

    # Temporary files go into the work folder and the settings of pip are ignored, because pip runs code from the one and obeys the other.
    # -B and the variable: write no bytecode into the folder of that Python.
    env = ctx.environment(PYTHONDONTWRITEBYTECODE="1", PIP_CONFIG_FILE=os.devnull)
    venv = ctx.paths.app / ".venv"
    ctx.run([python, "-I", "-B", "-m", "venv", venv], env=env)

    # Install the wheels and nothing else: without a network, pip fails when one of them needs something that is not among them.
    inside = venv / "Scripts" / "python.exe"
    ctx.run([inside, "-I", "-B", "-m", "pip", "--isolated", "--disable-pip-version-check", "install",
             "--no-index", "--no-cache-dir", "--no-compile", *ctx.files.values()], env=env)

    # Compile everything now, or the first use adds files to App. The exit status is ignored: some packages hold templates that are no valid Python.
    ctx.system.run([str(inside), "-I", "-B", "-m", "compileall", "-q", "--invalidation-mode", "unchecked-hash", str(venv / "Lib")], env=env)
```

- **Start programs with `python.exe -m`**, as the shim does. `App` is built in a work folder and then moved, so the `.exe` files that pip writes into `Scripts`, and `activate`, name a
  folder that is gone. `-P` keeps Python from importing a module that happens to lie in the current folder. For a program in the system root write `-I` instead: it also
  ignores the user's `PYTHON...` variables and packages, through which any program of the user could run code in an administrator shell; in the user root they may be wanted.
- **List every wheel**, also those that the program needs. On a machine with a network, `python -m pip download tool==2.1 -d src` fetches all of them; give each its
  `[[source.extra]]`, with a `download_url` too if you like.
- **Without wheels as files**, pip downloads them itself: put a list with `--hash` lines beside the script and replace `--no-index` and the files by `--require-hashes -r LIST`.
  What a script downloads is not kept by gupkg, and is gone when the index drops it.
- **The environment needs its Python.** `pkg pack` and `switch` restore the environment, but it works only while `python-full` is installed with the same minor version (3.14).
- **Python writes `.pyc` files** into its own `Lib` when it is used, and `gupkg verify python-full` lists them as added files. To avoid that, compile
  them once with `python -B -m compileall -q -f --invalidation-mode unchecked-hash Lib`, run in its `App`. Do that before you install `python-full` when you put its `App` there yourself.
  A `python-full` with a `download_url` has no `App` before; let a `[[prepare]] module` of it do the same with `ctx.run([ctx.paths.app / "python.exe", "-B", "-m", "compileall", ...])`.
- **In the system root** the script runs with administrator rights, and `ctx.environment` passes on nothing that the user set. Name only a Python that standard users cannot change, such as a package of the same root.

## Keep old versions, but small

```bat
gupkg pkg pack gimp                    :: every old version: writes src\App.7z and reads it back; deletes nothing
gupkg cleanup gimp                     :: now delete the App of the old versions that are packed
gupkg pkg pack gimp@3.0                :: only this one, also when it is the active version
gupkg pkg pack --all                   :: the old versions of every package
gupkg pkg pack gimp --test             :: pack nothing: try every level on a sample and suggest one
gupkg pkg pack gimp --level max        :: the smallest archive; hours for a large game
gupkg switch gimp 3.0                  :: go back: unpacks it, needs no network; the archive stays
```

To keep a copy on another drive, see the next recipe.

If the old version still runs, `cleanup` keeps its `App` and says so; close it and run `gupkg cleanup gimp` again.
Going back and then forward again needs only another `cleanup`, because the archive is still there.

## Keep the downloads, and move old ones to another drive

```bat
gupkg source add backup E:\gupkg-backup                 :: once: a folder on the other drive
gupkg settings set install.keep_sources root            :: keep every download from now on, in src of its version; or: backup
gupkg install gimp --refresh                            :: also for a version that is installed already
gupkg pkg backup gimp@3.0 --to backup --move            :: copy what 3.0 is made from, compare it, and delete it here
gupkg pkg backup gimp@3.0 --to backup --move --plan     :: only say what that would do
gupkg cleanup gimp                                      :: the App of 3.0 may go now, because the source can bring it back
gupkg switch gimp 3.0                                   :: needs the drive when neither App nor the vendor has it
```

A source that is named in `keep_sources` and is not connected costs you nothing but the copy: the installation goes on, and a warning says what was not kept. Connect it and run
`gupkg pkg backup NAME`. A small installer that downloads the rest by itself is kept too, but is of no use without its vendor. For a version from a script or from Git,
and to be independent of installers, keep the finished program instead: `gupkg pkg pack NAME -o backup`.

## Keep a program that you changed (mods, patches)

```bat
gupkg verify Teardown                                  :: what differs from the installed files
gupkg pkg pack Teardown@2.0 --as 2.0.local.1           :: pack the files as they are now as a version of their own
gupkg switch Teardown 2.0.local.1                      :: use it
gupkg switch Teardown 2.0                              :: and back
gupkg cleanup Teardown                                 :: after the first switch: delete the App of 2.0, whose files 2.0.local.1 has
```

Nothing has to be packed for the changed program to work, and `cleanup` deletes changed files only when a `.local.` version has all of them. But `pkg pack Teardown@2.0` refuses them, because 2.0 is what
the vendor sent. A `.local.` version is used only when you name it, and `update` goes past it. To get the original 2.0 again:
`gupkg install Teardown@2.0 --refresh`; the changed files are kept in `.gupkg\replaced`.

## Move saves and settings out of a program's folder

```bat
gupkg verify Teardown                  :: play once, then look: what it lists as added or changed is probably data
gupkg pkg persist Teardown saves options.xml
```

They are now in `<package>\data`, every version uses them, and `verify` is quiet. For something you changed on purpose, such
as a mod, see "Keep a program that you changed" above.

## Pack games into archives and install them from there

```bat
gupkg --root C:\Games source add games E:\Games       :: once: a folder on another drive that keeps packed versions
gupkg --root C:\Games pkg pack Teardown --test        :: a minute or two: what each level would save, and how long it takes
gupkg --root C:\Games pkg pack Teardown -o games      :: the root stays as it is
gupkg --root C:\Games pkg pack Teardown -o games --check  :: check a copy that is there, or certify it
gupkg --root C:\Games install Teardown                :: on another machine with the same source: the newest version
gupkg --root C:\Games update Teardown                 :: go to a newer version that is in the source
gupkg --root C:\Games install Teardown@1.0            :: go to an older one
```

Close the game and its launcher first: a file that is locked or changes meanwhile fails the command, and nothing is kept.
Many games are compressed already: when `--test` suggests `store` or `fast`, a slower level only costs time.
Compressing with the 2048 MB dictionary of `max` needs about 21 GB of memory (a smaller one is used on a machine with less), and unpacking
needs up to the size of the dictionary. Installing unpacks straight from the drive; the archive is not copied to the local disk first.

- To save space in the root and keep the old versions there, leave out `-o`: `gupkg pkg pack Teardown` packs each old `App` into `src\App.7z`, and `gupkg cleanup Teardown` deletes those that are packed.
- To release a new version of a game to your other machines, adopt it as a new version folder, pack it to the source, and run `gupkg update` there.
- Saves and settings that `persist` moved to `data` are not in the archive. Copy `<package>\data` yourself.
- A modded copy: `gupkg pkg pack Teardown@2.0 -o games --as 2.0.local.1`. It is installed only by that full number.
- The drive has another letter now: `gupkg source set games F:\Games`.
- Nothing in the source is overwritten. To pack a version again, move its folder in the source away first.

## Take a package from one source only

```bat
gupkg install Teardown --from games      :: this once
gupkg link Teardown games                :: from now on; `gupkg link Teardown` ends it
gupkg info Teardown                      :: where its definition came from, and which versions the sources have
```

## Pin a hash after an unverified install

```bat
gupkg install tool                     :: nothing vouched for the download: installed, recorded as unverified
gupkg install tool --skip-checksum     :: the same under checksum.missing = "refuse", this call only; https only
gupkg pkg pin tool                     :: shows URL, final URL, size and date, then writes the hash into pkg.toml
```

## Uninstall

```bat
gupkg uninstall <name>                 :: removes shortcuts, shims, PATH entries, environment values
gupkg uninstall <name> --purge         :: also deletes the package folder and its data (asks first)
gupkg uninstall <name> --purge --plan  :: which sources have a copy, whether it was read back, and what would be lost
gupkg cleanup <name> --keep 2          :: drop old Apps, receipts and logs; never runs on its own
```

`uninstall` removes exactly what the install record lists.

## Free disk space

```bat
gupkg cleanup --plan                   :: list everything the next line would delete, and why the rest stays; deletes nothing
gupkg cleanup                          :: the run's root: non-current Apps, receipts, work folders, logs
gupkg cleanup --bundled                :: also drop bundled gupkg copies in version directories (where `gupkg-location` or `PATH` would find another gupkg)
```

Recoverable `App` folders are dropped; those without an upstream and the active one are not, nor one whose files changed (unless a `.local.` version has exactly these files), that is in use, or
whose download has no download checksum in `pkg.toml` (the vendor may have replaced the file). Pack those first: `gupkg pkg pack <name>`. An old version with an `App.7z` loses its
`App` whatever `--keep` says, once both were read and have the same files, and so does one whose changed files are in a `.local.` version here; when that is only in a source, it needs `--keep 0`. A marker of a portable program that you changed is in no archive
and keeps its `App` too, until `pkg pack --as` has written it into the recipe of a `.local.` version. `cleanup` never deletes an `App.7z` or anything else in `src`.
A package of which gupkg cannot tell the active version is left alone, and the other ones are cleaned. `gupkg cleanup <name>` says what to do about it.
`[cleanup] auto = true` in the settings makes `gupkg-manager update --all` clean up
afterwards.

## Read the logs

```bat
gupkg logs <name>                      :: list the logs of a package
gupkg logs <name> --path               :: print the newest text log
gupkg logs <name> --open               :: open it
```
