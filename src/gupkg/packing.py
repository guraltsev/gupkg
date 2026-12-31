"""Pack the ``App`` of a shipped version into a 7z archive that the version can be installed from (``gupkg pkg pack``).

Made for programs whose ``App`` exists nowhere else and is too large to keep unpacked, such as an adopted game. The archive goes
into a *store*, a folder that the root's setting ``store.paths`` lists, together with a copy of the version's definition::

    <store>\\<name>\\<name>-<version>.7z      the contents of App
    <store>\\<name>\\<version>\\pkg.toml       the definition (and the launchers), without App

The packed version's own ``pkg.toml`` gets the same source, ``store:<name>/<name>-<version>.7z``: the archive's path below a
store and its SHA-256, never where the store is. So a store can move, and several can hold copies: gupkg searches them in order.
``App`` is only read; nothing is ever deleted from it, and nothing in the store is overwritten.

Usage and API
-------------
``pack_version(system, version_dir, store, scope=..., seven_zip=...)`` does the work and returns a ``PackResult``. ``PackError``
carries the message of a refusal. ``archive_source(text, url, sha256)`` is the edit of the ``pkg.toml`` text, and
``dictionary_size(unpacked, memory)`` the choice of the dictionary.

Implementation Approach
-----------------------
Compressing a game takes hours, so everything that can be refused is refused first: the definition, the store, the names and the
readability of every file, and the edit of ``pkg.toml`` (tried with a placeholder hash). The archive is made in a work folder of
the store, read back in full, and compared with ``App`` before and after, so that a file that was skipped or written meanwhile is
noticed. Only then are the archive and the definition renamed into place and the version's own ``pkg.toml`` changed.
"""

from __future__ import annotations

import os
import time
import tomllib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .catalog.local import DATA_DIR_NAME, canonical_path, is_inside, root_of_path
from .core import write_bytes_atomic
from .distcopy import copy_definition
from .engine.packed import PackError, describe_level, dictionary_size, list_app, progress_bar
from .engine.portable import scratch_name
from .launchers import VERSION_LAUNCHERS, write_launchers
from .model.manifest import STORE_SCHEME, ManifestError, ManifestKind, manifest_to_data, parse_manifest
from .model.scope import Scope
from .model.version import MANIFEST_NAME
from .pinning import PinError, replace_source_keys
from .pkgcheck import check_directory
from .report.events import Step, Warning, emit
from .services.http import file_digest
from .services.safepath import UnsafePath, check_member_set, is_connected, is_reparse_point, remove_tree
from .services.unpack.sevenzip import DEFAULT_PACK_LEVEL, PACK_LEVELS, SevenZip, SevenZipError
from .system.port import System


@dataclass(frozen=True)
class PackResult:
    """What ``pack_version`` made.

    Attributes
    ----------
    archive : Path
        The archive.
    sha256 : str
        The SHA-256 of the archive.
    size : int
        The size of the archive in bytes.
    unpacked_size : int
        The size of the files in it.
    files : int
        The number of files in it.
    dictionary_mb : int
        The dictionary size in MiB that was asked for; unpacking needs about as much memory.
    stored : Path
        The version folder in the store, which ``gupkg install`` accepts.
    """

    archive: Path
    sha256: str
    size: int
    unpacked_size: int
    files: int
    dictionary_mb: int
    stored: Path


