"""Edit slicer 3MF projects without losing their settings.

Two kinds of 3MF:
  * plain meshes, e.g. written by OpenSCAD (no print settings), and
  * slicer projects saved by Creality Print / Orca / Bambu Studio, which add print settings
    (Metadata/project_settings.config), plate thumbnails, and their own object layout.

A slicer project is edited in place, not rebuilt: `swap_mesh` replaces only the meshes of its
object(s) — plus the `source_offset_*` records of model_settings.config, set to the new mesh's
centre — leaving the print settings, the placement on the plate and the thumbnails byte for byte.
3MF libraries (lib3mf, trimesh) drop the slicer metadata, so this edits the zip's entries in place:
the model XML by splicing where its own parse found each mesh, the settings files by rewriting their records.

Creality/Orca/Bambu store each object's mesh centred on its bounding box, with the placement on
the plate in separate transforms. The new mesh is centred the same way, and moved so that its
lowest point stays at the same height (on the bed).

A project can hold several mesh objects (a kit of parts, a part cut in two). `swap_mesh` and
`read_mesh` handle one mesh object, placed any number of times; `swap_meshes` and `read_meshes`
handle several, in build order (the order the slicer's object list shows). `swap_meshes` pairs
each new mesh with an object — by name when the name picks out exactly one object, else by
position — and fits each to its own placement, with its own `source_offset_*`; its name,
extruder and per-object settings are kept. New meshes beyond the project's objects are added as
new objects cloned from the last one (model file, rels, build item, model_settings.config
records, plate instance), placed where the caller says, in a row, or at random spots on the bed;
objects beyond the new meshes are removed with their copies and records. The outcome is a
`MultiSwapReport`: one `SwapReport` per object, and the counts added and removed. Thumbnails and
the bounding boxes of Metadata/plate_N.json are not redrawn: they stay as they were until the
slicer saves the project again. `put_3mf` and `put_3mfs` install a generated 3MF at a path, with
`swap_mesh` and `swap_meshes` when a slicer project is already there.

Slicers also record absolute local paths: `source_file` in Metadata/model_settings.config, and
more in the package's other text entries (a PrusaSlicer Slic3r_PE.config, a custom note). Those
paths name local folders and must not be published, so `scrub_paths` (and `swap_mesh`, unless
`scrub=False`) cuts them down to the bare file name wherever they sit — in the same entries
`private_paths` scans.

A mesh can carry per-triangle filament colours (`Mesh.colors`): swap_mesh writes each painted
triangle's filament as the `paint_color` attribute the slicers use for multi-colour paint (their
TriangleSelector serialisation, `paint_color_code`), so the slicer prints the part in those
colours. Unpainted triangles print with the object's own filament. Likewise per-triangle seam
paint (`Mesh.seams`): written as `paint_seam`, it tells the slicer where the seam must go
(SEAM_ENFORCE) or must not go (SEAM_BLOCK).
"""

from __future__ import annotations

import json
import random
import re
import struct
import uuid
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, NamedTuple

from plumbum.path.local import LocalPath

from ._zip import DEFAULT_ROOT_MODEL, MODEL_SETTINGS, PROJECT_SETTINGS, Package, read_package, write_package
from .common import StrPath, ThreeMFError, as_path, format_number, text_patches

Vec = tuple[float, float, float]
"""A point or vector (x, y, z), in mm."""
Tri = tuple[int, int, int]
"""A triangle: the indices of its 3 vertices into `Mesh.vertices`."""

CORE_NS = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
PROD_NS = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
RELS_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
MODEL_RELS = "3D/_rels/3dmodel.model.rels"
"""The rels of the root model: one Relationship per model file its components reference."""
# Runs of text that may hold an absolute path. They start where a path can start, never just
# after a path character ('</tag' is not a path start), and only with a path's shape: a drive
# letter, its colon and a separator (C:\, E:/), or one or two separators (UNC), a first folder
# name of plain name characters and the separator after it (/Users/, /etc/, \\server\). That
# shape keeps out G-code and template arithmetic — {speed/2.4053*60}, /[layer_count],
# {(a)/2*(b)/3} — and escaped HTML in descriptions (&lt;/a&gt;): their first "folder" stops at a
# character no folder name has. A run then goes to the next quote, angle bracket, newline, or
# comma or semicolon followed by a space (prose list punctuation; a comma inside a path has no
# space after it). is_absolute() decides which of them are paths.
PATH_CANDIDATE_RE = re.compile(
    r'(?<![\w.:/\\~<])(?:[A-Za-z]:[/\\]|[/\\]{1,2}[\w.@~$-]+[/\\])(?:[^,;"<>\r\n]|[,;](?![ \t]))*'
)
# A JSON string literal, escapes included. Scanned from the start of a valid JSON text, every
# match is one whole string: outside strings, JSON has no quote character.
JSON_STRING_RE = re.compile(r'"(?:[^"\\]|\\.)*"', re.DOTALL)
PAINT_COLOR_ATTR = "paint_color"
PAINT_SEAM_ATTR = "paint_seam"
SEAM_ENFORCE = 1
"""A triangle where the seam must go: the slicer's EnforcerBlockerType::ENFORCER, written "4"."""
SEAM_BLOCK = 2
"""A triangle where the seam must not go: the slicer's EnforcerBlockerType::BLOCKER, written "8"."""
MAX_FILAMENT = 32
"""The highest filament a triangle can be painted with: OrcaSlicer's EnforcerBlockerType::ExtruderMax."""
PLACEMENT_TOLERANCE = 1e-9  # how close two placements of one object must be to count as the same, beyond an XY shift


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
    if filament < 3:
        return f"{filament << 2:X}"
    if filament <= 17:
        return f"{filament - 3:X}C"
    return f"{filament - 18:X}FC"


_FILAMENT_OF_CODE = {paint_color_code(f): f for f in range(1, MAX_FILAMENT + 1)}


@dataclass(frozen=True)
class Mesh:
    """A triangle mesh: vertices shared by the triangles, in mm, with optional per-triangle
    filament colours."""

    vertices: list[Vec]
    """The mesh's points, in mm."""
    triangles: list[Tri]
    """The mesh's triangles, as indices into `vertices`."""
    colors: list[int] | None = None
    """One filament number per triangle (1-based, up to MAX_FILAMENT), or 0 for a triangle left
    unpainted (it prints with the object's own filament); None when the mesh has no colours.
    swap_mesh writes them as `paint_color` attributes. ThreeMFError at construction when the list
    is not as long as `triangles`, or holds a value that is not a whole number in 0..MAX_FILAMENT."""
    seams: list[int] | None = None
    """One seam mark per triangle: SEAM_ENFORCE (the seam goes there), SEAM_BLOCK (it must not),
    or 0 (the slicer decides); None when the mesh has no seam paint. swap_mesh writes them as
    `paint_seam` attributes. ThreeMFError at construction when the list is not as long as
    `triangles`, or holds another value."""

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
                if isinstance(s, bool) or s not in (0, SEAM_ENFORCE, SEAM_BLOCK):
                    raise ThreeMFError(f"seam mark {s!r} of triangle {i} is not 0, SEAM_ENFORCE or SEAM_BLOCK")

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


def read_mesh(path: StrPath) -> Mesh:
    """Reads the single mesh of an STL or a 3MF: a plain one (e.g. written by OpenSCAD), or a slicer
    project holding one mesh object, placed any number of times (copies), in its local
    coordinates. A 3MF's whole-triangle `paint_color` paint is read into `colors`; they are None
    when it has none, or when a triangle is painted in parts (subdivided). ThreeMFError when the suffix is neither .stl nor .3mf, or the 3MF holds no mesh
    object or several (e.g. a part cut in two in the slicer)."""
    suffix = as_path(path).suffix.lower()
    if suffix == ".stl":
        return read_stl(path)
    if suffix == ".3mf":
        objects = read_project_objects(path)  # its errors already name `path`
        try:
            return _one_mesh_object(objects).mesh
        except ThreeMFError as e:
            raise ThreeMFError(f"{path}: {e}") from e
    raise ThreeMFError(f"{path}: not an .stl or .3mf")


def read_stl(path: StrPath) -> Mesh:
    """Reads a binary or ASCII STL, deduplicating the vertices its triangles share. A file is read
    as binary when its length is exactly 84 + 50 triangles as declared at byte 80, or bigger only
    by trailing padding, unless it starts like an ASCII one ("solid")."""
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
    # Binary: the exact size, or bigger (trailing padding) unless it starts like an ASCII file.
    if count >= 0 and (len(data) == size or (len(data) > size and not data.startswith(b"solid"))):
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


# ---------------------------------------------------------------- project structure


def _q(tag: str, ns: str = CORE_NS) -> str:
    return f"{{{ns}}}{tag}"


def _entry(contents: Mapping[str, bytes], name: str, why: str) -> bytes:
    """The bytes of entry `name` of a 3MF: a ThreeMFError when there is no such entry (`why`
    names what needs it)."""
    if name not in contents:
        raise ThreeMFError(f"the 3MF has no {name} entry ({why})")
    return contents[name]


def _xml(data: bytes, what: str) -> ET.Element:
    """`data`, the bytes of the 3MF entry `what`, parsed as XML: a ThreeMFError when it is not
    valid XML."""
    try:
        return ET.fromstring(data)
    except ET.ParseError as e:
        raise ThreeMFError(f"{what} is not valid XML ({e})") from e


def _et_name(expat_name: str) -> str:
    """An element or attribute name as ElementTree spells it: expat with a namespace separator
    reports 'ns}tag', ET '{ns}tag'; a name in no namespace stays plain."""
    return "{" + expat_name if "}" in expat_name else expat_name


def _indent_start(data: bytes, tag_start: int) -> int:
    """The start of the run of spaces and tabs before the tag at `tag_start` (the tag itself when
    there is none): the position a splice replaces from, so the indentation is recovered."""
    i = tag_start
    while i > 0 and data[i - 1] in b" \t":
        i -= 1
    return i


def _tag_end(data: bytes, tag_start: int) -> int:
    """Just past the '>' that closes the start tag at `tag_start`, skipping quoted attribute
    values (a value may itself contain '>')."""
    i, quote = tag_start, b""
    while i < len(data):
        c = data[i : i + 1]
        if quote:
            quote = b"" if c == quote else quote
        elif c in (b'"', b"'"):
            quote = c
        elif c == b">":
            return i + 1
        i += 1
    raise ThreeMFError(f"an unterminated start tag at byte {tag_start}")  # expat rejects the file first


def _parse_model(data: bytes, name: str) -> tuple[ET.Element, dict[ET.Element, tuple[int, int]]]:
    """The model file `data` (entry `name`) as an element tree, plus the span of every `<mesh>`
    element in `data`'s bytes (`_parse_spans`), keyed by the mesh's element."""
    return _parse_spans(data, name, (_q("mesh"),))


class _ParsedObject(NamedTuple):
    """An object of a model file that has a mesh: its id, its mesh, whether its triangles carry
    paint data, where its <mesh> element sits in the file's bytes, and its `name` attribute."""

    id: str
    mesh: Mesh
    painted: bool
    mesh_span: tuple[int, int]
    name: str | None = None


