"""Small fake 3MF files for tests: plain meshes (like OpenSCAD's) and slicer projects (like
Creality Print / OrcaSlicer saves), plus box meshes and binary STLs. tests/test_real_projects.py
checks their entries and XML shapes against real Creality Print saves (tests/data)."""

from __future__ import annotations

import json
import struct
import zipfile
from collections.abc import Iterable
from html import escape

from ._xmledit import CORE_NS
from .common import StrPath, as_path
from .mesh import Mesh, Tri, Vec
from .settings import Stored

MODEL_HEAD = (
    '<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" '
    'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
    'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">\n <resources>\n'
)
RELS = (
    '<?xml version="1.0" encoding="UTF-8"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Target="/3D/3dmodel.model" Id="rel-1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
    "</Relationships>"
)
_TYPES_HEAD = '<?xml version="1.0" encoding="UTF-8"?>\n<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
_REL_TYPE = ' <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
_MODEL_TYPE = ' <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>\n'
CONTENT_TYPES = (
    _TYPES_HEAD
    + _REL_TYPE
    + _MODEL_TYPE
    + ' <Default Extension="png" ContentType="image/png"/>\n <Default Extension="gcode" ContentType="text/x.gcode"/>\n</Types>'
)
"""The [Content_Types].xml of a slicer project, as Creality Print 7.3 writes it."""
PLAIN_CONTENT_TYPES = _TYPES_HEAD + _REL_TYPE + _MODEL_TYPE + "</Types>"
"""The [Content_Types].xml of a plain 3MF, as OpenSCAD writes it: just the rels and model types."""


def _model_rels(files: Iterable[str]) -> str:
    """A 3D/_rels/3dmodel.model.rels with one rel (rel-1, rel-2, ...) per model file of `files`."""
    lines = "".join(
        f' <Relationship Target="/{f}" Id="rel-{k}" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n'
        for k, f in enumerate(files, start=1)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n{lines}</Relationships>'
    )


MINIMAL_SETTINGS_JSON = '{"layer_height": "0.2", "wall_loops": "5"}'


def creality_settings(filaments: int = 1) -> dict[str, Stored]:
    """A small subset of what Creality Print 7.3 saves in Metadata/project_settings.config, plus
    one made-up key (`unknown_to_the_profiles`) the section table doesn't know, for the
    unclassified case."""
    return {
        "different_settings_to_system": ["skirt_loops;sparse_infill_pattern", *[""] * filaments, ""],
        "enable_support": "0",
        "fan_max_speed": ["90"] * filaments,
        "filament_settings_id": ["Generic PETG @Creality K2 0.4 nozzle"] * filaments,
        "layer_height": "0.28",
        "nozzle_diameter": ["0.4"],
        "outer_wall_speed": ["200"],
        "print_settings_id": "0.28mm Standard @Creality K2 0.4 nozzle",
        "printer_settings_id": "Creality K2 0.4 nozzle",
        "retraction_length": ["0.8"],
        "skirt_loops": "0",
        "sparse_infill_density": "15%",
        "sparse_infill_pattern": "cubic",
        "top_surface_pattern": "monotonicline",
        "unknown_to_the_profiles": "0",
        "wall_loops": "2",
    }


def settings_json(settings: dict[str, Stored]) -> str:
    """`settings` formatted as Creality Print / Orca write project_settings.config: 4-space indent,
    non-ASCII kept, trailing newline. Doesn't call the library's writer, so tests never compare
    the library with itself."""
    return json.dumps(settings, indent=4, ensure_ascii=False) + "\n"


