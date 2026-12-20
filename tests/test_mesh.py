"""Meshes, STL reading, transforms and paint codes (mesh.py)."""

from __future__ import annotations

from pathlib import Path

import pytest
from plumbum.path.local import LocalPath

from lib3mf_slicer_settings.common import ThreeMFError
from lib3mf_slicer_settings.mesh import MAX_FILAMENT, Affine, Mesh, Seam, Vec, paint_color_code
from lib3mf_slicer_settings.project import read_mesh
from lib3mf_slicer_settings.testing import (
    binary_stl,
    box,
)

from .conftest import ROT_X_90, close

# ---------------------------------------------------------------- transforms


def test_affine_linear_and_shifted() -> None:
    placed = Affine.parse(ROT_X_90.format(x=10, y=20, z=30))
    assert placed.linear().apply((0, 1, 0)) == (0, 0, 1)
    assert placed.linear().shifted((10, 20, 30)) == placed


def test_affine_apply_and_compose() -> None:
    move = Affine.parse("1 0 0 0 1 0 0 0 1 10 20 30")
    rot = Affine.parse(ROT_X_90.format(x=0, y=0, z=0))
    assert move.apply((1, 2, 3)) == (11, 22, 33)
    assert rot.apply((0, 1, 0)) == (0, 0, 1)
    assert rot.apply((0, 0, 1)) == (0, -1, 0)
    both = rot.then(move)  # rotate, then move
    assert close(both.apply((0, 1, 0)), (10, 20, 31))


def test_affine_solve_linear_inverts() -> None:
    t = Affine.parse("0 2 0 -3 0 0 0 0 0.5 7 8 9")
    d = t.solve_linear((1, 2, 3))
    assert close(_sub(t.apply(d), t.apply((0, 0, 0))), (1, 2, 3))


def _sub(a: Vec, b: Vec) -> Vec:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def test_affine_parse_rejects_garbage() -> None:
    with pytest.raises(ThreeMFError):
        Affine.parse("1 2 3")


# ---------------------------------------------------------------- reading


def test_read_binary_stl_dedupes_vertices(tmp: LocalPath) -> None:
    binary_stl(tmp / "b.stl", box((0, 0, 0), (1, 2, 3)))
    mesh = read_mesh(tmp / "b.stl")
    assert len(mesh.vertices) == 8 and len(mesh.triangles) == 12
    assert mesh.size() == (1, 2, 3)


def test_read_ascii_stl(tmp: LocalPath) -> None:
    (tmp / "a.stl").write(
        "solid x\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 1 0 0\nvertex 0 1 0\n"
        "endloop\nendfacet\nendsolid x\n",
        encoding="utf-8",
    )
    mesh = read_mesh(tmp / "a.stl")
    assert mesh.triangles == [(0, 1, 2)] and mesh.size() == (1, 1, 0)


@pytest.mark.parametrize("header", [b"\0" * 80, b"solid made by a CAD tool".ljust(80, b" ")])
def test_read_binary_stl_with_trailing_padding(tmp: LocalPath, header: bytes) -> None:
    binary_stl(tmp / "b.stl", box((0, 0, 0), (1, 2, 3)))
    data = bytearray(Path(tmp / "b.stl").read_bytes())
    data[:80] = header
    (tmp / "exact.stl").write(bytes(data), mode="wb")
    (tmp / "padded.stl").write(bytes(data) + b"\0" * 7, mode="wb")
    # Binary whenever the declared count fits the file: exact length or padding, "solid" header or not.
    assert len(read_mesh(tmp / "exact.stl").triangles) == 12
    assert read_mesh(tmp / "padded.stl").size() == (1, 2, 3)


def test_read_stl_without_triangles_is_an_error(tmp: LocalPath) -> None:
    (tmp / "junk.stl").write(b"not an stl at all", mode="wb")
    with pytest.raises(ThreeMFError, match="no triangles"):
        read_mesh(tmp / "junk.stl")


def test_ascii_stl_with_non_number_vertices_is_a_threemf_error(tmp: LocalPath) -> None:
    (tmp / "garbage.stl").write(
        "solid x\nfacet normal 0 0 1\nouter loop\nvertex a b c\nendloop\nendfacet\nendsolid x\n",
        encoding="utf-8",
    )
    with pytest.raises(ThreeMFError, match="a vertex of the ASCII STL is not a number"):
        read_mesh(tmp / "garbage.stl")


def test_ascii_stl_with_leftover_vertices_is_a_threemf_error(tmp: LocalPath) -> None:
    (tmp / "a.stl").write(
        "solid x\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 1 0 0\nvertex 0 1 0\nvertex 9 9 9\n"
        "endloop\nendfacet\nendsolid x\n",
        encoding="utf-8",
    )
    with pytest.raises(ThreeMFError, match="the ASCII STL has 4 vertices, not a multiple of 3"):
        read_mesh(tmp / "a.stl")  # the trailing vertex is not silently dropped


# ---------------------------------------------------------------- paint codes


@pytest.mark.parametrize(
    ("filament", "code"),
    [(1, "4"), (2, "8"), (3, "0C"), (4, "1C"), (5, "2C"), (16, "DC"), (17, "EC"), (18, "0FC"), (32, "EFC")],
)
def test_paint_color_code(filament: int, code: str) -> None:
    assert paint_color_code(filament) == code


@pytest.mark.parametrize("filament", [0, -1, MAX_FILAMENT + 1, True])
def test_paint_color_code_out_of_range(filament: int) -> None:
    with pytest.raises(ThreeMFError, match="not a whole number"):
        paint_color_code(filament)


def test_mesh_colors_are_validated() -> None:
    b = box((0, 0, 0), (1, 1, 1))
    assert Mesh(b.vertices, b.triangles).colors is None
    with pytest.raises(ThreeMFError, match="12 triangles but 11 colors"):
        Mesh(b.vertices, b.triangles, [1] * 11)
    with pytest.raises(ThreeMFError, match="color 33 of triangle 5"):
        Mesh(b.vertices, b.triangles, [1] * 5 + [33] + [1] * 6)
    with pytest.raises(ThreeMFError, match="color -1 of triangle 0"):
        Mesh(b.vertices, b.triangles, [-1] + [1] * 11)


# ---------------------------------------------------------------- per-triangle seam paint


def test_mesh_seams_are_validated() -> None:
    b = box((0, 0, 0), (1, 1, 1))
    assert Mesh(b.vertices, b.triangles).seams is None
    with pytest.raises(ThreeMFError, match="12 triangles but 11 seam marks"):
        Mesh(b.vertices, b.triangles, seams=[0] * 11)
    with pytest.raises(ThreeMFError, match="seam mark 3 of triangle 2"):
        Mesh(b.vertices, b.triangles, seams=[0, 0, 3] + [0] * 9)
    with pytest.raises(ThreeMFError, match="seam mark True of triangle 0"):
        Mesh(b.vertices, b.triangles, seams=[True] + [0] * 11)


def test_mesh_without_any_paint_has_none() -> None:
    b = box((0, 0, 0), (1, 1, 1))
    mesh = Mesh(b.vertices, b.triangles, [0] * 12, [Seam.NONE] * 12)
    assert mesh.colors is None and mesh.seams is None
    assert mesh == Mesh(b.vertices, b.triangles)
