"""A real Creality Print project (tests/data) through the library, and testing.py's builders
checked against it: what they write must be what a slicer writes. Beside the cube as the slicer
saved it, tests/data has two variants of it (make_variants.py): the cube imported from a file,
and the cube with painted triangles."""

from __future__ import annotations

import io
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Any

import pytest
from plumbum.path.local import LocalPath

from lib3mf_slicer_settings import (
    Mesh,
    MeshObject,
    PrivatePath,
    Swapped,
    apply_print_settings,
    is_slicer_project,
    private_paths,
    check_project,
    put_3mf,
    read_mesh,
    read_meshes,
    read_print_settings,
    read_project_objects,
    scrub_paths,
    swap_mesh,
)
from lib3mf_slicer_settings.testing import (
    binary_stl,
    box,
    compact_3mf,
    copies_project,
    creality_project,
    multi_item_project,
    named_project,
    nested_components_project,
    paint_color_3mf,
    plain_3mf,
    puff_kit_project,
    shared_child_project,
    two_part_project,
)

from .conftest import IDENTITY_AT, REAL_ROOT, close, put_3mfs, swap_meshes, zip_entries

DATA = REAL_ROOT / "tests" / "data"
CUBE = DATA / "creality_print_7_3_cube.3mf"
"""A 26 mm cube saved by Creality Print 7.3.0.6157: one object ("Red PETG"), two filaments."""
IMPORTED = DATA / "creality_print_7_3_cube_imported.3mf"
"""The cube with the records a part imported from a file has: source_file (a made-up absolute path), source_offset_*."""
PAINTED = DATA / "creality_print_7_3_cube_painted.3mf"
"""The cube with colour paint (filament 1 on four faces, 2 on two) and a seam mark on a triangle."""
VARIANTS = [CUBE, IMPORTED, PAINTED]

ROOT_MODEL = "3D/3dmodel.model"
MODEL_RELS = "3D/_rels/3dmodel.model.rels"
MODEL_SETTINGS = "Metadata/model_settings.config"
PROJECT_SETTINGS = "Metadata/project_settings.config"
CUBE_OBJECT = "3D/Objects/object_1.model"

CORE = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
PROD = "{http://schemas.microsoft.com/3dmanufacturing/production/2015/06}"
RELS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
TYPES = "{http://schemas.openxmlformats.org/package/2006/content-types}"


def copy_of(source: LocalPath, tmp: LocalPath) -> LocalPath:
    """A copy of the committed save `source` in `tmp`, to edit."""
    dst = tmp / "copy.3mf"
    source.copy(dst)
    return dst


@pytest.fixture
def cube(tmp: LocalPath) -> LocalPath:
    """A fresh copy of the committed project, to edit."""
    return copy_of(CUBE, tmp)


@pytest.fixture
def imported(tmp: LocalPath) -> LocalPath:
    """A fresh copy of the imported variant."""
    return copy_of(IMPORTED, tmp)


@pytest.fixture
def painted(tmp: LocalPath) -> LocalPath:
    """A fresh copy of the painted variant."""
    return copy_of(PAINTED, tmp)


def changed(before: dict[str, bytes], after: dict[str, bytes]) -> list[str]:
    """The names of the entries added, removed or rewritten between two zip dumps, sorted."""
    return sorted(n for n in before.keys() | after.keys() if before.get(n) != after.get(n))


def xml(entries: dict[str, bytes], name: str) -> ET.Element:
    return ET.fromstring(entries[name])


def meta(parent: ET.Element, key: str) -> str | None:
    """The value of `parent`'s <metadata key="`key`" value="..."/>, None when it has none."""
    found = parent.find(f"metadata[@key='{key}']")
    return found.get("value") if found is not None else None


# ---------------------------------------------------------------- what a slicer project holds together


