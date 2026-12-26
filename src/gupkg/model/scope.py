"""The scope of one gupkg run: its mode, its root and the machine folders it touches (design sections 6.1, 6.2 and 12).

A run has exactly one ``Scope``. The mode is the mode of the process token (an elevated run is ``system``, any other
run is ``user``), the root is found by ``gupkg.settingsload.resolve_root`` and the settings are loaded for that mode and
root only. Everything that works on a package (the catalog, the planner, the executor, the health check) receives the
``Scope`` and never selects a mode itself.

Usage and API
-------------
``build_scope`` (in ``gupkg.scope``) makes the ``Scope`` at process start. ``scope.package_dir(name)``,
``scope.package_log_dir(name)``, ``scope.package_data_dir(name)``, ``scope.data_dir``, ``scope.log_dir`` and
``scope.path_line()`` answer the questions the engine and the ``shell`` command have. ``check_supported(scope, supported)``
refuses a package whose ``modes`` lack the scope's mode. Failures are ``ModeRefused`` (exit code 2) and ``InputNeeded``
(exit code 5), which carry the message to print. This module performs no input or output.

Implementation Approach
-----------------------
``Scope`` is a frozen dataclass: nothing can change the mode or the root half way through a run. The folders come from
the settings (``[integration]``); a bin or Start Menu folder that no settings layer set takes the machine's own default
folder when the caller provides one (``DefaultFolders``), which keeps a sandbox off the real machine and is equal to
expanding the built-in ``%VAR%`` default on a real one. ``integrate = "none"`` is a property of the scope and holds in
both modes: shims go to ``<root>\\bin`` and neither the Start Menu nor the environment is touched.

See Also
--------
gupkg.scope : builds the scope of the running process.
gupkg.model.settings : the ``[roots]`` and ``[integration]`` tables the scope reads.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ..selfmgmt.elevation import UntrustedLocationError, untrusted_message
from ..system.port import Mode, System
from .manifest import PORTABLE
from .settings import LAYER_DEFAULTS, Settings, SettingsError, expand_env

# Exit codes of design 10.1 that mode handling can return.
EXIT_REFUSED = 2  # the install mode does not allow the operation
EXIT_NEEDS_INPUT = 5  # an answer was needed and could not be given

# Environment targets of a scope: the machine or the user environment of the registry, or none.
ENV_MACHINE = "HKLM"  # the machine environment (system mode)
ENV_USER = "HKCU"  # the user environment (user mode)

# Characters Windows does not allow in a folder name, which a package name must not contain.
_UNSAFE_PART = re.compile(r'[<>:"|?*\\]')

# The refusals of a package whose ``modes`` lack the scope's mode (issue 035, D55, owner answer Q12). ``<command> <name>`` is
# filled in by ``check_supported`` when the caller knows them.
SYSTEM_ONLY_REFUSAL = (
    'This package installs only system-wide. Run gupkg as administrator: use the Start Menu entry "gupkg manager '
    '(administrator)", or run in an administrator shell: gupkg <command> <name>'
)
# The refusal of a user-only package run in system mode.
USER_ONLY_REFUSAL = "This package installs only for a single user. Run gupkg without administrator rights."
# The refusal of a portable package run in system mode.
PORTABLE_REFUSAL = "This is a portable package: it installs only for a single user. Run gupkg without administrator rights."


class ModeRefused(ValueError):
    """Refuse an operation because of its install mode; the message says what to do instead."""

    exit_code = EXIT_REFUSED


class InputNeeded(ValueError):
    """Stop because an answer is needed that cannot be given (declined, or ``--no-input``); exit code 5."""

    exit_code = EXIT_NEEDS_INPUT


@dataclass(frozen=True)
class DefaultFolders:
    """The machine's own default Start Menu ``opt`` folder and ``bin`` folder for one mode.

    Attributes
    ----------
    start_menu : Path
        The default Start Menu ``opt`` folder.
    bin_dir : Path
        The default ``bin`` folder.
    """

    start_menu: Path
    bin_dir: Path


@dataclass(frozen=True)
class Scope:
    """Everything a subsystem needs to know about the one mode and root of a run.

    Methods
    -------
    require_trusted
        Refuse, in system mode, a *path* that standard users can change: the one trust check of an
        elevated run (T1, D19).
    source_name
        Return the name of a folder source.
    package_dir
        Return the package root of *name* in this scope's root.
    package_log_dir
        Return the log folder of one package, ``<root>\\<name>\\.gupkg\\logs`` (D26).
    package_data_dir
        Return ``<package>\\data``, where a portable package keeps its settings and state (design
        6.3).
    path_line
        Return the ``PATH`` line to use for a root that does not touch the environment, else
        ``None``.
    describe
        Return the text of the Resolve phase and the run log: ``<mode> root <path> (<source>)``.

    Attributes
    ----------
    mode : Mode
        ``Mode.SYSTEM`` or ``Mode.USER``: the mode of the process token.
    root : Path
        The root that holds the packages.
    root_source : str
        What named the root (``--root``, ``$App\\settings.toml``, ``built-in default`` ...), as printed in the Resolve phase.
    bin_dir : Path
        Where command shims go.
    start_menu : Path or None
        The Start Menu ``opt`` folder, or ``None`` when no shortcuts are created.
    env_target : str or None
        ``HKLM``, ``HKCU``, or ``None`` when the environment and ``PATH`` are not touched.
    integrate : str
        ``full`` or ``none`` (``[integration] integrate``); a property of the scope in both modes.
    settings : Settings
        The effective settings of this run, each value with the layer that set it.
    system : System, optional
        The machine boundary that ``require_trusted`` asks; not part of the scope's identity. A system-mode scope without
        one refuses every location, because it cannot judge it.
    stores : tuple of Path
        The folders that keep packed versions, in the order they are searched (the folder sources, or ``[store] paths``).
    offline_stores : tuple of Path
        The configured stores that could not be reached when the run started (``gupkg.catalog.stores.connect_stores``).
    store_names : tuple of (Path, str)
        The names of the folder sources; ``source_name`` looks one up.
    only_source : str or None
        The one source that this run may take new versions from (``--from``).
    """

    mode: Mode
    root: Path
    root_source: str
    bin_dir: Path
    start_menu: Path | None
    env_target: str | None
    integrate: str
    settings: Settings
    system: System | None = field(default=None, compare=False, repr=False)
    stores: tuple[Path, ...] = ()
    offline_stores: tuple[Path, ...] = ()
    store_names: tuple[tuple[Path, str], ...] = ()
    only_source: str | None = None

    def source_name(self, store: Path) -> str:
        """Return the name of the folder source at *store*.

        Parameters
        ----------
        store : Path
            One of ``stores`` or ``offline_stores``, or a folder that is no source.

        Returns
        -------
        str
            The name, or the path of a folder that has none.
        """
        return dict(self.store_names).get(store, str(store))

    def require_trusted(self, path: Path, what: str) -> None:
        """Refuse, in system mode, a *path* that standard users can change: the one trust check of an elevated run (T1, D19).

        In user mode this does nothing. In system mode an elevated process must not run code, read a cache or keep a lock
        in a place a standard user could have changed, so the location is judged before it is used.

        Parameters
        ----------
        path : Path
            The folder (or file) about to be trusted.
        what : str
            What it is, for the message (``"the work folder"``, ``"the hook folder"``).

        Raises
        ------
        gupkg.selfmgmt.elevation.UntrustedLocationError
            If the mode is ``system`` and *path* or one of its parents can be changed by anyone but administrators, or its
            permissions cannot be read.
        """
        # User mode trusts every location; system mode must be able to judge it.
        if self.mode is not Mode.SYSTEM:
            return
        if self.system is None:
            raise UntrustedLocationError(f"{what}: {path} cannot be judged, because this scope has no machine boundary")
        reason = self.system.directory_untrusted_reason(Path(path))
        if reason is not None:
            raise UntrustedLocationError(f"{what}: {untrusted_message(Path(path), reason)}")

    @property
    def data_dir(self) -> Path:
        """Return gupkg's data folder of the root, ``<root>\\.gupkg`` (settings, state, registry cache).

        Returns
        -------
        Path
            The data folder.
        """
        return self.root / ".gupkg"

    @property
    def log_dir(self) -> Path:
        """Return the root's log folder, ``<root>\\.gupkg\\logs``, which holds global run information only (D26).

        Returns
        -------
        Path
            The log folder.
        """
        return self.data_dir / "logs"

    def package_dir(self, name: str) -> Path:
        """Return the package root of *name* in this scope's root.

        Parameters
        ----------
        name : str
            The package name; folders are joined by ``/``.

        Returns
        -------
        Path
            The package folder inside the root.

        Raises
        ------
        ValueError
            If a part of *name* (folders are joined by ``/``) is empty, ``.`` or ``..``, or holds a path
            separator, a drive colon or another character Windows does not allow in a name.
        """
        # Reject any part that could leave the root or is not a valid Windows folder name.
        parts = name.split("/")
        for part in parts:
            if part in ("", ".", "..") or _UNSAFE_PART.search(part) or part != part.rstrip(" ."):
                raise ValueError(f"'{name}' is not a safe package name: it would leave the root or is not a valid folder name")
        return self.root.joinpath(*parts)

    def package_log_dir(self, name: str) -> Path:
        """Return the log folder of one package, ``<root>\\<name>\\.gupkg\\logs`` (D26).

        Parameters
        ----------
        name : str
            The package name.

        Returns
        -------
        Path
            The package's log folder.

        Raises
        ------
        ValueError
            If *name* is not a safe package name (see ``package_dir``).
        """
        return self.package_dir(name) / ".gupkg" / "logs"

    def package_data_dir(self, name: str) -> Path:
        """Return ``<package>\\data``, where a portable package keeps its settings and state (design 6.3).

        Parameters
        ----------
        name : str
            The package name.

        Returns
        -------
        Path
            The package's data folder.

        Raises
        ------
        ValueError
            If *name* is not a safe package name (see ``package_dir``).
        """
        return self.package_dir(name) / "data"

    def path_line(self) -> str | None:
        r"""Return the ``PATH`` line to use for a root that does not touch the environment, else ``None``.

        With ``integrate = "none"`` shims go to ``<root>\bin`` and nothing adds that folder to ``PATH``;
        ``gupkg shell`` prints this line instead.

        Returns
        -------
        str or None
            A ``set "PATH=..."`` command, or ``None`` when the environment is managed.
        """
        if self.env_target is not None:
            return None
        return f'set "PATH={self.bin_dir};%PATH%"'

    def describe(self) -> str:
        """Return the text of the Resolve phase and the run log: ``<mode> root <path> (<source>)``.

        Returns
        -------
        str
            The description line.
        """
        return f"{self.mode.value} root {self.root} ({self.root_source})"


def check_supported(
    scope: Scope,
    supported: Sequence[str],
    *,
    command: str | None = None,
    name: str | None = None,
    version: str | None = None,
    installed: str | None = None,
) -> None:
    """Refuse a package whose ``modes`` list does not allow the scope's mode, before any work (design 6.2, D55).

    Parameters
    ----------
    scope : Scope
        The scope of the run.
    supported : sequence of str
        The ``modes`` of the package: ``system`` and/or ``user``, or ``["portable"]`` (a portable package installs
        for a single user only).
    command, name : str, optional
        The command word and the package name, put into the hint of the system-only refusal in place of
        ``<command> <name>``.
    version, installed : str, optional
        The version that was refused and the version that is installed in this root. An ``update`` of an installed package that
        the mode cannot take says so and that the installed version keeps working, instead of advising an administrator shell.

    Raises
    ------
    ModeRefused
        If the package cannot be installed in the mode; the message says how to run gupkg instead.
    """
    # A portable package needs user mode; any other package needs its mode in the list.
    mode = scope.mode
    if PORTABLE in supported:
        if mode is not Mode.USER:
            raise ModeRefused(PORTABLE_REFUSAL)
        return
    if mode.value in supported:
        return
    # The mode is refused: in user mode the package is system-only, otherwise it is user-only.
    if mode is Mode.USER:
        if command == "update" and name is not None and version is not None and installed is not None:
            raise ModeRefused(
                f"{name} {version} installs only system-wide, so it cannot be installed in this user root. "
                f"The installed version {installed} keeps working."
            )
        # Fill the hint with the caller's command and package when they are known.
        text = SYSTEM_ONLY_REFUSAL
        if command is not None and name is not None:
            text = text.replace("<command> <name>", f"{command} {name}")
        raise ModeRefused(text)
    raise ModeRefused(USER_ONLY_REFUSAL)


def make_scope(
    mode: Mode,
    root: Path,
    root_source: str,
    settings: Settings,
    env: Mapping[str, str],
    *,
    defaults: DefaultFolders | None = None,
    system: System | None = None,
) -> Scope:
    """Build the ``Scope`` of *mode* on *root* from the effective settings (design 6.1).

    Parameters
    ----------
    mode : Mode
        The mode of the run.
    root : Path
        The run's root.
    root_source : str
        What named the root.
    settings : Settings
        The merged settings of the run (``[integration]``).
    env : mapping of str to str
        The environment used to expand ``%NAME%`` in configured paths.
    defaults : DefaultFolders, optional
        The machine's own default folders for *mode*; used where no settings layer set the bin or Start Menu folder.
    system : System, optional
        The machine boundary the scope's ``require_trusted`` asks.

    Returns
    -------
    Scope
        The immutable scope.

    Raises
    ------
    gupkg.model.settings.SettingsError
        If a configured path refers to an undefined variable.
    """
    root = Path(root)
    integrate = settings["integration.integrate"]
    # A store that is not absolute starts at the root, so a root on a stick can name a folder beside it.
    folders = {source_folder(root, item.source, env): item.name for item in reversed(settings.configured) if item.is_folder}
    stores = tuple(reversed(folders))
    names = tuple(folders.items())
    if integrate == "none":
        # Shims live in ``<root>\bin``; neither the Start Menu nor the environment is touched.
        return Scope(mode, root, root_source, root / "bin", None, None, integrate, settings, system, stores, (), names)
    return Scope(
        mode, root, root_source,
        _folder(settings, "integration.bin", env, defaults.bin_dir if defaults else None),
        _folder(settings, "integration.start_menu", env, defaults.start_menu if defaults else None),
        ENV_MACHINE if mode is Mode.SYSTEM else ENV_USER, integrate, settings, system, stores, (), names,
    )


def source_folder(root: Path, text: str, env: Mapping[str, str]) -> Path:
    """Return the folder of one configured source.

    Parameters
    ----------
    root : Path
        The root, where a path that is not absolute starts.
    text : str
        The folder as configured, with ``%NAME%`` references.
    env : mapping of str to str
        The environment.

    Returns
    -------
    Path
        The absolute path. One that names an undefined variable stays as written, so it is never found.
    """
    try:
        text = expand_env(text, env)
    except SettingsError:
        pass  # a store is optional: it is reported as not connected and must not stop every command
    return Path(os.path.abspath(root / text))


# --- supporting helpers ---


def _folder(settings: Settings, key: str, env: Mapping[str, str], known: Path | None) -> Path:
    """Return a configured folder: the machine's own default when no layer set *key*, else the expanded value."""
    if known is not None and settings.source_of(key) == LAYER_DEFAULTS:
        return Path(known)
    return Path(expand_env(settings[key], env))
