from __future__ import annotations

import json
import math
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path

import pytest
from plumbum.path.local import LocalPath

from lib3mf_slicer_settings._zip import Package, read_package
from lib3mf_slicer_settings.common import StrPath, ThreeMFError
from lib3mf_slicer_settings.testing import (
    MINIMAL_SETTINGS_JSON,
    MODEL_HEAD,
    binary_stl,
    box,
    compact_3mf,
    copies_project,
    creality_project,
    mesh_xml,
    multi_item_project,
    nested_components_project,
    paint_color_3mf,
    plain_3mf,
    plain_3mf_text,
    shared_child_project,
    write_zip,
)
from lib3mf_slicer_settings.threemf import (
    CORE_NS,
    MAX_FILAMENT,
    SEAM_BLOCK,
    SEAM_ENFORCE,
    Affine,
    Mesh,
    Vec,
    fit_mesh,
    paint_color_code,
    is_slicer_project,
    private_paths,
    put_3mf,
    read_mesh,
    read_project_objects,
    scrub_paths,
    swap_mesh,
)

from .conftest import IDENTITY_AT, zip_entries

ROT_X_90 = "1 0 0 0 0 1 0 -1 0 {x} {y} {z}"  # y -> z, z -> -y


def close(a: Vec, b: Vec, tol: float = 1e-6) -> bool:
    return all(math.isclose(x, y, abs_tol=tol) for x, y in zip(a, b))


# ---------------------------------------------------------------- transforms


def test_affine_apply_and_compose() -> None:
    move = Affine.parse("1 0 0 0 1 0 0 0 1 10 20 30")
    rot = Affine.parse(ROT_X_90.format(x=0, y=0, z=0))
    assert move.apply((1, 2, 3)) == (11, 22, 33)
    assert rot.apply((0, 1, 0)) == (0, 0, 1)
    assert rot.apply((0, 0, 1)) == (0, -1, 0)
    both = rot.then(move)  # rotate, then move
    assert close(both.apply((0, 1, 0)), (10, 20, 31))


def test_affine_solve_linear_inverts() -> None:
    t = Affine.parse("0 2 0 -3 0 0 0 0 0.5 7 8 9")
    d = t.solve_linear((1, 2, 3))
    assert close(_sub(t.apply(d), t.apply((0, 0, 0))), (1, 2, 3))


def _sub(a: Vec, b: Vec) -> Vec:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def test_affine_parse_rejects_garbage() -> None:
    with pytest.raises(ThreeMFError):
        Affine.parse("1 2 3")


# ---------------------------------------------------------------- reading


def test_read_binary_stl_dedupes_vertices(tmp: LocalPath) -> None:
    binary_stl(tmp / "b.stl", box((0, 0, 0), (1, 2, 3)))
    mesh = read_mesh(tmp / "b.stl")
    assert len(mesh.vertices) == 8 and len(mesh.triangles) == 12
    assert mesh.size() == (1, 2, 3)


def test_read_ascii_stl(tmp: LocalPath) -> None:
    (tmp / "a.stl").write(
        "solid x\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 1 0 0\nvertex 0 1 0\n"
        "endloop\nendfacet\nendsolid x\n",
        encoding="utf-8",
    )
    mesh = read_mesh(tmp / "a.stl")
    assert mesh.triangles == [(0, 1, 2)] and mesh.size() == (1, 1, 0)


@pytest.mark.parametrize("header", [b"\0" * 80, b"solid made by a CAD tool".ljust(80, b" ")])
def test_read_binary_stl_with_trailing_padding(tmp: LocalPath, header: bytes) -> None:
    binary_stl(tmp / "b.stl", box((0, 0, 0), (1, 2, 3)))
    data = bytearray(Path(tmp / "b.stl").read_bytes())
    data[:80] = header
    (tmp / "exact.stl").write(bytes(data), mode="wb")
    (tmp / "padded.stl").write(bytes(data) + b"\0" * 7, mode="wb")
    assert len(read_mesh(tmp / "exact.stl").triangles) == 12  # exact length: binary even if it says "solid"
    if not header.startswith(b"solid"):
        assert read_mesh(tmp / "padded.stl").size() == (1, 2, 3)


def test_read_stl_without_triangles_is_an_error(tmp: LocalPath) -> None:
    (tmp / "junk.stl").write(b"not an stl at all", mode="wb")
    with pytest.raises(ThreeMFError, match="no triangles"):
        read_mesh(tmp / "junk.stl")


def test_read_plain_3mf(tmp: LocalPath) -> None:
    plain_3mf(tmp / "p.3mf", box((-1, 0, 0), (1, 4, 6)))
    assert read_mesh(tmp / "p.3mf").center() == (0, 2, 3)


def test_read_slicer_project(tmp: LocalPath) -> None:
    part = box((-1, -2, -3), (1, 2, 3))
    creality_project(tmp / "one.3mf", [(part, IDENTITY_AT.format(x=130, y=130, z=3))])
    copies_project(tmp / "copies.3mf", part, [IDENTITY_AT.format(x=0, y=0, z=3), ROT_X_90.format(x=50, y=0, z=2)])
    assert read_mesh(tmp / "one.3mf") == part  # local coordinates, not placed on the plate
    assert read_mesh(tmp / "copies.3mf") == part


def test_read_slicer_project_with_different_meshes_is_an_error(tmp: LocalPath) -> None:
    creality_project(
        tmp / "proj.3mf",
        [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1)),
         (box((-2, -1, -1), (2, 1, 1)), IDENTITY_AT.format(x=50, y=0, z=1))],
    )
    with pytest.raises(ThreeMFError, match=r"proj\.3mf: holds 2 mesh objects"):
        read_mesh(tmp / "proj.3mf")


def test_slicer_project_detection(tmp: LocalPath) -> None:
    plain_3mf(tmp / "plain.3mf", box((0, 0, 0), (1, 1, 1)))
    creality_project(tmp / "proj.3mf", [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    assert not is_slicer_project(tmp / "plain.3mf")
    assert is_slicer_project(tmp / "proj.3mf")
    assert not is_slicer_project(tmp / "missing.3mf")


def test_finds_world_transform_through_component(tmp: LocalPath) -> None:
    creality_project(tmp / "proj.3mf", [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=130, y=130, z=1))])
    (obj,) = read_project_objects(tmp / "proj.3mf")
    assert obj.file == "3D/Objects/object_1.model"
    assert obj.world.apply((0, 0, -1)) == (130, 130, 0)


# ---------------------------------------------------------------- copies (several placements)


def test_read_one_object_per_build_item(tmp: LocalPath) -> None:
    project = tmp / "items.3mf"
    part = box((-1, -1, -1), (1, 1, 1))
    multi_item_project(project, part, [IDENTITY_AT.format(x=130, y=130, z=3), IDENTITY_AT.format(x=10, y=20, z=53)])
    objects = read_project_objects(project)
    assert len(objects) == 2  # one object per build item, not just the last one
    assert all(o.file == "3D/Objects/object_1.model" and o.mesh == part for o in objects)
    assert [o.world.apply((0, 0, 0)) for o in objects] == [(130, 130, 3), (10, 20, 53)]


def test_read_one_object_per_component(tmp: LocalPath) -> None:
    project = tmp / "components.3mf"
    part = box((-1, -1, -1), (1, 1, 1))
    shared_child_project(project, part, [IDENTITY_AT.format(x=0, y=0, z=3), IDENTITY_AT.format(x=50, y=0, z=3)])
    objects = read_project_objects(project)
    assert len(objects) == 2  # one object per component, not just the last one
    assert [o.world.apply((0, 0, 0)) for o in objects] == [(0, 0, 3), (50, 0, 3)]


