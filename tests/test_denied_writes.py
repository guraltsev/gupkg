"""A folder that the user may not write: gupkg says so at once, on the Python that it ships with.

Usage and API
-------------
The test runs in the ``process`` tier: it needs the interpreter that gupkg ships and a real access rule.

Implementation Approach
-----------------------
``tempfile`` of Python before 3.13 retries a refused name practically for ever on Windows. The development Python does not, so
only a child process of the bundled interpreter can show it.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "src"

# A refusal takes milliseconds; the retries of ``tempfile`` take hours.
TIMEOUT_SECONDS = 20


@pytest.mark.process
def test_a_denied_atomic_write_fails_at_once_on_the_bundled_python(tmp_path: Path) -> None:
    """`verify` of a system package by a standard user ended in an endless loop in 1.1.21."""
    # Arrange: a folder in which this user may create nothing.
    folder, user = tmp_path / "denied", f"{os.environ['USERDOMAIN']}\\{os.environ['USERNAME']}"
    folder.mkdir()
    subprocess.run(["icacls", str(folder), "/deny", f"{user}:(OI)(CI)(WD,AD)"], check=True, capture_output=True)
    code = "import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path; from gupkg.core import write_bytes_atomic; write_bytes_atomic(Path(sys.argv[2]), b'x')"

    # Act: write there with the Python that gupkg ships, and lift the rule in any case.
    try:
        done = subprocess.run(
            [str(SOURCE / "gupkg" / "python" / "python.exe"), "-I", "-B", "-c", code, str(SOURCE), str(folder / "file.txt")],
            capture_output=True, text=True, timeout=TIMEOUT_SECONDS,
        )
    finally:
        subprocess.run(["icacls", str(folder), "/remove:d", user], check=True, capture_output=True)

    # Assert: a plain refusal, and nothing left behind.
    assert done.returncode == 1 and "PermissionError" in done.stderr
    assert list(folder.iterdir()) == []
