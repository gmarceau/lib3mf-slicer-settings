from __future__ import annotations

from lib3mf_slicer_settings.common import text_patches


def test_text_patches_splices_back_to_front_whatever_the_order() -> None:
    """The one splice idiom, shared by the settings rewrite and the 3MF splices: regions are cut
    against the text as given, so a patch never shifts another's offsets — the last region is
    spliced first, however the patches were handed over."""
    patches = [(1, 2, ""), (3, 5, "yy")]  # one region shrinking, one growing
    assert text_patches("aXbXXc", patches) == "abyyc"
    assert text_patches("aXbXXc", list(reversed(patches))) == "abyyc"
    assert text_patches("unchanged", []) == "unchanged"
