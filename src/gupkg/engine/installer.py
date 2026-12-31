"""Run a vendor installer into a staging folder (design 8.4, decision D39).

A version whose ``[source.installer]`` table names ``run`` arguments is populated by running the downloaded installer
(GIMP's Inno Setup 7 installer is the one current user) with ``$Stage`` standing for the staged ``App`` folder. This is
vendor code: it runs with the rights of the gupkg that runs it, and gupkg can only look in the usual places for what it changes
outside the staging folder (``installerchanges.py``). That is why the step is explicit and labelled, and why it is
guarded harder than anything else the populate step does.

Usage and API
-------------
``expand_arguments(run, stage)`` expands ``$Stage`` and refuses arguments that point anywhere but into the stage.
``place_installer(engine, fetched, work, name, version)`` returns the installer where it may be used, after checking it and its data files.
``run_installer(engine, fetched, run, stage, work, require, name, version)`` runs the installer; it returns when the installer
exited with status 0 and the staged ``App`` passed the checks, and raises ``InstallerError`` (or ``ProcessNotAllowed``
under a sandbox that has no double for it) otherwise.

Implementation Approach
-----------------------
Only a file that was verified under the checksum rules and hashed again is run (``reverify``). A download is
copied to the work folder under its published name and hashed once more there. A local installer runs from where it is, beside
its data files; an elevated run copies all of them to the work folder first. What runs is judged admin-only in an elevated run
(the cache and the work folder must both be admin-only). The child gets a minimal environment (machine-level variables
and those that name the usual folders, ``TEMP`` inside the work folder), no standard input, a hard timeout and its output as events. A
destination argument such as ``/DIR=`` must lie inside the stage: an absolute path elsewhere, a ``..`` segment, a UNC
path or a relative path with separators is refused before anything starts. After the run, ``require`` is judged,
and the staged folder must hold no link or junction (an installer could point one outside). The one exception is a symbolic
link to a file of the same ``App`` (AutoHotkey's setup makes one): it is replaced by a copy of that file. A failure removes
the whole staging folder (the caller does), so nothing is left and nothing is activated.
"""

from __future__ import annotations

import hashlib
import ntpath
import os
import re
import shutil
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ..catalog.local import is_inside, is_reparse_point
from ..report.events import Step, Warning, emit, subprocess_lines
from ..services.artifact import FetchedArtifact, reverify
from ..services.unpack.transform import require_paths
from ..services.values import file_name_from_url
from ..system.port import Mode, safe_process_environment, trusted_system_root
from .context import Engine, require_trusted_tools
from .installerchanges import watched_changes

# A ``$Name``, ``${Name}`` or ``$$`` variable reference in an installer argument.
_VARIABLE = re.compile(r"\$(?:\$|\{(?P<braced>[A-Za-z_][A-Za-z0-9_]*)\}|(?P<plain>[A-Za-z_][A-Za-z0-9_]*))")
# An option with an attached value, such as ``/DIR=<value>`` or ``-dir:<value>``.
_OPTION = re.compile(r"^(?P<flag>[/-]{1,2}[A-Za-z][\w-]*)(?P<sep>[=:])(?P<value>.*)$", re.DOTALL)
# A short switch glued to a path-like value, such as ``-o`` followed directly by a drive path.
_GLUED = re.compile(r"^[/-]{1,2}[A-Za-z]{1,3}(?P<value>[A-Za-z]:.*|[\\/~%].*)$", re.DOTALL)
# A pure switch such as ``/VERYSILENT``, which carries no path.
_SWITCH = re.compile(r"[/-]{1,2}[A-Za-z][\w!,.+-]*")
# Windows device names that must never appear as a path segment under the stage.
_DEVICES = frozenset(
    {"con", "prn", "aux", "nul", "conin$", "conout$", *(f"com{n}" for n in range(1, 10)), *(f"lpt{n}" for n in range(1, 10))}
)

# The variables that Windows uses to find the folders of the user and of all users. They hold no secrets.
_FOLDER_VARIABLES = (
    "SystemDrive", "ProgramData", "ALLUSERSPROFILE", "PUBLIC", "ProgramFiles", "ProgramFiles(x86)", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
)
# The Windows error for a program that must be started as administrator.
_ELEVATION_REQUIRED = 740


