# Issue 044: One layout for the root, the sources and the backup

Status: implemented (steps 0 to 7), reviewed, released as 1.1.30, 2027-01-02; section 13 says what is open. "Today" in the text means 1.1.29. Replaces issue 043 as the design for where the files of a version
come from. Issue 043, a design note with details of the owner's machine, is not in the repository. Facts about the code are those of commit `ba8b683` (1.1.29).

## 1. Need

The owner wants five things, and fewer notions than today:

1. recipes that have a URL and no files;
2. a download that is also saved, in case the vendor takes it down;
3. a saved download that can be moved to a backup location;
4. updates that also look at the versions in the backup location;
5. an `App` packed into `App.7z`, used instead of the URL.

Today `[source] shipped = true`, `$Src/`, `source:`, `store:`, "packed" versions, folder sources and registries each have rules of their own.

## 2. The model

**A package has the same layout in every place.**

```text
<name>\<version>\
    pkg.toml  pkg.local\   the recipe
    src\                   what App can be made from (optional)
    App\                   the program (optional)
    App.files              the file list: the SHA-256 of every file of App
```

| Word | Meaning |
| --- | --- |
| **root** | what is installed, and recipes that the owner put there |
| **source** | a place that packages come from: a local folder, or a remote address |
| **cache** | gupkg's local copy of a remote source |
| **pull** | refresh the cache from the remote source |

- A cache belongs to gupkg: a pull replaces it. Nothing that cannot be had again is written there, so a remote source cannot be a backup location.
- The root belongs to the owner. A pull never writes there. A recipe enters the root when its package is installed or updated, or when the owner puts it there.
- **Two differences remain between the kinds of source.** A remote source gives recipes only: a `src` in a cache is ignored, and the checks of a repository
  (`catalog/registry.py`, `gupkg_registry/validate.py`) report one. `pkg check` does not, because it also judges folders in the root. And only
  a remote source gives recipes for new versions (`_check_updates`), as today.
- **The package gupkg takes no part in this.** As today, it comes only from its own recipe: no source, no `src`, no packing, no keeping and no backup.

### 2.1 A version name stands for one set of files

**Files that somebody changed are not that version any more.** To be kept, they get a version name of their own, `2.0.local.1`. So for `2.0` the packed program, the saved download and the address of the vendor are
interchangeable, and gupkg never has to ask whose files it has.

A version is one of two kinds:

| | Has an upstream | Has no upstream |
| --- | --- | --- |
| `[source]` | an address, a script or `file` | none |
| Examples | 7zip 26.06; a game with its DLCs; a tool with its own Python environment | an adopted game; a program that was changed by hand |
| What the version *is* | what the recipe builds from its files with its steps | the files in its `App` |
| `App` can come back from | `App.7z`, the raw files, the addresses | `App.7z` only |

**What the steps of a recipe make is part of the version.** Several vendor files that a script combines, or a Python environment that it creates in `App`, are no changes: they are the installation. The file list is written after the
last step, so it has them, `verify` expects them, and `pkg pack` packs them. Only what changes `App` *after* that is a change.

**Another recipe that gives other files is another version**, too. A DLC that is added to an installed `2.0` needs a new version folder, `2.0.local.1`, with a recipe that names it. A recipe that had the DLC from the start is simply
`2.0`. Names with `.local.` are the right ones for everything of the owner's own, with or without an upstream: `2.0.local.1` sorts after `2.0` and before the vendor's `2.0.1`. `2.0.dlc1` sorts after `2.0.1` and would hide that update.

### 2.2 Two checksums

| | Download checksum | File list |
| --- | --- | --- |
| Where | `[source] sha256` | `App.files` |
| Of what | one file that a vendor offers; each file of a recipe has its own | every file in `App` |
| Says | this is the file that the recipe means | this is the program as it was installed |
| Written by | the author of the recipe, or the check for new versions | gupkg, after the last step of an installation; for a version without an upstream also when it is adopted or packed |
| Checks | a download, and a raw file in `src` | `App` (`verify`, `cleanup`, `pkg pack`) and an unpacked `App.7z` |

- Neither stands in for the other. A good download checksum says nothing about the present `App`, and a file list says nothing about a download. The one exception is as today: a list that a repository publishes can
  vouch for a download without a checksum, after it is unpacked.
