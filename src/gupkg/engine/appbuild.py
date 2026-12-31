"""Populate the ``App`` of one version atomically: fetch, verify, unpack, prepare, then rename into place (design 4).

``populate_version`` is the built-in download script and the runner of custom populate scripts. It builds
``App`` in a scratch folder below ``<package>\\.gupkg\\work`` and moves the finished folder to
``<version>\\App`` with one rename, so a version directory is never half-populated and a failure leaves nothing
outside the work folder. It applies the checksum policy before a byte is requested (``fetch_artifact``), hashes the
cached file again right before unpacking (``reverify``), runs ``[[prepare]]`` steps, creates the portable markers, and records the SHA-256 of every file of the finished ``App`` (decision D41).

Usage and API
-------------
Call ``populate_version(engine, context, package_path, version_dir, manifest, name=..., version=..., skip=...)``
with the resolved mode context; it returns a ``Populated`` holding the receipt sections to store. It raises the
exceptions of the services it calls (``ChecksumError``, ``UnpackError``, ``PrepareError``, ``HookError``,
``HttpError``) and ``AppBuildError`` for a failure of its own; the caller turns them into results.

Implementation Approach
-----------------------
The scratch folder is created through ``require_work_folder``, so an elevated run uses it only when it is
admin-only. A shipped ``App`` is never modified, and ``--refresh`` replaces an existing recoverable ``App`` by moving
the old folder aside first and restoring it if the new one cannot be put in place. The archive of a packed version
(``store:``, made by ``gupkg pkg pack``) is unpacked where it is, without a copy; only an elevated run copies it into the
cache first, and deletes the copy afterwards. The only network addresses fetched
are those written in the version's ``pkg.toml`` (the built-in download script) or what a custom script fetches itself
(decision D28). The events of the Fetch, Verify, Unpack and Prepare phases are emitted here, by the code that does
the work.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import replace as dataclass_replace
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

from ..catalog.local import DATA_DIR_NAME, is_reparse_point
from ..catalog.stores import payload_files, payload_places, stored_archives
from ..model.checksum import (
    SKIPPED_SETTING,
    USER_APPROVED,
    VERIFIED,
    VERIFIED_FILES,
    ChecksumChanged,
    ChecksumInvalid,
    ChecksumMismatch,
    ChecksumRecord,
    ChecksumSkipped,
    KnownHash,
    git_gate,
    git_record,
    is_https_url,
    normalize_sha256,
    settle_known_hashes,
    unverified_note,
)
from ..model.manifest import INSTALLER_LABEL, Manifest
from ..model.scope import Scope
from ..model.state import PackageView
from ..model.version import ARCHIVE_NAME, CERTIFICATE_NAME, MANIFEST_NAME, SRC_NAME
from ..system.port import Mode
from ..report.events import Prompt, Step, Warning, emit, phase
from ..services.artifact import ArchiveNotFound, FetchedArtifact, fetch_artifact, fetch_store_archive, reverify
from ..services.hooks import HookContext, HookPaths, call_cleanup
from ..services.http import HttpClient
from ..services.populate import populate_app, populate_git, prepare_app, run_custom_populate
from ..services.safepath import remove_tree
from ..services.unpack import LOCAL_ARCHIVE_LIMITS, Limits
from ..services.unpack.gitsource import CommitMismatch
from ..redact import redact_url
from .context import Engine, require_trusted_tools, require_work_folder
from .discard import delete_leftover, keep_changed, replaced_folder, require_unused
from .filelog import (
    LOG_NAME, FileLogError, FileRecord, compare_published, is_disposable, read_published, scan_app, settled_log, write_log,
)
from .installer import InstallerError, run_installer
from .installerextract import extract_installer
from .portable import create_markers, scratch_name

# Seconds that a cleanup script other than a Python one may run after a vendor installer.
_CLEANUP_SECONDS = 600.0


class AppBuildError(RuntimeError):
    """Report that ``App`` could not be built or put in place (the old ``App``, if any, is restored)."""


@dataclass(frozen=True)
class Populated:
    """What a population produced, as receipt sections.

    ``sections`` holds the keys to merge into the version's receipt (``source``, ``app``, ``inputs``) and
    ``checksum`` the record of a download or a git checkout (``None`` for a script).

    Attributes
    ----------
    sections : Mapping[str, Any]
        The keys to merge into the version's receipt.
    checksum : ChecksumRecord | None
        The checksum record of a download or git checkout, or ``None`` for a script.
    """

    sections: Mapping[str, Any]
    checksum: ChecksumRecord | None = None


def populate_version(
    engine: Engine,
    context: Scope,
    package_path: Path,
    version_dir: Path,
    manifest: Manifest,
    *,
    name: str,
    version: str,
    skip: str | None,
    replace: bool = False,
    persist: Sequence[str] = (),
    allow_installer: bool = True,
    known: Sequence[KnownHash] = (),
    stale_hint: str | None = None,
    connect: Callable[[Path], None] | None = None,
    published: Mapping[str, str] | None = None,
) -> Populated:
    """Build ``<version_dir>\\App`` from the version's ``[source]`` and return the receipt sections.

    The download is checked against every known hash of the version (issue 038 §3.2): the ``sha256`` of its ``pkg.toml``
    and *known*. They must agree, and the download must match them. With none, the setting ``checksum.missing`` decides
    unless the call carries ``--skip-checksum``: ``install`` records the download as unverified, ``ask`` asks once (a run
    that cannot ask refuses), ``refuse`` refuses.

    Parameters
    ----------
    engine : Engine
        The machine, the HTTP client factory and the limits.
    context : Scope
        The resolved install mode (decides the cache folder).
    package_path, version_dir : Path
        The package root and the version directory that holds ``pkg.toml``.
    manifest : Manifest
        The version's manifest (a pinned version, no templates).
    name, version : str
        Identity passed to hooks and shown in events.
    skip : str, optional
        The ``--skip-checksum`` decision of the call.
    replace : bool
        Replace an ``App`` that exists (``--refresh``). Files of it that differ from its log are kept in ``.gupkg\\replaced``.
    persist : sequence of str
        The paths below ``App`` that hold data; they are no part of the program and not in the file log.
    allow_installer : bool
        The ``hooks.allow_vendor_installers`` setting; a version that runs a vendor installer is refused when it is false.
    known : sequence of KnownHash
        The other hashes that name this version (the registry's pin, the tracker's discovery).
    stale_hint : str, optional
        Added to a ``checksum-changed`` refusal of the download: what to run instead (an old version that can no longer be
        downloaded).
    connect : callable, optional
        Called with the finished ``App`` just before it takes the place of the old one, which is still there: it connects the
        saved state of a portable package when no later step will.
    published : mapping of str to str, optional
        The hashes of the finished files that the recipe's own source gives out (``registry_published_log``). When every file
        matches and none is unlisted, they vouch for a download without a hash, and, unless the run is elevated, for one that the
        vendor packed again. They never do when something of the download runs before the comparison, or for ``http://``.

    Returns
    -------
    Populated
        The receipt sections of the build.

    Raises
    ------
    ChecksumChanged
        If two known hashes disagree, or the download matches none of them; nothing is downloaded or nothing is kept.
    ChecksumMissing
        If nothing vouches for the download and ``checksum.missing`` (or the answer to its question) refuses it.
    ChecksumError, UnpackError, PrepareError, HookError, HttpError
        From the services; the staged ``App`` and scratch folder are removed.
    AppBuildError
        If ``App`` is a link, is missing after the build, or cannot be moved into place.
    InstallerError
        If a vendor installer is refused (the setting, its arguments), fails, times out or leaves an unacceptable ``App``.
    """
    source = manifest.source
    target = version_dir / "App"
    if is_reparse_point(target):
        raise AppBuildError(f"{target} is a link and is not replaced")
    if is_reparse_point(package_path / DATA_DIR_NAME):
        raise AppBuildError(f"{package_path / DATA_DIR_NAME} is a link; refusing to build below it")
    kind = "git" if source.kind == "git" and source.populate == "download" else source.populate
    if kind == "none":
        raise AppBuildError(f"{name} {version} ships its App and has nothing to populate it from")

    # An App that a program uses cannot be replaced: say so before anything is downloaded. Its log is read before a new one is written.
    markers = manifest.portable.markers if manifest.portable is not None else ()
    no_program, old_log = (*persist, *(marker.path for marker in markers)), None
    if replace and target.is_dir():
        require_unused(target)
        old_log = {} if is_disposable(version) else settled_log(package_path, version, no_program)[0]

    # What the registry and the tracker vouch for is the vendor's file, not a file that the user has on a drive.
    if source.store_archive is not None or source.payload is not None:
        known = ()

    # A download is checked against every hash that names this version; they must agree before a byte is fetched. Who vouches
    # for the hash is named if the download then matches none of them.
    vouchers = [*([_vouched_by(source.sha256_from)] if source.sha256 else []), *(item.where for item in known)]
    if kind == "download":
        manifest = with_known_hash(manifest, name, version, known)
        source = manifest.source
    vouched_by = " and ".join(dict.fromkeys(vouchers)) or "the version's pkg.toml"

    # Nothing vouches for the download: the setting decides, unless the call already carries --skip-checksum.
    unanchored = (kind == "download" and source.sha256 is None and source.installer is None) or (
        kind == "git" and (source.git is None or source.git.commit is None)
    )
    by_files = (
        published is not None and kind == "download" and source.store_archive is None and source.installer is None
        and not manifest.referenced_hooks() and is_https_url(source.download_url)
    )
    given_skip = skip
    if unanchored and by_files:
        skip = VERIFIED_FILES
    elif unanchored and skip is None:
        skip = missing_checksum_decision(engine, name, version, source.download_url or "")
    changed: ChecksumChanged | None = None

    # An elevated run unpacks archives with 7-Zip only from an admin-only folder, judged before anything starts.
    if kind in ("download", "git"):
        require_trusted_tools(engine, engine.seven_zip_path())

    # Scratch space lives in the package's own work folder; an elevated run needs it admin-only.
    work_root = require_work_folder(engine, package_path / DATA_DIR_NAME / "work")
    work = work_root / scratch_name("populate")
    work.mkdir()
    staged = work / "App"
    try:
        client = engine.http_client(context, source.headers)
        paths = HookPaths(package_path, version_dir, app=staged, work=work, cache=context.data_dir / "cache")
        sections: dict[str, Any] = {"source": {"kind": kind}}
        checksum: ChecksumRecord | None = None

        # The three ways of filling App: the built-in download script, a git checkout, a custom script.
        if source.store_archive is not None or source.payload is not None:
            checksum, ran = _build_from_drive(engine, context, client, manifest, paths, name, version, allow_installer)
            sections["source"]["url"] = source.download_url
            if ran is not None:
                sections["source"]["installer"] = ran
        elif kind == "download":
            # Download, verify and unpack (or run the vendor installer); the receipt keeps the credential-free URL.
            try:
                checksum, ran = _download_and_unpack(
                    engine, client, manifest, paths, name, version, skip, allow_installer, vouched_by, stale_hint,
                )
            except ChecksumChanged as error:
                # The vendor may have packed the same files again. They are unpacked aside, and nothing of them runs before the comparison.
                if not by_files or context.mode is Mode.SYSTEM:
                    raise
                changed = error
                emit(Step("the download has another SHA-256 than the recorded one; its files are compared with the published log", "info"))
                without = dataclass_replace(manifest, source=dataclass_replace(source, sha256=None, sha256_from=None))
                checksum, ran = _download_and_unpack(
                    engine, client, without, paths, name, version, VERIFIED_FILES, allow_installer, vouched_by, stale_hint,
                )
            sections["source"]["url"] = redact_url(source.download_url)
            if ran is not None:
                sections["source"]["installer"] = ran
        elif kind == "git":
            # A git source is checked out at its pinned commit; the receipt records the credential-free URL.
            checksum = _checkout(engine, client, manifest, paths, name, version, skip)
            sections["source"]["url"] = redact_url(source.download_url)
        else:
            # A custom populate script fills the staged App itself, so the receipt records the script name.
            hook = HookContext(name, version, engine.system, engine.scope, client, paths)
            with phase("Unpack"):
                emit(Step(f"Running the populate script {source.script}"))
                staged.mkdir()
                run_custom_populate(hook, source.script)
            sections["source"]["script"] = source.script

        # The App must hold something, whatever filled it.
        if not staged.is_dir() or not any(staged.iterdir()):
            raise AppBuildError(f"the populate step of {name} {version} left an empty App")

        # The published log: a proof when the download has no other, a hint when it has one.
        if by_files:
            differs = compare_published(scan_app(staged), published)
            if checksum.decision == VERIFIED:
                if differs:
                    emit(Warning(f"The files of {name} {version} are not those of the published log, which may be out of date: {differs}"))
            elif not differs:
                emit(Step(f"all {len(published)} files are those of the published log" + (
                    "; the vendor packed the download again" if changed is not None else ""), "ok"))
            elif changed is not None:
                raise changed
            else:
                emit(Warning(f"The published log does not vouch for {name} {version}: {differs}"))
                decision = given_skip or missing_checksum_decision(engine, name, version, source.download_url or "")
                checksum = dataclass_replace(checksum, decision=decision)
                emit(Warning(f"{name} {version} is {unverified_note(decision)}"))

        with phase("Prepare"):
            # Markers go only into an App that gupkg built, never a shipped one.
            if source.shipped:
                if manifest.portable is not None and manifest.portable.markers:
                    emit(Warning(f"The App of {name} {version} is shipped; portable markers are not applied."))
            else:
                for line in create_markers(staged, manifest):
                    emit(Step(line, "info"))

            # Log every file (decision D41) before data is connected, which is no part of the program.
            files = scan_app(staged, no_program, task="recording checksums")
            if connect is not None:
                connect(staged)
            emit(Step("the finished App is moved into place", "ok"))
            move_into_place(staged, target, work_root, engine.replace, package_path=package_path, version=version, log=old_log,
                            skip=no_program, replace=replace, new_log=files)
        sections["inputs"] = _inputs(version_dir) if kind == "script" else []
        return Populated(sections, checksum)
    finally:
        remove_tree(work)


def _download_and_unpack(
    engine: Engine, client: HttpClient, manifest: Manifest, paths: HookPaths, name: str, version: str, skip: str | None,
    allow_installer: bool, vouched_by: str, stale_hint: str | None,
) -> tuple[ChecksumRecord, list[str] | None]:
    """Fetch the one URL of ``[source]`` under the checksum policy, verify it again, and unpack it into the staged ``App``.

    A version with ``[source.installer]`` runs the verified installer into the staged ``App`` instead of unpacking it
    (``gupkg.engine.installer``); the arguments it ran with are returned for the receipt.
    """
    source = manifest.source

    # An installer is vendor code: it needs a pinned sha256, and the refusal comes before any byte is requested.
    if source.installer is not None and not source.sha256:
        raise InstallerError(
            f"{name} {version} {INSTALLER_LABEL if source.runs_installer else 'unpacks a vendor installer'} and pins no sha256; a vendor installer is used only from a download that "
            "matches a pinned sha256 (pin one with `gupkg pkg pin`; --skip-checksum does not apply to it)"
        )

    # The rule runs before any byte is requested; a refusal starts no download.
    with phase("Fetch"):
        try:
            fetched = fetch_artifact(
                client, source.download_url, expected_sha256=source.sha256, skip=skip, sha256_from=source.sha256_from,
            )
        except ChecksumMismatch as error:
            # A download that matches no known hash of its version is a file the vendor replaced, not a version it published.
            if isinstance(error, ChecksumChanged) or error.expected is None:
                raise
            raise ChecksumChanged(
                f"{name} {version}: the vendor changed the file of version {version} without changing its version: the "
                f"download has SHA-256 {error.observed}, but the SHA-256 that {vouched_by} vouched for is "
                f"{error.expected}. "
                f"Nothing was installed.{f' {stale_hint}' if stale_hint else ''}",
                error.url, expected=error.expected, observed=error.observed,
            ) from error
    with phase("Verify"):
        emit(Step(
            f"SHA-256 {fetched.record.observed_sha256} ({fetched.record.decision})",
            "ok" if fetched.record.verified else "info",
        ))

        # A download that was allowed to go unverified is shown here, where the run reports verification (design 9.1).
        note = unverified_note(fetched.record.decision)
        if note is not None:
            emit(Warning(f"{name} {version} is {note}"))
    with phase("Unpack"):
        # The cached file is hashed again right before it is used (it could have been replaced since).
        reverify(fetched)

        # The hook context points at the verified download so unpack and prepare steps can find it.
        hook = HookContext(
            name, version, engine.system, engine.scope, client,
            HookPaths(paths.package_root, paths.version_root, paths.app, fetched.download.path, paths.work, paths.cache),
        )

        # Data files are read beside the local installer that download_url names.
        local = source.installer is not None and source.installer.files
        beside = Path(url2pathname(urlsplit(source.download_url).path)) if local else None
        return fetched.record, _unpack_or_run(engine, manifest, hook, fetched, allow_installer, engine.limits, beside)


def _unpack_or_run(
    engine: Engine, manifest: Manifest, hook: HookContext, fetched: FetchedArtifact, allow_installer: bool, limits: Limits, beside: Path | None,
) -> list[str] | None:
    """Unpack a verified file into the staged ``App``, or run it when it is a vendor installer, and return the arguments that it ran with.

    *beside* is the installer on the user's drive, when *fetched* is that file or a copy of it.
    """
    source, paths, name, version = manifest.source, hook.paths, hook.package, hook.version

    # An ordinary archive or file is unpacked straight into the staged App.
    if source.installer is None:
        populate_app(
            engine.system, manifest, fetched.download.path, paths.app, context=hook,
            filename=fetched.download.filename, seven_zip=engine.seven_zip_path(), limits=limits,
        )
        return None

    # Unpacking an installer runs nothing of the vendor, so no setting forbids it.
    spec = source.installer
    timeout = spec.timeout_minutes * 60 if spec.timeout_minutes is not None else None
    if spec.extract:
        extract_installer(engine, fetched, paths.app, paths.work, source.require, name, version, beside=beside, files=spec.files, timeout=timeout)
        prepare_app(manifest, paths.app, hook)
        return None

    # A vendor installer runs only when the settings allow it; it then fills the staged App itself.
    if not allow_installer:
        raise InstallerError(f"{name} {version} {INSTALLER_LABEL}, and hooks.allow_vendor_installers is false")
    cleanup = None
    if spec.cleanup is not None:
        def cleanup(report: Mapping[str, Any]) -> None:
            """Run the package's cleanup script with the changes that were noticed."""
            run_custom_populate(dataclass_replace(hook, options=report), spec.cleanup, _CLEANUP_SECONDS, call_cleanup)
    ran = run_installer(
        engine, fetched, spec.run, paths.app, paths.work, source.require, name, version, cleanup=cleanup, beside=beside, files=spec.files,
        timeout=timeout,
    )
    prepare_app(manifest, paths.app, hook)
    return ran


