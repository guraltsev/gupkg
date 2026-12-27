"""Build gupkg from the working tree and install it on this machine, without a commit, a tag or a release.

Usage and API
-------------
``python tools/install_local.py [--scope system|user] [--build-only]`` (or ``_scripts\\install-local.cmd``). The version is the
declared one with a fourth number, such as ``1.1.23.2``: it is newer than 1.1.23 and older than 1.1.24, so the next release
replaces it. It has only numbers, because the update recipe in an existing root reads the running version as numbers. ``gupkg switch gupkg VERSION`` goes back to any version that is still in the root.

Implementation Approach
-----------------------
A copy of ``src`` (what Git tracks and the new files that it does not ignore) gets the local version number and goes through the
release build, with its probe. ``gupkg-bootstrap.ps1`` then installs the ZIP as it installs a release, checked against the SHA-256
that this run computed. The build runs without administrator rights; for the system scope only the bootstrap asks for them.
"""

from __future__ import annotations

import argparse
import ctypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_standalone  # noqa: E402
import fetch_runtime  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def main(argv: list[str] | None = None) -> int:
    """Build the local version and install it.

    Parameters
    ----------
    argv : list of str, optional
        Command-line arguments; ``sys.argv[1:]`` when omitted.

    Returns
    -------
    int
        The exit code of the bootstrap; ``0`` with ``--build-only``.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--scope", choices=("system", "user"), default="system", help="where to install it (default: system)")
    parser.add_argument("--build-only", action="store_true", help="build the ZIP and print how to install it")
    args = parser.parse_args(argv)
    elevated = bool(ctypes.windll.shell32.IsUserAnAdmin())
    if args.scope == "user" and elevated and not args.build_only:
        raise SystemExit("[local] The user scope is installed from a terminal without administrator rights.")

    # Number the version after every one that exists, so that nothing installed is overwritten.
    output = ROOT / "dist" / "local"
    drive = Path(os.environ.get("SYSTEMDRIVE", "C:") + "\\")
    roots = (drive / "opt" / "gupkg", Path.home() / "opt" / "gupkg")
    taken = [entry.name for folder in roots if folder.is_dir() for entry in folder.iterdir()]
    taken += [item.name.removeprefix("gupkg-").removesuffix("-win-amd64.zip") for item in output.glob("gupkg-*-win-amd64.zip")]
    version = next_version(build_standalone.source_version(ROOT / "src" / "gupkg"), taken)
    archive, digest = build(version, output)
    print(f"[local] Built gupkg {version}: {archive}")

    # Only the bootstrap runs with administrator rights, in its own window when this terminal has none.
    command = bootstrap_command(args.scope, archive, digest)
    if args.build_only:
        print(f"[local] Install it with: {subprocess.list2cmdline(command)}")
        return 0
    if args.scope == "system" and not elevated:
        print("[local] Windows asks for administrator rights now; the installation runs in its own window.")
        command = elevated_command(command)
    code = subprocess.run(command, check=False).returncode
    if code:
        print(f"[local] The installation failed (exit code {code}). See its message; `gupkg --version` tells which version is active.")
        return code
    print(f"[local] Installed gupkg {version}. To go back: gupkg switch gupkg <version>")
    return 0


def next_version(declared: str, taken: Iterable[str]) -> str:
    """Return *declared* with the first local number above every one in *taken*.

    Parameters
    ----------
    declared : str
        The version in ``_version.py``.
    taken : iterable of str
        Names that exist already; other versions are ignored.

    Returns
    -------
    str
        The local version.

    Examples
    --------
    >>> next_version("1.2.0", ["1.2.0", "1.2.0.2", "1.1.0.7"])
    '1.2.0.3'
    """
    pattern = re.compile(re.escape(declared) + r"\.([0-9]+)")
    numbers = [int(match[1]) for match in map(pattern.fullmatch, taken) if match]
    return f"{declared}.{max(numbers, default=0) + 1}"


def copy_source(root: Path, target: Path, version: str) -> None:
    """Copy ``src`` as it is in the working tree of *root* to *target*, declaring *version*.

    Parameters
    ----------
    root : Path
        The checkout.
    target : Path
        The folder that receives ``src``.
    version : str
        The version to declare in the copy.
    """
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "src"],
        cwd=root, capture_output=True, check=True,
    ).stdout.decode("utf-8")
    for name in filter(None, listed.split("\0")):
        # A file that was deleted but not committed is still listed.
        if (root / name).is_file():
            (target / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / name, target / name)
    declared = target / "src" / "gupkg" / "_version.py"
    text, count = re.subn(r'(?m)^__version__ = "[^"]*"', f'__version__ = "{version}"', declared.read_text(encoding="utf-8"))
    if count != 1:
        raise SystemExit(f"{declared} does not declare one version")
    declared.write_text(text, encoding="utf-8", newline="\n")


def build(version: str, output: Path) -> tuple[Path, str]:
    """Build the release ZIP of the working tree as *version* into *output*; return it and its SHA-256.

    Parameters
    ----------
    version : str
        The local version.
    output : Path
        The folder for the ZIP.

    Returns
    -------
    tuple of (Path, str)
        The ZIP and its SHA-256.
    """
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    archive = output / f"gupkg-{version}-win-amd64.zip"
    with tempfile.TemporaryDirectory(prefix="gupkg-local-") as temporary:
        copy_source(ROOT, Path(temporary), version)
        source = Path(temporary) / "src"
        digest = build_standalone.build_bundle(
            source=source / "gupkg", manifest=source / "pkg.toml", output=archive, commit=f"{commit} and local changes",
            runtime_zip=fetch_runtime.download_runtime_archive(ROOT / "dist" / "cache"), runtime_sha256=fetch_runtime.PYTHON_SHA256,
            deps_lock=fetch_runtime.DEFAULT_LOCK,
        )
    return archive, digest


def bootstrap_command(scope: str, archive: Path, digest: str) -> list[str]:
    """Return the command that installs *archive* like a release.

    Parameters
    ----------
    scope : str
        ``system`` or ``user``.
    archive : Path
        The ZIP.
    digest : str
        Its SHA-256.

    Returns
    -------
    list of str
        The command line.
    """
    shell = Path(os.environ["SYSTEMROOT"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return [str(shell), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "gupkg-bootstrap.ps1"),
            "-Scope", scope, "-Source", str(archive), "-Sha256", digest]


def elevated_command(command: list[str]) -> list[str]:
    """Return a command that runs *command* as administrator, waits for it and has its exit code.

    The new window stays open when the command failed, because its message is nowhere else.

    Parameters
    ----------
    command : list of str
        The command line; its first item is Windows PowerShell.

    Returns
    -------
    list of str
        The command line.
    """
    def quote(text: str) -> str:
        """Return *text* as a PowerShell string."""
        return "'" + text.replace("'", "''") + "'"

    # The window runs: & 'powershell.exe' ... ; on failure it waits for a key; it ends with the same exit code.
    script = command[command.index("-File") + 1]
    options = " ".join(item if item.startswith("-") else quote(item) for item in command[command.index("-File") + 2:])
    inner = f"& {quote(script)} {options}; $code = $LASTEXITCODE; if ($code) {{ Read-Host 'Press Enter to close' }}; exit $code"
    arguments = subprocess.list2cmdline(["-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", inner])
    outer = (
        f"$ErrorActionPreference = 'Stop'; $p = Start-Process -FilePath {quote(command[0])} -Verb RunAs -Wait -PassThru "
        f"-ArgumentList {quote(arguments)}; exit $p.ExitCode"
    )
    return [command[0], "-NoProfile", "-Command", outer]


if __name__ == "__main__":
    raise SystemExit(main())
