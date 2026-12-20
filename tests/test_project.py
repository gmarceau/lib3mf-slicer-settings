"""Reading the mesh objects of a 3MF, and telling slicer projects apart (project.py)."""

from __future__ import annotations

import re
from collections.abc import Callable

import pytest
from plumbum.path.local import LocalPath

from lib3mf_slicer_settings.common import ThreeMFError
from lib3mf_slicer_settings.project import is_slicer_project, read_mesh, read_project_objects
from lib3mf_slicer_settings.scrub import private_paths, scrub_paths
from lib3mf_slicer_settings.swap import put_3mf, swap_mesh
from lib3mf_slicer_settings.testing import (
    MODEL_HEAD,
    box,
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

from .conftest import IDENTITY_AT, ROT_X_90, replace_entry, zip_entries


# ---------------------------------------------------------------- reading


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
    replace_entry(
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
    replace_entry(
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
    replace_entry(path, "3D/3dmodel.model", model.replace('<build><item objectid="1"/></build>', "<build/>"))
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
    replace_entry(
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


@pytest.mark.parametrize("name", ["3D/3dmodel.model", "3D/Objects/object_1.model"])
def test_malformed_xml_is_a_threemf_error(tmp: LocalPath, name: str) -> None:
    path = tmp / "proj.3mf"
    creality_project(path, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    replace_entry(path, name, "<not XML at all")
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
    replace_entry(path, "3D/3dmodel.model", model.replace('objectid="1"', 'objectid="9"'))
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: object 9 in 3D/Objects/object_1\.model is not found"):
        read_mesh(path)


def test_placed_object_without_a_mesh_is_a_threemf_error(tmp: LocalPath) -> None:
    path = tmp / "empty.3mf"
    plain_3mf_text(path, MODEL_HEAD + '  <object id="1" type="model"/>\n </resources>\n <build><item objectid="1"/></build>\n</model>\n')
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: object 1 in 3D/3dmodel\.model has no <mesh> or <components>"):
        read_mesh(path)


def test_two_objects_with_one_id_is_a_threemf_error(tmp: LocalPath) -> None:
    path = tmp / "twice.3mf"
    one = box((-1, -1, -1), (1, 1, 1))
    plain_3mf_text(path, MODEL_HEAD + mesh_xml(one) + mesh_xml(one) + ' </resources>\n <build><item objectid="1"/></build>\n</model>\n')
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: object 1 in 3D/3dmodel\.model is defined twice"):
        read_mesh(path)


def test_bad_transform_numbers_is_a_threemf_error(tmp: LocalPath) -> None:
    path = tmp / "proj.3mf"
    creality_project(path, [(box((-1, -1, -1), (1, 1, 1)), "1 0 0 0 1 0 0 0 1 ten eleven twelve")])
    with pytest.raises(ThreeMFError, match="bad transform"):
        read_mesh(path)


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


def test_missing_3mf_is_a_threemf_error(tmp: LocalPath) -> None:
    path = tmp / "missing.3mf"
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: can't read"):
        read_project_objects(path)


# ---------------------------------------------------------------- per-triangle colours

# Two whole triangles of filament 4 (object 4 of a Creality Print 7.3 multi-colour project), and a
# triangle split three ways in several colours (the example of OrcaSlicer's colour import).
WHOLE_FILAMENT_4 = "1C"
SUBDIVIDED = "1C0C2C0C1C13"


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
