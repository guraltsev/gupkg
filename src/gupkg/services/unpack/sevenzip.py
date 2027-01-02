"""List and extract archives with the bundled 7-Zip, through ``System.run``.

The wrapper never lets 7-Zip decide what is safe. ``listing`` reads the archive's table
of contents (``7z l -slt``) so the caller can check every name, size and link before
anything is written; ``extract`` then unpacks into a folder that the caller owns and
re-checks afterwards. Only a zero exit status counts as success, so a damaged archive
cannot produce a half-trusted result.

Usage and API
-------------
``SevenZip(system, executable)`` is built once per unpack. ``listing(archive, kind)``
returns a ``Listing`` (archive type, SFX offset and entries) and ``extract(archive, dest,
kind)`` unpacks. ``kind`` forces a 7-Zip format such as ``"Nsis"`` or ``"tar"``.
``pack(folder, archive, dictionary_mb, level=...)`` writes a new 7z archive with one of ``PACK_LEVELS`` and ``test(archive)`` reads one back.

Implementation Approach
-----------------------
The listing text is parsed as ``Key = Value`` blocks. Links are recognised from the
``Symbolic Link`` and ``Hard Link`` fields (tar), a ``l`` mode (Unix attributes) and the
reparse attribute (Windows attributes). Passwords are never supplied and standard input
is closed, so an encrypted archive fails instead of waiting for a prompt.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from ...extractors import find_7z
from ...report.events import Diagnostic, clean_line, emit, subprocess_lines
from ...system.port import ProcessAborted, System

# Seconds allowed for listing an archive.
LIST_TIMEOUT = 300.0
# Seconds allowed for extracting an archive.
EXTRACT_TIMEOUT = 3600.0
# The percentage at the start of a progress line (``-bsp1``).
_PERCENT = re.compile(r"\s*(\d{1,3})%")
# One ``Key = Value`` line of 7-Zip's technical listing.
_FIELD = re.compile(r"^(?P<key>[A-Za-z][A-Za-z ]*?) = ?(?P<value>.*)$")
# A Unix mode string that marks a symbolic link (``lrwxrwxrwx``).
_UNIX_LINK_MODE = re.compile(r"(?:^|\s)l[rwx-]{9}\b")


@dataclass(frozen=True)
class PackLevel:
    """One choice between the time that packing takes and the size of the archive.

    Attributes
    ----------
    name : str
        What ``gupkg pkg pack --level`` calls it.
    switches : tuple of str
        The compression switches of 7-Zip, without the dictionary.
    dictionary_mb : int
        The largest dictionary in MiB; 0 when nothing is compressed.
    summary : str
        The settings in words, for the step line of a run.
    """

    name: str
    switches: tuple[str, ...]
    dictionary_mb: int
    summary: str


# From the fastest to the smallest. The thread counts bound the memory: 7-Zip needs about 10.5 dictionaries for each block it works on.
PACK_LEVELS: dict[str, PackLevel] = {level.name: level for level in (
    PackLevel("store", ("-mx=0",), 0, "no compression"),
    PackLevel("fast", ("-mx=1", "-m0=lzma2"), 1, "LZMA2, all processors"),
    PackLevel("normal", ("-mx=5", "-m0=lzma2:c=32m", "-mmt=8"), 32, "LZMA2, up to 8 threads"),
    PackLevel("high", ("-mx=9", "-m0=lzma2", "-mfb=64", "-mmt=2"), 256, "LZMA2 Ultra, two threads"),
    PackLevel("max", ("-mx=9", "-m0=lzma2", "-mfb=64", "-mmt=1"), 2048, "LZMA2 Ultra, one thread; this can take hours"),
)}
DEFAULT_PACK_LEVEL = "normal"


class SevenZipError(RuntimeError):
    """Report that 7-Zip failed or that an archive's table of contents is unusable; ``output`` is all that 7-Zip printed, if it ran."""

    output: str = ""