def _vertex(v: ET.Element, oid: str, name: str) -> Vec:
    """A <vertex> element as a point. ThreeMFError, naming object `oid` of model file `name`, when
    a coordinate is missing or is not a number: malformed geometry is refused, not defaulted to 0."""
    point: list[float] = []
    for axis in "xyz":
        text = v.get(axis)
        if text is None:
            raise ThreeMFError(f"object {oid} in {name} has a <vertex> without {axis}")
        try:
            point.append(float(text))
        except ValueError as e:
            raise ThreeMFError(f"object {oid} in {name} has a <vertex> with {axis}={text!r}, not a number") from e
    return (point[0], point[1], point[2])


def _triangle(t: ET.Element, oid: str, name: str) -> Tri:
    """A <triangle> element as vertex indices. ThreeMFError, naming object `oid` of model file
    `name`, when an index is missing or is not an integer."""
    indices: list[int] = []
    for key in ("v1", "v2", "v3"):
        text = t.get(key)
        if text is None:
            raise ThreeMFError(f"object {oid} in {name} has a <triangle> without {key}")
        try:
            indices.append(int(text))
        except ValueError as e:
            raise ThreeMFError(f"object {oid} in {name} has a <triangle> with {key}={text!r}, not an integer") from e
    return (indices[0], indices[1], indices[2])


def _colors(tris: list[ET.Element]) -> list[int] | None:
    """The filament of each <triangle> in `tris` from its `paint_color` (0 when it has none), when
    every painted one is painted whole; None when none is, or when one is subdivided (painted in
    parts) or otherwise not a whole-triangle code: per-triangle colours can't express it."""
    codes = [t.get(PAINT_COLOR_ATTR) for t in tris]
    if all(code is None for code in codes):
        return None
    colors: list[int] = []
    for code in codes:
        if code is None:
            colors.append(0)
        elif (filament := _FILAMENT_OF_CODE.get(code.upper())) is not None:
            colors.append(filament)
        else:
            return None
    return colors


_SEAM_OF_CODE = {paint_color_code(s): s for s in (SEAM_ENFORCE, SEAM_BLOCK)}


def _seams(tris: list[ET.Element]) -> list[int] | None:
    """The seam mark of each <triangle> in `tris` from its `paint_seam` (0 when it has none), when
    every painted one is painted whole; None when none is, or when one is subdivided."""
    codes = [t.get(PAINT_SEAM_ATTR) for t in tris]
    if all(code is None for code in codes):
        return None
    seams: list[int] = []
    for code in codes:
        if code is None:
            seams.append(0)
        elif (mark := _SEAM_OF_CODE.get(code.upper())) is not None:
            seams.append(mark)
        else:
            return None
    return seams


def _mesh_objects(
    model: ET.Element, name: str, spans: Mapping[ET.Element, tuple[int, int]], wanted: Iterable[str]
) -> list[_ParsedObject]:
    """Every object of the model `model` (parsed from the model file `name`, with the spans of its
    meshes) that has a mesh. Malformed geometry is a ThreeMFError rather than a silent default —
    an object without an id, a <vertex> without x/y/z or with a value that is not a number, a
    <triangle> without v1/v2/v3 or with a value that is not an integer, or an index outside the
    object's vertices — and so is an id in `wanted` — an object a build item or a component of the
    root model names — that the file doesn't have, or that is neither a mesh object nor a parent
    of one: the swap would have nothing to replace, and that is found out at parse time, not write
    time. Every message names the object and its file."""
    found: list[_ParsedObject] = []
    kind: dict[str, str] = {}  # each object's id: what it holds — "mesh", "components" or nothing
    for obj in model.iter(_q("object")):
        oid = obj.get("id")
        if oid is None:
            raise ThreeMFError(f"an <object> in {name} has no id")
        mesh = obj.find(_q("mesh"))
        kind[oid] = "mesh" if mesh is not None else ("components" if obj.find(_q("components")) is not None else "")
        if mesh is None:
            continue
        vertices = [_vertex(v, oid, name) for v in mesh.iter(_q("vertex"))]
        tris = list(mesh.iter(_q("triangle")))
        triangles = [_triangle(t, oid, name) for t in tris]
        for tri in triangles:
            for index in tri:
                if not 0 <= index < len(vertices):
                    raise ThreeMFError(
                        f"object {oid} in {name} has a <triangle> with index {index}, "
                        f"out of range (the object has {len(vertices)} vertices)"
                    )
        painted = any(set(t.attrib) - {"v1", "v2", "v3"} for t in tris)
        found.append(
            _ParsedObject(oid, Mesh(vertices, triangles, _colors(tris), _seams(tris)), painted, spans[mesh], obj.get("name"))
        )
    for oid in sorted(wanted):
        if oid not in kind:
            raise ThreeMFError(f"object {oid} in {name} is not found")
        if not kind[oid]:
            raise ThreeMFError(f"object {oid} in {name} has no <mesh> or <components>")
    return found


class _ChildKey(NamedTuple):
    """An object a component of the root model references: the model file its mesh is in, and its object id there."""

    file: str
    id: str


class _Parent(NamedTuple):
    """The parent object that places a child with a component, the component's transform, and
    the component's position among its parent's."""

    id: str
    transform: Affine
    position: int


class _Placement(NamedTuple):
    """One placement of a mesh object: its build-order key (the build item's index, then the
    component's within its parent, -1 for an item that places the mesh directly), its world
    transform, and the parent that places it (None for a build item)."""

    order: tuple[int, int]
    world: Affine
    parent: str | None


@dataclass(frozen=True)
class MeshObject:
    """One mesh object of a 3MF, as `read_project_objects` finds it: one per placement — a build
    item, or a component of a placed parent — so copies of one mesh each count."""

    file: str
    """The zip entry name of the model file the mesh lives in."""
    id: str
    """The object's id in that model file."""
    mesh: Mesh
    """The object's mesh, in the local coordinates of its model file."""
    painted: bool
    """Whether its triangles carry per-triangle paint data (supports, seams, colours)."""
    world: Affine
    """The transform that places the mesh on the plate."""
    mesh_span: tuple[int, int]
    """The (start, end) byte span of the object's <mesh> element in `file`'s raw bytes — from the
    start of its indentation to just past its end tag: what swap_mesh splices."""
    parent: str | None = None
    """The id of the root-model object that places this copy with a <component>; None when a
    build item places the mesh object directly."""
    name: str | None = None
    """The name the slicer shows for this copy: from model_settings.config (its <part>'s name,
    else its <object>'s), else the `name` attribute of the mesh's <object>; None when none."""


def _find_mesh_objects(
    contents: Mapping[str, bytes],
    root_parse: tuple[ET.Element, Mapping[ET.Element, _Span]] | None = None,
    settings_names: Mapping[tuple[str, str | None], str] | None = None,
) -> list[MeshObject]:
    """The mesh objects of the 3MF `contents`, in build order: one per placement (a build item,
    or a component of a placed parent), following components one level deep to the model files
    they reference, each with the span of its <mesh> element in its file's bytes, its parent and
    its name. Build order is the order of the root model's <item>s, then of the <component>s
    inside each parent: the order the slicer's object list shows. The root model part is always
    3D/3dmodel.model (the 3MF core spec mandates it), so _rels/.rels is never consulted; a build
    item or component naming an object its model file doesn't have, or one that is neither a mesh
    object nor a parent, is a ThreeMFError. The names come from model_settings.config when it can
    be read (`_settings_names`). `root_parse` (the root model already parsed, its <mesh> spans
    among its spans) and `settings_names` save swap_meshes a second parse (`_parse_project`)."""
    root_name = DEFAULT_ROOT_MODEL
    if root_parse is None:
        root_parse = _parse_model(_entry(contents, root_name, "the root model"), root_name)
    root, root_spans = root_parse
    items: dict[str, list[tuple[int, Affine]]] = {}  # each root-model object id: its <item>s (index, transform)
    for index, i in enumerate(root.iter(_q("item"))):
        items.setdefault(i.get("objectid", ""), []).append((index, Affine.parse(i.get("transform"))))
    parents: dict[_ChildKey, list[_Parent]] = {}  # one entry per <component> that references a child
    parent_ids = {o.get("id", "") for o in root.iter(_q("object")) if o.find(_q("components")) is not None}
    for obj in root.iter(_q("object")):
        for index, comp in enumerate(obj.iter(_q("component"))):
            child_file = comp.get(_q("path", PROD_NS), "/" + root_name).lstrip("/")
            child_id = comp.get("objectid", "")
            if child_file == root_name and child_id in parent_ids:
                raise ThreeMFError(f"object {child_id} has <components>: components go only one level")
            parents.setdefault(_ChildKey(child_file, child_id), []).append(
                _Parent(obj.get("id", ""), Affine.parse(comp.get("transform")), index)
            )

    wanted: dict[str, set[str]] = {root_name: set(items) | {c.id for c in parents if c.file == root_name}}
    for child in parents:  # the object ids each referenced model file must provide
        wanted.setdefault(child.file, set()).add(child.id)
    model_files = sorted({root_name, *(child.file for child in parents)})
    if settings_names is None:
        settings_names = _settings_names(contents)
    placed: list[tuple[tuple[int, int], MeshObject]] = []
    for name in model_files:
        if name == root_name:
            model, spans = root, root_spans
        else:
            model, spans = _parse_model(_entry(contents, name, "a component of the root model"), name)
            if next(model.iter(_q("components")), None) is not None:
                raise ThreeMFError(f"{name} has <components>: components go only one level")
        for parsed in _mesh_objects(model, name, spans, wanted.get(name, set())):
            for placement in _placements(parsed, name, root_name, items, parents):
                shown = _shown_name(settings_names, placement.parent, parsed.id)
                placed_obj = MeshObject(
                    name, parsed.id, parsed.mesh, parsed.painted, placement.world, parsed.mesh_span,
                    placement.parent, shown if shown is not None else parsed.name,
                )
                placed.append((placement.order, placed_obj))
    placed.sort(key=lambda p: p[0])  # stable: copies at one position keep the file order
    return [obj for _, obj in placed]


def _shown_name(names: Mapping[tuple[str, str | None], str], parent: str | None, oid: str) -> str | None:
    """The name model_settings.config (its names: `_names_in`) gives the copy of mesh object `oid`
    that `parent` places (None: a build item places it directly): its part's name, else its
    parent <object>'s; for a build item, its own <object>'s. None when it gives none (the slicer
    then shows the mesh <object>'s `name` attribute)."""
    if parent is None:
        return names.get((oid, None))
    return names.get((parent, oid), names.get((parent, None)))


def _settings_names(contents: Mapping[str, bytes]) -> dict[tuple[str, str | None], str]:
    """The names model_settings.config gives (`_names_in`); none when the 3MF has no such file,
    or one that is not UTF-8 or not XML: a read that only wants names does not fail on it (a swap,
    which must rewrite the file, refuses it: `_settings_spans`)."""
    data = contents.get(MODEL_SETTINGS)
    if data is None:
        return {}
    try:
        data.decode("utf-8")
        config = _xml(data, MODEL_SETTINGS)
    except (UnicodeDecodeError, ThreeMFError):
        return {}
    return _names_in(config)


