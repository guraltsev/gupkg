# Packages from vendor installers

Some programs exist only as an installer (`setup.exe`), downloaded or on a disc or external drive. This guide says how to write the `pkg.toml`
that installs one without questions. It is written for a person or an LLM that looks at an installer **once**; afterwards
`gupkg install` only follows the file.

Prefer an archive when there is one, or a way that unpacks the installer without running it: `extract = true` for Inno Setup (also used by
GOG), and `kind = "nsis"`, `"msi"` or `"sfx"` for the others. Run an installer only when none of these works.

## Unpack it, without running it

```toml
format = 2
description = "Teardown"
modes = ["user"]

[source]
file = "setup.exe"                                          # in the folder src beside pkg.toml
sha256 = "<sha256 of setup.exe>"
require = ["teardown.exe"]                                  # proves that everything was unpacked

[source.installer]
extract = true
files = { "setup-1.bin" = "<sha256>", "setup-2.bin" = "<sha256>" }

[[shortcut]]
name = "Teardown"
target = "$App\\teardown.exe"
```

The bundled `innoextract` 1.9 does it. No code of the vendor runs, so nothing changes outside `App`: no shortcut, no registry key, no question.

- **DirectX and Visual C++ are not installed.** The setups of runtimes that a GOG installer brings (`__redist`) are left out of `App`, and the output names
  them. If the program does not start without one, install that runtime yourself, once for all programs.
- A few old programs read registry keys that their installer writes. Those need `run`.
- The files of all languages and optional parts are unpacked, because nobody chooses.
- It reads installers made with Inno Setup up to 6.0.5. For a newer one it fails, and nothing is installed; use `run`.

## Run it

```text
E:\Games\Teardown\1.0\
    pkg.toml
    pkg.local\cleanup.ps1
    src\setup.exe  src\setup-1.bin  src\setup-2.bin
```

```toml
format = 2
description = "Teardown"
modes = ["user"]

[source]
file = "setup.exe"                                          # or download_url = "source:NAME/..." or "https://..."
sha256 = "<sha256 of setup.exe>"
require = ["teardown.exe"]                                  # proves that the installation is complete

[source.installer]
run = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-", "/CURRENTUSER", "/NOICONS", "/DIR=$Stage"]
files = { "setup-1.bin" = "<sha256>", "setup-2.bin" = "<sha256>" }
timeout_minutes = 240
cleanup = "pkg.local/cleanup.ps1"

[[shortcut]]
name = "Teardown"
target = "$App\\teardown.exe"
```

| Key of `[source.installer]` | Meaning |
| --- | --- |
| `extract` | `true`: unpack the installer (above). Not together with `run` or `cleanup`. |
| `run` | The arguments. `$Stage` is the folder to install into; no argument may name another place. |
| `files` | The data files beside a local installer (`file`, `source:` or `file:///`), each with its SHA-256. gupkg warns about `.bin` files that are named after the installer and not listed. |
| `timeout_minutes` | The longest time the installer may take: 1 to 1200, default 30. |
| `cleanup` | A script in `pkg.local` that undoes what the installer changed elsewhere (below). |

`sha256` and the hashes in `files` are required: `Get-FileHash E:\Games\Teardown\1.0\src\*` prints them.

**Where the installer is.** `file = "setup.exe"` is in the folder `src` beside `pkg.toml`, or in `src` of the same version in a local source; its data files lie beside it. With data
files, `file` does not go with a `download_url`, because an address offers one file only. An installer that should stay in a collection of yours is named through its source:
`gupkg source add games E:\Games`, then `download_url = "source:games/Old World/setup.exe"`. In both cases it runs from where it is, beside its data files, and nothing of it is
copied into the root. With `run`, an administrator run starts it from its work folder when standard users can change the folder of the files, since they could put a DLL beside
the installer. On the drive of the root the files get hard links there, which cost nothing; from another drive they are copied, and so they are in any administrator run when they are not on a local
NTFS drive. The copies take their size on the disk of the root and are deleted afterwards.

## Steps

1. **Find the family of the installer.** Search the file for its name: `Select-String -Path setup.exe -Pattern "Inno Setup","Nullsoft" -Quiet` tells
   whether one of them made it, and *Properties > Details* often says so too.
2. **Take the arguments of the family** from the table, and those that the vendor documents. For Inno Setup try `extract = true` first.
3. **Hash** the installer and every file that it reads.
4. **Write `pkg.toml`** with `require` for the main program. An installer can end early without an error, and `require` is what notices it.
5. **Check it:** `gupkg pkg check E:\Games\Teardown\1.0`, then `gupkg --root D:\Apps install E:\Games\Teardown\1.0 --plan`.
6. **Install it** (the same without `--plan`). After a failure correct the file on the drive and run the command again: nothing stays in the root. Read the warning that names the changes outside `App`. Write the cleanup script for those that belong to this program.
7. **Start the program.** One that needs a registry key or a runtime from its installer says so now.

