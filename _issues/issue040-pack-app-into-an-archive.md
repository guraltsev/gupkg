# Issue 040: pack an App into a 7z archive and install it from there

Status: design reviewed (round 1, section 5); implemented; implementation reviewed (round 2, section 6) and fixed;
changed on the owner's request to stores that the root configures (section 7, which replaces what 3 says about paths).

## 1. Need

A game is adopted (`gupkg pkg adopt`): its `App` is shipped, tens of gigabytes, and exists nowhere else. The user wants to
compress it once, keep the archive in a place of their choice (another drive), and later install the game from it as easily as
`update` installs a download: the definition names the archive by path and gupkg does the rest.

The compression settings are the user's: 7z, level 9 (Ultra), LZMA2, dictionary 2048 MB, word size 64, one solid block, one
thread, at most 80% of the memory.

## 2. What exists (checked)

- A shipped version may also have a `download_url`: "the URL is used only to recover a missing `App`".
- `download_url` accepts `file:///C:/...`; a pinned `sha256` verifies it. Installing a small 7z this way works today.
- Faults that make it useless for a game, reproduced on a sandbox root:
  1. the archive is first copied into `<root>\.gupkg\cache`, and the copy is never removed (disk use three times the need);
  2. downloads stop at 8 GiB, unpacking at 8 GiB in total and 4 GiB in one file, and after an hour;
  3. a missing archive (drive not connected) is retried for seconds and reported as `<urlopen error [WinError 2] ...>`.

## 3. Design

### 3.1 Command

`gupkg pkg pack [VERSION-DIR] -o STORE [--json]` (VERSION-DIR defaults to the current folder, as for `adopt`).

It writes into STORE, a folder of the user's choice:

```text
STORE\<name>\<name>-<version>.7z        the contents of App
STORE\<name>\<version>\pkg.toml         the definition, with the archive as its source
STORE\<name>\<version>\...              the launchers and every other file of the version directory except App and App.info
```

and puts the same source into the packed version's own `pkg.toml`:

```toml
[source]
shipped = true
download_url = "file:///D:/Store/Teardown/Teardown-v1.0.7z"
sha256 = "..."
sha256_from = "manual"
kind = "7z"
```

So there are two ways back: `gupkg install D:\Store\Teardown\v1.0` (or its `install.cmd`) on a machine or root that has nothing of
the game, and `gupkg --root ROOT install Teardown@v1.0` when only the `App` folder was deleted to free the space. `App` itself is never deleted
by `pack`; the output says what may be deleted. No new manifest key, so an older gupkg reads the file too (within its limits).
`shipped = true` stays, so `cleanup` and `--refresh` never drop or replace a game folder that holds saves or mods.

### 3.2 Refusals, all before compressing (it may take hours)

- not a valid version directory; `App` missing, empty or a link; a link or junction anywhere inside `App` (this covers portable
  packages, whose persisted folders are links); a member name the unpacker would refuse;
- a `[source]` that is not shipped, or that has unpack options, or `[[prepare]]` rows: they would run on the finished `App`;
- STORE is a network path (`\\server\share`): the HTTP policy refuses such `file:` URLs, because reading one makes Windows
  authenticate to that server. The message says to use a drive letter. The path is made absolute without resolving it, because
  resolving turns a mapped drive into its share;
- STORE inside the package folder or any gupkg root (`uninstall --purge` would delete it); the archive or the stored version folder
  exists already;
- a file of `App` that cannot be opened: 7-Zip only reports it at its end, after hours;
- a configured registry publishes this name and version: its fingerprint would block both ways back;
- `[source]` names a vendor's address, which would be lost;
- `pkg.toml` cannot be edited safely (the edit is tried first with a placeholder hash, and checked by parsing, as `pkg pin` does);
- an elevated run whose 7-Zip or STORE lies in a folder that standard users can change.

### 3.3 Order of work

1. List `App`: relative path, size and modification time of every file.
2. `7z a -t7z -mx=9 -m0=lzma2 -md=2048m -mfb=64 -ms=on -mmt=1` in a work folder inside STORE (`<name>\.pack-<id>`).
   `-mmemuse=p80` has no effect beside an explicit `-md`, so gupkg halves the dictionary itself until compressing (10.5 times the
   dictionary) fits in 80% of the memory. 7-Zip lowers the dictionary to the size of the data by itself. Any status but 0 (a warning means a skipped file) fails.
3. Check: `7z t`, the archive's listing holds as many files, with the same sizes, as step 1, and `App` still has them (a game or launcher
   that wrote meanwhile makes the archive a mixture: refused).
4. Hash the archive, build the stored version folder in the work folder, move both into place (archive first), then edit the
   version's own `pkg.toml` atomically.
A failure or Ctrl-C removes the work folder and what was moved; the package is as it was.

Progress is a bar in bytes on the console; `--json` prints a document with `archive`, `sha256`, `size`, `unpacked_size`, `files`,
`stored` (the version folder).

### 3.4 Installing from a local archive

For a `file:` source with a pinned `sha256`:

- **User mode:** the archive is hashed and unpacked where it is, with no copy. The same account owns the run and the archive, so
  the copy protected nothing.
- **System mode:** it is still copied to the admin-only cache and hashed there, because a standard user could swap the file between
  the check and the use. The copy is deleted after unpacking.
- The archive's own file is never deleted, not even when its hash differs (the download path deletes a mismatching file).
- Limits: 2,000,000 entries, 2 TiB in total and in one file, 24 hours. The pinned hash names one exact archive, so these are
  a stop for accidents. Downloads keep the present limits.