def check_cross_references(entries: dict[str, bytes]) -> None:
    """Asserts the links a slicer project keeps between its entries, as the real ones do: every
    build item names a root object; every component names a model file the rels list and an
    object that file holds; model_settings.config has a record for each root object, with a part
    per component, and its plate one instance per build item; p:UUIDs are never repeated; every
    model, rels and PNG entry has a default content type."""
    root = xml(entries, ROOT_MODEL)
    objects = {o.get("id"): o for o in root.iter(f"{CORE}object")}
    items = [i.get("objectid") for i in root.iter(f"{CORE}item")]
    assert set(items) <= objects.keys()

    targets = {r.get("Target") for r in xml(entries, MODEL_RELS).iter(f"{RELS}Relationship")}
    assert all(t is not None and t.lstrip("/") in entries for t in targets)
    components: dict[str | None, list[str | None]] = {}
    for oid, obj in objects.items():
        components[oid] = [c.get("objectid") for c in obj.iter(f"{CORE}component")]
        for c in obj.iter(f"{CORE}component"):
            path = c.get(f"{PROD}path")
            assert path is not None and path in targets
            assert c.get("objectid") in {o.get("id") for o in xml(entries, path.lstrip("/")).iter(f"{CORE}object")}

    settings = xml(entries, MODEL_SETTINGS)
    assert {o.get("id") for o in settings.findall("object")} == objects.keys()
    for obj in settings.findall("object"):
        assert [p.get("id") for p in obj.findall("part")] == components[obj.get("id")]
    for plate in settings.findall("plate"):
        instances = [meta(m, "object_id") for m in plate.findall("model_instance")]
        assert sorted(map(str, instances)) == sorted(map(str, items))
        assert meta(plate, "thumbnail_file") in entries
    for item in settings.iter("assemble_item"):
        assert item.get("object_id") in objects

    uuids = [
        e.get(f"{PROD}UUID")
        for name, data in entries.items()
        if name.endswith(".model")
        for e in ET.fromstring(data).iter()
        if e.get(f"{PROD}UUID") is not None
    ]
    assert len(uuids) == len(set(uuids))

    defaults = {d.get("Extension") for d in xml(entries, "[Content_Types].xml").iter(f"{TYPES}Default")}
    assert {n.rsplit(".", 1)[-1] for n in entries if n.endswith((".model", ".rels", ".png"))} <= defaults


@pytest.mark.parametrize("project", VARIANTS, ids=lambda p: p.stem)
def test_the_real_projects_are_consistent(project: LocalPath) -> None:
    entries = zip_entries(project)
    check_cross_references(entries)
    assert check_project(project) == []
    assert len(entries) == 15


# ---------------------------------------------------------------- reading it


def test_the_real_project_holds_no_private_path(cube: LocalPath) -> None:
    before = zip_entries(cube)
    assert private_paths(cube) == []
    assert scrub_paths(cube) == 0
    assert zip_entries(cube) == before


def test_reads_the_real_project(cube: LocalPath) -> None:
    assert is_slicer_project(cube)
    mesh = read_mesh(cube)
    assert (len(mesh.vertices), len(mesh.triangles)) == (8, 12)
    assert close(mesh.size(), (26, 26, 26)) and close(mesh.center(), (0, 0, 0))
    assert read_meshes(cube) == [mesh]
    (obj,) = read_project_objects(cube)
    assert (obj.file, obj.id, obj.parent, obj.name, obj.painted) == (CUBE_OBJECT, "1", "2", "Red PETG", False)
    assert close(obj.world.apply((0, 0, 0)), (121.827389, 134.354939, 13))


def test_the_cube_variants_are_the_cube_but_for_one_entry() -> None:
    cube_entries = zip_entries(CUBE)
    assert changed(cube_entries, zip_entries(IMPORTED)) == [MODEL_SETTINGS]
    assert changed(cube_entries, zip_entries(PAINTED)) == [CUBE_OBJECT]


def test_reads_the_painted_variant(painted: LocalPath) -> None:
    mesh = read_mesh(painted)
    assert mesh.colors == [1, 1, 2, 2, 1, 1, 0, 0, 0, 0, 0, 0]
    assert mesh.seams == [0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0]
    (obj,) = read_project_objects(painted)
    assert obj.painted


