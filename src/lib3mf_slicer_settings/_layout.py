"""Where swap_meshes puts the objects it adds: in a row, or at random spots on the bed."""

from __future__ import annotations

import json
import random
from collections.abc import Iterable, Sequence
from typing import Literal, NamedTuple

from ._zip import Package
from .common import PROJECT_SETTINGS
from .mesh import Affine, Vec, _sub

Layout = Literal["row", "random"]
"""How swap_meshes places added objects that `at` does not place: "row" puts each to the right
of the previous object (a `gap` apart), "random" at seeded random spots on the bed that overlap
nothing, falling back to the row when none fits."""

XY = tuple[float, float]
"""A point on the bed (x, y), in mm."""

_DEFAULT_BED: tuple[XY, XY] = ((0.0, 0.0), (256.0, 256.0))
"""The bed's (min, max) corners when a project's settings don't give `printable_area`."""


class _Box(NamedTuple):
    """An axis-aligned box: its min and max corners."""

    lo: Vec
    hi: Vec

    @property
    def size(self) -> Vec:
        return _sub(self.hi, self.lo)


def _world_box(vertices: Iterable[Vec], world: Affine) -> _Box:
    """The world box of `vertices` placed by `world`."""
    points = [world.apply(v) for v in vertices]
    return _Box(
        (min(p[0] for p in points), min(p[1] for p in points), min(p[2] for p in points)),
        (max(p[0] for p in points), max(p[1] for p in points), max(p[2] for p in points)),
    )


def _bed(package: Package) -> tuple[XY, XY]:
    """The bed's (min, max) corners on the plate, from the `printable_area` setting of
    project_settings.config (its corner points, "XxY" strings); _DEFAULT_BED when the package
    has none or it can't be read: placement only helps see the parts, the slicer re-arranges."""
    try:
        area = json.loads(package.contents[PROJECT_SETTINGS])["printable_area"]
        points = [tuple(float(c) for c in p.split("x")) for p in area]
        if not points or any(len(p) != 2 for p in points):
            return _DEFAULT_BED
        lo = (min(p[0] for p in points), min(p[1] for p in points))
        hi = (max(p[0] for p in points), max(p[1] for p in points))
    except (KeyError, TypeError, ValueError, AttributeError):
        return _DEFAULT_BED
    return (lo, hi) if lo[0] < hi[0] and lo[1] < hi[1] else _DEFAULT_BED


def _row_positions(placed: Sequence[_Box], sizes: Sequence[Vec], gap: float) -> list[XY]:
    """The centres of new objects of `sizes` (world bounding-box sizes) in a row: the first one's
    box `gap` to the right of the rightmost of `placed` (world boxes), each next one
    `gap` to the right of the one before, all centred on the Y of the last of `placed`."""
    last = placed[-1]
    y = (last.lo[1] + last.hi[1]) / 2
    x = max(b.hi[0] for b in placed)
    centres: list[XY] = []
    for size in sizes:
        centres.append((x + gap + size[0] / 2, y))
        x += gap + size[0]
    return centres


def _random_positions(
    placed: Sequence[_Box], sizes: Sequence[Vec], bed: tuple[XY, XY], gap: float, seed: int | None
) -> list[XY] | None:
    """Centres for new objects of `sizes`, drawn at random (from `seed`) on `bed` so that no
    footprint leaves the bed nor comes within `gap` of another's or of `placed`'s; None when no
    such spots are found in a bounded number of draws."""
    rng = random.Random(seed)
    taken = [((lo[0], lo[1]), (hi[0], hi[1])) for lo, hi in placed]
    (bx0, by0), (bx1, by1) = bed
    centres: list[XY] = []
    for size in sizes:
        w, h = size[0] / 2, size[1] / 2
        if bx1 - bx0 < 2 * w or by1 - by0 < 2 * h:
            return None
        for _ in range(_RANDOM_DRAWS):
            x, y = rng.uniform(bx0 + w, bx1 - w), rng.uniform(by0 + h, by1 - h)
            box = ((x - w, y - h), (x + w, y + h))
            if not any(_near(box, other, gap) for other in taken):
                break
        else:
            return None
        taken.append(box)
        centres.append((x, y))
    return centres


_RANDOM_DRAWS = 1000
"""How many random spots _random_positions tries for one object before giving up."""


def _near(a: tuple[XY, XY], b: tuple[XY, XY], gap: float) -> bool:
    """Whether the rectangles `a` and `b` ((min, max) corners) overlap or are less than `gap`
    apart along both axes."""
    return a[0][0] < b[1][0] + gap and b[0][0] < a[1][0] + gap and a[0][1] < b[1][1] + gap and b[0][1] < a[1][1] + gap


def _placements_for_added(
    placed: Sequence[_Box],
    sizes: Sequence[Vec],
    at: Sequence[XY | None] | None,
    layout: Layout,
    bed: tuple[XY, XY],
    gap: float,
    seed: int | None,
) -> list[XY]:
    """The centre on the bed of each added object of `sizes`: `at[i]` when given, else by
    `layout` among the objects already `placed` (world boxes) and the ones `at`
    places; "random" falls back to the row when it finds no spots."""
    xys: list[XY | None] = list(at) if at is not None else [None] * len(sizes)
    boxes = list(placed)
    for xy, size in zip(xys, sizes):
        if xy is not None:
            boxes.append(_Box((xy[0] - size[0] / 2, xy[1] - size[1] / 2, 0.0), (xy[0] + size[0] / 2, xy[1] + size[1] / 2, size[2])))
    rest = [i for i, xy in enumerate(xys) if xy is None]
    rest_sizes = [sizes[i] for i in rest]
    found = _random_positions(boxes, rest_sizes, bed, gap, seed) if layout == "random" else None
    for i, xy in zip(rest, found if found is not None else _row_positions(boxes, rest_sizes, gap)):
        xys[i] = xy
    return [xy for xy in xys if xy is not None]
