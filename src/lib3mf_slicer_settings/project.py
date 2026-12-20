"""Reading the mesh objects of a 3MF: plain meshes (e.g. written by OpenSCAD), or slicer
projects saved by Creality Print / Orca / Bambu Studio, which add print settings
(Metadata/project_settings.config), plate thumbnails, and their own object layout.

A project can hold several mesh objects (a kit of parts, a part cut in two). `read_mesh` reads
one mesh object, placed any number of times; `read_meshes` reads several, in build order (the
order the slicer's object list shows).
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from ._xmledit import PROD_NS, RELS_NS, _entry, _parse_spans, _q, _Span, _xml
from ._zip import DEFAULT_ROOT_MODEL, MODEL_SETTINGS, PROJECT_SETTINGS, Package, read_package
from .common import StrPath, ThreeMFError, as_path
from .mesh import (
    _FILAMENT_OF_CODE,
    PAINT_COLOR_ATTR,
    PAINT_SEAM_ATTR,
    SEAM_BLOCK,
    SEAM_ENFORCE,
    Affine,
    Mesh,
    Tri,
    Vec,
    paint_color_code,
    read_stl,
)

MODEL_RELS = "3D/_rels/3dmodel.model.rels"
"""The rels of the root model: one Relationship per model file its components reference."""


_Parsed = tuple[ET.Element, dict[ET.Element, _Span]]
"""An XML file as an element tree, plus the spans of some of its elements (`_parse_spans`)."""

_MODEL_TAGS = (_q("mesh"), _q("object"), _q("item"), _q("component"))
"""The elements of a model file whose spans reading and swapping need."""


def _parse_model(data: bytes, name: str) -> _Parsed:
    """The model file `data` (entry `name`) with the spans of its <mesh>, <object>, <item> and
    <component>s."""
    return _parse_spans(data, name, _MODEL_TAGS)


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


def _component_key(component: ET.Element) -> _ChildKey:
    """The object a root-model <component> references: its p:path (the root model when it has
    none) and its objectid."""
    return _ChildKey(
        component.get(_q("path", PROD_NS), "/" + DEFAULT_ROOT_MODEL).lstrip("/"), component.get("objectid", "")
    )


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


@dataclass(frozen=True)
class _RootGraph:
    """How the root model places objects, worked out once: its objects by id (file order), its
    build <item>s, each object's items, each parent's <component>s and each child's parents."""

    objects: dict[str, ET.Element]
    items: list[ET.Element]
    items_of: dict[str, list[int]]
    """Each object id: the indices in `items` of the build items that place it."""
    components: dict[str, list[tuple[ET.Element, _ChildKey]]]
    """Each parent id: its <component>s, with the object each references."""
    parents: dict[_ChildKey, list[_Parent]]
    """Each referenced object: one entry per <component> that places it."""


def _root_graph(root: ET.Element) -> _RootGraph:
    """The `_RootGraph` of the root model `root`. ThreeMFError when a component references a
    parent of the root model: components go only one level."""
    objects = {o.get("id", ""): o for o in root.iter(_q("object"))}
    items = list(root.iter(_q("item")))
    items_of: dict[str, list[int]] = {}
    for index, item in enumerate(items):
        items_of.setdefault(item.get("objectid", ""), []).append(index)
    parent_ids = {oid for oid, o in objects.items() if o.find(_q("components")) is not None}
    components: dict[str, list[tuple[ET.Element, _ChildKey]]] = {}
    parents: dict[_ChildKey, list[_Parent]] = {}
    for oid, obj in objects.items():
        for index, comp in enumerate(obj.iter(_q("component"))):
            key = _component_key(comp)
            if key.file == DEFAULT_ROOT_MODEL and key.id in parent_ids:
                raise ThreeMFError(f"object {key.id} has <components>: components go only one level")
            components.setdefault(oid, []).append((comp, key))
            parents.setdefault(key, []).append(_Parent(oid, Affine.parse(comp.get("transform")), index))
    return _RootGraph(objects, items, items_of, components, parents)


def _parse_models(contents: Mapping[str, bytes]) -> tuple[dict[str, _Parsed], _RootGraph]:
    """The root model and every model file its components reference, each parsed once
    (`_parse_model`), by entry name, and the root model's graph. The root model part is always
    3D/3dmodel.model (the 3MF core spec mandates it), so _rels/.rels is never consulted.
    ThreeMFError when an entry is missing or not XML, or a referenced model file has <components>."""
    root = _parse_model(_entry(contents, DEFAULT_ROOT_MODEL, "the root model"), DEFAULT_ROOT_MODEL)
    graph = _root_graph(root[0])
    models = {DEFAULT_ROOT_MODEL: root}
    for name in sorted({key.file for key in graph.parents} - {DEFAULT_ROOT_MODEL}):
        models[name] = _parse_model(_entry(contents, name, "a component of the root model"), name)
        if next(models[name][0].iter(_q("components")), None) is not None:
            raise ThreeMFError(f"{name} has <components>: components go only one level")
    return models, graph


