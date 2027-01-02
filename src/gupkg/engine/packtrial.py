"""Try the compression levels of ``gupkg pkg pack`` on a sample of a program, and suggest one.

Packing a large game can take a night and save almost nothing, which shows only when it is done. A sample shows it in a minute or two.

Usage and API
-------------
``run_trials(engine, package_path, state, kept, seconds)`` compresses a sample with every level and returns a ``Trial`` for each.
``suggest(trials, unpacked)`` chooses the level to use and says why. The files of the program are only read.

Implementation Approach
-----------------------
The sample is made of pieces that lie evenly spread over all the files, so that large files count as much as they weigh. Every level
gets the same sample, and it is small enough that the slowest level normally finishes it in time: the size of an archive that was cut
off says little, because 7-Zip holds data back and reports its progress in whole percent. A level that does not finish has a speed only.
"""

from __future__ import annotations

import random
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from ..catalog.local import DATA_DIR_NAME
from ..model.state import PackageFiles, VersionState
from ..report.events import Step, emit
from ..services.unpack.sevenzip import PACK_LEVELS, SevenZip, SevenZipError
from ..services.workfolder import remove_work
from .context import Engine, require_trusted_tools, require_work_folder
from .filelog import skipped_paths
from .packed import PackError, dictionary_size, list_app
from .portable import scratch_name

# The longest time for each level unless the user names one.
TRIAL_SECONDS = 60
# The sample for each second allowed: about half of what the slowest level compresses in a second on a common machine.
_SAMPLE_PER_SECOND = 1600 * 1024
# The length of one piece of the sample.
_PIECE = 1024 * 1024
# A slower level must save at least this part of the program more than a faster one to be worth its time.
_WORTH = 0.02


@dataclass(frozen=True)
class Trial:
    """What one level did with the sample.

    Attributes
    ----------
    level : str
        The name of the level.
    speed : float
        The bytes compressed in a second; 0 when 7-Zip had not reported any progress when the time was up.
    ratio : float or None
        The size of the archive as a part of the sample; ``None`` when the time was up first.
    """

    level: str
    speed: float
    ratio: float | None


class _TimeIsUp(Exception):
    """End a trial whose time is over."""


def run_trials(engine: Engine, package_path: Path, state: VersionState, kept: PackageFiles, seconds: int) -> tuple[int, int, list[Trial]]:
    """Compress the same sample of a version's ``App`` with every level.

    Parameters
    ----------
    engine : Engine
        The machine and its 7-Zip.
    package_path : Path
        The package root; its work folder holds the sample meanwhile.
    state : VersionState
        The version, which has an ``App``.
    kept : PackageFiles
        The files of the package; persisted data is not sampled, because it is not packed.
    seconds : int
        The longest time for each level.

    Returns
    -------
    tuple
        The bytes of ``App``, the bytes of the sample, and a ``Trial`` for each level.

    Raises
    ------
    PackError
        If ``App`` cannot be read or could not be packed, has no data, or 7-Zip fails.
    """
    app = state.path / "App"
    require_trusted_tools(engine, engine.seven_zip_path())
    files = {name: size for name, (size, _) in list_app(app, skipped_paths(state.manifest, kept)).items()}
    unpacked = sum(files.values())
    if not unpacked:
        raise PackError(f"{app} has only empty files, so there is nothing to compress")

    work = require_work_folder(engine, package_path / DATA_DIR_NAME / "work") / scratch_name("trial")
    try:
        # The sample is a folder of its own, because 7-Zip packs what is in a folder.
        folder = work / "sample"
        folder.mkdir(parents=True)
        sampled = _write_sample(app, files, folder / "sample.bin", seconds * _SAMPLE_PER_SECOND)
        tool = SevenZip(engine.system, engine.seven_zip_path())
        memory = engine.system.physical_memory()
        trials = []
        for name, level in PACK_LEVELS.items():
            emit(Step(f"trying level {name} (at most {seconds} s)"))
            dictionary = dictionary_size(unpacked, memory, level.dictionary_mb)
            trials.append(_try_level(tool, folder, work / f"{name}.7z", name, dictionary, sampled, seconds))
        return unpacked, sampled, trials
    except SevenZipError as error:
        raise PackError(f"the levels could not be tried: {error}") from error
    finally:
        remove_work(work)


