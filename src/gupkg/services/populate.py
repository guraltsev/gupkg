"""Turn a downloaded artifact into a prepared ``App``: unpack, then run ``[[prepare]]``.

This is the part of the built-in download script that issue 026 owns. Downloading and
verifying the artifact (issue 027) and activating the result (issue 028) happen around it:
the caller passes the verified file and a destination that does not exist yet, and gets
back either a complete ``App`` or nothing. A custom populate script (decision D27) does its
own work; the caller then runs the package's steps on its result with ``prepare_app``.

Usage and API
-------------
``populate_app(system, manifest, artifact, destination, context=...)`` unpacks the artifact
of a pinned version's ``[source]`` and runs its ``[[prepare]]`` steps. ``populate_git`` does
the same for a ``git`` source. ``prepare_app(manifest, app, context)`` runs only the steps.
``run_custom_populate(context, script)`` runs a version's own populate script (decision D27): a
Python hook gets the context object, any other script gets it as JSON on standard input.

Implementation Approach
-----------------------
Unpacking is atomic (``gupkg.services.unpack``). The prepare steps then run on the
finished folder, and if one fails the folder is deleted again, so the destination exists
only when every step succeeded.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

from ..model.checksum import ChecksumError
from ..model.manifest import Manifest
from ..report.events import subprocess_lines
from ..model.scope import Scope
from ..system.port import Mode, System
from .artifact import ArchiveNotFound
from .hooks import HookContext, HookError, ScriptFailed, call_populate, load_hook, require_trusted_code
from .http import HttpError
from .prepare import run_prepare
from .safepath import UnsafePath, confine, remove_tree
from .unpack import Limits, UnpackError, UnpackReport, plan_from_source, unpack_artifact, unpack_git


def populate_app(
    system: System,
    manifest: Manifest,
    artifact: Path,
    destination: Path,
    *,
    context: HookContext | None = None,
    filename: str | None = None,
    seven_zip: Path | None = None,
    limits: Limits = Limits(),
) -> UnpackReport:
    """Unpack *artifact* as ``manifest.source`` describes and run ``manifest.prepare``.

    Parameters
    ----------
    system : System
        The boundary that runs 7-Zip.
    manifest : Manifest
        A pinned version's manifest (no templates left).
    artifact : Path
        The verified download.
    destination : Path
        The ``App`` folder to create; it must not exist.
    context : HookContext, optional
        Needed only when a ``[[prepare]]`` step is a ``module``.
    filename : str, optional
        The published file name of the artifact.
    seven_zip : Path, optional
        The 7-Zip executable.
    limits : Limits
        Bounds on the unpacked size.

    Returns
    -------
    UnpackReport
        What the unpack produced.

    Raises
    ------
    UnpackError
        If the unpack fails.
    PrepareError
        If a prepare step fails; the destination is removed.
    """
    report = unpack_artifact(
        system, artifact, destination, plan_from_source(manifest.source),
        filename=filename, seven_zip=seven_zip, limits=limits,
    )
    prepare_app(manifest, destination, context)
    return report


def populate_git(
    scope: Scope, manifest: Manifest, destination: Path, *,
    context: HookContext | None = None, limits: Limits = Limits(),
) -> UnpackReport:
    """Check out a ``git`` source into *destination* and run ``manifest.prepare``.

    Parameters
    ----------
    scope : Scope
        The run's scope; its system boundary and mode run ``git``.
    manifest : Manifest
        A pinned version's manifest whose source is a ``git`` source.
    destination : Path
        The ``App`` folder to create; it must not exist.
    context : HookContext, optional
        Needed only when a ``[[prepare]]`` step is a ``module``.
    limits : Limits
        Bounds on the checked-out size.

    Returns
    -------
    UnpackReport
        What the checkout produced.

    Raises
    ------
    UnpackError
        If ``git`` fails or the pinned commit is not what the repository serves.
    PrepareError
        If a prepare step fails; the destination is removed.
    """
    # Check out the pinned commit (or ref), then apply the declarative prepare steps.
    source = manifest.source
    git = source.git
    report = unpack_git(
        scope.system, scope.mode, source.download_url or "", git.ref if git else None, git.commit if git else None,
        destination, plan_from_source(source), limits=limits,
    )
    prepare_app(manifest, destination, context)
    return report


def run_custom_populate(
    context: HookContext, script: str, timeout: float | None = 3600, entry: Callable[[ModuleType, HookContext], None] = call_populate,
) -> None:
    """Run the populate script *script* of a version directory with *context*.

    A ``.py`` script is a hook module whose ``populate(ctx)`` receives the context object. Any
    other script (``.ps1``, ``.cmd``, ``.bat`` or an executable) is started through
    ``System.run`` in the version directory and receives ``context.to_json()`` on standard
    input; its output lines are reported as events. Either way the script fills
    ``context.paths.app`` itself, and may use the shared HTTP client (decision D28).

    Parameters
    ----------
    context : HookContext
        The context whose ``paths.version_root`` holds the script.
    script : str
        The manifest's ``[source] script``, a path below ``pkg.local``.
    timeout : float, optional
        Seconds a non-Python script may run.
    entry : callable
        Runs the entry point of a Python script; ``call_cleanup`` makes this the cleanup after a vendor installer.

    Raises
    ------
    ScriptFailed
        If the script is missing, outside the version directory or behind a link, exits
        with a non-zero status, or passes on a failure of the services of gupkg, such as a download.
    """
    try:
        _run_script(context, script, timeout, entry)
    except HookError as error:
        raise ScriptFailed(str(error)) from error
    except (ArchiveNotFound, ChecksumError, HttpError, UnpackError) as error:
        raise ScriptFailed(f"{script} failed: {error}") from error


def _run_script(context: HookContext, script: str, timeout: float | None, entry: Callable[[ModuleType, HookContext], None]) -> None:
    """Run a script as ``run_custom_populate`` says; a failure of a service that it used is raised as it is."""
    # A Python script is a hook module; its ``populate(ctx)`` receives the context object.
    root = context.paths.version_root
    if script.lower().endswith(".py"):
        entry(load_hook(root, script, context.scope, forbid_track=True), context)
        return
    # Any other script must exist inside the version directory and, in system mode, be admin-only.
    require_trusted_code(context.scope, root)
    try:
        path = confine(root, script)
    except UnsafePath as error:
        raise HookError(f"{script}: {error}") from error
    if not path.is_file():
        raise HookError(f"{script} does not exist")
    require_trusted_code(context.scope, root, path)
    # Start the script with the context as JSON on standard input and report its output lines.
    command = [str(path)]
    # In system mode the temporary files of the script are not where every program of the user can exchange them.
    temp = {name: value for name, value in context.environment().items() if name in ("TEMP", "TMP")} if context.scope.mode is Mode.SYSTEM and context.paths.work is not None else {}
    result = context.system.run(
        command, cwd=root, env={**os.environ, **temp} if temp else None, input_text=context.to_json(), on_line=subprocess_lines(command), timeout=timeout
    )
    if result.returncode != 0:
        raise HookError(f"{script} exited with status {result.returncode}")


def prepare_app(manifest: Manifest, app: Path, context: HookContext | None = None) -> None:
    """Run the ``[[prepare]]`` steps of *manifest* on *app*, deleting *app* if a step fails.

    Parameters
    ----------
    manifest : Manifest
        The manifest whose ``prepare`` steps run.
    app : Path
        The staged ``App`` folder.
    context : HookContext, optional
        Needed only when a step is a ``module``.

    Raises
    ------
    PrepareError
        If a step fails; *app* has been removed first. Any other exception is re-raised
        unchanged after the same cleanup.
    """
    # Remove the half-prepared tree on any failure, so the destination exists only on success.
    try:
        run_prepare(manifest.prepare, app, context)
    except Exception:
        remove_tree(app)
        raise