def test_read_one_object_per_parent(tmp: LocalPath) -> None:
    project = tmp / "copies.3mf"
    part = box((-1, -1, -1), (1, 1, 1))
    copies_project(project, part, [IDENTITY_AT.format(x=0, y=0, z=3), IDENTITY_AT.format(x=50, y=0, z=3)])
    objects = read_project_objects(project)
    assert len(objects) == 2  # one object per parent, however many share one mesh file
    assert [o.world.apply((0, 0, 0)) for o in objects] == [(0, 0, 3), (50, 0, 3)]
    assert all(o.file == "3D/Objects/object_1.model" for o in objects)


def test_read_one_object_per_build_item_of_a_plain_3mf(tmp: LocalPath) -> None:
    path = tmp / "plain.3mf"
    plain_3mf(path, box((-1, -1, -1), (1, 1, 1)))
    model = zip_entries(path)["3D/3dmodel.model"].decode()
    _replace_entry(
        path,
        "3D/3dmodel.model",
        model.replace(
            '<build><item objectid="1"/></build>',
            '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 10 0 5"/>'
            '<item objectid="1" transform="1 0 0 0 1 0 0 0 1 40 0 5"/></build>',
        ),
    )
    assert [o.world.apply((0, 0, 0)) for o in read_project_objects(path)] == [(10, 0, 5), (40, 0, 5)]


def test_read_one_object_per_component_of_the_same_model(tmp: LocalPath) -> None:
    path = tmp / "assembly.3mf"
    plain_3mf(path, box((-1, -1, -1), (1, 1, 1)))
    model = zip_entries(path)["3D/3dmodel.model"].decode()
    _replace_entry(
        path,
        "3D/3dmodel.model",
        model.replace(
            '  </object>\n </resources>\n <build><item objectid="1"/></build>',
            "  </object>\n"
            '  <object id="2" type="model"><components><component objectid="1" '
            'transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n'
            ' </resources>\n <build><item objectid="2" transform="1 0 0 0 1 0 0 0 1 10 0 5"/></build>',
        ),
    )
    (obj,) = read_project_objects(path)  # object 1 is placed by object 2's component, not by its own item
    assert obj.world.apply((0, 0, 0)) == (10, 0, 5)


def test_read_mesh_of_a_project_with_copies(tmp: LocalPath) -> None:
    project = tmp / "copies.3mf"
    part = box((-1, -1, -1), (1, 1, 1))
    copies_project(project, part, [IDENTITY_AT.format(x=0, y=0, z=3), IDENTITY_AT.format(x=50, y=0, z=3)])
    assert read_mesh(project) == part  # identical copies read as one mesh


def test_unplaced_parent_is_an_error(tmp: LocalPath) -> None:
    project = tmp / "unplaced.3mf"
    multi_item_project(project, box((-1, -1, -1), (1, 1, 1)), [])  # the parent has no build item
    with pytest.raises(ThreeMFError, match=r"object 101 in 3D/3dmodel\.model is not placed"):
        read_project_objects(project)


def test_unplaced_object_is_an_error(tmp: LocalPath) -> None:
    path = tmp / "unplaced.3mf"
    plain_3mf(path, box((-1, -1, -1), (1, 1, 1)))
    model = zip_entries(path)["3D/3dmodel.model"].decode()
    _replace_entry(path, "3D/3dmodel.model", model.replace('<build><item objectid="1"/></build>', "<build/>"))
    with pytest.raises(ThreeMFError, match=r"object 1 in 3D/3dmodel\.model is not placed"):
        read_project_objects(path)


def test_nested_components_is_an_error(tmp: LocalPath) -> None:
    project = tmp / "chain.3mf"
    nested_components_project(project, box((-1, -1, -1), (1, 1, 1)))
    with pytest.raises(ThreeMFError, match=r"3D/Objects/object_1\.model has <components>: components go only one level"):
        read_project_objects(project)


def test_root_component_referencing_a_component_object_is_an_error(tmp: LocalPath) -> None:
    path = tmp / "chain.3mf"
    plain_3mf(path, box((-1, -1, -1), (1, 1, 1)))
    model = zip_entries(path)["3D/3dmodel.model"].decode()
    _replace_entry(
        path,
        "3D/3dmodel.model",
        model.replace(
            '  </object>\n </resources>\n <build><item objectid="1"/></build>',
            "  </object>\n"
            '  <object id="2" type="model"><components><component objectid="1" '
            'transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n'
            '  <object id="3" type="model"><components><component objectid="2" '
            'transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n'
            ' </resources>\n <build><item objectid="3" transform="1 0 0 0 1 0 0 0 1 10 0 5"/></build>',
        ),
    )
    with pytest.raises(ThreeMFError, match=r"object 2 has <components>: components go only one level"):
        read_project_objects(path)


# ---------------------------------------------------------------- fitting


def test_fit_mesh_centres_and_keeps_bed_contact() -> None:
    old = box((-5, -5, -5), (5, 5, 5))  # centred, placed with its bottom on z=0
    world = Affine.parse(IDENTITY_AT.format(x=100, y=100, z=5))
    new = box((20, 30, 0), (40, 34, 16))  # OpenSCAD coordinates, taller than the old one
    fitted = fit_mesh(old, new, world)
    assert close(fitted.center()[:2] + (0.0,), (0, 0, 0))
    assert math.isclose(min(world.apply(v)[2] for v in fitted.vertices), 0, abs_tol=1e-9)
    assert close(fitted.size(), (20, 4, 16))
    assert fitted.triangles == new.triangles


def test_fit_mesh_keeps_bed_contact_when_rotated() -> None:
    old = box((-5, -2, -3), (5, 2, 3))
    world = Affine.parse(ROT_X_90.format(x=0, y=0, z=2))  # the old part's y axis points up
    new = box((0, 0, 0), (10, 10, 6))  # taller along y -> taller in world z
    fitted = fit_mesh(old, new, world)
    assert math.isclose(min(world.apply(v)[2] for v in fitted.vertices), 0, abs_tol=1e-9)


# ---------------------------------------------------------------- swapping