def test_swapping_into_the_painted_variant_drops_its_paint(painted: LocalPath) -> None:
    before = zip_entries(painted)
    plain = box((0, 0, 0), (10, 10, 10))
    assert swap_mesh(painted, plain).dropped_paint
    assert changed(before, zip_entries(painted)) == [CUBE_OBJECT]
    assert read_mesh(painted).colors is None and not read_project_objects(painted)[0].painted
    swap_mesh(painted, Mesh(plain.vertices, plain.triangles, [2] * 12))
    assert read_mesh(painted).colors == [2] * 12


def test_the_imported_variant_holds_one_path_and_the_scrub_cuts_it(imported: LocalPath) -> None:
    before = zip_entries(imported)
    assert private_paths(imported) == [PrivatePath(MODEL_SETTINGS, "/home/alice/models/cube.stl")]
    assert scrub_paths(imported) == 1
    after = zip_entries(imported)
    assert changed(before, after) == [MODEL_SETTINGS]
    assert after[MODEL_SETTINGS].decode() == before[MODEL_SETTINGS].decode().replace("/home/alice/models/", "")
    assert private_paths(imported) == []


def test_swapping_into_the_imported_variant_sets_its_source_offset_and_scrubs(imported: LocalPath) -> None:
    before = zip_entries(imported)
    swap_mesh(imported, box((2, 4, 6), (12, 14, 16)))
    after = zip_entries(imported)
    assert changed(before, after) == [CUBE_OBJECT, MODEL_SETTINGS]
    settings = xml(after, MODEL_SETTINGS)
    part = settings.find("object/part")
    assert part is not None
    assert [meta(part, k) for k in ("source_file", "source_offset_x", "source_offset_y", "source_offset_z")] == [
        "cube.stl", "7", "9", "11",
    ]  # the new mesh's centre, the path cut to the file name
    assert [meta(part, k) for k in ("source_object_id", "source_volume_id")] == ["0", "0"]


def test_swapping_without_scrub_keeps_the_path(imported: LocalPath) -> None:
    swap_mesh(imported, box((0, 0, 0), (10, 10, 10)), scrub=False)
    assert private_paths(imported) == [PrivatePath(MODEL_SETTINGS, "/home/alice/models/cube.stl")]


def test_reads_the_real_settings(cube: LocalPath) -> None:
    settings = read_print_settings(cube)
    assert settings["layer_height"] == "0.28" and settings["wall_loops"] == "2"
    assert settings["printer_settings_id"] == "Creality K2 0.4 nozzle"
    assert settings["filament_settings_id"] == ["Generic PETG @Creality K2 0.4 nozzle"] * 2
    assert len(settings) > 600
    assert settings == json.loads(zip_entries(cube)[PROJECT_SETTINGS])


# ---------------------------------------------------------------- swapping N for N


def lowest_world_z(obj: MeshObject) -> float:
    return min(obj.world.apply(v)[2] for v in obj.mesh.vertices)


def test_swap_mesh_changes_only_the_mesh(cube: LocalPath) -> None:
    before = zip_entries(cube)
    report = swap_mesh(cube, box((0, 0, 0), (10, 10, 10)))
    after = zip_entries(cube)
    assert changed(before, after) == [CUBE_OBJECT]
    assert list(after) == list(before)  # same entries, same order
    assert (report.copies, report.old_size, report.new_size, report.name) == (1, (26, 26, 26), (10, 10, 10), "Red PETG")
    (obj,) = read_project_objects(cube)
    assert close(obj.mesh.size(), (10, 10, 10)) and close(obj.mesh.center()[:2] + (0,), (0, 0, 0))
    assert lowest_world_z(obj) == pytest.approx(0)  # still on the bed
    assert (obj.id, obj.parent, obj.name) == ("1", "2", "Red PETG")
    check_cross_references(after)


