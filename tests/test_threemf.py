from __future__ import annotations

import math
import re
import zipfile
from collections.abc import Callable
from pathlib import Path

import pytest
from plumbum.path.local import LocalPath

from lib3mf_slicer_settings.common import ThreeMFError
from lib3mf_slicer_settings.testing import (
    MINIMAL_SETTINGS_JSON,
    RELS,
    binary_stl,
    box,
    copies_project,
    creality_project,
    multi_item_project,
    nested_components_project,
    plain_3mf,
    shared_child_project,
    write_zip,
)
from lib3mf_slicer_settings.threemf import (
    Affine,
    Mesh,
    Vec,
    fit_mesh,
    is_slicer_project,
    private_paths,
    put_3mf,
    read_mesh,
    read_project_objects,
    scrub_paths,
    swap_mesh,
)

IDENTITY_AT = "1 0 0 0 1 0 0 0 1 {x} {y} {z}"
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
    creality_project(tmp / "copies.3mf", [(part, IDENTITY_AT.format(x=0, y=0, z=3)), (part, ROT_X_90.format(x=50, y=0, z=2))])
    assert read_mesh(tmp / "one.3mf") == part  # local coordinates, not placed on the plate
    assert read_mesh(tmp / "copies.3mf") == part


def test_read_slicer_project_with_different_meshes_is_an_error(tmp: LocalPath) -> None:
    creality_project(
        tmp / "proj.3mf",
        [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1)),
         (box((-2, -1, -1), (2, 1, 1)), IDENTITY_AT.format(x=50, y=0, z=1))],
    )
    with pytest.raises(ThreeMFError, match="found 2$"):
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
    model = _entries(path)["3D/3dmodel.model"].decode()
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
    model = _entries(path)["3D/3dmodel.model"].decode()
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
    model = _entries(path)["3D/3dmodel.model"].decode()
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
    model = _entries(path)["3D/3dmodel.model"].decode()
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
    fitted = Mesh(fit_mesh(old, new, world), new.triangles)
    assert close(fitted.center()[:2] + (0.0,), (0, 0, 0))
    assert math.isclose(min(world.apply(v)[2] for v in fitted.vertices), 0, abs_tol=1e-9)
    assert close(fitted.size(), (20, 4, 16))


def test_fit_mesh_keeps_bed_contact_when_rotated() -> None:
    old = box((-5, -2, -3), (5, 2, 3))
    world = Affine.parse(ROT_X_90.format(x=0, y=0, z=2))  # the old part's y axis points up
    new = box((0, 0, 0), (10, 10, 6))  # taller along y -> taller in world z
    fitted = fit_mesh(old, new, world)
    assert math.isclose(min(world.apply(v)[2] for v in fitted), 0, abs_tol=1e-9)


# ---------------------------------------------------------------- swapping


def _entries(path: LocalPath) -> dict[str, bytes]:
    with zipfile.ZipFile(str(path)) as z:
        return {n: z.read(n) for n in z.namelist()}


