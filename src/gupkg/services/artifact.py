"""Download a source artifact under the checksum policy (design 9.1 and 9.2).

``fetch_artifact`` is what the built-in download script calls: it applies the rule *before*
a byte is requested, downloads through the shared client, compares the hash that was observed
with the one the version declares, and returns the file with the ``ChecksumRecord`` the receipt
stores. ``fetch_store_archive`` finds and verifies an archive in the stores. ``fetch_git`` does the same for a git source, whose commit is the anchor.

Usage and API
-------------
``fetch_artifact(client, url, expected_sha256=..., skip=...)`` returns a ``FetchedArtifact``
(``download`` and ``record``) or raises ``ChecksumMissing``, ``ChecksumMismatch`` or
``ChecksumInvalid`` (all ``ChecksumError``: exit code 3, a stable ``code``) or ``HttpError``.
``skip`` is the decision of ``--skip-checksum`` (``gupkg.model.checksum.parse_skip_flag``), never a
setting: this module takes no settings and consults no environment, so a ``[manager]`` value
cannot reach it. ``reverify(fetched)`` hashes the cached file again and must be called right
before the file is unpacked or copied.

Implementation Approach
-----------------------
A missing hash with no usable skip stops the run before the client is called, so the download
is never started. When the skip applies, the client is told to require ``https://`` for the
address and every redirect hop, and the final address is judged again on its parsed form. The
client computes the SHA-256 of the bytes it wrote to the cache; this module compares that digest
(and not a digest taken from anywhere else) with the expected one, and records it as
``observed_sha256``. The cache entry is renamed into place only after the client verified it;
``reverify`` closes the gap between that moment and the use of the file. The skip is shown as a
warning event, which the engine reports in the Verify phase, and an elevated run shows it too.
"""

from __future__ import annotations

import hashlib
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Mapping, Sequence

from ..model.checksum import (
    VERIFIED_FILES,
    ChecksumChanged,
    ChecksumMismatch,
    ChecksumRecord,
    check_before_download,
    git_gate,
    git_record,
    hashes_equal,
    normalize_sha256,
    verify_observed,
)
from ..report.events import Progress, Step, Warning, emit
from ..system.port import Mode, System
from .http import Download, DownloadMismatch, HttpClient, file_digest
from .unpack.gitsource import CommitMismatch, checkout_commit


@dataclass(frozen=True)
class FetchedArtifact:
    """A downloaded artifact and the checksum facts for its receipt.

    Attributes
    ----------
    download : Download
        The downloaded file.
    record : ChecksumRecord
        The checksum facts for the receipt.
    origin : Path, optional
        The file on a drive that it is, or was copied from.
    """

    download: Download
    record: ChecksumRecord
    origin: Path | None = None


def fetch_artifact(
    client: HttpClient,
    url: str,
    *,
    expected_sha256: str | None,
    skip: str | None = None,
    sha256_from: str | None = None,
    headers: Mapping[str, str] | None = None,
    label: str | None = None,
) -> FetchedArtifact:
    """Download *url* under the missing-checksum policy and return it with its receipt record.

    Parameters
    ----------
    client : HttpClient
        The shared client; its cache directory receives the file.
    url : str
        The address written in the version's ``pkg.toml``.
    expected_sha256 : str or None
        The version's ``sha256``; ``None`` when it has none.
    skip : str or None
        The decision of ``--skip-checksum`` for this call, or ``None``.
    sha256_from : str, optional
        The provenance of the expected hash, recorded in the receipt.
    headers, label : optional
        Passed to the client.

    Returns
    -------
    FetchedArtifact
        The downloaded file and the checksum record for the receipt.

    Raises
    ------
    ChecksumMissing
        No hash, and no allowed skip. Nothing was requested.
    ChecksumMismatch
        The bytes do not have the declared SHA-256. The file is deleted. No flag changes this.
    ChecksumInvalid
        The declared hash or the skip decision is malformed.
    HttpError
        The download itself failed, or a hop was not https during a skipped download.
    """
    # Apply the missing-checksum policy before any byte is requested.
    verification = check_before_download(url, expected_sha256, skip)
    name = label or url.rsplit("/", 1)[-1].split("?", 1)[0] or "the download"
    if verification.skipped:
        _warn_skipped(url, verification.decision, name)
    # Download under the declared hash; a hash mismatch is never skippable.
    try:
        download = client.download(
            url, expected_sha256=verification.expected, headers=headers, label=label, require_https=verification.skipped
        )
    except DownloadMismatch as error:
        raise ChecksumMismatch(
            f"{name} does not have the SHA-256 the version declares ({verification.expected}). "
            f"A mismatch is never skipped. {error}",
            url, expected=verification.expected, observed=error.observed,
        ) from error
    # Build the receipt record from the hash actually observed on the bytes.
    record = verify_observed(
        verification, download.sha256, url=url, final_url=download.final_url, size=download.size, sha256_from=sha256_from
    )
    if verification.expected is not None:
        emit(Step(f"SHA-256 of {name} verified", "detail"))
    return FetchedArtifact(download, record)


