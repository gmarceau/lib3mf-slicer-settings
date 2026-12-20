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

import re
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from ._layout import XY, Layout, _bed, _placements_for_added, _world_box
from ._xmledit import (
    PROD_NS,
    RELS_NS,
    _apply_edits,
    _copy,
    _indent,
    _InsertAfter,
    _parse_spans,
    _prefix,
    _q,
    _Remove,
    _render_edits,
    _Replace,
    _SetAttribute,
    _Span,
    _whole,
    _xml,
    _XmlEdit,
)
from ._zip import DEFAULT_ROOT_MODEL, MODEL_SETTINGS, Package, read_package, write_package
from .common import StrPath, ThreeMFError, as_path, format_number
from .mesh import PAINT_COLOR_ATTR, PAINT_SEAM_ATTR, Affine, Mesh, Vec, _add, _sub, paint_color_code
from .project import (
    MODEL_RELS,
    _group_units,
    _metadata,
    _names_in,
    _one_mesh_object,
    _parse_project,
    _Project,
    _shown_name,
    _slicer_package,
    _SwapUnit,
    read_mesh,
    read_meshes,
    read_project_objects,
)
from .scrub import _scrubbed_entries

PLACEMENT_TOLERANCE = 1e-9  # how close two placements of one object must be to count as the same, beyond an XY shift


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