def test_swap_meshes_names_the_object(cube: LocalPath) -> None:
    before = zip_entries(cube)
    report = swap_meshes(cube, [box((0, 0, 0), (10, 10, 10))], names=["Blue"])
    after = zip_entries(cube)
    assert (report.added, report.removed, [r.name for r in report.objects]) == (0, 0, ["Blue"])
    assert changed(before, after) == [CUBE_OBJECT, MODEL_SETTINGS]
    assert after[MODEL_SETTINGS].decode() == before[MODEL_SETTINGS].decode().replace("Red PETG", "Blue")
    assert [o.name for o in read_project_objects(cube)] == ["Blue"]
    check_cross_references(after)


def test_put_3mf_swaps_a_plain_3mf_and_an_stl_into_the_real_project(cube: LocalPath, tmp: LocalPath) -> None:
    before = zip_entries(cube)
    plain = tmp / "scad.3mf"
    plain_3mf(plain, box((0, 0, 0), (8, 8, 8)))
    put = put_3mf(plain, cube)
    assert isinstance(put, Swapped) and put.report.new_size == (8, 8, 8)
    assert changed(before, zip_entries(cube)) == [CUBE_OBJECT]
    stl = tmp / "part.stl"
    binary_stl(stl, box((0, 0, 0), (6, 6, 6)))
    put = put_3mf(stl, cube)
    assert isinstance(put, Swapped) and put.report.new_size == (6, 6, 6)
    multi = put_3mfs(plain, cube)
    assert isinstance(multi, Swapped) and (multi.report.added, multi.report.removed) == (0, 0)
    assert changed(before, zip_entries(cube)) == [CUBE_OBJECT]
    check_cross_references(zip_entries(cube))


# ---------------------------------------------------------------- adding and removing objects


def test_adding_an_object_clones_the_last_one(cube: LocalPath) -> None:
    before = zip_entries(cube)
    report = swap_meshes(cube, [box((0, 0, 0), (10, 10, 10)), box((0, 0, 0), (5, 5, 5))], names=["A", "B"])
    after = zip_entries(cube)
    assert (report.added, report.removed) == (1, 0)
    assert [(r.name, r.added, r.old_size) for r in report.objects] == [("A", False, (26, 26, 26)), ("B", True, None)]
    assert changed(before, after) == sorted([ROOT_MODEL, MODEL_RELS, CUBE_OBJECT, "3D/Objects/object_4.model", MODEL_SETTINGS])
    # the print settings, thumbnails, content types and package rels stay byte for byte
    check_cross_references(after)

    first, second = read_project_objects(cube)
    assert (first.name, second.name) == ("A", "B")
    assert (second.file, second.id, second.parent) == ("3D/Objects/object_4.model", "3", "4")
    assert lowest_world_z(first) == pytest.approx(0) and lowest_world_z(second) == pytest.approx(0)
    assert [m.size() for m in read_meshes(cube)] == [(10, 10, 10), (5, 5, 5)]

    root = xml(after, ROOT_MODEL)
    assert [i.get("objectid") for i in root.iter(f"{CORE}item")] == ["2", "4"]
    assert all(e.get(f"{PROD}UUID") for e in root.iter() if e.tag in {f"{CORE}object", f"{CORE}component", f"{CORE}item"})
    settings = xml(after, MODEL_SETTINGS)
    assert [meta(o, "extruder") for o in settings.findall("object")] == ["1", "1"]
    identify = [meta(m, "identify_id") for m in settings.findall("plate/model_instance")]
    assert len(set(identify)) == 2


def test_removing_the_added_object_restores_the_project(cube: LocalPath) -> None:
    before = zip_entries(cube)
    swap_meshes(cube, [box((0, 0, 0), (10, 10, 10)), box((0, 0, 0), (5, 5, 5)), box((0, 0, 0), (4, 4, 4))])
    assert len(read_project_objects(cube)) == 3
    check_cross_references(zip_entries(cube))
    report = swap_meshes(cube, [box((0, 0, 0), (10, 10, 10))])
    assert (report.added, report.removed) == (0, 2)
    after = zip_entries(cube)
    assert list(after) == list(before)
    assert changed(before, after) == [CUBE_OBJECT]  # only the swapped mesh differs from what the slicer saved
    check_cross_references(after)


