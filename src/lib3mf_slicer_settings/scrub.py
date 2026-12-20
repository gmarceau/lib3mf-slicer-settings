"""Absolute local paths in a 3MF.

Slicers record absolute local paths: `source_file` in Metadata/model_settings.config, and more in
the package's other text entries (a PrusaSlicer Slic3r_PE.config, a custom note). Those paths
name local folders and must not be published, so `scrub_paths` cuts them down to the bare file
name wherever they sit — in the same entries `private_paths` scans. So do `swap_mesh` and
`swap_meshes` (hence `put_3mf` and `put_3mfs` when they swap), unless `scrub=False`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from typing import NamedTuple

from plumbum.path.local import LocalPath

from ._zip import Package, read_package, write_package
from .common import StrPath, text_patches

# Runs of text that may hold an absolute path. They start where a path can start, never just
# after a path character ('</tag' is not a path start), and only with a path's shape: a drive
# letter, its colon and a separator (C:\, E:/), or one or two separators (UNC), a first folder
# name of plain name characters and the separator after it (/Users/, /etc/, \\server\). That
# shape keeps out G-code and template arithmetic — {speed/2.4053*60}, /[layer_count],
# {(a)/2*(b)/3} — and escaped HTML in descriptions (&lt;/a&gt;): their first "folder" stops at a
# character no folder name has. A run then goes to the next quote, angle bracket, newline, or
# comma or semicolon followed by a space (prose list punctuation; a comma inside a path has no
# space after it). A file URL (file:///Users/x, file://C:/x, file:///C:/x) is one candidate: its
# `file:` and slashes come first, outside group `path`, which holds the path itself.
# is_absolute() decides which of them are paths.
PATH_CANDIDATE_RE = re.compile(
    r'(?<![\w.:/\\~<])(?i:file:/{0,3})?'
    r'(?P<path>(?:[A-Za-z]:[/\\]|[/\\]{1,2}[\w.@~$-]+[/\\])(?:[^,;"<>\r\n]|[,;](?![ \t]))*)'
)
# What a part name looks like in the 3MF's own XML: the value of a Target (rels files), PartName
# ([Content_Types].xml) or p:path (component) attribute, or a rooted path starting in one of the
# package's top folders. Such a name points inside the zip, whether or not that entry exists.
PART_ATTRIBUTE_STARTS = tuple(f"{name}={quote}" for name in ("Target", "PartName", "p:path") for quote in "\"'")
PACKAGE_FOLDER_RE = re.compile(r"[/\\](?:3D|Metadata|_rels)[/\\]")
# A JSON string literal, escapes included. Scanned from the start of a valid JSON text, every
# match is one whole string: outside strings, JSON has no quote character.
JSON_STRING_RE = re.compile(r'"(?:[^"\\]|\\.)*"', re.DOTALL)


def _bare_name(path: str) -> str:
    """A matched absolute path cut to its file name: whatever follows its last separator."""
    return path.replace("\\", "/").rsplit("/", 1)[-1]


def _names_a_part(text: str, m: re.Match[str], parts: frozenset[str]) -> bool:
    """Whether the PATH_CANDIDATE_RE match `m` in `text` names a part of the 3MF, not a file.
    Part names start like absolute paths, and a rels Target or a component's p:path may name an
    entry that is not in the zip, so a part name is any of: an entry of the zip (`parts`), a
    value right after a part-name attribute, or a path in one of the package's top folders. A
    file URL always names a file."""
    path = m["path"]
    return m.group() == path and (
        path[1:] in parts
        or text.endswith(PART_ATTRIBUTE_STARTS, 0, m.start())
        or PACKAGE_FOLDER_RE.match(path) is not None
    )


def _path_matches(text: str, parts: frozenset[str]) -> list[re.Match[str]]:
    """The runs of `text` that hold an absolute path (a file URL included), as its
    PATH_CANDIDATE_RE matches whose `path` plumbum's LocalPath(...).is_absolute() accepts and
    that name no part of the 3MF. LocalPath, not as_path: as_path goes through local.path(),
    which joins a relative path onto the current directory — every run would come out
    absolute."""
    return [
        m
        for m in PATH_CANDIDATE_RE.finditer(text)
        if not _names_a_part(text, m, parts) and LocalPath(m["path"]).is_absolute()
    ]


def _scrubbed_plain_text(text: str, parts: frozenset[str]) -> tuple[str, list[str]]:
    """`text`, read as is, with every absolute path cut to its bare file name, and the paths cut."""
    matches = _path_matches(text, parts)
    patches = [(m.start(), m.end(), _bare_name(m.group())) for m in matches]
    return text_patches(text, patches), [m.group() for m in matches]


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _scrubbed_text(text: str, parts: frozenset[str]) -> tuple[str, list[str]]:
    """`text` with every absolute path cut to its bare file name — the write side of what
    `private_paths` reports — and the paths cut. A JSON text (a slicer's project_settings.config)
    is scanned string value by string value, decoded: in the raw text an escape is a backslash
    — a newline in a G-code value is backslash + n — and would read as a Windows separator, while
    a real Windows path is doubled up (C:\\\\Users). Only a string holding a path is re-encoded;
    the rest of the text is left byte for byte."""
    if not _is_json(text):
        return _scrubbed_plain_text(text, parts)
    patches: list[tuple[int, int, str]] = []
    found: list[str] = []
    for literal in JSON_STRING_RE.finditer(text):
        scrubbed, paths = _scrubbed_plain_text(json.loads(literal.group()), parts)
        if paths:
            patches.append((literal.start(), literal.end(), json.dumps(scrubbed, ensure_ascii=False)))
            found += paths
    return text_patches(text, patches), found


def _utf8_entries(package: Package, texts: Mapping[str, str] = {}) -> Iterator[tuple[str, str]]:
    """Every entry of `package` as UTF-8 text, in order — `texts`' new version of an entry when
    one was computed, its stored bytes otherwise — skipping the entries that are not text. The
    one scan both sides of the private-path check share: what `private_paths` reports and what
    the scrubber rewrites are the same entries, and what neither can read is skipped by both."""
    for name, data in package.contents.items():
        if name in texts:
            yield name, texts[name]
            continue
        try:
            yield name, data.decode("utf-8")
        except UnicodeDecodeError:
            continue


def _scrubbed_entries(
    package: Package, texts: Mapping[str, str], added: Mapping[str, str] = {}
) -> tuple[dict[str, str], dict[str, str], int]:
    """`texts` (the entries of `package` to rewrite, name to text) and `added` (the entries to
    add), with every entry of `package`, as `texts` leaves it, whose text holds an absolute path
    joined to the first, and those paths cut to bare file names in both; and how many paths were
    cut. The names of the added entries are entries of the 3MF too, never paths to cut."""
    scrubbed = dict(texts)
    scrubbed_added = dict(added)
    changed = 0
    parts = frozenset(package.contents) | frozenset(added)
    for out, entries in ((scrubbed, _utf8_entries(package, texts)), (scrubbed_added, added.items())):
        for name, text in entries:
            patched, paths = _scrubbed_text(text, parts)
            if paths:
                out[name] = patched
                changed += len(paths)
    return scrubbed, scrubbed_added, changed


class PrivatePath(NamedTuple):
    """One absolute local path `private_paths` found."""

    entry: str
    """The name of the zip entry whose text holds it."""
    path: str
    """The path as written there (a whole `file://` URL, for one)."""


def private_paths(path: StrPath) -> list[PrivatePath]:
    """The absolute local paths found in the text entries of a 3MF, entry by entry and sorted
    within an entry. Entries that are not UTF-8 text (thumbnails, pictures, ...) are skipped, and
    so are the 3MF's own part names (a `Target`, `PartName` or `p:path` value, a path in /3D,
    /Metadata or /_rels, an entry of the zip): they start like absolute paths but name parts,
    not files."""
    package = read_package(path)
    parts = frozenset(package.contents)
    found: list[PrivatePath] = []
    for name, text in _utf8_entries(package):
        found += [PrivatePath(name, match) for match in sorted(set(_scrubbed_text(text, parts)[1]))]
    return found


def scrub_paths(path: StrPath) -> int:
    """Replaces the absolute paths of a 3MF by bare file names, wherever they sit in its text
    entries — the same entries `private_paths` scans, so a path it reports is always one the
    scrub can cut (entries that are not UTF-8 text are skipped by both). Returns how many were
    replaced (0: the file is left untouched)."""
    package = read_package(path)
    texts, _, changed = _scrubbed_entries(package, {})
    if changed:
        write_package(path, package, texts)
    return changed
