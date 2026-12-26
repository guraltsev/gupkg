# Issue 041: Packed versions, and sources with the layout of a root

Status: steps 0 and 1 of section 9 are released in 1.1.21. Steps 2 to 6 are built, not released; section 14 says where they differ from the text. Two questions
for the owner are open (section 10).

## 1. Problem

gupkg cannot answer three plain questions in one way: *what do I have, where did it come from, and what will I get next?*

- Three places hold versions, with three sets of rules: the root, a *registry*, and a *store* (issue 040, unreleased).
- A registry holds frozen versions of files it does not have. They compete with the vendor, need a commit for every release, and stop
  working when the vendor removes the file.
- A version that worked is not kept safely: an old `App` takes its full size, or `cleanup` drops it and it depends on the vendor again.
- Nobody can tell who changed a `pkg.toml`, or which files of an `App` changed.

## 2. The model

**A version is a folder.** It holds `pkg.toml`, which says how it is installed, and its files in one of three forms:

| In the folder | The version is | Activating it |
| --- | --- | --- |
| `App\` | ready | switches to it |
| `App.7z` | packed | unpacks it, switches, then deletes the archive |
| neither | only described | gets the files from the address in `pkg.toml` |

```text
C:\Games\Teardown\
    2.1\   pkg.toml  App\          active
    2.0\   pkg.toml  App.7z        an old version that worked, kept small
    current -> 2.1
```

Packing changes the form of the files and nothing else: `pkg.toml` stays as it is. The active version always has an `App`. Wherever gupkg asks whether a
version has its files, `App.7z` counts: a packed version is never downloaded, built or run through its installer.

**`App` is the program and nothing else.** Settings, saves, caches and logs do not belong in it; they live in `<package>\data`, where `persist` in `pkg.toml`
puts them. So an `App` that differs from what was installed is a fault to be looked at, never the normal state (section 6).

**A source is another folder or repository with the same layout**, outside the root:

| Source | Holds |
| --- | --- |
| a repository, such as the official `main` | recipes (`_check_updates`): how to find and install the vendor's newest version |
| a folder on another drive or a share | packed versions, and recipes if you like |

> **A source never promises a file that it does not have.** What it does not hold, its recipe gets from the vendor.

The root itself is where your versions are kept. A folder source is the copy elsewhere, for a broken disk or another machine.

## 3. Packing

| Command | Does |
| --- | --- |
| `gupkg pkg pack NAME` | makes an `App.7z` for every old version in the root that has only an `App`, then runs `cleanup` for them |
| `gupkg pkg pack NAME@VERSION` | the same for one old version |
| `gupkg pkg pack --all` | the same for all packages |
| `... -o backup` | *copies* to the source `backup`, packed; the root is not changed. This also works for the active version |

- **What is packed is the finished `App`**, of a download, an installer or an adopted game alike. Getting it back needs neither the vendor nor a
  build step. It is `App` only: not what an installer wrote elsewhere, and not your settings (below).
- **`pack` only makes an archive; it deletes nothing.** It reads every file of `App` once, compares it with the log (section 6), and takes its CRC-32. An `App` that
  differs from its log is not packed: that is an error. Then 7-Zip writes the archive and tests it; its list must have the same sizes and CRCs. The
  receipt notes that the archive is proven. This needs no space for a second `App`.
- The active version is not packed in place, nor a newer one that waits to be activated, nor gupkg itself.
- **Settings are not packed.** What `persist` names lives in `<package>\data`, is shared by all versions, and may already have been converted by a newer one.
  `-o` says so. `-o backup --with-data` copies `data` too, as `data.7z`; it is used only where the package has no
  `data` yet. It is not the default, because settings may hold passwords and a source may be shared. Without it some portable programs come back
  without their plugins or themes, since those are in `data`.
- With `-o`, a version that is packed already is copied without compressing again; otherwise the archive is written directly to the source, never
  through the local disk. If the source has that version with other files, it is refused and `--as` is named (section 6).
- 7-Zip's settings are those of issue 040.

**The hint.** While no folder source is set up, `pack` ends with:

```text
These versions are on the same disk as the program. To keep a copy elsewhere:
    gupkg source add backup E:\gupkg-backup
    gupkg pkg pack firefox -o backup