@dataclass(frozen=True)
class Entry:
    """One item of an archive's table of contents.

    Attributes
    ----------
    path : str
        The path inside the archive.
    is_dir : bool
        Whether the entry is a folder.
    size : int
        The size in bytes.
    is_link : bool
        Whether the entry is a link.
    encrypted : bool
        Whether the entry is encrypted.
    crc32 : int
        The CRC-32 of the content; 0 for an empty file and when the archive has none.
    """

    path: str
    is_dir: bool
    size: int
    is_link: bool
    encrypted: bool
    crc32: int = 0


@dataclass(frozen=True)
class Listing:
    """An archive's type, where its data starts (``offset`` > 0 for a self-extractor) and its entries.

    Attributes
    ----------
    type : str
        The archive type.
    offset : int
        Where the data starts.
    entries : tuple of Entry
        The table of contents.
    """

    type: str
    offset: int
    entries: tuple[Entry, ...]


class SevenZip:
    """Run the bundled 7-Zip for one unpack.

    Parameters
    ----------
    system : System
        The boundary every child process goes through.
    executable : Path, optional
        The 7-Zip executable; the bundled ``7z.exe`` (or a system one) when omitted.

    Methods
    -------
    listing
        Return the table of contents of *archive*, parsed as format *kind* when given.
    extract
        Unpack *archive* into the existing, empty folder *destination*.
    pack
        Compress everything inside a folder into a new 7z archive.
    test
        Read a whole archive back and check it.
    """

    def __init__(self, system: System, executable: Path | None = None) -> None:
        """Remember the boundary and resolve the executable."""
        self.system = system
        try:
            self.executable = Path(executable) if executable is not None else find_7z()
        except FileNotFoundError as error:
            raise SevenZipError(str(error)) from error

    def listing(self, archive: Path, kind: str | None = None) -> Listing:
        """Return the table of contents of *archive*, parsed as format *kind* when given.

        Parameters
        ----------
        archive : Path
            The archive to list.
        kind : str, optional
            A 7-Zip format name that overrides detection (for example ``"Nsis"``).

        Returns
        -------
        Listing
            The archive type, data offset and entries.

        Raises
        ------
        SevenZipError
            If 7-Zip cannot open the archive.
        """
        # Ask for the technical listing; a non-zero exit status means the archive is unusable.
        argv = [str(self.executable), "l", "-slt", "-sccUTF-8"]
        if kind:
            argv.append(f"-t{kind}")
        argv += ["--", str(archive)]
        result = self.system.run(argv, timeout=LIST_TIMEOUT)
        if result.returncode != 0:
            raise SevenZipError(_failure("list", archive, result.stdout, result.stderr, result.returncode))
        return parse_listing(result.stdout)

    def extract(self, archive: Path, destination: Path, kind: str | None = None,
                watch: Callable[[], str | None] | None = None, timeout: float = EXTRACT_TIMEOUT) -> None:
        """Unpack *archive* into the existing, empty folder *destination*.

        7-Zip is killed when *watch* returns text.

        Parameters
        ----------
        archive : Path
            The archive to extract.
        destination : Path
            The existing, empty folder that receives the files.
        kind : str, optional
            A 7-Zip format name that overrides detection.
        watch : callable, optional
            Polled while 7-Zip runs; returning text stops the extraction with that reason.
        timeout : float
            Seconds the extraction may take.

        Raises
        ------
        SevenZipError
            If 7-Zip exits with any status but zero, or is killed because *watch* asked.
        """
        # Extract with overwrite allowed (the folder is empty); only a zero exit status is success.
        argv: list[str] = [str(self.executable), "x", "-y", f"-o{destination}", "-sccUTF-8"]
        if kind:
            argv.append(f"-t{kind}")
        argv += ["--", str(archive)]
        lines: list[str] = []
        finished = False
        try:
            result = self.system.run(argv, on_line=lines.append, timeout=timeout, watch=watch)
            finished = result.returncode == 0
        except ProcessAborted as error:
            raise SevenZipError(f"7-Zip was stopped: {error}") from error
        finally:
            # What 7-Zip prints matters to a person only when it fails; otherwise it goes to the log alone.
            if finished:
                emit(Diagnostic("\n".join(clean_line(line) for line in lines)))
            else:
                show = subprocess_lines(argv)
                for line in lines:
                    show(line)
        if not finished:
            failed = SevenZipError(_failure("extract", archive, result.stdout, result.stderr, result.returncode))
            failed.output = f"{result.stdout}\n{result.stderr}"
            raise failed

    def pack(self, folder: Path, archive: Path, dictionary_mb: int, progress: Callable[[int], None] | None = None,
             exclude: Sequence[str] = (), level: PackLevel = PACK_LEVELS[DEFAULT_PACK_LEVEL]) -> None:
        """Compress everything inside *folder* (not the folder itself) into the new 7z file *archive*.

        The archive is solid. There is no time limit: a game may take hours.

        Parameters
        ----------
        folder : Path
            The folder whose contents are packed, hidden files and empty folders included.
        archive : Path
            The file to create, as an absolute path outside *folder*.
        dictionary_mb : int
            The dictionary size in MiB; 7-Zip lowers it by itself when there is less data. 0 leaves it out.
        progress : callable, optional
            Called on this thread about five times a second with the percentage done. What it raises stops 7-Zip and reaches the caller.
        exclude : sequence of str
            Paths below *folder* that are left out, with everything below them.
        level : PackLevel, optional
            How hard to compress; ``DEFAULT_PACK_LEVEL`` when omitted.

        Raises
        ------
        SevenZipError
            If 7-Zip exits with any status but zero; a warning (status 1) means that a file was left out.
        """
        argv = [str(self.executable), "a", "-t7z", "-ms=on", *level.switches, *([f"-md={dictionary_mb}m"] if dictionary_mb else [])]
        argv += ["-sccUTF-8", "-bsp1"]
        argv += [*(f"-x!{item.replace('/', chr(92))}" for item in exclude), "--", str(archive), "*"]
        self._run_with_progress("write", argv, archive, progress, cwd=folder)

    def test(self, archive: Path, progress: Callable[[int], None] | None = None) -> None:
        """Decompress all of *archive* without writing anything and check it against its checksums.

        Parameters
        ----------
        archive : Path
            The archive to read.
        progress : callable, optional
            Called on this thread about five times a second with the percentage done.

        Raises
        ------
        SevenZipError
            If the archive is damaged or 7-Zip fails.
        """
        argv = [str(self.executable), "t", "-sccUTF-8", "-bsp1", "--", str(archive)]
        self._run_with_progress("verify", argv, archive, progress)

    def _run_with_progress(self, action: str, argv: list[str], archive: Path, progress: Callable[[int], None] | None,
                           cwd: Path | None = None) -> None:
        """Run 7-Zip with ``-bsp1`` and pass the percentage it prints to *progress*; any status but zero is an error."""
        percent = 0

        # The lines arrive on reader threads, which must not emit events; the watcher runs on the calling thread.
        def _hear(line: str) -> None:
            """Remember the newest percentage."""
            nonlocal percent
            found = _PERCENT.match(line)
            if found:
                percent = min(int(found.group(1)), 100)

        def _watch() -> None:
            """Report the newest percentage; never stop 7-Zip."""
            if progress is not None:
                progress(percent)

        # 7-Zip names a file it could not read on standard error, so that is what the message quotes when there is any.
        result = self.system.run(argv, cwd=cwd, on_line=_hear, watch=_watch)
        if result.returncode != 0:
            shown = "" if result.stderr.strip() else result.stdout
            raise SevenZipError(_failure(action, archive, shown, result.stderr, result.returncode))


