"""Build the one ``Scope`` of a gupkg run at process start (issue 035, design sections 6.1, 6.2 and 12).

The mode of a run is the mode of its token: an elevated process runs in system mode, every other process in user mode
(owner answer Q10: a machine where every process is elevated has only system mode, and there is no ``--user`` override).
Nothing selects a mode after this point; every subsystem receives the ``Scope`` that ``build_scope`` returns.

Usage and API
-------------
``build_scope(system=..., env=..., location=..., root_option=..., settings_path=..., targets=..., read_text=...)`` returns the frozen
``gupkg.model.scope.Scope``; ``build_scope_and_layers`` also returns the report of each settings layer. It raises ``ModeRefused`` (exit code 2) when an elevated gupkg runs from a tree that standard
users can change, and ``gupkg.model.settings.SettingsError`` when a settings layer or ``--root`` is unusable.

Implementation Approach
-----------------------
An elevated run judges its own gupkg tree first and reads nothing before that, so a user-writable gupkg never lets
a file that a standard user can change decide anything for an administrator. Then the root comes from
``--root``, else from the root that the run's path targets stand in, else from the rest of the chain of
``gupkg.settingsload.resolve_root`` (it differs per mode), and the settings from
``gupkg.settingsload.load_mode_settings``. This is the one place that asks whether the process is elevated.

See Also
--------
gupkg.model.scope : the ``Scope`` data and the mode check of a package.
gupkg.settingsload : the root fallback chain and the settings layers.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from .catalog.catalog import CatalogError, parse_selector
from .catalog.local import canonical_path, root_of_path
from .model.scope import DefaultFolders, ModeRefused, Scope, make_scope
from .selfmgmt.location import RunningGupkg
from .settingsload import (
    SOURCE_TARGET,
    LayerReport,
    RootChoice,
    load_mode_settings,
    read_root_layers,
    read_text_file,
    resolve_root,
)
from .system.port import Mode, System, is_elevated_run

# Refusal text shared by every check that finds an elevated gupkg running from a tree users can change.
NOT_ADMIN_ONLY_REFUSAL = (
    "an elevated gupkg must be installed in an admin-only root; run the system gupkg. On a machine where every process is "
    "elevated (UAC off, a CI runner) gupkg has only system mode, so it must be the admin-only system gupkg there too"
)


def process_mode(system: System) -> Mode:
    """Return the mode of this process, which is the only place that asks whether it is elevated.

    Parameters
    ----------
    system : System
        The machine boundary that reports elevation.

    Returns
    -------
    Mode
        ``Mode.SYSTEM`` when the token is elevated, else ``Mode.USER``.
    """
    return Mode.SYSTEM if is_elevated_run(system) else Mode.USER


def default_folders(system: System, mode: Mode) -> DefaultFolders | None:
    """Return the machine's own default Start Menu ``opt`` folder and ``bin`` folder for *mode*, or ``None``.

    Parameters
    ----------
    system : System
        The machine boundary that identifies the folders.
    mode : Mode
        The mode whose defaults are wanted.

    Returns
    -------
    DefaultFolders or None
        The defaults, or ``None`` when the machine does not identify them.

    Notes
    -----
    A mode whose folders the machine does not identify gives ``None``; the settings' ``%VAR%`` defaults then apply and
    fail with a message that names the missing variable.
    """
    try:
        found = system.scope_folders(mode)
    except ValueError:
        return None
    return DefaultFolders(found.shortcut_root, found.bin_dir)


def build_scope_and_layers(
    *,
    system: System,
    env: Mapping[str, str],
    location: RunningGupkg,
    root_option: Path | None = None,
    settings_path: Path | None = None,
    targets: Iterable[str] = (),
    read_text: Callable[[Path], str | None] = read_text_file,
    sandbox: Path | None = None,
) -> tuple[Scope, tuple[LayerReport, ...]]:
    """Build the scope of this process and return it with the report of every settings layer.

    Parameters
    ----------
    system : System
        The machine boundary: elevation, admin-only checks and the default folders.
    env : mapping of str to str
        The environment used to expand ``%NAME%`` in configured paths.
    location : RunningGupkg
        Where the running gupkg lives (its ``$App`` folder, version directory and root).
    root_option : Path, optional
        ``--root DIR``.
    settings_path : Path, optional
        ``--settings FILE``; refused in system mode.
    targets : iterable of str, optional
        The packages the run names. Without ``--root``, paths that all stand in one root select that root; targets in different roots are refused.
    read_text : callable, optional
        Returns a file's text, or ``None`` when it does not exist; tests record what is read.
    sandbox : Path, optional
        ``--sandbox DIR``: without a root on the command line the run works on the sandbox's own root (``resolve_root``).

    Returns
    -------
    tuple
        The frozen ``Scope`` every subsystem receives, and a ``LayerReport`` per settings layer (``settings path`` shows them).

    Raises
    ------
    ModeRefused
        If the process is elevated and the gupkg tree is not admin-only, or the targets stand in a root this mode may not use.
    gupkg.model.settings.SettingsError
        If a layer or ``--root`` is invalid, or ``--settings`` is given in system mode.
    ValueError
        If the targets are in different roots.
    """
    # An elevated run judges its own tree before reading any settings.
    mode = process_mode(system)
    if mode is Mode.SYSTEM:
        _require_admin_only_tree(location, system)

    # Read the settings layers that may name the root, then resolve the root through the mode's fallback chain.
    installed_root = location.root if location.kind == "installed" else None
    app_layer, cli_layer = read_root_layers(
        mode, app_dir=location.app_dir, settings_path=settings_path, system=system, read_text=read_text,
    )
    choice = resolve_root(
        mode, root_option=root_option, installed_root=installed_root, app_layer=app_layer, cli_layer=cli_layer,
        env=env, system=system, sandbox=sandbox,
    )
    if root_option is None:
        choice = _root_of_targets(targets, choice, mode, system) or choice

    # Load the full settings that belong to the chosen root.
    loaded = load_mode_settings(
        mode, choice.path, app_dir=location.app_dir, settings_path=settings_path, system=system, env=env, read_text=read_text,
    )
    # Freeze the result into the one Scope that every subsystem receives.
    scope = make_scope(mode, choice.path, choice.source, loaded.settings, env, defaults=default_folders(system, mode), system=system)
    return scope, loaded.layers


def build_scope(
    *,
    system: System,
    env: Mapping[str, str],
    location: RunningGupkg,
    root_option: Path | None = None,
    settings_path: Path | None = None,
    targets: Iterable[str] = (),
    read_text: Callable[[Path], str | None] = read_text_file,
    sandbox: Path | None = None,
) -> Scope:
    """Build the scope of this process: the mode of its token, its root and its settings.

    Parameters
    ----------
    system : System
        The machine boundary: elevation, admin-only checks and the default folders.
    env : mapping of str to str
        The environment used to expand ``%NAME%`` in configured paths.
    location : RunningGupkg
        Where the running gupkg lives.
    root_option : Path, optional
        ``--root DIR``.
    settings_path : Path, optional
        ``--settings FILE``; refused in system mode.
    targets : iterable of str, optional
        The packages the run names. Without ``--root``, paths that all stand in one root select that root; targets in different roots are refused.
    read_text : callable, optional
        Returns a file's text, or ``None`` when it does not exist.
    sandbox : Path, optional
        ``--sandbox DIR``: without a root on the command line the run works on the sandbox's own root (``resolve_root``).

    Returns
    -------
    Scope
        The frozen scope every subsystem receives.

    Raises
    ------
    ModeRefused
        If the process is elevated and the gupkg tree is not admin-only, or the targets stand in a root this mode may not use.
    gupkg.model.settings.SettingsError
        If a layer or ``--root`` is invalid, or ``--settings`` is given in system mode.
    ValueError
        If the targets are in different roots.

    See Also
    --------
    build_scope_and_layers : <function> The same build, which also returns the settings layer reports.
    """
    return build_scope_and_layers(
        system=system, env=env, location=location, root_option=root_option, settings_path=settings_path, targets=targets,
        read_text=read_text, sandbox=sandbox,
    )[0]


# --- supporting helpers ---


def _root_of_targets(targets: Iterable[str], chosen: RootChoice, mode: Mode, system: System) -> RootChoice | None:
    """Return the one root that every target stands in, or ``None`` when that is *chosen* already.

    A name and a path that stands in no root (a download, which ``install`` copies in) belong to *chosen*. Targets in different roots are
    refused, because a run works on one root. A root this mode may not use is refused, not passed over: ``install`` would otherwise copy the package into the run's own root.
    """
    # Note the root of every target, with the first target in it for the message.
    roots: dict[str, tuple[Path, str]] = {}
    for target in targets:
        try:
            selector = parse_selector(target)
        except CatalogError:
            return None
        root = (root_of_path(selector.path) if selector.path is not None else None) or chosen.path
        roots.setdefault(canonical_path(root), (root, target))
    if len(roots) > 1:
        places = "; ".join(f"{target} in {root}" for root, target in roots.values())
        raise ValueError(f"the targets are in different roots, and a run works on only one: {places}. Run gupkg once for each root")
    if not roots or canonical_path(chosen.path) in roots:
        return None
    [(root, target)] = roots.values()

    # A system run uses only an admin-only root and a user run only one that is not; a root that cannot be judged is not admin-only.
    try:
        admin_only = system.directory_untrusted_reason(root) is None
    except OSError:
        admin_only = False
    if admin_only is not (mode is Mode.SYSTEM):
        kind = "admin-only, so only an elevated run can use it" if admin_only else "not admin-only, so an elevated run cannot use it"
        raise ModeRefused(f"{target} is not inside this scope's root ({chosen.path}). It stands in the root {root}, which is {kind}")
    return RootChoice(root, SOURCE_TARGET)


def _require_admin_only_tree(location: RunningGupkg, system: System) -> None:
    """Refuse an elevated run whose gupkg tree is not admin-only.

    ``System.directory_untrusted_reason`` judges a folder and its ancestors, not what lies below it, so the entries an
    elevated process loads first are named one by one: the version directory, the root, the package folder, its ``python``
    runtime and the bundled ``site-packages``.
    """
    # Name every entry an elevated process loads first, because the judge looks only at a folder and its ancestors.
    package = location.package_dir
    folders = [folder for folder in (location.version_dir, location.root) if folder is not None] + [package]
    folders += [folder for folder in (package / "python", package / "python" / "Lib" / "site-packages") if folder.exists()]
    # Refuse at the first folder that standard users could change (or that cannot be judged).
    for folder in folders:
        try:
            reason = system.directory_untrusted_reason(folder)
        except OSError as error:
            reason = f"it could not be judged: {error}"
        if reason is not None:
            raise ModeRefused(f"{NOT_ADMIN_ONLY_REFUSAL} (this gupkg runs from {location.package_dir}; {folder} is not admin-only: {reason})")
