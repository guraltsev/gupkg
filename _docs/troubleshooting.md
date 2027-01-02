# Troubleshooting

Find the message you saw, then apply the fix. Every `gupkg` error is printed once, prefixed with `ERROR:`. With `--json` the
same error is `{"code": ..., "message": ..., "hint": ...}` in the result document, and the **code** below is stable. The exit
status is `2` when something about your input or configuration must change (including usage errors), `3` when the operation
failed, `4` for an unexpected internal error, `5` when a question was declined or input is needed, and `6` when the package
needs a newer gupkg.

## First steps for any problem

```bat
gupkg verify                    :: drift, changed files of App, fingerprint of the source, unverified installs
gupkg pkg check <path>          :: lists every problem of a package definition at once
gupkg logs <package> --path     :: the newest log of the failed run
gupkg self status               :: is gupkg's own installation healthy?
```

## Messages and fixes

### Package definitions (`invalid-package`, exit 2)

| Message | What it means and what to do |
| --- | --- |
| `Unsupported pkg.toml format ('missing'): this gupkg reads only format 2; set format = 2.` | The file has no `format = 2` (a 0.17 file has none, or `format = 1`). 1.0 reads only format 2. |
| `Unsupported pkg.toml format (3): this package needs a newer gupkg ...` (exit 6) | The package is written for a newer gupkg than the one running. A package launcher then runs its bundled gupkg; otherwise update gupkg with `gupkg self update`. The same exit code is used for an unmet `requires_gupkg`. |
| `this gupkg ignores parts of pkg.toml that it does not know` | A note, not a fault: the package was written for a newer gupkg, or has a misspelled key. It works without that part; `gupkg self update` may add it. |
| `Unknown key 'x' in ...` | A typo, or a 0.17 spelling (`[origin]`, `[update]`, `[[bin]]`, `[[environment]]`, `targetPath`, `homepage`, `only_portable`). There are no aliases; the message names the key. |
| `version is not allowed: the version is the name of the version directory and the name is the package folder` | `pkg.toml` holds `version`, `localVersion` or `name`. Delete the line; the folder name is the identity. |
| `declares more than one [source]` / `[[origin.versions]]` | A version has exactly one `[source]`. Another version is another folder with its own `pkg.toml`. |
| `modes: "portable" does not say where a package installs` | `portable` is listed next to `system` or `user`. Remove it from `modes`; the `[portable]` table makes a package portable. |
| `a SHA-256 ... must be exactly 64 hexadecimal digits` (`checksum-invalid`) | A malformed `sha256`. A malformed value makes the version invalid and is never skippable. |
| `App is missing and no way to recover it.` | The version has no `App`, and there is nothing to make it from: no `App.7z` or named file in `src`, here or in a local source, and no `download_url` or populate script. The rest of the message names what was refused and the sources that are not connected. Connect the drive, restore the files, or add a `[source]` that fills them. Without an upstream, copy the `App` folder or the `App.7z` back, or install another version. |
| `... is not valid: ...` (`invalid-package`) | A version directory failed validation; the problems follow. Fix them and run `gupkg pkg check <folder>`. |
| `the tracker is invalid: ...` | `_check_updates\pkg.toml` has a problem; run `gupkg pkg check <package folder>`. A tracker must have `[track]`; a version directory must not. |
| `Error loading TOML config ...` / a syntax error with a line | `pkg.toml` or `settings.toml` is not valid TOML. |

### Finding and selecting packages

| Message | Code | What it means and what to do |
| --- | --- | --- |
| `package 'x' was not found in the root or any source` / `Path does not exist: ...` | `not-found` | Check the name or path. A name searches the root, the local sources and the caches of the remote ones (`gupkg source pull` refreshes those). |
| `... is not a version directory: its name is reserved or not a safe folder name` | `not-found` | The folder is `current`, starts with `.` or `_`, or has an unsafe name. Give the version folder. |
| `'x' is not installed; use gupkg install x` | `not-installed` | `switch`, `uninstall` and `update` only act on installed packages; `update` never installs. `update --check-only` and `update --download-only` also work on a package folder that is not installed. |
| `'x' is not a local package, so there is nothing to update; use gupkg install x` | `not-installed` | `update` needs a package folder in the root. Install the package first. |
| `'x' has no tracker to run` | `cannot-plan` | The package has no `_check_updates\pkg.toml` and no remote source gives one. Add one, or use `install` for a version that is already there. |
| `'x' has no version directory and none was written: ...` / `no valid version` | `no-version-known`, `no-valid-version` | The package root has no version and the vendor offered none (the reason follows). `gupkg update x --check-only` shows what the vendor offers and writes nothing. Or every known version is invalid: see `gupkg info x`. |
| `'x' is broken (...); run gupkg verify x --fix or gupkg install x` | `needs-repair` | The active version's integration or `current` is broken; a full `update` refuses it. Run `gupkg verify x --fix` or `gupkg install x`. |
| `'main/x' was not found in the cache of any source` / `'main/x' was not found in any source` | `not-found` | No remote source of that name has the package. `gupkg source list` shows the names; `gupkg source pull` refreshes the caches. |