def _names_in(config: ET.Element) -> dict[tuple[str, str | None], str]:
    """The names model_settings.config (parsed: `config`) gives: (object id, part id) for a
    <part>'s `name` metadata, (object id, None) for an <object>'s own."""
    names: dict[tuple[str, str | None], str] = {}
    for obj in config.iter("object"):
        oid = obj.get("id", "")
        if (own := _metadata(obj, "name")) is not None:
            names[(oid, None)] = own
        for part in obj.iter("part"):
            if (part_name := _metadata(part, "name")) is not None:
                names[(oid, part.get("id", ""))] = part_name
    return names


def _metadata(elem: ET.Element, key: str) -> str | None:
    """The `value` of the <metadata key=`key`> directly inside `elem` (model_settings.config's
    record), or None."""
    for m in elem.findall("metadata"):
        if m.get("key") == key:
            return m.get("value")
    return None


def _placements(
    parsed: _ParsedObject,
    file: str,
    root_name: str,
    items: Mapping[str, list[tuple[int, Affine]]],
    parents: Mapping[_ChildKey, list[_Parent]],
) -> list[_Placement]:
    """Every placement of the mesh object `parsed` of model file `file` on the plate: one per
    build item of the object itself (root model only), and one per build item of each parent that
    references it with a component. ThreeMFError when nothing places it."""
    placements = [_Placement((i, -1), world, None) for i, world in items.get(parsed.id, [])] if file == root_name else []
    for parent in parents.get(_ChildKey(file, parsed.id), []):
        parent_items = items.get(parent.id, [])
        if not parent_items:
            raise ThreeMFError(f"object {parent.id} in {root_name} is not placed")
        placements += [_Placement((i, parent.position), parent.transform.then(item), parent.id) for i, item in parent_items]
    if not placements:
        raise ThreeMFError(f"object {parsed.id} in {file} is not placed")
    return placements


def read_project_objects(path: StrPath) -> list[MeshObject]:
    """The mesh objects of the 3MF at `path` (a plain one or a slicer project), in build order
    (the order of the root model's build items, then of the components inside each parent: the
    slicer's object list), following the components to the model files they reference: one
    object per placement — one per build item of an object, and one per component of a placed
    parent, so copies of one mesh each count — each with its mesh in local coordinates, the
    transform that places it on the plate, the span of its <mesh> element in its file's bytes,
    the id of the parent that places it (None for a build item) and its name as the slicer shows
    it. The names come from model_settings.config; one that is not UTF-8 or not XML gives none
    (the objects are still read). A 3MF with malformed model XML, that names a missing
    entry, whose components go more than one level deep, that has an object no build item places,
    or that names an object a model file doesn't have, or one with neither a mesh nor components,
    is a ThreeMFError."""
    package = read_package(path)
    try:
        return _find_mesh_objects(package.contents)
    except ThreeMFError as e:
        raise ThreeMFError(f"{path}: {e}") from e


def _slicer_package(path: StrPath, *, strict: bool = False) -> Package | None:
    """The package read from `path` when it is a slicer project — its zip holds
    Metadata/project_settings.config, the entry the supported slicers keep their settings in, the
    one rule settings.py's _parse applies before reading them — and None otherwise. The one
    detection is_slicer_project and put_3mf share: the predicate is `is not None`, and put_3mf
    swaps the package it was handed instead of reading `path` a second time. A missing `path` is
    not a slicer project (None); a `path` that exists but cannot be read as a zip is a
    ThreeMFError when `strict` — put_3mf must refuse it rather than silently overwrite the file
    with a fresh copy — and None otherwise, is_slicer_project just answering False."""
    if not as_path(path).exists():
        return None
    try:
        package = read_package(path)
    except ThreeMFError:
        if strict:
            raise
        return None
    return package if PROJECT_SETTINGS in package.contents else None


def is_slicer_project(path: StrPath) -> bool:
    """Whether `path` is a 3MF saved by a slicer, i.e. it carries Metadata/project_settings.config
    (False if the file is missing, is not a zip, or is a plain 3MF without settings)."""
    return _slicer_package(path) is not None


# ---------------------------------------------------------------- mesh swap


@dataclass(frozen=True)
class SwapReport:
    """What swap_mesh changed, as data to word the outcome with."""

    objects: int
    """How many objects had their mesh replaced: one per placement, so copies of one object
    (several build items or components for it) each count."""
    old_size: Vec | None
    """The bounding-box size the replaced meshes shared; None for an added object (no old mesh)."""
    new_size: Vec
    """The bounding-box size of the new mesh."""
    dropped_paint: bool
    """Whether a replaced mesh carried per-triangle paint data (supports, seams, colours), which
    the new mesh does not keep. The new mesh's own `colors`, if any, are written regardless."""
    name: str | None = None
    """The object's name, as the slicer shows it (see `_SwapUnit.name`), after the swap: the name
    given to swap_meshes as the result really stores it, else the one the project had; None when
    it has none."""
    added: bool = False
    """Whether swap_meshes added this object (a new mesh with no old object to replace): then
    there was no old mesh, and `old_size` is None."""


def fit_mesh(old: Mesh, new: Mesh, world: Affine) -> Mesh:
    """`new` in the old object's coordinates: centred like the old mesh, and lifted through
    `world` so its lowest point keeps the old lowest world Z (on the bed), with `new`'s
    triangles, colours and seam marks."""
    shift = _sub(old.center(), new.center())
    moved = [_add(v, shift) for v in new.vertices]
    old_min_z = min(world.apply(v)[2] for v in old.vertices)
    new_min_z = min(world.apply(v)[2] for v in moved)
    lift = world.solve_linear((0.0, 0.0, old_min_z - new_min_z))
    return Mesh([_add(v, lift) for v in moved], new.triangles, new.colors, new.seams)


def _paint_attr(filament: int, seam: int) -> str:
    """The paint_color and paint_seam attributes (each with its leading space) of a triangle of
    `filament` and seam mark `seam`; none for 0."""
    color = f' {PAINT_COLOR_ATTR}="{paint_color_code(filament)}"' if filament else ""
    return color + (f' {PAINT_SEAM_ATTR}="{paint_color_code(seam)}"' if seam else "")


def _mesh_xml(mesh: Mesh, indent: str) -> str:
    i1, i2 = indent + " ", indent + "  "
    f = format_number
    lines = ["<mesh>", f"{i1}<vertices>"]
    lines += [f'{i2}<vertex x="{f(x)}" y="{f(y)}" z="{f(z)}"/>' for x, y, z in mesh.vertices]
    lines += [f"{i1}</vertices>", f"{i1}<triangles>"]
    colors = mesh.colors or [0] * len(mesh.triangles)
    seams = mesh.seams or [0] * len(mesh.triangles)
    lines += [
        f'{i2}<triangle v1="{a}" v2="{b}" v3="{c}"{_paint_attr(color, seam)}/>'
        for (a, b, c), color, seam in zip(mesh.triangles, colors, seams)
    ]
    lines += [f"{i1}</triangles>", f"{indent}</mesh>"]
    return "\n".join(lines)


def _one_mesh_object(objects: list[MeshObject]) -> MeshObject:
    """The first of `objects`, when they are all placements of one mesh object — one object id
    of one model file, placed any number of times (copies). ThreeMFError, naming the objects,
    when there are none, or there are several: e.g. a part cut in two in the slicer, or a part
    added. read_mesh and swap_mesh both apply this rule, so they agree on what one part is; the
    message points at read_meshes and swap_meshes, which take several."""
    if not objects:
        raise ThreeMFError("no mesh objects")
    names = list(dict.fromkeys(f"object {o.id} in {o.file}" for o in objects))
    if len(names) > 1:
        raise ThreeMFError(
            f"holds {len(names)} mesh objects ({', '.join(names)}), not one part: was it cut, or a "
            "part added, in the slicer? Restore the project, or re-save it from a fresh build; "
            "or use read_meshes and swap_meshes, which take one mesh per object."
        )
    return objects[0]


def _xy_equivalent(a: Affine, b: Affine) -> bool:
    """Whether `a` and `b` place an object the same way, up to a shift in the XY plane: the same
    rotation and scale, and the same height."""
    return (
        all(abs(x - y) <= PLACEMENT_TOLERANCE for x, y in zip(a.m[:9], b.m[:9]))
        and abs(a.m[11] - b.m[11]) <= PLACEMENT_TOLERANCE
    )


_ROOT_TAGS = (_q("mesh"), _q("object"), _q("item"), _q("component"))
"""The elements of the root model whose spans the multi-object swap needs."""


@dataclass(frozen=True)
class _Project:
    """A package parsed once for a swap: its root model and model_settings.config, each with the
    spans of the elements the edits touch, and its mesh objects. Every step of swap_meshes reads
    this instead of parsing the files again."""

    package: Package
    root: tuple[ET.Element, dict[ET.Element, _Span]]
    """The root model, with the spans of its <mesh>, <object>, <item> and <component>s."""
    settings: tuple[ET.Element, dict[ET.Element, _Span]] | None
    """model_settings.config, with the spans `_settings_spans` gives; None when there is none."""
    objects: list[MeshObject]
    """Its mesh objects, in build order (`_find_mesh_objects`)."""


def _parse_project(package: Package) -> _Project:
    """`package` parsed for a swap (`_Project`). ThreeMFError when the root model is missing or
    not XML, model_settings.config is not UTF-8 or not XML (the swap must rewrite it), or the
    mesh objects can't be read (`_find_mesh_objects`)."""
    root = _parse_spans(_entry(package.contents, DEFAULT_ROOT_MODEL, "the root model"), DEFAULT_ROOT_MODEL, _ROOT_TAGS)
    settings = _settings_spans(package)
    names = _names_in(settings[0]) if settings is not None else {}
    return _Project(package, root, settings, _find_mesh_objects(package.contents, root, names))


def _swap_package(project: StrPath, package: Package, new: Mesh, *, scrub: bool = True) -> SwapReport:
    """The whole swap of one object, minus the read: `new` swapped into the one mesh object of
    `package` (`_swap_edits`, the code swap_meshes runs for each object), rendered, scrubbed, and
    written back to `project` in place. swap_mesh reads `project` and calls this; put_3mf hands
    it the package its slicer detection already read, so dst is read once per write, not twice.
    ThreeMFError, named with `project`, when the swap cannot be computed (not exactly one mesh
    object, placements differing by more than an XY shift) or rendered (a model file or
    model_settings.config that is not UTF-8)."""
    try:
        parsed = _parse_project(package)
        _one_mesh_object(parsed.objects)
        (unit,) = _group_units(parsed.objects)
        edits, report = _swap_edits(parsed, unit, new, None)
    except ThreeMFError as e:
        raise ThreeMFError(f"{project}: {e}") from e
    _write_edits(project, package, edits, scrub=scrub)
    return report


def _write_edits(project: StrPath, package: Package, edits: _PackageEdits, *, scrub: bool) -> None:
    """Renders `edits` over `package` (`_render_edits`), scrubs absolute paths unless `scrub` is
    False, and writes the result to `project` in place. ThreeMFError, named with `project`, when
    an entry to edit is missing or is not UTF-8; nothing is written then."""
    try:
        texts = _render_edits(package, edits.edits)
    except ThreeMFError as e:
        raise ThreeMFError(f"{project}: {e}") from e
    added = edits.add
    if scrub:
        scrubbed, _ = _scrubbed_entries(package, texts, added)
        texts = {**texts, **{name: text for name, text in scrubbed.items() if name not in added}}
        added = {name: scrubbed.get(name, text) for name, text in added.items()}
    texts = {name: text for name, text in texts.items() if name not in edits.remove}  # a removed entry isn't written
    write_package(project, package, texts, add=added, remove=edits.remove)


