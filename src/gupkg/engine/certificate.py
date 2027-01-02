"""Keep the certificate of a packed version in a source: that its archive was packed correctly, and the checksum of that archive.

The two are different facts. That the packing was *correct* was proven once, by reading the whole archive back and comparing it with the list of
the files. The *checksum* says later, on any machine, that the archive is still the one this was proven for.

Usage and API
-------------
``certify(folder, now)`` writes ``App.certificate`` beside an archive that was just proven. ``read_certificate(folder)`` returns it, or why there is
none that holds. ``is_intact(folder, certificate)`` reads the archive and compares its checksum. ``revoke(folder)`` removes a certificate that turned
out to be wrong.

Implementation Approach
-----------------------
The certificate is a small TOML file in the version folder of the source, so it goes wherever the copy goes and outlives the package in the root. It
names the size and SHA-256 of the archive and the SHA-256 of ``App.files``. Size and list are compared whenever it is read, which is quick.
"""

from __future__ import annotations

import hashlib
import tomllib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .._version import __version__
from ..model.version import ARCHIVE_NAME, CERTIFICATE_NAME
from ..payload import archive_of, certificate_of
from ..report.events import Step, emit
from ..services.safepath import is_reparse_point
from ..tomlio import read_toml, write_toml
from .filelog import LOG_NAME
from .fingerprint import WorkProgress

_SCHEMA = 1
_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class Certificate:
    """What was proven about an archive, and when.

    Attributes
    ----------
    time : datetime
        When the archive was read back completely and held the files of the list.
    sha256 : str
        The checksum of the archive.
    """

    time: datetime
    sha256: str


def certify(folder: Path, now: datetime, sha256: str | None = None) -> None:
    """Write the certificate of an archive that was just read back completely and agreed with ``App.files``.

    Parameters
    ----------
    folder : Path
        The version folder with ``App.7z`` and ``App.files``.
    now : datetime
        The time of the proof.
    sha256 : str, optional
        The checksum of the archive, when it was written just now and is known from that. Without it the archive is read once more.

    Raises
    ------
    OSError
        If the archive cannot be read or the certificate cannot be written.
    """
    if sha256 is None:
        emit(Step(f"recording the checksum of {ARCHIVE_NAME}"))
    archive = archive_of(folder)
    write_toml(certificate_of(folder), {
        "schema": _SCHEMA, "certified": now.isoformat(), "gupkg": __version__,
        "archive": {"name": ARCHIVE_NAME, "size": archive.stat().st_size, "sha256": sha256 or _checksum(archive)},
        "files": {"name": LOG_NAME, "sha256": _list_checksum(folder)},
    })


def read_certificate(folder: Path) -> Certificate | str:
    """Return the certificate of an archive, or why there is none that holds; the archive is not read.

    Parameters
    ----------
    folder : Path
        The version folder.

    Returns
    -------
    Certificate or str
        The certificate, when the size of the archive and the list of the files are those that it names.
    """
    path = certificate_of(folder)
    if is_reparse_point(path):
        return f"{CERTIFICATE_NAME} is a link and is not followed"
    if not path.is_file():
        return "it has no certificate that it was packed correctly"
    try:
        data = read_toml(path)
        if data["schema"] != _SCHEMA:
            return "its certificate was written by a newer gupkg"
        if data["archive"]["size"] != archive_of(folder).stat().st_size:
            return "its archive has another size than its certificate says"
        if data["files"]["sha256"] != _list_checksum(folder):
            return "its list of files is not the one its certificate is for"
        return Certificate(datetime.fromisoformat(data["certified"]), str(data["archive"]["sha256"]))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, KeyError, TypeError, ValueError):
        return "its certificate cannot be read"


def is_intact(folder: Path, certificate: Certificate) -> bool:
    """Read the archive and return whether its checksum is the one of its certificate.

    Parameters
    ----------
    folder : Path
        The version folder.
    certificate : Certificate
        What ``read_certificate`` returned.

    Returns
    -------
    bool
        Whether the archive is still the one that was proven.

    Raises
    ------
    OSError
        If the archive cannot be read.
    """
    emit(Step(f"comparing the checksum of {ARCHIVE_NAME} with its certificate"))
    return _checksum(archive_of(folder)) == certificate.sha256


def revoke(folder: Path) -> None:
    """Remove the certificate of an archive that is damaged; the archive stays.

    Parameters
    ----------
    folder : Path
        The version folder.

    Raises
    ------
    OSError
        If it cannot be removed.
    """
    certificate_of(folder).unlink(missing_ok=True)


# --- supporting helpers ---


def _checksum(path: Path) -> str:
    """Return the SHA-256 of a large file, showing how far the reading is."""
    progress, digest = WorkProgress("reading the archive", path.stat().st_size), hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(block)
            progress.add(len(block))
    progress.finish()
    return digest.hexdigest()


def _list_checksum(folder: Path) -> str:
    """Return the SHA-256 of the list of the files."""
    return hashlib.sha256((folder / LOG_NAME).read_bytes()).hexdigest()