class InstallerError(RuntimeError):
    """Report that a vendor installer was refused, failed, timed out or left an unacceptable ``App``."""


def expand_arguments(run: Sequence[str], stage: Path) -> list[str]:
    """Return *run* with ``$Stage`` expanded, after refusing every argument that points outside *stage*.

    Parameters
    ----------
    run : sequence of str
        The ``[source.installer] run`` arguments.
    stage : Path
        The staging folder the installer must install into.

    Returns
    -------
    list of str
        The arguments to start the installer with.

    Raises
    ------
    InstallerError
        If an argument uses an unknown variable, holds a control character, or names a path that is not inside *stage*
        (an absolute path elsewhere, a UNC path, a ``..`` segment, or a relative path with a separator).

    Examples
    --------
    Basic usage:

    >>> expanded = expand_arguments(["/VERYSILENT", "/DIR=$Stage"], Path("C:/stage"))
    >>> expanded[0]
    '/VERYSILENT'
    >>> expanded[1].startswith("/DIR=") and "stage" in expanded[1]
    True

    Edge cases:

    >>> expand_arguments(["/DIR=D:/other"], Path("C:/stage"))  # doctest: +ELLIPSIS
    Traceback (most recent call last):
        ...
    gupkg.engine.installer.InstallerError: installer argument '/DIR=D:/other' names 'D:/other'; only a path inside the stage ...
    >>> expand_arguments(["$Home"], Path("C:/stage"))
    Traceback (most recent call last):
        ...
    gupkg.engine.installer.InstallerError: installer argument '$Home' uses $Home; only $Stage exists there
    """
    # Expand every argument and check it before anything is started.
    expanded: list[str] = []
    for text in run:
        def _replace(match: re.Match[str]) -> str:
            """Return the value of one variable reference; only ``$Stage`` (and ``$$``) exist."""
            name = match.group("braced") or match.group("plain")
            if name is None:
                return "$"
            if name != "Stage":
                raise InstallerError(f"installer argument {text!r} uses ${name}; only $Stage exists there")
            return str(stage)

        # Expand the variables, then require the result to stay inside the stage.
        value = _VARIABLE.sub(_replace, text)
        _require_inside(text, value, stage)
        expanded.append(value)
    return expanded