def _build_from_drive(
    engine: Engine, context: Scope, client: HttpClient, manifest: Manifest, paths: HookPaths, name: str, version: str, allow_installer: bool,
) -> tuple[ChecksumRecord, list[str] | None]:
    """Find the file that a ``$Src/``, ``source:`` or ``store:`` address names, verify it, and unpack it or run it from where it is.

    An elevated run works on a copy in the work folder of the package, which is deleted afterwards. The version folder never gets one, so
    a temporary copy cannot be mistaken for the ``src`` of the user.
    """
    source, copy = manifest.source, None
    if context.mode is Mode.SYSTEM:
        folder = paths.work / "from-drive"
        folder.mkdir()
        copy = folder / PurePosixPath(source.payload[1] if source.payload is not None else source.store_archive).name
    with phase("Fetch"):
        found = (
            [(file, None) for file in payload_files(context, source, name, version, paths.version_root)] if source.payload is not None
            else stored_archives(context, source.store_archive, version)
        )
        try:
            fetched = fetch_store_archive(
                source.download_url, found, expected_sha256=source.sha256, sha256_from=source.sha256_from, copy_to=copy,
            )
        except ArchiveNotFound as error:
            raise ArchiveNotFound(f"{name} {version} cannot be unpacked: {_why_not_found(context, manifest, paths, name, version, error)}") from error
    with phase("Verify"):
        emit(Step(f"SHA-256 {fetched.record.observed_sha256} ({fetched.record.decision})", "ok"))

    # In a normal run the file was hashed a moment ago, and reading tens of gigabytes again would protect nothing: whoever can change
    # it can change this package too. An elevated run hashes its admin-only copy again, like any download.
    with phase("Unpack"):
        if copy is not None:
            reverify(fetched)
        hook = HookContext(
            name, version, engine.system, engine.scope, client,
            HookPaths(paths.package_root, paths.version_root, paths.app, fetched.download.path, paths.work, paths.cache),
        )
        return fetched.record, _unpack_or_run(engine, manifest, hook, fetched, allow_installer, LOCAL_ARCHIVE_LIMITS, fetched.origin)