class ArchiveNotFound(OSError):
    """Report that no store has the archive of a packed version, naming where it was looked for."""

    error_code = "archive-not-found"


def fetch_store_archive(
    url: str, found: Sequence[tuple[Path, str | None]], *, expected_sha256: str, sha256_from: str | None, copy_to: Path | None = None,
) -> FetchedArtifact:
    """Return the first archive that has the expected hash, with its receipt record; no store is ever changed.

    When none has it, the first archive with the hash that its own store vouches for is taken: the same version, packed another time.

    Parameters
    ----------
    url : str
        The ``store:`` address written in the version's ``pkg.toml``, for the receipt.
    found : sequence of (Path, str or None)
        The files to try, in store order, each with the hash that its store's own definition of the version names.
    expected_sha256 : str
        The hash in the version's ``pkg.toml``.
    sha256_from : str or None
        The provenance of the hash, recorded in the receipt.
    copy_to : Path, optional
        Copy the archive to this file and verify and return the copy (an elevated run: a standard user could swap the original
        between the check and the use). Without it the archive is used where it is.

    Returns
    -------
    FetchedArtifact
        The archive (or its copy) and the checksum record.

    Raises
    ------
    ChecksumChanged
        If there are files and none has a hash that is vouched for.
    ArchiveNotFound
        If there is no file, or none can be read or copied.
    """
    # Each file is read once, which takes minutes: first those that can have the expected hash, then those of another pack.
    named = normalize_sha256(expected_sha256)
    tries = [(path, named) for path, own in found if own in (None, named)] + [(path, own) for path, own in found if own not in (None, named)]
    problems: list[str] = []
    observed = None
    for path, wanted in tries:
        try:
            digest, size = _read_archive(path, copy_to)
        except OSError as error:
            problems.append(f"{path} cannot be read: {error}")
            continue
        if digest != wanted:
            observed = digest
            problems.append(f"{path} changed or is damaged: its SHA-256 is {digest}, but pkg.toml names {wanted}")
            continue

        # Say what was passed over, and that the files may differ from the pack that the version's pkg.toml names.
        for problem in problems:
            emit(Warning(problem))
        emit(Step(f"found {path}", "ok"))
        if wanted != named:
            emit(Warning(f"{path} is another pack of this version than pkg.toml names; the definition beside it vouches for it"))
        verification = check_before_download(url, wanted, None)
        return FetchedArtifact(Download(copy_to or path, size, digest, url, path.name), verify_observed(
            verification, digest, url=url, final_url=path.as_uri(), size=size, sha256_from=sha256_from), path)

    # Nothing usable: a wrong file is another failure than a missing one, because it may be a damaged disk.
    if observed is not None:
        raise ChecksumChanged("; ".join(problems) + ". Nothing was installed.", url, expected=named, observed=observed)
    raise ArchiveNotFound("; ".join(problems) or "its archive is in no connected store")