def _find_mesh_objects(
    models: Mapping[str, _Parsed], graph: _RootGraph, names: Mapping[tuple[str, str | None], str]
) -> list[MeshObject]:
    """The mesh objects of the parsed model files `models` (`_parse_models`), in build order: one
    per placement (a build item, or a component of a placed parent), each with the span of its
    <mesh> element in its file's bytes, its parent and its name (from `names`, model_settings.config's,
    else its `name` attribute). Build order is the order of the root model's <item>s, then of the
    <component>s inside each parent: the order the slicer's object list shows. A build item or
    component naming an object its model file doesn't have, or one that is neither a mesh object
    nor a parent, is a ThreeMFError."""
    wanted: dict[str, set[str]] = {DEFAULT_ROOT_MODEL: set(graph.items_of)}
    for child in graph.parents:  # the object ids each model file must provide
        wanted.setdefault(child.file, set()).add(child.id)
    placed: list[tuple[tuple[int, int], MeshObject]] = []
    for name in sorted(models):
        model, spans = models[name]
        for parsed in _mesh_objects(model, name, spans, wanted.get(name, set())):
            for placement in _placements(parsed, name, graph):
                shown = _shown_name(names, placement.parent, parsed.id)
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


def _placements(parsed: _ParsedObject, file: str, graph: _RootGraph) -> list[_Placement]:
    """Every placement of the mesh object `parsed` of model file `file` on the plate: one per
    build item of the object itself (root model only), and one per build item of each parent that
    references it with a component. ThreeMFError when nothing places it."""

    def worlds(oid: str) -> list[tuple[int, Affine]]:
        return [(i, Affine.parse(graph.items[i].get("transform"))) for i in graph.items_of.get(oid, [])]

    placements = [_Placement((i, -1), world, None) for i, world in worlds(parsed.id)] if file == DEFAULT_ROOT_MODEL else []
    for parent in graph.parents.get(_ChildKey(file, parsed.id), []):
        parent_items = worlds(parent.id)
        if not parent_items:
            raise ThreeMFError(f"object {parent.id} in {DEFAULT_ROOT_MODEL} is not placed")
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
        models, graph = _parse_models(package.contents)
        return _find_mesh_objects(models, graph, _settings_names(package.contents))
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


@dataclass(frozen=True)
class _Project:
    """A package parsed once for a swap: each model file, the root model's graph,
    model_settings.config and the root model's rels, each with the spans of the elements the
    edits touch, and its mesh objects. Every step of swap_meshes reads this instead of parsing
    the files again."""

    package: Package
    models: dict[str, _Parsed]
    """The root model and each model file its components reference (`_parse_models`)."""
    graph: _RootGraph
    settings: _Parsed | None
    """model_settings.config, with the spans `_settings_spans` gives; None when there is none."""
    rels: _Parsed | None
    """3D/_rels/3dmodel.model.rels, with the spans of its <Relationship>s; None when there is none."""
    objects: list[MeshObject]
    """Its mesh objects, in build order (`_find_mesh_objects`)."""

    @property
    def root(self) -> _Parsed:
        """The root model."""
        return self.models[DEFAULT_ROOT_MODEL]


def _parse_project(package: Package) -> _Project:
    """`package` parsed for a swap (`_Project`). ThreeMFError when the root model is missing or
    not XML, model_settings.config is not UTF-8 or not XML (the swap must rewrite it), or the
    mesh objects can't be read (`_find_mesh_objects`)."""
    models, graph = _parse_models(package.contents)
    settings = _settings_spans(package)
    names = _names_in(settings[0]) if settings is not None else {}
    rels = package.contents.get(MODEL_RELS)
    rels_parse = _parse_spans(rels, MODEL_RELS, (_q("Relationship", RELS_NS),)) if rels is not None else None
    return _Project(package, models, graph, settings, rels_parse, _find_mesh_objects(models, graph, names))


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


def _settings_spans(package: Package) -> tuple[ET.Element, dict[ET.Element, _Span]] | None:
    """model_settings.config parsed with the spans of its <object>, <part>, <metadata>,
    <model_instance> and <assemble_item> elements (`_parse_spans`); None when the package has
    none. ThreeMFError when it is not UTF-8 or not XML."""
    if package.strict_text(MODEL_SETTINGS) is None:
        return None
    return _parse_spans(
        package.contents[MODEL_SETTINGS], MODEL_SETTINGS, ("object", "part", "metadata", "model_instance", "assemble_item")
    )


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
