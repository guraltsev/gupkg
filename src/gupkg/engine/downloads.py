"""Keep what an installation downloaded, where ``install.keep_sources`` says, in case the vendor takes it down.

Usage and API
-------------
``keep_downloads(engine, scope, name, version, folder, manifest, populated)`` is called once ``App`` was made and, when it is activated, after that. It returns the
details and the warnings for the result, and raises nothing: a program that was installed is installed, whether its download was kept or not.

Implementation Approach
-----------------------
Only what this run took from an address is kept, also when the download cache had it. A file that came from a ``src`` is kept there already.
In the root the file is moved out of the download cache by a rename, so that it is not on the disk twice and nobody copies a game for it. It
was verified there, and nobody could change it while ``App`` was made. It is copied when it cannot be moved, such as from another drive or
while another program reads it, when another file of the recipe is the same download, and when it has a second name: a step may have put a hard link of it into ``App``, and a program that
changes its own file would change the saved one too. Into a source it is always copied.

The writing is that of ``gupkg.engine.sourcefolder``, so nothing that is there is replaced, and a source follows the same rule as for
``pkg backup``. An entry of ``saved.toml`` is not replaced either. When the vendor offers another file at an address, the new one gets a name
that is free, and its entry comes last, which is the one that counts.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..catalog.local import DATA_DIR_NAME
from ..catalog.stores import write_index
from ..core import write_bytes_atomic
from ..model.manifest import Manifest
from ..model.scope import Scope
from ..model.settings import KEEP_NONE, KEEP_ROOT
from ..model.version import SAVED_NAME, SRC_NAME
from ..payload import RawFile, SavedFile, add_notes, clash, drop_empty_src, extra_files, files_in, name_in_src, read_saved
from ..report.events import Step, Warning, emit
from ..services.http import Download
from ..services.workfolder import remove_work
from ..system.diskflush import flush
from .context import Engine, require_work_folder
from .packed import PackError
from .portable import scratch_name
from .sourcefolder import NewFile, add_files, find_present, write_version

if TYPE_CHECKING:
    from .appbuild import Populated


def keep_downloads(
    engine: Engine, scope: Scope, name: str, version: str, folder: Path, manifest: Manifest, populated: Populated,
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Put the downloads of a version that was just made to the place in ``install.keep_sources``, with their notes.

    Parameters
    ----------
    engine : Engine
        The machine.
    scope : Scope
        The scope of the run, with its settings and sources.
    name, version : str
        The package and the version.
    folder : Path
        The version folder in the root.
    manifest : Manifest
        Its recipe.
    populated : Populated
        What made ``App``, with the downloads.

    Returns
    -------
    tuple
        ``{"kept": ...}`` for the details of the result, empty when nothing is to be kept, and a warning for each file that was not kept.
    """
    place = scope.settings["install.keep_sources"]
    # gupkg takes its own versions only from its own recipe, so a kept file of it would never be used.
    if place.casefold() == KEEP_NONE or name.casefold() == "gupkg" or (populated.place is not None and populated.place.kind == "archive"):
        return {}, ()
    in_root, kept, warnings = place.casefold() == KEEP_ROOT, [], []
    target = folder
    try:
        source = _source_folder(scope, place) if populated.downloads and not in_root else None
        if source is not None:
            target = source / name.rsplit("/", 1)[-1] / version
        files = _to_keep(folder, target, manifest, populated.downloads, warnings)

        # In a folder that is there each file is added by itself, so one that cannot be kept does not stop the others.
        for batch in [[item] for item in files] if os.path.lexists(target) else [files] if files else []:
            try:
                if source is None:
                    _add_to_root(engine, folder, batch[0], [item.path for item in files].count(batch[0].path) > 1)
                else:
                    write_version(engine, scope, source, name, folder, version, batch)
                kept += [item.file for item in batch]
            except Exception as error:  # noqa: BLE001 - whatever it is, the program is installed
                warnings.append(f"{', '.join(item.file for item in batch)} was not kept: {error}")
    except Exception as error:  # noqa: BLE001 - as above
        warnings.append(f"{', '.join(download.filename for _, download in populated.downloads)} was not kept: {error}")
    if kept and not in_root:
        # Notes for the day when the drive is unplugged; without them the files are kept all the same.
        with suppress(OSError):
            write_index(scope)

    warnings = [f"{name} {version}: {text}" for text in warnings]
    for text in warnings:
        emit(Warning(text))
    if kept:
        emit(Step(f"kept {', '.join(kept)} in {target / SRC_NAME}", "ok"))
    if without := _not_ours(manifest):
        emit(Step(without, "info"))
    details = {"place": place, "folder": str(target), "files": kept, "not_kept": [*warnings, *([without] if without else [])]}
    return {"kept": details}, tuple(warnings)


