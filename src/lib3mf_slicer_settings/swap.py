"""Swapping new meshes into a 3MF without losing its settings.

A slicer project is edited in place, not rebuilt: `swap_mesh` replaces only the meshes of its
object(s) — plus the `source_offset_*` records of model_settings.config, set to the new mesh's
centre — leaving the print settings, the placement on the plate and the thumbnails byte for byte.
3MF libraries (lib3mf, trimesh) drop the slicer metadata, so this edits the zip's entries in place:
the model XML by splicing where its own parse found each mesh, the settings files by rewriting their records.

Creality/Orca/Bambu store each object's mesh centred on its bounding box, with the placement on
the plate in separate transforms. The new mesh is centred the same way, and moved so that its
lowest point stays at the same height (on the bed).

`swap_mesh` handles one mesh object, placed any number of times; `swap_meshes` handles several,
in build order (the order the slicer's object list shows). `swap_meshes` pairs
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
"""

from __future__ import annotations

import uuid
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from ._layout import XY, Layout, _bed, _Box, _placements_for_added, _world_box
from ._xmledit import (
    PROD_NS,
    RELS_NS,
    _apply_edits,
    _InsertAfter,
    _parse_spans,
    _q,
    _Remove,
    _render_edits,
    _Replace,
    _SetAttribute,
    _Span,
    _whole,
    _XmlEdit,
)
from ._zip import Package, read_package, write_package
from .common import DEFAULT_ROOT_MODEL, MODEL_RELS, MODEL_SETTINGS, StrPath, ThreeMFError, as_path, format_number
from .mesh import PAINT_COLOR_ATTR, PAINT_SEAM_ATTR, Affine, Mesh, Vec, _add, _state_code, _sub, paint_color_code
from .project import (
    _group_units,
    _metadata,
    _one_mesh_object,
    _parse_project,
    _Project,
    _slicer_package,
    _SwapUnit,
    read_mesh,
    read_meshes,
    read_project_objects,
)
from .scrub import _scrubbed_entries

PLACEMENT_TOLERANCE = 1e-6
"""How close two placements of one object must be, beyond an XY shift, to count as the same:
looser than the 9 significant digits transforms are written with."""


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
    """The object's name after the swap: the name given to swap_meshes, else the one the project
    had (see `_SwapUnit.name`); None when it has none."""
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
    return color + (f' {PAINT_SEAM_ATTR}="{_state_code(seam)}"' if seam else "")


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


def _xy_equivalent(a: Affine, b: Affine) -> bool:
    """Whether `a` and `b` place an object the same way, up to a shift in the XY plane: the same
    rotation and scale, and the same height."""
    return (
        all(abs(x - y) <= PLACEMENT_TOLERANCE for x, y in zip(a.m[:9], b.m[:9]))
        and abs(a.m[11] - b.m[11]) <= PLACEMENT_TOLERANCE
    )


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
        edits, report, _ = _swap_edits(parsed, unit, new, None)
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
class _Match:
    """How swap_meshes pairs the project's units with the new meshes, by index into each."""

    pairs: tuple[tuple[int, int], ...]
    """(unit, new mesh) pairs: that unit's mesh is replaced by that new mesh."""
    added: tuple[int, ...]
    """The new meshes no unit takes: each becomes an added object."""
    removed: tuple[int, ...]
    """The units no new mesh takes: each is removed with its copies."""


# ---------------------------------------------------------------- several objects: the slices
#
# swap_meshes in steps, each a pure function from what the parse found to edits (`_XmlEdit`) and
# entries to add or remove: match the units with the new meshes; for each matched pair, the
# swap of its <mesh> and its records (source_offset_*, names); for each removed unit, the removal
# of its elements and files; for each added mesh, a clone of the last template unit, placed by
# `_placements_for_added`.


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


def _name_edits(project: _Project, unit: _SwapUnit, name: str) -> dict[str, list[_XmlEdit]]:
    """The edits that name `unit` `name`, by entry. In model_settings.config: the `name`
    <metadata> of its part records, and of each <object> record of a parent that holds no other
    part (or of its own, placed by a build item); a record without a `name` <metadata> gets none.
    With no model_settings.config: the `name` attribute of the mesh's <object>."""
    if project.settings is not None:
        settings, spans = project.settings.tree, project.settings.spans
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
        return {MODEL_SETTINGS: named} if named else {}
    model, model_spans = project.models[unit.file].tree, project.models[unit.file].spans
    obj = next(o for o in model.iter(_q("object")) if o.get("id") == unit.id)
    return {unit.file: [_SetAttribute(model_spans[obj], "name", name)]}