def pack_version(
    system: System, version_dir: Path, store: Path, *, scope: Scope, seven_zip: Path | None = None, level: str = DEFAULT_PACK_LEVEL,
) -> PackResult:
    """Pack ``<version_dir>\\App`` into *store* and make the archive the source of the version.

    Parameters
    ----------
    system : System
        The boundary that runs 7-Zip and knows the machine's memory.
    version_dir : Path
        The version directory ``<root>\\<name>\\<version>`` of a shipped version.
    store : Path
        The folder that receives ``<name>\\``; it is created when missing.
    scope : Scope
        The scope of the run; in system mode the store must be admin-only.
    seven_zip : Path, optional
        The 7-Zip executable; the bundled one by default.
    level : str
        The name of one of ``PACK_LEVELS``.

    Returns
    -------
    PackResult
        The archive, its hash and sizes, and the stored version folder.

    Raises
    ------
    PackError
        If the version or the store is refused, a file of ``App`` cannot be read or changes meanwhile, or 7-Zip fails. The store
        is then as it was, except when only the last step, the change of the version's own ``pkg.toml``, failed: the message says so.
    gupkg.distcopy.DistributionRefused
        If the version folder holds, beside ``App``, something that an install would refuse to copy.
    gupkg.selfmgmt.elevation.UntrustedLocationError
        If the run is elevated and standard users can change the store or the folder of 7-Zip.
    """
    # Make both paths absolute without resolving them: resolving would turn a mapped drive into its network share.
    version_dir, store = Path(os.path.abspath(version_dir)), Path(os.path.abspath(store))
    name, version, app = version_dir.parent.name, version_dir.name, version_dir / "App"
    report = check_directory(version_dir)
    if not report.ok:
        raise PackError(f"{version_dir} is not a valid version directory: " + "; ".join(report.errors))
    archive, stored = store / name / f"{name}-{version}.7z", store / name / version
    _check_store(store, version_dir, archive, stored)

    # Try the edit of pkg.toml now, with a placeholder hash, so that a definition that cannot be packed is refused at once.
    url = f"{STORE_SCHEME}{name}/{archive.name}"
    archive_source(_read(version_dir), url, "0" * 64)

    # List App: this finds links, names and files that would only fail after hours.
    before = list_app(app)
    unpacked = sum(size for size, _ in before.values())
    _warn_about_long_paths(version_dir, before)
    try:
        tool = SevenZip(system, seven_zip)
    except SevenZipError as error:
        raise PackError(str(error)) from error

    # An elevated run starts only a trusted 7-Zip and writes only where standard users cannot swap the archive before it is hashed.
    scope.require_trusted(tool.executable.parent, "the tool folder")
    # The nearest folder that exists is judged, starting at the package's own folder in the store, which may be there already.
    scope.require_trusted(next(folder for folder in (archive.parent, *archive.parent.parents) if folder.exists()), "the store")
    dictionary = dictionary_size(unpacked, system.physical_memory(), PACK_LEVELS[level].dictionary_mb)

    # Everything is made in a work folder of the store, so the final renames stay on one disk.
    created = not (store / name).exists()
    work = store / name / scratch_name(".pack")
    work.mkdir(parents=True)
    try:
        copy_definition(version_dir, work / version)
        made = work / archive.name
        _compress(tool, app, made, before, unpacked, dictionary, level)

        # Hash the archive, then write the definition from the text as it is now: hours may have passed since it was read.
        emit(Step(f"computing the SHA-256 of {archive.name}"))
        digest, size = file_digest(made)
        text = archive_source(_read(version_dir), url, digest).encode("utf-8")
        _finish_definition(work / version, name, text)

        # Publish the archive first, so a stored definition never names an archive that is not there. A rename never overwrites
        # what another run stored meanwhile. Whatever stops the second one, Ctrl-C included, takes the archive back.
        try:
            _rename(made, archive)
            _rename(work / version, stored)
        except BaseException:
            if not made.exists():
                archive.unlink(missing_ok=True)
            raise
    except (OSError, SevenZipError) as error:
        raise PackError(f"{name} {version} was not packed: {error}") from error
    finally:
        # A leftover work folder is a nuisance, not a failure: it must hide neither the first error nor a finished pack.
        try:
            remove_tree(work)
            if created and not any((store / name).iterdir()):
                (store / name).rmdir()
        except OSError as error:
            emit(Warning(f"the work folder {work} could not be deleted ({error}); delete it by hand"))

    # The archive is safe in the store now, so a failure here must not cost it.
    try:
        write_bytes_atomic(version_dir / MANIFEST_NAME, text)
    except OSError as error:
        raise PackError(
            f"{archive} and {stored} are complete, but {version_dir / MANIFEST_NAME} could not be changed to name the archive: {error}. "
            f"Install from the store with `gupkg install \"{stored}\"`."
        ) from error
    return PackResult(archive, digest, size, unpacked, len(before), dictionary, stored)


