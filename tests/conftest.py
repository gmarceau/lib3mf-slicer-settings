from __future__ import annotations

import math
import os
import zipfile
from collections.abc import Callable

import pytest
from plumbum import local
from plumbum.path.local import LocalPath

import lib3mf_slicer_settings.sections as sections
from lib3mf_slicer_settings import swap
from lib3mf_slicer_settings.check import check_project
from lib3mf_slicer_settings.mesh import Vec
from lib3mf_slicer_settings.testing import box, creality_project, write_zip

REAL_ROOT = local.path(__file__).dirname.dirname

IDENTITY_AT = "1 0 0 0 1 0 0 0 1 {x} {y} {z}"
"""A 3MF `transform` attribute template: the identity rotation, translated by {x} {y} {z}."""
ROT_X_90 = "1 0 0 0 0 1 0 -1 0 {x} {y} {z}"  # y -> z, z -> -y
PLACED = IDENTITY_AT.format(x=0, y=0, z=1)
"""A 2 mm box (ONE_BOX) stands on the bed at the origin with this transform."""
ONE_BOX = box((-1, -1, -1), (1, 1, 1))
ONE_BOX_PLACED = [(ONE_BOX, PLACED)]
"""The `objects` of the one-box project: creality_project(path, ONE_BOX_PLACED, ...)."""


def _checked[**P, R](f: Callable[P, R], path_arg: int) -> Callable[P, R]:
    """`f`, then check_project on the 3MF it wrote (its argument `path_arg`): every reference
    in it must resolve."""

    def run(*args: P.args, **kwargs: P.kwargs) -> R:
        result = f(*args, **kwargs)
        path = args[path_arg]
        assert isinstance(path, (str, os.PathLike)) and check_project(path) == [], path
        return result

    return run


swap_meshes = _checked(swap.swap_meshes, 0)
"""The library's swap_meshes, then check_project on the project it wrote."""
put_3mfs = _checked(swap.put_3mfs, 1)
"""The library's put_3mfs, then check_project on dst."""


def close(a: Vec, b: Vec, tol: float = 1e-6) -> bool:
    return all(math.isclose(x, y, abs_tol=tol) for x, y in zip(a, b))


def replace_entry(path: LocalPath, name: str, data: str | bytes) -> None:
    """The 3MF `path` rewritten with entry `name`'s content replaced (a str as UTF-8)."""
    content = data.encode("utf-8") if isinstance(data, str) else data
    write_zip(path, {**zip_entries(path), name: content})


def undecodable_settings_project(tmp: LocalPath) -> LocalPath:
    """A one-object Creality project whose model_settings.config is not UTF-8."""
    project = tmp / "proj.3mf"
    creality_project(project, ONE_BOX_PLACED)
    replace_entry(project, "Metadata/model_settings.config", b'<config>\xff</config>')
    return project


def file_stamp(path: LocalPath) -> tuple[int, int]:
    """The inode and mtime of `path`. The library rewrites a file through a temp file, so a rewrite
    changes the inode even where the clock is too coarse to change the mtime: equal stamps mean the
    file was not touched."""
    stat = path.stat()
    return stat.st_ino, stat.st_mtime_ns


def zip_entries(path: LocalPath) -> dict[str, bytes]:
    """The entries of the 3MF at `path`, as name -> content bytes: the tests' one zip dump."""
    with zipfile.ZipFile(str(path)) as z:
        return {n: z.read(n) for n in z.namelist()}


@pytest.fixture(autouse=True)
def isolated_sections(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test classifies from sections.py's baseline alone: no slicer found (the real
    /Applications is never walked), no cache (the user's real cache dir is never read nor
    written), no memo left over from a previous test. Tests that exercise derivation or the
    cache patch _profiles_dir and _cache_path themselves, always to tmp."""
    monkeypatch.setattr(sections, "_profiles_dir", lambda: None)
    monkeypatch.setattr(sections, "_cache_path", lambda: None)
    sections.reset_memo()


@pytest.fixture
def tmp(tmp_path: object) -> LocalPath:
    return local.path(str(tmp_path))


@pytest.fixture
def one_box_project(tmp: LocalPath) -> LocalPath:
    """A Creality project of one 2 mm box (ONE_BOX), at tmp / "proj.3mf"."""
    project = tmp / "proj.3mf"
    creality_project(project, ONE_BOX_PLACED)
    return project