- Two builds of one version may give different lists, because some installers and steps write a date or a path. So a difference between two lists does not prove a fault. An `App.7z` is checked with the list that was made with it.
- **For a version with an upstream, gupkg writes a list only when it built or unpacked that `App` itself.** Today `install` and `switch` also make one from files that are already there, which would pass changed files off as the
  vendor's. That stays only for versions without an upstream.
- `App.certificate` is neither. It only says that a copy of an `App.7z` was read back and has not changed since.
- Messages say "download checksum" and "file list", never just "checksum".

### 2.3 Names

`<root>\.gupkg\cache` exists already and holds downloads. Messages and documents call it the *download cache*. The caches of remote sources stay in `<root>\.gupkg\registry\<name>`.

## 3. How `App` is made

If `App` is there, it is used. Otherwise the first of these that is there and is accepted makes it:

1. `src` of the version folder in the root;
2. `src` of the same version folder in each local source, in their order;
3. `download_url` or `script` of the recipe.

In one `src`, `App.7z` comes before the raw file.

| In `src` | It is | What gupkg does |
| --- | --- | --- |
| `App.7z` | a finished program | unpacks it and compares it with `App.files`. It skips the unpack options, the installer, the script and `[[prepare]]`. Portable markers and the data in `<package>\data` are put back, as today, because they are not in the archive |
| a raw file that the recipe names (3.1, 3.2) | what a vendor offers | checks its SHA-256, then treats it like a download |
| any other file | nothing | leaves it alone |

**Which `App.7z` is accepted.** One that has exactly the files of the `App.files` beside it, and that belongs to this package: the `pkg.toml` beside it is identical to the one in the root, or its list is that of the
root. This matters because a source knows a package only by its last folder name. An archive without a list beside it is accepted only from the root.
For a version **without an upstream** (and for one with `shipped = true`) the same recipe says nothing, because such recipes are often alike and the files are the version. When the root has an `App.files`, only an archive with that
list is accepted, from a source as from a folder that the user named.

Each raw file is looked for by itself, so one may come from the backup and another from its address. All are there and checked before the first step runs.

A file that is refused gives a warning that names it, and the next place is tried. If no place is left, the command stops, changes nothing, and names the refused files and the sources that are not connected. For a
version without an upstream that is the case as soon as its `App.7z` cannot be had, also with `--refresh`.

`gupkg install NAME --refresh --ignore-saved` uses no `src` and goes to the address. It is the way to take a file that the vendor replaced without a new version number. A `sha256` in the recipe still refuses the new file.

`--refresh` keeps files that differ from the list in `<package>\.gupkg\replaced`, as today.

An installation never copies `src` into the root. It changes a source only to keep a download there (section 4). An administrator run makes a temporary copy in `.gupkg\work` only in the cases of 3.2, which hold for the main file and for `App.7z` too.

### 3.1 The raw file

```toml
[source]
file = "setup_old_world_74111.exe"     # a file in src
sha256 = "..."
```

- `file` names a file that somebody put into `src`. It is a path with `/` and follows the rules of `$Src/` today. With `file`, a `sha256` is required.
- `file` may stand beside `download_url`. Then the saved file is used first and the address is the fallback. It is invalid with `script`, with `kind = "git"`, and in `_check_updates`.
- The data files of an installer (`[source.installer] files`) lie beside `file`. They need `file` without `download_url`, because an address offers one file only.
- **A recipe that has only a `download_url` needs no change.** When gupkg saves its download, it writes `src\saved.toml` beside it:

```toml
[[file]]                         # one for each saved download
file = "7z2606-x64.exe"          # the name in src
name = "7z2606-x64.exe"          # the name that the vendor gave it
url = "https://..."
sha256 = "..."
```

An entry counts for a file of the recipe with the same `download_url` and, if the recipe has one, the same `sha256`. `file` in the recipe wins over the note. The name of the vendor is kept because gupkg decides by it what
kind of file it is, and the address often does not show it (`.../stable`, `get.php?file=setup.exe`). A source may be written by others, so `file` in the note follows the rules of `file` in the recipe, and `name` goes
through `safe_file_name`.

- `App.7z`, `App.certificate` and `saved.toml` are reserved in `src`, in any letter case. `file` may not name them. A download with such a name is saved with `vendor-` before it.
- A file with another hash that has the name already is never overwritten, and neither is its entry. A new download from the same address is kept under a free name with an entry of its own; the last entry for an address counts. A file
  without an entry that has the name is left alone: the download is then not kept, and the warning names that file.