def test_swap_mesh_keeps_everything_but_the_mesh(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    old = box((-38, -18.675, -28), (38, 18.675, 28))
    creality_project(project, [(old, IDENTITY_AT.format(x=130, y=130, z=28))], source_offset=(-33, 5.575, 28))
    before = zip_entries(project)
    new = box((-71, -13.1, 0), (5, 24.25, 60))  # 4 mm taller than before

    report = swap_mesh(project, new)

    after = zip_entries(project)
    assert report.objects == 1 and not report.dropped_paint
    assert list(after) == list(before)  # same entries, same order
    for name in ("Metadata/project_settings.config", "Metadata/plate_1.png", "3D/3dmodel.model", "_rels/.rels"):
        assert after[name] == before[name], name
    assert after["Metadata/project_settings.config"] == MINIMAL_SETTINGS_JSON.encode()
    settings = after["Metadata/model_settings.config"].decode()
    assert 'key="source_offset_z" value="30"' in settings
    assert 'key="source_offset_x" value="-33"' in settings

    (obj,) = read_project_objects(project)
    assert close(obj.mesh.size(), (76, 37.35, 60))
    assert close(obj.mesh.center()[:2] + (0.0,), (0, 0, 0))
    assert math.isclose(min(obj.world.apply(v)[2] for v in obj.mesh.vertices), 0, abs_tol=1e-6)


def test_swap_of_agreeing_copies(tmp: LocalPath) -> None:
    part, new = box((-1, -1, -1), (1, 1, 1)), box((0, 0, 0), (3, 3, 3))
    single, copies = tmp / "single.3mf", tmp / "copies.3mf"
    copies_project(single, part, [IDENTITY_AT.format(x=0, y=0, z=1)])
    copies_project(copies, part, [IDENTITY_AT.format(x=0, y=0, z=1), IDENTITY_AT.format(x=50, y=0, z=1)])

    report = swap_mesh(copies, new)

    assert report.objects == 2  # instances: one per placement, not per mesh file
    swap_mesh(single, new)
    assert zip_entries(copies)["3D/Objects/object_1.model"] == zip_entries(single)["3D/Objects/object_1.model"]
    objects = read_project_objects(copies)
    assert all(math.isclose(min(o.world.apply(v)[2] for v in o.mesh.vertices), 0, abs_tol=1e-6) for o in objects)
    assert close(read_mesh(copies).size(), (3, 3, 3))


def test_swap_of_agreeing_components(tmp: LocalPath) -> None:
    part, new = box((-1, -1, -1), (1, 1, 1)), box((0, 0, 0), (3, 3, 3))
    single, shared = tmp / "single.3mf", tmp / "shared.3mf"
    shared_child_project(single, part, [IDENTITY_AT.format(x=0, y=0, z=1)])
    shared_child_project(shared, part, [IDENTITY_AT.format(x=0, y=0, z=1), IDENTITY_AT.format(x=50, y=0, z=1)])

    report = swap_mesh(shared, new)

    assert report.objects == 2  # instances: one per component placement
    swap_mesh(single, new)
    assert zip_entries(shared)["3D/Objects/object_1.model"] == zip_entries(single)["3D/Objects/object_1.model"]


def test_swap_rejects_copies_at_different_heights(tmp: LocalPath) -> None:
    project = tmp / "stacked.3mf"
    multi_item_project(
        project,
        box((-1, -1, -1), (1, 1, 1)),
        [IDENTITY_AT.format(x=0, y=0, z=1), IDENTITY_AT.format(x=50, y=0, z=51)],
    )
    before = zip_entries(project)
    with pytest.raises(ThreeMFError, match="differ by more than an XY shift"):
        swap_mesh(project, box((0, 0, 0), (3, 3, 3)))
    assert zip_entries(project) == before


def test_swap_rejects_copies_with_different_rotations(tmp: LocalPath) -> None:
    project = tmp / "rotated.3mf"
    shared_child_project(
        project,
        box((-1, -1, -1), (1, 1, 1)),
        [IDENTITY_AT.format(x=0, y=0, z=1), ROT_X_90.format(x=50, y=0, z=1)],
    )
    before = zip_entries(project)
    with pytest.raises(ThreeMFError, match="differ by more than an XY shift"):
        swap_mesh(project, box((0, 0, 0), (3, 3, 3)))
    assert zip_entries(project) == before


def test_swap_of_nested_components_is_an_error(tmp: LocalPath) -> None:
    project = tmp / "chain.3mf"
    nested_components_project(project, box((-1, -1, -1), (1, 1, 1)))
    before = zip_entries(project)
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(project))}: .*components go only one level"):
        swap_mesh(project, box((0, 0, 0), (2, 2, 2)))
    assert zip_entries(project) == before


def test_swap_refuses_a_cut_part(tmp: LocalPath) -> None:
    """A part cut in two in the slicer: two mesh objects of one size, one stacked on the other.
    Before, the new mesh landed whole in both halves."""
    project, new = tmp / "cut.3mf", tmp / "new.3mf"
    lower, upper = box((-5, -5, -14), (5, 5, 0)), box((-5, -5, 0), (5, 5, 14))  # same size, different meshes
    creality_project(project, [(lower, IDENTITY_AT.format(x=0, y=0, z=14)), (upper, IDENTITY_AT.format(x=0, y=0, z=14))])
    new_mesh = box((0, 0, 0), (10, 10, 28))
    plain_3mf(new, new_mesh)
    before = zip_entries(project)
    expected = (
        rf"^{re.escape(str(project))}: holds 2 mesh objects \(object 1 in 3D/Objects/object_1\.model, "
        r"object 2 in 3D/Objects/object_2\.model\), not one part: was it cut"
    )
    with pytest.raises(ThreeMFError, match=expected):
        swap_mesh(project, new_mesh)
    assert zip_entries(project) == before
    with pytest.raises(ThreeMFError, match=expected):
        put_3mf(new, project)
    assert zip_entries(project) == before


def test_swap_reports_dropped_paint(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))], paint=True)
    assert swap_mesh(project, box((0, 0, 0), (2, 2, 2))).dropped_paint


# ---------------------------------------------------------------- splicing (anchored by the parse)

# The output of the regex splicer these tests replaced, captured before its deletion: the span
# splice must reproduce it byte for byte.
GOLDEN_PROJECT_MODEL = """\
<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">
 <resources>
  <object id="1" type="model">
   <mesh>
    <vertices>
     <vertex x="-38" y="-18.675" z="-28"/>
     <vertex x="38" y="-18.675" z="-28"/>
     <vertex x="-38" y="18.675" z="-28"/>
     <vertex x="38" y="18.675" z="-28"/>
     <vertex x="-38" y="-18.675" z="32"/>
     <vertex x="38" y="-18.675" z="32"/>
     <vertex x="-38" y="18.675" z="32"/>
     <vertex x="38" y="18.675" z="32"/>
    </vertices>
    <triangles>
     <triangle v1="0" v2="2" v3="1"/>
     <triangle v1="1" v2="2" v3="3"/>
     <triangle v1="4" v2="5" v3="6"/>
     <triangle v1="5" v2="7" v3="6"/>
     <triangle v1="0" v2="1" v3="4"/>
     <triangle v1="1" v2="5" v3="4"/>
     <triangle v1="2" v2="6" v3="3"/>
     <triangle v1="3" v2="6" v3="7"/>
     <triangle v1="0" v2="4" v3="2"/>
     <triangle v1="2" v2="4" v3="6"/>
     <triangle v1="1" v2="3" v3="5"/>
     <triangle v1="3" v2="7" v3="5"/>
    </triangles>
   </mesh>
  </object>
 </resources>
 <build/>
</model>
"""
GOLDEN_MODEL_SETTINGS = (
    '<?xml version="1.0" encoding="UTF-8"?>\n<config><object id="101"><part id="1">'
    '<metadata key="source_offset_x" value="-33"/><metadata key="source_offset_y" value="5.575"/>'
    '<metadata key="source_offset_z" value="30"/></part></object></config>'
)
GOLDEN_PLAIN_MODEL = """\
<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">
 <resources>
  <object id="1" type="model">
   <mesh>
    <vertices>
     <vertex x="-1.5" y="0.5" z="0"/>
     <vertex x="1.5" y="0.5" z="0"/>
     <vertex x="-1.5" y="3.5" z="0"/>
     <vertex x="1.5" y="3.5" z="0"/>
     <vertex x="-1.5" y="0.5" z="3"/>
     <vertex x="1.5" y="0.5" z="3"/>
     <vertex x="-1.5" y="3.5" z="3"/>
     <vertex x="1.5" y="3.5" z="3"/>
    </vertices>
    <triangles>
     <triangle v1="0" v2="2" v3="1"/>
     <triangle v1="1" v2="2" v3="3"/>
     <triangle v1="4" v2="5" v3="6"/>
     <triangle v1="5" v2="7" v3="6"/>
     <triangle v1="0" v2="1" v3="4"/>
     <triangle v1="1" v2="5" v3="4"/>
     <triangle v1="2" v2="6" v3="3"/>
     <triangle v1="3" v2="6" v3="7"/>
     <triangle v1="0" v2="4" v3="2"/>
     <triangle v1="2" v2="4" v3="6"/>
     <triangle v1="1" v2="3" v3="5"/>
     <triangle v1="3" v2="7" v3="5"/>
    </triangles>
   </mesh>
  </object>
 </resources>
 <build><item objectid="1"/></build>
</model>
"""