def swap_mesh(project: StrPath, new: Mesh, *, scrub: bool = True) -> SwapReport:
    """Replaces the mesh of every object of the 3MF at `project` — a slicer project or a plain
    one — with `new`, and writes the file in place: the settings, plate placement and thumbnails
    are kept, and the `source_offset_*` records of model_settings.config, when the file has
    them, are set to the new mesh's centre. `new` is fitted to each object the way the slicers
    fit theirs: centred on the old mesh's bounding-box centre, then lifted so its lowest point
    keeps the old lowest world Z (on the bed). Copies of one object (several build items or
    components for it) share the fitted mesh, and count one each in the report. The old mesh's
    paint is dropped (SwapReport.dropped_paint); `new.colors` and `new.seams`, if any, are written
    as each triangle's `paint_color` and `paint_seam`. Raises
    ThreeMFError when the 3MF has no mesh objects, it holds several mesh objects (read_mesh's
    rule: e.g. a part cut in two, or a part added — the file is left untouched), the placements of one object differ by more than an XY
    shift (a copy at another height, or rotated or scaled: one fitted mesh can't serve them —
    re-import the STL in the slicer instead), or a model file to change is not UTF-8 text.
    Unless `scrub` is False, its absolute paths are cut to bare file names, like `scrub_paths`."""
    return _swap_package(project, read_package(project), new, scrub=scrub)


# ---------------------------------------------------------------- several objects: shared parts
#
# swap_meshes swaps one new mesh into each mesh object of a project, adding or removing objects
# when the counts differ. Its unit is one mesh object — one <mesh> of one model file — with all
# its copies: they share one new mesh. The units are taken in build order: the order of the root
# model's <item>s, then of the <component>s inside each parent, as the slicer's object list shows
# them. Every change is an in-place edit of the bytes the parse found (`_XmlEdit`), so the rest of
# each file stays byte for byte.


@dataclass(frozen=True)
class MultiSwapReport:
    """What swap_meshes changed, as data to word the outcome with."""

    objects: tuple[SwapReport, ...]
    """One report per object of the result, in build order: the swapped ones, then the added
    ones (SwapReport.added). `objects` of each is the number of copies of that object."""
    added: int
    """How many objects were added: new meshes beyond the project's objects."""
    removed: int
    """How many objects were removed: the project's objects beyond the new meshes, with all
    their copies."""


@dataclass(frozen=True)
class _SwapUnit:
    """One mesh object of a project with all its copies: what one new mesh replaces."""

    file: str
    """The zip entry name of the model file the mesh lives in."""
    id: str
    """The object's id in that model file."""
    name: str | None
    """The object's name as the slicer shows it: from model_settings.config (the part's name,
    else its object's), else the `name` attribute of its <object>; None when it has none."""
    parents: tuple[str, ...]
    """The ids of the root-model objects that place it with a <component>, in build order;
    empty when build items place it directly."""
    placements: tuple[MeshObject, ...]
    """Its copies, in build order: one per build item or component that places it."""

    @property
    def mesh(self) -> Mesh:
        """The mesh its copies share, in its model file's coordinates."""
        return self.placements[0].mesh


@dataclass(frozen=True)
class _Match:
    """How swap_meshes pairs the project's units with the new meshes, by index into each."""

    pairs: tuple[tuple[int, int], ...]
    """(unit, new mesh) pairs: that unit's mesh is replaced by that new mesh."""
    added: tuple[int, ...]
    """The new meshes no unit takes: each becomes an added object."""
    removed: tuple[int, ...]
    """The units no new mesh takes: each is removed with its copies."""


_Span = tuple[int, int]
"""A (start, end) byte range of a file, as the parse found it."""


@dataclass(frozen=True)
class _Replace:
    """Replace the bytes `span` with `text`."""

    span: _Span
    text: str


@dataclass(frozen=True)
class _Remove:
    """Remove the bytes `span`, with the indentation before it and the line break after it."""

    span: _Span


@dataclass(frozen=True)
class _InsertAfter:
    """Insert `text` as a line of its own after the element at `span`, at its indentation: only
    the first line of `text` gets that indentation, so a multi-line `text` carries its own for
    the lines after. Several _InsertAfter of one element come out in the order given."""

    span: _Span
    text: str


@dataclass(frozen=True)
class _SetAttribute:
    """Set the attribute `name` of the element at `span` to `value`: the existing value replaced,
    or the attribute added at the end of the start tag."""

    span: _Span
    name: str
    value: str


_XmlEdit = _Replace | _Remove | _InsertAfter | _SetAttribute
"""One in-place change to an XML file, at byte positions its parse (`_parse_spans`) found."""


def _apply_edits(raw: bytes, edits: Sequence[_XmlEdit], name: str) -> str:
    """`raw` (the bytes of entry `name`) decoded as UTF-8, with `edits` applied, each at the
    position the parse found, as if all at once: they may come in any order, but must not
    overlap (a ThreeMFError naming `name` when they do). Edits at one byte keep the order given:
    two _InsertAfter of one element come out in that order, and an insertion at the end of one
    element comes before an edit of the next that starts at that same byte (siblings with no
    whitespace between them)."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ThreeMFError(f"{name} is not valid UTF-8 ({e})") from e
    patches = sorted((_edit_patch(raw, edit) for edit in edits), key=lambda p: (p[0], p[1]))  # stable
    for (_, end, _), (start, _, _) in zip(patches, patches[1:]):  # an insertion (start == end) touches nothing
        if start < end:
            raise ThreeMFError(f"two edits of {name} overlap at byte {start}")
    ascii_only = raw.isascii()

    def char(offset: int) -> int:
        return offset if ascii_only else len(raw[:offset].decode("utf-8"))

    return text_patches(text, [(char(start), char(end), new) for start, end, new in patches])


def _xml_attr(value: str) -> str:
    """`value` escaped for a double-quoted XML attribute."""
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


# The attributes of a start tag, after its name: each name and its quoted value (group 2 holds the
# value with its quotes). A quoted value is read whole, so a '>' or '=' inside one is never a token.
_ATTRIBUTE_RE = re.compile(rb"""\s+([^\s=/>]+)\s*=\s*("[^"]*"|'[^']*')""")


def _edit_patch(raw: bytes, edit: _XmlEdit) -> tuple[int, int, str]:
    """`edit` as a (start, end, replacement) patch of `raw`, in bytes."""
    if isinstance(edit, _Replace):
        return edit.span[0], edit.span[1], edit.text
    if isinstance(edit, _Remove):
        start, end = edit.span
        while start > 0 and raw[start - 1 : start] in (b" ", b"\t"):
            start -= 1
        if raw[end : end + 2] == b"\r\n":
            end += 2
        elif raw[end : end + 1] == b"\n":
            end += 1
        return start, end, ""
    if isinstance(edit, _InsertAfter):
        element = raw[edit.span[0] : edit.span[1]]
        indent = element[: len(element) - len(element.lstrip(b" \t"))].decode("ascii")
        return edit.span[1], edit.span[1], "\n" + indent + edit.text
    tag_start = edit.span[0]
    while raw[tag_start : tag_start + 1] in (b" ", b"\t"):
        tag_start += 1
    tag_end = _tag_end(raw, tag_start)
    close = tag_end - 2 if raw[tag_end - 2 : tag_end] == b"/>" else tag_end - 1
    name_end = tag_start + 1
    while name_end < close and raw[name_end : name_end + 1] not in b" \t\r\n/>":
        name_end += 1
    for m in _ATTRIBUTE_RE.finditer(raw, name_end, close):
        if m.group(1).decode("utf-8") == edit.name:
            return m.start(2), m.end(2), '"' + _xml_attr(edit.value) + '"'
    return close, close, f' {edit.name}="{_xml_attr(edit.value)}"'


def _parse_spans(
    data: bytes, name: str, tags: Iterable[str]
) -> tuple[ET.Element, dict[ET.Element, _Span]]:
    """`data` (entry `name`) as an element tree, plus the span of every element whose tag (in ET
    spelling, '{ns}tag') is one of `tags` — from the start of its indentation to just past its
    end tag, or past the '/>' of a self-closing one. `_parse_model` is this for <mesh>; the
    multi-object swap also needs the spans of <object>, <item> and <component> in the model files
    and of <object>, <part>, <metadata> and <model_instance> in model_settings.config.
    ThreeMFError when `data` is not valid XML.

    A custom expat pass, not ET.fromstring: expat is the parser ET uses, so the tree is the same
    (and invalid XML is still a ThreeMFError), but the pass also keeps the byte offset of each
    tag — the position ET throws away, which the write path needs to splice exactly what the
    parse found: namespaces, quotes and attribute values are settled by the XML rules, not by a
    second grammar guessing how the file was written. The spans are byte offsets: `_apply_edits`
    converts them to positions in the decoded text."""
    wanted = frozenset(tags)
    stack: list[ET.Element] = []
    spans: dict[ET.Element, _Span] = {}
    pending: dict[ET.Element, int] = {}  # each element waiting for its end tag: its span's start
    root: ET.Element | None = None
    parser = expat.ParserCreate(namespace_separator="}")

    def start(expat_name: str, attrs: dict[str, str]) -> None:
        nonlocal root
        tag = _et_name(expat_name)
        attrib = {_et_name(k): v for k, v in attrs.items()}
        elem = ET.SubElement(stack[-1], tag, attrib) if stack else ET.Element(tag, attrib)
        if root is None:
            root = elem
        stack.append(elem)
        if tag in wanted:
            tag_start = parser.CurrentByteIndex  # the '<' of the start tag
            tag_end = _tag_end(data, tag_start)
            if data[tag_end - 2 : tag_end] == b"/>":  # <tag .../>: the tag is the whole element
                spans[elem] = (_indent_start(data, tag_start), tag_end)
            else:
                pending[elem] = _indent_start(data, tag_start)

    def end(expat_name: str) -> None:
        elem = stack.pop()
        start_byte = pending.pop(elem, None)
        if start_byte is not None:  # the parser sits at the '<' of the end tag
            spans[elem] = (start_byte, data.find(b">", parser.CurrentByteIndex) + 1)

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    try:
        parser.Parse(data, True)
    except expat.ExpatError as e:
        raise ThreeMFError(f"{name} is not valid XML ({e})") from e
    if root is None:  # expat already rejected a document without an element
        raise ThreeMFError(f"{name} is not valid XML (no root element)")
    return root, spans


def _group_units(objects: Sequence[MeshObject]) -> list[_SwapUnit]:
    """`objects` (one per placement, in build order) grouped into units: one per mesh object
    (file, id), in the order of its first placement, its copies in theirs. A unit's name is its
    first copy's (`MeshObject.name`)."""
    groups: dict[tuple[str, str], list[MeshObject]] = {}
    for obj in objects:
        groups.setdefault((obj.file, obj.id), []).append(obj)
    return [
        _SwapUnit(
            file,
            oid,
            copies[0].name,
            tuple(dict.fromkeys(c.parent for c in copies if c.parent is not None)),
            tuple(copies),
        )
        for (file, oid), copies in groups.items()
    ]


