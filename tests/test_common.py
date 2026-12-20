"""text_patches (common.py), the splice behind the settings rewrite and the 3MF edits."""

from __future__ import annotations

from lib3mf_slicer_settings.common import text_patches


def test_text_patches_splices_whatever_the_order() -> None:
    """The one splice idiom, shared by the settings rewrite and the 3MF splices: regions are cut
    against the text as given, so a patch never shifts another's offsets, however the patches
    were handed over."""
    patches = [(1, 2, ""), (3, 5, "yy")]  # one region shrinking, one growing
    assert text_patches("aXbXXc", patches) == "abyyc"
    assert text_patches("aXbXXc", list(reversed(patches))) == "abyyc"
    assert text_patches("unchanged", []) == "unchanged"


def test_text_patches_at_one_point_keep_the_order_given() -> None:
    """Insertions at one point come out in the order given, and before a region starting there."""
    assert text_patches("ab", [(1, 1, "1"), (1, 1, "2"), (1, 1, "3")]) == "a123b"
    assert text_patches("aXb", [(1, 2, "y"), (1, 1, "1")]) == "a1yb"
    assert text_patches("aXb", [(1, 1, "1"), (1, 2, "y"), (1, 1, "2")]) == "a12yb"
    assert text_patches("aXb", [(2, 2, "1"), (1, 2, "y")]) == "ay1b"  # after a region ending there