**A recipe without a `sha256`.** The note then shows that the copy has not changed, not that the download was genuine. The installation stays "unverified" and `checksum.missing` decides, as for the
download. An administrator run does not accept such a file, and a vendor installer always needs the `sha256` of the recipe.

### 3.2 Several files: DLCs

```toml
[source]
file = "setup_game_2.0.exe"            # or download_url
sha256 = "..."
[source.installer]
extract = true

[[source.extra]]
file = "setup_game_dlc1_2.0.exe"       # the name in src; always needed
sha256 = "..."                         # always needed
download_url = "https://..."           # optional

[[prepare]]
module = "pkg.local/add_dlcs.py"
```

- gupkg finds, downloads, checks and keeps an extra file like the main one. **It does not unpack it by itself**: how the parts go together is the business of the script.
- **Extra files are used where they are, without a copy.** gupkg holds each one open from the check to the end of the last step, so that Windows lets everybody read it and nobody change, rename or delete it, as for the main file. A
  download has another name in the download cache; it gets a hard link with its `file` name in the work folder, and the link cannot be used to write either while the file is held.
- There are two exceptions, and the run names them with their size before it copies. A download is copied when a hard link is not possible. An administrator run copies
  a file that does not lie on a local NTFS drive, and one that may be *started* as a program from a folder that standard users can change (a DLL could be put beside it), unless a hard link in the protected work folder does the same. Everything else is read in place: the path is taken from the open
  handle, because a junction or drive letter above the folder could be pointed elsewhere later.
- Files that need each other, such as an installer and its `.bin` parts, must lie in the same `src`.
- The script gets their paths as `ctx.files["setup_game_dlc1_2.0.exe"]`, and `ctx.unpack(file, folder)`, which unpacks archives and Inno Setup installers with the tools and the limits of gupkg. A script that is not written in
  Python gets the paths in its JSON document.
- `[[source.extra]]` also goes with `script`. Then there is no main file, and the script builds `App` from the extra files alone. This is the form for parts of equal rank.
- `[[prepare]]` also runs after a `script`. Today it is silently ignored there.
- It is invalid with `kind = "git"` and in `_check_updates`.
- An extra file without a step that could use it is a problem that `pkg check` reports.

### 3.3 Steps that create something: a Python environment

A step may create a virtual environment in `App`. Five things have to be right, and the guide gives a recipe that does them. (Tried with a real environment of Python 3.14, also after packing and unpacking with 7-Zip.)

- **The Python that makes it** is named by the recipe: a package in `requires`, started by its path. gupkg's own Python, which runs the step, has neither `venv` nor `ensurepip`. A system package may use only a Python in a folder that standard
  users cannot change, because the step runs with administrator rights.
- **The place.** `App` is built in a work folder and then renamed. The `.exe` files that pip writes into `Scripts` hold the path of the environment and break by that. Shims therefore start `$App\.venv\Scripts\python.exe -m tool`, which
  does not depend on it.
- **Bytecode.** Python writes `.pyc` files beside modules when they are first used, which `verify` would report as changes. The step compiles all modules at the end, with
  `compileall --invalidation-mode unchecked-hash`, because the usual mode writes them again when file times change. It ignores the exit status: some packages hold templates that are no valid Python.
- **Packages from the network.** What a step downloads by itself has no download checksum and is not kept. Wheels are best named as `[[source.extra]]`; then pip installs from them without a network. Otherwise the step uses pip with
  `--require-hashes`.
- **The base Python** is outside `App`. An `App.7z` restores the environment, but it works only while that Python is installed.

### 3.4 `shipped`

- A version without an address, a script or `file` has no upstream, and `[source]` can be left out.
- `shipped = true` without an upstream has no effect today either: the parser gives the same result without it. gupkg stops writing it.
- `shipped = true` *with* an upstream protects `App` from `cleanup` and `--refresh`. That stays for files that have it; none in the owner's three roots does. `pkg check` and the documents no longer offer it.
- `list --details` says "no upstream" instead of "shipped".

## 4. Keeping downloads

```toml
[install]
keep_sources = "none"        # the default; or "root", or the name of a local source
```

| Value | After a successful installation or update |
| --- | --- |
| `none` | nothing is kept (the download cache is as today) |
| `root` | every download of the recipe and the note are in `src` of the version folder in the root |
| a source, such as `backup` | the recipe, every download of it and the note are in the same version folder of that source |