def _why_not_found(context: Scope, manifest: Manifest, paths: HookPaths, name: str, version: str, error: ArchiveNotFound) -> str:
    """Say where a file on a drive was looked for, and what the user can do."""
    source = manifest.source
    repair = "Connect the drive, or correct the list of sources (`gupkg source list`), and run the command again."
    place, path = source.payload or (None, source.store_archive)

    # A named source is the only place to look, so the message is about that one.
    if place is not None:
        folder = next((store for store, known in context.store_names if known.casefold() == place.casefold()), None)
        if folder is None:
            return f"there is no folder source '{place}'. Add it with `gupkg source add {place} FOLDER`, and run the command again."
        if not folder.is_dir():
            return f"the source {place} ({folder}) is not connected. {repair}"

    # An installer may be there without all its data files. The files that are there and could not be read are in the error.
    if source.payload is not None:
        beside = source.installer.files if source.installer is not None else {}
        found = payload_places(context, source, name, version, paths.version_root)
        lacks = [f"{file} is there, but beside it is no {item}" for file in found if file.is_file() for item in beside
                 if not (file.parent / item).is_file()]
        reason = "; ".join(lacks) or (str(error) if any(file.is_file() for file in found) else f"there is no {', no '.join(map(str, found))}")
        away = f" Not connected: {', '.join(map(str, context.offline_stores))}." if context.offline_stores and place is None else ""
        return f"{reason}.{away} Connect the drive or copy the file there, and run the command again."

    # Any source can have the archive, so all of them are named.
    where = f"Looked for {path} in {', '.join(map(str, context.stores)) or 'no source'}."
    away = f" Not connected: {', '.join(map(str, context.offline_stores))}." if context.offline_stores else ""
    return f"{error}. {where}{away} {repair}"


