"""Load package hooks (hook API 2) and give them one typed context.

A hook is a Python module below a package's ``pkg.local`` folder that declares
``PKG_MODULE_API = 2`` and defines one entry point: ``track(ctx)`` (in a tracker, returns
a ``TrackResult``), ``unpack(ctx)``, ``prepare(ctx)`` or ``populate(ctx)``. Every entry
point receives a ``HookContext`` that carries the package and version, the ``System``
boundary, the shared HTTP client, the paths of the work in progress, and a reporter.
Hooks are trusted code: Python cannot sandbox them, so a version-directory hook may use
the network (decision D28); only update discovery is forbidden there, and validation
(``gupkg.pkgcheck``) enforces that. A hook that declares another API version is rejected
like any other invalid hook.

Usage and API
-------------
``load_hook(root, "pkg.local/name.py", scope)`` imports a hook and checks its API version; in system
mode it first refuses a folder that is not admin-only (``require_trusted_code``).
``call_track``, ``call_unpack``, ``call_prepare``, ``call_populate`` and ``call_cleanup`` run an entry point
and check what it returns. ``HookContext.to_json()`` is the document a non-Python populate
script receives on standard input. ``gupkg.hooklib`` re-exports the helpers hooks use.

Implementation Approach
-----------------------
The module is loaded under a unique name with bytecode writing disabled and its sibling
modules importable, then removed from ``sys.modules``, so one hook's imports never leak
into another's. The path is confined to ``pkg.local`` after resolving links. Progress and
messages go through the event reporter, never to standard output.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

from ..extractors import find_7z
from ..model.manifest import LOCAL_DIR, TrackResult
from ..report.events import Step, Warning, emit, subprocess_lines
from ..model.scope import Scope
from ..selfmgmt.elevation import UntrustedLocationError
from ..system.port import Mode, System, program_environment, run_checked
from .http import HttpClient
from .safepath import UnsafePath, confine

# The hook API version that a hook must declare and that ``HookContext.api`` reports.
PKG_MODULE_API = 2


class HookError(RuntimeError):
    """Report a hook that cannot be loaded, declares the wrong API, or returns something invalid."""


class ScriptFailed(HookError):
    """Report a script of the package that failed. It may have changed the machine, so nothing else is tried after it."""


class HookReporter:
    """Let a hook report what it does through the run's event stream.

    Methods
    -------
    step
        Report one detail line to the run's event stream.
    warning
        Report a problem that does not stop the work.
    """

    def step(self, text: str, kind: str = "info") -> None:
        """Report one detail line to the run's event stream.

        Parameters
        ----------
        text : str
            The line to show.
        kind : str, default="info"
            One of ``info``, ``ok``, ``add`` or ``remove``.
        """
        emit(Step(str(text), kind))

    def warning(self, text: str) -> None:
        """Report a problem that does not stop the work.

        Parameters
        ----------
        text : str
            The warning to show.
        """
        emit(Warning(str(text)))


@dataclass(frozen=True)
class HookPaths:
    """The folders and files a hook may work with.

    Attributes
    ----------
    package_root : Path
        The package's folder.
    version_root : Path
        The version directory (or ``_check_updates``) that holds ``pkg.toml`` and ``pkg.local``.
    app : Path or None
        The staged ``App`` folder an ``unpack``, ``prepare`` or ``populate`` hook fills or changes.
    artifact : Path or None
        The downloaded file, for an ``unpack`` hook.
    work : Path or None
        A scratch folder that is deleted after the run.
    cache : Path or None
        The download cache folder.
    files : mapping of str to Path
        The files of ``[[source.extra]]`` by their names there. They are where the user has them, or in the work folder for a download, and
        Windows refuses to change, rename or delete them while the hook runs.
    """

    package_root: Path
    version_root: Path
    app: Path | None = None
    artifact: Path | None = None
    work: Path | None = None
    cache: Path | None = None
    files: Mapping[str, Path] = field(default_factory=dict)


@dataclass(frozen=True)
class HookContext:
    """Everything a hook entry point receives.

    Methods
    -------
    run
        Run a child process that must succeed and return its stripped standard output.
    seven_zip
        Return the bundled 7-Zip executable (or a system one when the bundle lacks it).
    environment
        Return the environment for a child process, with a temporary folder of its own.
    unpack
        Unpack an archive or an Inno Setup installer into a folder below ``App`` or the work folder.
    to_json
        Return the context as the JSON document a non-Python populate script reads on standard input.

    Attributes
    ----------
    package : str
        The package name.
    version : str or None
        The version being processed; ``None`` in a tracker.
    system : System
        The side-effect boundary; run child processes through ``run`` or ``system.run``.
    scope : Scope
        The run's scope: in system mode a hook is loaded only from an admin-only folder.
    http : HttpClient
        The shared HTTP client: gupkg's User-Agent, timeout, retry and token policy.
    paths : HookPaths
        Where the hook may read and write.
    options : mapping
        Free-form values from the manifest (the ``[track]`` options, for a track hook).
    captures : mapping
        The named values found so far (the version and the provider captures).
    reporter : HookReporter
        Reports messages and warnings to the run's events.
    unpacker : callable, optional
        What ``unpack`` does; ``None`` where no ``App`` is made, as in a tracker.
    files : mapping of str to Path
        Return the files of ``[[source.extra]]``, by their names in the recipe.
    api : int
        Return the hook API version this context implements.
    """

    package: str
    version: str | None
    system: System
    scope: Scope
    http: HttpClient
    paths: HookPaths
    options: Mapping[str, Any] = field(default_factory=dict)
    captures: Mapping[str, str] = field(default_factory=dict)
    reporter: HookReporter = field(default_factory=HookReporter)
    unpacker: Callable[[str | Path, str | Path], Path] | None = None

    @property
    def files(self) -> Mapping[str, Path]:
        """Return the files of ``[[source.extra]]``, by their names in the recipe."""
        return self.paths.files

    @property
    def api(self) -> int:
        """Return the hook API version this context implements."""
        return PKG_MODULE_API

    def run(self, argv: Sequence[Any], cwd: Path | None = None, env: Mapping[str, str] | None = None,
            timeout: float | None = None) -> str:
        """Run a child process that must succeed and return its stripped standard output.

        Its output lines are reported as events.

        Parameters
        ----------
        argv : sequence
            The program and its arguments; each part is converted with ``str``.
        cwd : Path, optional
            The working directory of the child process.
        env : mapping, optional
            The environment of the child process; the one of gupkg when omitted. Take it from ``environment``.
        timeout : float, optional
            Seconds after which the process is stopped.

        Returns
        -------
        str
            The stripped standard output.

        Raises
        ------
        ProcessFailed
            If the process exits with a non-zero status.
        """
        command = [str(part) for part in argv]
        return run_checked(self.system, command, cwd=cwd, env=env, on_line=subprocess_lines(command), timeout=timeout)

    def environment(self, **variables: str) -> dict[str, str]:
        """Return the environment for a child process, with ``TEMP`` and ``TMP`` in the work folder.

        Programs run code from their temporary files, and every program of the user can write into the usual folder. In an
        administrator run nothing of the user's environment is in it: only the folders of Windows, and of ``PATH`` those that only
        administrators can change.

        Parameters
        ----------
        **variables : str
            Variables to add.

        Returns
        -------
        dict of str to str
            The whole environment, for ``run`` and ``system.run``.

        Raises
        ------
        HookError
            If this hook has no work folder.
        """
        if self.paths.work is None:
            raise HookError("ctx.environment needs a work folder, which this hook does not have")
        temp = self.paths.work / "temp"
        temp.mkdir(exist_ok=True)
        if self.scope.mode is Mode.SYSTEM:
            return {**program_environment(self.system, Mode.SYSTEM, temp), **variables}
        return {**os.environ, "TEMP": str(temp), "TMP": str(temp), **variables}

    def unpack(self, file: str | Path, folder: str | Path = "") -> Path:
        """Unpack an archive or an Inno Setup installer into a folder, with the tools and the limits of gupkg; nothing of it runs.

        Parameters
        ----------
        file : str or Path
            The name of a file in ``files``, or the full path of any file.
        folder : str or Path
            A folder in ``paths.app`` or ``paths.work``, which is created when it is not there; a relative one is meant below
            ``paths.app``. What is in it stays, except for files of the same names, which are replaced.

        Returns
        -------
        Path
            The folder.

        Raises
        ------
        HookError
            If the folder is somewhere else or behind a link, there is no such file, it is no archive, or no ``App`` is being made.
        UnpackError, InstallerError
            If the file is damaged, unsafe or too large.
        """
        if self.unpacker is None:
            raise HookError("ctx.unpack is there only while an App is made")
        return self.unpacker(file, folder)

    def seven_zip(self) -> Path:
        """Return the bundled 7-Zip executable (or a system one when the bundle lacks it).

        Returns
        -------
        Path
            The path of ``7z.exe``.
        """
        return find_7z()

    def to_json(self) -> str:
        """Return the context as the JSON document a non-Python populate script reads on standard input.

        Returns
        -------
        str
            A JSON object with the API version, package, version, paths, the extra files by name, options and captures.
        """
        # Render paths as text (or null) so the document is plain JSON.
        paths = {name: (str(value) if value is not None else None) for name, value in vars(self.paths).items() if name != "files"}
        return json.dumps(
            {"api": self.api, "package": self.package, "version": self.version, "paths": paths,
             "files": {name: str(path) for name, path in self.files.items()},
             "options": _jsonable(self.options), "captures": dict(self.captures)},
            sort_keys=True,
        )


def require_trusted_code(scope: Scope, root: Path, script: Path | None = None) -> None:
    """Refuse to run package code from *root* in system mode unless only administrators can change it.

    An elevated gupkg runs no code that a standard user can modify (decision D19). The check
    fails closed: when the run is elevated (or marked so), nothing is imported or started unless
    *root*, its ``pkg.local`` folder and, when *script* is given, every folder between the script
    and *root* and the script file itself are admin-only (a file moved into an admin-only folder
    keeps its own user-writable permissions, so the file is judged too). A user-mode run is not
    restricted: the code is the user's own. Call it once with the version directory before any
    file is read, and again with *script* once its path is known.

    Parameters
    ----------
    scope : Scope
        The run's scope; it decides whether the check applies and judges each place.
    root : Path
        The version directory that owns ``pkg.local``.
    script : Path, optional
        The hook file, once known; it and every folder between it and *root* are judged too.

    Raises
    ------
    HookError
        In system mode, if any of those paths is not admin-only or cannot be judged.
    """
    # Collect every place whose permissions decide whether the code can be trusted.
    places = [Path(root), Path(root) / LOCAL_DIR]
    if script is not None:
        script = Path(script)
        folders = [parent for parent in script.parents if _is_below(parent, Path(root))]
        places += [*reversed(folders), script]
    # Judge each place; the scope itself ignores them in user mode.
    for place in places:
        try:
            scope.require_trusted(place, "package code")
        except UntrustedLocationError as error:
            raise HookError(f"Refusing to run code from {place} in an elevated run: {error}") from error


def load_hook(root: Path, reference: str, scope: Scope, *, forbid_track: bool = False) -> ModuleType:
    """Import the hook module *reference* (``pkg.local/name.py``) found below *root*.

    Parameters
    ----------
    root : Path
        The version directory or tracker directory that owns ``pkg.local``.
    reference : str
        The module path relative to *root*; it must be a ``.py`` file below ``pkg.local``.
    scope : Scope
        The run's scope; in system mode an untrusted folder is refused before anything is imported.
    forbid_track : bool, default=False
        Refuse a module that exposes a name ``track`` once it is loaded. A version directory's hooks have no
        update discovery (design 9.3); the static scan of ``gupkg.pkgcheck`` cannot see a name that is built at
        run time, this check can.

    Returns
    -------
    ModuleType
        The executed module, which declares ``PKG_MODULE_API = 2``.

    Raises
    ------
    HookError
        If the folder is untrusted in system mode, the path leaves ``pkg.local`` or crosses a
        link, the file is missing, its top-level code raises anything, or it declares another API
        version.
    """
    # Validate the reference and confine it to ``pkg.local`` after resolving links, before any import.
    require_trusted_code(scope, Path(root))
    normal = reference.replace("\\", "/")
    if not normal.startswith(f"{LOCAL_DIR}/") or not normal.lower().endswith(".py"):
        raise HookError(f"{reference} must be a .py file below {LOCAL_DIR}/")
    try:
        path = confine(Path(root), normal)
    except UnsafePath as error:
        raise HookError(f"{reference}: {error}") from error
    # Compare real paths so a link cannot lead out of ``pkg.local``.
    local = Path(os.path.realpath(Path(root) / LOCAL_DIR))
    real = Path(os.path.realpath(path))
    try:
        inside = os.path.commonpath([os.path.normcase(local), os.path.normcase(real)]) == os.path.normcase(local)
    except ValueError:  # another drive
        inside = False
    if not path.is_file() or not inside:
        raise HookError(f"{reference} does not exist inside {LOCAL_DIR}")
    require_trusted_code(scope, Path(root), path)

    # A unique name per file revision keeps unrelated hooks from sharing import state.
    name = "_gupkg_hook_" + hashlib.sha256(f"{real}{real.stat().st_mtime_ns}".encode()).hexdigest()[:16]
    # Build the module spec so sibling modules in ``pkg.local`` are importable.
    spec = importlib.util.spec_from_file_location(name, real, submodule_search_locations=[str(local)])
    if spec is None or spec.loader is None:
        raise HookError(f"Cannot load {reference}")
    # Execute the hook's top-level code without writing bytecode, turning any failure into a
    # HookError, then drop everything it imported from ``sys.modules``.
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.modules[name] = module
    try:
        sys.dont_write_bytecode = True
        spec.loader.exec_module(module)
    # Report an unavailable import with the hook rules; let Ctrl+C through; wrap any other failure.
    except ImportError as error:
        raise HookError(
            f"{reference} cannot import {error.name or error!s}; hooks may import only the standard "
            f"library, what the gupkg bundle ships, and modules in their own {LOCAL_DIR} folder"
        ) from error
    except KeyboardInterrupt:
        raise
    except BaseException as error:  # noqa: BLE001 - a hook's import-time code may fail, or call sys.exit(), in any way
        raise HookError(f"{reference} failed while loading: {type(error).__name__}: {error}") from error
    # Restore the bytecode setting and forget the hook's modules whatever happened.
    finally:
        sys.dont_write_bytecode = previous
        for imported in list(sys.modules):
            if imported == name or imported.startswith(name + "."):
                sys.modules.pop(imported, None)
    # Check the declared API version and, for a version directory, that no tracker entry point exists.
    if getattr(module, "PKG_MODULE_API", None) != PKG_MODULE_API:
        raise HookError(f"{reference} must declare PKG_MODULE_API = {PKG_MODULE_API}")
    if forbid_track and hasattr(module, "track"):
        raise HookError(f"{reference} exposes track: a version directory has no update discovery; it lives only in _check_updates")
    return module


def call_track(module: ModuleType, context: HookContext) -> TrackResult:
    """Run ``track(ctx)`` and return its ``TrackResult``.

    Parameters
    ----------
    module : ModuleType
        A module returned by ``load_hook``.
    context : HookContext
        The context passed to the entry point.

    Returns
    -------
    TrackResult
        What the hook returned.

    Raises
    ------
    HookError
        If the module has no ``track`` function or it returns anything but a ``TrackResult``.
    """
    result = _call(module, "track", context)
    if not isinstance(result, TrackResult):
        raise HookError(f"track(ctx) must return a TrackResult, not {type(result).__name__}")
    return result


def call_unpack(module: ModuleType, context: HookContext) -> None:
    """Run ``unpack(ctx)``, which fills ``ctx.paths.app`` from ``ctx.paths.artifact``.

    Parameters
    ----------
    module : ModuleType
        A module returned by ``load_hook``.
    context : HookContext
        The context passed to the entry point.

    Raises
    ------
    HookError
        If the module has no ``unpack`` function, or it calls ``sys.exit``.
    """
    _call(module, "unpack", context)


def call_prepare(module: ModuleType, context: HookContext) -> None:
    """Run ``prepare(ctx)``, which adjusts the staged ``ctx.paths.app``.

    Parameters
    ----------
    module : ModuleType
        A module returned by ``load_hook``.
    context : HookContext
        The context passed to the entry point.

    Raises
    ------
    HookError
        If the module has no ``prepare`` function, or it calls ``sys.exit``.
    """
    _call(module, "prepare", context)


def call_populate(module: ModuleType, context: HookContext) -> None:
    """Run ``populate(ctx)``, a custom populate script that fills ``ctx.paths.app`` by itself.

    Parameters
    ----------
    module : ModuleType
        A module returned by ``load_hook``.
    context : HookContext
        The context passed to the entry point.

    Raises
    ------
    HookError
        If the module has no ``populate`` function, or it calls ``sys.exit``.
    """
    _call(module, "populate", context)


def call_cleanup(module: ModuleType, context: HookContext) -> None:
    """Run ``cleanup(ctx)``, which undoes what a vendor installer changed; ``ctx.options`` has ``succeeded`` and ``changes``.

    Parameters
    ----------
    module : ModuleType
        A module returned by ``load_hook``.
    context : HookContext
        The context passed to the entry point.

    Raises
    ------
    HookError
        If the module has no ``cleanup`` function, or it calls ``sys.exit``.
    """
    _call(module, "cleanup", context)


# --- supporting helpers ---


def _is_below(path: Path, root: Path) -> bool:
    """Return whether *path* is *root* or inside it (by name, no file system access)."""
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _call(module: ModuleType, name: str, context: HookContext) -> Any:
    """Run the entry point *name*; a ``sys.exit`` inside it is a ``HookError`` (it would end gupkg itself)."""
    try:
        return _entry(module, name)(context)
    except SystemExit as error:
        raise HookError(f"{name}(ctx) called sys.exit({error.code!r})") from error


def _entry(module: ModuleType, name: str):
    """Return the callable entry point *name* of *module*."""
    function = getattr(module, name, None)
    if not callable(function):
        raise HookError(f"The hook does not define {name}(ctx)")
    return function


def _jsonable(value: Any) -> Any:
    """Return *value* with paths and other objects turned into JSON-safe text."""
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)