def _swap_edits(
    project: _Project, unit: _SwapUnit, new: Mesh, name: str | None
) -> tuple[_PackageEdits, SwapReport, Mesh]:
    """The edits that swap `new` into `unit` — its <mesh> replaced by `new` fitted to its first
    placement (`fit_mesh`), its source_offset_* records set to `new`'s centre, and its name set
    to `name` when given — the unit's report, and the fitted mesh. ThreeMFError when its copies are placed in ways
    that differ by more than an XY shift (`_xy_equivalent`)."""
    first = unit.placements[0]
    if any(not _xy_equivalent(first.world, o.world) for o in unit.placements[1:]):
        raise ThreeMFError(
            f"object {unit.id} in {unit.file} is placed {len(unit.placements)} ways that differ by more "
            "than an XY shift (rotation, scale or height); can't fit one mesh to them all. "
            "Re-import the STL in the slicer instead."
        )
    fitted = fit_mesh(unit.mesh, new, first.world)
    indent = first.mesh_span.indent(project.package.contents[unit.file])
    edits: dict[str, list[_XmlEdit]] = {unit.file: [_Replace(first.mesh_span, _mesh_xml(fitted, indent))]}
    if project.settings is not None:
        settings, spans = project.settings.tree, project.settings.spans
        if records := _source_offset_edits(settings, spans, unit, new.center()):
            edits[MODEL_SETTINGS] = records
    if name is not None:
        for entry, entry_edits in _name_edits(project, unit, name).items():
            edits.setdefault(entry, []).extend(entry_edits)
    report = SwapReport(len(unit.placements), unit.mesh.size(), new.size(), first.painted, name if name is not None else unit.name)
    return _PackageEdits(edits, {}, []), report, fitted


def _remove_edits(project: _Project, removed: Sequence[_SwapUnit], keep: Sequence[_SwapUnit]) -> _PackageEdits:
    """The edits that remove the units `removed`, each with all its copies, while the units
    `keep` stay. In the root model: the <component>s that place them, and every parent all of
    whose components go, with its build <item>s. Their mesh <object>s in their model files, a
    whole file (and its rel in 3D/_rels/3dmodel.model.rels) when no unit of `keep` lives there. In
    model_settings.config: the <object> block, plate <model_instance>s and <assemble_item>s of
    each root <object> that goes, and the <part> record of a removed unit whose parent stays."""
    root_spans = project.root.spans
    graph = project.graph
    gone = {(u.file, u.id) for u in removed}
    kept_files = {u.file for u in keep}
    edits: dict[str, list[_XmlEdit]] = {}

    def drop(entry: str, span: _Span) -> None:
        edits.setdefault(entry, []).append(_Remove(span))

    whole: dict[str, None] = {}  # the root <object>s that go whole, in order
    parts: set[tuple[str, str]] = set()  # (parent, part id): the part records of kept parents to remove
    for unit in removed:
        for parent in unit.parents:
            components = graph.components[parent]
            if all(key in gone for _, key in components):
                whole[parent] = None
                continue
            for component, key in components:
                if key == (unit.file, unit.id):
                    drop(DEFAULT_ROOT_MODEL, root_spans[component])
            parts.add((parent, unit.id))
    for oid in whole:
        drop(DEFAULT_ROOT_MODEL, root_spans[graph.objects[oid]])
        for index in graph.items_of.get(oid, []):
            drop(DEFAULT_ROOT_MODEL, root_spans[graph.items[index]])

    files: dict[str, None] = {}  # the model files that go whole, in order
    for file in dict.fromkeys(u.file for u in removed):
        if file not in kept_files:
            files[file] = None
            continue
        model, spans = project.models[file].tree, project.models[file].spans
        for obj in model.iter(_q("object")):
            if (file, obj.get("id", "")) in gone:
                drop(file, spans[obj])
    if files:
        assert project.rels is not None  # the slicer layout has one
        rel_root, rel_spans = project.rels.tree, project.rels.spans
        for rel in rel_root.iter(_q("Relationship", RELS_NS)):
            if rel.get("Target", "").lstrip("/") in files:
                drop(MODEL_RELS, rel_spans[rel])

    if project.settings is not None:
        settings, spans = project.settings.tree, project.settings.spans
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
    """The new model file's zip entry name, 3D/Objects/object_K.model."""
    child: str
    """The mesh object's id, in the new file."""
    parent: str
    """The root-model parent object's id (the object the slicer lists)."""
    identify: str
    """The plate <model_instance>'s identify_id: one more than the largest one used."""