def run_installer(
    engine: Engine,
    fetched: FetchedArtifact,
    run: Sequence[str],
    stage: Path,
    work: Path,
    require: Sequence[str],
    name: str,
    version: str,
    *,
    beside: Path | None = None,
    files: Mapping[str, str] | None = None,
    timeout: float | None = None,
    cleanup: Callable[[Mapping[str, Any]], None] | None = None,
) -> list[str]:
    """Run the verified installer *fetched* into *stage* and validate the result.

    Parameters
    ----------
    engine : Engine
        The engine whose system runs the installer and whose scope sets the environment.
    fetched : FetchedArtifact
        The downloaded and verified installer.
    run : sequence of str
        The ``[source.installer] run`` arguments, before ``$Stage`` expansion.
    stage : Path
        The staging ``App`` folder the installer installs into.
    work : Path
        A scratch folder for the installer copy and its ``TEMP``.
    require : sequence of str
        Paths that must exist in *stage* after the run.
    name, version : str
        Package name and version, used in messages.
    beside : Path, optional
        The local installer that *fetched* is, or is a copy of. It runs where it is; an elevated run copies it and its files to *work*.
    files : mapping of str to str, optional
        The data files below the folder of *beside*, with the SHA-256 of each.
    timeout : float, optional
        Seconds the installer may take; ``engine.installer_timeout`` when omitted.
    cleanup : callable, optional
        Runs the package's cleanup script; see ``watched_changes``.

    Returns
    -------
    list of str
        The expanded arguments the installer ran with.

    Raises
    ------
    InstallerError
        If the file is not an ``.exe``, changed after verification, a data file is missing or has another hash, an argument leaves the stage, the installer fails
        or times out, or the staged ``App`` holds a link that is not to a file of the same ``App``.
    ChecksumMismatch
        If the file changed after it was verified.
    UnpackError
        If a ``require`` path is missing after the installer ran.
    gupkg.selfmgmt.elevation.UntrustedLocationError
        In an elevated run, if the cache or the work folder is not admin-only.
    gupkg.system.port.ProcessNotAllowed
        If a sandbox has no double for the installer (the package needs a real run).
    """
    # Refuse bad arguments before touching the disk.
    arguments = expand_arguments(run, stage)
    installer, folder = place_installer(engine, fetched, work, name, version, beside=beside, files=files)

    # Give the child its own TEMP and make sure the stage exists.
    temp = work / "temp"
    temp.mkdir()
    stage.mkdir(exist_ok=True)

    # Announce the vendor code run, then start it with a minimal environment and a hard timeout.
    command = [str(installer), *arguments]
    emit(Step(f"runs vendor installer: {installer.name} {' '.join(arguments)}", "info"))
    emit(Warning(
        f"{name} {version} runs a vendor installer. Anything it changes outside {stage} is outside gupkg's control "
        "and is not undone by uninstall."
    ))
    limit = engine.installer_timeout if timeout is None else timeout
    # Run with a hard timeout; a timeout or a nonzero exit status is a failure of the whole install.
    try:
        with watched_changes(engine.system, stage, f"{name} {version}", cleanup):
            result = engine.system.run(
                command, cwd=folder, env=installer_environment(engine, temp), on_line=subprocess_lines(command), timeout=limit,
            )
            if result.returncode != 0:
                raise InstallerError(f"The vendor installer of {name} {version} exited with status {result.returncode}")
    except TimeoutError as error:
        raise InstallerError(f"The vendor installer of {name} {version} did not finish within {limit:g} seconds") from error
    except OSError as error:
        # Windows refuses to start such a program without asking, and gupkg never elevates itself.
        if getattr(error, "winerror", None) != _ELEVATION_REQUIRED:
            raise
        raise InstallerError(f"The vendor installer of {name} {version} starts only with administrator rights, which this run does not have") from error

    # The result is judged after the installer ran: it must hold what the package requires and no link out of it.
    if not stage.is_dir():
        raise InstallerError(f"The vendor installer of {name} {version} did not create {stage}")
    settle_links(stage)
    if require:
        require_paths(stage, tuple(require))
    return arguments


def place_installer(
    engine: Engine, fetched: FetchedArtifact, work: Path, name: str, version: str, *, beside: Path | None = None,
    files: Mapping[str, str] | None = None,
) -> tuple[Path, Path]:
    """Return the verified installer where it may be used, with its data files checked, and the folder to use it from.

    Parameters
    ----------
    engine : Engine
        The engine whose scope says whether the run is elevated.
    fetched : FetchedArtifact
        The downloaded and verified installer.
    work : Path
        A scratch folder; the new folder ``installer`` in it gets the copies.
    name, version : str
        Package name and version, used in messages.
    beside : Path, optional
        The local installer that *fetched* is, or is a copy of. It is used where it is; an elevated run copies it and its files to *work*.
    files : mapping of str to str, optional
        The data files below the folder of *beside*, with the SHA-256 of each.

    Returns
    -------
    tuple of Path
        The installer, and the working folder for the process that uses it.

    Raises
    ------
    InstallerError
        If the file is not an ``.exe``, no pinned hash verified it, it changed since, or a data file is missing or has another hash.
    ChecksumMismatch
        If the file changed after it was verified.
    gupkg.selfmgmt.elevation.UntrustedLocationError
        In an elevated run, if the cache or the work folder is not admin-only.
    """
    # Vendor code runs only from bytes whose hash was checked against a pinned sha256 (or a matching registry fingerprint).
    # The skip rules of design 9.1 are for archives; no flag, setting or approval lets an installer run unverified.
    if not fetched.record.verified:
        raise InstallerError(
            f"{name} {version}: the installer {fetched.download.filename or fetched.download.path.name!r} has no verified sha256 "
            f"({fetched.record.decision}). A vendor installer runs only from a download that matches a pinned sha256; "
            "pin one in the version's pkg.toml (`gupkg pkg pin`). --skip-checksum does not apply to installers."
        )
    filename = fetched.download.filename or file_name_from_url(fetched.download.final_url) or fetched.download.path.name
    if not filename.lower().endswith(".exe"):
        raise InstallerError(f"{name} {version}: the artifact {filename!r} is not an .exe, which is all a vendor installer step runs")

    # Only the verified bytes run, from admin-only places in an elevated run. What runs in place has its hash compared below.
    in_place = beside is not None and engine.scope.mode is not Mode.SYSTEM
    if not in_place:
        reverify(fetched)
    folder = work / "installer"
    folder.mkdir()
    installer = folder / ntpath.basename(filename)
    require_trusted_tools(engine, installer, fetched.download.path)

    # A local installer runs where it is, beside its data files. An elevated run copies all of them first: whoever can write to the
    # drive could exchange a file after the check, which must not give anyone administrator rights. The copies go with the work folder.
    if in_place:
        installer = beside
    elif is_inside(fetched.download.path, work):
        os.replace(fetched.download.path, installer)
    else:
        shutil.copyfile(fetched.download.path, installer)
    if beside is not None:
        _verify_files(beside, files or {}, None if in_place else folder)
    if _sha256(installer) != (fetched.record.observed_sha256 or ""):
        raise InstallerError(f"{filename} changed between the verification and the start of the installer")
    return installer, folder