def _render_edits(package: Package, edits: Mapping[str, Sequence[_XmlEdit]]) -> dict[str, str]:
    """The new text of each entry `edits` changes, its edits applied (`_apply_edits`).
    ThreeMFError when an entry is missing or is not UTF-8 text."""
    texts: dict[str, str] = {}
    for name, entry_edits in edits.items():
        if name not in package.contents:
            raise ThreeMFError(f"the 3MF has no {name} entry")
        texts[name] = _apply_edits(package.contents[name], entry_edits, name)
    return texts


# ---------------------------------------------------------------- several objects: the slices
#
# swap_meshes in steps, each a pure function from what the parse found to edits (`_XmlEdit`) and
# entries to add or remove: match the units with the new meshes; for each matched pair, the
# swap of its <mesh> and its records (source_offset_*, names); for each removed unit, the removal
# of its elements and files; for each added mesh, a clone of the last template unit, placed by
# `_placements_for_added`.

Layout = Literal["row", "random"]
"""How swap_meshes places added objects that `at` does not place: "row" puts each to the right
of the previous object (a `gap` apart), "random" at seeded random spots on the bed that overlap
nothing, falling back to the row when none fits."""

XY = tuple[float, float]
"""A point on the bed (x, y), in mm."""

_DEFAULT_BED: tuple[XY, XY] = ((0.0, 0.0), (256.0, 256.0))
"""The bed's (min, max) corners when a project's settings don't give `printable_area`."""


@dataclass
class _PackageEdits:
    """Everything swap_meshes changes in a package, gathered step by step and written at once:
    the in-place edits of each entry (`_render_edits`), the entries to add (name to text, in the
    order to write them), and the entries to remove."""

    edits: dict[str, list[_XmlEdit]]
    add: dict[str, str]
    remove: list[str]

    def merge(self, other: _PackageEdits) -> None:
        """Adds `other`'s edits, entries to add and entries to remove to these."""
        for entry, entry_edits in other.edits.items():
            self.edits.setdefault(entry, []).extend(entry_edits)
        self.add.update(other.add)
        self.remove.extend(other.remove)


def read_meshes(path: StrPath) -> list[Mesh]:
    """The meshes of an STL or a 3MF, one per mesh object, in build order (the order the slicer's
    object list shows them: the build items', then the components' inside each parent), each in
    its local coordinates, with its `paint_color` and `paint_seam` paint like read_mesh's. Copies
    of one mesh object give one mesh. An STL gives one mesh. ThreeMFError when the suffix is
    neither .stl nor .3mf, or the 3MF has no mesh object."""
    suffix = as_path(path).suffix.lower()
    if suffix == ".stl":
        return [read_stl(path)]
    if suffix != ".3mf":
        raise ThreeMFError(f"{path}: not an .stl or .3mf")
    units = _group_units(read_project_objects(path))  # its errors already name `path`
    if not units:
        raise ThreeMFError(f"{path}: no mesh objects")
    return [unit.mesh for unit in units]


def _match(units: Sequence[_SwapUnit], count: int, names: Sequence[str | None] | None) -> _Match:
    """How `count` new meshes pair with `units`. A new mesh whose name (`names[i]`) is the name
    of exactly one unit, and of no other new mesh, takes that unit; the other new meshes take
    the other units by position, in order. New meshes beyond the units are added; units beyond
    the new meshes are removed. `names`, when given, has one name per new mesh; a None name
    matches nothing. The pairs come in the units' order (build order), whatever the order of the
    new meshes."""
    by_name: dict[int, int] = {}  # new mesh -> the unit its name takes
    if names is not None:
        unit_names = [u.name for u in units]
        for m, name in enumerate(names):
            if name is not None and unit_names.count(name) == 1 and names.count(name) == 1:
                by_name[m] = unit_names.index(name)
    free_units = [u for u in range(len(units)) if u not in by_name.values()]
    free_new = [m for m in range(count) if m not in by_name]
    pairs = sorted([(u, m) for m, u in by_name.items()] + list(zip(free_units, free_new)))
    return _Match(tuple(pairs), tuple(free_new[len(free_units) :]), tuple(free_units[len(free_new) :]))


def _settings_spans(package: Package) -> tuple[ET.Element, dict[ET.Element, _Span]] | None:
    """model_settings.config parsed with the spans of its <object>, <part>, <metadata>,
    <model_instance> and <assemble_item> elements (`_parse_spans`); None when the package has
    none. ThreeMFError when it is not UTF-8 or not XML."""
    if package.strict_text(MODEL_SETTINGS) is None:
        return None
    return _parse_spans(
        package.contents[MODEL_SETTINGS], MODEL_SETTINGS, ("object", "part", "metadata", "model_instance", "assemble_item")
    )


def _part_records(settings: ET.Element, unit: _SwapUnit) -> list[ET.Element]:
    """The <part> elements of model_settings.config that describe `unit`: the part whose `id` is
    the unit's object id inside each <object> whose `id` is one of its parents (or, placed by a
    build item directly, the <object> whose `id` is the unit's own)."""
    by_id = {o.get("id"): o for o in settings.findall("object")}
    records: list[ET.Element] = []
    for parent in unit.parents:
        if (obj := by_id.get(parent)) is not None:
            records += [part for part in obj.findall("part") if part.get("id") == unit.id]
    if any(p.parent is None for p in unit.placements) and (obj := by_id.get(unit.id)) is not None:
        records += obj.findall("part")
    return list(dict.fromkeys(records))


def _source_offset_edits(
    settings: ET.Element, spans: Mapping[ET.Element, _Span], unit: _SwapUnit, center: Vec
) -> list[_XmlEdit]:
    """The edits that set the source_offset_x/y/z <metadata> of `unit`'s part records to `center`,
    the new mesh's centre; none when they have no such records (a project whose slicer wrote
    none keeps none)."""
    values = dict(zip("xyz", center))
    return [
        _SetAttribute(spans[m], "value", format_number(values[key[-1]]))
        for part in _part_records(settings, unit)
        for m in part.findall("metadata")
        if (key := m.get("key", "")) in ("source_offset_x", "source_offset_y", "source_offset_z")
    ]


def _name_edits(project: _Project, unit: _SwapUnit, name: str) -> tuple[dict[str, list[_XmlEdit]], str | None]:
    """The edits that name `unit` `name`, by entry, and the name a read of the result shows for
    it (its first copy's). In model_settings.config: the `name` <metadata> of its part records,
    and of each <object> record of a parent that holds no other part (or of its own, placed by a
    build item); a record without a `name` <metadata> gets none. When a copy is still shown no
    name by model_settings.config (a plain 3MF, or no record for it), the `name` attribute of the
    mesh's <object> in its model file, which the slicer shows then. The name shown is not `name`
    only when a record keeps showing another (a part with no name of its own, inside a parent
    named for several parts)."""
    edits: dict[str, list[_XmlEdit]] = {}
    shown: list[str | None] = [None] * len(unit.placements)
    if project.settings is not None:
        settings, spans = project.settings
        records = _part_records(settings, unit)
        by_id = {o.get("id"): o for o in settings.findall("object")}
        direct = [unit.id] if any(p.parent is None for p in unit.placements) else []
        owners = [
            o for oid in (*unit.parents, *direct)
            if (o := by_id.get(oid)) is not None and all(part in records for part in o.findall("part"))
        ]
        named: list[_XmlEdit] = [
            _SetAttribute(spans[m], "value", name)
            for record in dict.fromkeys([*records, *owners])
            for m in record.findall("metadata")
            if m.get("key") == "name"
        ]
        if named:
            edits[MODEL_SETTINGS] = named
        raw = project.package.contents[MODEL_SETTINGS]
        names = _names_in(_xml(_apply_edits(raw, named, MODEL_SETTINGS).encode("utf-8"), MODEL_SETTINGS))
        shown = [_shown_name(names, p.parent, unit.id) for p in unit.placements]
    if None in shown:
        if unit.file == DEFAULT_ROOT_MODEL:
            model, model_spans = project.root
        else:
            model, model_spans = _parse_spans(project.package.contents[unit.file], unit.file, (_q("object"),))
        obj = next(o for o in model.iter(_q("object")) if o.get("id") == unit.id)
        edits[unit.file] = [_SetAttribute(model_spans[obj], "name", name)]
    return edits, shown[0] if shown[0] is not None else name


def _swap_edits(project: _Project, unit: _SwapUnit, new: Mesh, name: str | None) -> tuple[_PackageEdits, SwapReport]:
    """The edits that swap `new` into `unit` — its <mesh> replaced by `new` fitted to its first
    placement (`fit_mesh`), its source_offset_* records set to `new`'s centre, and its name set
    to `name` when given — and the unit's report. ThreeMFError when its copies are placed in ways
    that differ by more than an XY shift (`_xy_equivalent`)."""
    first = unit.placements[0]
    if any(not _xy_equivalent(first.world, o.world) for o in unit.placements[1:]):
        raise ThreeMFError(
            f"object {unit.id} in {unit.file} is placed {len(unit.placements)} ways that differ by more "
            "than an XY shift (rotation, scale or height); can't fit one mesh to them all. "
            "Re-import the STL in the slicer instead."
        )
    fitted = fit_mesh(unit.mesh, new, first.world)
    element = project.package.contents[unit.file][first.mesh_span[0] : first.mesh_span[1]]
    indent = element[: len(element) - len(element.lstrip(b" \t"))].decode("ascii")
    edits: dict[str, list[_XmlEdit]] = {unit.file: [_Replace(first.mesh_span, indent + _mesh_xml(fitted, indent))]}
    if project.settings is not None:
        settings, spans = project.settings
        if records := _source_offset_edits(settings, spans, unit, new.center()):
            edits[MODEL_SETTINGS] = records
    shown = unit.name
    if name is not None:
        named, shown = _name_edits(project, unit, name)
        for entry, entry_edits in named.items():
            edits.setdefault(entry, []).extend(entry_edits)
    report = SwapReport(len(unit.placements), unit.mesh.size(), new.size(), first.painted, shown)
    return _PackageEdits(edits, {}, []), report