def box(lo: Vec, hi: Vec) -> Mesh:
    """An axis-aligned box mesh (8 vertices, 12 triangles)."""
    (x0, y0, z0), (x1, y1, z1) = lo, hi
    v: list[Vec] = [(x, y, z) for z in (z0, z1) for y in (y0, y1) for x in (x0, x1)]
    t: list[Tri] = [
        (0, 2, 1), (1, 2, 3), (4, 5, 6), (5, 7, 6), (0, 1, 4), (1, 5, 4),
        (2, 6, 3), (3, 6, 7), (0, 4, 2), (2, 4, 6), (1, 3, 5), (3, 7, 5),
    ]
    return Mesh(v, t)


def mesh_xml(mesh: Mesh, object_id: str = "1", paint: bool = False) -> str:
    """The `<object>` XML of `mesh` as the fake projects embed it, with an extra paint attribute
    on its triangles when `paint`. Deliberately NOT the dialect `_mesh_xml` writes (this one is
    compact, with raw floats; that one writes one element per line, its numbers formatted): the
    splice must survive XML the library itself never writes."""
    verts = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in mesh.vertices)
    extra = ' paint_supports="4"' if paint else ""
    tris = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"{extra}/>' for a, b, c in mesh.triangles)
    return (
        f'  <object id="{object_id}" type="model">\n   <mesh>\n    <vertices>{verts}</vertices>\n'
        f"    <triangles>{tris}</triangles>\n   </mesh>\n  </object>\n"
    )


def write_zip(path: StrPath, entries: dict[str, str | bytes]) -> None:
    """Writes a zip with the given entries, in order (str encoded as UTF-8)."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries.items():
            z.writestr(name, data)


def _root_model(resources: str, build: str) -> str:
    """The root-model text of the fake projects: `resources` (its <object> lines) and `build`
    (its <item> elements)."""
    return MODEL_HEAD + resources + f" </resources>\n <build>{build}</build>\n</model>\n"


def _object_model(mesh: Mesh, object_id: str, paint: bool = False) -> str:
    """The model text of a file holding one mesh object, like the fake projects' 3D/Objects/."""
    return MODEL_HEAD + mesh_xml(mesh, object_id, paint) + " </resources>\n <build/>\n</model>\n"


def _model_settings(source_offset: Vec, records: Iterable[tuple[int, int]] = ((101, 1),)) -> str:
    """The Metadata/model_settings.config text of the bare fake projects: an <object> for each
    (root object id, part id) of `records` (by default object 101, part 1), with one part carrying
    the source_offset_* records."""
    ox, oy, oz = source_offset
    objects = "".join(
        f'<object id="{oid}"><part id="{pid}">'
        f'<metadata key="source_offset_x" value="{ox}"/><metadata key="source_offset_y" value="{oy}"/>'
        f'<metadata key="source_offset_z" value="{oz}"/></part></object>'
        for oid, pid in records
    )
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<config>{objects}</config>'


def plain_3mf(path: StrPath, mesh: Mesh) -> None:
    """Like OpenSCAD's output: one mesh object in the root model, no settings."""
    plain_3mf_text(path, MODEL_HEAD + mesh_xml(mesh) + ' </resources>\n <build><item objectid="1"/></build>\n</model>\n')


def plain_3mf_text(path: StrPath, model: str) -> None:
    """A plain 3MF (one root model, no settings) whose root model is `model` verbatim: for the XML
    dialects real writers produce but this library never writes — single-quoted attributes,
    objects in other namespaces, no whitespace — which the splice must survive all the same."""
    write_zip(path, {"[Content_Types].xml": PLAIN_CONTENT_TYPES, "_rels/.rels": RELS, "3D/3dmodel.model": model})


def paint_color_3mf(path: StrPath, mesh: Mesh, codes: list[str | None], attribute: str = "paint_color") -> None:
    """A plain 3MF of `mesh` whose triangles carry the paint attribute `attribute` (`paint_color`,
    or `paint_seam`) with the values `codes` (one per triangle, None for no attribute) verbatim, as
    a slicer saves paint: whole triangles ("1C") or subdivided ones (longer strings)."""
    verts = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in mesh.vertices)
    tris = "".join(
        f'<triangle v1="{a}" v2="{b}" v3="{c}"' + (f' {attribute}="{code}"' if code is not None else "") + "/>"
        for (a, b, c), code in zip(mesh.triangles, codes, strict=True)
    )
    obj = f'  <object id="1" type="model"><mesh><vertices>{verts}</vertices><triangles>{tris}</triangles></mesh></object>\n'
    plain_3mf_text(path, MODEL_HEAD + obj + ' </resources>\n <build><item objectid="1"/></build>\n</model>\n')


