"""Describe who can answer questions during a batch, so the same batch code runs under Textual, on the console and in a schedule.

The CLI is always called with ``--no-input``: every question a batch needs is asked by the UI program and the answer travels as ``--yes`` or as
``--skip-checksum=user-approved``. An ``Interaction`` carries the callbacks that ask (a modal screen, a console prompt) or, when there are none,
says that nobody can be asked: then ``checksum.missing = "ask"`` behaves as ``refuse`` and a confirmation that nobody gives runs nothing.

Usage and API
-------------
Build ``Interaction(confirm=..., ask_checksum=..., interactive=...)``; ``MissingChecksum`` is what ``ask_checksum`` is asked about; ``Job`` is
the signature of the function a run screen executes.

Implementation Approach
-----------------------
The callbacks may be plain functions or coroutine functions; callers await the result when it is awaitable.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from rich.text import Text

if TYPE_CHECKING:
    from .session import BatchOutcome, BatchSession, Sink


@dataclass(frozen=True)
class MissingChecksum:
    """A package the CLI skipped because nothing vouches for its download (``checksum.missing = "ask"``).

    Attributes
    ----------
    target : str
        The target the CLI was given.
    package : str
        The package name.
    version : str or None
        The version that would be installed, when the result names it.
    url : str
        The address of the download.
    """

    target: str
    package: str
    version: str | None
    url: str


# What the person is asked once for a whole batch: the lines that say what will happen, and the question. Returns ``True`` to run it.
Confirm = Callable[[list[Text], str], "bool | Awaitable[bool]"]
# What the person is asked for one package whose download nothing vouches for: returns ``True`` to install it once unverified.
AskChecksum = Callable[[MissingChecksum], "bool | Awaitable[bool]"]


@dataclass(frozen=True)
class Interaction:
    """Who can answer questions during a batch.

    Attributes
    ----------
    confirm : callable, optional
        Asked once with what will happen; ``None`` means the batch is already confirmed (``--yes``) or nobody can be asked.
    ask_checksum : callable, optional
        Asked once per package that the CLI skipped for a missing checksum under ``checksum.missing = "ask"``.
    interactive : bool
        Whether someone can answer at all; ``False`` makes ``ask`` behave as ``refuse`` (a schedule, ``--yes``, no terminal).
    """

    confirm: Confirm | None = None
    ask_checksum: AskChecksum | None = None
    interactive: bool = False


# The function a run screen executes: it gets the session that runs calls, the sink that shows output and the way to ask questions.
Job = Callable[["BatchSession", "Sink", Interaction], "Awaitable[BatchOutcome]"]