def _checkout(
    engine: Engine, client: HttpClient, manifest: Manifest, paths: HookPaths, name: str, version: str, skip: str | None,
) -> ChecksumRecord:
    """Check out a ``git`` source under the policy (the pinned commit is the anchor) into the staged ``App``."""
    source = manifest.source
    git = source.git

    # The rule runs before git starts: a pinned commit anchors the install, a bare ref needs --skip-checksum.
    with phase("Verify"):
        verification = git_gate(source.download_url, git.commit if git else None, skip)
        if verification.skipped:
            emit(Warning(f"{source.download_url} pins no commit and is not verified: continuing because the call allowed it ({verification.decision})."))
    with phase("Unpack"):
        # Clone and check out into the staged App; a commit that differs from the pin is reported as a checksum failure.
        hook = HookContext(name, version, engine.system, engine.scope, client, paths)
        try:
            report = populate_git(engine.scope, manifest, paths.app, context=hook, limits=engine.limits)
        except CommitMismatch as error:
            raise ChecksumMismatch(str(error), source.download_url, expected=error.expected, observed=error.observed) from error
    return git_record(verification, report.commit or "", url=source.download_url)


def move_into_place(
    staged: Path, target: Path, work_root: Path, move: Callable[[Path, Path], None], *, package_path: Path, version: str,
    log: Mapping[str, FileRecord] | None, skip: Sequence[str], replace: bool, new_log: Mapping[str, FileRecord] | None = None,
) -> None:
    """Rename the finished *staged* folder to *target*; an old ``App`` is moved aside first, restored on failure and then deleted.

    Parameters
    ----------
    staged, target : Path
        The finished folder and the ``App`` it becomes.
    work_root : Path
        The work folder of the package, on the same disk.
    move : callable
        Renames a folder.
    package_path : Path
        The package root.
    version : str
        The version.
    log : mapping of str to FileRecord, optional
        The log of the old ``App``: files of it that differ are kept (``None``: nobody knows, so all of it is kept). An empty log
        says that nothing of it is worth keeping.
    skip : sequence of str
        The paths that are no part of the program.
    replace : bool
        Whether an ``App`` that holds files may be replaced.
    new_log : mapping of str to FileRecord, optional
        The log of *staged*, written once it is in place.

    Raises
    ------
    AppBuildError
        If there is an ``App`` that may not be replaced, or the folder cannot be renamed; the old ``App`` is back in its place.
    """
    old: Path | None = None

    # An empty App folder is simply replaced; a populated one is set aside only when a refresh was requested.
    if os.path.lexists(target):
        if target.is_dir() and not any(target.iterdir()):
            target.rmdir()
        elif replace:
            # It waits where no cleanup deletes it, unless nothing of it is worth keeping.
            old = work_root / scratch_name("old-App") if log == {} else replaced_folder(package_path, version)
        else:
            raise AppBuildError(f"{target} already holds an App; use --refresh to rebuild it")

    # The single rename that publishes the App; on failure, also Ctrl-C, the old App is put back before the error is raised.
    try:
        if old is not None:
            old.parent.mkdir(parents=True, exist_ok=True)
            move(target, old)
        move(staged, target)
    except BaseException as error:
        if old is not None and old.exists() and not target.exists():
            try:
                move(old, target)
            except OSError as restore_error:
                # The old App stays where it was moved to (outside the scratch folder that is deleted): nothing is lost.
                raise AppBuildError(
                    f"The App cannot be moved into place at {target}: {error}; the previous App is kept in {old} "
                    f"(it could not be put back: {restore_error})"
                ) from error
        if not isinstance(error, OSError):
            raise
        raise AppBuildError(f"The App cannot be moved into place at {target}: {error}") from error
    if new_log is not None:
        write_log(target.parent, new_log)

    # The replacement succeeded, so the previous App is no longer needed, except for files that nobody else has.
    if old is not None:
        if log == {}:
            delete_leftover(old)
        else:
            keep_changed(old, log, skip, work_root)