def plain_objects_3mf(
    path: StrPath,
    objects: Iterable[tuple[Mesh, str | None]],
    *,
    items: Iterable[str] | None = None,
    extra: str = "",
) -> None:
    """A plain 3MF of several mesh objects in the root model: object K (1-based) of `objects`, a
    (mesh, name), has id K and a `name` attribute when it has a name. `extra` is more <object> XML
    after them (a parent, say); `items` the objectids of the build items, by default one per mesh
    object in order."""
    listed = list(objects)
    resources = "".join(
        mesh_xml(mesh, str(k)).replace(f'id="{k}"', f'id="{k}" name="{escape(name, quote=True)}"', 1)
        if name is not None
        else mesh_xml(mesh, str(k))
        for k, (mesh, name) in enumerate(listed, start=1)
    )
    ids = list(items) if items is not None else [str(k) for k in range(1, len(listed) + 1)]
    build = "".join(f'<item objectid="{i}"/>' for i in ids)
    plain_3mf_text(path, MODEL_HEAD + resources + extra + f" </resources>\n <build>{build}</build>\n</model>\n")


def compact_3mf(path: StrPath, mesh: Mesh) -> None:
    """A plain 3MF in the compactest dialect: everything on one line, single quotes, no
    indentation, an attribute on the <mesh> itself — nothing the library writes, so a splice that
    follows the parse works while one that guesses at the format doesn't."""
    verts = "".join(f"<vertex x='{x}' y='{y}' z='{z}'/>" for x, y, z in mesh.vertices)
    tris = "".join(f"<triangle v1='{a}' v2='{b}' v3='{c}'/>" for a, b, c in mesh.triangles)
    plain_3mf_text(
        path,
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<model xmlns="{CORE_NS}"><resources><object id="1" type="model">'
        f"<mesh textured='1'><vertices>{verts}</vertices><triangles>{tris}</triangles></mesh>"
        "</object></resources><build><item objectid='1'/></build></model>",
    )


def _write_project(
    path: StrPath,
    root: str,
    object_files: dict[str, str],
    model_settings: str,
    project_settings: str | bytes = MINIMAL_SETTINGS_JSON,
) -> None:
    """Writes the zip of a slicer-style project, with the entries a Creality Print 7.3 save has
    and the library reads: [Content_Types].xml, the package rels, the root model `root`, its rels
    (one per file of `object_files`, the model files by name), those files, the two settings
    files and a thumbnail."""
    write_zip(
        path,
        {
            "[Content_Types].xml": CONTENT_TYPES,
            "_rels/.rels": RELS,
            "3D/3dmodel.model": root,
            "3D/_rels/3dmodel.model.rels": _model_rels(object_files),
            **object_files,
            "Metadata/project_settings.config": project_settings,
            "Metadata/model_settings.config": model_settings,
            "Metadata/plate_1.png": b"\x89PNG fake thumbnail",
        },
    )


def _shared_child_project(path: StrPath, mesh: Mesh, root: str, parents: int = 1) -> None:
    """A Creality-style project: `mesh` as object 1 of 3D/Objects/object_1.model, `root` as its
    root model (with root objects 101 to 100+`parents`, each placing object 1), plus the settings
    files and a thumbnail."""
    records = [(100 + k, 1) for k in range(1, parents + 1)]
    _write_project(
        path, root, {"3D/Objects/object_1.model": _object_model(mesh, "1")}, _model_settings((0.0, 0.0, 0.0), records)
    )