- The files were checked when they were downloaded, and are kept after `App` was made. With `root` they are moved from the download cache into `src`, so that they do not lie on the disk twice (copied only when the cache is on another drive or the file has a second name); into a source they are copied.
- A failure to keep it never fails the installation. It is a warning, in the result too.
- What a step or a `script` downloads by itself is not kept, and neither is a `git` checkout. The run says so for `script` and `git`. A small web installer is kept but is useless without its vendor. gupkg cannot see that; the guide says it.
- `source add` and `source rename` refuse the names `none` and `root`. `source rename` changes `keep_sources` with the name; `source remove` refuses a source that it names.

## 5. The backup location

`gupkg pkg backup NAME[@VERSION]... [--to SOURCE] [--move]` copies the recipe and everything in `src` to the version folder of a source. Without `--to` it is the source that
`keep_sources` names. If `src` has no `App.7z` and not all raw files, the missing ones are fetched first, from the download cache or the vendor, and only the recorded download checksums are accepted. A version that has nothing to
copy is refused, and the message names `pkg pack`.

**One rule for everything that writes into a source** (`keep_sources`, `pkg backup`, `pkg pack -o`):

- The source is a connected local folder outside every gupkg root, after links and mount points are resolved (`require_outside_roots`).
- `App.files` goes into a source only together with an `App.7z`. A raw file needs only its hash.
- If the version folder exists, its recipe must be the same: `pkg.toml` with the same meaning (comments, order and a `shipped` without effect do not count) and the same files in `pkg.local`. The source keeps its own text. If it has an `App.7z` and this run is to write one, its `App.files` must name the same files with the same hashes; times do not count. Missing files are then added. **No recipe and no file in
  `src` that is there is ever replaced**; only the certificate of an archive is, as today. On any difference the command stops and names the folder, which the owner can move away. If the files are the owner's own, it also names `pkg pack --as`.
- A new version folder is made beside its place and appears with one rename, as today. Into an existing one, each file is written under a temporary name and then renamed, `App.files` before `App.7z`. In both cases every file is flushed to
  the disk, read back and compared before the rename. A copied `App.7z` gets its certificate, as with `pkg pack -o` today.
- An administrator run writes only to a folder that standard users cannot change, as today. For the system root the way to an ordinary external drive is `keep_sources = "root"` and copying the version folder from a normal shell. The message says so.

**`--move`** then deletes from `src` in the root the files that are now in the source, whether this run copied them or found them there, and nothing else. Each one is
compared completely in this run before the first is deleted, and gupkg must find exactly that file when it looks in the source as an installation would. It is refused when a source that is asked earlier has another file for this version, and when only the active or the next version is left. If one fails, `src` stays complete. It is refused for the active version, and for one that waits
to be activated, when that has no `App`. For an old version without `App` the run says that the version now needs that source.

## 6. Packing and cleaning

`gupkg pkg pack NAME[@VERSION]` writes `src\App.7z` and reads it back completely. It works for the active version too, and deletes no `App`. With `-o SOURCE` the archive is made in that source, without needing the
space in the root.

**What may be packed.** An archive must be what its version name says:

- A version **without an upstream** is packed as its files are now.
- A version **with an upstream** is packed only if `App` has exactly the files of its list (2.2). If files were changed or there is no list, `pkg pack` refuses and names the files and the ways out below. `--refresh` makes a list.
- **With `--as`**, every version is packed as its files are now.
- Programs that update themselves are packed as they are, as today (`is_self_updating`: names ending in `-autoupdate`, `msys2`, `latex-toolkit`).

**An `App.7z` that is there already:**

- One with the same files, by name and content, is kept. A damaged one is replaced, in the root only, after the new one was read back.
- One with *other* files, in the root or in a connected source, is never replaced. `pkg pack` refuses and names `--as`. So a version without an upstream cannot become two different ones either.
- The list is written only after the new archive was read back. Until then, the old list still fits the old archive.
- One list describes both `App` and the archive in the root. So when a version with an upstream is built again and its new list differs, the `App.7z` goes with its old list to `<package>\.gupkg\replaced`, and the run says so.

**`--as VERSION.local.N`** makes a new version folder, in the root or with `-o` in a source. The old version and the active version stay as they are, and the run prints `gupkg switch NAME VERSION.local.N`.