def reverify(fetched: FetchedArtifact) -> None:
    """Hash the cached file again and require it to be the file that was verified.

    Call it immediately before the artifact is unpacked or copied: it closes the gap between
    the download's verification and the use of the file.

    Parameters
    ----------
    fetched : FetchedArtifact
        The artifact returned by ``fetch_artifact``.

    Raises
    ------
    ChecksumMismatch
        If the file changed, or vanished, after it was verified.
    """
    # Hash the cached file again; a vanished file counts as a failed verification.
    observed = fetched.record.observed_sha256 or ""
    try:
        digest, size = file_digest(fetched.download.path)
    except OSError as error:
        raise ChecksumMismatch(f"The verified file {fetched.download.path} cannot be read again: {error}",
                               fetched.record.url) from error
    # Require the same digest and size that were verified at download time.
    if not hashes_equal(digest, observed) or size != fetched.download.size:
        raise ChecksumMismatch(
            f"{fetched.download.path.name} changed after it was verified (SHA-256 {digest}, verified {observed}).",
            fetched.record.url, expected=observed, observed=digest,
        )


def fetch_git(
    system: System, mode: Mode, url: str, ref: str | None, commit: str | None, destination: Path, work: Path, *, skip: str | None = None
) -> ChecksumRecord:
    """Check out a git source under the policy and return its receipt record.

    The rule runs before ``git`` is started: a pinned *commit* is the anchor, a source with only
    a *ref* is refused unless *skip* applies (https only). The commit that was checked out is
    recorded, and must equal a pinned one.

    Parameters
    ----------
    system : System
        The system port used to run ``git``.
    mode : Mode
        The install mode the checkout runs under.
    url : str
        The repository address.
    ref : str or None
        The branch or tag to check out, when no commit is pinned.
    commit : str or None
        The pinned commit that anchors the source, or ``None``.
    destination : Path
        Where the working tree is created.
    work : Path
        Scratch directory for the checkout.
    skip : str or None
        The decision of ``--skip-checksum`` for this call, or ``None``.

    Returns
    -------
    ChecksumRecord
        The receipt record naming the commit that was checked out.

    Raises
    ------
    ChecksumMissing
        Nothing is pinned and no skip applies. Nothing was fetched.
    ChecksumMismatch
        The repository served another commit than the pinned one.
    UnpackError
        ``git`` failed.
    """
    verification = git_gate(url, commit, skip)
    if verification.skipped:
        _warn_skipped(url, verification.decision, url)
    try:
        resolved = checkout_commit(system, mode, url, ref, verification.expected, destination, work)
    except CommitMismatch as error:
        raise ChecksumMismatch(str(error), url, expected=error.expected, observed=error.observed) from error
    return git_record(verification, resolved, url=url)


# --- supporting helpers ---


def _read_archive(path: Path, copy_to: Path | None) -> tuple[str, int]:
    """Hash the archive *path* with a progress bar, writing it to *copy_to* on the way when given; return the digest and the size."""
    # A copy that cannot fit is refused before hours of copying.
    total = path.stat().st_size
    if copy_to is not None:
        free = shutil.disk_usage(copy_to.parent).free
        if total > free:
            raise OSError(f"it is copied to {copy_to.parent} first, which has {free / 1024**3:.1f} GiB free of the {total / 1024**3:.1f} GiB needed")

    # Read once for both the hash and the copy; report at most five times a second and once at the end.
    digest, done, last = hashlib.sha256(), 0, time.monotonic()
    with open(path, "rb") as source, open(copy_to or "nul", "wb") as target:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
            target.write(block)
            done += len(block)
            if done >= total or time.monotonic() - last >= 0.2:
                last = time.monotonic()
                emit(Progress(path.name, done, total))
    return digest.hexdigest(), done


def _warn_skipped(url: str, decision: str, what: str) -> None:
    """Show that this download proceeds without verification, or that its files are compared once they are unpacked."""
    if decision == VERIFIED_FILES:
        emit(Step(f"{what} is checked by its files after unpacking", "info"))
        return
    emit(Warning(f"{what} has no checksum and is not verified: continuing because the call allowed it ({decision})."))
