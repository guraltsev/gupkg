# Development guide

This page summarizes the module map and the testing approach of gupkg 1.0. The full design, with the
decision table D1-D55 and the reasons, is [rehaul_design.md](rehaul_design.md) (sections 12 and 16 are
summarized here); the per-module description is [src/gupkg/README.md](../src/gupkg/README.md). Style and test
rules are in [python_rules.md](python_rules.md), [docstring_schema.md](docstring_schema.md) and [tests.md](tests.md).

## Module map

```text
src/gupkg/            core (the `gupkg` command)
  model/       pure data, no I/O: versions, pkg.toml format 2, settings (schema 5), the run's scope and mode check, package state, plans, checksum policy
  catalog/     discovery and joins over the run's root and the caches of its remote sources; the only place package state is derived
  services/    built-in declarative operations: HTTP client, track providers, unpack, [[prepare]], checksum, fingerprints, hooks
  system/      THE side-effect boundary: port.py (the System protocol), windows.py (real), fake.py (tests and --sandbox)
  engine/      planner (pure), executor, appbuild (atomic App), effects, portable data, locks, lookup (the vendor look of update), health, lifecycle
  report/      events, the Rich console renderer, log files, the --json documents
  selfmgmt/    gupkg's own tree: where it lives, MANIFEST.sha256 status, elevated-run trust checks
  launchers/   the code that copies install.cmd, manage.cmd and check-updates.cmd (the tracker launcher) from src/templates/
  scope.py, settingsload.py, targets.py, distcopy.py   the one Scope of a run (mode from the process token, root), its settings, target -> package, copying a distribution into the root
  cli.py       the grammar -> lifecycle calls -> exit code; --json, --plan, --events-file, --no-input; the pass-through commands tui and manager
src/gupkg_ui/         shared by the two UI programs; reads through core, never the engine
src/gupkg_tui/        gupkg-tui: one package's view
src/gupkg_manager/    gupkg-manager: the browser and the batch commands (status, update, verify, repair, install, uninstall, sync)
src/gupkg_registry/   the registry maintainer tool (separate, not in the bundle)
```

Dependency rules:

- Inside `gupkg`: `model` <- `catalog`, `services` <- `engine` <- `cli`. `system` is reached only through the `System` protocol that
  `engine` and `services` receive. Nothing below `cli` prints or reads input, and there are no function-local imports hiding cycles.
- The separate programs build on core (D44): `gupkg_ui`, `gupkg_tui`, and `gupkg_manager` may import core, and core
  never imports them. The UI programs use core only to read; every operation they perform is a `gupkg` call through the machine
  interface (`--json`, `--plan`, `--events-file`, `--no-input`), to the `gupkg.cmd` of their own tree.
- Core contains no code for 0.17 data (D33, D54): no format 1 reader, no `_bootstrap` handling, no migration of old layouts, no aliases.
- A run has one `Scope`, built once at process start from the process token (D47). Nothing below `cli` builds another one, and no
  code starts an elevated copy of gupkg (D49).
- The Windows registry is written, never read to learn anything (D18); a test checks the behaviour through `FakeSystem`'s access log.

## Testing

- **One boundary.** `System` is the only way to create links, read or write environment and `PATH` values, create shortcuts, broadcast
  changes, ask about elevation, run processes or fetch URLs. `WindowsSystem` is real; `FakeSystem` keeps registry values, shortcut
  records and elevation state in memory, uses real temporary folders for files and serves URLs from a fixture map.
- **Plans are data.** Planner tests assert on `InstallPlan`; executor tests run a plan against `FakeSystem` and assert on files,
  environment, shortcut records and receipts. Nothing patches module attributes.
- **Sandbox mode.** `gupkg --sandbox DIR ...` runs the real command line with `FakeSystem` persisted under `DIR`, on the root `DIR\root\<mode>` unless the command names another; manual checks and `pkg check
  --install` use it.
