"""Triangle meshes, STL reading and 3MF transforms.

A mesh can carry per-triangle filament colours (`Mesh.colors`): swap_mesh writes each painted
triangle's filament as the `paint_color` attribute the slicers use for multi-colour paint (their
TriangleSelector serialisation, `paint_color_code`), so the slicer prints the part in those
colours. Unpainted triangles print with the object's own filament. Likewise per-triangle seam
paint (`Mesh.seams`): written as `paint_seam`, it tells the slicer where the seam must go
(Seam.ENFORCE) or must not go (Seam.BLOCK).
"""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass
from enum import IntEnum

from .common import StrPath, ThreeMFError, as_path

Vec = tuple[float, float, float]
"""A point or vector (x, y, z), in mm."""
Tri = tuple[int, int, int]
"""A triangle: the indices of its 3 vertices into `Mesh.vertices`."""


PAINT_COLOR_ATTR = "paint_color"
PAINT_SEAM_ATTR = "paint_seam"


class Seam(IntEnum):
    """A triangle's seam mark: the slicer's EnforcerBlockerType."""

    NONE = 0
    """The slicer decides."""
    ENFORCE = 1
    """The seam must go there: ENFORCER, written "4"."""
    BLOCK = 2
    """The seam must not go there: BLOCKER, written "8"."""


SEAM_ENFORCE = Seam.ENFORCE
"""Alias of Seam.ENFORCE."""
SEAM_BLOCK = Seam.BLOCK
"""Alias of Seam.BLOCK."""
MAX_FILAMENT = 32
"""The highest filament a triangle can be painted with: OrcaSlicer's EnforcerBlockerType::ExtruderMax."""


# ---------------------------------------------------------------- meshes


def paint_color_code(filament: int) -> str:
    """The `paint_color` attribute value that paints a whole (unsplit) triangle with `filament`
    (1-based), as Creality Print / OrcaSlicer / Bambu Studio write it — their TriangleSelector
    serialisation, read from the end one hex digit at a time. The low 2 bits of the last digit are
    the number of split sides (0 here), the high 2 bits the state: filaments 1 and 2 fit there
    ("4", "8"); 3 says "extended", and the digit before holds filament-3 for filaments 3..17
    ("0C".."EC"), or F followed (to its left) by filament-18 for 18..32 ("0FC".."EFC").
    ThreeMFError outside 1..MAX_FILAMENT."""
    if isinstance(filament, bool) or not isinstance(filament, int) or not 1 <= filament <= MAX_FILAMENT:
        raise ThreeMFError(f"filament {filament!r} is not a whole number in 1..{MAX_FILAMENT}")
    return _state_code(filament)


def _state_code(state: int) -> str:
    """The TriangleSelector code of a whole triangle in `state` (1..MAX_FILAMENT): a filament for
    `paint_color`, a Seam for `paint_seam`."""
    if state < 3:
        return f"{state << 2:X}"
    if state <= 17:
        return f"{state - 3:X}C"
    return f"{state - 18:X}FC"


_FILAMENT_OF_CODE = {_state_code(f): f for f in range(1, MAX_FILAMENT + 1)}
_SEAM_OF_CODE = {_state_code(s): s for s in (Seam.ENFORCE, Seam.BLOCK)}


@dataclass(frozen=True)
class Mesh:
    """A triangle mesh: vertices shared by the triangles, in mm, with optional per-triangle
    filament colours and seam marks."""

    vertices: list[Vec]
    """The mesh's points, in mm."""
    triangles: list[Tri]
    """The mesh's triangles, as indices into `vertices`."""
    colors: list[int] | None = None
    """One filament number per triangle (1-based, up to MAX_FILAMENT), or 0 for a triangle left
    unpainted (it prints with the object's own filament); None when the mesh has no colours (an
    all-zero list is made None). swap_mesh writes them as `paint_color` attributes. ThreeMFError
    at construction when the list is not as long as `triangles`, or holds a value that is not a
    whole number in 0..MAX_FILAMENT."""
    seams: list[int] | None = None
    """One Seam per triangle: ENFORCE (the seam goes there), BLOCK (it must not), or NONE (the
    slicer decides), made Seam values; None when the mesh has no seam paint (an all-NONE list is
    made None). swap_mesh writes them as `paint_seam` attributes. ThreeMFError at construction
    when the list is not as long as `triangles`, or holds another value."""

    def __post_init__(self) -> None:
        if self.colors is not None:
            if len(self.colors) != len(self.triangles):
                raise ThreeMFError(f"the mesh has {len(self.triangles)} triangles but {len(self.colors)} colors")
            for i, c in enumerate(self.colors):
                if isinstance(c, bool) or not isinstance(c, int) or not 0 <= c <= MAX_FILAMENT:
                    raise ThreeMFError(f"color {c!r} of triangle {i} is not a filament number in 0..{MAX_FILAMENT}")
        if self.seams is not None:
            if len(self.seams) != len(self.triangles):
                raise ThreeMFError(f"the mesh has {len(self.triangles)} triangles but {len(self.seams)} seam marks")
            for i, s in enumerate(self.seams):
                if isinstance(s, bool) or s not in tuple(Seam):
                    raise ThreeMFError(f"seam mark {s!r} of triangle {i} is not a Seam")
        # No paint at all reads back as None: make it None here too, so meshes compare equal.
        if self.colors is not None and not any(self.colors):
            object.__setattr__(self, "colors", None)
        if self.seams is not None:
            object.__setattr__(self, "seams", [Seam(s) for s in self.seams] if any(self.seams) else None)

    def bbox(self) -> tuple[Vec, Vec]:
        """The (lowest corner, highest corner) of the axis-aligned bounding box. ThreeMFError when empty."""
        if not self.vertices:
            raise ThreeMFError("empty mesh")
        xs, ys, zs = zip(*self.vertices)
        return (min(xs), min(ys), min(zs)), (max(xs), max(ys), max(zs))

    def center(self) -> Vec:
        """The middle of the bounding box."""
        lo, hi = self.bbox()
        return _scale(_add(lo, hi), 0.5)

    def size(self) -> Vec:
        """The bounding box size (x, y, z)."""
        lo, hi = self.bbox()
        return _sub(hi, lo)