def test_swap_output_is_byte_identical_to_the_regex_splicer(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    old = box((-38, -18.675, -28), (38, 18.675, 28))
    creality_project(project, [(old, IDENTITY_AT.format(x=130, y=130, z=28))], source_offset=(-33, 5.575, 28))
    swap_mesh(project, box((-71, -13.1, 0), (5, 24.25, 60)))
    assert zip_entries(project)["3D/Objects/object_1.model"].decode() == GOLDEN_PROJECT_MODEL
    assert zip_entries(project)["Metadata/model_settings.config"].decode() == GOLDEN_MODEL_SETTINGS

    plain = tmp / "plain.3mf"
    plain_3mf(plain, box((-1, 0, 0), (1, 4, 6)))
    swap_mesh(plain, box((0, 0, 0), (3, 3, 3)))
    assert zip_entries(plain)["3D/3dmodel.model"].decode() == GOLDEN_PLAIN_MODEL


def test_swap_splices_the_compact_dialect_it_never_writes(tmp: LocalPath) -> None:
    path = tmp / "compact.3mf"
    compact_3mf(path, box((-1, -1, -1), (1, 1, 1)))

    assert swap_mesh(path, box((0, 0, 0), (3, 3, 3))).objects == 1

    model = zip_entries(path)["3D/3dmodel.model"].decode()
    assert model.startswith(
        f'<?xml version="1.0" encoding="UTF-8"?><model xmlns="{CORE_NS}">'
        '<resources><object id="1" type="model">'
    )  # everything before the mesh is untouched...
    assert model.endswith("</object></resources><build><item objectid='1'/></build></model>")  # ...and after it
    assert close(read_mesh(path).size(), (3, 3, 3))  # the new mesh is in, and the file still parses


def test_swap_splices_single_quoted_attributes(tmp: LocalPath) -> None:
    path = tmp / "quoted.3mf"
    object_xml = mesh_xml(box((-1, -1, -1), (1, 1, 1))).replace('"', "'")  # the id the old regex never matched
    plain_3mf_text(path, MODEL_HEAD + object_xml + ' </resources>\n <build><item objectid="1"/></build>\n</model>\n')

    assert swap_mesh(path, box((0, 0, 0), (3, 3, 3))).objects == 1
    assert close(read_mesh(path).size(), (3, 3, 3))


def test_swap_splices_only_core_namespace_objects(tmp: LocalPath) -> None:
    alien = (
        '  <object xmlns="http://example.com/not-3mf" id="1" type="model"><mesh><vertices>'
        '<vertex x="9" y="9" z="9"/><vertex x="10" y="9" z="9"/><vertex x="9" y="10" z="9"/>'
        "</vertices><triangles><triangle v1=\"0\" v2=\"1\" v3=\"2\"/></triangles></mesh></object>\n"
    )
    path = tmp / "alien.3mf"
    plain_3mf_text(
        path, MODEL_HEAD + alien + mesh_xml(box((-1, -1, -1), (1, 1, 1))) + ' </resources>\n <build><item objectid="1"/></build>\n</model>\n'
    )

    swap_mesh(path, box((0, 0, 0), (3, 3, 3)))

    model = zip_entries(path)["3D/3dmodel.model"].decode()
    assert '<vertex x="9" y="9" z="9"/>' in model  # the alien object, earlier with the same id, is untouched
    (obj,) = read_project_objects(path)  # and the core object's mesh is the new one
    assert close(obj.mesh.size(), (3, 3, 3))


def test_swap_refuses_two_objects_of_one_model_file(tmp: LocalPath) -> None:
    path = tmp / "two.3mf"
    part = box((-1, -1, -1), (1, 1, 1))
    plain_3mf_text(
        path,
        MODEL_HEAD + mesh_xml(part, "1") + mesh_xml(part, "2")
        + ' </resources>\n <build><item objectid="1"/><item objectid="2"/></build>\n</model>\n',
    )

    before = zip_entries(path)
    with pytest.raises(ThreeMFError, match=r"holds 2 mesh objects \(object 1 in 3D/3dmodel\.model, object 2 in 3D/3dmodel\.model\)"):
        swap_mesh(path, box((0, 0, 0), (3, 3, 3)))  # identical meshes, but two objects: not one part
    assert zip_entries(path) == before


def test_put_3mf_copies_plain_and_swaps_projects(tmp: LocalPath) -> None:
    new = tmp / "new.3mf"
    plain_3mf(new, box((0, 0, 0), (4, 4, 4)))

    plain_dst = tmp / "plain.3mf"
    plain_3mf(plain_dst, box((0, 0, 0), (1, 1, 1)))
    assert put_3mf(new, plain_dst) is None  # plain dst: written as a fresh copy
    assert plain_dst.read(mode="rb") == new.read(mode="rb")

    assert put_3mf(new, tmp / "fresh.3mf") is None

    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    report = put_3mf(new, project)
    assert report is not None
    assert report.objects == 1 and not report.dropped_paint
    assert report.old_size is not None and close(report.old_size, (2, 2, 2)) and close(report.new_size, (4, 4, 4))
    assert is_slicer_project(project)  # settings kept: it is still a slicer project
    assert close(read_mesh(project).size(), (4, 4, 4))

    painted = tmp / "painted.3mf"
    creality_project(painted, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))], paint=True)
    paint_report = put_3mf(new, painted)
    assert paint_report is not None and paint_report.dropped_paint


def test_put_3mf_fresh_copies_a_prusa_style_project(tmp: LocalPath) -> None:
    """Fail-safe routing: detection is one rule — Metadata/project_settings.config — so a
    Prusa-style project, whose settings sit in Metadata/Slic3r_PE.config, is not a slicer project
    here: put_3mf replaces it with a fresh copy instead of swapping only its mesh, which would
    leave a half-supported file behind."""
    new = tmp / "new.3mf"
    plain_3mf(new, box((0, 0, 0), (4, 4, 4)))
    dst = tmp / "prusa.3mf"
    plain_3mf(dst, box((-1, -1, -1), (1, 1, 1)))
    _replace_entry(dst, "Metadata/Slic3r_PE.config", "; generated by PrusaSlicer\n")

    assert put_3mf(new, dst) is None

    assert dst.read(mode="rb") == new.read(mode="rb")
    assert not is_slicer_project(dst)