# ---------------------------------------------------------------- settings


def test_apply_print_settings_rewrites_only_what_changes(cube: LocalPath) -> None:
    before = zip_entries(cube)
    report = apply_print_settings(cube, {"wall_loops": 5, "fan_max_speed": 80})
    after = zip_entries(cube)
    assert sorted(report.changes) == ["fan_max_speed", "wall_loops"] and all(c.marked for c in report.changes.values())
    assert changed(before, after) == [PROJECT_SETTINGS]
    settings = read_print_settings(cube)
    assert settings["wall_loops"] == "5" and settings["fan_max_speed"] == ["80", "80"]  # one value fills both filaments
    old_lines = before[PROJECT_SETTINGS].decode().splitlines()
    new_lines = after[PROJECT_SETTINGS].decode().splitlines()
    assert len(old_lines) == len(new_lines)
    assert [(o.strip(), n.strip()) for o, n in zip(old_lines, new_lines) if o != n] == [
        ('"enable_prime_tower",', '"enable_prime_tower;wall_loops",'),  # the preset marks: process, then one per filament
        ('"",', '"fan_max_speed",'),
        ('"",', '"fan_max_speed",'),
        ('"90",', '"80",'),
        ('"90"', '"80"'),
        ('"wall_loops": "2",', '"wall_loops": "5",'),
    ]
    check_cross_references(after)


def test_settings_survive_a_swap_and_an_added_object(cube: LocalPath) -> None:
    apply_print_settings(cube, {"wall_loops": 5})
    settings = zip_entries(cube)[PROJECT_SETTINGS]
    swap_meshes(cube, [box((0, 0, 0), (10, 10, 10)), box((0, 0, 0), (5, 5, 5))])
    assert zip_entries(cube)[PROJECT_SETTINGS] == settings
    assert read_print_settings(cube)["wall_loops"] == "5"


# ---------------------------------------------------------------- the builders against the real project

CUBE_MESH = box((-1, -1, -1), (1, 1, 1))
PLACED = IDENTITY_AT.format(x=0, y=0, z=1)
MOVED = IDENTITY_AT.format(x=20, y=0, z=1)

SLICER_BUILDERS: dict[str, Callable[[LocalPath], None]] = {
    "creality_project": lambda p: creality_project(p, [(CUBE_MESH, PLACED)]),
    "creality_project_two_objects": lambda p: creality_project(p, [(CUBE_MESH, PLACED), (CUBE_MESH, MOVED)]),
    "multi_item_project": lambda p: multi_item_project(p, CUBE_MESH, [PLACED, MOVED]),
    "shared_child_project": lambda p: shared_child_project(p, CUBE_MESH, [PLACED, MOVED]),
    "copies_project": lambda p: copies_project(p, CUBE_MESH, [PLACED, MOVED]),
    "nested_components_project": lambda p: nested_components_project(p, CUBE_MESH),
    "named_project": lambda p: named_project(p, [(CUBE_MESH, PLACED, "a"), (CUBE_MESH, MOVED, "b")]),
    "two_part_project": lambda p: two_part_project(p, CUBE_MESH, CUBE_MESH),
    "puff_kit_project": lambda p: puff_kit_project(p, CUBE_MESH, CUBE_MESH),
}
PLAIN_BUILDERS: dict[str, Callable[[LocalPath], None]] = {
    "plain_3mf": lambda p: plain_3mf(p, CUBE_MESH),
    "paint_color_3mf": lambda p: paint_color_3mf(p, CUBE_MESH, ["1C"] + [None] * 11),
    "compact_3mf": lambda p: compact_3mf(p, CUBE_MESH),
}
NOT_A_SLICER_SHAPE = {
    "nested_components_project": "a chain of components, which no slicer writes and the library rejects",
    "compact_3mf": "its own XML dialect, with an attribute on <mesh>, on purpose",
}
UNLINKED_LIKE_A_SLICER = {
    "shared_child_project": "two components of one mesh in one object: the library reads that, but the "
    "slicer saves copies as root objects of their own (copies_project), so no part per component",
}