# ---------------------------------------------------------------------------
# Known hashes and downloads nothing vouches for (issue 038 §3.2)
# ---------------------------------------------------------------------------


def with_known_hash(manifest: Manifest, name: str, version: str, known: Sequence[KnownHash]) -> Manifest:
    """Return *manifest* with the one hash that every known hash of the version agrees on.

    Parameters
    ----------
    manifest : Manifest
        The version's manifest; its own ``sha256`` is a known hash too.
    name, version : str
        The package and the version, for the message.
    known : sequence of KnownHash
        The other hashes that name this version.

    Returns
    -------
    Manifest
        *manifest* itself when it declares a hash or nothing vouches for the version, else a copy whose ``[source]`` carries
        the agreed hash and its origin.

    Raises
    ------
    ChecksumChanged
        If two known hashes disagree.
    """
    # The manifest's own hash comes first, so a version directory keeps the origin it records.
    source = manifest.source
    declared = [KnownHash(source.sha256, source.sha256_from or "manual", _vouched_by(source.sha256_from))] if source.sha256 else []
    settled = settle_known_hashes(name, version, [*declared, *known])
    if settled is None or declared:
        return manifest
    return dataclass_replace(manifest, source=dataclass_replace(source, sha256=settled.sha256, sha256_from=settled.sha256_from))