def _fresh_ids(project: _Project, count: int) -> list[_Ids]:
    """`count` sets of ids for added objects, none used in the project's package nor by each
    other. Object ids are taken above every <object> id of the model files and every <object>
    and <part> id of model_settings.config (Creality Print keeps them unique across files): two
    each, the mesh object's and its parent's."""
    contents = project.package.contents
    records = [o for model in project.models.values() for o in model.tree.iter(_q("object"))]
    identify = [0]
    if project.settings is not None:
        config = project.settings.tree
        records += [*config.iter("object"), *config.iter("part")]
        for instance in config.iter("model_instance"):
            if (value := _metadata(instance, "identify_id") or "").isdigit():
                identify.append(int(value))
    used = [0, *(int(oid) for r in records if (oid := r.get("id", "")).isdigit())]
    next_id, next_identify = max(used) + 1, max(identify) + 1
    files = set(contents)
    ids: list[_Ids] = []
    for k in range(count):
        child, parent = next_id, next_id + 1
        next_id += 2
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


def _uuid_edit(elem: ET.Element, at: _Span, prefix: str | None) -> list[_XmlEdit]:
    """A fresh p:UUID for the copy of `elem` at `at`, when `elem` has one."""
    if prefix is None or elem.get(_q("UUID", PROD_NS)) is None:
        return []
    return [_SetAttribute(at, f"{prefix}:UUID", str(uuid.uuid4()))]


def _within(inner: _Span, outer: _Span) -> _Span:
    """The span `inner`, found in a file, in the copy of the element at `outer` that holds it."""
    return _Span(*(at - outer.tag_start for at in inner))


def _metadata_edits(element: bytes, values: Mapping[str, str], what: str) -> list[_XmlEdit]:
    """The edits that set the `value` of the <metadata> directly inside the copied record
    `element` whose key is in `values`."""
    tree, spans, _ = _parse_spans(element, what, ("metadata",))
    return [
        _SetAttribute(spans[m], "value", values[key]) for m in tree.findall("metadata") if (key := m.get("key", "")) in values
    ]


IDENTITY_MATRIX = "1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"
"""model_settings.config's `matrix` of a part its component does not move."""


def _transform_text(t: Affine) -> str:
    return " ".join(format_number(x) for x in t.m)


class _Template(NamedTuple):
    """What every added object copies from the template (the project's last unit; its last
    copy), worked out once: its placement, the elements to clone and where the copies go."""

    unit: _SwapUnit
    parent_id: str
    """The root-model parent object that places the template's last copy."""
    lowest: float
    """The template's lowest world Z: each added object stands there."""
    linear: Affine
    """The rotation (no shift) of the template's last copy."""
    root_prefix: str
    """The root model's prefix for the production namespace."""
    mesh_object: ET.Element
    """The template's mesh <object>, in its own model file."""
    settings_block: ET.Element | None
    """The parent's <object> block of model_settings.config."""
    instance: ET.Element | None
    """The parent's plate <model_instance>."""
    instance_after: ET.Element | None
    """The last <model_instance> of that plate: added ones go after it."""
    assemble_item: ET.Element | None
    """The parent's <assemble_item>."""


