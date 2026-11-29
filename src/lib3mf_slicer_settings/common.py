"""Basics shared by every module: the error, path type, number format and text splicing."""

from __future__ import annotations

import os
from collections.abc import Iterable

from plumbum import local
from plumbum.path.local import LocalPath

StrPath = str | os.PathLike[str]
"""A path argument: plumbum LocalPath, pathlib.Path or str."""


class ThreeMFError(Exception):
    """The only exception the library raises: a 3MF that isn't what it should be, or a bad setting."""


def as_path(path: StrPath) -> LocalPath:
    """`path` as a plumbum LocalPath."""
    return local.path(os.fspath(path))


def format_number(x: float) -> str:
    """A number as slicers write it: up to 9 significant digits, no trailing zeros, no "-0"."""
    text = f"{x:.9g}"
    return "0" if text == "-0" else text


def text_patches(text: str, patches: Iterable[tuple[int, int, str]]) -> str:
    """`text` with each (start, end, replacement) region replaced, spliced back to front — the
    last region first — so one patch never shifts the offsets of those still to come. The
    patches may come in any order, but each must be computed against `text` as given, reading
    only within its own region, and the regions must not overlap."""
    for start, end, replacement in sorted(patches, key=lambda p: p[0], reverse=True):
        text = text[:start] + replacement + text[end:]
    return text