def suggest(trials: Sequence[Trial], unpacked: int) -> tuple[str | None, str]:
    """Return the fastest level whose archive is nearly as small as the smallest one, and the reason in words.

    Parameters
    ----------
    trials : sequence of Trial
        What the levels did, from the fastest level to the slowest.
    unpacked : int
        The bytes of the program.

    Returns
    -------
    tuple
        The name of the level (``None`` when no level finished) and the reason.

    Examples
    --------
    Data that is compressed already is only stored; otherwise a slower level must be worth its time:

    >>> suggest([Trial("store", 500e6, 1.0), Trial("max", 2e6, 0.99)], 10**9)
    ('store', 'compressing saves less than 2%')
    >>> suggest([Trial("store", 500e6, 1.0), Trial("normal", 20e6, 0.46), Trial("max", 2e6, 0.45)], 10**9)
    ('normal', 'no slower level saves 2% more')
    """
    finished = [item for item in trials if item.ratio is not None]
    if not finished:
        return None, "no level finished in time; allow more with --seconds"
    smallest = min(item.ratio for item in finished)
    best = next(item for item in finished if item.ratio - smallest < _WORTH)
    if best.level == "store":
        return best.level, f"compressing saves less than {_WORTH:.0%}"
    if best is finished[-1]:
        return best.level, f"it saves at least {_WORTH:.0%} more than every faster level"
    return best.level, f"no slower level saves {_WORTH:.0%} more"


# --- supporting helpers ---


def _write_sample(app: Path, files: dict[str, int], target: Path, wanted: int) -> int:
    """Write pieces from evenly spread places of all files, laid end to end, into *target* and return its size."""
    # Cut the whole into as many parts as there are pieces and take one piece from a place in each. The fixed seed makes a
    # second test comparable with the first.
    total = sum(files.values())
    count = max(wanted // _PIECE, 1)
    chooser = random.Random(0)
    if total <= count * _PIECE:
        starts, length = [0], total
    else:
        part = total // count
        starts, length = [index * part + chooser.randrange(part - _PIECE + 1) for index in range(count)], _PIECE

    # Walk the files and the pieces together; a piece may run over the ends of small files.
    ordered = iter(sorted(files.items()))
    name, size = next(ordered)
    begin = 0
    with open(target, "wb") as sample:
        for start in starts:
            position, end = start, start + length
            while position < end:
                while begin + size <= position:
                    begin += size
                    name, size = next(ordered)
                with open(app / name, "rb") as source:
                    source.seek(position - begin)
                    left = min(end, begin + size) - position
                    position += left
                    while left:
                        data = source.read(min(left, _PIECE))
                        if not data:
                            raise PackError(f"{app / name} changed while it was read; close the program and try again")
                        sample.write(data)
                        left -= len(data)
    return target.stat().st_size


def _try_level(tool: SevenZip, folder: Path, archive: Path, name: str, dictionary: int, sampled: int, seconds: int) -> Trial:
    """Compress the sample with one level, and stop when the time is up."""
    started, percent = time.monotonic(), 0

    def _watch(now: int) -> None:
        """Remember how far 7-Zip is and stop it at the end of the time."""
        nonlocal percent
        percent = now
        if time.monotonic() - started > seconds:
            raise _TimeIsUp

    try:
        tool.pack(folder, archive, dictionary, _watch, level=PACK_LEVELS[name])
    except _TimeIsUp:
        return Trial(name, sampled * percent / 100 / seconds, None)
    elapsed = max(time.monotonic() - started, 0.001)
    ratio = archive.stat().st_size / sampled
    archive.unlink()
    return Trial(name, sampled / elapsed, ratio)
