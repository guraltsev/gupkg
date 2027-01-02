# Issue 042: Smaller packs for games, and programs from vendor installers

Status: part A is **dropped** (owner's decision, 2026-12-31); nothing of it is implemented. It would save about 7 GiB of 83 GiB, cost up to an
hour for each unpacking, and could not guarantee the restore (section A8). The text stays as the record of why.
Part B is implemented as section B3 describes it.

The two parts are independent: either can be built, released or dropped without the other.

## Measured facts

Cyberpunk 2077, 90.1 GiB, on the owner's PC (24 threads, 31 GiB of memory):

| Fact | Value |
| --- | --- |
| Packed today, level `normal` | 83.2 GiB |
| Oodle data in the `.archive` files | 45.0 GiB, which decompresses to 134.8 GiB |
| Data stored without Oodle (mostly video and sound) | 43.9 GiB |
| Estimate with the Oodle data decompressed before 7-Zip | about 76 GiB (samples of 96 MB for each file) |
| Round trip of `basegame_4_animation.archive` | 1020 MB; 1011 MB with 7-Zip alone; 890 MB recoded; rebuilt with the same SHA-256 |
| Time of that rebuild | 51 s for 2.4 GB of raw data, plus 5 s for 7-Zip |
| Free space on the disk of the root | 92 GB: the raw data does not fit |

Oodle rebuilt nearly every sampled block byte for byte at level 6, or at level 4 for the `*_gi` files. A few percent of the blocks
in some files did not match at those levels.

---

# Part A: recoded packs (dropped)

## A1. Need

`gupkg pkg pack` cannot shrink data that a game has compressed already. The owner accepts hours of packing, and about an hour more
when unpacking, for a smaller archive. The restored `App` must be identical, always.

## A2. What the user sees

`gupkg pkg pack NAME[@VERSION] --recode [--level L] [-o SOURCE]`. Without `--recode` nothing changes, and neither do archives that
exist. When no file can be recoded, the run says so and makes an ordinary archive. Unpacking needs no option.

The run reports, for each recoded file, its size before and after, and warns that unpacking will take longer.

## A3. Format

`App.7z` stays one 7z archive, so every rule about copies, certificates and sources (issue 041) still applies. For a recoded file
`P`, it holds `P.gupkg-recoded` instead of `P`, plus one index, `.gupkg-recoded.toml`, at the top.

- `P.gupkg-recoded` is itself a 7z archive with one member: the *recoded stream* of `P`.
- The index has a format number and, for each recoded file: the path; the size, SHA-256 and modification time of the original; the
  size, CRC-32 and SHA-256 of the `.gupkg-recoded` member; the codec name; and the path and SHA-256 of the codec library.
- An `App` that already has a file with one of these names is not recoded.

The recoded stream is a series of groups of at most 64 MiB of raw data. Each group is a table of records followed by their data. A
record is either *literal* (bytes copied as they are) or *Oodle* (raw bytes, the compressor, the level and the compressed size).

## A4. The codec

- A reader for one container format, REDengine `RDAR`, finds the blocks. Its index is only a hint: a wrong one costs compression,
  never correctness, because each block is accepted only if compressing it again gives the same bytes.
- For each block, the levels 6, 4, 5 and 7 are tried in this order. If none gives the original bytes, the block is literal.
- The Oodle library is the game's own (`oo2*_win64.dll` in `App`). gupkg ships none. It is an ordinary member of the archive, so it
  is unpacked before it is needed, and it is loaded only if its SHA-256 is the one in the index and in `App.files`.
- It is loaded in a child process, never in gupkg itself. The worker reads and writes streams and pipes them to and from 7-Zip, so
  raw data never touches the disk.
- An elevated run refuses to pack with `--recode` and to unpack a recoded archive, because it would run code from the package.

## A5. Packing

1. As today: `list_app`, `scan_app` and the comparison with `App.files`.
2. Check the free space: the recoded members and the final archive exist at the same time.
3. For each candidate file, one at a time: write its `.gupkg-recoded` member into the work folder, then decode that member and
   compare size and SHA-256 with `App.files`. If they differ, or the member is not smaller than an ordinary archive of the file
   would be, the file is not recoded.
4. Write the index. Make `App.7z` from `App` without the recoded files, plus the members and the index.
5. `prove`: the listing must hold exactly the ordinary files of `App.files`, the members and the index, by size and CRC-32. The index
   must name for each recoded file the SHA-256 of `App.files`. Then 7-Zip tests the archive.

A failure in any step leaves the version as it was.

## A6. Unpacking

1. `unpack_artifact` writes the staged `App`, as today.
2. If it holds an index: check it (format, paths inside `App`, no path twice, the library's hash), then rebuild each file beside its
   member, compare size and SHA-256, set its time, and delete the member. Delete the index last.
3. The full comparison with `App.files` stays as it is. It sees only rebuilt files, so a fault in the codec cannot be missed.

An interrupted or failed rebuild deletes the staged folder. `App.7z` stays.

An older gupkg finds files that are not in `App.files`, reports a damaged archive and changes nothing.

## A7. Not included

Other containers and codecs, recoding for `--test`, and finding repeated data across different `.archive` files.

## A8. Review, round 1: do not implement as written

1. **The restore cannot be guaranteed.** Nothing states that Oodle gives the same bytes on every processor. After packing, `App` is deleted,
   so a recoded archive may be the only copy. A failed rebuild would be noticed, but not repaired.
2. **`prove` would not prove a recoded file**, although its result allows `App` to be deleted and a copy to be certified.
3. **An elevated run could delete `App`** in favour of an archive that it refuses to unpack.
4. **The space does not suffice** for Cyberpunk on the disk of the root: the members and the archive exist at the same time.

Also: the outer archive must store the members, not compress them again; an older gupkg may delete a good recoded archive, or an `App` whose
proof it trusts, so the file needs another name; a library from a source is not made safe by a hash from the same source; `--recode` needs a
rule for versions that are packed already; a run of more than 24 hours loses its lock.

The owner decided that about 7 GiB (9%) is not worth it.

---

# Part B: programs from vendor installers

## B1. Need

Install a program from an installer on external media (`setup.exe` with its `.bin` files) without questions, described by a `pkg.toml`, with gupkg in
charge of the shortcuts.

## B2. Rejected: Windows Sandbox

A command `pkg from-installer` ran the installer in Windows Sandbox and was complete and reviewed. The owner rejected it (2026-12-31): a process of
installing belongs in a documented `pkg.toml` and not in arguments, and the detection and sandboxing were too elaborate. It was never committed.

## B3. What there is

`[source.installer]` got `files`, `timeout_minutes` and `cleanup`; `_docs/installers.md` is the guide, for a person or an LLM that writes the file once.
The installer runs on the computer itself. `engine/installerchanges.py` compares `System.footprint` before and after it, deletes shortcuts into the stage,
gives the rest to the cleanup script and names what is left. This is a heuristic and no protection: the owner accepts that an installer may leave
something behind.

An installer with data files runs where it is, so its bytes could be exchanged between the check and the start. Therefore an elevated run refuses it.

## B4. Unpacking instead of running (2026-12-31)

The owner does not want DirectX and Visual C++ to be installed with a game. A GOG installer (Inno Setup 5.6) was run in Windows Sandbox: it had the game after
10 seconds, then started `DXSETUP.exe` and two `vcredist_x86.exe` for 8 minutes, crashed with an access violation and ended with status 255. No switch that skips these
setups was found.

`innoextract` 1.9 (zlib licence, SHA-512 equal to the one that Scoop publishes) unpacks the same installer in 3 seconds. So `[source.installer] extract = true` was added and
`innoextract` is bundled like 7-Zip. The setups in `__redist` are not even kept in `App`: they are named in the output instead.