def multi_item_project(path: StrPath, mesh: Mesh, item_transforms: Iterable[str]) -> None:
    """A Creality-style project with one mesh object in 3D/Objects/object_1.model and one parent
    for it, placed by one build item per transform in `item_transforms`: the same object copied
    on the plate. No transforms: the parent is left unplaced."""
    items = "".join(f'<item objectid="101" transform="{t}" printable="1"/>' for t in item_transforms)
    root = _root_model(
        '  <object id="101" type="model"><components><component p:path="/3D/Objects/object_1.model" '
        'objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n',
        items,
    )
    _shared_child_project(path, mesh, root)


def shared_child_project(path: StrPath, mesh: Mesh, component_transforms: Iterable[str]) -> None:
    """A Creality-style project whose one root object has one component per transform in
    `component_transforms`, all referencing the same mesh object of 3D/Objects/object_1.model:
    several placements of one shared mesh file."""
    components = "".join(
        f'<component p:path="/3D/Objects/object_1.model" objectid="1" transform="{t}"/>' for t in component_transforms
    )
    root = _root_model(
        f'  <object id="101" type="model"><components>{components}</components></object>\n',
        '<item objectid="101" transform="1 0 0 0 1 0 0 0 1 0 0 0" printable="1"/>',
    )
    _shared_child_project(path, mesh, root)


def copies_project(path: StrPath, mesh: Mesh, transforms: Iterable[str]) -> None:
    """A Creality-style project with one shared mesh file (3D/Objects/object_1.model) and one
    parent object per transform in `transforms`, each placed by its own build item — the shape
    Creality Print writes for copies of one imported object."""
    placed = list(transforms)
    resources, items = "", ""
    for i, transform in enumerate(placed, start=1):
        parent = 100 + i
        resources += (
            f'  <object id="{parent}" type="model"><components><component p:path="/3D/Objects/object_1.model" '
            f'objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n'
        )
        items += f'<item objectid="{parent}" transform="{transform}" printable="1"/>'
    _shared_child_project(path, mesh, _root_model(resources, items), parents=len(placed))


def nested_components_project(path: StrPath, mesh: Mesh) -> None:
    """A project whose component file has <components> of its own: the root object places object 1
    of 3D/Objects/object_1.model, which places object 1 of 3D/Objects/object_2.model — a chain of
    components, which the library rejects."""
    _write_project(
        path,
        _root_model(
            '  <object id="101" type="model"><components><component p:path="/3D/Objects/object_1.model" '
            'objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n',
            '<item objectid="101" transform="1 0 0 0 1 0 0 0 1 0 0 0" printable="1"/>',
        ),
        {
            "3D/Objects/object_1.model": _root_model(
                '  <object id="1" type="model"><components><component p:path="/3D/Objects/object_2.model" '
                'objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n',
                "",
            ),
            "3D/Objects/object_2.model": _object_model(mesh, "1"),
        },
        _model_settings((0.0, 0.0, 0.0)),
    )


def binary_stl(path: StrPath, mesh: Mesh) -> None:
    """Writes `mesh` as a binary STL (zero normal, 80-byte header)."""
    data = bytearray(b"\0" * 80) + struct.pack("<I", len(mesh.triangles))
    for a, b, c in mesh.triangles:
        data += struct.pack("<12fH", 0, 0, 0, *mesh.vertices[a], *mesh.vertices[b], *mesh.vertices[c], 0)
    as_path(path).write(bytes(data), mode="wb")