- The part before `.local.` must be that of the packed version, so that it sorts right. A version folder that exists is refused. So is a second archive of the same files: the message names the version that has them.
- The new recipe is the old one **without `[source]` and `[[prepare]]`**, because the archive is the finished program. Everything else stays. Paths of `gupkg pkg persist`, which belong to the package and not to the version, are added to its
  `[portable] persist`, so that it also works in another root. No existing `pkg.toml` is changed.
- Data in `<package>\data` is not in the archive, and the run says so, as today.

The older command `pkg pack VERSION-DIR -o STORE` (`packing.py`) is removed. It writes `shipped = true` and `store:`.

**`pkg accept` is removed.** It made changed files the reference of a version that is called after the vendor's, which is the ambiguity that 2.1 rules out. `verify` and `pkg pack` name these ways out instead:

| The files differ because | Do |
| --- | --- |
| the program keeps data there | `gupkg pkg persist NAME PATH` |
| they are damaged, or the original is wanted | `gupkg install NAME --refresh`; a version without an upstream needs its `App.7z` for that |
| they were changed on purpose | nothing: the program works, and `cleanup` does not delete it. To keep them for good, `gupkg pkg pack NAME@VERSION --as VERSION.local.1`. After that `cleanup` deletes the changed `App` of the old version |

`gupkg pkg accept` prints these ways and changes nothing.

**Only `cleanup` deletes an `App` to save space.** `switch` no longer deletes the archive after unpacking it, and `cleanup` deletes nothing in `src`.

| An old version has | `cleanup` |
| --- | --- |
| an `App.7z` in the root with the files of `App`, read completely | deletes `App`, whatever `--keep` says |
| the same in a connected source | may delete `App`, within `--keep`, as today |
| every raw file in the root or a connected source, with the checksums of the recipe and no `[source.installer] run` | may delete `App`, within `--keep` |
| for every file that the recipe names, either that or an address with a `sha256`, **and**, with a script, its inputs as today; or a Git commit | may delete `App`, within `--keep`, as today |
| anything else | keeps `App` and says why |

- `App` must have exactly the files of its list, as today. An `App` with changed or possibly accepted files is deleted only when an `App.7z` of a `VERSION.local.N` of the same package, in the root or a connected source, has exactly its
  present files, read completely directly before. An edited marker counts as saved only when the recipe of that version writes its present text.
  When that archive is in the root, this happens whatever `--keep` says; when it is only in a source, with `--keep 0`. Such an `App` takes no place among the versions that `--keep` keeps.
- **`cleanup` and `pkg backup --move` need to know which version is active.** When `current` cannot be read, leads nowhere, or is missing although the package has an install record, they leave the package alone and say how to settle it:
  `gupkg install NAME@VERSION` if it is used, `gupkg uninstall NAME` if not. An uninstallation leaves a marker, so that the two can be told apart. gupkg 1.1.29 took such a package for an uninstalled one, and its `cleanup` could delete the active `App`.
- Whether the steps themselves can still run, gupkg cannot know: the vendor of a Python package may be gone. `pkg pack` is the safe way for such a version, and the guide says so.
- Old versions of gupkg itself, which cannot be packed, and programs that update themselves follow the rules of today.

An old version is made small with `gupkg pkg pack NAME@VERSION` and `gupkg cleanup NAME`. `pkg pack` prints the second command.

`uninstall --purge` deletes the `src` in the root and names it before, as today. It also says which sources have a copy of the raw file, checked by its hash.

## 7. Versions and updates

- `update` takes the highest of the vendor's version and those in the sources, as today.
- **A version with `.local.` is taken only when it is named**, in the root as in a source: `gupkg switch NAME 2.0.local.1` or `gupkg install NAME@2.0.local.1`. Today `update` switches to one in the root by itself. When one is active, a newer version
  of the vendor is offered as for any other.
- If the vendor and a source have the same version, the recipe of the vendor is taken, because it may have been corrected since. Its files still come from the source when section 3 accepts them. When the vendor cannot be asked, the recipe of
  the source is taken, and the run says so.
