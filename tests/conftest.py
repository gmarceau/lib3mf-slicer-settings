from __future__ import annotations

import pytest
from plumbum import local
from plumbum.path.local import LocalPath

REAL_ROOT = local.path(__file__).dirname.dirname


@pytest.fixture
def tmp(tmp_path: object) -> LocalPath:
    return local.path(str(tmp_path))
