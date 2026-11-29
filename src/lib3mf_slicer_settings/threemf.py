"""Edit slicer 3MF projects without losing their settings.

Two kinds of 3MF:
  * plain meshes, e.g. written by OpenSCAD (no print settings), and
  * slicer projects saved by Creality Print / Orca / Bambu Studio / PrusaSlicer, which add print
    settings (Metadata/*.config), plate thumbnails, and their own object layout.

A slicer project is edited in place, not rebuilt: `swap_mesh` replaces only the triangles of its
object(s) — plus the `source_offset_*` records of model_settings.config, set to the new mesh's
centre — leaving the print settings, the placement on the plate and the thumbnails byte for byte.
3MF libraries (lib3mf, trimesh) drop the slicer metadata, so this edits the zip with zipfile + re.

Creality/Orca/Bambu store each object's mesh centred on its bounding box, with the placement on
the plate in separate transforms. The new mesh is centred the same way, and moved so that its
lowest point stays at the same height (on the bed).

Creality/Orca also record the absolute path of every imported file (`source_file` in
Metadata/model_settings.config). Those paths name local folders and must not be published, so
`scrub_paths` (and `swap_mesh`, unless `scrub=False`) cuts them down to the bare file name.
"""

from __future__ import annotations

import re
import struct
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass
from typing import NamedTuple

import pydash as py_

from ._zip import DEFAULT_ROOT_MODEL, MODEL_SETTINGS, SLICER_CONFIGS, Package, read_package, write_package
from .common import StrPath, ThreeMFError, as_path, format_number

Vec = tuple[float, float, float]
"""A point or vector (x, y, z), in mm."""
Tri = tuple[int, int, int]
"""A triangle: the indices of its 3 vertices into `Mesh.vertices`."""

CORE_NS = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
PROD_NS = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
SOURCE_FILE_RE = re.compile(r'(key="source_file"\s+value=")([^"]*)(")')
# Absolute paths of macOS, Linux and Windows home folders / drives.
ABSOLUTE_PATH_RE = re.compile(r'(?:/Users/|/home/|\b[A-Za-z]:\\)[^"<>\r\n]*')
SAME_SIZE_TOLERANCE = 0.01  # mm
PLACEMENT_TOLERANCE = 1e-9  # how close two placements of one object must be to count as the same, beyond an XY shift


# ---------------------------------------------------------------- meshes


