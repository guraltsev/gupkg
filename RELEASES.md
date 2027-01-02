# gupkg releases

This table is the release registry. Each row names a version, the commit it was
built from, and the SHA-256 of the release ZIP `gupkg-<version>-win-amd64.zip`,
which is attached to the GitHub release `v<version>`. The ZIP is self-contained
(embedded CPython, locked dependencies, native shims and the application).

`gupkg self check-updates` (gupkg's own tracker; 0.17 and 0.18 call it `manager self
update`) and `gupkg-bootstrap.ps1` read this table from the `main` branch: the newest
row is the current release, its ZIP is downloaded from the release asset URL, and the
download is checked against the SHA-256 in the same row before anything is unpacked.
A row marked `-` was published before ZIPs had digests and cannot be installed by this
method.

## Changes in 1.1.1

- **A file that no package owns is no longer overwritten silently.** An install, update, switch or
  `self repair` that would write a shim, a wrapper file or a Start Menu shortcut over a file that no installed
  package owns now stops before any work, names the path, and says how to go on: move or delete the file, or
  repeat the command with `--overwrite=KINDS`. The kinds are named: `orphaned-bin-files` (a shim `.exe`, its
  `.config.toml` or a wrapper in `bin`) and `orphaned-shortcuts` (a Start Menu shortcut), for example
  `gupkg install tool --overwrite=orphaned-bin-files,orphaned-shortcuts`. A bare `--overwrite` is an error. A file
  that already holds what would be written is not a conflict. `check --fix` reports such a file and changes
  nothing. A file that appears while the install runs is refused too (the install stops before `current` moves,
  or the effect is not applied and is reported).
- **`gupkg-manager`, `gupkg-tui` and `gupkg --root DIR manager|tui` take `--root DIR`**, with the meaning it has for
  every other command. A given `--root` that does not exist or is not a folder stops the program at startup (exit
  code 2) and creates nothing; an elevated run still needs an admin-only root.
- **Known limit:** the launcher `gupkg.cmd` is a batch file and splits arguments at `=` and `,`. `--root DIR` and
  `--overwrite=...` are handled; `--skip-checksum=cli` is read as two words (`--skip-checksum` and a target `cli`),
  as it was in 1.1.0 (not fixed yet), and an empty item in `--overwrite=a,,b` is not detected through `gupkg.cmd`.

## Upgrading to 1.1 from 1.0.x

1.1.0 changes how one run is scoped. Nothing is converted automatically; read this before you update.

- **One scope per run.** An elevated gupkg manages the system root and a normal gupkg manages the user's
  root; the mode comes from the process token. `--mode` and the `system:` / `user:` selector prefixes are
  gone, and gupkg no longer starts an elevated copy of itself. To work in system mode, start gupkg or the
  manager elevated; the Start Menu entry "gupkg manager (administrator)" (installed with the system gupkg)
  does that with one click. `--root DIR` names the root of the run.
- **Settings schema 4.** A `settings.toml` with `schema = 3` is refused: change it to `schema = 4`.
  `default_mode` and the tables `[integration.system]`, `[integration.user]` and `[integration.portable]`
  are replaced by one `[integration]` table (`bin`, `start_menu`, `integrate = "full" | "none"`). `[roots]`
  keeps only `system` and `user`, and is read only from `$App\settings.toml` and `--settings`, never from a
  root's own `.gupkg\settings.toml`.
- **Portable is a kind of package.** A package is portable or not, never both: the registry now has a
  separate `<name>-portable` package for each tool that used to offer both. Install the one you want. A
  portable package installs in user mode only. `[user]` and `[system]` step tables are gone (plain
  `[[prepare]]`).
- **Registry.** Run `gupkg registry sync` after updating: this gupkg reads only the converted registry.
- **Launchers** (`install.cmd`, `gupkg-tui.cmd`, `check-updates.cmd` of a package) look for gupkg in this
  order: the copy bundled in the package, the folder named in `<root>\.gupkg\gupkg-location` (written when
  the gupkg package is installed), then `PATH`. The root forwarder is gone.
- **A package cannot take another package's names.** An install, update, switch or repair that would
  create a shim, wrapper, Start Menu shortcut or environment variable that another installed package
  already provides stops before any work, and names both packages.
- **Machine interface `"api": 2`.** `relaunched`, `child_exit_code`, `child_raw_exit_code` and the
  `child-no-result` error are gone from the JSON documents; `list`, `info` and `search` carry `mode` and
  `root` once, at document level.
- **No migration code.** `gupkg migrate` and the readers of 0.17 data are removed. A package folder
  without an install record is listed `broken`; fix it with `gupkg install <name>`. Moving from 0.17 or 0.18
  needs a 1.0.x release (below) or a fresh install.
- **Failure reports** now say what state a failed step left and the command that fixes it (`uninstall
  --purge` with a locked file, an `update` that fails after `current` moved, a package whose `current` is
  missing, `self status`).

The section below describes the move to 1.0 and applies to 1.0.x only.

## Migrating to 1.0 from 0.17 or 0.18

1.0 changes the package format (`pkg.toml` format 2), the settings file
(`settings.toml`) and the command line, and it carries no code for 0.17 data. Moving an
existing machine is two one-time steps; nothing is converted automatically.

1. **Re-run the bootstrap once.** 0.18's `self update` stops at a 1.0 release and names the
   bootstrap; 0.17 has no such notice. Download `gupkg-bootstrap.cmd` and run it with the
   scope of the old install (`-Scope system` from an elevated shell for an all-users
   install). It installs 1.0 as an ordinary package, creates the root data folder
   `<root>\.gupkg\` and the root forwarder, and leaves the old version directories
   untouched (`gupkg cleanup` removes them when you choose).
2. **Convert your data with the migration tool.** `gupkg migrate settings
   <gupkg-config.toml>` converts the manager configuration, and `gupkg migrate package
   <root>` converts every package definition (`_bootstrap` becomes `_check_updates`) and
   adopts the installed packages, so no reinstall is needed and `gupkg uninstall` still
   removes what 0.17 created. Add `--check` first to see the result without changing
   anything.

What changed for you: checking for updates and installing are two commands
(`gupkg check-updates NAME`, then `gupkg update NAME`); `gupkg manager ...` and `gupkg tui`
start the separate programs `gupkg-manager` and `gupkg-tui`; `--scope` is `--mode`;
`--no-checksum` is `--skip-checksum` (missing hashes only); `config-check` is `gupkg pkg
check`; `doctor` is `gupkg check`. The full table is in `_docs/rehaul_design.md` section 10.3
and the runbook is `_docs/operations.md`.

Add rows with `python tools/release.py "notes"` rather than by hand. Each row
names the commit that contains the released code, not the commit that adds the
row.

| Version | Commit | Date | SHA-256 | Notes |
|---|---|---|---|---|
| 1.1.30 | `5084e3742839cb0cbc0eb08f4ca2c6110e8af7cc` | 2027-01-02 | 5bc1232773113c1e583734e6733386668d5658cbbdd7e0e427b73af243330fda | One layout for root, sources and backup; keep and back up downloads; DLC files; pkg accept removed; safer cleanup |
| 1.1.29 | `4d63a5a00c44f1e621e751efb391b8b156666b6a` | 2026-12-31 | 095dc78b8851c99faa94552b6a245a46268ea9a16659b173ec879cb661c4acb8 | GOG and Inno Setup installers are unpacked without running them; App.7z and installers live in src; named sources in download_url |
| 1.1.28 | `199da064b647eb53efa11784c6fdb6f27ec95996` | 2026-12-31 | 29a0025b4f7122f851fd24dbc4af9751f8b45c1c58fe7007ad686288446b3a19 | purge names other copies; certified copies in a source (App.certificate, --check) |
| 1.1.27 | `d0147277d6f24db1b50e8b130bcf25e3e0a8ca28` | 2026-12-30 | 684585320e15cb82cc8c51671cae959d4d4cb4d14743dcbfbb2e70d1d518f75c | pkg pack: --level (store, fast, normal, high, max; default now normal) and --test, which tries every level on a sample and suggests one |
| 1.1.26 | `557a5a01b79207e86c4f77bd2f244b42b39de044` | 2026-12-27 | dd06bc9aa114815db97976beab30a914b941221f1b54f333a529570d49f9b5bd | The log of a run that finds no package goes to the root it acts on |
| 1.1.25 | `af9c5259cf9a99287796b426a5ac16f7afb05585` | 2026-12-27 | 1f834565ccf541d3ddb4b3d76ec37e010e8301a35bd7ebb3c511a5ddaf684fd8 | AutoHotkey-style installer links are accepted; the registry tool supports packages with hooks |
| 1.1.24 | `bbfd1bbb843fbe4147339f00ca950e1b3bb5d981` | 2026-12-26 | 62159772e84e88476af670d2670b4f1704184919574181f63ab749bbf8a410a2 | gupkg 1.1.24 |
| 1.1.23 | `03a01112760416f8fb793a7a4d839f6f1ba0b965` | 2026-12-26 | c3d9243de68aee6152e23102d9b973ea8e51947266f59a72ae17e11bdeb1df51 | gupkg verify --fix brings packages installed by an older gupkg up to date; harmless differences are notes; an unreadable pkg.toml is reported; suggested commands quote names with spaces; cleanup prunes logs in grouping folders |
| 1.1.22 | `671920bc66a6accd2c358ad4d27bc78b738fa2b9` | 2026-12-26 | 1b4674954dbcbae36fa84301089e29ce8cd7b0d29c49d2425bacdb25b13b179e | Folder sources and gupkg source, --from, --refresh-definition, file logs; verify reports effects that were not applied; cleanup --plan lists what goes; update without a recipe takes registry versions |
| 1.1.21 | `8951f00bb777bdded4bc8da3b6dcaa75fcc98feb` | 2026-12-26 | 368e1cb011e04c58348272539034479bb454cf576ddb1bc700c5db03010ff2bb | Pack old versions, file logs, persist; fix --refresh resetting settings |
| 1.1.20 | `1963ab12bd6c60e14438859bf97023e291b4104a` | 2026-12-20 | 1e28df07b8bbc1b64715188556d63b28c03f1526416b9e17241324caf881c914 | Readable run output and logs (one line per unchanged package, closing summary); update records the hash of a recipe it copies; --refresh-recipe and a warning for an old kept recipe |
| 1.1.19 | `016218cbdf6e2a364e8e1341ec1515570b0463e3` | 2026-12-19 | eacfef8c4c3e2cf8357bcc1d8a0395a56e0ffa3bfc331647c9fe928bad634970 | verify --fix rewrites launchers of an older gupkg; no stray folders for packages that are not installed; sync status line |
| 1.1.18 | `ebc2c68041621e3317a8a32f77b044998240cde9` | 2026-12-19 | 11ae479b4abae449009dcb62581d3c88fdef0002768887dd2f7b07b31d61c9d2 | Updates straight from the vendor, one update command (--check-only, --download-only), verify, gupkg-manager command line, settings schema 5 |
| 1.1.17 | `0ea2c0dec1a06bebbbc3b8cbbfb7735775c852f1` | 2026-11-11 | c46ec706001fbd4b0509bcda29aaa02ec44b658ea9a2e4fc9dd6507b17b1cd08 | gupkg 1.1.17 |
| 1.1.16 | `f1493dfaf4e69c40acc2efcd21efdf19260e3467` | 2026-11-07 | 8ef9172a50999070e455a487dd7bf1b9afcd791bcdc3f41f6e03d0aeadb98f0a | Shims: search_path finds a bare target on PATH; prefer_targets (e.g. $App\.venv) before the target; .bat/.cmd targets get their arguments |
| 1.1.15 | `f8455813e15c5f50c7036ac8f7ec95660e0a9631` | 2026-11-06 | df1e260bfd1feeb3f998a6b0ded00afff8042c66fabeb26f7c6fb9ebe36598c0 | check-updates: registry and upstream are separate sources, chosen per root (check_updates.sources); --check-only; an empty package or a version without App is never reported as up to date |
| 1.1.14 | `23dffbaf7e5404de7cfbd30026225781926a92e0` | 2026-11-05 | 64ce9adeb5c0398510cee9ae177571c5942c1cca6e811652dcd1f5a7e323117c | gupkg 1.1.14 |
| 1.1.13 | `4cd484684de8b8c633ce82bbb917adf432bb64b5` | 2026-11-01 | 85910f282e8601107d5c3a885b914ee9fb99af84f163a892dc84f04e3493d476 | "Maintainer scripts folder renamed to _scripts; test-suite rework: registry data and tests moved to the registry repository" |
| 1.1.12 | `ce4a452049a5de8fa7988c751f299a0bd7876eec` | 2026-10-31 | 52f9fdec69778796f702ec232dffa80b3ec944f167ec864a98d42a9a402a4248 | Package launchers keep option=value arguments intact |
| 1.1.11 | `3b79c38fba0bdf8abc27d534849297c820f2b04b` | 2026-10-31 | cb102ee26be5dab73068fa9333c4eec380e8952af36e9eace055f2b7614000fe | gupkg 1.1.11 |
| 1.1.9 | `6ed2ba56268502325e160f50c2c6916ef48ae60c` | 2026-10-31 | 5fd1bf10916495ad3b5fcd48b35240b5a3ad2f9169d3d5836125d1273d0861c7 | gupkg-manager repair --all reinstalls every installed package (shortcuts, shims, PATH entries) |
| 1.1.8 | `e945ce29916c8221d8eda72f08fcec54d15f7c88` | 2026-10-31 | e2bd093b544aa0331f96b073e1748138999fe7701decb6714d5d29c6a506b6b2 | Repair rewrites every owned effect (outdated shim launchers are replaced, also while running) - subcommand help lists every action |
| 1.1.7 | `8778bf5c0e8a7ea0580e65564302ea3c9aafe84b` | 2026-10-31 | aade1b71f54f16b90bf568b2748c7bfd418d9e0419ba058a3800350faae65300 | gupkg 1.1.7 |
| 1.1.6 | `a3cdfcb486e388bdd4ee79fdc869837e103226a4` | 2026-10-31 | c5b9efabd369f373cda935f46be1f33f8730893b53b9b2a4b9b3a3bcb5d49986 | gupkg 1.1.6 |
| 1.1.5 | `5c3e29efdbdbe5a306135fed9ee7da88491301fd` | 2026-10-30 | b9f495054563dfebd89d04e96db74669244c618df2d2ec00a14e3ff7dc81cf0f | gupkg 1.1.5 |
| 1.1.3 | `9320a3ef59bec345d150019dd1a9e99c359ceb7a` | 2026-10-30 | 80d0fc39333cbb1da5b67009e0ea69b9208d08cea6b4ddde6e4937125336c567 | Add gupkg pkg adopt - package a program an installer already unpacked |
| 1.1.2 | `12523591e1f7f1162e9c386b63ef66ef09a4b764` | 2026-10-30 | dab70bad054fa9e73516b64afd0294849a646f53fdaa46300d8c6075903cf695 | gupkg 1.1.2 |
| 1.1.1 | `909b8f92488d83ef46210ac1ac33cf9990375067` | 2026-10-29 | 0d2e580e3f78b1d6a27171e25a09aa002ec80f73861013f40d080ed5c262d147 | Named --overwrite kinds for unowned files - --root for the manager and TUI |
| 1.1.0 | `908f406e0958b5eaec3b189a94241fe2562f4887` | 2026-10-29 | 96ad40619043dac3c1245f6e6c227d8ec85f7ef5f643b3bf798e6789caf8bfc8 | One scope per run - settings schema 4 - portable packages - new launcher order - api 2 |
| 1.0.8 | `3386d3eb5bdd8498406f7e0548d94c99d1894428` | 2026-10-25 | 63912039a499b9e9065128583a57b33644a4fbdbc3a2f4250209eafa619d6b4a | gupkg 1.0.8 |
| 1.0.7 | `c72a82f1dea839d0e6ab38f6dd564adb6d331aae` | 2026-10-25 | ccb410a83da145bb3184a4d6704ed31206bdb9827312aca6c247e1f7781db901 | gupkg 1.0.7 |
| 1.0.5 | `111aaff7cc6bea47ac1095567ec6d6e09053dd4a` | 2026-10-25 | 33f69fd433935bce5d96b9d91a8298db9bf3ce9bb2991a319fbbf31b5c4b0acd | gupkg 1.0.5 |
| 1.0.4 | `e0397429c0c5f775b9e3ee032d5c04c6eed73b1a` | 2026-10-25 | e6860fe8c705b136e6343a4d192552bfe2d4ac6a030e8c19ae561b25982f3ccb | gupkg 1.0.4 |
| 1.0.3 | `effcc9ac30d5292ab1019b545247e5fdd8813079` | 2026-10-25 | cff314eb0ce2b22f5c90154e74680e0ced2ea704cd20e9e519ebcd126ddebe46 | gupkg 1.0.3 |
| 1.0.2 | `296243c4c2f04970361cbdf082241af0d33e7082` | 2026-10-25 | 184817d040847cf5054ec3ef5f76c74270494167f361112c12c92c479d3c029c | gupkg 1.0.2 |
| 1.0.1 | `b505b7d59dc67a579b6678ec38f103fcf7ca6a4a` | 2026-10-24 | 442f465c6046ee4801f3dd4e5f3ec8e2448661043eefe431e8c26bcc6f84608d | gupkg 1.0.1 |
| 1.0.0 | `e8587967075f10fcc7c157c0951e4693ac84dec2` | 2026-10-24 | 22e520905afe0666051e4917be722bcc8144ae14e687b8422be65c32411a2673 | gupkg 1.0: format 2 packages, unified CLI, gupkg-tui and gupkg-manager, bundled mode, new bootstrap |
| 0.18.0 | `0a4a63ff0b287148cdedf05244f5d275f2b0c45b` | 2026-10-22 | 240d4ace40059a6ca65d85241459881f7692aa4029ff084408f16823f437d124 | Stage 0: self-contained release ZIP, native shortcuts and junctions, one bundled interpreter, no pip in the bundle |
| 0.17.0 | `800780eb9575f0455e1eaf2c71a3a543f51559e7` | 2026-10-21 | - | Template folder renamed from pkg.bootstrap to _bootstrap |
| 0.16.0 | `940ae3705bffbe8a924425706da12263ac0bed20` | 2026-10-18 | - | Folder name is the single source of identity; plain-string versions with .local.<rev>; no v prefix |
| 0.15.0 | `2081044d69fadf60e6a94c94b468022d1ae345d1` | 2026-10-17 | - | TUI progress and scrolling fixes, streamed update checks, saved update status, colors |
| 0.14.1 | `dee0b5c3167318213127ca583fbfb023dce14a8c` | 2026-10-17 | - | Point all URLs at the renamed gupkg repository |
| 0.14.0 | `e464847ea04620efe42e3ddee189fbadd96e24be` | 2026-10-17 | - | notes |
| 0.13.8 | `a33d83a593666ebb4e5c67675645af70f984580f` | 2026-10-17 | - | Fix elevated manager init (registry cache location, no leftover invalid config) |
| 0.13.7 | `be4c45399bd39f52307961da8d3cf28f3c3661f4` | 2026-10-17 | - | Fresh-clone tests, maintenance scripts, registry tag publishing, registry cache trust |
| 0.13.6 | `5f31a7e8c59dd6b64168b58765a1a39803a30f2e` | 2026-10-17 | - | Elevated runs refuse a registry cache that is not admin-only |
| 0.13.5 | `24f750ffc9823d91cb139f7ecca495f7dbb2cb08` | 2026-10-16 | - | Manager configuration is read only from the gupkg folder (no APPDATA or GUPKG_HOME); elevated runs require it admin-only |
| 0.13.4 | `e49a797a7cc92e6e9b40896a27c87ba3c47f6ea7` | 2026-10-16 | - | Fix HTTPS verification failures on github.com with the bundled Python 3.12 |
| 0.13.3 | `701473cdd21e335a32e3b3eb0f5a3b35a997970a` | 2026-10-16 | - | Install no longer tries to populate App from a Git origin |
| 0.13.2 | `d7027ba5076322d329e0cee1f1dc744bd620fe6e` | 2026-10-16 | - | Fix bundled runtime: commit .pyd modules and Lib that were gitignored |
| 0.13.1 | `abc2fa363ab0d3b420ddd7db33f8b3ddfa37fd5c` | 2026-10-16 | - | Fix elevated system-scope bootstrap: ACL hardening and bundled runtime provisioning |
| 0.13.0 | `8d0ef1abf17a0f2195aeba84cd6d906d2c154252` | 2026-10-16 | - | Trusted runtime for elevated runs: isolated bundled Python, admin-only ACL check, hash-locked dependencies with repair-deps/update-deps |
| 0.12.1 | `47fbfca537636d7a8a6e0215706bc35d78eeedb8` | 2026-10-16 | - | Add the gupkg manager shortcut |