def _remove_edits(project: _Project, removed: Sequence[_SwapUnit], keep: Sequence[_SwapUnit]) -> _PackageEdits:
    """The edits that remove the units `removed`, each with all its copies, while the units
    `keep` stay. In the root model: the <component>s that place them, and every root <object>
    left with nothing to place — a parent all of whose components go, a mesh object of the root
    model — with its build <item>s. Their mesh <object>s in their model files, a whole file (and
    its rel in 3D/_rels/3dmodel.model.rels) when no unit of `keep` lives there. In
    model_settings.config: the <object> block, plate <model_instance>s and <assemble_item>s of
    each root <object> that goes, and the <part> record of a removed unit whose parent stays."""
    root, root_spans = project.root
    gone = {(u.file, u.id) for u in removed}
    kept_files = {u.file for u in keep}
    edits: dict[str, list[_XmlEdit]] = {}

    def drop(entry: str, span: _Span) -> None:
        edits.setdefault(entry, []).append(_Remove(span))

    objects = {o.get("id", ""): o for o in root.iter(_q("object"))}
    whole: dict[str, None] = {}  # the root <object>s that go whole, in order
    parts: set[tuple[str, str]] = set()  # (parent, part id): the part records of kept parents to remove
    for unit in removed:
        if unit.file == DEFAULT_ROOT_MODEL:
            whole[unit.id] = None
        for parent in unit.parents:
            components = list(objects[parent].iter(_q("component")))
            keys = [(c.get(_q("path", PROD_NS), "/" + DEFAULT_ROOT_MODEL).lstrip("/"), c.get("objectid", "")) for c in components]
            if all(key in gone for key in keys):
                whole[parent] = None
                continue
            for component, key in zip(components, keys):
                if key == (unit.file, unit.id):
                    drop(DEFAULT_ROOT_MODEL, root_spans[component])
            parts.add((parent, unit.id))
    for oid in whole:
        drop(DEFAULT_ROOT_MODEL, root_spans[objects[oid]])
    for item in root.iter(_q("item")):
        if item.get("objectid", "") in whole:
            drop(DEFAULT_ROOT_MODEL, root_spans[item])

    files: dict[str, None] = {}  # the model files that go whole, in order
    for file in dict.fromkeys(u.file for u in removed if u.file != DEFAULT_ROOT_MODEL):
        if file not in kept_files:
            files[file] = None
            continue
        model, spans = _parse_spans(project.package.contents[file], file, (_q("object"),))
        for obj in model.iter(_q("object")):
            if (file, obj.get("id", "")) in gone:
                drop(file, spans[obj])
    rels = project.package.contents.get(MODEL_RELS)
    if files and rels is not None:
        rel_root, rel_spans = _parse_spans(rels, MODEL_RELS, (_q("Relationship", RELS_NS),))
        for rel in rel_root.iter(_q("Relationship", RELS_NS)):
            if rel.get("Target", "").lstrip("/") in files:
                drop(MODEL_RELS, rel_spans[rel])

    if project.settings is not None:
        settings, spans = project.settings
        for obj in settings.findall("object"):
            oid = obj.get("id", "")
            if oid in whole:
                drop(MODEL_SETTINGS, spans[obj])
                continue
            for part in obj.findall("part"):
                if (oid, part.get("id", "")) in parts:
                    drop(MODEL_SETTINGS, spans[part])
        for instance in settings.iter("model_instance"):
            if _metadata(instance, "object_id") in whole:
                drop(MODEL_SETTINGS, spans[instance])
        for assembled in settings.iter("assemble_item"):
            if assembled.get("object_id", "") in whole:
                drop(MODEL_SETTINGS, spans[assembled])
    return _PackageEdits(edits, {}, list(files))


class _Ids(NamedTuple):
    """The fresh ids of one added object, unused anywhere in the package."""

    file: str
    """The new model file's zip entry name, 3D/Objects/object_K.model (used only when the
    template's mesh lives in a model file of its own)."""
    child: str
    """The mesh object's id (in the new file, or in the root model)."""
    parent: str
    """The root-model parent object's id (the object the slicer lists); unused when the
    template is placed by a build item directly."""
    identify: str
    """The plate <model_instance>'s identify_id: one more than the largest one used."""


_OBJECT_ID_RE = re.compile(rb"""<(?:[\w.-]+:)?object\s[^>]*?\bid\s*=\s*["'](\d+)["']""")
"""The id of an <object> start tag, in any model file's bytes."""


def _fresh_ids(project: _Project, count: int, parents: bool) -> list[_Ids]:
    """`count` sets of ids for added objects, none used in the project's package nor by each
    other. Object ids are taken above every <object> id of every model file and every <object>
    and <part> id of model_settings.config (Creality Print keeps them unique across files): two
    each when the added objects get a parent (`parents`), else one (`_Ids.parent` then unused)."""
    contents = project.package.contents
    used = [0]
    for name, data in contents.items():
        if name.endswith(".model"):
            used += [int(m.group(1)) for m in _OBJECT_ID_RE.finditer(data)]
    identify = [0]
    if project.settings is not None:
        config = project.settings[0]
        for elem in (*config.iter("object"), *config.iter("part")):
            if (oid := elem.get("id", "")).isdigit():
                used.append(int(oid))
        for instance in config.iter("model_instance"):
            if (value := _metadata(instance, "identify_id") or "").isdigit():
                identify.append(int(value))
    next_id, next_identify = max(used) + 1, max(identify) + 1
    files = set(contents)
    ids: list[_Ids] = []
    for k in range(count):
        child, parent = next_id, next_id + 1
        next_id += 2 if parents else 1
        n = parent
        while f"3D/Objects/object_{n}.model" in files:
            n += 1
        files.add(f"3D/Objects/object_{n}.model")
        ids.append(_Ids(f"3D/Objects/object_{n}.model", str(child), str(parent), str(next_identify + k)))
    return ids


class _Added(NamedTuple):
    """One object swap_meshes adds: its new mesh, ids, centre on the bed and name (None: the
    template's)."""

    mesh: Mesh
    ids: _Ids
    xy: XY
    name: str | None


def _indent(raw: bytes, span: _Span) -> str:
    """The indentation the element at `span` (which starts at its indentation) has."""
    element = raw[span[0] : span[1]]
    return element[: len(element) - len(element.lstrip(b" \t"))].decode("ascii")


def _prefix(raw: bytes, ns: str) -> str | None:
    """The prefix the XML file `raw` declares for the namespace `ns`; None when it declares none."""
    m = re.search(rb"""xmlns:([\w.-]+)\s*=\s*["']""" + re.escape(ns.encode()) + rb"""["']""", raw)
    return None if m is None else m.group(1).decode("ascii")


def _copy(raw: bytes, span: _Span) -> bytes:
    """The bytes of the element of `raw` at `span`, without its indentation: what an added
    element is copied from, its edits at positions in these bytes."""
    return raw[span[0] : span[1]].lstrip(b" \t")


def _whole(element: bytes) -> _Span:
    return (0, len(element))


def _uuid_edit(elem: ET.Element, element: bytes, prefix: str | None) -> list[_XmlEdit]:
    """A fresh p:UUID for the copy (`element`) of `elem`, when `elem` has one."""
    if prefix is None or elem.get(_q("UUID", PROD_NS)) is None:
        return []
    return [_SetAttribute(_whole(element), f"{prefix}:UUID", str(uuid.uuid4()))]


def _metadata_edits(element: bytes, values: Mapping[str, str], what: str) -> list[_XmlEdit]:
    """The edits that set the `value` of the <metadata> directly inside the copied record
    `element` whose key is in `values`."""
    tree, spans = _parse_spans(element, what, ("metadata",))
    return [
        _SetAttribute(spans[m], "value", values[key]) for m in tree.findall("metadata") if (key := m.get("key", "")) in values
    ]


IDENTITY_MATRIX = "1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"
"""model_settings.config's `matrix` of a part its component does not move."""


def _transform_text(t: Affine) -> str:
    return " ".join(format_number(x) for x in t.m)


def _add_edits(project: _Project, template: _SwapUnit, added: Sequence[_Added]) -> tuple[_PackageEdits, list[SwapReport]]:
    """The edits that add each of `added` as an object cloned from `template` (the project's
    last unit; its last copy), and their reports (`added` set, no `old_size`). Each new mesh is
    centred on the origin of its object, placed by a build item with the template's rotation
    (its copy's whole world transform, less the shift), its centre at its `xy` and its lowest
    point at the template's lowest world Z. Template placed by a parent: a new model file (the
    template file's header around a copy of the template's mesh <object> holding the new mesh)
    and its rel in 3D/_rels/3dmodel.model.rels (made when missing), or a mesh <object> after the
    template's when its mesh is in the root model; a root <object> with one <component> (no
    transform); a build <item> after the last one; fresh p:UUIDs where the template has them.
    Template placed by a build item directly (a plain 3MF): a copy of its mesh <object> and a build
    <item>. When the project has model_settings.config: a copy of the template's <object> block
    (extruder and overrides kept; only the template's part, its id the new mesh object's; the name;
    identity `matrix`; source_offset_* set to the new mesh's centre), a <model_instance> after the
    last one of the template's plate (instance 0, a fresh identify_id), and an <assemble_item>
    after the last one, when the template has them. A name with no settings record to hold it goes
    in the `name` attribute of the mesh <object>."""
    contents = project.package.contents
    root, root_spans = project.root
    root_raw = contents[DEFAULT_ROOT_MODEL]
    last = template.placements[-1]
    root_id = last.parent if last.parent is not None else template.id
    objects = list(root.iter(_q("object")))
    by_id = {o.get("id", ""): o for o in objects}
    items = list(root.iter(_q("item")))
    template_item = [i for i in items if i.get("objectid", "") == root_id][-1]
    lowest = min(last.world.apply(v)[2] for v in template.mesh.vertices)
    linear = Affine((*last.world.m[:9], 0.0, 0.0, 0.0))
    in_root = template.file == DEFAULT_ROOT_MODEL
    root_prefix = _prefix(root_raw, PROD_NS)
    if root_prefix is None and last.parent is not None and not in_root:
        raise ThreeMFError(f"{DEFAULT_ROOT_MODEL} declares no prefix for {PROD_NS}, needed for p:path")

    file_raw = contents[template.file]
    if in_root:
        model, model_spans = root, root_spans
    else:
        model, model_spans = _parse_spans(file_raw, template.file, (_q("object"), _q("mesh")))
    file_objects = list(model.iter(_q("object")))
    template_obj = next(o for o in file_objects if o.get("id") == template.id)
    obj_span = model_spans[template_obj]
    mesh_span = model_spans[next(e for e in template_obj if e.tag == _q("mesh"))]
    mesh_indent = _indent(file_raw, mesh_span)
    file_prefix = _prefix(file_raw, PROD_NS)
    strip = len(file_raw[obj_span[0] : obj_span[1]]) - len(file_raw[obj_span[0] : obj_span[1]].lstrip(b" \t"))
    mesh_in_obj = (mesh_span[0] - obj_span[0] - strip, mesh_span[1] - obj_span[0] - strip)  # in the copy _clone makes

    settings_block: ET.Element | None = None
    template_instance: ET.Element | None = None
    instance_after: ET.Element | None = None
    template_assembled: ET.Element | None = None
    if project.settings is not None:
        config, _ = project.settings
        settings_block = next((o for o in config.findall("object") if o.get("id") == root_id), None)
        for plate in config.iter("plate"):
            instances = plate.findall("model_instance")
            for instance in instances:
                if _metadata(instance, "object_id") == root_id:
                    template_instance, instance_after = instance, instances[-1]
        template_assembled = next((a for a in config.iter("assemble_item") if a.get("object_id") == root_id), None)

    edits: dict[str, list[_XmlEdit]] = {}
    add: dict[str, str] = {}
    new_files: list[str] = []  # the rel target of each new model file
    reports: list[SwapReport] = []
    for a in added:
        new_root_id = a.ids.parent if last.parent is not None else a.ids.child
        center = a.mesh.center()
        local = [_sub(v, center) for v in a.mesh.vertices]
        lo, hi = _world_box(local, linear)
        shift = (a.xy[0] - (lo[0] + hi[0]) / 2, a.xy[1] - (lo[1] + hi[1]) / 2, lowest - lo[2])
        transform = Affine((*linear.m[:9], *shift))
        mesh = Mesh(local, a.mesh.triangles, a.mesh.colors, a.mesh.seams)
        name_in_settings = a.name is not None and settings_block is not None

        element = _copy(file_raw, obj_span)
        obj_edits: list[_XmlEdit] = [
            _SetAttribute(_whole(element), "id", a.ids.child),
            _Replace(mesh_in_obj, mesh_indent + _mesh_xml(mesh, mesh_indent)),
            *_uuid_edit(template_obj, element, file_prefix),
        ]
        if a.name is not None and not name_in_settings:
            obj_edits.append(_SetAttribute(_whole(element), "name", a.name))
        obj_text = _apply_edits(element, obj_edits, template.file)
        if in_root:
            edits.setdefault(DEFAULT_ROOT_MODEL, []).append(_InsertAfter(root_spans[objects[-1]], obj_text))
        else:
            first, end = model_spans[file_objects[0]][0], model_spans[file_objects[-1]][1]
            head = file_raw[:first].decode("utf-8") + _indent(file_raw, obj_span)
            add[a.ids.file] = head + obj_text + file_raw[end:].decode("utf-8")
            new_files.append("/" + a.ids.file)
        if last.parent is not None:
            parent = by_id[last.parent]
            ind = _indent(root_raw, root_spans[parent])
            uuid_attr = f' {root_prefix}:UUID="{uuid.uuid4()}"' if root_prefix and parent.get(_q("UUID", PROD_NS)) else ""
            components = list(parent.iter(_q("component")))
            comp_uuid = (
                f' {root_prefix}:UUID="{uuid.uuid4()}"'
                if root_prefix and any(c.get(_q("UUID", PROD_NS)) for c in components) else ""
            )
            path = "" if in_root else f' {root_prefix}:path="/{a.ids.file}"'
            edits.setdefault(DEFAULT_ROOT_MODEL, []).append(
                _InsertAfter(
                    root_spans[objects[-1]],
                    f'<object id="{a.ids.parent}"{uuid_attr} type="model">\n{ind} <components>\n'
                    f'{ind}  <component{path} objectid="{a.ids.child}"{comp_uuid} transform="1 0 0 0 1 0 0 0 1 0 0 0"/>\n'
                    f"{ind} </components>\n{ind}</object>",
                )
            )
        element = _copy(root_raw, root_spans[template_item])
        item_edits: list[_XmlEdit] = [
            _SetAttribute(_whole(element), "objectid", new_root_id),
            _SetAttribute(_whole(element), "transform", _transform_text(transform)),
            *_uuid_edit(template_item, element, root_prefix),
        ]
        edits.setdefault(DEFAULT_ROOT_MODEL, []).append(
            _InsertAfter(root_spans[items[-1]], _apply_edits(element, item_edits, DEFAULT_ROOT_MODEL))
        )

        if project.settings is not None:
            settings_raw = contents[MODEL_SETTINGS]
            config, spans = project.settings
            if settings_block is not None:
                element = _copy(settings_raw, spans[settings_block])
                block = _apply_edits(element, _block_edits(element, template, a, new_root_id), MODEL_SETTINGS)
                edits.setdefault(MODEL_SETTINGS, []).append(_InsertAfter(spans[config.findall("object")[-1]], block))
            if template_instance is not None and instance_after is not None:
                element = _copy(settings_raw, spans[template_instance])
                values = {"object_id": new_root_id, "instance_id": "0", "identify_id": a.ids.identify}
                instance_text = _apply_edits(element, _metadata_edits(element, values, MODEL_SETTINGS), MODEL_SETTINGS)
                edits.setdefault(MODEL_SETTINGS, []).append(_InsertAfter(spans[instance_after], instance_text))
            if template_assembled is not None:
                element = _copy(settings_raw, spans[template_assembled])
                assembled_edits: list[_XmlEdit] = [
                    _SetAttribute(_whole(element), "object_id", new_root_id),
                    _SetAttribute(_whole(element), "instance_id", "0"),
                    _SetAttribute(_whole(element), "transform", _transform_text(transform)),
                ]
                assembled = _apply_edits(element, assembled_edits, MODEL_SETTINGS)
                last_assembled = list(config.iter("assemble_item"))[-1]
                edits.setdefault(MODEL_SETTINGS, []).append(_InsertAfter(spans[last_assembled], assembled))
        shown = a.name if a.name is not None else template.name
        reports.append(SwapReport(1, None, a.mesh.size(), False, shown, True))

    if new_files:
        _rel_edits(contents, new_files, edits, add)
    return _PackageEdits(edits, add, []), reports


