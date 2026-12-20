"""In-place XML edits: the spans the parse keeps, and the edits applied at them (_xmledit.py)."""

from __future__ import annotations

import pytest

from lib3mf_slicer_settings._xmledit import _apply_edits, _InsertAfter, _parse_spans, _Remove, _Replace, _SetAttribute, _Span, _XmlEdit
from lib3mf_slicer_settings.common import ThreeMFError

# ---------------------------------------------------------------- spans and edits


DOC = (
    '<config>\n  <object id="1">\n    <metadata key="name" value="a"/>\n'
    "    <part id='2'><metadata key=\"x\" value=\"1\"></metadata></part>\n  </object>\n</config>\n"
).encode()


def _spans(data: bytes) -> dict[str, _Span]:
    spans = _parse_spans(data, "doc", ("object", "metadata", "part")).spans
    return {f"{e.tag}:{e.get('key') or e.get('id')}": span for e, span in spans.items()}


def test_parse_spans_cover_indentation_and_end_tag() -> None:
    spans = _spans(DOC)
    obj = spans["object:1"]
    assert obj.indent(DOC) == "  " and obj.element(DOC).startswith(b'<object id="1">') and obj.element(DOC).endswith(b"</object>")
    name = spans["metadata:name"]
    assert (name.indent(DOC), name.element(DOC)) == ("    ", b'<metadata key="name" value="a"/>')
    x = spans["metadata:x"]
    assert (x.indent(DOC), x.element(DOC)) == ("", b'<metadata key="x" value="1"></metadata>')  # no indentation before it


def test_parse_spans_rejects_bad_xml() -> None:
    with pytest.raises(ThreeMFError, match="doc is not valid XML"):
        _parse_spans(b"<config>", "doc", ("object",))


def test_set_attribute_replaces_or_adds() -> None:
    spans = _spans(DOC)
    text = _apply_edits(
        DOC,
        [
            _SetAttribute(spans["metadata:name"], "value", 'b&"c'),
            _SetAttribute(spans["metadata:x"], "value", "2"),
            _SetAttribute(spans["part:2"], "subtype", "normal_part"),
        ],
        "doc",
    )
    assert '<metadata key="name" value="b&amp;&quot;c"/>' in text
    assert '<metadata key="x" value="2"></metadata>' in text
    assert "<part id='2' subtype=\"normal_part\">" in text


def test_remove_and_insert_after_keep_the_lines() -> None:
    spans = _spans(DOC)
    text = _apply_edits(
        DOC,
        [_Remove(spans["metadata:name"]), _InsertAfter(spans["object:1"], '<object id="3"/>')],
        "doc",
    )
    assert text == (
        '<config>\n  <object id="1">\n'
        "    <part id='2'><metadata key=\"x\" value=\"1\"></metadata></part>\n  </object>\n"
        '  <object id="3"/>\n</config>\n'
    )


def test_edits_after_non_ascii_text_land_in_place() -> None:
    data = '<config>\n  <object id="é"/>\n  <metadata key="k" value="1"/>\n</config>\n'.encode()
    spans = _parse_spans(data, "doc", ("metadata",)).spans
    (span,) = spans.values()
    assert _apply_edits(data, [_Replace(span, "<x/>")], "doc") == '<config>\n  <object id="é"/>\n  <x/>\n</config>\n'


def test_insertions_after_one_element_keep_the_order_given() -> None:
    spans = _spans(DOC)
    text = _apply_edits(
        DOC, [_InsertAfter(spans["object:1"], f'<object id="{k}"/>') for k in (3, 4, 5)], "doc"
    )
    assert text.endswith('  </object>\n  <object id="3"/>\n  <object id="4"/>\n  <object id="5"/>\n</config>\n')


SIBLINGS = b'<model><build><item objectid="1"/><item objectid="2"/></build></model>'


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("remove", '<item objectid="1"/>\n<item objectid="3"/>'),
        ("replace", '<item objectid="1"/>\n<item objectid="3"/><x/>'),
        ("set", '<item objectid="1"/>\n<item objectid="3"/><item objectid="9"/>'),
    ],
)
def test_insertion_before_an_edit_of_the_next_sibling_at_the_same_byte(kind: str, expected: str) -> None:
    """Siblings with no whitespace between them: the insertion after the first ends where the
    second's edit starts. The insertion comes first, and the edit is applied whole."""
    spans = _parse_spans(SIBLINGS, "doc", ("item",)).spans
    first, second = sorted(spans.values())
    assert first.end == second.indent_start == second.tag_start
    insert = _InsertAfter(first, '<item objectid="3"/>')
    kinds: dict[str, _XmlEdit] = {
        "remove": _Remove(second), "replace": _Replace(second, "<x/>"), "set": _SetAttribute(second, "objectid", "9")
    }
    edit = kinds[kind]
    for edits in ([insert, edit], [edit, insert]):
        assert _apply_edits(SIBLINGS, edits, "doc") == f"<model><build>{expected}</build></model>"


def test_overlapping_edits_are_refused() -> None:
    spans = _spans(DOC)
    with pytest.raises(ThreeMFError, match="two edits of doc overlap"):
        _apply_edits(DOC, [_Remove(spans["object:1"]), _SetAttribute(spans["metadata:name"], "value", "z")], "doc")