def test_put_3mf_reads_dst_once(tmp: LocalPath, monkeypatch: pytest.MonkeyPatch) -> None:
    """One detection, one dst read per write: put_3mf swaps the package its slicer detection
    already read, where the old code read dst once to detect and swap_mesh read it again."""
    new = tmp / "new.3mf"
    plain_3mf(new, box((0, 0, 0), (2, 2, 2)))
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])

    reads: list[StrPath] = []

    def counting(path: StrPath) -> Package:
        reads.append(path)
        return read_package(path)

    monkeypatch.setattr("lib3mf_slicer_settings.threemf.read_package", counting)

    report = put_3mf(new, project)
    assert report is not None and report.objects == 1
    assert [p for p in reads if p == project] == [project]  # dst: exactly one read


# ---------------------------------------------------------------- not a zip


def _junk(tmp: LocalPath) -> LocalPath:
    path = tmp / "junk.3mf"
    path.write(b"not a zip at all", mode="wb")
    return path


def test_non_zip_is_not_a_slicer_project(tmp: LocalPath) -> None:
    assert not is_slicer_project(_junk(tmp))


@pytest.mark.parametrize(
    "call",
    [read_mesh, scrub_paths, private_paths, lambda p: swap_mesh(p, box((0, 0, 0), (1, 1, 1)))],
    ids=["read_mesh", "scrub_paths", "private_paths", "swap_mesh"],
)
def test_non_zip_is_a_threemf_error(tmp: LocalPath, call: Callable[[LocalPath], object]) -> None:
    path = _junk(tmp)
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: not a zip"):
        call(path)
    assert path.read(mode="rb") == b"not a zip at all"


def test_put_3mf_refuses_to_overwrite_a_non_zip(tmp: LocalPath) -> None:
    new = tmp / "new.3mf"
    plain_3mf(new, box((0, 0, 0), (4, 4, 4)))
    dst = _junk(tmp)
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(dst))}: not a zip"):
        put_3mf(new, dst)
    assert dst.read(mode="rb") == b"not a zip at all"


# ---------------------------------------------------------------- corrupt files


def _replace_entry(path: LocalPath, name: str, data: str | bytes) -> None:
    """The 3MF `path` rewritten with entry `name`'s content replaced (a str as UTF-8)."""
    content = data.encode("utf-8") if isinstance(data, str) else data
    write_zip(path, {**zip_entries(path), name: content})


@pytest.mark.parametrize("name", ["3D/3dmodel.model", "3D/Objects/object_1.model"])
def test_malformed_xml_is_a_threemf_error(tmp: LocalPath, name: str) -> None:
    path = tmp / "proj.3mf"
    creality_project(path, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    _replace_entry(path, name, "<not XML at all")
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: {re.escape(name)} is not valid XML"):
        read_mesh(path)


def test_missing_root_model_is_a_threemf_error(tmp: LocalPath) -> None:
    path = tmp / "proj.3mf"
    creality_project(path, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    entries: dict[str, str | bytes] = {name: data for name, data in zip_entries(path).items() if name != "3D/3dmodel.model"}
    write_zip(path, entries)
    with pytest.raises(ThreeMFError, match=r"no 3D/3dmodel\.model entry \(the root model\)"):
        read_mesh(path)


def test_component_naming_a_missing_model_is_a_threemf_error(tmp: LocalPath) -> None:
    path = tmp / "proj.3mf"
    creality_project(path, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    entries: dict[str, str | bytes] = {name: data for name, data in zip_entries(path).items() if name != "3D/Objects/object_1.model"}
    write_zip(path, entries)
    with pytest.raises(ThreeMFError, match=r"no 3D/Objects/object_1\.model entry \(a component of the root model\)"):
        read_mesh(path)


def test_build_item_naming_a_missing_object_is_a_threemf_error(tmp: LocalPath) -> None:
    path = tmp / "item.3mf"
    plain_3mf_text(
        path,
        MODEL_HEAD + mesh_xml(box((-1, -1, -1), (1, 1, 1))) + ' </resources>\n <build><item objectid="9"/></build>\n</model>\n',
    )
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: object 9 in 3D/3dmodel\.model is not found"):
        read_mesh(path)


def test_component_naming_a_missing_object_is_a_threemf_error(tmp: LocalPath) -> None:
    path = tmp / "proj.3mf"
    creality_project(path, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    model = zip_entries(path)["3D/3dmodel.model"].decode()
    _replace_entry(path, "3D/3dmodel.model", model.replace('objectid="1"', 'objectid="9"'))
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: object 9 in 3D/Objects/object_1\.model is not found"):
        read_mesh(path)


def test_placed_object_without_a_mesh_is_a_threemf_error(tmp: LocalPath) -> None:
    path = tmp / "empty.3mf"
    plain_3mf_text(path, MODEL_HEAD + '  <object id="1" type="model"/>\n </resources>\n <build><item objectid="1"/></build>\n</model>\n')
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: object 1 in 3D/3dmodel\.model has no <mesh> or <components>"):
        read_mesh(path)


def test_bad_transform_numbers_is_a_threemf_error(tmp: LocalPath) -> None:
    path = tmp / "proj.3mf"
    creality_project(path, [(box((-1, -1, -1), (1, 1, 1)), "1 0 0 0 1 0 0 0 1 ten eleven twelve")])
    with pytest.raises(ThreeMFError, match="bad transform"):
        read_mesh(path)


def test_ascii_stl_with_non_number_vertices_is_a_threemf_error(tmp: LocalPath) -> None:
    (tmp / "garbage.stl").write(
        "solid x\nfacet normal 0 0 1\nouter loop\nvertex a b c\nendloop\nendfacet\nendsolid x\n",
        encoding="utf-8",
    )
    with pytest.raises(ThreeMFError, match="a vertex of the ASCII STL is not a number"):
        read_mesh(tmp / "garbage.stl")


def test_ascii_stl_with_leftover_vertices_is_a_threemf_error(tmp: LocalPath) -> None:
    (tmp / "a.stl").write(
        "solid x\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 1 0 0\nvertex 0 1 0\nvertex 9 9 9\n"
        "endloop\nendfacet\nendsolid x\n",
        encoding="utf-8",
    )
    with pytest.raises(ThreeMFError, match="the ASCII STL has 4 vertices, not a multiple of 3"):
        read_mesh(tmp / "a.stl")  # the trailing vertex is not silently dropped


def _plain_3mf_object(path: LocalPath, object_xml: str) -> None:
    """A plain 3MF whose root model holds `object_xml` (an <object> element), placed by a build
    item: for the malformed-geometry cases, edited out of mesh_xml's output."""
    plain_3mf_text(path, MODEL_HEAD + object_xml + ' </resources>\n <build><item objectid="1"/></build>\n</model>\n')


def _broken_object(path: LocalPath, edit: tuple[str, str]) -> LocalPath:
    """A plain 3MF of a box whose object XML has `edit` (old, new) applied: each
    malformed-geometry case is one string edit away from a sound one."""
    object_xml = mesh_xml(box((-1, -1, -1), (1, 1, 1))).replace(edit[0], edit[1], 1)
    _plain_3mf_object(path, object_xml)
    return path


def test_vertex_without_a_coordinate_is_a_threemf_error(tmp: LocalPath) -> None:
    path = _broken_object(tmp / "no-x.3mf", (' x="-1"', ""))
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: object 1 in 3D/3dmodel\.model has a <vertex> without x"):
        read_mesh(path)


def test_vertex_with_a_non_number_coordinate_is_a_threemf_error(tmp: LocalPath) -> None:
    path = _broken_object(tmp / "ten.3mf", ('x="-1"', 'x="ten"'))
    with pytest.raises(ThreeMFError, match=r"object 1 in 3D/3dmodel\.model has a <vertex> with x='ten', not a number"):
        read_mesh(path)


def test_triangle_without_an_index_is_a_threemf_error(tmp: LocalPath) -> None:
    path = _broken_object(tmp / "no-v1.3mf", (' v1="0"', ""))
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: object 1 in 3D/3dmodel\.model has a <triangle> without v1"):
        read_mesh(path)


def test_triangle_with_a_non_integer_index_is_a_threemf_error(tmp: LocalPath) -> None:
    path = _broken_object(tmp / "half.3mf", ('v1="0"', 'v1="2.5"'))
    with pytest.raises(ThreeMFError, match=r"object 1 in 3D/3dmodel\.model has a <triangle> with v1='2\.5', not an integer"):
        read_mesh(path)


@pytest.mark.parametrize("index", ["8", "-1"])
def test_triangle_index_out_of_range_is_a_threemf_error(tmp: LocalPath, index: str) -> None:
    path = _broken_object(tmp / "range.3mf", ('v1="0"', f'v1="{index}"'))
    with pytest.raises(
        ThreeMFError,
        match=rf"object 1 in 3D/3dmodel\.model has a <triangle> with index {re.escape(index)}, "
        r"out of range \(the object has 8 vertices\)",
    ):
        read_mesh(path)


def test_object_without_an_id_is_a_threemf_error(tmp: LocalPath) -> None:
    path = _broken_object(tmp / "no-id.3mf", ('id="1" ', ""))
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: an <object> in 3D/3dmodel\.model has no id"):
        read_mesh(path)


def _utf16_model(project: LocalPath) -> None:
    """Rewrites object_1's model file as UTF-16: still XML, but not UTF-8 text."""
    model = zip_entries(project)["3D/Objects/object_1.model"].decode()
    _replace_entry(project, "3D/Objects/object_1.model", model.replace('encoding="UTF-8"', 'encoding="UTF-16"').encode("utf-16"))


def test_swap_mesh_of_a_non_utf8_model_file_is_a_threemf_error(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    _utf16_model(project)
    before = zip_entries(project)
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(project))}: 3D/Objects/object_1\.model is not valid UTF-8"):
        swap_mesh(project, box((0, 0, 0), (2, 2, 2)))
    assert zip_entries(project) == before


def _undecodable_settings_project(tmp: LocalPath) -> LocalPath:
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    _replace_entry(project, "Metadata/model_settings.config", b'<config>\xff</config>')
    return project


def test_swap_mesh_of_undecodable_model_settings_is_a_threemf_error(tmp: LocalPath) -> None:
    project = _undecodable_settings_project(tmp)
    before = zip_entries(project)
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(project))}: Metadata/model_settings\.config is not valid UTF-8"):
        swap_mesh(project, box((0, 0, 0), (2, 2, 2)))
    assert zip_entries(project) == before


def test_scrub_paths_skips_what_it_cannot_decode(tmp: LocalPath) -> None:
    """Symmetric leniency: an entry that is not UTF-8 text is invisible to private_paths, and the
    scrub skips it the same way (swap_mesh still refuses an undecodable model_settings.config —
    it must rewrite that one — which is the test above)."""
    project = _undecodable_settings_project(tmp)
    before = zip_entries(project)
    assert private_paths(project) == []  # private_paths skips what it can't decode, as designed
    assert scrub_paths(project) == 0  # and so does the scrub: nothing it can read, nothing cut
    assert zip_entries(project) == before


def test_swap_mesh_names_the_project_in_corrupt_xml_errors(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    _replace_entry(project, "3D/3dmodel.model", "<not XML at all")
    before = zip_entries(project)
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(project))}: 3D/3dmodel\.model is not valid XML"):
        swap_mesh(project, box((0, 0, 0), (2, 2, 2)))
    assert zip_entries(project) == before


