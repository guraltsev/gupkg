"""Turn any failure of an operation into an exit code and a structured error (design 10.1 and 10.4).

Every lifecycle entry point catches what an operation can raise and returns a ``PackageResult`` instead of
raising, so a batch continues past a failure and a front end renders data. ``describe(exception)`` maps an
exception to ``(exit_code, error)``: the error is a plain mapping with a stable ``code`` and a ``message``
(and the ``hint``, ``url`` and ``skippable`` facts the exception carries), which ``--json`` prints and the
manager reads. Failures that are the caller's to fix (a refused mode, an unknown package, a package that does not
support a mode) are exit code 2, a declined or unanswerable question is 5, and a failed operation (a checksum, a
download, an unpack, a hook) is 3. Anything unexpected is 4 and keeps its type name.

Usage and API
-------------
Call ``describe(error)`` in an ``except`` block; ``failure(...)`` builds the ``PackageResult`` of a failed target.

Implementation Approach
-----------------------
One ordered table maps exception types to a code and an exit status; the first match wins, so a subclass is listed
before its base class.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..catalog.catalog import (
    CatalogError,
    NeedsRepair,
    NoValidVersion,
    NoVersionKnown,
    NotFound,
    NotInstalled,
)
from ..core import ConfigValidationError
from ..model.checksum import ChecksumError
from ..redact import redact_text
from ..model.manifest import ManifestError, NeedsNewerGupkg
from ..model.scope import InputNeeded, ModeRefused
from ..model.plan import EXIT_FAILED, EXIT_INTERNAL, EXIT_USER, PackageResult
from ..model.settings import SettingsError
from ..model.state import PackageFilesError
from ..selfmgmt.elevation import UntrustedLocationError
from ..services.hooks import HookError
from ..services.http import HttpError
from ..services.prepare import PrepareError
from ..services.target import TargetError
from ..services.track import ChecksumDiscoveryError, TrackError
from ..services.unpack import UnpackError
from ..system.port import ProcessFailed, ProcessNotAllowed
from .appbuild import AppBuildError
from .effects import EffectError
from .installer import InstallerError
from .locks import PackageBusy
from .planner import PlanError
from .packed import DamagedArchive, PackError
from .portable import PortableError

# (exception type, stable code, exit code): the first entry that matches wins. ``None`` means the exception class carries
# its own ``exit_code`` (the one place it is defined), which ``describe`` reads.
_TABLE: tuple[tuple[type[BaseException], str, int | None], ...] = (
    (InputNeeded, "input-needed", None),
    (ChecksumError, "checksum-error", EXIT_FAILED),
    (ProcessNotAllowed, "needs-real-run", EXIT_FAILED),
    (NeedsNewerGupkg, "needs-newer-gupkg", None),
    (ModeRefused, "refused", None),
    (NoVersionKnown, "no-version-known", EXIT_USER),
    (NoValidVersion, "no-valid-version", EXIT_USER),
    (NotInstalled, "not-installed", EXIT_USER),
    (NeedsRepair, "needs-repair", EXIT_USER),
    (NotFound, "not-found", EXIT_USER),
    (CatalogError, "catalog", EXIT_USER),
    (UntrustedLocationError, "untrusted-location", EXIT_USER),
    (PlanError, "cannot-plan", EXIT_USER),
    (SettingsError, "settings", EXIT_USER),
    (ConfigValidationError, "invalid-configuration", EXIT_USER),
    (ManifestError, "invalid-package", EXIT_USER),
    (HookError, "hook-error", EXIT_FAILED),
    (UnpackError, "unpack-failed", EXIT_FAILED),
    (TargetError, "cannot-write", EXIT_FAILED),
    (PrepareError, "prepare-failed", EXIT_FAILED),
    (ChecksumDiscoveryError, "checksum-discovery", EXIT_FAILED),
    (TrackError, "track-failed", EXIT_FAILED),
    (HttpError, "network-error", EXIT_FAILED),
    (ProcessFailed, "process-failed", EXIT_FAILED),
    (PackageBusy, "package-busy", EXIT_FAILED),
    (InstallerError, "installer-failed", EXIT_FAILED),
    (AppBuildError, "app-build-failed", EXIT_FAILED),
    (EffectError, "effect-error", EXIT_FAILED),
    (PortableError, "portable-error", EXIT_FAILED),
    (PackError, "not-packed", EXIT_FAILED),
    (DamagedArchive, "damaged-archive", EXIT_FAILED),
    (PackageFilesError, "package-files", EXIT_FAILED),
    (OSError, "io-error", EXIT_FAILED),
)


def describe(error: BaseException) -> tuple[int, dict[str, Any]]:
    """Return ``(exit_code, error)`` for an exception raised by an operation.

    Parameters
    ----------
    error : BaseException
        What the operation raised.

    Returns
    -------
    tuple
        The exit code of design 10.1 and a mapping with ``code`` and ``message`` (with the notes of the exception) plus whatever it
        carries (``url`` and ``skippable`` of a checksum refusal, ``hint``).
    """
    for kind, code, exit_code in _TABLE:
        if isinstance(error, kind):
            message = "; ".join((str(error).rstrip("."), *error.__notes__)) + "." if getattr(error, "__notes__", None) else str(error)
            data: dict[str, Any] = {"code": code}
            if isinstance(error, ChecksumError):
                data.update(error.to_data())
            data["message"] = redact_text(message)
            hint = getattr(error, "hint", None)
            if hint:
                data["hint"] = hint
            # An error may carry a stable code of its own and extra fields (``invalid-checksum``: the version and the field).
            data["code"] = getattr(error, "error_code", None) or data["code"]
            data.update(getattr(error, "error_details", {}))
            own = getattr(error, "exit_code", None)
            return own if own is not None else exit_code, data
    return EXIT_INTERNAL, {"code": "internal-error", "message": f"{type(error).__name__}: {error}"}


def failure(package: str, operation: str, error: BaseException, **fields: Any) -> PackageResult:
    """Return the ``PackageResult`` of a target whose operation raised *error*.

    Extra keyword arguments (``version``, ``mode``, ``warnings``, ``log``...) are copied into the result.

    Parameters
    ----------
    package : str
        The package name the result is for.
    operation : str
        The operation that failed (``install``, ``update``...).
    error : BaseException
        The exception the operation raised.
    **fields : Any
        Further ``PackageResult`` fields to set.

    Returns
    -------
    PackageResult
        A failed result carrying the exit code and error mapping from ``describe``.
    """
    # A download the checksum setting did not allow is reported as skipped, still with its error and exit code.
    exit_code, data = describe(error)
    status = "skipped" if getattr(error, "skipped", False) else "failed"
    return PackageResult(package, operation, False, status, exit_code=exit_code, error=data, **fields)


def with_details(result: PackageResult, details: Mapping[str, Any]) -> PackageResult:
    """Return *result* with *details* merged into its details.

    Parameters
    ----------
    result : PackageResult
        The result to copy.
    details : Mapping[str, Any]
        Entries that are added to (and override) the result's details.

    Returns
    -------
    PackageResult
        A new result identical to *result* except for the merged details.
    """
    return PackageResult(
        result.package, result.operation, result.ok, result.status, result.version, result.previous, result.mode,
        result.exit_code, result.error, result.receipt, result.log, result.warnings, {**result.details, **details},
    )
