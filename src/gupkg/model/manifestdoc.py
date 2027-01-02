"""Write the text of a ``pkg.toml`` that names every key of format 2: the given values active, every other key commented out.

A ``pkg.toml`` that gupkg writes documents itself. Every table and key of format 2 appears once, in the order of the
reference in the README, under a short explanation. The keys the caller set are written as TOML; each other key is
commented out with an example value, so a maintainer switches it on by removing the leading ``# `` (of the key and, when
the table is commented out too, of its header). Keys that do not apply to the file (``[track]`` in a version directory,
``[portable]`` in a package that is not portable) are listed as well, and their explanation says where they belong.
``[source] shipped``, which gupkg only still reads, is not listed.

Usage and API
-------------
``documented_manifest(data, heading="")`` returns the text for the plain manifest data *data* (what
``tomllib.loads`` gives for a ``pkg.toml``), with the comment lines *heading* on top. The text parses back to exactly
*data*. A key that format 2 does not have raises ``ValueError``.

Implementation Approach
-----------------------
``_SECTIONS`` lists the tables in the order a TOML file needs (top-level keys first, every sub-table after the keys of its
table) with each key's example and explanation. When the module is imported it is compared with the key lists that
``gupkg.model.manifest`` validates against, and a key without an explanation (or an explanation without a key) stops
gupkg from importing, so the written file cannot lag behind the format. Values are written with the one TOML writer
(``gupkg.tomlio``); a value that is a table (``headers``, a ``rename`` step) is written inline.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from typing import Any

from ..tomlio import dumps_tables
from .manifest import (
    _CHECKSUM_KEYS, _PREPARE_KEYS, _SHIM_KEYS, _SHORTCUT_KEYS, _SOURCE_KEYS, _TOP_KEYS, _TRACK_COMMON, _TRACK_PROVIDERS,
    SHA256_FROM, SOURCE_KINDS, TRACKER_DIR_NAME,
)

# Every table of format 2, in the order the file lists them: (dotted name or "" for the top level, whether it is an array
# of tables, what the table is for, and (key, example value as TOML, explanation) for each key).
_SECTIONS: tuple[tuple[str, bool, str, tuple[tuple[str, str, str], ...]], ...] = (
    ("", False, "", (
        ("format", "2", "The format of this file; this gupkg reads format 2 only."),
        ("description", '"Fast text search"', "What the program is, shown in lists. Information only."),
        ("project_url", '"https://example.org"', "The project's home page, for people. gupkg never fetches it."),
        ("modes", '["system", "user"]',
         'Where the package may be installed: "system" (all users) and/or "user" (one user); default both.'),
        ("requires", '["other-package"]', "Other packages this one needs. Information only: gupkg installs nothing for it."),
        ("requires_gupkg", '">=1.0"', "The oldest gupkg that may install the package; an older one refuses it (exit code 6)."),
        ("record_manifest", "false",
         "Read by gupkg up to 1.1: false recorded no fingerprint of App's files. Newer ones always write App.files,\n"
         "which `gupkg verify` compares App with. Default true."),
    )),
    ("source", False,
     "How the version's App is filled, by one method: file (a file in src) and/or download_url (downloaded), or script\n"
     "(filled by a script). Without this table the version has no upstream: it is the files that are in App.", (
        ("download_url", '"https://example.org/tool-1.0-win64.zip"',
         "The artifact of this version: downloaded, verified and unpacked into App.\n"
         'In a tracker a template such as "${asset_url}".'),
        ("file", '"setup.exe"',
         "A file that you put into the folder src of this version, here or in a local source; / separates folders. It needs a\n"
         "sha256 and is not copied into the root. With a download_url it is taken first, and the address when it is not there."),
        ("script", '"pkg.local/populate.py"',
         "A script that fills App instead: a Python hook, or a .ps1, .cmd, .bat or .exe that gets the context as JSON.\n"
         "Not together with download_url or file."),
        ("sha256", '"<64 hex digits>"',
         "The download checksum: the SHA-256 of the download or of file. A mismatch always fails. A tracker has none: update fills it in."),
        ("sha256_from", '"manual"', f"Where the sha256 came from: {', '.join(SHA256_FROM)}. Information only."),
        ("kind", '"zip"',
         f"The artifact's kind: {', '.join(SOURCE_KINDS)}. Read from the file; a value given here must agree."),
        ("strip", '"auto"', 'Remove N levels of a single wrapper folder, or "auto": while the top holds exactly one folder.'),
        ("subdir", '"bin"', "Keep only this folder of the artifact."),
        ("require", '["tool.exe"]', "Files that must exist in App after unpacking."),
        ("verify_manifest", '"SHA256SUMS"', 'A "<sha256>  <path>" list inside the artifact; every unpacked file must match it.'),
        ("headers", '{ User-Agent = "Mozilla/5.0" }', "Request headers for the download (Host, Content-Length and the like are refused)."),
    )),
    ("source.checksum", False,
     f"Trackers only ({TRACKER_DIR_NAME}\\pkg.toml): how update finds the SHA-256 of a version it discovers. Exactly\n"
     "one of sidecar, sums_file (with entry), json (with path) or page_match. A version directory refuses this table.", (
        ("sidecar", '"${download_url}.sha256"', "A file beside the download that holds its digest."),
        ("sums_file", '"https://example.org/${version}/SHA256SUMS"', "A file of digests for many files; entry names the line."),
        ("entry", '"tool-${version}-win64.zip"', "With sums_file: the file name whose line holds the digest."),
        ("json", '"https://example.org/api/${version}.json"', "A JSON document that holds the digest; path selects it."),
        ("path", '"$.assets[0].sha256"', "With json: the JSONPath of the digest."),
        ("page_match", "'sha256: (?P<sha256>[0-9a-f]{64})'",
         "A pattern run over the page the provider read; the sha256 group (else the first group) is the digest."),
        ("optional", "true", "true: a digest that cannot be found is not an error (a malformed one always is)."),
    )),
    ("source.installer", False,
     "Make App from the vendor's installer (an .exe): unpack it (extract) or run it (run). It needs a sha256, is never\n"
     "skippable, and [hooks] allow_vendor_installers = false in the settings forbids to run one. _docs/installers.md is the guide.", (
        ("extract", "true", "Unpack an Inno Setup installer (also those of GOG) without running it. Not together with run or cleanup."),
        ("run", '["/VERYSILENT", "/DIR=$Stage"]', "The installer's arguments; $Stage is the folder it must install into."),
        ("files", '{ "setup-1.bin" = "<64 hex digits>" }', "The data files beside the installer that file names, with their SHA-256. Not with a download_url."),
        ("timeout_minutes", "240", "The longest time the installer may take (default 30)."),
        ("cleanup", '"pkg.local/cleanup.ps1"', "A script that undoes what the installer changed outside App; it gets the list of changes."),
    )),
    ("source.git", False, 'For kind = "git", where download_url is the repository.', (
        ("ref", '"refs/heads/main"', "The branch or tag, as a full refs/... name."),
        ("commit", '"0123456789abcdef0123456789abcdef01234567"', "The pinned 40-digit commit, which a git source is verified by."),
    )),
    ("source.nested", True, "Unpack an archive that is inside the artifact; one row per archive.", (
        ("path", '"data.zip"', "The inner archive, relative to App."),
        ("dest", '"data"', 'Where to unpack it, relative to App ("" for App itself).'),
        ("replace", "true", "true: empty dest first; otherwise a file that already exists there is an error."),
    )),
    ("source.extract", True, "Keep only the matching parts of the artifact; one row per rule.", (
        ("src", '"bin/*.exe"', 'A glob inside the artifact; one that ends in "/" takes the contents of the folders it matches.'),
        ("dest", '"bin"', 'Where the matches go, relative to App ("" for App itself).'),
    )),
    ("source.extra", True,
     "Further files for a step of the package, such as a DLC or the wheels of a Python environment; one row per file. gupkg finds,\n"
     "downloads and checks them like file, and does not unpack them: a script or a [[prepare]] module does, with ctx.files and ctx.unpack.", (
        ("file", '"setup_dlc1.exe"', "Its name in the folder src of this version, which is also its name in ctx.files. Always needed."),
        ("sha256", '"<64 hex digits>"', "Its SHA-256. Always needed."),
        ("download_url", '"https://example.org/setup_dlc1.exe"', "Where to download it when it is in no src."),
    )),
    ("track", False,
     f"Trackers only ({TRACKER_DIR_NAME}\\pkg.toml): how update discovers new versions. A version directory\n"
     "refuses this table. Each provider takes only its own keys, named before each explanation.", (
        ("provider", '"github"', f"One of {', '.join(_TRACK_PROVIDERS)}."),
        ("check_url", '"https://example.org/download/"', "page, index, redirect, json, last_modified, rss: the address that is read."),
        ("repo", '"owner/name"', "github, gitlab: the repository as owner/name (git: its address)."),
        ("repo_url", '"https://github.com/owner/name"', "github, gitlab, git: the repository's address."),
        ("project", '"group/name"', "gitlab: the project, a numeric id or group/name (instead of repo)."),
        ("asset", '"tool-${version}-win64.zip"', "github: the name of the release asset (a template). Not with asset_pattern."),
        ("asset_pattern", "'tool-(?P<version>[\\d.]+)-win64\\.zip'", "github, gitlab: a pattern the asset's name must match."),
        ("link_name", '"tool-${version}-win64.zip"', "gitlab: the name of the release link to download. Not with asset_pattern."),
        ("version_from", '"asset"', 'github: read the version from the "tag" (default) or the "asset" name (needs asset_pattern).'),
        ("tag_pattern", "'v(?P<version>[\\d.]+)'", "github, gitlab: a pattern the release tag must match."),
        ("tag_prefix", '"v"', "github, gitlab: the tag must start with this; the rest of the tag is the version."),
        ("release", '"newest-matching"', 'github: "latest" (default) or "newest-matching" (the newest release that matches).'),
        ("prerelease", "true", 'github: consider prereleases too; needs release = "newest-matching".'),
        ("match", "'tool-(?P<version>[\\d.]+)\\.zip'",
         "page, rss (required), redirect, json: a pattern whose named groups become captures; (?P<version>...) gives the version."),
        ("select", '"first"', 'page, rss: which match wins, "max" (newest, default), "first" or "unique"; json: "max" or "first".'),
        ("unwrap_query", '"url"', "redirect: read the real address from this query parameter of the redirect."),
        ("records", '"$.releases[*]"', 'json: the JSONPath of the records to read (default "$").'),
        ("filter", '["stable==true"]', "json: conditions a record must meet."),
        ("captures", '{ build = "$.build" }', "json: more captures, each a name and a JSONPath into the record."),
        ("checksum", '"$.sha256"', "json: the JSONPath of the download's digest in the record."),
        ("version", '"${version}"',
         'github, gitlab, page, index, redirect, rss, chain: the version, made from the captures (default "${version}");\n'
         "json (required): the JSONPath of the version in the record."),
        ("download", '"https://example.org/tool-${version}.zip"',
         "page, index, redirect, rss, chain: the download address, made from the captures; json: its JSONPath."),
        ("headers", '{ Accept = "text/html" }', "page, index, redirect, json, last_modified, rss: request headers."),
        ("format", '"%Y.%m.%d"', "last_modified: how the Last-Modified date becomes the version (%Y %m %d %y %H %M %S %j %%)."),
        ("ref", '"refs/heads/main"', 'git: "HEAD" (default) or the full refs/... name to follow.'),
        ("module", '"pkg.local/track.py"', "module: the tracking hook, a .py file in pkg.local with track(ctx) (this is the default)."),
    )),
    ("track.level", True, "index only: one row per level of the listing, from the first page down.", (
        ("match", "'href=\"(?P<version>[\\d.]+)/\"'", "The pattern that picks the entries of this level's page."),
        ("select", '"first"', '"max" (newest, default) or "first".'),
        ("key", '"${major}.${minor}"', "A template that orders the entries when the version is split over groups."),
        ("next", '"${version}/"', "The address of the next level's page; every level but the last needs one."),
        ("probe", '"tool-${version}.zip"', "A file that must exist for an entry to count."),
    )),
    ("track.fetch", True, "chain only: steps run in order; the captures of each step feed the url of the next.", (
        ("url", '"https://example.org/latest"', "The address to read (a template)."),
        ("match", "'href=\"(?P<page>[^\"]+)\"'", "The pattern run over the response; required unless header is given."),
        ("select", '"first"', '"max" (default), "first", "unique", or "each" to try every match against the next steps.'),
        ("header", '"Location"', "Match this response header instead of the body."),
        ("headers", '{ Accept = "text/html" }', "Request headers."),
        ("optional", "true", "true: a step that fails or matches nothing is skipped."),
    )),
    ("prepare", True,
     "Steps run in order on the unpacked App. Each row has exactly one of these keys; every path stays inside App.", (
        ("remove", '["uninstall.exe"]', "Delete these paths (globs allowed; a missing one is ignored)."),
        ("rename", '{ from = "setup_*.exe", to = "tool.exe" }', "Rename one file: from must match exactly one, and to is never overwritten."),
        ("copy", '{ from = "tool.exe", to = ["tool2.exe"] }', "Copy a file to one path or several."),
        ("write", '{ path = "portable.ini", content = "" }', "Write a file with this content."),
        ("module", '"pkg.local/fix.py"', "Run this package-local Python hook."),
    )),
    ("portable", False, "A program that keeps its settings beside itself: with this table they outlive updates.", (
        ("persist", '["config"]', 'Files and folders kept in <package>\\data and put into every version. The last part may have * and ?: "*.ini".'),
        ("markers", '["portable.txt"]', "Files that switch the program into portable mode: a path, or { path, content }."),
    )),
    ("shortcut", True, "A Start Menu shortcut; one row per shortcut.", (
        ("name", '"Tool"', 'The name, relative to the root\'s Start Menu folder (".lnk" is added). A folder may come first: "Tools\\\\Tool".'),
        ("target", '"$App\\\\tool.exe"', "The program it starts."),
        ("arguments", '"--flag"', "Its arguments, as one string."),
        ("working_dir", '"$App"', "The folder it starts in."),
        ("icon_location", '"$App\\\\tool.exe,0"', "Its icon: a file inside App and an index."),
        ("description", '"Tool"', "Its tooltip."),
        ("run_as_admin", "true", 'Set "Run as administrator" on the link, so Windows asks for elevation. Default false.'),
        ("modes", '["system"]', "Make it only in these of the package's modes (default: every mode)."),
    )),
    ("env", True, "An environment variable; one row per variable.", (
        ("name", '"TOOL_HOME"', "Its name, in exact case. Reserved system variables (Path, SystemRoot, ...) are refused."),
        ("value", '"$App"', "Its value, written as an expandable string."),
    )),
    ("path", True, "A folder added to PATH; one row per folder. Prefer a [[shim]].", (
        ("value", '"$App\\\\bin"',
         "The folder, added when not already there. One that starts with an environment variable (%LOCALAPPDATA%\\...)\n"
         'is allowed only when modes lacks "system".'),
    )),
    ("shim", True, "A command in the mode's bin folder that starts its target directly, without a shell; one row per command.", (
        ("name", '"tool"', 'The command name (tool.exe is written); a content shim names its file, such as "tool.cmd".'),
        ("target", '"$App\\\\tool.exe"', "The program it starts; with search_path, a bare name such as \"python\"."),
        ("type", '"gui"', '"console" (default) or "gui".'),
        ("arguments", '["--flag"]', "Fixed arguments, put before the caller's."),
        ("forward_args", "false", "Pass the caller's arguments on. Default true."),
        ("elevate", "true", "Ask for elevation when the command starts. Default false."),
        ("working_dir", '"$App"', "The folder the target starts in."),
        ("prefer_targets", '["$App\\\\.venv\\\\Scripts\\\\python.exe"]', "Paths tried before target; the first that exists runs."),
        ("search_path", "true", "Look the target up on the caller's PATH each time (never the current folder). Default false."),
        ("skip_app_execution_aliases", "true", "With search_path: pass over the WindowsApps aliases."),
        ("content", '"@echo off\\r\\necho hello\\r\\n"', "Write this text as the command file instead of a launcher; no other option with it."),
    )),
)


def _check_sections() -> None:
    """Stop gupkg from importing when ``_SECTIONS`` and the keys that ``pkg.toml`` validates against differ."""
    # The keys each table of the format takes, as ``gupkg.model.manifest`` checks them; sub-tables are sections of their own.
    # ``shipped`` is an old key that is read and not offered.
    tables = {name for name, _, _, _ in _SECTIONS}
    track_keys = set(_TRACK_COMMON) | {key for keys in _TRACK_PROVIDERS.values() for key in keys}
    expected = {
        "": set(_TOP_KEYS) - tables,
        "source": set(_SOURCE_KEYS) - {"shipped"} - {name.split(".")[1] for name in tables if name.startswith("source.")},
        "source.checksum": {*_CHECKSUM_KEYS, "optional"},
        "track": track_keys - {name.split(".")[1] for name in tables if name.startswith("track.")},
        "prepare": set(_PREPARE_KEYS),
        "shortcut": set(_SHORTCUT_KEYS),
        "shim": set(_SHIM_KEYS),
    }
    # A table of the format that is not a section shows up as an undocumented key of its parent.
    wrong = {name: sorted(set(keys) ^ {key for key, _, _ in _section_keys(name)}) for name, keys in expected.items()}
    wrong = {name: keys for name, keys in wrong.items() if keys}
    if wrong:  # pragma: no cover - guards a mistake made while editing the format
        raise RuntimeError(f"pkg.toml keys without an explanation, or explanations without a key: {wrong}")


def _section_keys(name: str) -> tuple[tuple[str, str, str], ...]:
    """Return the ``(key, example, explanation)`` rows of the section called *name*."""
    return next(keys for section, _, _, keys in _SECTIONS if section == name)


_check_sections()


def documented_manifest(data: Mapping[str, Any], heading: str = "") -> str:
    """Return ``pkg.toml`` text that holds *data* and names every other key of format 2, commented out with an example.

    Parameters
    ----------
    data : mapping
        The manifest as plain data (what ``tomllib.loads`` gives for it).
    heading : str, optional
        Comment lines (each starting with ``#``) put first, before the explanation of the file.

    Returns
    -------
    str
        The text; it parses back to exactly *data*.

    Raises
    ------
    ValueError
        If *data* holds a key or a table that format 2 does not have, or the old key ``shipped``.

    Examples
    --------
    Basic usage:

    >>> text = documented_manifest({"format": 2, "source": {"script": "pkg.local/populate.py"}})
    >>> "\\nformat = 2\\n" in text and "\\n[source]\\n" in text and "\\nscript = " in text
    True
    >>> "\\n# download_url = " in text and "\\n# [[shim]]\\n" in text
    True
    """
    # Refuse a key the format does not have before writing anything: it would be lost, or land in the wrong table.
    unknown = _unknown_keys(data)
    if unknown:
        raise ValueError(f"not keys of pkg.toml format 2: {', '.join(unknown)}")

    # The heading, then one block per table: its explanation and header, then each key, active or commented out.
    out = heading.splitlines()
    out += [
        "# Every key of pkg.toml format 2 is listed below. The keys this file sets are active; each other key is commented",
        '# out with an example: remove the leading "# " (of the key, and of its [table] if that is commented out too) to',
        "# use it. Explanations that name another kind of file say where the key belongs. `gupkg pkg check` validates the",
        '# file, and README.md ("pkg.toml reference") has the details.',
    ]
    for name, array, about, keys in _SECTIONS:
        value = _table_at(data, name)
        rows = (value or []) if array else ([value] if value is not None else [])
        header = f"[[{name}]]" if array else f"[{name}]"

        # A table the data has is written for real, row by row; the explanations go with its first row only.
        out.append("")
        if name and about:
            out += [f"# {line}" for line in about.splitlines()]
        for position, row in enumerate(rows):
            if position:
                out.append("")
            if name:
                out.append(header)
            out += _key_lines(keys, row, explain=position == 0)
        # A table the data lacks is shown commented out, with every key and its explanation.
        if not rows:
            if name:
                out.append(f"# {header}")
            out += _key_lines(keys, {}, explain=True)

    # The active lines must say exactly what the caller asked for: a value that would read back differently is a bug here.
    text = "\n".join(out) + "\n"
    if tomllib.loads(text) != dict(data):  # pragma: no cover - guards the writer itself
        raise ValueError("the written pkg.toml does not read back as the data it was written from")
    return text


def _key_lines(keys: tuple[tuple[str, str, str], ...], row: Mapping[str, Any], *, explain: bool) -> list[str]:
    """Return the lines of one table row: each key's explanation (when *explain*), then the key, active when *row* has it."""
    lines = []
    for key, example, text in keys:
        if explain:
            lines += [f"# {line}" for line in text.splitlines()]
        lines.append(f"{_bare(key)} = {_literal(row[key])}" if key in row else f"# {key} = {example}")
    return lines


def _table_at(data: Mapping[str, Any], name: str) -> Any:
    """Return the value of the dotted table *name* in *data* (*data* itself for ``""``), or ``None`` when it is absent."""
    value: Any = data
    for part in name.split(".") if name else ():
        if not isinstance(value, Mapping) or part not in value:
            return None
        value = value[part]
    return value


def _unknown_keys(data: Mapping[str, Any]) -> list[str]:
    """Return the dotted names of the keys and tables of *data* that no section of format 2 lists."""
    found = []
    for name, array, _, keys in _SECTIONS:
        value = _table_at(data, name)
        rows = (value if isinstance(value, list) else [value]) if value is not None else []
        # A key is known when its section lists it, or when it names a sub-table that is a section of its own.
        known = {key for key, _, _ in keys} | {
            section.rsplit(".", 1)[-1] for section, _, _, _ in _SECTIONS
            if section.count(".") == name.count(".") + (1 if name else 0) and section.startswith(f"{name}." if name else "")
        }
        for row in rows:
            if not isinstance(row, Mapping):
                found.append(name)
                continue
            found += [f"{name}.{key}" if name else key for key in row if key not in known]
    return found


def _literal(value: Any) -> str:
    """Return *value* as a TOML value; a table is written inline, so it stays on the line of its key."""
    if isinstance(value, Mapping):
        return "{ " + ", ".join(f"{_bare(key)} = {_literal(item)}" for key, item in value.items()) + " }" if value else "{}"
    if isinstance(value, list) and any(isinstance(item, Mapping) for item in value):
        return "[" + ", ".join(_literal(item) for item in value) + "]"
    return dumps_tables({"x": value}).strip()[len("x = "):]


def _bare(key: str) -> str:
    """Return *key* as a TOML key: bare when it can be, quoted otherwise."""
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else _literal(key)