def _template(project: _Project, unit: _SwapUnit) -> _Template:
    """The `_Template` of `unit`. ThreeMFError when the root model declares no production prefix
    (a new component needs p:path)."""
    last = unit.placements[-1]
    parent_id = last.parent
    assert parent_id is not None  # the caller refuses a template placed directly
    root_prefix = project.root.prefixes.get(PROD_NS)
    if root_prefix is None:
        raise ThreeMFError(f"{DEFAULT_ROOT_MODEL} declares no prefix for {PROD_NS}, needed for p:path")
    mesh_object = next(o for o in project.models[unit.file].tree.iter(_q("object")) if o.get("id") == unit.id)
    settings_block = instance = instance_after = assemble_item = None
    if project.settings is not None:
        config = project.settings.tree
        settings_block = next((o for o in config.findall("object") if o.get("id") == parent_id), None)
        for plate in config.iter("plate"):
            instances = plate.findall("model_instance")
            for candidate in instances:
                if _metadata(candidate, "object_id") == parent_id:
                    instance, instance_after = candidate, instances[-1]
        assemble_item = next((a for a in config.iter("assemble_item") if a.get("object_id") == parent_id), None)
    return _Template(
        unit,
        parent_id,
        min(last.world.apply(v)[2] for v in unit.mesh.vertices),
        Affine((*last.world.m[:9], 0.0, 0.0, 0.0)),
        root_prefix,
        mesh_object,
        settings_block,
        instance,
        instance_after,
        assemble_item,
    )


def _centred(t: _Template, mesh: Mesh) -> tuple[Mesh, _Box]:
    """`mesh` centred on its object's origin, and its box once turned like the template (no
    shift). The layout takes an added object's size from that box, `_placed` its transform."""
    center = mesh.center()
    local = Mesh([_sub(v, center) for v in mesh.vertices], mesh.triangles, mesh.colors, mesh.seams)
    return local, _world_box(local.vertices, t.linear)


def _placed(t: _Template, a: _Added) -> tuple[Mesh, Affine]:
    """`a`'s mesh centred on its object's origin (`_centred`), and the build item transform that
    turns it like the template, centres it at `a.xy` and stands it at the template's lowest Z."""
    local, (lo, hi) = _centred(t, a.mesh)
    shift = (a.xy[0] - (lo[0] + hi[0]) / 2, a.xy[1] - (lo[1] + hi[1]) / 2, t.lowest - lo[2])
    return local, Affine((*t.linear.m[:9], *shift))


def _model_file_text(project: _Project, t: _Template, a: _Added, mesh: Mesh, name: str | None) -> str:
    """The new model file: the template file's header and footer around a copy of the template's
    mesh <object>, its id `a.ids.child`, holding `mesh`, with a fresh p:UUID and `name` when given."""
    file = t.unit.file
    raw = project.package.contents[file]
    parsed = project.models[file]
    spans = parsed.spans
    objects = list(parsed.tree.iter(_q("object")))
    obj_span = spans[t.mesh_object]
    mesh_span = spans[next(e for e in t.mesh_object if e.tag == _q("mesh"))]
    element = obj_span.element(raw)
    edits: list[_XmlEdit] = [
        _SetAttribute(_whole(element), "id", a.ids.child),
        _Replace(_within(mesh_span, obj_span), _mesh_xml(mesh, mesh_span.indent(raw))),
        *_uuid_edit(t.mesh_object, _whole(element), parsed.prefixes.get(PROD_NS)),
    ]
    if name is not None:
        edits.append(_SetAttribute(_whole(element), "name", name))
    head = raw[: spans[objects[0]].indent_start].decode("utf-8") + obj_span.indent(raw)
    return head + _apply_edits(element, edits, file) + raw[spans[objects[-1]].end :].decode("utf-8")


def _parent_object_text(project: _Project, t: _Template, a: _Added) -> str:
    """A copy of the template's root-model parent <object>, its id `a.ids.parent`, keeping only
    the <component> that places the template's mesh, now placing the new model file's object
    with no transform; fresh p:UUIDs where the template has them."""
    raw = project.package.contents[DEFAULT_ROOT_MODEL]
    spans = project.root.spans
    parent = project.graph.objects[t.parent_id]
    span = spans[parent]
    element = span.element(raw)
    edits: list[_XmlEdit] = [
        _SetAttribute(_whole(element), "id", a.ids.parent),
        *_uuid_edit(parent, _whole(element), t.root_prefix),
    ]
    template_key = (t.unit.file, t.unit.id)
    for component, key in project.graph.components[t.parent_id]:
        at = _within(spans[component], span)
        if key != template_key:
            edits.append(_Remove(at))
            continue
        edits += [
            _SetAttribute(at, f"{t.root_prefix}:path", "/" + a.ids.file),
            _SetAttribute(at, "objectid", a.ids.child),
            _SetAttribute(at, "transform", _transform_text(Affine())),
            *_uuid_edit(component, at, t.root_prefix),
        ]
    return _apply_edits(element, edits, DEFAULT_ROOT_MODEL)