def parse_listing(text: str) -> Listing:
    """Parse the output of ``7z l -slt`` into a ``Listing``.

    Parameters
    ----------
    text : str
        The standard output of ``7z l -slt``.

    Returns
    -------
    Listing
        The archive type, data offset and entries.

    Raises
    ------
    SevenZipError
        If the output has no archive header.

    Examples
    --------
    Basic usage:

    >>> t = 'Path = a.zip\\nType = zip\\n\\n----------\\nPath = x.txt\\nSize = 5\\n'
    >>> parse_listing(t)
    Listing(type='zip', offset=0, entries=(Entry(path='x.txt', is_dir=False, size=5, is_link=False, encrypted=False, crc32=0),))
    """
    # Split the output at the dashed line into the archive header and the entry blocks.
    lines = text.splitlines()
    try:
        start = lines.index("----------")
    except ValueError:
        header_lines, body = lines, []
    else:
        header_lines, body = lines[:start], lines[start + 1 :]

    # The header block describes the archive: its type and where its data starts.
    header = _fields(header_lines)
    kind = header.get("Type")
    if kind is None:
        raise SevenZipError("7-Zip did not report an archive type")
    offset = int(header["Offset"]) if header.get("Offset", "").isdigit() else 0

    # Each following blank-line separated block is one entry.
    entries: list[Entry] = []
    block: list[str] = []
    # A trailing blank line flushes the last block.
    for line in [*body, ""]:
        if line.strip():
            block.append(line)
            continue
        if block:
            entry = _entry(_fields(block))
            if entry is not None:
                entries.append(entry)
            block = []
    return Listing(kind, offset, tuple(entries))