def registry_known_hash(view: PackageView, version: str) -> list[KnownHash]:
    """Return the followed registry's hash of *version* as a known hash, when the registry pins that version with one.

    Parameters
    ----------
    view : PackageView
        The package; its ``registry`` is the entry it follows.
    version : str
        The version about to be downloaded. A pin of any other version never applies.

    Returns
    -------
    list of KnownHash
        One entry, or none when the registry does not pin the version or pins it without a hash.

    Raises
    ------
    ChecksumInvalid
        If the registry pins the version but its ``pkg.toml`` cannot be read or its ``sha256`` is malformed.
    """
    entry = view.registry
    pinned = entry.version(version) if entry is not None else None
    if pinned is None:
        return []
    # Only the pin's ``[source] sha256`` is read, so a pin written for a newer format still vouches. A pin that cannot be read,
    # or whose hash is malformed, fails closed: a hash the registry may hold is never ignored.
    where = f"{view.name} {version}: registry {entry.registry} pins this version, but"
    try:
        data = tomllib.loads((pinned.path / MANIFEST_NAME).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ChecksumInvalid(f"{where} its pkg.toml cannot be read ({error}); nothing is installed. Run `gupkg registry sync`.") from error
    source = data.get("source")
    raw = source.get("sha256") if isinstance(source, dict) else None
    if raw is None:
        return []
    try:
        sha256 = normalize_sha256(raw)
    except ChecksumInvalid as error:
        raise ChecksumInvalid(f"{where} its sha256 is malformed ({error}); a malformed hash is never skipped, so nothing is installed.") from error
    return [KnownHash(sha256, "registry", f"registry {entry.registry}")]


def registry_published_log(view: PackageView, version: str) -> dict[str, str] | None:
    """Return the published file log of a version from the source whose recipe the package follows.

    Parameters
    ----------
    view : PackageView
        The package with its registry entry.
    version : str
        The version.

    Returns
    -------
    dict of str to str or None
        The hashes by path; ``None`` without a log, or with one that cannot be read (a warning says so).
    """
    path = view.registry.path / version / LOG_NAME if view.registry is not None else None
    if path is None or not path.is_file():
        return None
    try:
        return read_published(path)
    except FileLogError as error:
        emit(Warning(str(error)))
        return None


def missing_checksum_decision(engine: Engine, name: str, version: str, url: str) -> str:
    """Return the skip decision the setting ``checksum.missing`` makes for a download nothing vouches for, or refuse it.

    Parameters
    ----------
    engine : Engine
        The run: its settings, and whether it can ask (a person at a terminal, no ``--no-input``).
    name, version, url : str
        The package, the version and the address, for the question and the message.

    Returns
    -------
    str
        ``skipped-setting`` (``install``) or ``user-approved`` (``ask``, answered yes).

    Raises
    ------
    ChecksumMissing
        For ``refuse``, a declined question, or ``ask`` in a run that cannot ask; the result reports the package as skipped.
    """
    # "install": the download goes ahead and the receipt records it as unverified.
    policy = engine.scope.settings["checksum.missing"]
    if policy == "install":
        return SKIPPED_SETTING

    # "ask": once, and only when a person can answer; anything else refuses.
    if policy == "ask" and engine.can_ask:
        question = f"{name} {version}: nothing vouches for {redact_url(url)} (no SHA-256 for this version). Install it unverified?"
        emit(Prompt(question))
        if engine.confirm(question):
            return USER_APPROVED
        reason = "you declined to install it unverified"
    elif policy == "ask":
        reason = 'checksum.missing = "ask", and this run cannot ask (no terminal, or --no-input)'
    else:
        reason = 'checksum.missing = "refuse"'
    # Only an https:// download can ever be installed unverified, so only then is --skip-checksum named as the way through.
    skippable = is_https_url(url)
    way = ("Run again with --skip-checksum to install it unverified once." if skippable
           else "It is not an https:// address, so it can never be installed unverified.")
    raise ChecksumSkipped(
        f"{name} {version} was skipped: {redact_url(url)} has no SHA-256 for this version, and {reason}. {way}",
        url, skippable=skippable,
    )


def _vouched_by(sha256_from: str | None) -> str:
    """Return who vouches for a hash of this origin, for a message."""
    return {
        "github-digest": "the vendor's GitHub release", "vendor-sums": "the vendor's checksum file", "registry": "the registry",
    }.get(sha256_from or "", "the version's pkg.toml")


def _inputs(version_dir: Path) -> list[str]:
    """Return the inputs of a populate script: everything in the version directory except ``App``, ``src`` and ``.gupkg``.

    The names are the top-level entries, plus every file below ``pkg.local``, so ``cleanup`` can tell that an
    input was removed and keep an ``App`` that could no longer be rebuilt.
    """
    names: list[str] = []
    for entry in sorted(os.scandir(version_dir), key=lambda item: item.name):
        if entry.name.casefold() in ("app", "app.info", ".gupkg", LOG_NAME.casefold(), ARCHIVE_NAME.casefold(), CERTIFICATE_NAME.casefold(), SRC_NAME):
            continue
        names.append(entry.name)
        if entry.name == "pkg.local" and entry.is_dir(follow_symlinks=False):
            for folder, _, files in os.walk(entry.path):
                names.extend(str((Path(folder) / item).relative_to(version_dir)).replace("\\", "/") for item in files)
    return names