```

**Extracting.** An archive in a source is **never copied to the local disk**: it is read once, where it is, and extracted directly into the new version's
folder. A 40 GB archive of a 60 GB game needs 60 GB here, not 100. gupkg knows the size from the log and refuses before it starts: "needs 60 GB, 45 GB
free on C:". It extracts into a folder beside the final `App` and renames it when every file is right, so an unplugged drive leaves only a
partial folder, which is deleted. An archive in a source is only read, never deleted.

**Activating a packed version** (`switch`, `install NAME@VERSION`, or `verify --fix`):

1. extract and check every file (section 6);
2. rename to `App`, connect what `persist` names, create missing `[portable] markers`, switch `current`;
3. apply shortcuts and `PATH`;
4. when all of that worked, run `cleanup` for this version, which deletes `App.7z`. The result says: "unpacked; the packed copy is gone, `pack -o` keeps one".

If step 1 or 2 fails, the old version stays active and the archive stays. If only step 3 fails, the new version is active, the archive stays, and
`verify --fix` finishes. Until step 4 the disk holds both forms; this is the one place that needs the double space. If the same version is in a connected
source with the same log, `--free-first` has `cleanup` delete the local archive first and extracts from there.

Going back to a large game and then forward again means packing it again. A copy in a source avoids that.

**Deleting is `cleanup`, and only `cleanup`.** `pack` and activating call it for their version; the user calls it for the rest. There is one piece of code
that deletes files of a version, with one rule:

> **Of two good copies of a version's files, `cleanup` deletes the one that is not needed. It never deletes the last one.**

| The version | Copies | `cleanup` deletes |
| --- | --- | --- |
| active | `App` and `App.7z` | `App.7z` |
| not active | `App` and `App.7z` | `App` |
| not active | `App`, and a connected source has the version with the same log | `App`, as for a vendor address today (`--keep N` newest stay) |
| not active | `App`, and `pkg.toml` has an address to fetch it from | `App`, the same |
| any | one copy, nothing else has it | nothing |
| not active | `App.7z` only | nothing, except with `--packed [--keep N]`, which names what no source has and asks |

- *Good* means: `App` agrees with its log (the quick check), and the archive is proven and unchanged since. If one is not good, nothing is deleted
  and `cleanup` says which files differ.
- So a crash between packing and deleting needs no special case, nor does an older gupkg that downloaded a packed version again: the next `cleanup`
  finds two copies and applies the same rule.
- **A folder named `App` is always complete.** `cleanup` first makes sure that every file can be deleted, then renames `App` into the package's work folder,
  then deletes it. If a program from it is running, `App` stays and the result says so.
- `uninstall --purge` is the one other command that deletes: it removes the whole package. It lists the packed versions, and which of them no known source
  has, before it asks.

## 4. Which version, and the updater

> **The highest version wins. For the same version: the root, then the sources in their order, then the vendor.**

| Command | Looks at |
| --- | --- |
| `install NAME`, the package has version folders here | the root |
| `install NAME`, new package | packed versions in the sources, and the vendor through the recipe |
| `update NAME` | the root, the sources, and the vendor through the recipe |
| `NAME@VERSION`, `switch NAME VERSION` | the root, then the sources, then the vendor if the newest there is that version |
| `list`, `search` | what the last reading of the sources and the last update check found; they ask nobody |

- **The vendor cannot be asked** (offline, broken recipe). If a source has a version newer than what is here, or nothing is here at all, it is used,
  with a warning that names the vendor's error. Otherwise the command fails with that error, never "up to date". A problem with the
  vendor's checksum is never replaced by another version (issue 038).
- **A version counts only if it can be used now**: valid, for this mode and this gupkg, files reachable. A higher one that is only not connected
  is named: "not updated: 2.1 is in games, which is not connected".
- A damaged archive in a source is found while unpacking: nothing is kept, and the choice is made again without it.
- A version folder that never got its files (a failed download) does not count as a version that is here.
- One recipe per package: from the first source that has one, and then always from that source (section 5).
- gupkg itself takes versions only from its own recipe.

**`update` has one job:**

> It finds the highest usable version, prepares it completely in a new folder, and then switches. **It never changes the files or the `pkg.toml` of a
> version that is complete.**

1. Fetch the package's recipe again, unless you edited yours.
2. Collect the versions in the root, in the sources, and the vendor's newest.
3. Leave out what cannot be used now, and say why.
4. Take the highest, by the rule above.
5. If it is newer than the active one, prepare it and switch. Until the switch the active version is untouched.

| Case | What `update` does |
| --- | --- |
| You went back from 2.1 to 2.0 | `switch` noted that you left 2.1. `update` ignores 2.1 and older, wherever they are, until there is something newer. `switch` or `install NAME@2.1` ends that. A version you left can be packed. |
| The vendor's newest is lower than yours (withdrawn, or numbered anew: `2024.1`, then `5.0`) | It does not switch. It says so and names `gupkg install NAME@5.0`. |
| You edited `pkg.toml` | The new version gets the recipe's. It says that your edits were not carried over. |
| The recipe has a fix for the installed version | It says so and names the command (section 5). |
| The program updates itself | Only the folder's number can be compared; the program inside may be newer. |

**When the files of a version in the root are missing**, they are taken from the nearest place: `App.7z` in the folder, then a source that has this version with
the same log, then the address in `pkg.toml`. If a packed version in the root is damaged, gupkg stops, names the files, and names
`--accept-files`, which takes them as they are; it never puts other files in their place by itself.

**Choosing yourself**

| You want | You do |
| --- | --- |
| Prefer a source in general | `gupkg source move games --first` |
| From one place, once | `gupkg install Teardown --from games` |
| Always from one place | `gupkg link Teardown games`; for the vendor's versions by the recipe of `main`: `gupkg link Firefox main` |
| Back to normal | `gupkg link Teardown` |
| Only the package's own recipe | `gupkg link Teardown --unlink`, as today |

`link` and `--from` limit what `update` and a new `install` choose from. The root always takes part, so a link causes no downgrade. A version that you name, and
missing files, are looked for in all sources, so a linked package still reaches its backup. `--from` overrides a link once, and asks before it goes below the
active version. A link to a source that is gone is an error in `update`, with the command that repairs it.

## 5. Tracking `pkg.toml`

When a definition is written into the root, the version's receipt (`App.info`) gets the source, whether a recipe wrote it or it came with a
version, and its hash (`pkg.toml` and the support files; not the files of the program, the receipt, the launchers and a bundled `gupkg`).
Two questions decide everything:

| | Source unchanged | Source changed it |
| --- | --- | --- |
| **Not edited here** | nothing to do | `update` says that there is a fix |
| **Edited here** | yours is kept; `info` says *edited* | the same, and that yours is edited |

*Source changed it* means, for a version from a source, that its `pkg.toml` there is another one now; for one from a recipe, that the recipe changed
and says something else about anything but the files.

**Taking a fix** is a command of its own: `gupkg install NAME --refresh-definition`. The version, the address and the hash stay, and the vendor is not asked.
Shortcuts, `PATH`, descriptions and the like are replaced and applied again. What concerns the files (`[source]`, `[[prepare]]`, `[portable]`,
`pkg.local`) counts from the next version on. It is refused, with the reason, if

- `pkg.toml` was edited here, unless `--discard-edits` is given;
- the new one cannot be used here, or needs a value that only the vendor gives;
- a file it names is not in the installed `App`. A recipe describes the vendor's newest version, and programs rename their files.

**Recipes** follow the same table with their own record, as today. A new or reordered source never takes a recipe over; `link` or
`--discard-edits` does.

**Everything else is yours.** No record, or a source that is gone or no longer has the version: the definition is kept. *Edited* is a fact, not a
fault. What gupkg replaces is kept in `<package>\.gupkg\replaced\`. A packed version takes your edited `pkg.toml` with it.

## 6. Tracking the files

**The file log `App.files`** lies beside `App` or `App.7z`: SHA-256, size, modification time and path of every file. gupkg writes it when it finishes an
`App` (installation, adoption) and when it packs one. It has two uses:

- **What changed here?** `verify` compares `App` with it. The quick check reads the content only of files whose size or time differs;
  `verify --files` reads all. The quick check does not see a change that keeps both.
- **Are these the right files?** While an archive is extracted every file is compared with the log beside it. A damaged archive or disk is found
  before the version is activated. Packed versions need no other checksum. If the log is missing, only 7-Zip's own test is left, and the
  result says so.

The log replaces the hashes in the receipt, which stop at 4000 files, and costs one reading of the files. What `persist` names is left out. `info` and `list` check
nothing; `info` shows the last result and its date.

**When `App` differs from its log**, something is wrong: damage, a change by hand, or a program that writes into its own folder.

| Command | Does |
| --- | --- |
| `verify` | error, exit code 3, with the files |
| `pack`, `cleanup` | error for this version; nothing is packed or deleted |
| `update`, `switch` to another version | warning; the version you leave keeps its `App` |
| `install NAME --refresh` | installs the program again; files that differ are first put aside in `<package>\.gupkg\replaced\` |

The message offers the three ways out, because each cause has its own:

- **The program keeps data there** (saves, settings, logs): `gupkg pkg persist NAME PATH...` adds the paths to `persist`, moves them to `data` and links them
  back. From then on they are not part of `App`. Today `persist` is allowed only for portable packages; it becomes allowed for all.
- **Damage or an unwanted change:** `gupkg install NAME --refresh`.
- **A change on purpose** (a mod, a patch): `gupkg pkg accept NAME` makes the present files the new reference.

`adopt` cannot know what a game writes. It says: play once, then run `verify`; what it lists is what belongs in `persist`.

**Programs that update themselves in `App`** (`firefox` and `thunderbird` in the official repository) break the rule by design. Their recipe says so with
`self_updating = true`: no difference is reported, and `pack` first takes the present files as the reference. Turning a program's updater off is better, where
that is possible.

**A log on its own.** A log can be given out without the files, at any time: `gupkg pkg log NAME [-o FILE]` writes one. A source may hold just
`<name>\<version>\App.files`, also a repository that has only the recipe.

- `gupkg verify NAME --against [FILE]` compares an installed `App` with it, by default with the one in a source: "5,214 files correct, 3 differ, 12 not in
  the log". It changes nothing. A list in the format of `sha256sum` is accepted too.
- For a download it is a second proof beside the checksum. Only a log from the recipe's own source or a file that you name counts. **A log beside an `App.7z`
  vouches for that archive only**: the files may have been accepted with changes, and are then not what the vendor offers.

| Checksum of the download | Log | Result |
| --- | --- | --- |
| matches | none, or matches | installed, verified |
| matches | differs | installed, verified, with a warning that the log is out of date or `App` was built differently |
| none | matches, no file unlisted | installed, verified by its files |
| differs | matches, no file unlisted | installed, with a note that the vendor repacked the download; in an elevated run refused |
| none, or differs | none, differs, or a file is unlisted | as today: `checksum.missing` decides, or `checksum-changed` |

It is no proof where something of the download runs before the files can be compared (a vendor installer, a hook in `pkg.local`), nor for plain
`http://`.