def _fields(lines: Sequence[str]) -> dict[str, str]:
    """Return the ``Key = Value`` pairs of a block; the first occurrence of a key wins (internal listing parser)."""
    found: dict[str, str] = {}
    for line in lines:
        match = _FIELD.match(line)
        if match and match.group("key") not in found:
            found[match.group("key")] = match.group("value").strip()
    return found


def _entry(fields: dict[str, str]) -> Entry | None:
    """Return an ``Entry`` for one block, or ``None`` for a block without a path such as an xz stream (internal listing parser)."""
    # A block without a path describes a stream, not an entry.
    path = fields.get("Path")
    if path is None:
        return None
    attributes = fields.get("Attributes", "")
    token = attributes.split()[0] if attributes.split() else ""

    # Attributes come as letters (``D``, ``AL``), as eight hex digits whose low bits are
    # the Windows attributes and whose high half is the Unix mode (zip), or with a Unix
    # mode string (``lrwxrwxrwx``).
    is_dir = fields.get("Folder") == "+"
    is_link = bool(fields.get("Symbolic Link") or fields.get("Hard Link") or _UNIX_LINK_MODE.search(fields.get("Mode", "") + " " + attributes))
    if re.fullmatch(r"[0-9A-Fa-f]{8}", token):
        value = int(token, 16)
        is_dir = is_dir or bool(value & 0x10)
        is_link = is_link or bool(value & 0x400) or (value >> 16) & 0o170000 == 0o120000
    else:
        letters = re.sub(r"[^A-Za-z]", "", token)
        is_dir = is_dir or "D" in letters
        is_link = is_link or "L" in letters
    # The size is absent for folders and some links.
    size = int(fields["Size"]) if fields.get("Size", "").isdigit() else 0
    crc = fields.get("CRC", "")
    return Entry(path, is_dir, size, is_link, fields.get("Encrypted") == "+", int(crc, 16) if re.fullmatch(r"[0-9A-Fa-f]{1,8}", crc) else 0)


def _failure(action: str, archive: Path, stdout: str, stderr: str, status: int) -> str:
    """Return the message for a failed 7-Zip run, with the last useful output line."""
    detail = next((line.strip() for line in reversed((stderr + "\n" + stdout).splitlines()) if line.strip()), "")
    return f"7-Zip could not {action} {Path(archive).name} (exit status {status}){': ' + detail[:200] if detail else ''}"