@dataclass(frozen=True)
class Mesh:
    """A triangle mesh: vertices shared by the triangles, in mm."""

    vertices: list[Vec]
    triangles: list[Tri]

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
    project whose objects all have that same mesh (copies), in its local coordinates."""
    suffix = as_path(path).suffix.lower()
    if suffix == ".stl":
        return read_stl(path)
    if suffix == ".3mf":
        meshes = [o.mesh for o in read_project_objects(path)]
        if not meshes or any(m != meshes[0] for m in meshes[1:]):
            raise ThreeMFError(f"{path}: expected 1 mesh object (or identical copies), found {len(meshes)}")
        return meshes[0]
    raise ThreeMFError(f"{path}: not an .stl or .3mf")


def read_stl(path: StrPath) -> Mesh:
    """Reads a binary or ASCII STL, deduplicating the vertices its triangles share. A file is read
    as binary when its length is exactly 84 + 50 triangles as declared at byte 80, or bigger only
    by trailing padding, unless it starts like an ASCII one ("solid")."""
    raw = as_path(path).read(mode="rb")
    data = raw if isinstance(raw, bytes) else raw.encode("utf-8")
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
        for i in range(0, len(pts) - 2, 3):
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


def _root_model_name(contents: Mapping[str, bytes]) -> str:
    if "_rels/.rels" not in contents:
        return DEFAULT_ROOT_MODEL
    rels = _xml(contents["_rels/.rels"], "_rels/.rels")
    for rel in rels.iter(_q("Relationship", REL_NS)):
        if rel.get("Type", "").endswith("/3dmodel"):
            return rel.get("Target", DEFAULT_ROOT_MODEL).lstrip("/")
    return DEFAULT_ROOT_MODEL


class _ParsedObject(NamedTuple):
    """An object of a model file that has a mesh: its id, its mesh, and whether its triangles carry paint data."""

    id: str
    mesh: Mesh
    painted: bool


def _mesh_objects(model: ET.Element, name: str) -> list[_ParsedObject]:
    """Every object of the model `model` (parsed from the model file `name`) that has a mesh."""
    found: list[_ParsedObject] = []
    for obj in model.iter(_q("object")):
        mesh = obj.find(_q("mesh"))
        if mesh is None:
            continue
        vertices: list[Vec] = [
            (float(v.get("x", 0)), float(v.get("y", 0)), float(v.get("z", 0)))
            for v in mesh.iter(_q("vertex"))
        ]
        tris = list(mesh.iter(_q("triangle")))
        triangles: list[Tri] = [(int(t.get("v1", 0)), int(t.get("v2", 0)), int(t.get("v3", 0))) for t in tris]
        painted = any(set(t.attrib) - {"v1", "v2", "v3"} for t in tris)
        found.append(_ParsedObject(obj.get("id", ""), Mesh(vertices, triangles), painted))
    return found


class _ChildKey(NamedTuple):
    """An object a component of the root model references: the model file its mesh is in, and its object id there."""

    file: str
    id: str


class _Parent(NamedTuple):
    """The parent object that places a child with a component, and the component's transform."""

    id: str
    transform: Affine


@dataclass(frozen=True)
class _MeshObject:
    file: str
    id: str
    mesh: Mesh
    painted: bool
    world: Affine


def _find_mesh_objects(contents: Mapping[str, bytes]) -> list[_MeshObject]:
    """The mesh objects of the 3MF `contents`: one per placement (a build item, or a component of
    a placed parent), following components one level deep to the model files they reference."""
    root_name = _root_model_name(contents)
    root = _xml(_entry(contents, root_name, "the root model"), root_name)
    items: dict[str, list[Affine]] = {}  # one transform per <item> of each root-model object id
    for i in root.iter(_q("item")):
        items.setdefault(i.get("objectid", ""), []).append(Affine.parse(i.get("transform")))
    parents: dict[_ChildKey, list[_Parent]] = {}  # one entry per <component> that references a child
    parent_ids = {o.get("id", "") for o in root.iter(_q("object")) if o.find(_q("components")) is not None}
    for obj in root.iter(_q("object")):
        for comp in obj.iter(_q("component")):
            child_file = comp.get(_q("path", PROD_NS), "/" + root_name).lstrip("/")
            child_id = comp.get("objectid", "")
            if child_file == root_name and child_id in parent_ids:
                raise ThreeMFError(f"object {child_id} has <components>: components go only one level")
            parents.setdefault(_ChildKey(child_file, child_id), []).append(
                _Parent(obj.get("id", ""), Affine.parse(comp.get("transform")))
            )

    model_files = sorted({root_name, *(child.file for child in parents)})
    objects: list[_MeshObject] = []
    for name in model_files:
        data = _entry(contents, name, "the root model" if name == root_name else "a component of the root model")
        model = _xml(data, name)
        if name != root_name and next(model.iter(_q("components")), None) is not None:
            raise ThreeMFError(f"{name} has <components>: components go only one level")
        for parsed in _mesh_objects(model, name):
            for world in _placements(parsed, name, root_name, items, parents):
                objects.append(_MeshObject(name, parsed.id, parsed.mesh, parsed.painted, world))
    return objects