def installer_environment(engine: Engine, temp: Path) -> dict[str, str]:
    """Return the minimal environment, and the variables without which Windows cannot tell an installer where the usual folders are.

    Parameters
    ----------
    engine : Engine
        The engine whose system and scope set the environment.
    temp : Path
        The folder that ``TEMP`` names.

    Returns
    -------
    dict of str to str
        The variables of the child process.
    """
    folders = {name: value for name in _FOLDER_VARIABLES if (value := os.environ.get(name))}
    if engine.scope.mode is Mode.SYSTEM:
        # A standard user can influence the variables of the process, so they follow from the trusted Windows folder.
        root = trusted_system_root(engine.system)
        drive = root.drive if root is not None else ""
        folders = {
            "SystemDrive": drive, "ProgramData": f"{drive}\\ProgramData", "ALLUSERSPROFILE": f"{drive}\\ProgramData",
            "PUBLIC": f"{drive}\\Users\\Public", "ProgramFiles": f"{drive}\\Program Files", "ProgramFiles(x86)": f"{drive}\\Program Files (x86)",
        } if drive else {}
    return safe_process_environment({**folders, "TEMP": str(temp), "TMP": str(temp)}, system=engine.system, mode=engine.scope.mode)


def _verify_files(beside: Path, files: Mapping[str, str], copy_to: Path | None) -> None:
    """Compare each data file of a local installer with its pinned hash; with *copy_to*, copy it there first and compare the copy."""
    # Inno Setup names its data files after the installer. One that nobody listed is installed without a check.
    listed, start = {name.casefold() for name in files}, f"{beside.stem}-".casefold()
    extra = sorted(
        item.name for item in beside.parent.glob("*.bin") if item.name.casefold().startswith(start) and item.name.casefold() not in listed
    )
    if extra:
        emit(Warning(f"{', '.join(extra)} beside {beside.name} is not in [source.installer] files, so nothing checks it"))

    # Say which file it is about: each may take minutes.
    for name, expected in files.items():
        path = beside.parent / name
        if not path.is_file():
            raise InstallerError(f"the data file {path} is missing; connect the drive, or correct [source.installer] files")
        if copy_to is not None:
            emit(Step(f"copying {name} for the time of the installation", "info"))
            (copy_to / name).parent.mkdir(parents=True, exist_ok=True)
            path = Path(shutil.copyfile(path, copy_to / name))
        emit(Step(f"checking {name}", "info"))
        if (observed := _sha256(path)) != expected:
            raise InstallerError(f"the data file {path} has the SHA-256 {observed}, but pkg.toml says {expected}")