_MODEL_REL_TYPE = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"


def _rel_edits(contents: Mapping[str, bytes], targets: Sequence[str], edits: dict[str, list[_XmlEdit]], add: dict[str, str]) -> None:
    """Adds a rel for each of `targets` (new model files) to 3D/_rels/3dmodel.model.rels: a copy
    of its last <Relationship> with a fresh Id, after it; the whole file, in `add`, when the
    package has none (or one without a <Relationship>)."""
    rels = contents.get(MODEL_RELS)
    tag = _q("Relationship", RELS_NS)
    if rels is not None:
        rel_root, rel_spans = _parse_spans(rels, MODEL_RELS, (tag,))
        existing = list(rel_root.iter(tag))
        if existing:
            used = {r.get("Id", "") for r in existing}
            n = len(existing)
            element = _copy(rels, rel_spans[existing[-1]])
            for target in targets:
                n += 1
                while f"rel-{n}" in used:
                    n += 1
                used.add(f"rel-{n}")
                rel_edits: list[_XmlEdit] = [
                    _SetAttribute(_whole(element), "Target", target),
                    _SetAttribute(_whole(element), "Id", f"rel-{n}"),
                    _SetAttribute(_whole(element), "Type", _MODEL_REL_TYPE),
                ]
                rel = _apply_edits(element, rel_edits, MODEL_RELS)
                edits.setdefault(MODEL_RELS, []).append(_InsertAfter(rel_spans[existing[-1]], rel))
            return
        raise ThreeMFError(f"{MODEL_RELS} has no <Relationship> to copy")
    lines = "".join(
        f' <Relationship Target="{t}" Id="rel-{k}" Type="{_MODEL_REL_TYPE}"/>\n' for k, t in enumerate(targets, start=1)
    )
    add[MODEL_RELS] = (
        f'<?xml version="1.0" encoding="UTF-8"?>\n<Relationships xmlns="{RELS_NS}">\n{lines}</Relationships>'
    )


def _block_edits(element: bytes, template: _SwapUnit, a: _Added, root_id: str) -> list[_XmlEdit]:
    """The edits that turn the copy `element` of the template's model_settings.config <object>
    block into the added object's: its id; only the template's part kept (the first, for a
    template placed directly), its id the new mesh object's, its `matrix` the identity and its
    source_offset_* the new mesh's centre; the object's and the part's name `a.name`, when given."""
    tree, spans = _parse_spans(element, MODEL_SETTINGS, ("object", "part", "metadata"))
    parts = tree.findall("part")
    direct = root_id == a.ids.child
    keep = parts[0] if direct and parts else next((p for p in parts if p.get("id") == template.id), None)
    out: list[_XmlEdit] = [_SetAttribute(spans[tree], "id", root_id)]
    out += [_Remove(spans[p]) for p in parts if p is not keep]
    center = dict(zip(("source_offset_x", "source_offset_y", "source_offset_z"), (format_number(c) for c in a.mesh.center())))
    names = {"name": a.name} if a.name is not None else {}
    out += [_SetAttribute(spans[m], "value", names[m.get("key", "")]) for m in tree.findall("metadata") if m.get("key") in names]
    if keep is not None:
        out.append(_SetAttribute(spans[keep], "id", a.ids.child))
        values = {**center, "matrix": IDENTITY_MATRIX, **names}
        out += [_SetAttribute(spans[m], "value", values[m.get("key", "")]) for m in keep.findall("metadata") if m.get("key") in values]
    return out