- A version folder in a local source counts when its `App` can be made: from `src`, or from the address in its recipe. Today one with only a URL is refused there.
- **A file in `src` never stands for another version and never stops the question to the vendor.** It only replaces the download of its own version.
- A version that only a source offers and that cannot be made (its address is dead, its file is damaged) is left out with a warning, nothing of it stays in the root, and the next best version is taken, as today. For `update` the active
  version is one of them: the package is then up to date, with the warning. Only when there is no other, the command fails with the first reason. A full disk is no such case: the command stops.
- When the vendor cannot be asked, `update` says so and uses what the sources have, as today.
- The result always says both facts: whether the vendor was asked, and where the file came from.
- `install` and `update` pull the remote sources once per run and use the cache with a warning when that fails, as today. `gupkg source pull [NAME]` does it alone. It is the new name of `source sync`, which stays as an alias.

## 8. Trust

- A raw file is accepted by the `sha256` of the recipe in the root, wherever the file is.
- An `App.7z` has no checksum in the recipe. It is compared with the list beside it, so the owner of that folder vouches for it. That is why a `src` in a cache is ignored.
- An administrator run takes recipes and `App.7z` only from folders that standard users cannot change, as today.
- Links below `src` are refused, as today.

## 9. Old files

| Found | Meaning |
| --- | --- |
| `download_url = "$Src/FILE"` | the same as `file = "FILE"`. `install NAME --refresh-definition` writes it in the new form, which 1.1.29 cannot read; the old file is in `.gupkg\replaced` |
| `download_url = "source:NAME/PATH"`, `"store:PATH"` | work as in 1.1.29; not in the documents any more |
| `App.7z` beside `pkg.toml` | read, never moved, as today |
| schema 5 and 6 of the settings | unchanged. `[[source]]` keeps `name` and `from`: an address with `://` is remote |

- **Files that were accepted with `pkg accept` of an older gupkg** are in a list that looks like the vendor's. But `pkg accept` changed only `App.files`, so the list is newer than `[built] time` in `App.info`. A version with an upstream where that is so, or
  where that time is missing, *may* have accepted files. Until it is built again, `cleanup` keeps its `App` unless an `App.7z`, its own or that of a `VERSION.local.N`, has exactly these files, `--refresh` moves the whole old `App` to `.gupkg\replaced`, and `pkg pack` needs `--as`. An older `pkg pack` also wrote the
  list again, so this sometimes keeps too much, never too little, unless file times were lost by copying. `verify` names these versions.
- No other file of the owner has to be changed. The packed game in the owner's source has `src\App.7z` and works as it is.
- **gupkg 1.1.29 and older refuse every command when the settings have `keep_sources`**, also `switch`. So gupkg never writes the key by itself, and `settings set` warns when it is set. After going back to an
  older gupkg, the repair is to delete that line from `<root>\.gupkg\settings.toml`. On the same root 1.1.29 also deletes `src\App.7z` at `switch` and takes `.local.` versions by itself, so do not go back and forth. They also call a `pkg.toml` with `file` invalid.
- The owner's other installers are not in package folders. Each one that gupkg should install needs a version folder with a recipe and the file in `src`.

## 10. Plan

Each step is one commit, leaves gupkg working, and brings its own README, `--help` and message changes.