**A modded game** for others: after `pkg accept`, `gupkg pkg pack Teardown@2.0 -o games --as 2.0.local.1` copies it under its own number, which gupkg orders after 2.0 and before
2.1. A `.local.` version in a source is taken only by name, so nobody gets your mods by an update.

**A rebuild** (`--refresh`, or `--from` for a version that is here) installs the new `App` beside the old one and swaps them. The old one then is a second copy and
goes to `cleanup`'s code, after the files that differ were put aside. If nothing can bring the files back (no archive, source or address), it is refused.
What `persist` names is saved before and put back after.

## 7. Trust

- A packed version in the root is as trusted as the root: admin-only for the system root.
- An elevated run takes from a folder source only a package folder that standard users cannot change, archives and logs included; otherwise it
  is left out with the reason. So it can extract directly too, without the copy that issue 040 makes. A drive without permissions (exFAT) can
  therefore not serve a system root.
- `App.files` finds damage. It is no protection against somebody who can change the folder: he can change both.
- Known hashes of a vendor's file, from the recipe and from the version here, must agree (issue 038).
- A source is its name. `gupkg source set NAME FROM` moves it. If the address was changed in the settings by hand, gupkg warns and treats the source as not
  connected until `source set` confirms it.

## 8. Seeing it

```text
> gupkg info gimp
Gimp 3.2 (active)
  Definition   by the recipe of main, edited here
  Files        from the vendor, verified; unchanged (checked 3 Dec)
  Next         3.4 at the vendor
  Here         3.2 active, 3.0 packed 98 MB, 2.10 packed 97 MB
  In sources   3.0 in backup
```