def archive_source(text: str, url: str, sha256: str) -> str:
    """Return the ``pkg.toml`` *text* of a shipped version with the archive at *url* as its source; the other lines stay.

    Parameters
    ----------
    text : str
        The content of the version's ``pkg.toml``.
    url : str
        The ``store:`` address of the archive.
    sha256 : str
        The SHA-256 of the archive.

    Returns
    -------
    str
        The edited text. The version stays shipped, so its ``App`` is still never dropped or replaced by gupkg.

    Raises
    ------
    PackError
        If the version is not shipped, already names another source, has steps that must not run on a finished ``App``, or its
        file has a shape that cannot be edited safely.

    Examples
    --------
    Basic usage:

    >>> print(archive_source('format = 2\\n[source]\\nshipped = true  # adopted\\n', 'store:a/a-1.7z', 'ab' * 32))
    format = 2
    [source]
    download_url = "store:a/a-1.7z"
    sha256 = "abababababababababababababababababababababababababababababababab"
    sha256_from = "manual"
    kind = "7z"
    shipped = true  # adopted
    <BLANKLINE>
    """
    try:
        before = parse_manifest(text, ManifestKind.VERSION)
    except ManifestError as error:
        raise PackError(f"pkg.toml is not a valid version manifest: {error}") from error

    # Only a shipped App is packed. A vendor's address would be lost, while an archive from an earlier pack may be replaced.
    source = before.source
    if not source.shipped or source.script is not None:
        raise PackError("only a shipped App can be packed ([source] shipped = true); this version can be rebuilt from its source")
    if source.download_url is not None and source.store_archive is None:
        raise PackError(f"this version already has a source, {source.download_url}, which packing would replace; remove it from pkg.toml first")

    # These would run again when the archive is unpacked, on an App that they have already changed.
    steps = {
        "strip": source.strip, "subdir": source.subdir, "nested": source.nested, "extract": source.extract, "git": source.git,
        "installer": source.installer, "verify_manifest": source.verify_manifest, "headers": source.headers,
    }
    present = [f"[source] {key}" for key, value in steps.items() if value] + (["[[prepare]]"] if before.prepare else [])
    if present:
        raise PackError(f"pkg.toml has {', '.join(present)}, which would run again on the packed App; remove it first")

    # Set the keys, adding the table when the file has none, and prove that nothing else changed.
    values = {"shipped": True, "download_url": url, "sha256": sha256, "sha256_from": "manual", "kind": "7z"}
    written = tomllib.loads(text).get("source")
    if written is None:
        text += ("" if text.endswith("\n") else "\n") + "\n[source]\n"
    expected = manifest_to_data(before)
    expected.setdefault("source", {}).update(values)
    # A `shipped = true` that is there already stays as it is written, with its comment.
    if written and written.get("shipped") is True:
        del values["shipped"]
    try:
        edited = replace_source_keys(text, {key: "true" if value is True else f'"{value}"' for key, value in values.items()})
        same = manifest_to_data(parse_manifest(edited, ManifestKind.VERSION)) == expected
    except (PinError, ManifestError):
        same = False
    if not same:
        raise PackError("the [source] table of pkg.toml has a shape that cannot be edited safely; write it as a plain [source] table")
    return edited


# ---------------------------------------------------------------------------
# Checks before the work
# ---------------------------------------------------------------------------


def _read(version_dir: Path) -> str:
    """Return the text of the version's ``pkg.toml`` with its own line endings."""
    try:
        return (version_dir / MANIFEST_NAME).read_bytes().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError) as error:
        raise PackError(f"cannot read {version_dir / MANIFEST_NAME}: {error}") from error