# --- supporting helpers ---


def _source_folder(scope: Scope, name: str) -> Path:
    """Return the folder of the source that the setting names."""
    found = next((store for store, known in scope.store_names if known.casefold() == name.casefold()), None)
    if found is None:
        raise PackError(f"install.keep_sources names {name}, and there is no such local source. Choose another place: gupkg settings set install.keep_sources root")
    return found


def _to_keep(folder: Path, target: Path, manifest: Manifest, downloads: Sequence[tuple[RawFile, Download]], warnings: list[str]) -> list[NewFile]:
    """Return the downloads with their names in ``src`` of *target*; one that would not be used from there goes into *warnings*.

    *folder* is the version folder in the root, which is asked before every source.
    """
    src, files = target / SRC_NAME, []
    notes = read_saved(src)[0] if (src / SAVED_NAME).is_file() else ()
    taken = [raw.file for raw in extra_files(manifest.source)]
    for raw, download in downloads:
        # One that is there keeps its name. A name that an entry gives to other contents is not free, whether its file is there or not.
        found = next((item.path for item in files_in(target, raw) if not item.refused and item.sha256 == download.sha256), None)
        others = [note.file for note in notes if note.sha256 != download.sha256]
        file = found.relative_to(src).as_posix() if found is not None else name_in_src(raw, download.filename, (*taken, *others))
        if raw.sha256 not in (None, download.sha256):
            warnings.append(f"{file} was not kept: the vendor packed it again, and a copy is used only with the SHA-256 in pkg.toml")
            continue
        first = next((item for item in files_in(folder, raw) if not item.refused), None) if folder != target else None
        if first is not None and first.sha256 != download.sha256:
            warnings.append(f"{file} is kept in {src}, but {first.path}, an older download, is asked first; move that away to use the new one")
        note = SavedFile(file, download.filename, raw.url, download.sha256)
        # A file that the recipe names is found by its name, so an old entry that says something else does no harm.
        files.append(NewFile(file, download.path, download.sha256, None if raw.file is not None and clash(src, [note]) else note))
        taken.append(file)
    return files


def _add_to_root(engine: Engine, folder: Path, item: NewFile, shared: bool) -> None:
    """Move a download into the ``src`` of a version in the root, or copy it when it is *shared* or cannot be moved.

    A copy is finished in the work folder of the package, where ``cleanup`` finds leftovers.
    """
    files, src = [item], folder / SRC_NAME
    present, _ = find_present(folder, files)
    saved = src / SAVED_NAME
    before = saved.read_bytes() if saved.is_file() else None
    try:
        if not present and not shared and item.path.stat().st_nlink == 1:
            # The note comes first: without one nobody would find a moved file after a stop, and a note without its file does no harm.
            (src / item.file).parent.mkdir(parents=True, exist_ok=True)
            add_notes(src, [item.note] if item.note is not None else [])
            try:
                flush(item.path)
                os.rename(item.path, src / item.file)  # On Windows this never replaces a file.
            except OSError:
                pass  # On another drive, or another program reads it: a copy is possible all the same.
            else:
                # What the cache noted about the download is of no use without it.
                with suppress(OSError):
                    item.path.with_suffix(".meta.json").unlink(missing_ok=True)
                return
        work = require_work_folder(engine, folder.parent / DATA_DIR_NAME / "work") / scratch_name("keep")
        work.mkdir()
        try:
            add_files(folder, files, work, present=present)
        finally:
            remove_work(work)
    except Exception:
        # The file is not there, so its note goes too.
        if before is not None and saved.read_bytes() != before:
            write_bytes_atomic(saved, before)
        elif before is None and not (src / item.file).exists():
            saved.unlink(missing_ok=True)
        drop_empty_src(folder)
        raise


def _not_ours(manifest: Manifest) -> str:
    """Return the sentence about what gupkg did not download itself, or an empty text."""
    hooks = manifest.referenced_hooks()
    parts = [*(["a Git checkout"] if manifest.source.kind == "git" else []), *([f"what {', '.join(hooks)} downloads by itself"] if hooks else [])]
    return f"{' and '.join(parts)} is not kept; `gupkg pkg pack` keeps the finished program" if parts else ""