| Family | Arguments | Notes |
| --- | --- | --- |
| Inno Setup | as in the recipe | Try `extract = true` first. `/CURRENTUSER` keeps an installer that allows it from asking for administrator rights. Optional shortcuts are tasks: `/MERGETASKS=!desktopicon` turns off the usual one. |
| GOG | none | Use `extract = true`. When it runs, it installs DirectX and Visual C++ too, for which there is no known switch, and one that was tried crashed afterwards. |
| NSIS | `["/S", "/D=$Stage"]` | `/D=` must be last and has no quotes. Try `kind = "nsis"` first. |
| MSI in an `.exe` | none that is common | Look for the vendor's documentation, or unpack the `.msi` and use `kind = "msi"`. |

Tried with gupkg: the Inno Setup arguments with GIMP and HeavyLoad, and `extract = true` with one GOG game (Inno Setup 5.6).

**Administrator rights.** gupkg runs an installer with its own rights. An installer for all users may show the Windows question for administrator
rights, which no argument prevents; `/CURRENTUSER` helps where the vendor allows it.

**An installer that fails.** Add `"/LOG=setup.log"` to the arguments of an Inno Setup installer. The log is in the folder `installer` of the work folder
(`paths.work` in the cleanup script), which is deleted afterwards, so let the cleanup script copy it.

**Questions.** gupkg does not notice that an installer waits for an answer. It is stopped after `timeout_minutes`, so use a short time for the first
attempt.

## What changes outside App

gupkg looks at the computer before and after the installer: Start Menus and desktops, the installed apps, programs that start with Windows, environment
variables, services, file types, the vendors' registry keys, and the folders in `Program Files`, `ProgramData`, `AppData` and Documents. Scheduled tasks
are seen only in an elevated run. This is a heuristic:

- a change in another place, or inside a folder or registry key that was there before, is not noticed;
- a change that another program made meanwhile is reported too.

A new shortcut that starts something in the staging folder is deleted, because it would lead nowhere; use `[[shortcut]]` instead. Everything else goes to the
cleanup script, and what is left after it is named in a warning and in the log of the run. gupkg undoes nothing else, and `uninstall` does not either.

## Several installers: DLCs and patches

Name the installers of the DLCs as `[[source.extra]]`. gupkg checks them like the main one, and a `[[prepare]] module` adds them with `ctx.unpack("setup_dlc1.exe")`, which unpacks
an Inno Setup or GOG installer without running it. Its `.bin` parts are extra files too; they lie beside it when the step runs. The
[cookbook](cookbook.md#put-a-game-together-from-several-files-dlcs-patches) has the recipe.

## The cleanup script

It runs after the installer has ended, **also when the installer failed**. It is a `.py` file with `PKG_MODULE_API = 2` and `cleanup(ctx)`, or a `.ps1`, `.cmd`,
`.bat` or `.exe` that reads the same as JSON from standard input. `options` holds:

- `succeeded`: whether the installer ended with status 0;
- `changes`: a list of `{ kind, where, detail, new }`. `kind` is `shortcut` (a link on a desktop, or any file or folder in a Start Menu), `folder`, `program`, `startup`, `environment`, `service`, `task`, `setting`
  or `file type`. `where` is a path, or a registry key as PowerShell writes it; for `startup` and `environment` its last part is the name of a value.
  `new` is false for something that was there before and changed.

A new Start Menu folder is listed, and so is everything in it, so what a script wants to remove may be gone already. A script other than a Python one
may run for 10 minutes.

Remove only what is new **and** certainly belongs to this program: the user may have made something of their own meanwhile. This one is for a program that names itself in everything it makes:

```powershell
# Removes what the installer of HeavyLoad leaves outside App.
$ErrorActionPreference = 'Stop'
$job = [Console]::In.ReadToEnd() | ConvertFrom-Json
foreach ($change in $job.options.changes) {
    $ours = $change.where -like '*HeavyLoad*' -or $change.detail -like '*HeavyLoad*'
    if ($change.new -and $ours -and $change.kind -in 'shortcut', 'program', 'setting' -and (Test-Path -LiteralPath $change.where)) {
        Remove-Item -LiteralPath $change.where -Recurse -Force
        Write-Output "removed $($change.where)"
    }
}
```

When the script fails, the program is installed all the same, and a warning says what went wrong.