def _check_store(store: Path, version_dir: Path, archive: Path, stored: Path) -> None:
    """Refuse a store that an install could not read, that gupkg might delete, or that already holds this version."""
    if not is_connected(store):
        raise PackError(f"the drive or network share of {store} is not connected")

    # `uninstall --purge` deletes a whole package folder and a root is gupkg's to clean, so a store stands outside every root:
    # the one this version is in, which may not have been used yet, and any that is recognised by its data folder.
    # The folder that is written is judged, because a package can be named like the root.
    target = archive.parent
    real = Path(canonical_path(target))
    root = next((folder for folder in (target, *target.parents, real, *real.parents) if (folder / DATA_DIR_NAME).is_dir()), None)
    own = root_of_path(version_dir) or version_dir.parent.parent
    if root is None and (canonical_path(own) == canonical_path(target) or is_inside(target, own)):
        root = own
    if root is not None:
        raise PackError(f"{store} is inside the root {root}, where gupkg may delete it; choose a folder outside every gupkg root")

    # Nothing is written through a link or over an existing file.
    if is_reparse_point(archive.parent):
        raise PackError(f"{archive.parent} is a link; refusing to write through it")
    for path in (archive, stored):
        if os.path.lexists(path):
            raise PackError(f"{path} exists; gupkg never overwrites a packed version. Move or delete it, or choose another store")


def _warn_about_long_paths(version_dir: Path, files: dict[str, tuple[int, int]]) -> None:
    """Warn when a file's path is longer than Windows allows by default in the folder where it will be unpacked."""
    staged = version_dir.parent / DATA_DIR_NAME / "work" / scratch_name("populate") / ".unpack-0123456789" / "raw"
    longest = max(files, key=len)
    length = len(str(staged)) + 1 + len(longest)
    if length > 259:
        emit(Warning(
            f"{longest} has a path of {length} characters while it is unpacked in this root. On a machine where Windows long paths are "
            "not enabled, more than 259 fail: enable them there, or use a root with a shorter path."
        ))


# ---------------------------------------------------------------------------
# The work
# ---------------------------------------------------------------------------


def _compress(
    tool: SevenZip, app: Path, archive: Path, before: dict[str, tuple[int, int]], unpacked: int, dictionary: int, level: str,
) -> None:
    """Write *archive* from *app*, read it back, and require that it holds the files of *before* and that *app* still does."""
    emit(Step(f"compressing {len(before)} files into {archive.name} ({describe_level(level, dictionary)})"))
    with progress_bar("compressing", unpacked) as show:
        tool.pack(app, archive, dictionary, show, level=PACK_LEVELS[level])
    emit(Step(f"reading {archive.name} back"))
    with progress_bar("verifying", unpacked) as show:
        tool.test(archive, show)

    # The sizes are compared, not the names: the listing is text, in which an unusual name may not survive.
    entries = tool.listing(archive).entries
    if Counter(entry.size for entry in entries if not entry.is_dir) != Counter(size for size, _ in before.values()):
        raise PackError(f"the archive does not hold every file of {app}; nothing was kept")
    # The unpacker judges the names of that listing, so apply its rule here.
    try:
        check_member_set((entry.path for entry in entries if not entry.is_dir), repeats=False)
    except UnsafePath as error:
        raise PackError(f"the archive could not be unpacked by gupkg: {error}; rename that file. Nothing was kept") from error
    if list_app(app) != before:
        raise PackError(f"files in {app} changed while it was being packed; close the program and its launcher and pack again. Nothing was kept")


def _rename(source: Path, target: Path) -> None:
    """Rename *source* to *target*, which must not exist; wait a few seconds for a scanner that still holds a new file open."""
    for _ in range(20):
        try:
            return os.rename(source, target)
        except PermissionError:
            time.sleep(0.25)
    os.rename(source, target)


def _finish_definition(folder: Path, name: str, manifest: bytes) -> None:
    """Write ``pkg.toml`` and the missing launchers into the stored version *folder* and check it as an install would."""
    (folder / MANIFEST_NAME).write_bytes(manifest)
    write_launchers(folder, tuple(launcher for launcher in VERSION_LAUNCHERS if not (folder / launcher).exists()))
    report = check_directory(folder, package=name)
    if not report.ok:
        raise PackError("the stored version folder is not valid: " + "; ".join(report.errors))
