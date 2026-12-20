"""In-place edits of XML entries: a parse that keeps the byte span of each element it is asked
for, and edits (`_XmlEdit`) applied at those spans, so the rest of each file stays byte for byte."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from ._zip import Package
from .common import ThreeMFError, text_patches

CORE_NS = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
PROD_NS = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
RELS_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def _q(tag: str, ns: str = CORE_NS) -> str:
    return f"{{{ns}}}{tag}"


def _entry(contents: Mapping[str, bytes], name: str, why: str) -> bytes:
    """The bytes of entry `name` of a 3MF: a ThreeMFError when there is no such entry (`why`
    names what needs it)."""
    if name not in contents:
        raise ThreeMFError(f"the 3MF has no {name} entry ({why})")
    return contents[name]


def _xml(data: bytes, what: str) -> ET.Element:
    """`data`, the bytes of the 3MF entry `what`, parsed as XML: a ThreeMFError when it is not
    valid XML."""
    try:
        return ET.fromstring(data)
    except ET.ParseError as e:
        raise ThreeMFError(f"{what} is not valid XML ({e})") from e


def _et_name(expat_name: str) -> str:
    """An element or attribute name as ElementTree spells it: expat with a namespace separator
    reports 'ns}tag', ET '{ns}tag'; a name in no namespace stays plain."""
    return "{" + expat_name if "}" in expat_name else expat_name


def _indent_start(data: bytes, tag_start: int) -> int:
    """The start of the run of spaces and tabs before the tag at `tag_start` (the tag itself when
    there is none): the position a splice replaces from, so the indentation is recovered."""
    i = tag_start
    while i > 0 and data[i - 1] in b" \t":
        i -= 1
    return i


def _tag_end(data: bytes, tag_start: int) -> int:
    """Just past the '>' that closes the start tag at `tag_start`, skipping quoted attribute
    values (a value may itself contain '>')."""
    i, quote = tag_start, b""
    while i < len(data):
        c = data[i : i + 1]
        if quote:
            quote = b"" if c == quote else quote
        elif c in (b'"', b"'"):
            quote = c
        elif c == b">":
            return i + 1
        i += 1
    raise ThreeMFError(f"an unterminated start tag at byte {tag_start}")  # expat rejects the file first


_Span = tuple[int, int]
"""A (start, end) byte range of a file, as the parse found it."""


@dataclass(frozen=True)
class _Replace:
    """Replace the bytes `span` with `text`."""

    span: _Span
    text: str


@dataclass(frozen=True)
class _Remove:
    """Remove the bytes `span`, with the indentation before it and the line break after it."""

    span: _Span


@dataclass(frozen=True)
class _InsertAfter:
    """Insert `text` as a line of its own after the element at `span`, at its indentation: only
    the first line of `text` gets that indentation, so a multi-line `text` carries its own for
    the lines after. Several _InsertAfter of one element come out in the order given."""

    span: _Span
    text: str


@dataclass(frozen=True)
class _SetAttribute:
    """Set the attribute `name` of the element at `span` to `value`: the existing value replaced,
    or the attribute added at the end of the start tag."""

    span: _Span
    name: str
    value: str


_XmlEdit = _Replace | _Remove | _InsertAfter | _SetAttribute
"""One in-place change to an XML file, at byte positions its parse (`_parse_spans`) found."""


def _apply_edits(raw: bytes, edits: Sequence[_XmlEdit], name: str) -> str:
    """`raw` (the bytes of entry `name`) decoded as UTF-8, with `edits` applied, each at the
    position the parse found, as if all at once: they may come in any order, but must not
    overlap (a ThreeMFError naming `name` when they do). Edits at one byte keep the order given:
    two _InsertAfter of one element come out in that order, and an insertion at the end of one
    element comes before an edit of the next that starts at that same byte (siblings with no
    whitespace between them)."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ThreeMFError(f"{name} is not valid UTF-8 ({e})") from e
    patches = sorted((_edit_patch(raw, edit) for edit in edits), key=lambda p: (p[0], p[1]))  # stable
    for (_, end, _), (start, _, _) in zip(patches, patches[1:]):  # an insertion (start == end) touches nothing
        if start < end:
            raise ThreeMFError(f"two edits of {name} overlap at byte {start}")
    ascii_only = raw.isascii()

    def char(offset: int) -> int:
        return offset if ascii_only else len(raw[:offset].decode("utf-8"))

    return text_patches(text, [(char(start), char(end), new) for start, end, new in patches])


def _xml_attr(value: str) -> str:
    """`value` escaped for a double-quoted XML attribute."""
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


# The attributes of a start tag, after its name: each name and its quoted value (group 2 holds the
# value with its quotes). A quoted value is read whole, so a '>' or '=' inside one is never a token.
_ATTRIBUTE_RE = re.compile(rb"""\s+([^\s=/>]+)\s*=\s*("[^"]*"|'[^']*')""")


