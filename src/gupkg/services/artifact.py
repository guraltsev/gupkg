"""Download a source artifact under the checksum policy (design 9.1 and 9.2).

``fetch_artifact`` is what the built-in download script calls: it applies the rule *before*
a byte is requested, downloads through the shared client, compares the hash that was observed
with the one the version declares, and returns the file with the ``ChecksumRecord`` the receipt
stores. ``fetch_store_archive`` finds and verifies an archive in the stores, and ``take_file`` one file in a ``src``. ``fetch_git`` does the same for a git source, whose commit is the anchor.

Usage and API
-------------
``fetch_artifact(client, url, expected_sha256=..., skip=...)`` returns a ``FetchedArtifact``
(``download`` and ``record``) or raises ``ChecksumMissing``, ``ChecksumMismatch`` or
``ChecksumInvalid`` (all ``ChecksumError``: exit code 3, a stable ``code``) or ``HttpError``.
``skip`` is the decision of ``--skip-checksum`` (``gupkg.model.checksum.parse_skip_flag``), never a
setting: this module takes no settings and consults no environment, so a ``[manager]`` value
cannot reach it. ``unchanged(*paths)`` keeps the file as it was verified until it is not needed any more; ``reverify(fetched)``
hashes it again, for a caller that does not hold it.

Implementation Approach
-----------------------
A missing hash with no usable skip stops the run before the client is called, so the download
is never started. When the skip applies, the client is told to require ``https://`` for the
address and every redirect hop, and the final address is judged again on its parsed form. The
client computes the SHA-256 of the bytes it wrote to the cache; this module compares that digest
(and not a digest taken from anywhere else) with the expected one, and records it as
``observed_sha256``. The cache entry is renamed into place only after the client verified it.
Nobody reads it a second time: a file may be as large as a game, and the folder of an elevated run
is one that only administrators can change. The skip is shown as a
warning event, which the engine reports in the Verify phase, and an elevated run shows it too.
"""

from __future__ import annotations

import _winapi
import hashlib
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, nullcontext