UNWRITTEN = {
    "Metadata/plate_1_small.png",
    "Metadata/plate_no_light_1.png",
    "Metadata/top_1.png",
    "Metadata/pick_1.png",
    "Metadata/custom_gcode_per_layer.xml",
    "Metadata/slice_info.config",
    "Metadata/creality.config",
}
"""The entries of the real project no builder writes: the library never reads them."""
UNSEEN_ELEMENTS = {
    "config/object/part/metadata:extruder": "a part with a filament of its own (a local Creality Print 7.3 save has it on a modifier part)",
}
"""Elements the builders write that none of the committed saves has, with where else they come from."""
UNSEEN_ATTRIBUTES = {"paint_supports": "support paint, which Orca and Bambu Studio write; the cubes have colour and seam paint"}
"""Attributes the builders write that none of the committed saves has, likewise."""

Shape = set[tuple[tuple[str, ...], frozenset[str]]]


def local_name(name: str) -> str:
    """An ElementTree name `{uri}local` as `local`; `p:local` for the production namespace."""
    if not name.startswith("{"):
        return name
    uri, local = name[1:].split("}")
    return ("p:" if uri == PROD[1:-1] else "xml:" if uri.endswith("/XML/1998/namespace") else "") + local


def shape(data: bytes) -> Shape:
    """The element shapes of an XML text, its layout and not its content: each element as its
    path of tag names (a <metadata> as `metadata:<its key or name>`) with the sorted names of
    its attributes, and each namespace declaration."""
    found: Shape = set()
    path: list[str] = []
    event: str
    item: Any
    for event, item in ET.iterparse(io.BytesIO(data), events=("start-ns", "start", "end")):
        if event == "start-ns":
            found.add((("xmlns:" + item[0],), frozenset([item[1]])))
        elif event == "start":
            tag = local_name(item.tag)
            label = next((f"{tag}:{item.get(a)}" for a in ("key", "name") if tag == "metadata" and a in item.attrib), tag)
            path.append(label)
            attrs = {local_name(a) for a in item.attrib} - UNSEEN_ATTRIBUTES.keys()
            found.add((tuple(path), frozenset(attrs)))
        else:
            path.pop()
    return found


def unknown_to_slicers(built: bytes, real: Shape) -> list[str]:
    """The shapes of `built` that no shape of `real` has, other than the documented ones: an
    element of the same path with at least those attributes."""
    return sorted(
        "/".join(path) + f" [{', '.join(sorted(attrs))}]"
        for path, attrs in shape(built)
        if not any(path == p and attrs <= a for p, a in real) and "/".join(path) not in UNSEEN_ELEMENTS
    )


OBJECT_FILES = "3D/Objects/object_N.model"
"""What every model file of 3D/Objects is called when comparing entry names."""


def kind_of(name: str) -> str:
    """Which real entry an entry of a builder's 3MF is compared with."""
    return OBJECT_FILES if re.fullmatch(r"3D/Objects/object_\d+\.model", name) else name


def real_entries() -> dict[str, list[bytes]]:
    """Every entry of the committed saves, name to its content in each save that has it."""
    found: dict[str, list[bytes]] = {}
    for project in VARIANTS:
        for name, data in zip_entries(project).items():
            found.setdefault(name, []).append(data)
    return found


def real_shape(*names: str) -> Shape:
    """The shapes of the entries `names` of the committed saves, all of them together."""
    entries = real_entries()
    return {s for name in names for data in entries[name] for s in shape(data)}