def _edit_patch(raw: bytes, edit: _XmlEdit) -> tuple[int, int, str]:
    """`edit` as a (start, end, replacement) patch of `raw`, in bytes."""
    if isinstance(edit, _Replace):
        return edit.span[0], edit.span[1], edit.text
    if isinstance(edit, _Remove):
        start, end = edit.span
        while start > 0 and raw[start - 1 : start] in (b" ", b"\t"):
            start -= 1
        if raw[end : end + 2] == b"\r\n":
            end += 2
        elif raw[end : end + 1] == b"\n":
            end += 1
        return start, end, ""
    if isinstance(edit, _InsertAfter):
        element = raw[edit.span[0] : edit.span[1]]
        indent = element[: len(element) - len(element.lstrip(b" \t"))].decode("ascii")
        return edit.span[1], edit.span[1], "\n" + indent + edit.text
    tag_start = edit.span[0]
    while raw[tag_start : tag_start + 1] in (b" ", b"\t"):
        tag_start += 1
    tag_end = _tag_end(raw, tag_start)
    close = tag_end - 2 if raw[tag_end - 2 : tag_end] == b"/>" else tag_end - 1
    name_end = tag_start + 1
    while name_end < close and raw[name_end : name_end + 1] not in b" \t\r\n/>":
        name_end += 1
    for m in _ATTRIBUTE_RE.finditer(raw, name_end, close):
        if m.group(1).decode("utf-8") == edit.name:
            return m.start(2), m.end(2), '"' + _xml_attr(edit.value) + '"'
    return close, close, f' {edit.name}="{_xml_attr(edit.value)}"'


def _parse_spans(
    data: bytes, name: str, tags: Iterable[str]
) -> tuple[ET.Element, dict[ET.Element, _Span]]:
    """`data` (entry `name`) as an element tree, plus the span of every element whose tag (in ET
    spelling, '{ns}tag') is one of `tags` — from the start of its indentation to just past its
    end tag, or past the '/>' of a self-closing one. `_parse_model` is this for <mesh>; the
    multi-object swap also needs the spans of <object>, <item> and <component> in the model files
    and of <object>, <part>, <metadata> and <model_instance> in model_settings.config.
    ThreeMFError when `data` is not valid XML.

    A custom expat pass, not ET.fromstring: expat is the parser ET uses, so the tree is the same
    (and invalid XML is still a ThreeMFError), but the pass also keeps the byte offset of each
    tag — the position ET throws away, which the write path needs to splice exactly what the
    parse found: namespaces, quotes and attribute values are settled by the XML rules, not by a
    second grammar guessing how the file was written. The spans are byte offsets: `_apply_edits`
    converts them to positions in the decoded text."""
    wanted = frozenset(tags)
    stack: list[ET.Element] = []
    spans: dict[ET.Element, _Span] = {}
    pending: dict[ET.Element, int] = {}  # each element waiting for its end tag: its span's start
    root: ET.Element | None = None
    parser = expat.ParserCreate(namespace_separator="}")

    def start(expat_name: str, attrs: dict[str, str]) -> None:
        nonlocal root
        tag = _et_name(expat_name)
        attrib = {_et_name(k): v for k, v in attrs.items()}
        elem = ET.SubElement(stack[-1], tag, attrib) if stack else ET.Element(tag, attrib)
        if root is None:
            root = elem
        stack.append(elem)
        if tag in wanted:
            tag_start = parser.CurrentByteIndex  # the '<' of the start tag
            tag_end = _tag_end(data, tag_start)
            if data[tag_end - 2 : tag_end] == b"/>":  # <tag .../>: the tag is the whole element
                spans[elem] = (_indent_start(data, tag_start), tag_end)
            else:
                pending[elem] = _indent_start(data, tag_start)

    def end(expat_name: str) -> None:
        elem = stack.pop()
        start_byte = pending.pop(elem, None)
        if start_byte is not None:  # the parser sits at the '<' of the end tag
            spans[elem] = (start_byte, data.find(b">", parser.CurrentByteIndex) + 1)

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    try:
        parser.Parse(data, True)
    except expat.ExpatError as e:
        raise ThreeMFError(f"{name} is not valid XML ({e})") from e
    if root is None:  # expat already rejected a document without an element
        raise ThreeMFError(f"{name} is not valid XML (no root element)")
    return root, spans


def _render_edits(package: Package, edits: Mapping[str, Sequence[_XmlEdit]]) -> dict[str, str]:
    """The new text of each entry `edits` changes, its edits applied (`_apply_edits`).
    ThreeMFError when an entry is missing or is not UTF-8 text."""
    texts: dict[str, str] = {}
    for name, entry_edits in edits.items():
        if name not in package.contents:
            raise ThreeMFError(f"the 3MF has no {name} entry")
        texts[name] = _apply_edits(package.contents[name], entry_edits, name)
    return texts


def _indent(raw: bytes, span: _Span) -> str:
    """The indentation the element at `span` (which starts at its indentation) has."""
    element = raw[span[0] : span[1]]
    return element[: len(element) - len(element.lstrip(b" \t"))].decode("ascii")


def _prefix(raw: bytes, ns: str) -> str | None:
    """The prefix the XML file `raw` declares for the namespace `ns`; None when it declares none."""
    m = re.search(rb"""xmlns:([\w.-]+)\s*=\s*["']""" + re.escape(ns.encode()) + rb"""["']""", raw)
    return None if m is None else m.group(1).decode("ascii")


def _copy(raw: bytes, span: _Span) -> bytes:
    """The bytes of the element of `raw` at `span`, without its indentation: what an added
    element is copied from, its edits at positions in these bytes."""
    return raw[span[0] : span[1]].lstrip(b" \t")


def _whole(element: bytes) -> _Span:
    return (0, len(element))
