"""Basics shared by every module: the error, path type, 3MF entry names, number format and text
splicing."""

from __future__ import annotations

import os
from collections.abc import Iterable, Iterator
from contextlib import contextmanager

from plumbum import local
from plumbum.path.local import LocalPath

StrPath = str | os.PathLike[str]
"""A path argument: plumbum LocalPath, pathlib.Path or str."""


PROJECT_SETTINGS = "Metadata/project_settings.config"
"""A slicer project's print settings (JSON)."""
MODEL_SETTINGS = "Metadata/model_settings.config"
"""A slicer project's per-object settings and names (XML)."""
DEFAULT_ROOT_MODEL = "3D/3dmodel.model"
"""The root model file."""
MODEL_RELS = "3D/_rels/3dmodel.model.rels"
"""The rels of the root model: one Relationship per model file its components reference."""


class ThreeMFError(Exception):
    """The only exception the library raises: a 3MF that isn't what it should be, or a bad setting."""


@contextmanager
def _named(path: StrPath) -> Iterator[None]:
    """A ThreeMFError raised inside has its message prefixed with `path`."""
    try:
        yield
    except ThreeMFError as e:
        raise ThreeMFError(f"{path}: {e}") from e


def _line_indent(text: str, at: int) -> str:
    """The spaces and tabs that start the line of `text` holding position `at`."""
    line = text[text.rfind("\n", 0, at) + 1 : at]
    return line[: len(line) - len(line.lstrip(" \t"))]


def as_path(path: StrPath) -> LocalPath:
    """`path` as a plumbum LocalPath."""
    return local.path(os.fspath(path))


def format_number(x: float) -> str:
    """A number as slicers write it: up to 9 significant digits, no trailing zeros, no "-0"."""
    text = f"{x:.9g}"
    return "0" if text == "-0" else text


def text_patches(text: str, patches: Iterable[tuple[int, int, str]]) -> str:
    """`text` with each (start, end, replacement) region replaced, built front to back from the
    patches sorted by (start, end), so no patch shifts another's offsets. The patches may come in
    any order, but each must be computed against `text` as given, reading only within its own
    region, and the regions must not overlap. Patches at one point keep the order given: several
    insertions (start == end) at one point come out in that order, and before a region that
    starts there."""
    pieces: list[str] = []
    done = 0
    for start, end, replacement in sorted(patches, key=lambda p: (p[0], p[1])):  # stable: ties keep their order
        pieces += [text[done:start], replacement]
        done = end
    return "".join(pieces) + text[done:]