- Before unpacking, the listed size is compared with the free space.
- Messages: a missing archive says that its drive may not be connected and which `pkg.toml` names it; a mismatch says that the
  archive changed or is damaged (not "the vendor changed the file").
- The network-path refusal stays as it is.

## 4. Not done

- No option for other compression settings, no key in the TUI, no setting for a default store.
- No splitting, no encryption, no incremental update of an archive: a new version is packed as a new archive.
- A store that moved is repaired by editing `download_url`.

## 5. Review of the design (round 1)

A fresh reviewer found 12 faults, six of them reproduced. Those that changed the design: a store inside a root is deleted by
`uninstall --purge`; a version that a registry publishes cannot be installed after its `pkg.toml` changed; `-mmemuse` does nothing
beside `-md`; a locked file is only reported at the end; a vendor's `download_url` would be lost; the first design's advice for
bringing back a deleted `App` named the wrong root; the copied tracker could replace the packed definition.

Accepted and documented:

- In user mode another account that can write the archive could swap it between the hash and the unpacking.
- The archive's path is absolute, so a moved store needs an edit of `download_url`.
- A registry added later that publishes the same version blocks the install.
- A path longer than 259 characters in the staging folder is a warning, because the target machine may allow long paths.

## 6. Review of the implementation (round 2)

A second fresh reviewer reproduced nine faults, all fixed: a file held open for writing passed the first check; an elevated run did
not judge an existing `STORE\<name>`; a version in a grouping folder used the wrong root; a store on a missing drive was an internal
error; the advice for a moved store led to a second refusal; a failed clean-up or Ctrl-C while publishing left half a result; a
changed `file:` archive had another error code than before; a package named like its root could be packed into the root; names that
the listing cannot tell apart were only refused by the install. The renames also no longer overwrite what another run stored.

## 7. Stores (replaces the absolute path in `pkg.toml`)

The owner rejected the absolute path: where archives are kept is a setting of the root, optional, with several folders searched in
order, and `update` must find new versions there.

### 7.1 Format

- `[store] paths` in the root's settings: a list of folders (or one, as text), default none. `%NAME%` is expanded; a path that is not
  absolute starts at the root. A network path is allowed: the user configured it, and no definition can name one.
- `download_url = "store:<name>/<name>-<version>.7z"` with a `sha256` that is required. Validation keeps it below the store.
- A version folder installed by its path (`gupkg install F:\Stick\Teardown\v1.0`) searches the store it stands in first.
- `file:` addresses behave as they did before this issue.

### 7.2 The update checker

A store is a source of finished version folders, like a registry's pins, so it needs no recipe: `update` always looks into the
stores, for a package with a tracker and for one without. A `[track]` provider for stores was rejected: every package would need a
recipe that says the same, and a tracker renders one `pkg.toml` for all versions, while a packed version has its own (its
shortcuts may differ).

### 7.3 Which version

The number decides, the source only breaks ties. `compare_versions` is the one comparison.

| Decision | Rule |
| --- | --- |
| `update` | The highest of: vendor, stores; never lower than a local version folder. Vendor unreachable: the highest of the stores and the registry's pin that has a hash, with a warning. |
| `install`, nothing local | The highest of: the registry's pins, stores. |
| `install`, version folders in the root | The newest of those (unchanged: the root says what the user has). |
| `name@version` | The root, the registry, the stores in order. |
| Same version, `install` | The root's folder, the registry (it vouches for its definition), the stores in order. |
| Same version, `update` | The root's folder, the stores in order, the vendor (the archive is here and its hash is known). |

A copy that cannot be used (store not connected, definition not valid or for another mode or a newer gupkg, archive missing) does
not count, so it never hides a usable one; the reason is reported. A damaged archive is found only while unpacking: the next store
is tried, then the folder that was copied in is removed and the next best version or source is taken. When there is none, the
command fails with the archive's problem. A version that was named is never replaced by another.

Two stores may hold one version packed at different times, with different hashes. The archive that the root's `pkg.toml` names is
preferred; then one that the definition beside it vouches for is accepted, with a warning.

`v1.0` and `1.0` are the same version. (Before, `v1.0` was newer than every number, so 3.0 could be "updated" to v2.0.)

Follow from these rules and stay as they are: a registry pin newer than the store's version is not installed by `update` while
there is no recipe (`list` shows it); a version folder without `App` in the root is completed from its own source, even when a store
has that version.

The hashes that a registry or a tracker knows for a version are those of the vendor's file. They are not compared with the
archive, which was made here from an `App`.

### 7.4 Trust and cost

- An elevated run takes a definition only from a store that standard users cannot change (T1). The archive itself may come from any
  store: it is copied to the admin-only cache, and the copy is what is hashed and unpacked.
- The stores are probed once per run, because an offline drive answers slowly. `list` and the status of a package never read
  them, so a package becomes `outdated` in a list only after `update --download-only` wrote the version.

### 7.5 Review of the stores (round 3)

A fresh reviewer reproduced four serious faults, all fixed with a test each: the order of `v` names; `settings set store.paths`
worked only once; separately packed copies hid each other; a damaged archive blocked the vendor's copy for good. Also fixed: versions
for another mode or a newer gupkg, silent skips in `install`, links and unreadable folders in a store, the trust check of a version
folder, letter case and grouping folders, an undefined variable in `store.paths`, and several messages.
