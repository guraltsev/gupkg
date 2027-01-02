"""Cover which errors lie with the folder that gupkg writes to, and not with the file that it reads (issue 044).

Behaviour covered: a full disk is recognised by its numbers and by the text of 7-Zip and git, and a refused access only when it concerns
the folder that is written to. Real: the messages of Windows. Mocked: the errors.
Out of scope: what an installation does then (``test_engine_places.py``).
"""

from __future__ import annotations

import ctypes
from pathlib import Path

import pytest

from gupkg.services.target import target_problem
from gupkg.services.unpack import UnpackError
from gupkg.services.unpack.sevenzip import SevenZipError

pytestmark = pytest.mark.unit


def caused_by(cause: Exception) -> UnpackError:
    """Return an error that hides the one behind it."""
    error = UnpackError("the archive could not be unpacked")
    error.__cause__ = cause
    return error


def printed(text: str) -> SevenZipError:
    """Return the error of a 7-Zip that printed *text*."""
    error = SevenZipError("7-Zip could not extract App.7z (exit status 2): Errors: 1")
    error.output = text
    return error


@pytest.mark.parametrize(
    ("make", "said"),
    [
        pytest.param(lambda work: OSError(28, "No space left on device"), "GiB free", id="enospc"),
        pytest.param(lambda work: OSError(0, "full", None, 112), "GiB free", id="winerror-112"),
        pytest.param(lambda work: OSError(0, "full", None, 39), "GiB free", id="winerror-39"),
        pytest.param(lambda work: caused_by(OSError(28, "No space left on device")), "GiB free", id="behind-another-error"),
        pytest.param(lambda work: printed(f"ERROR: {ctypes.FormatError(112)} : a\nErrors: 1"), "GiB free", id="text-of-7-zip"),
        pytest.param(lambda work: UnpackError("git fetch failed: No space left on device"), "GiB free", id="text-of-git"),
        pytest.param(lambda work: PermissionError(13, "denied", str(work / "a")), "cannot write to", id="denied-in-the-work-folder"),
        pytest.param(lambda work: PermissionError(13, "denied", str(work.parent / "src" / "a")), None, id="denied-in-a-source"),
        pytest.param(lambda work: printed(f"ERROR: Cannot open output file : {ctypes.FormatError(5)} : a"), "cannot write to", id="output-of-7-zip"),
        pytest.param(lambda work: printed(f"ERROR: Cannot open input file : {ctypes.FormatError(5)} : a"), None, id="input-of-7-zip"),
        pytest.param(lambda work: FileNotFoundError(2, "gone", str(work / "a")), None, id="missing-file"),
        pytest.param(lambda work: printed("ERROR: CRC Failed : a"), None, id="damaged-archive"),
    ],
)
def test_only_an_error_of_the_folder_that_is_written_to_is_one_of_the_target(tmp_path: Path, make, said: str | None) -> None:
    """Every other error is a reason to try the next copy."""
    work = tmp_path / "work"

    problem = target_problem(make(work), work)

    assert (problem is None) if said is None else (said in str(problem))