def _sha256(path: Path) -> str:
    """Return the SHA-256 of a file as lower-case hex."""
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def settle_links(stage: Path) -> None:
    """Replace each symbolic link to a file of the staged ``App`` by a copy of the file, and refuse every other link.

    A junction, a link to a folder, a dangling link and a link that leaves *stage* are refused: the installer could have
    pointed one anywhere.

    Parameters
    ----------
    stage : Path
        The folder that the installer filled.

    Raises
    ------
    InstallerError
        If there is a link that is not to a file below *stage*.
    """
    for folder, directories, files in os.walk(stage):
        for entry in (*directories, *files):
            path = Path(folder) / entry
            if not is_reparse_point(path):
                continue
            # A link resolves to its final target, so a chain that ends outside the stage is refused too.
            target = Path(os.path.realpath(path))
            if not (path.is_symlink() and is_inside(target, stage) and target.is_file() and not is_reparse_point(target)):
                raise InstallerError(
                    f"The vendor installer left a link at {path}; only a link to a file of the same App is accepted"
                )
            path.unlink()
            shutil.copy2(target, path)


# --- supporting helpers ---


def _require_inside(original: str, value: str, stage: Path) -> None:
    """Refuse an expanded argument whose value is a path that is not inside *stage*, or a name that is not plain.

    The argument is a pure switch (``/VERYSILENT``), an option with a value (``/DIR=<value>``, ``-dir:<value>``,
    ``-o<value>``) or a bare word. A value is accepted only when it is the stage itself or a path below it, or when it is
    a plain word: no separator, drive colon, ``~``, ``%`` or quote, no ``..`` and not a Windows device name (``con``,
    ``nul``, ``com1``...). A value that starts with a backslash, ``/``, ``~`` or ``%``, holds a ``:`` that is not in the
    stage path, or names a path anywhere else is refused.
    """
    # Control characters could smuggle extra arguments, so they are refused outright.
    if any(ord(char) < 32 for char in value):
        raise InstallerError(f"installer argument {original!r} holds a control character")
    # Find the part of the argument that carries a path: the option value, a glued value, or the word itself.
    option = _OPTION.match(value)
    if option is not None:
        target = option.group("value")
    else:
        # A bare word may still be a switch glued to a value (``-oC:\x``): look at what follows the flag characters.
        glued = _GLUED.match(value)
        target = glued.group("value") if glued else value
    # Normalize the value (strip, unquote) and apply the NSIS ``/D=`` quoting rule.
    target = target.strip()
    if option is not None and option.group("flag").lstrip("/-").casefold() == "d" and '"' in target:
        raise InstallerError(f"installer argument {original!r}: NSIS reads /D= unquoted and last, so a quoted value is refused")
    # Surrounding quotes do not change the path; an empty value names nothing.
    if len(target) >= 2 and target[0] == target[-1] == '"':
        target = target[1:-1]
    if not target:
        return
    # A value inside the stage is accepted unless it uses ``..``, special characters or a device name.
    here = str(stage)
    if target == here or target.startswith(here + "\\"):
        rest = target[len(here):]
        segments = re.split(r"[\\/]+", rest)
        if ".." in segments or any(char in rest for char in ':%"~'):
            raise InstallerError(f"installer argument {original!r} leaves the stage {stage}")
        if any(segment.split(".", 1)[0].rstrip(" ").casefold() in _DEVICES for segment in segments if segment):
            raise InstallerError(f"installer argument {original!r} names a Windows device inside the stage")
        return
    # Anything else must be a plain word: a pure switch, or a word with no path syntax and no device name.
    if option is None and _SWITCH.fullmatch(target):
        return
    stripped = target
    # Outside the stage, only a word without path syntax, a ``..`` segment or a device name is acceptable.
    if any(char in stripped for char in ':\\/~%"'):
        raise InstallerError(
            f"installer argument {original!r} names {target!r}; only a path inside the stage {stage} or a plain word is accepted"
        )
    if ".." in stripped:
        raise InstallerError(f"installer argument {original!r} has a '..' segment")
    if stripped.split(".", 1)[0].rstrip(" ").casefold() in _DEVICES:
        raise InstallerError(f"installer argument {original!r} names a Windows device ({target!r})")
