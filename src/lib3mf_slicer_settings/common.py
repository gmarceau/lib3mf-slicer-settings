"""Basics shared by every module: the error, path type and number format."""

from __future__ import annotations

import os

from plumbum import local
from plumbum.path.local import LocalPath

PathLike = str | os.PathLike[str]  # plumbum LocalPath, pathlib.Path or str


class ThreeMFError(Exception):
    pass


def as_path(path: PathLike) -> LocalPath:
    return local.path(os.fspath(path))


def format_number(x: float) -> str:
    """A number as slicers write it: up to 9 significant digits, no trailing zeros, no "-0"."""
    text = f"{x:.9g}"
    return "0" if text == "-0" else text