def _settings_object(object_id: int, part_id: int, name: str, extruder: int, part_lines: Iterable[str]) -> str:
    """One <object> block of a Creality Print model_settings.config: the object's name and
    extruder, and one normal part with its name and `part_lines` (more <metadata>)."""
    lines = "".join(f"      {line}\n" for line in part_lines)
    return (
        f'  <object id="{object_id}">\n'
        f'    <metadata key="name" value="{name}"/>\n'
        f'    <metadata key="extruder" value="{extruder}"/>\n'
        f'    <part id="{part_id}" subtype="normal_part">\n'
        f'      <metadata key="name" value="{name}"/>\n'
        f"{lines}"
        "    </part>\n"
        "  </object>\n"
    )


def _plate_and_assemble(object_ids: Iterable[int], transforms: Iterable[str]) -> str:
    """The <plate> (one <model_instance> per object) and <assemble> blocks of a Creality Print
    model_settings.config, for objects `object_ids` placed at `transforms`."""
    ids, placed = list(object_ids), list(transforms)
    instances = "".join(
        "    <model_instance>\n"
        f'      <metadata key="object_id" value="{oid}"/>\n'
        '      <metadata key="instance_id" value="0"/>\n'
        f'      <metadata key="identify_id" value="{800 + k}"/>\n'
        "    </model_instance>\n"
        for k, oid in enumerate(ids)
    )
    assemble = "".join(
        f'   <assemble_item object_id="{oid}" instance_id="0" transform="{t}" offset="0 0 0" />\n'
        for oid, t in zip(ids, placed)
    )
    return (
        '  <plate>\n    <metadata key="plater_id" value="1"/>\n'
        '    <metadata key="thumbnail_file" value="Metadata/plate_1.png"/>\n'
        f"{instances}  </plate>\n  <assemble>\n{assemble}  </assemble>\n"
    )


def named_project(
    path: StrPath,
    parts: Iterable[tuple[Mesh, str, str]],
    *,
    item_order: Iterable[int] | None = None,
    paint: bool = False,
    settings: str | bytes = MINIMAL_SETTINGS_JSON,
    source_file: str | None = None,
    source_offset: Vec | None = None,
) -> None:
    """A Creality Print-style project of several named objects. Part K (1-based) of `parts`, a
    (mesh, transform, name), is object K of 3D/Objects/object_K.model (the mesh already centred),
    placed by root object 100+K with a component and by a build item with `transform`. Its
    model_settings.config block names it, gives it extruder K, a source_file (`source_file`, else
    "<name>.stl") and source_offset_* (`source_offset`, else K, 2K, 3K), and the plate and
    <assemble> list it. `item_order` (1-based part numbers) orders the build items; by default
    they follow `parts`. With `paint`, every triangle carries a paint attribute. `settings` is the
    content of Metadata/project_settings.config."""
    meshes = list(parts)
    resources, items, object_files, records = "", {}, {}, ""
    for k, (mesh, transform, name) in enumerate(meshes, start=1):
        resources += (
            f'  <object id="{100 + k}" type="model"><components><component p:path="/3D/Objects/object_{k}.model" '
            f'objectid="{k}" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n'
        )
        items[k] = f'<item objectid="{100 + k}" transform="{transform}" printable="1"/>'
        object_files[f"3D/Objects/object_{k}.model"] = _object_model(mesh, str(k), paint)
        ox, oy, oz = source_offset if source_offset is not None else (k, 2 * k, 3 * k)
        records += _settings_object(
            100 + k,
            k,
            name,
            k,
            [
                '<metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>',
                f'<metadata key="source_file" value="{source_file if source_file is not None else name + ".stl"}"/>',
                f'<metadata key="source_offset_x" value="{ox}"/>',
                f'<metadata key="source_offset_y" value="{oy}"/>',
                f'<metadata key="source_offset_z" value="{oz}"/>',
            ],
        )
    order = list(item_order) if item_order is not None else list(items)
    records += _plate_and_assemble([100 + k for k in order], [meshes[k - 1][1] for k in order])
    _write_project(
        path,
        _root_model(resources, "".join(items[k] for k in order)),
        object_files,
        f'<?xml version="1.0" encoding="UTF-8"?>\n<config>\n{records}</config>\n',
        settings,
    )


