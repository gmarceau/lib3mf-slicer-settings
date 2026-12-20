from __future__ import annotations

import math
import zipfile

import pytest
from plumbum import local
from plumbum.path.local import LocalPath

import lib3mf_slicer_settings.sections as sections
from lib3mf_slicer_settings.mesh import Vec
from lib3mf_slicer_settings.testing import box, creality_project, write_zip

REAL_ROOT = local.path(__file__).dirname.dirname

IDENTITY_AT = "1 0 0 0 1 0 0 0 1 {x} {y} {z}"
"""A 3MF `transform` attribute template: the identity rotation, translated by {x} {y} {z}."""
ROT_X_90 = "1 0 0 0 0 1 0 -1 0 {x} {y} {z}"  # y -> z, z -> -y


def close(a: Vec, b: Vec, tol: float = 1e-6) -> bool:
    return all(math.isclose(x, y, abs_tol=tol) for x, y in zip(a, b))


def replace_entry(path: LocalPath, name: str, data: str | bytes) -> None:
    """The 3MF `path` rewritten with entry `name`'s content replaced (a str as UTF-8)."""
    content = data.encode("utf-8") if isinstance(data, str) else data
    write_zip(path, {**zip_entries(path), name: content})


def undecodable_settings_project(tmp: LocalPath) -> LocalPath:
    """A one-object Creality project whose model_settings.config is not UTF-8."""
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    replace_entry(project, "Metadata/model_settings.config", b'<config>\xff</config>')
    return project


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