```text
Gimp      3.2 -> 3.4      from the vendor (recipe of main)
Teardown  2.0 -> 2.1      from games
Game      not updated     1.2 is in games, which is not connected
Tool      installed 1.4   from backup (the vendor cannot be asked: timeout)
Gimp      3.4 -> 3.0      unpacked; the packed copy is gone; update waits for something newer than 3.4
```

`list` marks `outdated` when a newer version is known and names the source. For a package that is not installed it shows a version only if a
source has one packed: a recipe does not know the newest version until it is asked.

## 9. Settings, reading, compatibility

```toml
[[source]]
name = "backup"
from = 'E:\gupkg-backup'         # a folder: absolute, relative to the root, or with %NAME%

[[source]]
name = "main"                    # in the default settings, as today
from = "https://github.com/guraltsev/gupkg-registry.git"
```

`gupkg source add NAME FROM [--first]`, `set`, `move`, `rename`, `remove`, `list` edit the list, whose order is the priority. `sync` reads the sources
now, `status` says when each was last read and what is wrong in it.

**Reading.** Every source is read into a snapshot below `<root>\.gupkg\`: definitions, recipes and logs, checked once, never an `App` or an archive.
Everything else reads snapshots, so `list` shows the games of an unplugged drive. Sources are read once per `install` or `update` run and by `sync`; one that
cannot be reached keeps its last snapshot. A repository needs `_registry.toml`, so that a wrong address is noticed; a folder does not. Each reading has
its own work folder, so two runs do not disturb each other.

A root cannot be a source: activating a version there would take its archive away. Two machines share a folder that both can reach.

**Compatibility**

- The new gupkg ignores versions without files in a source. **The official repository keeps its frozen versions until the older gupkgs in use are
  updated**, because an older one cannot install a new package from a recipe alone. Then they and the fingerprints are removed.
- An older gupkg that meets a folder with only `App.7z` sees a version without `App`: it downloads it again or calls it not recoverable. **Its
  `uninstall --purge` deletes the archives without naming them.** The release notes say so.
- `App.files` changes the fingerprint of a version folder. While the official repository still publishes fingerprints, an older gupkg's `verify` reports a
  mismatch for such a version.
- A version that was installed from a frozen one: if it still equals it at the next `update`, it counts as written by that source's recipe,
  otherwise as yours. A recipe with a recorded hash belongs to the source that the package follows today.
- The new gupkg reads settings schema 5 (`[[registry]]`) and 6. It writes 6 only when the user adds a folder or uses `gupkg source`, keeps the old
  file and says so. Going back to a gupkg that reads only 5 needs that file; `switch gupkg` says so first.
- `gupkg registry …` stays as another spelling.
- From issue 040, never released, `store.paths`, `store:` addresses and the changes to `pkg.toml` are dropped. The compression, the checks before and after
  it, and the unpacking limits stay.

**Steps.** Each leaves gupkg working and is tested on its own.

0. **Bug, independent of this issue:** `gupkg install NAME --refresh` of an active portable package replaces the files that `persist` names with the
   vendor's defaults and reports success. Reproduced on 6675d1a.
1. **Packed versions in the root**: `App.files`, `persist` for every package, `App.7z`, `cleanup` as the only code that deletes, `pack`, `switch` with the hold.
   Useful alone, without any source.
2. **Sources**: `[[source]]`, one reader, section 4, `install` through the recipe, `pack -o`. Removes `catalog/stores.py`.
3. **Records**: definitions, `info`, the reasons, `verify` against the log.
4. `--from`, `--refresh-definition`, `--discard-edits`.
5. **Logs on their own**, then "either proof is enough", `--as`.
6. **Words**: the manager, JSON documents, messages, docs. Later: the frozen versions leave the official repository.

**To test end to end**

- Update a program, pack the old version, switch back without a network; the archive is gone and the settings are still there.
- Pull the plug in every step of packing and of activating: one good copy always remains and `current` works.
- Pack to a drive, lose the root, install everything again from the drive without a network, with and without `--with-data`.
- Install from a drive with less free space than archive and `App` together; unplug it halfway.
- Pack an old version while its program is still running.
- Go back after a bad update, then `update --all`.
- A game that saves into `App`: `verify` names the saves, `pkg persist` moves them, the game finds them, `pack` then works.
- A program made by an installer, a portable one, and one with `[[prepare]]`: packed, switched back, started.
- The recipe fixes a shortcut: `update` says so and changes nothing; the command applies it. An edited definition stays.

## 10. Questions for the owner

**Q1. May a version in any source replace any package?** A folder source with a `firefox 999` would be taken by `update`. Proposal: yes, except gupkg
itself: you added that folder, the result names it, and `link` ties a package down. Recipes are never taken over.

**Q2. Should `pack -o` copy the settings too?** Proposal: only with `--with-data`, as in section 3. The other way round, a backup would be complete by default,
but a shared folder would get everybody's settings.

## 11. What is given up, and what was rejected

Given up with the frozen versions, accepted by the owner on 2026-12-26:

- A new install needs the vendor or a source with a packed version, and gets the newest, not one that the repository has tried.
- An old version is available only if you still have it.
- In the official repository, 44 of 111 packages have a version whose checksum only the repository knows. Such a package installs as unverified when
  its vendor publishes no checksum and no source has a log. All 111 have a recipe.

Rejected:

- **A separate folder for packed versions in the root** (`.sources`). Two places for one version, an address for the archive, and an edited `pkg.toml`.
- **A checksum of the archive.** The log checks every file, and the archive is then read once instead of twice.
- **Only renaming "registry", or a declared type per source.** The two sets of rules, or the distinction, would stay.
- **Comparing `App` with an archive or download.** Slow, needs the drive, and impossible for installers and scripts.
- **A revision number in `pkg.toml`.** Authors forget to raise it; a hash cannot be forgotten.
- **Changes in `App` as a normal state**, counted and packed with it. `App` is the program; data belongs in `data`.
- **`pack` and `switch` delete by themselves.** Three pieces of code would decide what may be lost.
- **`update` applies fixes to the installed version.** It would be the only case where it changes an existing version, and a recipe that follows a renamed
  program would break an older one.
- **Copying an archive to the local disk first.** Double the space, for nothing.
- **Packing by itself after every update.** Strong compression takes long; it can become a setting later.

## 12. Rules settled for step 1

A fourth review read sections 2 to 6 against the code before step 1 was built. These rules came out of it; where they differ from the text above, they hold.

- **Where decisions are kept.** `<package>\.gupkg\persist.toml` (paths that hold data, for every version, beside the `persist` of each `pkg.toml`) and `hold.toml` (the
  highest version left, the one gone back to, and superseded ones). Not in `pkg.toml`: an older gupkg refuses `[portable]` in a package that is not portable. A
  `persist.toml` that cannot be read stops everything that replaces or deletes files.
- **Data is saved whenever a version is left**, also to a version that persists nothing, by `uninstall`, `--refresh` and before an old `App` is deleted. A persisted
  folder is a link; a file is a copy. `pkg persist` is refused in the system root, where all users would share the data.
- **Proof of an archive.** `App.files` has a CRC-32 per file, which is what a 7z archive lists. An archive is proven against the log without reading `App`: `7z t`, sizes and
  CRC-32. The receipt keeps the proof with the size and time of the archive and the hash of the log; when either changes, `cleanup` proves it again.
- **A copy that fails is no copy.** A damaged archive goes when all of `App` was read and is right. A changed `App` never goes, because it may hold something that is wanted;
  for the active version `verify --fix` restores it from the archive and keeps the changed files in `.gupkg\replaced`.
- **A vendor's address counts only with a checksum in `pkg.toml`.** Otherwise nobody would notice that other files come back. `cleanup` keeps such a version and names `pack`.
- **A file in use** is found by opening it for writing; reading and deleting succeed on a running program. Then `App` is renamed into the work folder, then deleted.
- **No log.** The first `verify`, `pack`, `cleanup` or `install` compares an older gupkg's version with its receipt and writes the log when it agrees. With nothing to compare,
  `pack` takes the present files and says so, and `cleanup` keeps the version.
- **Self-updating** is a version named `-autoupdate`, `msys2` or `latex-toolkit`; there is no key for it in recipes, which an older gupkg would refuse.
- **Numbering anew.** Switching to a lower version that the vendor offered as its newest is no step back: the higher ones here are noted as superseded.
- **A path that becomes data** may hold older files in other versions. `pkg persist` moves those that are neither the vendor's nor the same as today's to
  `.gupkg\replaced` and says so; unpacking an archive made before `persist` does the same. They are never merged into `data`.
- **A replaced `App` waits in `.gupkg\replaced`**, not in the work folder, until what is worth keeping was found. An interruption leaves too much there, never too
  little. Nothing deletes that folder by itself.
- **Before an archive goes, all of `App` is read**, also of a self-updating program. `msys2` and `latex-toolkit` hold the user's own files: `cleanup` and `--refresh`
  treat them like any program. Only `-autoupdate` versions are deleted without a comparison.
- **Nested paths.** Of `profile` and `profile/cache` only the outer one is linked; when it is linked for the first time, `data` first gets the files it lacks.
- **`hold.toml` is not worth stopping for.** An unreadable one is a warning and is not overwritten.
- **A packed folder outside the root** is installed with `gupkg install FOLDER`: its `pkg.toml` is copied, its archive is unpacked from where it is and stays. An
  administrator run copies the archive first.
- **Not active** is every version of a package that is not installed. A newer version that waits to be activated keeps its `App`.

Not yet as designed: `pack` can only advise to copy the folders to another drive, because sources come with step 2; `update` does not yet name the command for a vendor's
version with a lower number.

## 13. History

Two rounds of adversarial review of the first text gave 30 findings; what still applies is part of this one. The owner then decided: changes are counted
against a log made at the installation, never against the archive; logs can also be given out separately; repositories hold recipes only; a
version that is not active may carry `App.7z` in place of `App`, which activating unpacks and deletes; copies elsewhere go to a source that gupkg suggests to
set up.

A third review, by a fresh reviewer, read this text against the code and ran parts of it: 15 findings, all taken up. The serious ones: a running program was
not noticed and `App` would have been half deleted; a `cleanup` could have dropped an `App` that differed from the copy in a source; the archive was compared by
sizes only; portable programs lost their marker files; the log of a used `App` could block a correct download; `update` undid a `switch` back.

At the same time the owner required that installing from an external drive extracts directly. That `update` never changes an existing version is the
author's proposal and still needs the owner's word. After the review the owner decided: `App` holds no data, so a difference is a fault; and only `cleanup` deletes. The text
after this third review was not reviewed again.

## 14. Where steps 2 to 6 differ from the text

- **`store.paths`, `store:` addresses and `pkg pack VERSION-DIR -o STORE` stay.** Section 9 drops them as unreleased, but 1.1.21 has them.
- **Frozen versions still count** as long as the official repository has them: by `NAME@VERSION`, and when the vendor cannot be reached. A first `install NAME` goes
  to the vendor.
- **A folder source has packed versions only.** Recipes in a folder are not read.
- **No snapshots.** Folders are read when a command needs them; only the names of their versions are noted (`.gupkg\sources\<name>.json`), for `info`, `search`,
  `list --available` and messages about a drive that is not connected.
- **An administrator run still copies an archive** to the admin-only cache before it unpacks it (up to 8 GB).
- **A list of files as a proof** must name every file of the download, also those that `persist` names. Only the repository of the recipe can give it;
  a file named on the command line is for `verify --against`.
- **A failed first install takes back what it wrote**, so the next one asks the vendor again. For a package that is installed, a version whose download failed
  still stays without its `App`, is tried again from the vendor, and hides the same version in a source until then.
- `pkg log` leaves out what `persist` names. For a download that ships such files its list is therefore no proof; add them to the list by hand.
- After `source rename`, definitions that came from the source count as of unknown origin until the version is installed again.
- **Two packages with the same last folder name** (`a/tool`, `b/tool`) are kept apart only within one root: a source that two roots copy to does not know which of
  them its `tool` is. The file lists still prevent one from being taken for the other's files.
- `list --available` does not show for which mode a package is that only a folder has; `install` refuses the wrong one.
- `pkg pack -o` compares only the lists of files when the source has the version already, and says so. `cleanup` reads the archive completely before it deletes an `App`.
- Not built: `--with-data`, `--free-first`, `cleanup --packed`, the date of the last check in `info`, a warning when `update` leaves a changed `App`.