- **Fixtures** (archives, HTTP pages, trackers) are built or written for the test and kept small; no test uses the network and no test
  copies another repository's data. The packages of the real registry are tested in the registry repository (`gupkg-registry`); its
  own tests run gupkg's code against its data, and the release tier runs them against this checkout
  (`tests/project/test_registry_checks.py`: `gupkg-registry\_scripts\test.cmd` with `GUPKG_REPO` set to this checkout; the registry
  folder is found through `GUPKG_REGISTRY_REPO`, or as `gupkg-registry` in the checkout or in a folder above it, and the test is
  skipped when there is none). Tests that need real Windows are marked
  `process`, and the `WindowsSystem` contract tests also run against `FakeSystem` so the two cannot drift. A test
  double must write only under `tmp_path`, never relative to the current directory.
- **Tiers.** Every test module declares what its tests touch (`pytest.mark.unit`, `process` or `release`; policy in
  [tests.md](tests.md) section 5), and a `unit` test that starts a process, sleeps or opens a socket fails. Run
  `_scripts\test.cmd` (`unit`, required when a task is complete; while working, running the area's tests is an aid, not a requirement), `_scripts\test.cmd --process` (`unit` and `process`, before calling a
  change done) or `_scripts\test.cmd --all` (every tier, before a merge, and after a change to the build, bootstrap,
  self-update or activation). The option must be the first argument; every other argument goes to pytest unchanged, and a `-m` of your own overrides the
  tier selection. The last line it prints names the tiers that ran; when nothing was selected (exit 5) it says which tier ran
  and that `--process` or `--all` is needed for a process or release test.
- Anything that needs UAC, the Start Menu, a real `PATH` broadcast or a real release is a numbered entry in
  [tests/manual_smoke.md](../tests/manual_smoke.md).
- The documentation is tested: `tests/test_documentation.py` checks that no link in `README.md` and `_docs/` points to a missing file or
  heading and that the README command reference lists the commands of `gupkg --help`.

## Package launchers and shims

A version directory carries `install.cmd` and `manage.cmd` (a tracker folder carries `check-updates.cmd`, which runs
`gupkg update NAME --download-only`; the file keeps its name because the registry layout names it), all finished files of `src/templates/`
(in a release, `templates` beside the `gupkg` package), copied byte for byte by `gupkg.launchers` for whichever gupkg runs `update`,
`pkg new/launchers/adopt/bundle/export`, or the registry tool. Do not name a launcher `gupkg-tui.cmd`: that is the program of a gupkg tree.
They find a gupkg relative to themselves (the bundled copy, then the folder in `<root>\.gupkg\gupkg-location`, then `PATH`; an elevated launcher takes only admin-only candidates) and forward their arguments through `cmd.exe`, so
a `%`, `^` or `"` inside a forwarded argument is re-expanded by `cmd`: call `gupkg` directly for such values (documented, not fixed).