def test_swap_mesh_keeps_everything_but_the_mesh(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    old = box((-38, -18.675, -28), (38, 18.675, 28))
    creality_project(project, [(old, IDENTITY_AT.format(x=130, y=130, z=28))], source_offset=(-33, 5.575, 28))
    before = _entries(project)
    new = box((-71, -13.1, 0), (5, 24.25, 60))  # 4 mm taller than before

    report = swap_mesh(project, new)

    after = _entries(project)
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


def test_swap_replaces_every_copy(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    part = box((-1, -1, -1), (1, 1, 1))
    creality_project(project, [(part, IDENTITY_AT.format(x=0, y=0, z=1)), (part, IDENTITY_AT.format(x=50, y=0, z=1))])
    report = swap_mesh(project, box((0, 0, 0), (3, 3, 3)))
    assert report.objects == 2
    assert close(read_mesh(project).size(), (3, 3, 3))  # one mesh: every copy has it


def test_swap_of_agreeing_copies(tmp: LocalPath) -> None:
    part, new = box((-1, -1, -1), (1, 1, 1)), box((0, 0, 0), (3, 3, 3))
    single, copies = tmp / "single.3mf", tmp / "copies.3mf"
    copies_project(single, part, [IDENTITY_AT.format(x=0, y=0, z=1)])
    copies_project(copies, part, [IDENTITY_AT.format(x=0, y=0, z=1), IDENTITY_AT.format(x=50, y=0, z=1)])

    report = swap_mesh(copies, new)

    assert report.objects == 2  # instances: one per placement, not per mesh file
    swap_mesh(single, new)
    assert _entries(copies)["3D/Objects/object_1.model"] == _entries(single)["3D/Objects/object_1.model"]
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
    assert _entries(shared)["3D/Objects/object_1.model"] == _entries(single)["3D/Objects/object_1.model"]


def test_swap_rejects_copies_at_different_heights(tmp: LocalPath) -> None:
    project = tmp / "stacked.3mf"
    multi_item_project(
        project,
        box((-1, -1, -1), (1, 1, 1)),
        [IDENTITY_AT.format(x=0, y=0, z=1), IDENTITY_AT.format(x=50, y=0, z=51)],
    )
    before = _entries(project)
    with pytest.raises(ThreeMFError, match="differ by more than an XY shift"):
        swap_mesh(project, box((0, 0, 0), (3, 3, 3)))
    assert _entries(project) == before


def test_swap_rejects_copies_with_different_rotations(tmp: LocalPath) -> None:
    project = tmp / "rotated.3mf"
    shared_child_project(
        project,
        box((-1, -1, -1), (1, 1, 1)),
        [IDENTITY_AT.format(x=0, y=0, z=1), ROT_X_90.format(x=50, y=0, z=1)],
    )
    before = _entries(project)
    with pytest.raises(ThreeMFError, match="differ by more than an XY shift"):
        swap_mesh(project, box((0, 0, 0), (3, 3, 3)))
    assert _entries(project) == before


def test_swap_of_nested_components_is_an_error(tmp: LocalPath) -> None:
    project = tmp / "chain.3mf"
    nested_components_project(project, box((-1, -1, -1), (1, 1, 1)))
    before = _entries(project)
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(project))}: .*components go only one level"):
        swap_mesh(project, box((0, 0, 0), (2, 2, 2)))
    assert _entries(project) == before


def test_swap_refuses_projects_with_different_objects(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(
        project,
        [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1)),
         (box((-2, -1, -1), (2, 1, 1)), IDENTITY_AT.format(x=50, y=0, z=1))],
    )
    before = _entries(project)
    with pytest.raises(ThreeMFError, match="different shapes"):
        swap_mesh(project, box((0, 0, 0), (3, 3, 3)))
    assert _entries(project) == before


def test_swap_reports_dropped_paint(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))], paint=True)
    assert swap_mesh(project, box((0, 0, 0), (2, 2, 2))).dropped_paint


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
    assert close(report.old_size, (2, 2, 2)) and close(report.new_size, (4, 4, 4))
    assert is_slicer_project(project)  # settings kept: it is still a slicer project
    assert close(read_mesh(project).size(), (4, 4, 4))

    painted = tmp / "painted.3mf"
    creality_project(painted, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))], paint=True)
    paint_report = put_3mf(new, painted)
    assert paint_report is not None and paint_report.dropped_paint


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
    write_zip(path, {**_entries(path), name: content})