def _placements(
    parsed: _ParsedObject,
    file: str,
    root_name: str,
    items: Mapping[str, list[Affine]],
    parents: Mapping[_ChildKey, list[_Parent]],
) -> list[Affine]:
    """Every world transform that places the mesh object `parsed` of model file `file` on the
    plate: one per build item of the object itself (root model only), and one per build item of
    each parent that references it with a component. ThreeMFError when nothing places it."""
    worlds: list[Affine] = list(items.get(parsed.id, [])) if file == root_name else []
    for parent in parents.get(_ChildKey(file, parsed.id), []):
        parent_items = items.get(parent.id, [])
        if not parent_items:
            raise ThreeMFError(f"object {parent.id} in {root_name} is not placed")
        worlds += [parent.transform.then(item) for item in parent_items]
    if not worlds:
        raise ThreeMFError(f"object {parsed.id} in {file} is not placed")
    return worlds


def read_project_objects(path: StrPath) -> list[_MeshObject]:
    """The mesh objects of the 3MF at `path` (a plain one or a slicer project), following the
    components to the model files they reference: one object per placement — one per build item
    of an object, and one per component of a placed parent, so copies of one mesh each count —
    each with its mesh in local coordinates and the transform that places it on the plate. A 3MF
    with malformed XML, that names a missing entry, whose components go more than one level deep,
    or that has an object no build item places, is a ThreeMFError."""
    package = read_package(path)
    try:
        return _find_mesh_objects(package.contents)
    except ThreeMFError as e:
        raise ThreeMFError(f"{path}: {e}") from e


def _has_slicer_config(package: Package) -> bool:
    return any(c in package.contents for c in SLICER_CONFIGS)


def is_slicer_project(path: StrPath) -> bool:
    """Whether `path` is a 3MF saved by a slicer (False if it is missing or not a zip)."""
    if not as_path(path).exists():
        return False
    try:
        return _has_slicer_config(read_package(path))
    except ThreeMFError:
        return False


# ---------------------------------------------------------------- mesh swap


@dataclass(frozen=True)
class SwapReport:
    """What swap_mesh changed, as data to word the outcome with."""

    objects: int
    """How many objects had their mesh replaced: one per placement, so copies of one object
    (several build items or components for it) each count."""
    old_size: Vec
    """The bounding-box size the replaced meshes shared."""
    new_size: Vec
    """The bounding-box size of the new mesh."""
    dropped_paint: bool
    """Whether a replaced mesh carried per-triangle paint data (supports, seams, colours), which
    the new mesh does not keep."""


def fit_mesh(old: Mesh, new: Mesh, world: Affine) -> list[Vec]:
    """New vertices in the old object's coordinates: centred like the old ones, and lifted through
    `world` so their lowest point keeps the old lowest world Z (on the bed)."""
    shift = _sub(old.center(), new.center())
    moved = [_add(v, shift) for v in new.vertices]
    old_min_z = min(world.apply(v)[2] for v in old.vertices)
    new_min_z = min(world.apply(v)[2] for v in moved)
    lift = world.solve_linear((0.0, 0.0, old_min_z - new_min_z))
    return [_add(v, lift) for v in moved]


