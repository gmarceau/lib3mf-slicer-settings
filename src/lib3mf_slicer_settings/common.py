"""Basics shared by every module: the error, path type and number format."""

from __future__ import annotations

import os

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