def test_missing_3mf_is_a_threemf_error(tmp: LocalPath) -> None:
    path = tmp / "missing.3mf"
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: can't read"):
        read_project_objects(path)


# ---------------------------------------------------------------- private paths

MAC_SOURCE = "/Users/someone/Private Folder/Sub/part.3mf"


@pytest.mark.parametrize(
    "source", [MAC_SOURCE, "/home/someone/x/part.3mf", "C:\\Users\\someone\\x\\part.3mf"]
)
def test_scrub_paths_keeps_only_the_file_name(tmp: LocalPath, source: str) -> None:
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))], source_file=source)
    before = zip_entries(project)
    assert private_paths(project) == [f"Metadata/model_settings.config: {source}"]

    assert scrub_paths(project) == 1

    after = zip_entries(project)
    assert private_paths(project) == []
    assert list(after) == list(before)
    assert all(after[n] == before[n] for n in before if n != "Metadata/model_settings.config")
    assert 'key="source_file" value="part.3mf"' in after["Metadata/model_settings.config"].decode()


def test_scrub_paths_leaves_clean_files_untouched(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))], source_file="part.3mf")
    plain = tmp / "plain.3mf"
    plain_3mf(plain, box((0, 0, 0), (1, 1, 1)))
    stamps = {p: p.stat().st_mtime_ns for p in (project, plain)}
    assert scrub_paths(project) == 0 and scrub_paths(plain) == 0
    assert {p: p.stat().st_mtime_ns for p in (project, plain)} == stamps


def test_scrub_paths_cuts_paths_wherever_they_sit(tmp: LocalPath) -> None:
    """The write side mirrors the read side: private_paths scans every text entry of the package,
    so a path in Slic3r_PE.config or a custom entry is reported — and scrubbed, so the
    scrub-then-assert-private_paths-empty workflow holds wherever the paths sit. An entry that is
    not UTF-8 text is skipped by both: invisible to the one, untouched by the other."""
    project = tmp / "proj.3mf"
    creality_project(
        project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))], source_offset=(1.5, 2.5, 3.5)
    )
    _replace_entry(project, "Metadata/Slic3r_PE.config", f"; generated by PrusaSlicer\nsource_file = {MAC_SOURCE}\n")
    _replace_entry(project, "Metadata/notes.txt", f"imported from {MAC_SOURCE}\n")
    _replace_entry(project, "Metadata/compiled.bin", f"{MAC_SOURCE} \xff\xfe (not UTF-8)".encode("latin-1"))
    before = zip_entries(project)

    assert private_paths(project) == [
        f"Metadata/Slic3r_PE.config: {MAC_SOURCE}",
        f"Metadata/notes.txt: {MAC_SOURCE}",
    ]

    assert scrub_paths(project) == 2

    after = zip_entries(project)
    assert private_paths(project) == []
    assert list(after) == list(before)  # every entry kept, in order, the undecodable one included
    assert all(after[n] == before[n] for n in before if n not in ("Metadata/Slic3r_PE.config", "Metadata/notes.txt"))
    assert after["Metadata/Slic3r_PE.config"].decode() == "; generated by PrusaSlicer\nsource_file = part.3mf\n"
    assert after["Metadata/notes.txt"].decode() == "imported from part.3mf\n"
    settings = after["Metadata/model_settings.config"].decode()  # source_offset_* untouched by the scrub
    assert 'key="source_offset_x" value="1.5"' in settings and 'key="source_offset_z" value="3.5"' in settings


def test_scrub_paths_leaves_relative_source_files_alone(tmp: LocalPath) -> None:
    """The mirror cuts both ways: a path private_paths cannot see — no home folder, no drive
    letter — is not one the scrub rewrites, where the old source_file-only scrub cut it anyway."""
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))], source_file="imports/part.3mf")
    before = zip_entries(project)
    assert private_paths(project) == []
    assert scrub_paths(project) == 0
    assert zip_entries(project) == before


