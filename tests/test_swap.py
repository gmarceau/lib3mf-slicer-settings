"""Swapping one mesh into a 3MF: fit_mesh, swap_mesh, the splice, put_3mf (swap.py)."""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from plumbum.path.local import LocalPath

from lib3mf_slicer_settings._xmledit import CORE_NS
from lib3mf_slicer_settings._zip import Package, read_package
from lib3mf_slicer_settings.common import StrPath, ThreeMFError
from lib3mf_slicer_settings.mesh import Affine, Mesh, Seam
from lib3mf_slicer_settings.project import is_slicer_project, read_mesh, read_project_objects
from lib3mf_slicer_settings.swap import fit_mesh, put_3mf, swap_mesh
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
    plain_3mf,
    plain_3mf_text,
    shared_child_project,
)

from .conftest import IDENTITY_AT, ROT_X_90, close, replace_entry, undecodable_settings_project, zip_entries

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


def test_swap_of_copies_whose_heights_differ_by_rounding(tmp: LocalPath) -> None:
    """Copies 1e-7 apart in Z (transforms keep 9 significant digits) count as one placement."""
    project = tmp / "copies.3mf"
    copies_project(
        project, box((-1, -1, -1), (1, 1, 1)), [IDENTITY_AT.format(x=0, y=0, z=1), IDENTITY_AT.format(x=50, y=0, z=1.0000001)]
    )
    assert swap_mesh(project, box((0, 0, 0), (3, 3, 3))).objects == 2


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
    replace_entry(dst, "Metadata/Slic3r_PE.config", "; generated by PrusaSlicer\n")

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

    monkeypatch.setattr("lib3mf_slicer_settings.project.read_package", counting)
    monkeypatch.setattr("lib3mf_slicer_settings.swap.read_package", counting)

    report = put_3mf(new, project)
    assert report is not None and report.objects == 1
    assert [p for p in reads if p == project] == [project]  # dst: exactly one read


# ---------------------------------------------------------------- corrupt files


def _utf16_model(project: LocalPath) -> None:
    """Rewrites object_1's model file as UTF-16: still XML, but not UTF-8 text."""
    model = zip_entries(project)["3D/Objects/object_1.model"].decode()
    replace_entry(project, "3D/Objects/object_1.model", model.replace('encoding="UTF-8"', 'encoding="UTF-16"').encode("utf-16"))


def test_swap_mesh_of_a_non_utf8_model_file_is_a_threemf_error(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    _utf16_model(project)
    before = zip_entries(project)
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(project))}: 3D/Objects/object_1\.model is not valid UTF-8"):
        swap_mesh(project, box((0, 0, 0), (2, 2, 2)))
    assert zip_entries(project) == before


def test_swap_mesh_of_undecodable_model_settings_is_a_threemf_error(tmp: LocalPath) -> None:
    project = undecodable_settings_project(tmp)
    before = zip_entries(project)
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(project))}: Metadata/model_settings\.config is not valid UTF-8"):
        swap_mesh(project, box((0, 0, 0), (2, 2, 2)))
    assert zip_entries(project) == before


def test_swap_mesh_names_the_project_in_corrupt_xml_errors(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    replace_entry(project, "3D/3dmodel.model", "<not XML at all")
    before = zip_entries(project)
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(project))}: 3D/3dmodel\.model is not valid XML"):
        swap_mesh(project, box((0, 0, 0), (2, 2, 2)))
    assert zip_entries(project) == before


def test_accepts_pathlib_and_str_paths(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(Path(project), [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    binary_stl(str(tmp / "n.stl"), box((0, 0, 0), (2, 2, 2)))
    assert is_slicer_project(Path(project)) and is_slicer_project(str(project))
    assert swap_mesh(Path(project), read_mesh(Path(tmp / "n.stl"))).objects == 1


# ---------------------------------------------------------------- per-triangle colours and seams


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


def test_swap_writes_seams_as_paint_seam(tmp: LocalPath) -> None:
    """Seam marks go out as `paint_seam` ("4" enforce, "8" block, as Creality Print 7.3 saves a
    painted seam), beside the colours, and read back."""
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    b = box((5, 5, 5), (7, 8, 9))
    colors = [1, 2] * 6
    seams: list[int] = [Seam.ENFORCE, Seam.NONE, Seam.BLOCK, *[Seam.NONE] * 8, Seam.ENFORCE]
    world = Affine.parse(IDENTITY_AT.format(x=0, y=0, z=1))
    assert fit_mesh(b, Mesh(b.vertices, b.triangles, colors, seams), world).seams == seams
    swap_mesh(project, Mesh(b.vertices, b.triangles, colors, seams))

    (name,) = [n for n in zip_entries(project) if n.startswith("3D/Objects/")]
    tris = list(ET.fromstring(zip_entries(project)[name]).iter(f"{{{CORE_NS}}}triangle"))
    assert [t.get("paint_seam") for t in tris] == ["4", None, "8"] + [None] * 8 + ["4"]
    assert [t.get("paint_color") for t in tris] == ["4", "8"] * 6
    mesh = read_mesh(project)
    assert mesh.seams == seams and mesh.colors == colors
    assert mesh.seams is not None and all(isinstance(s, Seam) for s in mesh.seams)


def test_unpainted_mesh_round_trips_equal(tmp: LocalPath) -> None:
    """All-zero colours and seams are no paint: swapped in and read back, the mesh is the same."""
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    b = box((-1, -1, -1), (1, 1, 1))
    swap_mesh(project, Mesh(b.vertices, b.triangles, [0] * 12, [Seam.NONE] * 12))
    assert read_mesh(project) == Mesh(b.vertices, b.triangles, [0] * 12, [0] * 12)
