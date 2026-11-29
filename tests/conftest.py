from __future__ import annotations

import zipfile

import pytest
from plumbum import local
from plumbum.path.local import LocalPath

import lib3mf_slicer_settings.sections as sections

REAL_ROOT = local.path(__file__).dirname.dirname

IDENTITY_AT = "1 0 0 0 1 0 0 0 1 {x} {y} {z}"
"""A 3MF `transform` attribute template: the identity rotation, translated by {x} {y} {z}."""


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