The Python package folder of a release (`gupkg\gupkg\`) also holds `gupkg.exe`, `gupkg-tui.exe` and so on beside their `.config.toml` (a `cmd /d /s /c <name>.cmd` shim made by
`tools/build_standalone.py`). Their relative argument `gupkg.cmd` is resolved by `cmd.exe` against the *current directory*, not the shim's
folder, so they work only when started from their own folder. The shims that gupkg installs from `pkg.toml` do not use them: they start `$App\gupkg\python\python.exe` by absolute path with the fixed
arguments `-I -s -B -S $App\gupkg\bootstrap.py` (a `.cmd` target would run as `cmd /c` and mangle the arguments). The tree's own `.cmd` wrappers are what `gupkg-location`, the package launchers and the UI programs call.

### One distribution, built in the development tree

gupkg is distributed as one self-contained release ZIP,
`gupkg-<version>-win-amd64.zip`. Everything that acquires or verifies its
contents at build time lives in `tools/` and `_scripts/` of the development tree
and is never shipped or reachable from `gupkg`; installed code only *checks*
integrity data:

| Tool | Role |
| --- | --- |
| `tools/fetch_runtime.py` (`_scripts\fetch-runtime.cmd`) | The only place that pins the embeddable CPython URL and SHA-256. Fetches and verifies it, writes `._pth`, installs `tools/gupkg-deps.lock` with the `.venv`'s pip (`--target`, cross-targeted at the bundled CPython, `--require-hashes --only-binary=:all: --no-deps`). |
| `tools/update_deps.py` | Resolves newer releases, shows the plan, rewrites the lock and refreshes the committed runtime's `site-packages` the same way the build installs them (`--repair` reinstalls the lock; `--python` names the interpreter whose pip does it). |
| `tools/check_deps.py` | Compares the lock with PyPI (exit 1 when pins are stale). |
| `tools/build_standalone.py` (`_scripts\build-standalone.cmd`) | Verifies the inputs, assembles the version tree, fails if pip, setuptools or ensurepip is in it, writes `gupkg/RELEASE.txt` and `gupkg/MANIFEST.sha256`, runs the build probe on the staged tree, zips it and prints the ZIP's SHA-256. |
| `tools/release.py` (`_scripts\release.cmd`) | Builds, tags, uploads the ZIP and its `.sha256` file to GitHub release `v<version>`, checks the uploaded bytes, and records the digest in `RELEASES.md`. |
| `tools/check_release.py` (`_scripts\check-release.cmd`) | Downloads the published release and checks it against its `RELEASES.md` row (tags, SHA-256s, `RELEASE.txt`, `MANIFEST.sha256`). |
| `tools/bump_version.py` (`_scripts\bump.cmd`) | Raises or sets the version in `_version.py`. |

**Where pip lives.** The bundled runtime (`src/gupkg/python` and every release)
has no pip, setuptools or ensurepip, and `tools/gupkg-deps.lock` does not list
them. pip exists only in the development `.venv` (`python -m venv .venv`, which
includes pip). Packages reach the runtime at one point, the build, which uses the
`.venv`'s pip to install hash-pinned wheels into the bundle's `site-packages`.
To refresh the committed runtime's `site-packages` run
`.venv\Scripts\python tools\update_deps.py` (add `--repair` to reinstall the
lock unchanged). The build ends with a probe: the staged
`python\python.exe -I -s -B` imports every top-level package of the lock (by
import name, read from each `RECORD`), the entry modules of the programs
(`gupkg.cli`, `gupkg_ui`, `gupkg_tui.cli`,
`gupkg_manager.cli`; see `PROBE_MODULES` in `tools/build_standalone.py`), and
asserts pip and ensurepip are not importable. A failing probe fails the build.

At run time the launcher starts only `python\python.exe` from its own folder
(`-I -s -B -S`); there is no system-Python lookup, no run-time pip and no
dependency probe. `gupkg.integrity` is the checking half of the manifest:
`gupkg self status`, the populate script of gupkg's own package
(`pkg.local/populate.py`) and the tests use it. `src/gupkg/python/` stays committed so a checkout runs without a
build step. The ZIP digest in `RELEASES.md` covers the manifest in transit; after
installation it relies on admin-only folder permissions.

## Development environment

The dev tree uses one explicit interpreter and never probes for another.
`_scripts\setup.cmd` creates `.venv` (it tries `uv venv --seed`, then `python -m venv`, so pip is always present)
and installs `requirements-dev.txt`; run it once, or let any other script run it when `.venv` is missing.
`_scripts\setup.cmd C:\path\python.exe` picks the interpreter (3.11 or newer) and `--force` recreates the environment.
The release steps (`bump`, `release`, `check-release`) are in the Operations guide.

Every script in `_scripts\` uses `.venv\Scripts\python.exe` only. `requirements-dev.txt` holds pytest and the
same runtime package versions as `tools/gupkg-deps.lock`. Run the tests with
`_scripts\test.cmd`. To try gupkg by hand, run `_scripts\run.cmd <arguments>`: it
starts `src\gupkg\gupkg.cmd`, so gupkg runs on its bundled Python like it does
for a user. `python -m gupkg` works only on the bundled Python, so tests that
start gupkg as a process use `src\gupkg\gupkg.cmd`.
