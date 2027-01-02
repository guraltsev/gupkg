# Runtime modules

For operator-facing installation and recovery procedures, see
[the operations guide](../../_docs/operations.md). This file describes the
implementation-facing modules.

The Python modules in this directory are the supported implementation domains
behind the `gupkg.cli` command boundary (design section 12; the dependency rule
is `model` <- `catalog`, `services` <- `engine` <- `cli`, and nothing below
`cli` prints or reads input):

- `cli.py`: the 1.0 grammar (design 10.2), the questions it may ask, `--json`,
  `--plan`, `--events-file`, `--no-input` and the pass-through commands `tui` and
  `manager`. It turns a parsed command into
  `engine.lifecycle` calls inside one `RunSession` and renders the typed result.
  `viewdata.py` builds the typed documents of `list`, `info` and `registry status`
  (the dataclasses of `report/documents.py`; the UI programs read `list`, `info` and `registry status` in-process as those same typed objects, read the `--plan` document with `read_plan`, and still parse result documents with their own handling: `read_results` has no UI consumer yet),
  `settingsedit.py` writes one settings file, `authoring.py` is `pkg new`, `pkg
  export` and `pkg bundle`, and `report/results.py` builds the result, plan and
  error documents (the public machine contract, `"api": 3`) and the text of
  `list`, `info` and `--plan`.
- `core.py`: `ConfigValidationError`, `read_toml_file` and the atomic writers.
- `model/`: pure data, no I/O: version ordering, `pkg.toml` format 2, settings
  schema and layering (schema 5; `checksum.missing`), the run's scope and the mode check (`scope.py`), package state (`state.py`),
  the checksum rules (`checksum.py`: the known hashes of one version, `checksum-changed`) and the plan and result types (`plan.py`).
- `catalog/`: discovery and joins over the run's root and the caches of its remote sources; the
  only place package state is derived (`catalog.py`), the install record
  (`record.py`), the package's own `persist.toml` and `hold.toml` (`packagefiles.py`) and the cache of a remote source (`registry.py`).
- `report/`: what a run reports. `events.py` defines the frozen event
  dataclasses (the JSON contract of the `.jsonl` logs and the events file), the
  active reporter in a `ContextVar`, `emit()` and the `phase`/`package_scope`
  helpers. `console.py` renders events with Rich on a terminal and as plain
  `==>` text otherwise. `logfile.py` writes the per-package and per-root
  `.log`/`.jsonl` files, `latest.log`, retention and `--events-file` name checks;
  `session.py` wraps one run (reporters, log files, stop marker, closing summary).
- `system/`: the one side-effect boundary. `port.py` defines the `System`
  protocol (links, environment and `PATH`, shortcuts, elevation, processes,
  foreground programs, downloads and single HTTP requests); `windows.py`
  implements it for a real machine; `fake.py` is the in-memory implementation
  behind the tests and `gupkg --sandbox DIR`; `hardlink.py` deletes one name of a
  read-only file, and `diskflush.py` writes a copy to the disk so that the next read comes from there. Only `system/` and `selfmgmt/` use `winreg`, `ctypes`, `urlopen` or start processes.
- `services/`: the built-in services that replace hook scripts (design section 8):
  the HTTP client, version-discovery providers, safe unpacking, `[[prepare]]`,
  discovery and verification of download checksums, fingerprints, the hook API 2 and the
  transports of remote sources (`registrysource.py`).
- `engine/`: planning and execution of the lifecycle (design section 13).
  `planner.py` turns a package view into a plan, `executor.py` runs it,
  `appbuild.py` populates `App` atomically, `effects.py` applies, removes and
  verifies shortcuts, shims, environment values and `PATH` entries, `health.py`
  is what `verify` reports, `holding.py` keeps the files of the user from being changed while `App` is made and says which an administrator run links or copies first, `places.py` says where the `App` of a version can come from, in order, and tries the places (every command asks it), `versionfolder.py` writes a version folder and takes it back, `extrafiles.py` gathers the files of `[[source.extra]]` and is `ctx.unpack`, `filelog.py` keeps `App.files` and compares `App` with it, `ownversions.py` finds the `VERSION.local.N` that has the files of `App` as they are now, `packed.py` packs and unpacks
  `App.7z` and is the only code that deletes the files of a version that stays (`discard.py` does it safely),
  `installer.py` runs a vendor installer and `installerchanges.py` notices what it changed outside `App`,
  `sourcefolder.py` is the one rule for writing into a source, `backup.py` is `pkg backup`, `downloads.py` keeps what was downloaded (`install.keep_sources`), `keeping.py` is `pkg pack` and `pkg persist`, `lookup.py` is the look of `update` (run the recipe,
  write and prepare the vendor's newer version; `--check-only` and
  `--download-only` stop here) and `lifecycle.py` has the entry points (`install`,
  `update`, `switch`, `uninstall`, `cleanup`, `verify`, `repair`, `link`,
  `run_batch`, `plan`).
- `scope.py` builds the one `Scope` of a run (its mode, from the process token, its root and
  its settings); `targets.py` resolves a target inside it; `distcopy.py` is the copy of a distribution folder into the root.
  gupkg never elevates itself: an administrator starts it.
- `settingsload.py`: the root fallback chain and the settings layers a run may read.
- `selfmgmt/`: the elevated-run trust checks (`elevation.py`), where the running
  gupkg lives (`location.py`) and what `gupkg self status` reports (`status.py`).
  `bootstrap.py` loads `elevation.py` by file path before the package is
  importable, so it stays self-contained.
- `pkgcheck.py` validates a package definition (`gupkg pkg check`), `pinning.py`
  is `gupkg pkg pin`, `integrity.py` checks a version against its
  `MANIFEST.sha256`, `hooklib.py` is the library that hook modules import and
  `extractors.py` finds the bundled 7-Zip.
- `bootstrap.py`: the launcher's Python entry point (trust check for elevated
  runs, then the CLI, or a UI program when its launcher asks).

`gupkg.cmd` starts `bootstrap.py` on the bundled Python; `gupkg-tui.cmd` and
`gupkg-manager.cmd` start the two UI programs the same way (`bootstrap.py
--gupkg-program=tui|manager`), and `gupkg [--root DIR] tui|manager ...` run them (`--root` is passed on to the program as its first argument; `--settings` and `--sandbox`
before the command are refused). The UI programs
(`gupkg_tui`, `gupkg_manager` and their shared library `gupkg_ui`, issue 030) sit beside the `gupkg`
package; they read through core and perform every operation as a call to the sibling `gupkg.cmd`.
These runtime modules are internal implementation details and are not a
separate public API; the public contract is the command line and its JSON documents.

The registry's CI validates its packages with `gupkg pkg check <path> --json` in
place of the library call `gupkg.pkgcheck.check_directory` that its
`_tools/pkg_check.py` made (issue 031); the registry tool itself, `gupkg_registry`,
stays outside the release bundle.