def creality_project(
    path: StrPath,
    objects: Iterable[tuple[Mesh, str]],
    source_offset: Vec = (0.0, 0.0, 0.0),
    paint: bool = False,
    source_file: str | None = None,
    settings: str | bytes = MINIMAL_SETTINGS_JSON,
) -> None:
    """named_project of the (already centred) meshes of `objects`, each with its `transform`,
    named "part1", "part2", ...: one record per object, every part with the same `source_file`
    (default "<name>.stl") and `source_offset` (default the origin). `paint` and `settings` as in
    named_project."""
    parts = [(mesh, transform, f"part{k}") for k, (mesh, transform) in enumerate(objects, start=1)]
    named_project(path, parts, paint=paint, settings=settings, source_file=source_file, source_offset=source_offset)


TWO_PART_COMPONENTS = ("1 0 0 0 1 0 0 0 1 -20 0 0", "1 0 0 0 1 0 0 0 1 20 0 0")
"""The component transforms of two_part_project's parts, inside their parent."""


def two_part_project(path: StrPath, first: Mesh, second: Mesh, placement: str = "1 0 0 0 1 0 0 0 1 128 128 10") -> None:
    """A Creality Print-style project of one object made of two parts: root object 3, placed by
    a build item at `placement`, holds two components (TWO_PART_COMPONENTS) to objects 1 (`first`)
    and 2 (`second`) of 3D/Objects/object_3.model. Its model_settings.config <object id="3"> (named
    "pair", extruder 1) has a <part> record for each, with its own name ("left", "right"), extruder
    (1, 2) and source_offset_* ((1, 2, 3), (4, 5, 6)); the plate and <assemble> list object 3."""
    resources = (
        '  <object id="3" type="model"><components>'
        + "".join(
            f'<component p:path="/3D/Objects/object_3.model" objectid="{k}" transform="{t}"/>'
            for k, t in enumerate(TWO_PART_COMPONENTS, start=1)
        )
        + "</components></object>\n"
    )
    child = MODEL_HEAD + mesh_xml(first, "1") + mesh_xml(second, "2") + " </resources>\n <build/>\n</model>\n"
    parts = "".join(
        f'    <part id="{k}" subtype="normal_part">\n'
        f'      <metadata key="name" value="{name}"/>\n'
        f'      <metadata key="extruder" value="{k}"/>\n'
        f'      <metadata key="matrix" value="1 0 0 {x} 0 1 0 0 0 0 1 0 0 0 0 1"/>\n'
        f'      <metadata key="source_offset_x" value="{3 * k - 2}"/>\n'
        f'      <metadata key="source_offset_y" value="{3 * k - 1}"/>\n'
        f'      <metadata key="source_offset_z" value="{3 * k}"/>\n'
        "    </part>\n"
        for k, name, x in ((1, "left", -20), (2, "right", 20))
    )
    settings = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<config>\n  <object id="3">\n'
        '    <metadata key="name" value="pair"/>\n    <metadata key="extruder" value="1"/>\n'
        f"{parts}  </object>\n" + _plate_and_assemble([3], [placement]) + "</config>\n"
    )
    _write_project(
        path,
        _root_model(resources, f'<item objectid="3" transform="{placement}" printable="1"/>'),
        {"3D/Objects/object_3.model": child},
        settings,
    )


PUFF_KIT_PLACEMENT = "1 0 0 0 1 0 0 0 1 121.827389 134.354939 16.875"
"""Where puff_kit_project's build items place both its objects."""
PUFF_KIT_COMPONENTS = ("1 0 0 0 1 0 0 0 1 38.8700991 0.122049809 -2.875", "1 0 0 0 1 0 0 0 1 -12.4966974 0 0")
"""The component transforms of puff_kit_project's two objects: their meshes are off-centre."""
PUFF_KIT_HEAD = (
    '<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xml:lang="en-US" '
    'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
    'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" '
    'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">\n'
)