from ..model.checksum import (
    VERIFIED_FILES,
    ChecksumChanged,
    ChecksumMismatch,
    ChecksumRecord,
    Verification,
    allowed_by,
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
from .target import no_room, writes_to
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
    """

    download: Download
    record: ChecksumRecord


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
    url: str, found: Sequence[tuple[Path, str | None]], *, expected_sha256: str, sha256_from: str | None,
    hold: Callable[[Path], tuple[Path, Path | None]],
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
    hold : callable
        Keeps a file from being changed until the caller does not need it any more. It gets each file before that is read, and returns
        the path to read it from and, when it cannot be used where it is, the file to copy it to.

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
            real, copy_to = hold(path)
            digest, size = hash_file(real, copy_to)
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
        return FetchedArtifact(Download(copy_to or real, size, digest, url, path.name), verify_observed(
            verification, digest, url=url, final_url=path.as_uri(), size=size, sha256_from=sha256_from))

    # Nothing usable: a wrong file is another failure than a missing one, because it may be a damaged disk.
    if observed is not None:
        raise ChecksumChanged("; ".join(problems) + ". Nothing was installed.", url, expected=named, observed=observed)
    raise ArchiveNotFound("; ".join(problems) or "its archive is in no connected source")


def take_file(
    path: Path, *, name: str, sha256: str, url: str | None, verification: Verification, sha256_from: str | None, copy_to: Path | None = None,
    read_from: Path | None = None,
) -> FetchedArtifact:
    """Return a file of a vendor that somebody saved, after comparing all of it with its checksum; it is read once and not changed.

    Parameters
    ----------
    path : Path
        The file.
    name : str
        The name that its vendor gave it.
    sha256 : str
        What it must have: the checksum of the recipe, or of the note that was made when it was saved.
    url : str, optional
        The address in the recipe, for the receipt; the path of the file when the recipe has none.
    verification : Verification
        What ``check_before_download`` says about the recipe. Without a checksum there the file stays unverified.
    sha256_from : str, optional
        The provenance of the recipe's checksum, recorded in the receipt.
    copy_to : Path, optional
        Copy the file there on the way, and take the copy.
    read_from : Path, optional
        Another name of the same file, which is read and used instead; messages and the receipt say *path*.

    Returns
    -------
    FetchedArtifact
        The file (or its copy) and the checksum record.

    Raises
    ------
    ChecksumMismatch
        If it is another file.
    OSError
        If it cannot be read or copied.
    """
    used = read_from or path
    digest, size = hash_file(used, copy_to)
    if digest != sha256:
        if copy_to is not None:
            copy_to.unlink()
        raise ChecksumMismatch(
            f"{path} is not the file that is meant: its SHA-256 is {digest}, expected {sha256}", url or path.as_uri(), expected=sha256, observed=digest,
        )
    emit(Step(f"found {path}", "ok"))
    record = ChecksumRecord(
        verification.decision, url=url or path.as_uri(), final_url=path.as_uri(), observed_sha256=digest, size=size,
        sha256_from=sha256_from if verification.expected is not None else None,
    )
    return FetchedArtifact(Download(copy_to or used, size, digest, path.as_uri(), name), record)


def hash_file(path: Path, copy_to: Path | None = None, *, task: str | None = None) -> tuple[str, int]:
    """Hash a file of any size with a progress bar, and write a copy of it on the way, so that it is read only once.

    Parameters
    ----------
    path : Path
        The file.
    copy_to : Path, optional
        The copy.
    task : str, optional
        What the progress bar says; the name of the file by default.

    Returns
    -------
    tuple of str and int
        The SHA-256 and the size.

    Raises
    ------
    TargetError
        If the copy does not fit on its disk or cannot be written.
    OSError
        If the file cannot be read.
    """
    # A copy that cannot fit is refused before hours of copying.
    total = path.stat().st_size
    if copy_to is not None:
        free = shutil.disk_usage(copy_to.parent).free
        if total > free:
            raise no_room(copy_to.parent, f"a copy of {path}", total)

    # Read once for both the hash and the copy; report at most five times a second and once at the end.
    digest, done, last = hashlib.sha256(), 0, time.monotonic()
    with writes_to(copy_to.parent) if copy_to is not None else nullcontext(), open(path, "rb") as source, open(copy_to or "nul", "wb") as target:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
            target.write(block)
            done += len(block)
            if done >= total or time.monotonic() - last >= 0.2:
                last = time.monotonic()
                emit(Progress(task or path.name, done, total))
    return digest.hexdigest(), done


@contextmanager
def unchanged(*paths: Path) -> Iterator[tuple[int, ...]]:
    """Keep everybody from writing to files while the block runs, so that what was hashed is what is used, without reading it twice.

    Parameters
    ----------
    *paths : Path
        The files. Others can go on reading them.

    Yields
    ------
    tuple of int
        The handles of the files, while Windows refuses to change, rename or delete these.

    Raises
    ------
    OSError
        If a file is not there, or a program has it open for writing, for example because it is still being copied.
    """
    share_read, handles = 1, []
    try:
        for path in paths:
            try:
                handles.append(_winapi.CreateFile(str(path), _winapi.GENERIC_READ, share_read, 0, _winapi.OPEN_EXISTING, 0, 0))
            except OSError as error:
                # The error of Windows does not say which file it is about.
                raise OSError(error.errno, error.strerror, str(path), error.winerror) from error
        yield tuple(handles)
    finally:
        for handle in handles:
            _winapi.CloseHandle(handle)


def fetch_held(held: ExitStack, fetch: Callable[[], FetchedArtifact]) -> FetchedArtifact:
    """Download a file and keep everybody from changing it; fetch again when another run took it out of the download cache in between.

    Parameters
    ----------
    held : ExitStack
        Gets what releases the file.
    fetch : callable
        Returns the verified download, from the cache when it is there.

    Returns
    -------
    FetchedArtifact
        The download, which is there and stays as it is until *held* is closed.

    Raises
    ------
    OSError
        If the file is gone a second time, or a program has it open for writing.
    """
    try:
        fetched = fetch()
        held.enter_context(unchanged(fetched.download.path))
    except FileNotFoundError:
        fetched = fetch()
        held.enter_context(unchanged(fetched.download.path))
    return fetched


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


def _warn_skipped(url: str, decision: str, what: str) -> None:
    """Show that this download proceeds without verification, or that its files are compared once they are unpacked."""
    if decision == VERIFIED_FILES:
        emit(Step(f"{what} is checked by its files after unpacking", "info"))
        return
    emit(Warning(f"{what} has no download checksum and is not verified: continuing because {allowed_by(decision)}."))
