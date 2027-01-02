"""Unpack an Inno Setup installer into a staging folder without running it (``[source.installer] extract = true``).

Nothing of the vendor runs, so nothing outside the staging folder changes: no shortcut, no registry key, no uninstaller, and none of
the DirectX and Visual C++ setups that an installer starts at its end.

Usage and API
-------------
``extract_installer(engine, fetched, stage, work, require, name, version)`` unpacks the verified installer; it returns when the staged
``App`` passed the checks, and raises ``InstallerError`` otherwise. ``unpack_inno(engine, installer, stage, work, what, limit)`` is the part
of it that unpacks a file which was checked elsewhere.

Implementation Approach
-----------------------
The bundled ``innoextract`` reads the installer and the data files beside it, which are placed and verified as for an installer that
runs (``placed_installer``). It writes a folder for each place that an installer knows: ``app`` is the program. The installers of
GOG.com carry the game as parts that a script puts together; ``innoextract`` does that too and writes the result beside ``app``.
So both are taken, and what belongs elsewhere on the computer (``_ELSEWHERE``) is left out. ``require`` proves that the result is complete.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path

from ..extractors import find_innoextract
from ..report.events import Step, emit, subprocess_lines
from ..services.artifact import FetchedArtifact
from ..services.unpack.transform import require_paths
from ..system.port import program_environment
from .context import Engine, require_trusted_tools
from .holding import InPlace
from .installer import InstallerError, placed_installer, settle_links

# What an installer writes for all users, and the setups of runtimes (DirectX, Visual C++) that a GOG installer starts.
_ELSEWHERE = frozenset({"commonappdata", "__redist"})


def extract_installer(
    engine: Engine,
    fetched: FetchedArtifact,
    stage: Path,
    work: Path,
    require: Sequence[str],
    name: str,
    version: str,
    *,
    beside: InPlace | None = None,
    files: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> None:
    """Unpack the verified Inno Setup installer *fetched* into *stage* and validate the result.

    Parameters
    ----------
    engine : Engine
        The engine whose system runs the unpacker.
    fetched : FetchedArtifact
        The downloaded and verified installer.
    stage : Path
        The staging ``App`` folder, which does not exist yet or is empty.
    work : Path
        A scratch folder on the same drive as *stage*.
    require : sequence of str
        Paths that must exist in *stage* afterwards.
    name, version : str
        Package name and version, used in messages.
    beside : InPlace, optional
        The local installer that *fetched* is, or is a copy of, with its data files; see ``placed_installer``.
    files : mapping of str to str, optional
        The data files below the folder of *beside*, with the SHA-256 of each.
    timeout : float, optional
        Seconds that it may take; ``engine.installer_timeout`` when omitted.

    Raises
    ------
    InstallerError
        If the installer or a data file is not the pinned one, it is not an Inno Setup installer that can be unpacked, it takes too long,
        or it leaves a link that is not to a file of the same ``App``.
    UnpackError
        If a ``require`` path is missing.
    gupkg.selfmgmt.elevation.UntrustedLocationError
        In an elevated run, if the unpacker or the work folder is not admin-only.
    """
    with placed_installer(fetched, work, name, version, beside=beside, files=files) as (installer, folder):
        emit(Step(f"unpacking {installer.name} without running it", "info"))
        unpack_inno(engine, installer, stage, work, f"The installer of {name} {version}", engine.installer_timeout if timeout is None else timeout, folder=folder)
    if require:
        require_paths(stage, tuple(require))


def unpack_inno(engine: Engine, installer: Path, stage: Path, work: Path, what: str, limit: float, *, folder: Path | None = None) -> None:
    """Unpack an installer that was checked, with its data files beside it, and put its program into *stage*.

    Parameters
    ----------
    engine : Engine
        The engine whose system runs the unpacker.
    installer : Path
        The installer.
    stage : Path
        The folder for the program, which is created when it is not there.
    work : Path
        A scratch folder on the same drive as *stage*.
    what : str
        What the installer is, for messages.
    limit : float
        Seconds that it may take.
    folder : Path, optional
        The working folder of the unpacker; that of the installer when omitted.

    Raises
    ------
    InstallerError
        If it is not an Inno Setup installer that can be unpacked, it takes too long, or it leaves a link that is not to a file of the same
        ``App``.
    """
    tool = find_innoextract()
    require_trusted_tools(engine, tool)

    # Unpack aside: the folders in the result are places on a computer, not yet the program.
    unpacked, temp = work / "unpacked", work / "temp"
    unpacked.mkdir()
    temp.mkdir()
    command = [str(tool), "--silent", "--gog", "--exclude-temp", "--output-dir", str(unpacked), str(installer)]
    try:
        result = engine.system.run(command, cwd=folder or installer.parent, env=program_environment(engine.system, engine.scope.mode, temp),
                                   on_line=subprocess_lines(command), timeout=limit)
    except TimeoutError as error:
        raise InstallerError(f"{what} was not unpacked within {limit:g} seconds") from error
    if result.returncode != 0:
        raise InstallerError(
            f"{what} cannot be unpacked (status {result.returncode}). Only Inno Setup installers can; "
            "for another one, or a newer Inno Setup, use `run` in [source.installer]"
        )

    # Links are judged before anything is moved, so that no move goes through one.
    settle_links(unpacked)
    _take_program(unpacked, stage)


# --- supporting helpers ---


def _take_program(unpacked: Path, stage: Path) -> None:
    """Move the program from *unpacked* to *stage*, and say which setups of runtimes are left out."""
    stage.mkdir(exist_ok=True)
    app = unpacked / "app"
    for entry in sorted(unpacked.iterdir()):
        if entry.name.casefold() not in _ELSEWHERE and entry != app:
            os.replace(entry, stage / entry.name)
    if app.is_dir():
        _merge(app, stage)

    # A program that needs one of them does not start without it, so the user has to know the names.
    setups = sorted(path.relative_to(unpacked).as_posix() for path in unpacked.glob("__redist/**/*.exe"))
    if setups:
        emit(Step(f"left out, install them yourself if the program asks for them: {', '.join(setups)}", "info"))


def _merge(source: Path, target: Path) -> None:
    """Move everything in *source* into *target*; a file that is there already stays."""
    for entry in sorted(source.iterdir()):
        there = target / entry.name
        if entry.is_dir() and there.is_dir():
            _merge(entry, there)
        elif not there.exists():
            os.replace(entry, there)