def _mesh_xml(vertices: list[Vec], triangles: list[Tri], indent: str) -> str:
    i1, i2 = indent + " ", indent + "  "
    f = format_number
    lines = [f"<mesh>", f"{i1}<vertices>"]
    lines += [f'{i2}<vertex x="{f(x)}" y="{f(y)}" z="{f(z)}"/>' for x, y, z in vertices]
    lines += [f"{i1}</vertices>", f"{i1}<triangles>"]
    lines += [f'{i2}<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in triangles]
    lines += [f"{i1}</triangles>", f"{indent}</mesh>"]
    return "\n".join(lines)


def _replace_object_mesh(model_text: str, object_id: str, vertices: list[Vec], triangles: list[Tri]) -> str:
    obj_re = re.compile(r'<object\b[^>]*\bid="' + re.escape(object_id) + r'"[^>]*>.*?</object>', re.DOTALL)
    match = obj_re.search(model_text)
    if match is None:
        raise ThreeMFError(f"object {object_id} not found")
    obj_text = match.group(0)
    mesh_re = re.compile(r"([ \t]*)<mesh>.*?</mesh>", re.DOTALL)
    mesh_match = mesh_re.search(obj_text)
    if mesh_match is None:
        raise ThreeMFError(f"object {object_id} has no <mesh>")
    indent = mesh_match.group(1)
    new_obj = (
        obj_text[: mesh_match.start()] + indent + _mesh_xml(vertices, triangles, indent) + obj_text[mesh_match.end() :]
    )
    return model_text[: match.start()] + new_obj + model_text[match.end() :]


def _update_source_offsets(config_text: str, center: Vec) -> str:
    for axis, value in zip("xyz", center):
        config_text = re.sub(
            rf'(key="source_offset_{axis}"\s+value=")[^"]*(")', rf"\g<1>{format_number(value)}\g<2>", config_text
        )
    return config_text


def _check_same_shape(objects: list[_MeshObject]) -> Vec:
    """The bounding box size shared by `objects`. ThreeMFError if there are none, or they differ."""
    if not objects:
        raise ThreeMFError("no mesh objects")
    sizes = [o.mesh.size() for o in objects]
    if any(max(abs(a - b) for a, b in zip(s, sizes[0])) > SAME_SIZE_TOLERANCE for s in sizes[1:]):
        raise ThreeMFError(
            f"has {len(objects)} objects of different shapes; "
            "can't tell which one to replace. Re-import the STL in the slicer instead."
        )
    return sizes[0]


def _xy_equivalent(a: Affine, b: Affine) -> bool:
    """Whether `a` and `b` place an object the same way, up to a shift in the XY plane: the same
    rotation and scale, and the same height."""
    return (
        all(abs(x - y) <= PLACEMENT_TOLERANCE for x, y in zip(a.m[:9], b.m[:9]))
        and abs(a.m[11] - b.m[11]) <= PLACEMENT_TOLERANCE
    )


def _check_placements_agree(objects: list[_MeshObject]) -> None:
    """ThreeMFError when the placements of one object differ by more than an XY shift: one fitted
    mesh can't serve copies at different heights, rotations or scales."""
    worlds: dict[_ChildKey, list[Affine]] = {}
    for obj in objects:
        worlds.setdefault(_ChildKey(obj.file, obj.id), []).append(obj.world)
    for key, placements in worlds.items():
        if any(not _xy_equivalent(placements[0], w) for w in placements[1:]):
            raise ThreeMFError(
                f"object {key.id} in {key.file} is placed {len(placements)} ways that differ by more "
                "than an XY shift (rotation, scale or height); can't fit one mesh to them all. "
                "Re-import the STL in the slicer instead."
            )


def _swapped_entries(package: Package, objects: list[_MeshObject], new: Mesh) -> dict[str, str]:
    """The new texts of the model files of `objects` with their mesh replaced by `new` (fitted),
    and of model_settings.config (if any) with source_offset_* set to the centre of `new`.
    `objects` holds one entry per placement; their placements were checked to agree, so an object
    is spliced once whatever its copies."""
    texts: dict[str, str] = {}
    spliced: set[_ChildKey] = set()
    for obj in objects:
        key = _ChildKey(obj.file, obj.id)
        if key in spliced:  # another placement of an already-spliced object: it shares the fitted mesh
            continue
        spliced.add(key)
        text = texts.get(obj.file)
        if text is None:  # the file's first object: the model text the 3MF stores now
            text = package.strict_text(obj.file)
            if text is None:  # _find_mesh_objects already refused a 3MF without this model file
                raise ThreeMFError(f"the 3MF has no {obj.file} entry")
        texts[obj.file] = _replace_object_mesh(text, obj.id, fit_mesh(obj.mesh, new, obj.world), new.triangles)
    model_settings = package.strict_text(MODEL_SETTINGS)
    if model_settings is not None:
        texts[MODEL_SETTINGS] = _update_source_offsets(model_settings, new.center())
    return texts


def swap_mesh(project: StrPath, new: Mesh, *, scrub: bool = True) -> SwapReport:
    """Replaces the mesh of every object of the slicer project at `project` with `new`, and writes
    the file in place: the settings, plate placement and thumbnails are kept, and the
    `source_offset_*` records of model_settings.config are set to the new mesh's centre. Copies
    of one object (several build items or components for it) share the fitted mesh, and count one
    each in the report. Raises ThreeMFError when the project has no mesh objects, its objects
    don't share one bounding-box size (within SAME_SIZE_TOLERANCE), or the placements of one
    object differ by more than an XY shift (a copy at another height, or rotated or scaled: one
    fitted mesh can't serve them) — re-import the STL in the slicer instead. Unless `scrub` is
    False, its `source_file` paths are cut to bare file names, like `scrub_paths`."""
    package = read_package(project)
    try:
        objects = _find_mesh_objects(package.contents)
        old_size = _check_same_shape(objects)
        _check_placements_agree(objects)
        texts = _swapped_entries(package, objects, new)
    except ThreeMFError as e:
        raise ThreeMFError(f"{project}: {e}") from e
    if scrub:
        texts, _ = _scrubbed_entries(package, texts)
    write_package(project, package, texts)
    return SwapReport(len(objects), old_size, new.size(), py_.some(objects, lambda o: o.painted))


# ---------------------------------------------------------------- private paths


def _scrub_source_files(config_text: str) -> tuple[str, int]:
    """Cuts every `source_file` value down to its file name. Returns the text and how many changed."""
    changed = 0

    def bare(match: re.Match[str]) -> str:
        nonlocal changed
        name = match.group(2).replace("\\", "/").rsplit("/", 1)[-1]
        changed += name != match.group(2)
        return match.group(1) + name + match.group(3)

    return SOURCE_FILE_RE.sub(bare, config_text), changed


def _scrubbed_entries(package: Package, texts: Mapping[str, str]) -> tuple[dict[str, str], int]:
    """`texts` (new entry texts of `package`) plus model_settings.config with its `source_file`
    paths cut to file names, if any was; and how many were."""
    model_settings = texts.get(MODEL_SETTINGS, package.strict_text(MODEL_SETTINGS))
    if model_settings is None:
        return dict(texts), 0
    scrubbed, changed = _scrub_source_files(model_settings)
    return ({**texts, MODEL_SETTINGS: scrubbed} if changed else dict(texts)), changed


def private_paths(path: StrPath) -> list[str]:
    """The absolute local paths found in the text entries of a 3MF, as "entry: path".
    Entries that are not UTF-8 text (thumbnails, pictures, ...) are skipped."""
    found: list[str] = []
    for name, data in read_package(path).contents.items():
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        found += [f"{name}: {match}" for match in sorted(set(ABSOLUTE_PATH_RE.findall(text)))]
    return found


def scrub_paths(path: StrPath) -> int:
    """Replaces the `source_file` paths of a slicer project by bare file names (whatever they
    point to), keeping every other byte. Returns how many were replaced (0: the file is left
    untouched)."""
    package = read_package(path)
    texts, changed = _scrubbed_entries(package, {})
    if changed:
        write_package(path, package, texts)
    return changed


def put_3mf(new_3mf: StrPath, dst: StrPath) -> SwapReport | None:
    """Writes the 3MF `new_3mf` to `dst`. When `dst` is an existing slicer project, only its mesh
    is swapped in place (swap_mesh, settings kept) and its SwapReport is returned; otherwise `dst`
    is replaced by a fresh copy of `new_3mf` and None is returned. A `dst` that exists but isn't a
    zip is a ThreeMFError, and is left untouched."""
    if as_path(dst).exists() and _has_slicer_config(read_package(dst)):
        return swap_mesh(dst, read_mesh(new_3mf))
    as_path(new_3mf).copy(as_path(dst), override=True)
    return None