@pytest.mark.parametrize(
    "source", ["/etc/creality_cache/part.3mf", "E:/parts/part.3mf", "\\\\fileserver\\share\\part.3mf"]
)
def test_scrub_paths_cuts_absolute_paths_outside_the_home_folders(tmp: LocalPath, source: str) -> None:
    """The old regex matched only home folders and backslash drives; plumbum's is_absolute()
    decides now, so any absolute path counts on both sides — /etc as much as /Users, and a
    forward-slash drive (E:/), which the old grammar never matched."""
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))], source_file=source)
    assert private_paths(project) == [f"Metadata/model_settings.config: {source}"]

    assert scrub_paths(project) == 1

    assert private_paths(project) == []
    assert 'key="source_file" value="part.3mf"' in zip_entries(project)["Metadata/model_settings.config"].decode()


def test_scrub_paths_leaves_the_3mfs_own_part_names_alone(tmp: LocalPath) -> None:
    """A part name (a `Target` or `p:path` value, like /3D/3dmodel.model) starts like an absolute
    path but names an entry of the zip, not a file: neither side of the private-path check treats
    it as one, or every 3MF's rels and component paths would be cut."""
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    _replace_entry(project, "Metadata/notes.txt", "swap /3D/3dmodel.model, keep /Metadata/plate_1.png\n")
    before = zip_entries(project)
    assert private_paths(project) == []
    assert scrub_paths(project) == 0
    assert zip_entries(project) == before


GCODE_SETTINGS: dict[str, object] = {
    "change_filament_gcode": "M620 S[next_extruder]A\nG1 E23.7 F{flush_volumetric_speeds[previous_extruder]/2.4053*60}\n"
    "G1 E{90 * 0.02} F60\nG1 E{90 * 0.18} F{filament_max_volumetric_speed[initial_extruder]/2.4053*60}\n",
    "layer_change_gcode": "\n;===== wipe nozzle =====\nM991 S0 P{layer_num} ;notify layer change\nM73 L{layer_num}/[total_layer_count]\n",
    "machine_end_gcode": "{if max_layer_z < 100}\nG0 Z{max_layer_z + 0.8} F900\n{endif}\n\n"
    "G1 X135 E.3742  F{outer_wall_volumetric_speed/(0.3*0.5)/4*60}\nG1 E{(a)/2*(b)/3}\n",
    "volumetric_speed_coefficients": "0,0\n0.2,0.4444\n0.4,0.6145\n10,1",
    "filament_start_gcode": ["; filament start gcode\n\n\nM106 P3 S180\n", "\n"],
}


def test_scrub_paths_leaves_gcode_and_tables_alone(tmp: LocalPath) -> None:
    """A slicer's project_settings.config is JSON full of G-code and lookup tables: division
    ({speed/2.4053*60}, /[total_layer_count]) and, in the raw text, newlines written backslash +
    n — before numbers (\\n0.2,0.4444) and G-code alike. None of it is a path: neither side
    reports it, and the scrub leaves the file byte-identical (cutting them would corrupt the
    printer's G-code)."""
    project = tmp / "proj.3mf"
    creality_project(
        project,
        [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))],
        settings=json.dumps(GCODE_SETTINGS, indent=4),
    )
    before = zip_entries(project)
    assert private_paths(project) == []
    assert scrub_paths(project) == 0
    assert zip_entries(project) == before


def test_scrub_paths_cuts_paths_in_json_string_values(tmp: LocalPath) -> None:
    """In JSON, paths are read from the decoded string values — a Windows path's backslashes are
    doubled in the raw text — and reported as they decode. The scrub re-encodes only the strings
    that held a path; every other value keeps its bytes."""
    project = tmp / "proj.3mf"
    windows = "C:\\Users\\someone\\x\\part.3mf"
    settings = {
        **GCODE_SETTINGS,
        "printer_notes": f"; G-code\nimported from {windows}\nM400",
        "filament_settings_id": [f"{MAC_SOURCE}"],
    }
    creality_project(
        project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))], settings=json.dumps(settings, indent=4)
    )
    assert private_paths(project) == [
        f"Metadata/project_settings.config: {MAC_SOURCE}",
        f"Metadata/project_settings.config: {windows}",
    ]

    assert scrub_paths(project) == 2

    assert private_paths(project) == []
    scrubbed = {**settings, "printer_notes": "; G-code\nimported from part.3mf\nM400", "filament_settings_id": ["part.3mf"]}
    assert zip_entries(project)["Metadata/project_settings.config"].decode() == json.dumps(scrubbed, indent=4)


def test_scrub_paths_leaves_escaped_html_alone(tmp: LocalPath) -> None:
    """A model's description is HTML escaped twice over (&amp;lt;/a&amp;gt;): its closing tags
    start with a '/' after a ';', but '/a&amp' has no path shape."""
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    _replace_entry(
        project,
        "Metadata/notes.txt",
        "&amp;lt;li&amp;gt;Channels: &amp;lt;a href=&amp;#34;x&amp;#34;&amp;gt;here&amp;lt;/a&amp;gt;"
        "&amp;lt;/li&amp;gt;&amp;lt;/ul&amp;gt;&amp;lt;p&amp;gt;&amp;lt;strong&amp;gt;22 mm&amp;lt;/strong&amp;gt;&amp;lt;/p&amp;gt;\n",
    )
    before = zip_entries(project)
    assert private_paths(project) == []
    assert scrub_paths(project) == 0
    assert zip_entries(project) == before


def test_swap_mesh_scrubs_source_paths(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))], source_file=MAC_SOURCE)
    swap_mesh(project, box((0, 0, 0), (2, 2, 2)))
    assert private_paths(project) == []


def test_swap_mesh_scrubs_paths_wherever_they_sit(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    _replace_entry(project, "Metadata/Slic3r_PE.config", f"source_file = {MAC_SOURCE}\n")

    swap_mesh(project, box((0, 0, 0), (2, 2, 2)))

    # an entry the swap itself never rewrites is scrubbed all the same: it joins the write, and
    # model_settings.config still gets its source_offset_* on top of any scrubbing
    assert private_paths(project) == []
    assert zip_entries(project)["Metadata/Slic3r_PE.config"].decode() == "source_file = part.3mf\n"
    assert 'key="source_offset_z" value="1"' in zip_entries(project)["Metadata/model_settings.config"].decode()


def test_swap_mesh_without_scrub_keeps_source_paths(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))], source_file=MAC_SOURCE)
    swap_mesh(project, box((0, 0, 0), (2, 2, 2)), scrub=False)
    assert private_paths(project) == [f"Metadata/model_settings.config: {MAC_SOURCE}"]
    assert 'key="source_offset_z" value="1"' in zip_entries(project)["Metadata/model_settings.config"].decode()
    assert close(read_mesh(project).size(), (2, 2, 2))


