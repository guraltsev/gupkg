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

## Install a program from the registry

```bat
gupkg registry sync                    :: once, then whenever you want a fresh catalogue
gupkg search editor
gupkg install vscode
```

The registry is the separate repository
[`gupkg-registry`](https://github.com/guraltsev/gupkg-registry). `--offline` on
`search` uses only the last synced catalogue.

## Install a program from GitHub Releases

Create `<root>\<name>\_check_updates\pkg.toml` with a tracker (see
[Getting started](getting_started.md)), then `gupkg update <name> --download-only` (ask
the vendor, download and prepare the version) followed by `gupkg install <name>`. `gupkg pkg new <name> --track github:OWNER/REPO` writes the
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
with `integrate = "none"` in its own `.gupkg\settings.toml` touches neither the registry nor the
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
gupkg list --broken --details      :: problems, with the App kind and checksum notes
gupkg info firefox                 :: everything known about one package
gupkg verify                       :: health: drift, App fingerprint, registry fingerprint, unverified installs
gupkg-manager status               :: one line per package from what is known here
```

`list`, `info`, `verify` and `gupkg-manager status` read only the local disk and the cached
registry, and are instant. Asking the vendors is `gupkg update NAME --check-only`, or
`gupkg-manager update --all --check-only` for every installed package.

## Update everything

```bat
gupkg-manager update --all --check-only   :: which packages have a newer version? changes nothing
gupkg-manager update --all                :: say what will happen, ask once, then ask each vendor, download, verify and switch
gupkg-manager update --all --yes          :: no questions (for scripts)
```

A failing package never stops the others; each package's outcome is reported and the
exit status is the worst one. Re-running after fixing a failure picks up what is left.
For a handful of packages, name them: `gupkg update a b c`. The registries are synchronised
once per run; offline, the last synchronised copy is used, with a warning.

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
[the checksum policy](operations.md#checksum-policy).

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
takes it again. If the older version is packed (`App.7z`), `switch` unpacks it first.

## Repair a machine

```bat
gupkg install <name>                  :: re-create shortcuts, PATH, shims without downloading
gupkg install <name> --refresh        :: also rebuild the program files
gupkg verify --fix                    :: repair what verify reported
gupkg self repair                     :: gupkg's own launch metadata
```

## Adopt a program you already have

1. Put the files where gupkg expects them: `<root>\<name>\<version>\App\...`
   (for example `%USERPROFILE%\opt\notepad2\4.2\App`).
2. `gupkg pkg new <name>@<version>` writes a starter `pkg.toml` (a shipped `App`).
3. Edit it to add shortcuts, `PATH` entries or shims, run `gupkg pkg check <folder>`,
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
running it; others are run with their silent arguments, and a script cleans up after them.
[installers.md](installers.md) has the recipe, step by step.

## Keep old versions, but small

```bat
gupkg pkg pack gimp                    :: every old version: App becomes src\App.7z
gupkg pkg pack gimp@3.0                :: only this one
gupkg pkg pack --all                   :: the old versions of every package
gupkg pkg pack gimp --test             :: pack nothing: try every level on a sample and suggest one
gupkg pkg pack gimp --level max        :: the smallest archive; hours for a large game
gupkg switch gimp 3.0                  :: go back: unpacks it, needs no network, then deletes the archive
```

To keep a copy on another drive, copy the packed version folder to `E:\Backup\gimp\3.0`; `gupkg install E:\Backup\gimp\3.0` installs it from there.

Close the old version first. If it still runs, the archive is made and its `App` stays; `gupkg cleanup gimp` deletes that later.
Going back and then forward again means packing again.

## Move saves and settings out of a program's folder

```bat
gupkg verify Teardown                  :: play once, then look: what it lists as added or changed is probably data
gupkg pkg persist Teardown saves options.xml
```

They are now in `<package>\data`, every version uses them, and `verify` is quiet. If it lists something you changed on purpose, such
as a mod, use `gupkg pkg accept Teardown` instead.

## Pack games into archives and install them from there

```bat
gupkg --root C:\Games source add games E:\Games       :: once: a folder on another drive that keeps packed versions
gupkg --root C:\Games pkg pack Teardown --test        :: a minute or two: what each level would save, and how long it takes
gupkg --root C:\Games pkg pack Teardown -o games      :: the root stays as it is
gupkg --root C:\Games pkg pack Teardown -o games --check  :: compare the checksum of a copy that is there, or certify it
gupkg --root C:\Games install Teardown                :: on another machine with the same source: the newest version
gupkg --root C:\Games update Teardown                 :: go to a newer version that is in the source
gupkg --root C:\Games install Teardown@1.0            :: go to an older one
```

Close the game and its launcher first: a file that is locked or changes meanwhile fails the command, and nothing is kept.
Many games are compressed already: when `--test` suggests `store` or `fast`, a slower level only costs time.
Compressing with the 2048 MB dictionary of `max` needs about 21 GB of memory (a smaller one is used on a machine with less), and unpacking
needs up to the size of the dictionary. Installing unpacks straight from the drive; the archive is not copied to the local disk first.

- To save space in the root and keep the old versions there, leave out `-o`: `gupkg pkg pack Teardown` turns each old `App` into `src\App.7z`.
- To release a new version of a game to your other machines, adopt it as a new version folder, pack it to the source, and run `gupkg update` there.
- Saves and settings that `persist` moved to `data` are not in the archive. Copy `<package>\data` yourself.
- A modded copy: `gupkg pkg accept Teardown`, then `gupkg pkg pack Teardown@2.0 -o games --as 2.0.local.1`. It is installed only by that full number.
- The drive has another letter now: `gupkg source set games F:\Games`.
- Nothing in the source is overwritten. To pack a version again, move its folder in the source away first.

## Take a package from one source only

```bat
gupkg install Teardown --from games      :: this once
gupkg link Teardown games                :: from now on; `gupkg link Teardown` ends it
gupkg info Teardown                      :: where its definition came from, and which versions the folders have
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

Recoverable `App` folders are dropped; shipped ones and the active one never are, nor one whose files changed, that is in use, or
whose download has no checksum in `pkg.toml` (the vendor may have replaced the file). Pack those: `gupkg pkg pack <name>`. Of a version with both `App` and `App.7z` the one
that is not needed goes, once both are known to be good.
`[cleanup] auto = true` in the settings makes `gupkg-manager update --all` clean up
afterwards.

## Read the logs

```bat
gupkg logs <name>                      :: list the logs of a package
gupkg logs <name> --path               :: print the newest text log
gupkg logs <name> --open               :: open it
```
