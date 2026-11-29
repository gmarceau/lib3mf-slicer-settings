from __future__ import annotations

import zipfile

import pytest
from plumbum import local
from plumbum.path.local import LocalPath

REAL_ROOT = local.path(__file__).dirname.dirname

IDENTITY_AT = "1 0 0 0 1 0 0 0 1 {x} {y} {z}"
"""A 3MF `transform` attribute template: the identity rotation, translated by {x} {y} {z}."""


def zip_entries(path: LocalPath) -> dict[str, bytes]:
    """The entries of the 3MF at `path`, as name -> content bytes: the tests' one zip dump."""
    with zipfile.ZipFile(str(path)) as z:
        return {n: z.read(n) for n in z.namelist()}


@pytest.fixture
def tmp(tmp_path: object) -> LocalPath:
    return local.path(str(tmp_path))