def test_accepts_pathlib_and_str_paths(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(Path(project), [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    binary_stl(str(tmp / "n.stl"), box((0, 0, 0), (2, 2, 2)))
    assert is_slicer_project(Path(project)) and is_slicer_project(str(project))
    assert swap_mesh(Path(project), read_mesh(Path(tmp / "n.stl"))).objects == 1


# ---------------------------------------------------------------- per-triangle colours

# Two whole triangles of filament 4 (object 4 of a Creality Print 7.3 multi-colour project), and a
# triangle split three ways in several colours (the example of OrcaSlicer's colour import).
WHOLE_FILAMENT_4 = "1C"
SUBDIVIDED = "1C0C2C0C1C13"


@pytest.mark.parametrize(
    ("filament", "code"),
    [(1, "4"), (2, "8"), (3, "0C"), (4, "1C"), (5, "2C"), (16, "DC"), (17, "EC"), (18, "0FC"), (32, "EFC")],
)
def test_paint_color_code(filament: int, code: str) -> None:
    assert paint_color_code(filament) == code


@pytest.mark.parametrize("filament", [0, -1, MAX_FILAMENT + 1, True])
def test_paint_color_code_out_of_range(filament: int) -> None:
    with pytest.raises(ThreeMFError, match="not a whole number"):
        paint_color_code(filament)


def test_mesh_colors_are_validated() -> None:
    b = box((0, 0, 0), (1, 1, 1))
    assert Mesh(b.vertices, b.triangles).colors is None
    with pytest.raises(ThreeMFError, match="12 triangles but 11 colors"):
        Mesh(b.vertices, b.triangles, [1] * 11)
    with pytest.raises(ThreeMFError, match="color 33 of triangle 5"):
        Mesh(b.vertices, b.triangles, [1] * 5 + [33] + [1] * 6)
    with pytest.raises(ThreeMFError, match="color -1 of triangle 0"):
        Mesh(b.vertices, b.triangles, [-1] + [1] * 11)


def test_fit_mesh_keeps_colors() -> None:
    old = box((-1, -1, -1), (1, 1, 1))
    b = box((10, 10, 10), (12, 13, 14))
    colors = list(range(12))
    fitted = fit_mesh(old, Mesh(b.vertices, b.triangles, colors), Affine.parse(IDENTITY_AT.format(x=0, y=0, z=1)))
    assert fitted.colors == colors and fitted.triangles == b.triangles


def test_swap_writes_colors_as_paint_color(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    b = box((5, 5, 5), (7, 8, 9))  # moved by the swap: the colours follow the triangles
    colors = [0, 0, 4, 1, 2, 0, 0, 0, 0, 3, 18, 0]
    report = swap_mesh(project, Mesh(b.vertices, b.triangles, colors))
    assert not report.dropped_paint

    (name,) = [n for n in zip_entries(project) if n.startswith("3D/Objects/")]
    model = ET.fromstring(zip_entries(project)[name])
    tris = list(model.iter(f"{{{CORE_NS}}}triangle"))
    assert [t.get("paint_color") for t in tris] == [
        None, None, "1C", "4", "8", None, None, None, None, "0C", "0FC", None
    ]
    assert [(int(t.get("v1", "")), int(t.get("v2", "")), int(t.get("v3", ""))) for t in tris] == b.triangles
    (obj,) = read_project_objects(project)  # still parses, and reads the colours back
    assert obj.painted and obj.mesh.colors == colors
    assert close(obj.mesh.size(), (2, 3, 4))


def test_swap_with_colors_over_paint_still_reports_the_dropped_paint(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))], paint=True)
    b = box((0, 0, 0), (2, 2, 2))
    assert swap_mesh(project, Mesh(b.vertices, b.triangles, [1] * 12)).dropped_paint
    assert read_mesh(project).colors == [1] * 12


def test_read_mesh_reads_whole_triangle_paint(tmp: LocalPath) -> None:
    path = tmp / "painted.3mf"
    b = box((0, 0, 0), (1, 1, 1))
    paint_color_3mf(path, b, [WHOLE_FILAMENT_4, "8", *[None] * 9, "1fc"])
    assert read_mesh(path).colors == [4, 2, *[0] * 9, 19]


def test_read_mesh_has_no_colors_without_paint_color(tmp: LocalPath) -> None:
    path = tmp / "plain.3mf"
    paint_color_3mf(path, box((0, 0, 0), (1, 1, 1)), [None] * 12)
    assert read_mesh(path).colors is None
    painted = tmp / "supports.3mf"  # support paint is not colour
    creality_project(painted, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))], paint=True)
    assert read_mesh(painted).colors is None


def test_read_mesh_has_no_colors_with_subdivided_paint(tmp: LocalPath) -> None:
    path = tmp / "subdivided.3mf"
    paint_color_3mf(path, box((0, 0, 0), (1, 1, 1)), [WHOLE_FILAMENT_4, SUBDIVIDED, *[None] * 10])
    assert read_mesh(path).colors is None


# ---------------------------------------------------------------- per-triangle seam paint


def test_mesh_seams_are_validated() -> None:
    b = box((0, 0, 0), (1, 1, 1))
    assert Mesh(b.vertices, b.triangles).seams is None
    with pytest.raises(ThreeMFError, match="12 triangles but 11 seam marks"):
        Mesh(b.vertices, b.triangles, seams=[0] * 11)
    with pytest.raises(ThreeMFError, match="seam mark 3 of triangle 2"):
        Mesh(b.vertices, b.triangles, seams=[0, 0, 3] + [0] * 9)
    with pytest.raises(ThreeMFError, match="seam mark True of triangle 0"):
        Mesh(b.vertices, b.triangles, seams=[True] + [0] * 11)


def test_swap_writes_seams_as_paint_seam(tmp: LocalPath) -> None:
    """Seam marks go out as `paint_seam` ("4" enforce, "8" block, as Creality Print 7.3 saves a
    painted seam), beside the colours, and read back."""
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    b = box((5, 5, 5), (7, 8, 9))
    colors = [1, 2] * 6
    seams = [SEAM_ENFORCE, 0, SEAM_BLOCK] + [0] * 8 + [SEAM_ENFORCE]
    world = Affine.parse(IDENTITY_AT.format(x=0, y=0, z=1))
    assert fit_mesh(b, Mesh(b.vertices, b.triangles, colors, seams), world).seams == seams
    swap_mesh(project, Mesh(b.vertices, b.triangles, colors, seams))

    (name,) = [n for n in zip_entries(project) if n.startswith("3D/Objects/")]
    tris = list(ET.fromstring(zip_entries(project)[name]).iter(f"{{{CORE_NS}}}triangle"))
    assert [t.get("paint_seam") for t in tris] == ["4", None, "8"] + [None] * 8 + ["4"]
    assert [t.get("paint_color") for t in tris] == ["4", "8"] * 6
    mesh = read_mesh(project)
    assert mesh.seams == seams and mesh.colors == colors


def test_read_mesh_has_no_seams_without_or_with_subdivided_seam_paint(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    assert read_mesh(project).seams is None
    # A triangle painted in parts, as Creality Print 7.3 saved one: seam marks can't express it.
    b = box((0, 0, 0), (1, 1, 1))
    verts = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in b.vertices)
    marks = ['"4"', '"44002400A0446300030003"'] + [None] * 10
    tris = "".join(
        f'<triangle v1="{a}" v2="{c}" v3="{d}"' + (f" paint_seam={m}" if m else "") + "/>"
        for (a, c, d), m in zip(b.triangles, marks)
    )
    obj = f'  <object id="1" type="model"><mesh><vertices>{verts}</vertices><triangles>{tris}</triangles></mesh></object>\n'
    path = tmp / "subdivided.3mf"
    plain_3mf_text(path, MODEL_HEAD + obj + ' </resources>\n <build><item objectid="1"/></build>\n</model>\n')
    assert read_mesh(path).seams is None