def built(builder: Callable[[LocalPath], None], tmp: LocalPath) -> dict[str, bytes]:
    path = tmp / "built.3mf"
    builder(path)
    return zip_entries(path)


def test_the_shape_check_finds_what_a_slicer_does_not_write() -> None:
    settings = real_shape(MODEL_SETTINGS)
    assert unknown_to_slicers(b"<config><object id='1' size='2'><bogus/></object></config>", settings) == [
        "config/object [id, size]",
        "config/object/bogus []",
    ]


@pytest.mark.parametrize("name", SLICER_BUILDERS)
def test_slicer_builders_write_the_entries_a_slicer_writes(name: str, tmp: LocalPath) -> None:
    entries = built(SLICER_BUILDERS[name], tmp)
    real = {kind_of(n) for n in zip_entries(CUBE)}
    assert {kind_of(n) for n in entries} == real - UNWRITTEN


@pytest.mark.parametrize("name", PLAIN_BUILDERS)
def test_plain_builders_write_the_entries_openscad_writes(name: str, tmp: LocalPath) -> None:
    assert set(built(PLAIN_BUILDERS[name], tmp)) == {"[Content_Types].xml", "_rels/.rels", ROOT_MODEL}


@pytest.mark.parametrize("name", [n for n in SLICER_BUILDERS if n not in NOT_A_SLICER_SHAPE])
def test_slicer_builders_write_the_element_shapes_a_slicer_writes(name: str, tmp: LocalPath) -> None:
    for entry, data in built(SLICER_BUILDERS[name], tmp).items():
        if entry.endswith((".model", ".rels", ".xml")) or entry == MODEL_SETTINGS:
            real = real_shape(CUBE_OBJECT if kind_of(entry) == OBJECT_FILES else entry)
            assert unknown_to_slicers(data, real) == [], entry


@pytest.mark.parametrize("name", [n for n in PLAIN_BUILDERS if n not in NOT_A_SLICER_SHAPE])
def test_plain_builders_write_the_element_shapes_a_3mf_writer_writes(name: str, tmp: LocalPath) -> None:
    entries = built(PLAIN_BUILDERS[name], tmp)
    assert unknown_to_slicers(entries[ROOT_MODEL], real_shape(ROOT_MODEL, CUBE_OBJECT)) == []  # mesh and build in one file
    assert unknown_to_slicers(entries["_rels/.rels"], real_shape("_rels/.rels")) == []
    assert unknown_to_slicers(entries["[Content_Types].xml"], real_shape("[Content_Types].xml")) == []


@pytest.mark.parametrize("name", [n for n in SLICER_BUILDERS if n not in UNLINKED_LIKE_A_SLICER])
def test_slicer_builders_keep_the_links_between_entries(name: str, tmp: LocalPath) -> None:
    check_cross_references(built(SLICER_BUILDERS[name], tmp))


def test_the_content_types_are_the_ones_creality_print_writes(tmp: LocalPath) -> None:
    real = zip_entries(CUBE)["[Content_Types].xml"]
    for name, builder in SLICER_BUILDERS.items():
        assert built(builder, tmp)["[Content_Types].xml"] == real, name
    for builder in PLAIN_BUILDERS.values():  # OpenSCAD declares just the rels and model types of those
        assert set(built(builder, tmp)["[Content_Types].xml"].splitlines()) <= set(real.splitlines())


def test_the_puff_kit_has_the_uuids_of_a_creality_print_save(tmp: LocalPath) -> None:
    entries = built(SLICER_BUILDERS["puff_kit_project"], tmp)
    real = zip_entries(CUBE)
    for real_entry, entry in ((ROOT_MODEL, ROOT_MODEL), (CUBE_OBJECT, "3D/Objects/object_2.model")):
        with_uuid = {path for path, attrs in shape(real[real_entry]) if "p:UUID" in attrs}
        assert with_uuid == {path for path, attrs in shape(entries[entry]) if "p:UUID" in attrs}