| Step | Change | Proof |
| --- | --- | --- |
| 0 | A bug of today: gupkg drops `[source.installer] extract = true` whenever it writes a recipe (`_source_to_data`, `model/manifest.py`), so an installer that should be unpacked would be run. No recipe of the owner or of the official repository uses it yet | `test_manifest_format2.py`: write and read again gives the same; fails without the fix |
| 1 | Who writes a list (2.2), and all of section 6 in one commit: `pkg pack`, `--as`, `switch`, `cleanup`; `pkg accept` removed, also from `advice()`, README, `cookbook.md`, `troubleshooting.md` and `rehaul_design.md`; old accepted files (section 9); `.local.` versions only by name. In parts it would be dangerous: a `switch` of today deletes the only archive of a `--as` version | `test_engine_packed.py` (it asserts today's deletions), `test_cli_pack.py`, `test_engine_planner.py`. Each of these fails first: a list newer than the build survives `cleanup --keep 0` and `--refresh`; `switch` makes no list of files that it finds; a rebuild with another list moves the archive away; `update` does not take a `.local.` version |
| 2 | `file`, `saved.toml`, and one function that returns the places of section 3 in order; `--ignore-saved`; recipes with only a URL in local sources | `test_manifest_format2.py`, `test_engine_populate.py`, `test_cli_source.py`: each place, a wrong hash, an archive of another recipe, a damaged archive beside a good raw file, a version without an upstream with a damaged archive and with an unplugged drive (both stop), a `src` in a cache, gupkg itself |
| 3 | `[[source.extra]]`, `ctx.files` and `ctx.unpack`; `[[prepare]]` after a `script`; the recipes of 3.2 and 3.3 in the cookbook | `test_manifest_format2.py`, `test_engine_populate.py`: two extras from two places, one missing (no step runs), with `script` alone and followed by `[[prepare]]`; an `App` whose extra file is on an unplugged drive survives `cleanup`; the file list has what a step made; a real environment that works after the rename and after `App.7z` was unpacked |
| 4 | `shipped` as in 3.4; `pkg adopt` and the starter file do not write it; `pkg pack VERSION-DIR -o STORE` removed | `test_cli_adopt.py`, `test_manifest_format2.py` |
| 5 | The one rule for writing into a source; `pkg backup`, `--move`; purge names raw copies | new tests: a conflict, a target that is the root behind a junction, a copy that reads back wrong, a stopped run, an unplugged drive, no `App`; `src` in the root stays in each. `test_cli_purge.py` |
| 6 | `keep_sources` | new tests: each place, no hash, a vendor name that the address does not show, a download named `App.7z`, an unplugged drive, a full disk |
| 7 | `source pull`; the words of section 2 in the manager, the TUI and `_docs` | `test_cli_source.py`, `test_documentation.py`; rendered screens |

Then the whole workflow by hand in a scratch root with a real drive: install, keep, move, unplug, run, `cleanup`, `switch`, plug in, `switch`, `update`.

## 11. Left out

- Searching a drive for a file by its name or hash, and alternatives for one raw file.
- Keeping what scripts download by themselves and Git checkouts, and uploading to a remote source.
- `_check_updates` from local sources. It would need an order among recipes, and an old copy could hide a corrected official one.
- Files in remote sources. A recipe there names an address.

## 12. Review

Three rounds of adversarial review were made on 2027-01-01. The first two found, among others, that files accepted with `pkg accept` were lost by `cleanup`, by `--refresh`, after a damaged `App.7z` and while a drive was unplugged; that gupkg
itself was not excluded; and that `--move` could delete the only copy. The text first answered the lost files with a record of who made a list. The owner then named the cause: one version name for two sets of files. Sections 2.1, 2.2 and the rule
for packing replace that record.

The third round found the model sound, and one blocker and eight major gaps: files accepted in the past, a `.local.` version that `update` takes by itself, lists that no longer fit an archive or are made from changed files, a missing extra file
that `cleanup` did not notice, and what scripts and Python environments need. All are worked in. The reviewer saw no need for a fourth full review; the text of these last corrections was not reviewed.

The reviews also removed `pkg keep`, `--keep-source`, files in caches, recipes for new versions from local sources, and an `update` that does not pull.

Found on the way: `services/fingerprint.py` ignores `App`, `App.7z`, `App.files`, `App.info`, `gupkg` and `src`, but its description names only `App` and `gupkg`. The description is corrected.

## 13. Implementation

Each step was reviewed by somebody who had not written it, then the whole, and an installed copy was used in every workflow, with an upgrade from 1.1.29 and back. The reviews changed the design where the text above says so; the main
points are:

- Extra files and installers are used in place instead of copied, and large files are read only as often as the result needs.
- `cleanup` and `pkg backup --move` leave a package alone when they cannot know its active version. 1.1.29 could delete the active `App` when `current` was missing or unreadable.
- `cleanup` deletes a changed `App` once its files are packed as `VERSION.local.N`.

**Not tested**, because it needs the real machine: an elevated installation into the system root and its refusal of folders that standard users can change; a USB drive that is pulled out (`tests/manual_smoke.md`); a full disk.

**Open, small:**

- `gupkg-manager update --all` says "No packages to update." with exit code 0 also when it left out every package; it names them above.
- `pkg export` of other programs does not take their `_check_updates` along. The one of gupkg itself is never refreshed by a newer version.
- A hook that raises an ordinary Python error gives `internal-error`, not `hook-error`; one that prints breaks the `--json` output.
- The registry tool (`gupkg_registry/update.py`) still hashes each download twice.
- The choice between in place, link and copy is made in two modules (`appbuild.py`, `extrafiles.py`); one function in `holding.py` could do it.