def _item_text(project: _Project, t: _Template, a: _Added, transform: Affine) -> str:
    """A copy of the build <item> that places the template's parent, placing `a`'s parent by
    `transform`, with a fresh p:UUID where the template has one."""
    raw = project.package.contents[DEFAULT_ROOT_MODEL]
    item = project.graph.items[project.graph.items_of[t.parent_id][-1]]
    element = project.root.spans[item].element(raw)
    edits: list[_XmlEdit] = [
        _SetAttribute(_whole(element), "objectid", a.ids.parent),
        _SetAttribute(_whole(element), "transform", _transform_text(transform)),
        *_uuid_edit(item, _whole(element), t.root_prefix),
    ]
    return _apply_edits(element, edits, DEFAULT_ROOT_MODEL)


def _settings_edits(project: _Project, t: _Template, a: _Added, transform: Affine) -> list[_XmlEdit]:
    """The model_settings.config edits that add `a`: a copy of the template's <object> block
    (`_block_edits`) after the last one, a <model_instance> after the last one of the template's
    plate (instance 0, a fresh identify_id), and an <assemble_item> after the last one, each when
    the template has one."""
    assert project.settings is not None
    raw = project.package.contents[MODEL_SETTINGS]
    config, spans = project.settings.tree, project.settings.spans
    edits: list[_XmlEdit] = []
    if t.settings_block is not None:
        element = spans[t.settings_block].element(raw)
        block = _apply_edits(element, _block_edits(element, t.unit, a, a.ids.parent), MODEL_SETTINGS)
        edits.append(_InsertAfter(spans[config.findall("object")[-1]], block))
    if t.instance is not None and t.instance_after is not None:
        element = spans[t.instance].element(raw)
        values = {"object_id": a.ids.parent, "instance_id": "0", "identify_id": a.ids.identify}
        instance = _apply_edits(element, _metadata_edits(element, values, MODEL_SETTINGS), MODEL_SETTINGS)
        edits.append(_InsertAfter(spans[t.instance_after], instance))
    if t.assemble_item is not None:
        element = spans[t.assemble_item].element(raw)
        assembled_edits: list[_XmlEdit] = [
            _SetAttribute(_whole(element), "object_id", a.ids.parent),
            _SetAttribute(_whole(element), "instance_id", "0"),
            _SetAttribute(_whole(element), "transform", _transform_text(transform)),
        ]
        assembled = _apply_edits(element, assembled_edits, MODEL_SETTINGS)
        edits.append(_InsertAfter(spans[list(config.iter("assemble_item"))[-1]], assembled))
    return edits


def _add_edits(project: _Project, t: _Template, added: Sequence[_Added]) -> tuple[_PackageEdits, list[SwapReport]]:
    """The edits that add each of `added` as an object cloned from the template `t`, and their
    reports (`added` set, no `old_size`): a new model file (`_model_file_text`) and its rel in
    3D/_rels/3dmodel.model.rels; a root parent <object> (`_parent_object_text`) after the last
    one; a build <item> (`_item_text`) after the last one, placed by `_placed`; and, when the project has model_settings.config, its records
    (`_settings_edits`). The template's mesh is in a model file of its own, placed by a parent
    (the caller checks). A name with no settings record to hold it goes in the `name` attribute
    of the mesh <object>."""
    graph, root_spans = project.graph, project.root.spans
    last_object = list(graph.objects.values())[-1]
    edits: dict[str, list[_XmlEdit]] = {}
    add: dict[str, str] = {}
    reports: list[SwapReport] = []
    for a in added:
        mesh, transform = _placed(t, a)
        in_attribute = a.name if t.settings_block is None else None
        add[a.ids.file] = _model_file_text(project, t, a, mesh, in_attribute)
        edits.setdefault(DEFAULT_ROOT_MODEL, []).extend([
            _InsertAfter(root_spans[last_object], _parent_object_text(project, t, a)),
            _InsertAfter(root_spans[graph.items[-1]], _item_text(project, t, a, transform)),
        ])
        if project.settings is not None:
            edits.setdefault(MODEL_SETTINGS, []).extend(_settings_edits(project, t, a, transform))
        shown = a.name if a.name is not None else t.unit.name
        reports.append(SwapReport(1, None, a.mesh.size(), False, shown, True))

    _rel_edits(project, ["/" + a.ids.file for a in added], edits)
    return _PackageEdits(edits, add, []), reports