def puff_kit_project(path: StrPath, first: Mesh, second: Mesh) -> None:
    """A project laid out like a real Creality Print 7.3 kit of two parts cut from one model (the
    steam puff kit): root objects 2 and 4, placing object 1 of 3D/Objects/object_2.model (`first`)
    and object 3 of 3D/Objects/object_3.model (`second`) with components that shift them
    (PUFF_KIT_COMPONENTS: their meshes are not centred), both build items at PUFF_KIT_PLACEMENT.
    Its model_settings.config lists object 4 before object 2 (not build order), names both alike,
    and has no source_offset_* records; it has a 3D/_rels rels file and p:UUIDs."""

    def object_file(mesh: Mesh, oid: int) -> str:
        verts = "".join(f'     <vertex x="{x}" y="{y}" z="{z}"/>\n' for x, y, z in mesh.vertices)
        tris = "".join(f'     <triangle v1="{a}" v2="{b}" v3="{c}"/>\n' for a, b, c in mesh.triangles)
        return (
            PUFF_KIT_HEAD + ' <metadata name="BambuStudio:3mfVersion">1</metadata>\n <resources>\n'
            f'  <object id="{oid}" p:UUID="000{oid}0000-81cb-4c03-9d28-80fed5dfa1dc" type="model">\n'
            f"   <mesh>\n    <vertices>\n{verts}    </vertices>\n    <triangles>\n{tris}    </triangles>\n   </mesh>\n"
            "  </object>\n </resources>\n <build/>\n</model>\n"
        )

    root = (
        PUFF_KIT_HEAD + ' <metadata name="Application">Creality_Print V7.3.0.6157 Release</metadata>\n <resources>\n'
        '  <object id="2" p:UUID="00000002-61cb-4c03-9d28-80fed5dfa1dc" type="model">\n   <components>\n'
        '    <component p:path="/3D/Objects/object_2.model" objectid="1" p:UUID="00020000-b206-40ff-9872-83e8017abed1" '
        f'transform="{PUFF_KIT_COMPONENTS[0]}"/>\n   </components>\n  </object>\n'
        '  <object id="4" p:UUID="00000003-61cb-4c03-9d28-80fed5dfa1dc" type="model">\n   <components>\n'
        '    <component p:path="/3D/Objects/object_3.model" objectid="3" p:UUID="00030000-b206-40ff-9872-83e8017abed1" '
        f'transform="{PUFF_KIT_COMPONENTS[1]}"/>\n   </components>\n  </object>\n </resources>\n'
        ' <build p:UUID="2c7c17d8-22b5-4d84-8835-1976022ea369">\n'
        f'  <item objectid="2" p:UUID="00000002-b1ec-4553-aec9-835e5b724bb4" transform="{PUFF_KIT_PLACEMENT}" printable="1"/>\n'
        f'  <item objectid="4" p:UUID="00000004-b1ec-4553-aec9-835e5b724bb4" transform="{PUFF_KIT_PLACEMENT}" printable="1"/>\n'
        " </build>\n</model>\n"
    )
    settings = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<config>\n'
        + _settings_object(4, 3, "k2_steam_puff_kit", 2, ['<metadata key="matrix" value="1 0 0 -12.4966974 0 1 0 0 0 0 1 0 0 0 0 1"/>'])
        + _settings_object(2, 1, "k2_steam_puff_kit", 2, ['<metadata key="matrix" value="1 0 0 38.8700991 0 1 0 0.122049809 0 0 1 -2.875 0 0 0 1"/>'])
        + _plate_and_assemble([2, 4], ["1 0 0 0 1 0 0 0 1 130 130 13"] * 2)
        + "</config>\n"
    )
    _write_project(
        path, root, {"3D/Objects/object_2.model": object_file(first, 1), "3D/Objects/object_3.model": object_file(second, 3)}, settings
    )