def _world_box(vertices: Iterable[Vec], world: Affine) -> tuple[Vec, Vec]:
    """The world (min, max) corners of `vertices` placed by `world`."""
    points = [world.apply(v) for v in vertices]
    return (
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


def _row_positions(placed: Sequence[tuple[Vec, Vec]], sizes: Sequence[Vec], gap: float) -> list[XY]:
    """The centres of new objects of `sizes` (world bounding-box sizes) in a row: the first one's
    box `gap` to the right of the rightmost of `placed` (world (min, max) corners), each next one
    `gap` to the right of the one before, all centred on the Y of the last of `placed`."""
    (lo, hi) = placed[-1]
    y = (lo[1] + hi[1]) / 2
    x = max(h[0] for _, h in placed)
    centres: list[XY] = []
    for size in sizes:
        centres.append((x + gap + size[0] / 2, y))
        x += gap + size[0]
    return centres


def _random_positions(
    placed: Sequence[tuple[Vec, Vec]], sizes: Sequence[Vec], bed: tuple[XY, XY], gap: float, seed: int | None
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
    placed: Sequence[tuple[Vec, Vec]],
    sizes: Sequence[Vec],
    at: Sequence[XY | None] | None,
    layout: Layout,
    bed: tuple[XY, XY],
    gap: float,
    seed: int | None,
) -> list[XY]:
    """The centre on the bed of each added object of `sizes`: `at[i]` when given, else by
    `layout` among the objects already `placed` (world (min, max) corners) and the ones `at`
    places; "random" falls back to the row when it finds no spots."""
    xys: list[XY | None] = list(at) if at is not None else [None] * len(sizes)
    boxes = list(placed)
    for xy, size in zip(xys, sizes):
        if xy is not None:
            boxes.append(((xy[0] - size[0] / 2, xy[1] - size[1] / 2, 0.0), (xy[0] + size[0] / 2, xy[1] + size[1] / 2, size[2])))
    rest = [i for i, xy in enumerate(xys) if xy is None]
    rest_sizes = [sizes[i] for i in rest]
    found = _random_positions(boxes, rest_sizes, bed, gap, seed) if layout == "random" else None
    for i, xy in zip(rest, found if found is not None else _row_positions(boxes, rest_sizes, gap)):
        xys[i] = xy
    return [xy for xy in xys if xy is not None]


def swap_meshes(
    project: StrPath,
    new: Sequence[Mesh],
    *,
    names: Sequence[str] | None = None,
    at: Sequence[XY | None] | None = None,
    layout: Layout = "row",
    seed: int | None = None,
    gap: float = 5.0,
    scrub: bool = True,
) -> MultiSwapReport:
    """Swaps the meshes `new` into the mesh objects of the 3MF at `project` — a slicer project or
    a plain one — and writes it in place, like swap_mesh does for one object. The match: a new
    mesh whose name (`names`, one per mesh) is the name of exactly one object, and of no other
    new mesh, takes that object; the rest take the remaining objects by position, in build order
    (read_meshes' order), so duplicate names fall back to position. Each swapped object is fitted
    to its own placement and gets its own source_offset_*; its settings (extruder, overrides) are
    kept, and its name set to `names[i]` when given: in model_settings.config (its part's name,
    and its object's when the object holds no other part), else in the `name` attribute of its
    <object>, where the slicer reads it on a plain 3MF. The report lists the objects in build
    order.

    New meshes beyond the project's objects are added, each cloned from the last object (its
    settings, rotation and plate), its centre at `at[i]` (x, y on the bed) when given — `at` has
    one entry per new mesh, like `names`; entries of swapped meshes are ignored, None leaves the
    mesh to `layout` — else placed by `layout` with `gap` between objects: "row" to the right of
    the rightmost object, "random" at spots drawn from `seed` inside the bed (printable_area of
    the project settings, else 256 x 256 mm) clear of every other object, or in the row when no
    such spots are found. The slicer can re-arrange them. Objects beyond
    the new meshes are removed, with all their copies and records. Thumbnails are left as they
    are. Unless `scrub` is False, absolute paths are cut to bare file names, like `scrub_paths`.
    ThreeMFError, the file left untouched, when `new` is empty, `names` or `at` has the wrong
    length, `layout` is unknown, the 3MF has no mesh object, or an object's copies differ by more than an XY shift."""
    if not new:
        raise ThreeMFError(f"{project}: no meshes to swap in")
    if names is not None and len(names) != len(new):
        raise ThreeMFError(f"{project}: {len(names)} names for {len(new)} meshes")
    if at is not None and len(at) != len(new):
        raise ThreeMFError(f"{project}: {len(at)} positions (at) for {len(new)} meshes")
    if layout not in ("row", "random"):
        raise ThreeMFError(f"{project}: unknown layout {layout!r} (row or random)")
    return _swap_meshes_package(
        project, read_package(project), new, names=names, at=at, layout=layout, seed=seed, gap=gap, scrub=scrub
    )


def _swap_meshes_package(
    project: StrPath,
    package: Package,
    new: Sequence[Mesh],
    *,
    names: Sequence[str | None] | None,
    at: Sequence[XY | None] | None,
    layout: Layout,
    seed: int | None,
    gap: float,
    scrub: bool,
) -> MultiSwapReport:
    """The whole of swap_meshes after its argument checks, minus the read: `new` swapped into the
    mesh objects of `package`, written back to `project` in place. put_3mfs hands it the package
    its slicer detection already read, as put_3mf does with _swap_package. A None name in `names`
    leaves that object's name as it is and matches no object by name."""
    try:
        parsed = _parse_project(package)
        units = _group_units(parsed.objects)
        if not units:
            raise ThreeMFError("no mesh objects")
        match = _match(units, len(new), names)
        gathered = _PackageEdits({}, {}, [])
        reports: list[SwapReport] = []
        for u, m in match.pairs:
            edits, report = _swap_edits(parsed, units[u], new[m], names[m] if names is not None else None)
            gathered.merge(edits)
            reports.append(report)
        if match.removed:
            kept = [units[u] for u, _ in match.pairs]
            gathered.merge(_remove_edits(parsed, [units[u] for u in match.removed], kept))
        if match.added:
            template = units[-1]
            placed = [
                _world_box(fit_mesh(units[u].mesh, new[m], units[u].placements[0].world).vertices, p.world)
                for u, m in match.pairs
                for p in units[u].placements
            ]
            linear = Affine((*template.placements[-1].world.m[:9], 0.0, 0.0, 0.0))
            sizes = [_sub(*reversed(_world_box(new[m].vertices, linear))) for m in match.added]
            at_added = [at[m] for m in match.added] if at is not None else None
            xys = _placements_for_added(placed, sizes, at_added, layout, _bed(package), gap, seed)
            ids = _fresh_ids(parsed, len(match.added), template.placements[-1].parent is not None)
            added = [
                _Added(new[m], i, xy, names[m] if names is not None else None)
                for m, i, xy in zip(match.added, ids, xys)
            ]
            edits, added_reports = _add_edits(parsed, template, added)
            gathered.merge(edits)
            reports += added_reports
    except ThreeMFError as e:
        raise ThreeMFError(f"{project}: {e}") from e
    _write_edits(project, package, gathered, scrub=scrub)
    return MultiSwapReport(tuple(reports), len(match.added), len(match.removed))


# ---------------------------------------------------------------- private paths


def _bare_name(path: str) -> str:
    """A matched absolute path cut to its file name: whatever follows its last separator."""
    return path.replace("\\", "/").rsplit("/", 1)[-1]


def _path_matches(text: str, parts: frozenset[str]) -> list[re.Match[str]]:
    """The runs of `text` that hold an absolute path, as its PATH_CANDIDATE_RE matches that
    plumbum's LocalPath(...).is_absolute() accepts. Not accepted: the 3MF's own part names
    (`parts`: a `Target` or `p:path` value like /3D/3dmodel.model starts like an absolute path
    but names an entry of the zip, not a file). LocalPath, not as_path: as_path goes through
    local.path(), which joins a relative path onto the current directory — every run would come
    out absolute."""
    return [
        m
        for m in PATH_CANDIDATE_RE.finditer(text)
        if m.group()[1:] not in parts and LocalPath(m.group()).is_absolute()
    ]


def _scrubbed_plain_text(text: str, parts: frozenset[str]) -> tuple[str, list[str]]:
    """`text`, read as is, with every absolute path cut to its bare file name, and the paths cut."""
    matches = _path_matches(text, parts)
    patches = [(m.start(), m.end(), _bare_name(m.group())) for m in matches]
    return text_patches(text, patches), [m.group() for m in matches]


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _scrubbed_text(text: str, parts: frozenset[str]) -> tuple[str, list[str]]:
    """`text` with every absolute path cut to its bare file name — the write side of what
    `private_paths` reports — and the paths cut. A JSON text (a slicer's project_settings.config)
    is scanned string value by string value, decoded: in the raw text an escape is a backslash
    — a newline in a G-code value is backslash + n — and would read as a Windows separator, while
    a real Windows path is doubled up (C:\\\\Users). Only a string holding a path is re-encoded;
    the rest of the text is left byte for byte."""
    if not _is_json(text):
        return _scrubbed_plain_text(text, parts)
    patches: list[tuple[int, int, str]] = []
    found: list[str] = []
    for literal in JSON_STRING_RE.finditer(text):
        scrubbed, paths = _scrubbed_plain_text(json.loads(literal.group()), parts)
        if paths:
            patches.append((literal.start(), literal.end(), json.dumps(scrubbed, ensure_ascii=False)))
            found += paths
    return text_patches(text, patches), found


def _utf8_entries(package: Package, texts: Mapping[str, str] = {}) -> Iterator[tuple[str, str]]:
    """Every entry of `package` as UTF-8 text, in order — `texts`' new version of an entry when
    one was computed, its stored bytes otherwise — skipping the entries that are not text. The
    one scan both sides of the private-path check share: what `private_paths` reports and what
    the scrubber rewrites are the same entries, and what neither can read is skipped by both."""
    for name, data in package.contents.items():
        if name in texts:
            yield name, texts[name]
            continue
        try:
            yield name, data.decode("utf-8")
        except UnicodeDecodeError:
            continue


def _scrubbed_entries(
    package: Package, texts: Mapping[str, str], added: Mapping[str, str] = {}
) -> tuple[dict[str, str], int]:
    """The entries of `package`, and the entries `added` to it (name to text), whose text holds an
    absolute path, those paths cut to bare file names (an entry `texts` rewrites is scrubbed as it
    now stands), and how many paths were cut. The names of the added entries are entries of the
    3MF too, never paths to cut. Only the changed entries are returned, for the caller to merge
    over `texts` and `added`."""
    scrubbed: dict[str, str] = {}
    changed = 0
    parts = frozenset(package.contents) | frozenset(added)
    for name, text in [*_utf8_entries(package, texts), *added.items()]:
        patched, paths = _scrubbed_text(text, parts)
        if paths:
            scrubbed[name] = patched
            changed += len(paths)
    return scrubbed, changed


def private_paths(path: StrPath) -> list[str]:
    """The absolute local paths found in the text entries of a 3MF, as "entry: path".
    Entries that are not UTF-8 text (thumbnails, pictures, ...) are skipped, and so are the
    3MF's own part names (`Target`, `p:path`): they start like absolute paths but name entries
    of the zip, not files."""
    package = read_package(path)
    parts = frozenset(package.contents)
    found: list[str] = []
    for name, text in _utf8_entries(package):
        found += [f"{name}: {match}" for match in sorted(set(_scrubbed_text(text, parts)[1]))]
    return found


def scrub_paths(path: StrPath) -> int:
    """Replaces the absolute paths of a 3MF by bare file names, wherever they sit in its text
    entries — the same entries `private_paths` scans, so a path it reports is always one the
    scrub can cut (entries that are not UTF-8 text are skipped by both). Returns how many were
    replaced (0: the file is left untouched)."""
    package = read_package(path)
    texts, changed = _scrubbed_entries(package, {})
    if changed:
        write_package(path, package, texts)
    return changed


def put_3mf(new_3mf: StrPath, dst: StrPath) -> SwapReport | None:
    """Writes the 3MF `new_3mf` to `dst`. When `dst` is an existing slicer project, only its mesh
    is swapped in place (swap_mesh, settings kept) and its SwapReport is returned; `new_3mf` is
    read for the swap (read_mesh), so it must be an STL or 3MF holding one mesh object (placed
    any number of times). A project that holds several mesh objects (a part cut in two, a part
    added) is refused with a ThreeMFError, and left untouched. Otherwise `dst` is replaced by a fresh copy of `new_3mf` — its bytes verbatim, not
    validated — and None is returned. A `dst` that exists but isn't a zip is a ThreeMFError, and
    is left untouched. `dst` is read once: the package the slicer detection read is the one
    swapped, not a second read's."""
    package = _slicer_package(dst, strict=True)
    if package is not None:
        return _swap_package(dst, package, read_mesh(new_3mf))
    as_path(new_3mf).copy(as_path(dst), override=True)
    return None


def put_3mfs(new_3mf: StrPath, dst: StrPath) -> MultiSwapReport | None:
    """Writes the 3MF `new_3mf` to `dst`, like put_3mf but for several objects. When `dst` is an
    existing slicer project, the meshes of `new_3mf` (read_meshes, with their names when it has
    any) are swapped into it in place (swap_meshes: settings kept, objects added or removed to
    match) and the MultiSwapReport is returned; objects of `new_3mf` without a name keep the name
    of the object they replace, and match by position. Otherwise `dst` is replaced by a fresh copy
    of `new_3mf`, its bytes verbatim, and None is returned. A `dst` that exists but isn't a zip is
    a ThreeMFError, and is left untouched; so is one whose swap fails. `dst` is read once."""
    package = _slicer_package(dst, strict=True)
    if package is None:
        as_path(new_3mf).copy(as_path(dst), override=True)
        return None
    meshes, names = _meshes_and_names(new_3mf)
    return _swap_meshes_package(
        dst, package, meshes, names=names, at=None, layout="row", seed=None, gap=5.0, scrub=True
    )


def _meshes_and_names(path: StrPath) -> tuple[list[Mesh], list[str | None] | None]:
    """read_meshes(`path`) with the name of each mesh object (`MeshObject.name`, the first
    copy's), or None for the names when none has one (an STL never has)."""
    if as_path(path).suffix.lower() != ".3mf":
        return read_meshes(path), None
    units = _group_units(read_project_objects(path))
    if not units:
        raise ThreeMFError(f"{path}: no mesh objects")
    names = [u.name for u in units]
    return [u.mesh for u in units], names if any(n is not None for n in names) else None