### Scopes, modes and trust (`refused`, `untrusted-location`, `name-conflict`, exit 2 or 5)

A run has one scope: the mode of its process (an elevated process is system mode, any other is user mode) and one root. gupkg
never starts an elevated copy of itself, so none of these messages can be answered by a prompt; they say which shell to use.

| Message | What it means and what to do |
| --- | --- |
| `This package installs only system-wide. Run gupkg as administrator: use the Start Menu entry "gupkg manager (administrator)", or run in an administrator shell: gupkg <command> <name>` | The package's `modes` is `["system"]` and this run is a user run. Open an administrator shell (or the Start Menu entry) and run the command there. For an `update` of a package already installed in this root the message is `<name> <version> installs only system-wide, so it cannot be installed in this user root. The installed version <installed> keeps working.`: nothing to do, the installed version stays. |
| `This package installs only for a single user. Run gupkg without administrator rights.` | The package's `modes` are `["user"]` (older files: `["portable"]`) and this run is elevated. Run the command from a normal shell. `uninstall`, `verify` and `cleanup` are never refused this way. |
| `x cannot be installed: it would provide the shim 'y' (...), which the installed package 'z' already provides. Uninstall 'z' first, or use a package definition with a different name.` (`name-conflict`) | Two packages would put the same shim, shortcut or environment variable on the machine (`copyq` and `copyq-portable` do). Install only one of them, or uninstall the other first. Two targets of one call that clash are both refused. `verify` reports a clash that is already on disk and changes nothing. |
| `x cannot be installed: '<path>' already exists and no installed package owns it. Move or delete that file, or run the command again with --overwrite=orphaned-bin-files to replace it.` (`file-exists`) | A file in `bin` (a shim, its `.config.toml` or a wrapper) or a Start Menu shortcut is where the package would write one, and no install record of this root owns it (made by hand, left by another tool, or its package's record was lost). Nothing was changed. Move or delete it, or run again with the `--overwrite=` value the message names (`orphaned-bin-files`, `orphaned-shortcuts`, or both separated by a comma); the files are then replaced and the package owns them. `verify --fix` never replaces such a file. |
| `<path> is not inside this scope's root (<root>)` | A path names a folder outside the run's root (for example the other mode's root). A run reads and writes only its own root. A path into another root of the same mode selects that root by itself; when the message goes on `It stands in the root ...`, that root belongs to the other mode: run from the right shell. Otherwise the folder above the package holds no `.gupkg`, so it is not a root yet: give `--root`. A version directory outside the root (an unzipped distribution) is copied in; any other path is refused. |
| `the targets are in different roots, and a run works on only one: ...` | The command mixes a path into one root with a path into another, a name, or an unzipped download (the last two belong to the run's own root). Nothing was changed. Run gupkg once for each root. |
| `the install record says user; this package was moved between scopes` (`broken`) | The package was installed by the other mode. Reinstall it with `gupkg install <name>` in this run's mode, or run gupkg in the mode that installed it. |
| `no install record (made by an older gupkg); reinstall with: gupkg install <name>` (`broken`) | A package folder without `.gupkg\package.toml`. gupkg changes nothing in it by itself; `gupkg install <name>` rebuilds it and writes the record, and `install <name> --refresh` rebuilds the App too. When the version's `pkg.toml` is too old to be read, the message names `gupkg pkg adopt <version folder> --force` instead: it writes a new one from the Start Menu links and keeps the old one as `pkg.toml.old`; copy `[[path]]` and other rows over by hand. |
| `--root X is not admin-only, so it cannot be the system root: ...` | In an elevated run `--root` must be a folder only Administrators can change. |
| `--settings is not accepted in system mode: an elevated run reads only admin-only files` | An elevated run takes no `--settings`. Put the setting in the system root's `.gupkg\settings.toml`. |
| `settings schema 4 is no longer read; change it to schema = 5. ...` | A settings file of gupkg 1.1.17 or earlier. Write `schema = 5`, remove `[check_updates] sources` (`gupkg update` always asks the vendor now) and `[manager] checksum_missing`, and, if the default `install` is not what you want, set `[checksum] missing = "ask"` or `"refuse"`. |
| `settings schema 3 is no longer read; change it to schema = 5` | An older settings file. Write `schema = 5`; `[integration.system]` and `[integration.user]` became one `[integration]` table, the mode setting and the portable root setting are gone, and the schema 4 changes above apply too. |
| `Refusing <folder> in an elevated run: ...` (`untrusted-location`) | An elevated run never reads or runs a folder that a standard user can change. Use an admin-only folder, or run in a normal shell on a user root. |
| `an elevated gupkg must be installed in an admin-only root; run the system gupkg ...` | The gupkg tree an administrator started is user-writable (a user install, a bundled copy in Downloads, a source checkout). Run the gupkg installed in `C:\opt` instead, or install it with `gupkg-bootstrap.cmd -Scope system` from an administrator shell. |
| `This gupkg is installed in <root>, but the user root of this run is <other>, so `gupkg update gupkg` would look for it there. Run it from an administrator shell.` (`self update`, `self repair`) | These act on the root of the run. A system gupkg is updated from an administrator shell; a gupkg installed in another root, from a run on that root. |
| `<name> <version> is older than the active version <active>. Install it anyway?` (exit 5 with `--no-input`) | Answer yes, or pass `--allow-downgrade` (or `--yes`). `gupkg switch <name> <version>` goes back without asking. |
| `<name> has other version directories that are broken or not supported: ...` (exit 5 with `--no-input`) | Fix or delete those folders, or pass `--allow-other-broken-versions` (or `--yes`) to install anyway. |
| `The bundled Python is missing: ...` or an `ImportError` in gupkg itself | The install is damaged. `gupkg self status` shows which files differ from `MANIFEST.sha256`; install the release ZIP again with `gupkg-bootstrap.cmd`. gupkg never repairs or downloads its runtime. |
| A mode prefix in front of a name (`a target no longer names a mode`) | Remove the prefix. The mode of a run is the mode of its shell. |
### Download checksums (exit 2 or 3)

| Code and message | What it means and what to do |
| --- | --- |
| `checksum-missing` (status `skipped`): `<name> <version> was skipped: <url> has no SHA-256 for this version, and checksum.missing = "refuse". Run again with --skip-checksum to install it unverified once.` | Nothing vouches for the version (no hash from the tracker, from the recipe that a remote source has of that version, or from the version's `pkg.toml`), and `checksum.missing` is `refuse`, or `ask` with nobody to ask (no terminal, `--no-input`, a schedule) or answered no. Pin a hash (`sha256` in `[source]`, or `gupkg pkg pin` after an unverified install), add `--skip-checksum` to that one call, or set `checksum.missing` to `install`. Under the default `install` this is not an error: the version is installed and recorded as unverified. |
| `checksum-missing` with `skippable: false` (`a download without one is taken only from an https:// address`) | The address is plain `http://`, or a file on a drive or in a source. It is never skippable: add a `sha256`. |
| `checksum-changed` (exit 3): `<name> <version>: the vendor changed the file of version <version> without changing its version: ...` | Two known hashes of the version disagree (the tracker, the recipe of a remote source and the version's `pkg.toml`), or the download matches none of them. Nothing was installed, and **nothing overrides this.** Retry once (a corrupt or interrupted download); if it fails again the file changed upstream or was tampered with. For a repair or reinstall of an old version the message adds that this version can no longer be downloaded, and to run `gupkg update <name>` for the vendor's current version. Otherwise fix the declared hash after you verified the file yourself. |
| `checksum-mismatch` | The download is not what the version declares. **Nothing overrides this.** Retry once; if it fails again, treat it as `checksum-changed`. |
| `checksum-invalid` | A malformed hash, flag value or receipt record. The `version` and `field` are in the error. |
| `registry-fingerprint-mismatch` | A distribution folder is not the version that the source publishes under that number. Do not install it; get the distribution again from its source. |
| `checksum-discovery` | The tracker's `[source.checksum]` found no digest for the version (a missing sums file or entry, a fetch that failed). The version is written without `App` (D46); report it to the package author, or pin a hash yourself. |
| `<name> <version> runs vendor installer, and hooks.allow_vendor_installers is false` / a vendor installer without a pinned hash | A vendor installer runs only from a download that matches a pinned `sha256`, and only when `[hooks] allow_vendor_installers` is not `false`. It is never skippable. |

### Populating, installing and updating (exit 3)

| Code and message | What it means and what to do |
| --- | --- |
| `app-build-failed`: `... already holds an App; use --refresh to rebuild it` | Install with `--refresh` to rebuild an `App` that can be rebuilt. An `App` without an upstream is replaced only from an `App.7z` with the same files. |
| `app-build-failed`: `the populate step of x 1.0 left an empty App` | A populate script or `[[prepare]]` step produced nothing. Run it by hand; read the log of the run. |
| `app-build-failed`: `... has no upstream to make its App from` | The recipe names no address, file or script, and the files of `App` are not here. Restore them. |
| `unpack-failed` | The archive was refused or damaged: an entry that leaves `App`, a link, a device or stream name, encryption, or more than the entry, size or nesting limits (the message names it); or `require` files are missing. Do not extract it by hand into `App`. |
| `not-packed`: `... its files differ from the installed ones` | `App` holds something that was not installed. If it is data, move it with `gupkg pkg persist`; if it is damage, `gupkg install NAME@VERSION --refresh`; then pack again. If you changed it on purpose, `gupkg pkg pack NAME@VERSION --as VERSION.local.1` packs it under a version of its own. |
| `... is not what pkg.toml writes there, and no archive has it` | You changed a marker of a portable program. gupkg writes markers from the recipe, so `App.7z` has none of them. The pack itself is complete. To keep your change with the program, run the command that the message names: `gupkg pkg pack NAME@VERSION --as VERSION.local.1`. When a `.local.` version has the change already, the message names that one and `gupkg cleanup NAME`. |
| `not-packed`: `... are version VERSION.local.N already ...` | The files of today are packed already, so no second archive was made. `gupkg cleanup NAME` deletes the changed `App` when its version is not active (with `--keep 0` when the archive is only in a source); `gupkg switch NAME VERSION.local.N` uses the packed one. If that archive is damaged, move its version folder away and pack again. |
| `not-packed`: `... there are other files under this version already ...` | There is an `App.7z` of this version with other files, here or in a source. gupkg never replaces it. Pack the files of today with `--as`, or move the old archive away yourself. |
| `not-copied`: `<folder> has another recipe than ...`, `<file> is another file (...) than ...` (`gupkg pkg backup`, `pkg pack -o`) | The source has this version already with other contents, and nothing there is replaced. Neither side was changed. Look which one is right, move the other folder or file away, and run the command again. |
| `not-copied`: `... is not known to be the same as ..., and <source> is asked before <source> ...` (`gupkg pkg backup --move`) | After the move an installation would take the file of the first source. Nothing was deleted. Move that file away, or change the order with the command that the message names. |
| `not-copied`: `nothing was copied: ... active or next in line ...` (`gupkg pkg backup --move`) | `--move` takes only old versions. Run the command without `--move` to copy this one. |
| `gupkg cannot look for updates of itself, because ...\gupkg\_check_updates is missing` (`gupkg self update`, `U` in the manager) | An older bootstrap installed gupkg for one user without that folder. Copy the folder `gupkg\_check_updates` from the [release ZIP](https://github.com/guraltsev/gupkg/releases) into `<root>\gupkg`. When there is a newer release, `gupkg-bootstrap.cmd` does it too; without one it can refuse, because the version that `gupkg self update` installed "already exists and differs". |
| `it is not known whether it is installed (...)` (`list`, `info`, `verify`; `maybe installed` in the manager) | `current` is missing, and neither a note of an uninstall nor a shim or shortcut tells whether the package is in use. gupkg 1.1.29 and older left no such note, so this is no fault. `gupkg install NAME@VERSION` if you use it, `gupkg uninstall NAME` if not: either one settles it, and no version is deleted. |
| `nothing was deleted, because gupkg cannot tell which version is active (...)` (`cleanup`, `pkg backup --move`, `uninstall`) | `current` is missing or broken, and nothing says that the package was uninstalled; or `current` cannot be read. gupkg would not know which `App` is in use. If you use the program, run `gupkg install NAME@VERSION` with the version that you use (`gupkg verify NAME --fix` does not repair that). If you do not, run `gupkg uninstall NAME`: it deletes no version, and `cleanup` works afterwards. A package that gupkg 1.1.29 or older uninstalled is asked about once in this way. When `current` is an ordinary folder, move it away first; when it cannot be read, try again, and restart Windows if it stays so. |
| `not-copied`: `<source> is not connected, or that folder is not there` | Connect the drive. When another drive has its letter, nothing is written to that one; `gupkg source set NAME FOLDER` names the present place. |
| warning `... was not kept: ...` after an install or update | The program is installed; only the copy of its download could not be saved (`install.keep_sources`). The message says why. When that is solved: `gupkg pkg backup NAME`. |
| every command of an older gupkg fails with `unknown key 'install.keep_sources'` (`gupkg switch gupkg VERSION` warns of it) | You went back to gupkg 1.1.29 or older, which does not know this setting. Delete the line with `keep_sources` from `<root>\.gupkg\settings.toml`. Do not go back and forth between 1.1.29 and a newer gupkg on the same root: 1.1.29 deletes `src\App.7z` after `switch` unpacked it, and its `update` takes a `.local.` version by itself. |
| `its file list may name files that were changed and then accepted ...` | `gupkg pkg accept` of an older gupkg may have put changed files into `App.files`, so `cleanup` keeps this `App` unless an `App.7z`, of this version or of a `VERSION.local.N`, has exactly the same files. `gupkg install NAME@VERSION --refresh` installs the original, keeps the old files in `.gupkg\replaced` and makes that version the active one (`gupkg switch NAME VERSION` goes back); `gupkg pkg pack NAME@VERSION --as VERSION.local.1` keeps them as a version of their own. |
| `it has no file list, so gupkg cannot tell ...` | gupkg did not install these files, or an old gupkg did. The same two commands help; for a version without an upstream, `gupkg pkg pack NAME@VERSION` makes a list. |
| `The App stays as it is: nothing is here to make it from again.` (exit 2) | `--refresh` found no `App.7z` and no named file that it may use. Nothing was changed. Connect the sources that the message names, or put the file into `src` of the version. |
| `There is no a.zip, no b.zip in ...` (after `App is missing ...` or `The App stays as it is ...`) | Files of `[[source.extra]]` that the recipe needs are in no `src`, here or in a connected source, and have no address. Nothing ran and nothing was changed. Put each file into `src` of the version, or connect the source that the message names. |
| `cannot-plan`: `<folder> is in the way: it has no pkg.toml ...` | A folder with the name of the new version is there, but it is no version. gupkg writes nothing into it and deletes nothing. Move it away, or delete it if you do not need its files, and run the command again. An empty folder, or one with only a `src`, is not in the way. When there is another newer version, `update` takes that one, and this is a warning. |
| `<folder> has no pkg.toml, so it is no version` | The version you named has only a folder in the root, and nobody offers it. Put its `pkg.toml` there, or connect the source that has it. |
| warning `version 2.0 is passed over: <folder>\pkg.toml is not valid: ...` or `<folder>\pkg.toml of the active version is not valid: ...` | `update` leaves that version out, so "up to date" does not count it. Correct the file (`gupkg pkg check <folder>` shows what is wrong) or delete the version folder. |
| warning `<folder> could not be deleted and still has ...` or `the work folder <folder> (...) was left by a run that was stopped` | Files of a run that is over. A program held them open, or gupkg was stopped. The installed versions are complete without them. `gupkg cleanup NAME` deletes them a day after their last change. |
| `<file> is not used: a program has it open for writing` | The file in `src` may still be copied or downloaded there. Wait until that is done, or close the program, and run the command again. |
| warning `<file> has a path of 263 characters while it is unpacked in this root` (`gupkg pkg pack`) | The archive is good, but a computer without Windows long paths cannot unpack it in this root. Enable long paths there, or use a root with a shorter path. |
| `damaged-archive`: `... App.7z does not hold the files of its App.files` | The archive is damaged or belongs to other files, and there was no other place to take `App` from. The active version was not changed. Restore the archive from a copy. |
| `... is in use or cannot be changed; close the program ...` | A program from that `App` is running (or its folder is protected). Nothing was deleted. Close it, its launcher and its tray icon, and run the command again. |
| `package-files`: `... persist.toml ...` | The list of a package's data folders cannot be read, so nothing is replaced or deleted. Correct the file named in the message; `gupkg pkg persist` writes `format = 1` and `persist = [...]`. |
| `update` stays on a version though a newer one is here | You went back from it, so `update` waits for something newer. `gupkg update NAME@VERSION` takes it. |
| `archive-not-found`: `... cannot be unpacked: ...` | The file that `file` or `download_url` (`source:` or `store:`) names is not there, or an installer lacks a file of `[source.installer] files`. The message lists the folders it looked in and those that are not connected. Connect the drive or correct the list of sources (`gupkg source list`). An administrator does not see drives that were mapped in a normal session. |
| `checksum-changed`: `... changed or is damaged: its SHA-256 is ..., but pkg.toml names ...` | No store has the archive this version was packed into, but one has another file of that name. gupkg never deletes it; restore the archive from a backup or pack the game again. |
| `prepare-failed` | A `[[prepare]]` step failed (`rename` and `copy` need exactly one match and never overwrite). The staged `App` was deleted; nothing is half-installed. |
| `track-failed` / `network-error` | The tracker could not read its source (offline, a changed page, a rate limit; set `GITHUB_TOKEN` for GitHub). Nothing was written. A regular-expression that exceeds its deadline is reported with the pattern and address. |
| `hook-error` | A hook or populate script raised or failed, imported something it may not, or its folder is not admin-only in an elevated run. Hooks may import only the standard library, what the bundle ships, `gupkg.hooklib` and their own `pkg.local` folder. |
| `installer-failed` | The vendor installer failed or timed out, or it ended without an error but a file of `require` is missing. The stage is discarded, and the installer is not run again with another copy or for another version. |
| `integrate-failed`: `These effects were not applied: ...` | The files are in place but a shortcut, shim, variable or `PATH` entry failed (listed). Fix the cause and run `gupkg install <name>` again. |
| `verify`: `shortcut X.lnk is declared by <version> but was not applied` (or `was not updated`, `was not removed`) | An earlier install could not make this change, or `pkg.toml` was edited since. `gupkg verify <name> --fix` or `gupkg install <name>` applies it. |
| `effect-error` / `portable-error` | An effect or portable data hand-over was refused (for example a link in the way). The message names the path. |
| `package-busy`: `x is being changed by ... Wait for it to finish and run the command again.` | Another gupkg run holds the package. If it is gone, the next run removes the stale lock (`<package>\.gupkg\locks\package.lock`) once its process has ended. |
| `cannot-write` | The disk of the root is full or too small for what comes, or gupkg may not write to the folder. The message names the drive or the folder. No other copy and no other version is tried. Free some space, or close the program that uses the folder, and run the command again. |
| `io-error` | A file operation failed (permissions, a file in use, a path that is too long). The message names it; enable long paths and keep roots short for deep packages. |
| `io-error`: `<file> is in use by another program. The package is uninstalled: ... its folder ... is still there.` (`uninstall --purge`) | The integration and `current` are already removed; only the folder is left. Close the program, then run `gupkg uninstall <name> --purge` again. |
| `io-error`: `the Finish step failed: ... The package is now on <new>: `current` points to <new>; version <old> is kept.` (`update`, `install`, `switch`) | A step after `current` moved failed. `current` is not rolled back. `gupkg verify <name>` shows the state; `gupkg switch <name> <old>` returns to the old version. |
| `verify`: `<name> has versions ... but no active version (`current` is missing) and the shim ... is still in `bin`.` | The `current` junction was deleted. `gupkg install <name>@<version>` activates a version again, and `gupkg uninstall <name>` settles a program that you do not use (`gupkg switch` refuses a package with no active version, and `verify --fix` does not activate one). `gupkg self status` says the same of gupkg itself: run `gupkg install gupkg`, or the bootstrap again if gupkg does not start. |
| `needs-real-run` | A `--sandbox` run met a step that needs a real process (not git or 7-Zip). Run without `--sandbox`. |
| A new command or variable is "not found" | Windows gives new environment values only to new processes. Open a new terminal. |
| `fatal: ... Filename too long` while cloning (git packages) | `git config --global core.longpaths true`, and keep the package root path short. |

### Distribution folders and launchers

| Message | What it means and what to do |
| --- | --- |
| `... exists and differs from <distribution>; it was left alone.` (`DistributionRefused`) | The root already holds a different copy of that version. Compare it; delete it deliberately and install again. |
| `... is a link or junction; a distribution folder must contain only real files` / `holds more than N files` / `is nested deeper than N folders` | A distribution folder is copied only if it is plain and bounded. Export a clean one with `gupkg pkg export`. |
| `... changed while it was being copied; nothing was installed` | The source changed during the copy; run again. |
| `[gupkg] gupkg is not installed, and none is bundled with this package.` (exit 9009) | The folder carries no `gupkg\`, the root has no usable `.gupkg\gupkg-location` (the launcher prints `Skipped ...` and why) and no `gupkg.cmd` or `gupkg.exe` is on `PATH`. Run `gupkg-bootstrap.cmd` once. |
| `[gupkg] Cannot tell whether this run is elevated, so it is refused.` | The launcher could not read the integrity level (`whoami`); run it from a normal or an elevated shell with `%SystemRoot%\System32` intact. |
| `[gupkg] Refusing to run elevated: something this launcher would run can be changed by a standard user ...` | An elevated launcher found a folder a standard user can change. Install from the installed system gupkg instead: `gupkg install <folder>` in an administrator shell. An elevated launcher skips a `PATH` entry that a standard user can change and names it (`Skipped PATH entry ...`); but when the bundled gupkg or the gupkg named by `gupkg-location` cannot be trusted, it refuses to run (exit 1) and does not go on to `PATH`. |
| `[gupkg] The gupkg ... cannot handle this package; trying the next one.` | Exit code 6 from the gupkg the launcher tried first: it went on to the next one (bundled copy, `gupkg-location`, `PATH`). Update gupkg (`gupkg self update`). |
| `gupkg-bootstrap`: `No version directory ... was found` / `refusing an existing C:\opt that is not admin-only` | The ZIP or folder is not a gupkg distribution, or `C:\opt` was created by someone else. Fix its permissions or use the right ZIP. |
| A package launcher misbehaves with `%`, `^` or `"` in an argument | The launchers forward arguments through `cmd.exe`, which expands `%` and treats `^` and quotes specially. Run `gupkg ...` directly for such arguments, and avoid these characters in launcher arguments. |

### Vendor installers (`installer-failed`, exit 3)

| Message | What it means and what to do |
| --- | --- |
| `did not finish within N seconds` | It is slow, or it waits for an answer. Raise `timeout_minutes` in `[source.installer]`, or look for the argument that makes it silent ([installers.md](installers.md)). |
| `cannot be unpacked (status ...)` | `extract = true` reads Inno Setup installers up to version 6.0.5. Use `run` for another one ([installers.md](installers.md)). |
| `left out, install them yourself if the program asks for them` | Not an error: setups of DirectX or Visual C++ came with the program and were not run. |
| `starts only with administrator rights` | Try `/CURRENTUSER` if it is an Inno Setup installer, or run gupkg as administrator for a program for all users. |
| `these places outside App changed while the installer of ... ran` | A warning. The program is installed; a cleanup script can undo the changes. |
| `the data file ... is missing` / `has the SHA-256 ...` | The drive is not connected, or the file is not the one that `files` in `pkg.toml` pins. |

### Settings and sources

| Message | What it means and what to do |
| --- | --- |
| `settings` errors (`unknown key`, `must be one of ...`) | `settings.toml` failed the schema; `gupkg settings show` names the layer, `settings path` the file. `settings set` validates before it writes. |
| `source main could not be pulled, so its cache stays as it was: ...` / `..., so its cache is used: ...` | The download or its validation failed; the reason follows. Everything works with the recipes of the last pull. Check network access and the address (`gupkg source list`). |
| `there is no cache yet, and --offline asks nobody` | The source was never pulled. Run `gupkg source pull`, or drop `--offline`. |
| `source backup is a local folder: it is read directly and needs no pull` | Nothing is wrong. Only a remote source has a cache to refresh. |
| `source main: N packages with problems were skipped` | Each package is checked by itself. The others are usable. |

### The manager and UI programs

| Message | What it means and what to do |
| --- | --- |
| The manager shows no system packages, or the title says `user` | `gupkg-manager` manages the scope of its own process. Start it from an administrator shell, or from the Start Menu entry "gupkg manager (administrator)", for the system root; a normal shell shows the user root. There is no key that switches. |
| `gupkg: error: --settings and --sandbox are not passed on to gupkg-manager` | `--settings` and `--sandbox` before `manager`/`tui` are refused (`--root DIR` is passed on). Start the program itself: `gupkg-manager --settings PATH` (or `gupkg-tui --sandbox DIR`). |
| `update --all` exits 5 with nothing changed | There is no terminal and no `--yes`, or `--json` was given. Add `--yes`. |
| A package is skipped with `checksum-missing` in a schedule | `checksum.missing = "ask"` behaves as `refuse` without a terminal. Pin a hash, or set `checksum.missing = "install"` (the default) knowingly. |
| `gupkg-manager check-updates` or `gupkg-manager check` stops with "was removed" or "was renamed" (exit 2) | A command renamed in issue 038, often in an old scheduled task: use `gupkg-manager update --all --download-only` (prepare, switch nothing) or `--check-only` (report), and `gupkg-manager verify --all [--fix]` for `check`. Edit the task. The same holds for `gupkg check-updates`, `gupkg check`, `gupkg self check-updates`, `--check-registry`, `--check-upstream` and `--no-download`: each prints its new spelling. |
| A run ends without `run_end` | The call died without a result; read the log of the run (`gupkg logs <name> --path`, or `<root>\.gupkg\logs`). |
| A call that does not exit after its result | It is stopped after 15 seconds and its result is used with a warning; a cancelled call that does not stop is killed after 30 seconds. |
## A security warning when running install.cmd, or SmartScreen and Smart App Control

A distribution that you downloaded with a browser has the Mark of the Web on the ZIP. Extracting it with Explorer
(or "Extract All") puts that mark on **every** extracted file; extracting with `tar -xf` or with the bootstrap script puts it
on none, and `Unblock-File` on the ZIP before extracting (or ticking Unblock in the ZIP's Properties) clears it.

| What you see | What it means and what to do |
| --- | --- |
| "Open File - Security Warning: The publisher could not be verified" when you double-click `install.cmd` | The first script of a freshly extracted download is held until you click **Run**. Nothing runs before that. Click Run once; what gupkg writes afterwards carries no mark (the copy into a root drops it, and so does `update`), so later launchers do not ask. To avoid the question, unblock the ZIP before extracting it. |
| Windows protects your PC (SmartScreen) or blocks an `.exe` of the bundled gupkg (Smart App Control) | The bundled `python.exe` and the shims are marked like everything else in the extracted folder. Unblock the ZIP **before** extracting it, or run `gupkg-bootstrap.cmd` (it unpacks without marks). On a machine with Smart App Control turned on, an unsigned program can still be refused; this has not been verified on such a machine (manual check 033-7 in tests/manual_smoke.md), so report what you see. |

## Cleaning up

`gupkg cleanup` removes old `App` folders, receipts, work folders, old caches of remote sources and logs, and never runs on its own. It removes no `App.7z`
and nothing else in `src`. A work folder goes when it did not change for a day; younger ones are named with their size.
An old `App` that stays for a reason that you can change, such as a source that is not connected or a missing download checksum, is named with that reason; `gupkg cleanup --plan` gives the reason for every version. By hand,
when no `gupkg` is running:

- `<package>\.gupkg\work\` &mdash; disposable download and staging space.
- `<package>\.gupkg\locks\` &mdash; a stale lock from a killed run (the next run removes it too).

Never delete the version folder `current` points to, or `<package>\.gupkg\package.toml` (the install record that `uninstall`
uses to remove exactly what was installed).

## Still stuck

Re-run with `--json` and keep the output: it contains the exact status, exit code, warnings and errors. Add `gupkg logs <name>
--path` and the log it names, the `pkg.toml` (with secrets removed), and the output of `gupkg --version`.
