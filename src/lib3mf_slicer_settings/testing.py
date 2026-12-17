"""Small fake 3MF files for tests: plain meshes (like OpenSCAD's) and slicer projects (like
Creality Print / OrcaSlicer saves), plus box meshes and binary STLs."""

from __future__ import annotations

import struct
import zipfile
from collections.abc import Iterable
from .common import StrPath, as_path
from .settings import Stored, dump_project_settings
from .threemf import CORE_NS, Mesh, Tri, Vec

MODEL_HEAD = (
    '<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" '
    'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
    'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">\n <resources>\n'
)
RELS = (
    '<?xml version="1.0" encoding="UTF-8"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Target="/3D/3dmodel.model" Id="rel0" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
    "</Relationships>"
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
    """Formatted like Creality Print / Orca write it: 4-space indent, trailing newline."""
    return dump_project_settings(settings)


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


def _model_settings(source_offset: Vec, source_file: str | None) -> str:
    """The Metadata/model_settings.config text of the fake projects (object 101, one part)."""
    ox, oy, oz = source_offset
    source = f'<metadata key="source_file" value="{source_file}"/>' if source_file is not None else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<config><object id="101"><part id="1">'
        f'{source}<metadata key="source_offset_x" value="{ox}"/><metadata key="source_offset_y" value="{oy}"/>'
        f'<metadata key="source_offset_z" value="{oz}"/></part></object></config>'
    )


def plain_3mf(path: StrPath, mesh: Mesh) -> None:
    """Like OpenSCAD's output: one mesh object in the root model, no settings."""
    model = MODEL_HEAD + mesh_xml(mesh) + ' </resources>\n <build><item objectid="1"/></build>\n</model>\n'
    write_zip(path, {"_rels/.rels": RELS, "3D/3dmodel.model": model})


def plain_3mf_text(path: StrPath, model: str) -> None:
    """A plain 3MF (one root model, no settings) whose root model is `model` verbatim: for the XML
    dialects real writers produce but this library never writes — single-quoted attributes,
    objects in other namespaces, no whitespace — which the splice must survive all the same."""
    write_zip(path, {"_rels/.rels": RELS, "3D/3dmodel.model": model})


def paint_color_3mf(path: StrPath, mesh: Mesh, codes: list[str | None]) -> None:
    """A plain 3MF of `mesh` whose triangles carry the `paint_color` values `codes` (one per
    triangle, None for no attribute) verbatim, as a slicer saves multi-colour paint: whole
    triangles ("1C") or subdivided ones (longer strings)."""
    verts = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in mesh.vertices)
    tris = "".join(
        f'<triangle v1="{a}" v2="{b}" v3="{c}"' + (f' paint_color="{code}"' if code is not None else "") + "/>"
        for (a, b, c), code in zip(mesh.triangles, codes, strict=True)
    )
    obj = f'  <object id="1" type="model"><mesh><vertices>{verts}</vertices><triangles>{tris}</triangles></mesh></object>\n'
    plain_3mf_text(path, MODEL_HEAD + obj + ' </resources>\n <build><item objectid="1"/></build>\n</model>\n')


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


def _shared_child_project(path: StrPath, mesh: Mesh, root: str) -> None:
    """A Creality-style project: `mesh` as object 1 of 3D/Objects/object_1.model, `root` as its
    root model, plus the settings files and a thumbnail."""
    write_zip(
        path,
        {
            "_rels/.rels": RELS,
            "3D/3dmodel.model": root,
            "3D/Objects/object_1.model": _object_model(mesh, "1"),
            "Metadata/project_settings.config": MINIMAL_SETTINGS_JSON,
            "Metadata/model_settings.config": _model_settings((0.0, 0.0, 0.0), None),
            "Metadata/plate_1.png": b"\x89PNG fake thumbnail",
        },
    )


def creality_project(
    path: StrPath,
    objects: Iterable[tuple[Mesh, str]],
    source_offset: Vec = (0.0, 0.0, 0.0),
    paint: bool = False,
    source_file: str | None = None,
    settings: str | bytes = MINIMAL_SETTINGS_JSON,
) -> None:
    """Like a Creality Print / Orca project: each mesh (already centred) in 3D/Objects/, placed by
    a component in the root model and a build item with `transform`, plus settings files
    (`settings` is the content of Metadata/project_settings.config)."""
    meshes = list(objects)
    resources, items, object_files = "", "", {}
    for i, (mesh, transform) in enumerate(meshes, start=1):
        parent = 100 + i
        resources += (
            f'  <object id="{parent}" type="model"><components><component p:path="/3D/Objects/object_{i}.model" '
            f'objectid="{i}" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n'
        )
        items += f'<item objectid="{parent}" transform="{transform}" printable="1"/>'
        object_files[f"3D/Objects/object_{i}.model"] = _object_model(mesh, str(i), paint)
    write_zip(
        path,
        {
            "_rels/.rels": RELS,
            "3D/3dmodel.model": _root_model(resources, items),
            **object_files,
            "Metadata/project_settings.config": settings,
            "Metadata/model_settings.config": _model_settings(source_offset, source_file),
            "Metadata/plate_1.png": b"\x89PNG fake thumbnail",
        },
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
    resources, items = "", ""
    for i, transform in enumerate(transforms, start=1):
        parent = 100 + i
        resources += (
            f'  <object id="{parent}" type="model"><components><component p:path="/3D/Objects/object_1.model" '
            f'objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n'
        )
        items += f'<item objectid="{parent}" transform="{transform}" printable="1"/>'
    _shared_child_project(path, mesh, _root_model(resources, items))


def nested_components_project(path: StrPath, mesh: Mesh) -> None:
    """A project whose component file has <components> of its own: the root object places object 1
    of 3D/Objects/object_1.model, which places object 1 of 3D/Objects/object_2.model — a chain of
    components, which the library rejects."""
    write_zip(
        path,
        {
            "_rels/.rels": RELS,
            "3D/3dmodel.model": _root_model(
                '  <object id="101" type="model"><components><component p:path="/3D/Objects/object_1.model" '
                'objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n',
                '<item objectid="101" transform="1 0 0 0 1 0 0 0 1 0 0 0" printable="1"/>',
            ),
            "3D/Objects/object_1.model": _root_model(
                '  <object id="1" type="model"><components><component p:path="/3D/Objects/object_2.model" '
                'objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n',
                "",
            ),
            "3D/Objects/object_2.model": _object_model(mesh, "1"),
            "Metadata/project_settings.config": MINIMAL_SETTINGS_JSON,
            "Metadata/model_settings.config": _model_settings((0.0, 0.0, 0.0), None),
            "Metadata/plate_1.png": b"\x89PNG fake thumbnail",
        },
    )


def binary_stl(path: StrPath, mesh: Mesh) -> None:
    """Writes `mesh` as a binary STL (zero normal, 80-byte header)."""
    data = bytearray(b"\0" * 80) + struct.pack("<I", len(mesh.triangles))
    for a, b, c in mesh.triangles:
        data += struct.pack("<12fH", 0, 0, 0, *mesh.vertices[a], *mesh.vertices[b], *mesh.vertices[c], 0)
    as_path(path).write(bytes(data), mode="wb")