_MODEL_REL_TYPE = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"


def _rel_edits(project: _Project, targets: Sequence[str], edits: dict[str, list[_XmlEdit]]) -> None:
    """Adds a rel for each of `targets` (new model files) to 3D/_rels/3dmodel.model.rels: a copy
    of its last <Relationship> with a fresh Id, after it."""
    rels = project.package.contents[MODEL_RELS]
    assert project.rels is not None  # the slicer layout has one
    rel_root, rel_spans = project.rels.tree, project.rels.spans
    existing = list(rel_root.iter(_q("Relationship", RELS_NS)))
    used = {r.get("Id", "") for r in existing}
    n = len(existing)
    element = rel_spans[existing[-1]].element(rels)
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


def _block_edits(element: bytes, template: _SwapUnit, a: _Added, root_id: str) -> list[_XmlEdit]:
    """The edits that turn the copy `element` of the template's model_settings.config <object>
    block into the added object's: its id; only the template's part kept, its id the new mesh
    object's, its `matrix` the identity and its
    source_offset_* the new mesh's centre; the object's and the part's name `a.name`, when given."""
    tree, spans, _ = _parse_spans(element, MODEL_SETTINGS, ("object", "part", "metadata"))
    parts = tree.findall("part")
    keep = next((p for p in parts if p.get("id") == template.id), None)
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
    the new meshes are removed, with all their copies and records. Adding or removing needs the
    slicer's layout (each mesh in a model file of its own, placed by a parent); a plain 3MF
    only swaps N meshes for N. Thumbnails are left as they are. Unless `scrub` is False, absolute paths are cut to bare file names, like `scrub_paths`.
    ThreeMFError, the file left untouched, when `new` is empty, `names` or `at` has the wrong
    length, `layout` is unknown, the 3MF has no mesh object, an object's copies differ by more than an XY
    shift, or the counts differ in a 3MF not in the slicer's layout."""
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


def _slicer_layout(unit: _SwapUnit) -> bool:
    """Whether `unit`'s mesh lives in a model file of its own and every copy is placed by a
    parent: the only layout swap_meshes adds or removes objects in."""
    return unit.file != DEFAULT_ROOT_MODEL and all(p.parent is not None for p in unit.placements)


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
        if (match.added or match.removed) and not all(_slicer_layout(u) for u in units):
            raise ThreeMFError(
                f"adding or removing objects needs each mesh in a model file of its own, placed by a parent"
                f" (a slicer project); write the file afresh to get {len(new)} objects"
            )
        gathered = _PackageEdits({}, {}, [])
        reports: list[SwapReport] = []
        placed: list[_Box] = []  # the world boxes of the swapped objects' copies
        for u, m in match.pairs:
            edits, report, fitted = _swap_edits(parsed, units[u], new[m], names[m] if names is not None else None)
            gathered.merge(edits)
            reports.append(report)
            placed += [_world_box(fitted.vertices, p.world) for p in units[u].placements]
        if match.removed:
            kept = [units[u] for u, _ in match.pairs]
            gathered.merge(_remove_edits(parsed, [units[u] for u in match.removed], kept))
        if match.added:
            template = _template(parsed, units[-1])
            sizes = [_centred(template, new[m])[1].size for m in match.added]
            at_added = [at[m] for m in match.added] if at is not None else None
            xys = _placements_for_added(placed, sizes, at_added, layout, _bed(package), gap, seed)
            ids = _fresh_ids(parsed, len(match.added))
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