def _add(a: Vec, b: Vec) -> Vec:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _sub(a: Vec, b: Vec) -> Vec:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _scale(a: Vec, k: float) -> Vec:
    return (a[0] * k, a[1] * k, a[2] * k)


def read_stl(path: StrPath) -> Mesh:
    """Reads a binary or ASCII STL, deduplicating the vertices its triangles share. A file is read
    as binary when it is big enough for the triangle count declared at byte 80 (84 bytes of header
    plus 50 per triangle, trailing padding allowed), ASCII otherwise."""
    data = as_path(path).read_bytes()
    index: dict[Vec, int] = {}
    vertices: list[Vec] = []
    triangles: list[Tri] = []

    def vid(v: Vec) -> int:
        if v not in index:
            index[v] = len(vertices)
            vertices.append(v)
        return index[v]

    count = struct.unpack_from("<I", data, 80)[0] if len(data) >= 84 else -1
    size = 84 + 50 * count
    # Binary: big enough for the declared triangles (trailing padding allowed); ASCII otherwise.
    if count >= 0 and len(data) >= size:
        for i in range(count):
            f = struct.unpack_from("<12f", data, 84 + 50 * i)  # normal, then 3 vertices
            a: Vec = (f[3], f[4], f[5])
            b: Vec = (f[6], f[7], f[8])
            c: Vec = (f[9], f[10], f[11])
            triangles.append((vid(a), vid(b), vid(c)))
    else:  # ASCII
        coords = re.findall(rb"vertex\s+(\S+)\s+(\S+)\s+(\S+)", data)
        try:
            pts = [(float(x), float(y), float(z)) for x, y, z in coords]
        except ValueError as e:
            raise ThreeMFError(f"{path}: a vertex of the ASCII STL is not a number ({e})") from e
        if len(pts) % 3:
            raise ThreeMFError(f"{path}: the ASCII STL has {len(pts)} vertices, not a multiple of 3")
        for i in range(0, len(pts), 3):
            triangles.append((vid(pts[i]), vid(pts[i + 1]), vid(pts[i + 2])))
    if not triangles:
        raise ThreeMFError(f"{path}: no triangles found (not a valid binary or ASCII STL)")
    return Mesh(vertices, triangles)


# ---------------------------------------------------------------- transforms


@dataclass(frozen=True)
class Affine:
    """A 3MF transform, its 12 numbers "m00 m01 m02 m10 m11 m12 m20 m21 m22 m30 m31 m32". It maps a
    point (row vector) p -> p . L + t, with L the rows (m00 m01 m02), (m10 ...), (m20 ...) and
    t = (m30 m31 m32)."""

    m: tuple[float, ...] = (1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0)

    @staticmethod
    def parse(text: str | None) -> Affine:
        """The transform of a model-file `transform` attribute (absent or empty: identity).
        ThreeMFError when it doesn't hold 12 numbers."""
        if not text:
            return Affine()
        try:
            values = tuple(float(x) for x in text.split())
        except ValueError as e:
            raise ThreeMFError(f"bad transform {text!r} ({e})") from e
        if len(values) != 12:
            raise ThreeMFError(f"bad transform {text!r}")
        return Affine(values)

    def linear(self) -> Affine:
        """The rotation and scale of this transform, without its shift."""
        return Affine((*self.m[:9], 0.0, 0.0, 0.0))

    def shifted(self, t: Vec) -> Affine:
        """This rotation and scale, then the shift `t`."""
        return Affine((*self.m[:9], *t))

    def apply(self, p: Vec) -> Vec:
        """The image of the point `p`."""
        m = self.m
        return (
            p[0] * m[0] + p[1] * m[3] + p[2] * m[6] + m[9],
            p[0] * m[1] + p[1] * m[4] + p[2] * m[7] + m[10],
            p[0] * m[2] + p[1] * m[5] + p[2] * m[8] + m[11],
        )

    def then(self, outer: Affine) -> Affine:
        """The transform that applies self first, then outer."""
        o = outer.apply((0.0, 0.0, 0.0))
        rows = [_sub(outer.apply(self._linear_row(i)), o) for i in range(3)]
        t = outer.apply(self.apply((0.0, 0.0, 0.0)))
        return Affine((*rows[0], *rows[1], *rows[2], *t))

    def _linear_row(self, i: int) -> Vec:
        return (self.m[3 * i], self.m[3 * i + 1], self.m[3 * i + 2])

    def solve_linear(self, world_delta: Vec) -> Vec:
        """The local displacement d with d . L == world_delta."""
        (a, b, c), (d, e, f), (g, h, i) = (self._linear_row(r) for r in range(3))
        det = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
        if abs(det) < 1e-12:
            raise ThreeMFError("singular transform")
        # inverse of L (rows), then d = world_delta . L^-1
        inv = (
            (e * i - f * h, c * h - b * i, b * f - c * e),
            (f * g - d * i, a * i - c * g, c * d - a * f),
            (d * h - e * g, b * g - a * h, a * e - b * d),
        )
        x, y, z = world_delta
        return (
            (x * inv[0][0] + y * inv[1][0] + z * inv[2][0]) / det,
            (x * inv[0][1] + y * inv[1][1] + z * inv[2][1]) / det,
            (x * inv[0][2] + y * inv[1][2] + z * inv[2][2]) / det,
        )