@pytest.mark.parametrize("name", ["_rels/.rels", "3D/3dmodel.model", "3D/Objects/object_1.model"])
def test_malformed_xml_is_a_threemf_error(tmp: LocalPath, name: str) -> None:
    path = tmp / "proj.3mf"
    creality_project(path, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    _replace_entry(path, name, "<not XML at all")
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: {re.escape(name)} is not valid XML"):
        read_mesh(path)


def test_rels_naming_a_missing_model_is_a_threemf_error(tmp: LocalPath) -> None:
    path = tmp / "proj.3mf"
    creality_project(path, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    _replace_entry(path, "_rels/.rels", RELS.replace("/3D/3dmodel.model", "/3D/missing.model"))
    with pytest.raises(ThreeMFError, match=r"no 3D/missing\.model entry \(the root model\)"):
        read_mesh(path)


def test_component_naming_a_missing_model_is_a_threemf_error(tmp: LocalPath) -> None:
    path = tmp / "proj.3mf"
    creality_project(path, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    entries: dict[str, str | bytes] = {name: data for name, data in _entries(path).items() if name != "3D/Objects/object_1.model"}
    write_zip(path, entries)
    with pytest.raises(ThreeMFError, match=r"no 3D/Objects/object_1\.model entry \(a component of the root model\)"):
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


def _utf16_model(project: LocalPath) -> None:
    """Rewrites object_1's model file as UTF-16: still XML, but not UTF-8 text."""
    model = _entries(project)["3D/Objects/object_1.model"].decode()
    _replace_entry(project, "3D/Objects/object_1.model", model.replace('encoding="UTF-8"', 'encoding="UTF-16"').encode("utf-16"))


def test_swap_mesh_of_a_non_utf8_model_file_is_a_threemf_error(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    _utf16_model(project)
    before = _entries(project)
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(project))}: 3D/Objects/object_1\.model is not valid UTF-8"):
        swap_mesh(project, box((0, 0, 0), (2, 2, 2)))
    assert _entries(project) == before


def _undecodable_settings_project(tmp: LocalPath) -> LocalPath:
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    _replace_entry(project, "Metadata/model_settings.config", b'<config>\xff</config>')
    return project


def test_swap_mesh_of_undecodable_model_settings_is_a_threemf_error(tmp: LocalPath) -> None:
    project = _undecodable_settings_project(tmp)
    before = _entries(project)
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(project))}: Metadata/model_settings\.config is not valid UTF-8"):
        swap_mesh(project, box((0, 0, 0), (2, 2, 2)))
    assert _entries(project) == before


def test_scrub_paths_of_undecodable_model_settings_is_a_threemf_error(tmp: LocalPath) -> None:
    project = _undecodable_settings_project(tmp)
    with pytest.raises(ThreeMFError, match="Metadata/model_settings\\.config is not valid UTF-8"):
        scrub_paths(project)
    assert private_paths(project) == []  # private_paths skips what it can't decode, as designed


def test_swap_mesh_names_the_project_in_corrupt_xml_errors(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    _replace_entry(project, "3D/3dmodel.model", "<not XML at all")
    before = _entries(project)
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(project))}: 3D/3dmodel\.model is not valid XML"):
        swap_mesh(project, box((0, 0, 0), (2, 2, 2)))
    assert _entries(project) == before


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
    before = _entries(project)
    assert private_paths(project) == [f"Metadata/model_settings.config: {source}"]

    assert scrub_paths(project) == 1

    after = _entries(project)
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


def test_swap_mesh_scrubs_source_paths(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))], source_file=MAC_SOURCE)
    swap_mesh(project, box((0, 0, 0), (2, 2, 2)))
    assert private_paths(project) == []


def test_swap_mesh_without_scrub_keeps_source_paths(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))], source_file=MAC_SOURCE)
    swap_mesh(project, box((0, 0, 0), (2, 2, 2)), scrub=False)
    assert private_paths(project) == [f"Metadata/model_settings.config: {MAC_SOURCE}"]
    assert 'key="source_offset_z" value="1"' in _entries(project)["Metadata/model_settings.config"].decode()
    assert close(read_mesh(project).size(), (2, 2, 2))


def test_accepts_pathlib_and_str_paths(tmp: LocalPath) -> None:
    project = tmp / "proj.3mf"
    creality_project(Path(project), [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    binary_stl(str(tmp / "n.stl"), box((0, 0, 0), (2, 2, 2)))
    assert is_slicer_project(Path(project)) and is_slicer_project(str(project))
    assert swap_mesh(Path(project), read_mesh(Path(tmp / "n.stl"))).objects == 1
