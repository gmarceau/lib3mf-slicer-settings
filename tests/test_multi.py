"""Projects with several mesh objects: build order, read_meshes, swap_meshes N -> N by position,
and the in-place XML edits the multi-object swap is made of."""

from __future__ import annotations

import math
import re

import pytest
from plumbum.path.local import LocalPath

from lib3mf_slicer_settings.common import ThreeMFError
from lib3mf_slicer_settings._zip import Package
from lib3mf_slicer_settings.testing import (
    MODEL_HEAD,
    PUFF_KIT_PLACEMENT,
    binary_stl,
    box,
    copies_project,
    creality_project,
    creality_settings,
    mesh_xml,
    multi_item_project,
    named_project,
    plain_3mf,
    plain_3mf_text,
    puff_kit_project,
    settings_json,
    two_part_project,
    write_zip,
)
from lib3mf_slicer_settings.threemf import (
    Mesh,
    XY,
    Vec,
    _apply_edits,
    _bed,
    _InsertAfter,
    _parse_spans,
    _Remove,
    _Replace,
    _SetAttribute,
    _XmlEdit,
    put_3mfs,
    read_mesh,
    read_meshes,
    read_project_objects,
    swap_mesh,
    swap_meshes,
)

from .conftest import IDENTITY_AT, zip_entries


def close(a: Vec, b: Vec, tol: float = 1e-6) -> bool:
    return all(math.isclose(x, y, abs_tol=tol) for x, y in zip(a, b))


def lowest_world_z(path: LocalPath) -> list[float]:
    """The lowest world Z of each mesh object of the 3MF at `path`, in build order."""
    return [min(o.world.apply(v)[2] for v in o.mesh.vertices) for o in read_project_objects(path)]


def world_centres(path: LocalPath) -> list[Vec]:
    """The world position of each mesh object's local bounding-box centre, in build order."""
    return [o.world.apply(o.mesh.center()) for o in read_project_objects(path)]


A, B = box((-1, -1, -1), (1, 1, 1)), box((-2, -3, -4), (2, 3, 4))
TWO = [(A, IDENTITY_AT.format(x=100, y=100, z=1), "alpha"), (B, IDENTITY_AT.format(x=150, y=100, z=4), "beta")]


# ---------------------------------------------------------------- build order, parents, names


def test_read_project_objects_follows_the_build_items(tmp: LocalPath) -> None:
    """The order of the root model's <item>s, not of the model files or of the <object>s."""
    path = tmp / "items.3mf"
    plain_3mf_text(
        path,
        MODEL_HEAD + mesh_xml(A, "1") + mesh_xml(B, "2")
        + ' </resources>\n <build><item objectid="2"/><item objectid="1"/></build>\n</model>\n',
    )
    assert [o.id for o in read_project_objects(path)] == ["2", "1"]

    named = tmp / "named.3mf"
    named_project(named, TWO, item_order=[2, 1])
    assert [o.file for o in read_project_objects(named)] == ["3D/Objects/object_2.model", "3D/Objects/object_1.model"]


def test_read_project_objects_follows_the_components_inside_a_parent(tmp: LocalPath) -> None:
    path = tmp / "components.3mf"
    parent = (
        '  <object id="9" type="model"><components><component objectid="2"/><component objectid="1"/>'
        "</components></object>\n"
    )
    plain_3mf_text(
        path,
        MODEL_HEAD + mesh_xml(A, "1") + mesh_xml(B, "2") + parent
        + ' </resources>\n <build><item objectid="9"/></build>\n</model>\n',
    )
    objects = read_project_objects(path)
    assert [o.id for o in objects] == ["2", "1"]
    assert [o.parent for o in objects] == ["9", "9"]


def test_mesh_objects_carry_their_parent_and_name(tmp: LocalPath) -> None:
    path = tmp / "named.3mf"
    named_project(path, TWO)
    objects = read_project_objects(path)
    assert [(o.parent, o.name) for o in objects] == [("101", "alpha"), ("102", "beta")]


def test_names_fall_back_to_the_object_attribute(tmp: LocalPath) -> None:
    path = tmp / "plain.3mf"
    plain_3mf_text(
        path,
        MODEL_HEAD + mesh_xml(A, "1").replace('id="1"', 'id="1" name="cube"') + mesh_xml(B, "2")
        + ' </resources>\n <build><item objectid="1"/><item objectid="2"/></build>\n</model>\n',
    )
    assert [(o.parent, o.name) for o in read_project_objects(path)] == [(None, "cube"), (None, None)]


def test_read_meshes_in_build_order(tmp: LocalPath) -> None:
    path = tmp / "named.3mf"
    named_project(path, TWO, item_order=[2, 1])
    assert read_meshes(path) == [B, A]

    copies = tmp / "copies.3mf"
    copies_project(copies, A, [IDENTITY_AT.format(x=0, y=0, z=1), IDENTITY_AT.format(x=50, y=0, z=1)])
    assert read_meshes(copies) == [A]  # copies of one mesh object give one mesh

    stl = tmp / "part.stl"
    binary_stl(stl, A)
    assert [m.size() for m in read_meshes(stl)] == [(2, 2, 2)]
    with pytest.raises(ThreeMFError, match="not an .stl or .3mf"):
        read_meshes(tmp / "part.obj")


def test_read_mesh_on_two_objects_points_to_read_meshes(tmp: LocalPath) -> None:
    project = tmp / "named.3mf"
    named_project(project, TWO)
    with pytest.raises(ThreeMFError, match=r"holds 2 mesh objects .* use read_meshes and swap_meshes"):
        read_mesh(project)


@pytest.mark.parametrize("bad", [b"<config>\xff</config>", b"<config>"], ids=["not UTF-8", "not XML"])
def test_reads_do_without_names_from_a_bad_model_settings(tmp: LocalPath, bad: bytes) -> None:
    """A read only wants names from model_settings.config: one it can't read gives none, while a
    swap, which must rewrite it, still refuses it and leaves the file untouched."""
    project = tmp / "named.3mf"
    named_project(project, TWO)
    write_zip(project, {**zip_entries(project), "Metadata/model_settings.config": bad})
    assert [o.name for o in read_project_objects(project)] == [None, None]
    assert [m.size() for m in read_meshes(project)] == [(2, 2, 2), (4, 6, 8)]
    one = tmp / "one.3mf"
    creality_project(one, [(A, IDENTITY_AT.format(x=0, y=0, z=1))])
    write_zip(one, {**zip_entries(one), "Metadata/model_settings.config": bad})
    assert read_mesh(one).size() == (2, 2, 2)

    before = zip_entries(project)
    with pytest.raises(ThreeMFError, match=r"Metadata/model_settings\.config is not valid (UTF-8|XML)"):
        swap_meshes(project, [A, B])
    assert zip_entries(project) == before


# ---------------------------------------------------------------- swap_meshes, N -> N


def _offsets(settings: str) -> list[tuple[str, str]]:
    return re.findall(r'key="source_offset_([xyz])" value="([^"]*)"', settings)


def test_swap_meshes_two_by_position_keeps_everything_but_the_meshes(tmp: LocalPath) -> None:
    project = tmp / "named.3mf"
    named_project(project, TWO)
    before = zip_entries(project)
    lowest_before, centres_before = lowest_world_z(project), world_centres(project)
    new = [box((0, 0, 0), (10, 20, 30)), box((5, 5, 5), (7, 9, 11))]

    report = swap_meshes(project, new)

    after = zip_entries(project)
    assert list(after) == list(before)
    for name in ("3D/3dmodel.model", "Metadata/project_settings.config", "Metadata/plate_1.png", "_rels/.rels"):
        assert after[name] == before[name], name
    assert [(r.objects, r.name, r.added) for r in report.objects] == [(1, "alpha", False), (1, "beta", False)]
    assert [r.new_size for r in report.objects] == [(10, 20, 30), (2, 4, 6)]
    assert (report.added, report.removed) == (0, 0)

    # each object its own mesh, fitted to its own placement: same centre in XY, same lowest Z
    assert [m.size() for m in read_meshes(project)] == [(10, 20, 30), (2, 4, 6)]
    assert lowest_world_z(project) == pytest.approx(lowest_before)
    assert [x for c in world_centres(project) for x in c[:2]] == pytest.approx([x for c in centres_before for x in c[:2]])

    # model_settings.config: each object's source_offset_* set to its own new mesh's centre, and
    # nothing else changed (names, extruders, plate, assemble)
    settings = after["Metadata/model_settings.config"].decode()
    assert _offsets(settings) == [("x", "5"), ("y", "10"), ("z", "15"), ("x", "6"), ("y", "7"), ("z", "8")]
    strip = re.compile(r'(key="source_offset_[xyz]" value=")[^"]*"')
    assert strip.sub(r"\1", settings) == strip.sub(r"\1", before["Metadata/model_settings.config"].decode())
    assert [o.name for o in read_project_objects(project)] == ["alpha", "beta"]


def test_swap_meshes_follows_build_order_not_file_order(tmp: LocalPath) -> None:
    project = tmp / "named.3mf"
    named_project(project, TWO, item_order=[2, 1])
    report = swap_meshes(project, [box((0, 0, 0), (1, 1, 1)), box((0, 0, 0), (3, 3, 3))])
    assert [r.name for r in report.objects] == ["beta", "alpha"]  # build order: beta's item first
    assert [m.size() for m in read_meshes(project)] == [(1, 1, 1), (3, 3, 3)]
    settings = zip_entries(project)["Metadata/model_settings.config"].decode()
    assert _offsets(settings) == [("x", "1.5"), ("y", "1.5"), ("z", "1.5"), ("x", "0.5"), ("y", "0.5"), ("z", "0.5")]


def test_swap_meshes_of_a_puff_kit(tmp: LocalPath) -> None:
    """The real kit's layout: off-centre meshes placed by shifting components, model_settings in
    another order than the build, no source_offset_* records."""
    project = tmp / "kit.3mf"
    puff_kit_project(project, box((-8, -9, -1), (8, 9, 6)), box((-35, -4, -11), (10, 4, 9)))
    before = zip_entries(project)
    lowest_before, centres_before = lowest_world_z(project), world_centres(project)
    assert [o.parent for o in read_project_objects(project)] == ["2", "4"]
    assert [o.name for o in read_project_objects(project)] == ["k2_steam_puff_kit"] * 2

    report = swap_meshes(project, [box((0, 0, 0), (12, 12, 4)), box((0, 0, 0), (30, 6, 18))])

    after = zip_entries(project)
    assert report.objects[0].old_size == (16, 18, 7) and report.objects[1].old_size == (45, 8, 20)
    for name in before:
        if name not in ("3D/Objects/object_2.model", "3D/Objects/object_3.model"):
            assert after[name] == before[name], name  # model_settings.config too: no offsets to set
    assert [m.size() for m in read_meshes(project)] == [(12, 12, 4), (30, 6, 18)]
    assert lowest_world_z(project) == pytest.approx(lowest_before)
    assert [x for c in world_centres(project) for x in c[:2]] == pytest.approx([x for c in centres_before for x in c[:2]])
    assert PUFF_KIT_PLACEMENT in after["3D/3dmodel.model"].decode()
    assert 'p:UUID="00010000-81cb-4c03-9d28-80fed5dfa1dc"' in after["3D/Objects/object_2.model"].decode()


def test_swap_meshes_of_two_parts_of_one_parent_sets_each_parts_records(tmp: LocalPath) -> None:
    """source_offset_* go to the part record whose id is the part's own, not to every part of the
    parent."""
    project = tmp / "pair.3mf"
    two_part_project(project, A, B)
    before = zip_entries(project)
    assert [(o.parent, o.id, o.name) for o in read_project_objects(project)] == [("3", "1", "left"), ("3", "2", "right")]
    lowest_before, centres_before = lowest_world_z(project), world_centres(project)

    report = swap_meshes(project, [box((0, 0, 0), (10, 20, 30)), box((5, 5, 5), (7, 9, 11))])

    assert [(r.objects, r.name) for r in report.objects] == [(1, "left"), (1, "right")]
    assert [m.size() for m in read_meshes(project)] == [(10, 20, 30), (2, 4, 6)]
    assert lowest_world_z(project) == pytest.approx(lowest_before)
    assert [x for c in world_centres(project) for x in c[:2]] == pytest.approx([x for c in centres_before for x in c[:2]])
    after = zip_entries(project)
    settings = after["Metadata/model_settings.config"].decode()
    assert _offsets(settings) == [("x", "5"), ("y", "10"), ("z", "15"), ("x", "6"), ("y", "7"), ("z", "8")]
    strip = re.compile(r'(key="source_offset_[xyz]" value=")[^"]*"')
    assert strip.sub(r"\1", settings) == strip.sub(r"\1", before["Metadata/model_settings.config"].decode())
    assert after["3D/3dmodel.model"] == before["3D/3dmodel.model"]


def test_swap_meshes_on_one_object_is_swap_mesh(tmp: LocalPath) -> None:
    """swap_mesh is swap_meshes' code for one object: same bytes, same report."""
    one, other = tmp / "one.3mf", tmp / "other.3mf"
    for path in (one, other):
        creality_project(path, [(box((-38, -18, -28), (38, 18, 28)), IDENTITY_AT.format(x=130, y=130, z=28))])
    new = box((-71, -13.1, 0), (5, 24.25, 60))
    single = swap_mesh(one, new)
    multi = swap_meshes(other, [new])
    assert zip_entries(one) == zip_entries(other)
    assert multi.objects == (single,)


def test_swap_meshes_keeps_copies_together(tmp: LocalPath) -> None:
    project = tmp / "copies.3mf"
    copies_project(project, A, [IDENTITY_AT.format(x=0, y=0, z=1), IDENTITY_AT.format(x=50, y=0, z=1)])
    report = swap_meshes(project, [box((0, 0, 0), (3, 3, 3))])
    assert [r.objects for r in report.objects] == [2]
    assert lowest_world_z(project) == pytest.approx([0, 0])


def test_swap_meshes_of_a_plain_3mf(tmp: LocalPath) -> None:
    path = tmp / "plain.3mf"
    plain_3mf_text(
        path,
        MODEL_HEAD + mesh_xml(A, "1") + mesh_xml(B, "2")
        + ' </resources>\n <build><item objectid="1"/><item objectid="2"/></build>\n</model>\n',
    )
    swap_meshes(path, [box((0, 0, 0), (4, 4, 4)), box((0, 0, 0), (6, 6, 6))])
    assert [m.size() for m in read_meshes(path)] == [(4, 4, 4), (6, 6, 6)]
    assert [m.center()[:2] for m in read_meshes(path)] == [A.center()[:2], B.center()[:2]]
    assert lowest_world_z(path) == [-1, -4]  # each kept on its own old lowest Z


def test_swap_mesh_on_two_objects_points_to_swap_meshes(tmp: LocalPath) -> None:
    project = tmp / "named.3mf"
    named_project(project, TWO)
    before = zip_entries(project)
    with pytest.raises(ThreeMFError, match=r"holds 2 mesh objects .* use read_meshes and swap_meshes"):
        swap_mesh(project, box((0, 0, 0), (1, 1, 1)))
    assert zip_entries(project) == before


def test_swap_meshes_refusals_leave_the_file_untouched(tmp: LocalPath) -> None:
    project = tmp / "stacked.3mf"
    multi_item_project(project, A, [IDENTITY_AT.format(x=0, y=0, z=1), IDENTITY_AT.format(x=50, y=0, z=51)])
    before = zip_entries(project)
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(project))}: .*differ by more than an XY shift"):
        swap_meshes(project, [box((0, 0, 0), (3, 3, 3))])
    with pytest.raises(ThreeMFError, match="no meshes to swap in"):
        swap_meshes(project, [])
    assert zip_entries(project) == before


def test_swap_meshes_writes_each_objects_colours(tmp: LocalPath) -> None:
    project = tmp / "named.3mf"
    named_project(project, TWO)
    red, plain = box((0, 0, 0), (1, 1, 1)), box((0, 0, 0), (2, 2, 2))
    red = Mesh(red.vertices, red.triangles, [3] * len(red.triangles))
    swap_meshes(project, [red, plain])
    colors = [m.colors for m in read_meshes(project)]
    assert colors == [[3] * 12, None]


def test_plain_3mf_one_object_through_swap_meshes(tmp: LocalPath) -> None:
    path = tmp / "plain.3mf"
    plain_3mf(path, A)
    report = swap_meshes(path, [box((0, 0, 0), (3, 3, 3))])
    assert report.objects[0].name is None and read_meshes(path)[0].size() == (3, 3, 3)


# ---------------------------------------------------------------- swap_meshes, names


def _settings_names(path: LocalPath) -> list[str]:
    return re.findall(r'key="name" value="([^"]*)"', zip_entries(path)["Metadata/model_settings.config"].decode())


def test_swap_meshes_matches_names_in_another_order(tmp: LocalPath) -> None:
    project = tmp / "named.3mf"
    named_project(project, TWO)
    before = zip_entries(project)
    big, small = box((0, 0, 0), (10, 10, 10)), box((0, 0, 0), (1, 2, 3))

    report = swap_meshes(project, [big, small], names=["beta", "alpha"])

    assert [m.size() for m in read_meshes(project)] == [(1, 2, 3), (10, 10, 10)]
    assert [(r.name, r.new_size) for r in report.objects] == [("alpha", (1, 2, 3)), ("beta", (10, 10, 10))]  # build order
    assert [o.name for o in read_project_objects(project)] == ["alpha", "beta"]
    strip = re.compile(r'(key="source_offset_[xyz]" value=")[^"]*"')
    settings = zip_entries(project)["Metadata/model_settings.config"].decode()
    assert strip.sub(r"\1", settings) == strip.sub(r"\1", before["Metadata/model_settings.config"].decode())
    assert _offsets(settings) == [("x", "0.5"), ("y", "1"), ("z", "1.5"), ("x", "5"), ("y", "5"), ("z", "5")]


def test_swap_meshes_renames_the_objects_matched_by_position(tmp: LocalPath) -> None:
    """'alpha' takes its object by name; 'gamma' names no object, so it takes the one left."""
    project = tmp / "named.3mf"
    named_project(project, TWO)
    report = swap_meshes(project, [box((0, 0, 0), (3, 3, 3)), box((0, 0, 0), (1, 1, 1))], names=["gamma", "alpha"])
    assert [(r.name, r.new_size) for r in report.objects] == [("alpha", (1, 1, 1)), ("gamma", (3, 3, 3))]
    assert [o.name for o in read_project_objects(project)] == ["alpha", "gamma"]
    assert _settings_names(project) == ["alpha", "alpha", "gamma", "gamma"]  # object and part names
    assert "gamma" not in zip_entries(project)["3D/Objects/object_2.model"].decode()  # stored in the settings only


def test_swap_meshes_duplicate_names_fall_back_to_position(tmp: LocalPath) -> None:
    project = tmp / "named.3mf"
    named_project(project, TWO)
    swap_meshes(project, [box((0, 0, 0), (3, 3, 3)), box((0, 0, 0), (1, 1, 1))], names=["beta", "beta"])
    assert [m.size() for m in read_meshes(project)] == [(3, 3, 3), (1, 1, 1)]  # 'beta' twice: by position
    assert [o.name for o in read_project_objects(project)] == ["beta", "beta"]

    kit = tmp / "kit.3mf"  # two objects of one name: by position
    puff_kit_project(kit, box((-8, -9, -1), (8, 9, 6)), box((-35, -4, -11), (10, 4, 9)))
    report = swap_meshes(
        kit, [box((0, 0, 0), (12, 12, 4)), box((0, 0, 0), (30, 6, 18))], names=["k2_steam_puff_kit", "other"]
    )
    assert [m.size() for m in read_meshes(kit)] == [(12, 12, 4), (30, 6, 18)]
    assert [r.name for r in report.objects] == ["k2_steam_puff_kit", "other"]
    assert [o.name for o in read_project_objects(kit)] == ["k2_steam_puff_kit", "other"]


def test_swap_meshes_names_one_part_of_a_parent(tmp: LocalPath) -> None:
    """A part of a two-part parent gets its own name; the parent, which holds the other part
    too, keeps its name."""
    project = tmp / "pair.3mf"
    two_part_project(project, A, B)
    report = swap_meshes(project, [A, B], names=["right", "L"])
    assert [r.name for r in report.objects] == ["L", "right"]
    assert [m.size() for m in read_meshes(project)] == [(4, 6, 8), (2, 2, 2)]  # "right" took the second part
    assert _settings_names(project) == ["pair", "L", "right"]


def test_swap_meshes_reports_only_the_name_really_stored(tmp: LocalPath) -> None:
    """A part with no name record of its own shows its parent's name, which names the other part
    too: the swap can't name it, and the report says the name the slicer will show."""
    project = tmp / "pair.3mf"
    two_part_project(project, A, B)
    entries = zip_entries(project)
    settings = entries["Metadata/model_settings.config"].decode().replace('      <metadata key="name" value="left"/>\n', "")
    write_zip(project, {**entries, "Metadata/model_settings.config": settings})
    report = swap_meshes(project, [A, B], names=["L", "R"])
    assert [r.name for r in report.objects] == ["pair", "R"]
    assert [o.name for o in read_project_objects(project)] == ["pair", "R"]


def test_swap_meshes_names_the_objects_of_a_plain_3mf(tmp: LocalPath) -> None:
    path = tmp / "plain.3mf"
    plain_3mf_text(
        path,
        MODEL_HEAD + mesh_xml(A, "1").replace('id="1"', 'id="1" name="cube"') + mesh_xml(B, "2")
        + ' </resources>\n <build><item objectid="1"/><item objectid="2"/></build>\n</model>\n',
    )
    report = swap_meshes(path, [box((0, 0, 0), (4, 4, 4)), box((0, 0, 0), (6, 6, 6))], names=["first", "second"])
    assert [r.name for r in report.objects] == ["first", "second"]
    assert [o.name for o in read_project_objects(path)] == ["first", "second"]
    assert [m.size() for m in read_meshes(path)] == [(4, 4, 4), (6, 6, 6)]

    swap_meshes(path, [box((0, 0, 0), (1, 1, 1)), box((0, 0, 0), (2, 2, 2))], names=["second", 'a "<&>" b'])
    assert [o.name for o in read_project_objects(path)] == ['a "<&>" b', "second"]
    assert [m.size() for m in read_meshes(path)] == [(2, 2, 2), (1, 1, 1)]  # "second" took its object by name


def test_swap_meshes_refuses_names_of_the_wrong_length(tmp: LocalPath) -> None:
    project = tmp / "named.3mf"
    named_project(project, TWO)
    before = zip_entries(project)
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(project))}: 1 names for 2 meshes"):
        swap_meshes(project, [A, B], names=["alpha"])
    assert zip_entries(project) == before


# ---------------------------------------------------------------- swap_meshes, fewer meshes than objects


C = box((-3, -3, -3), (3, 3, 3))
THREE = [*TWO, (C, IDENTITY_AT.format(x=200, y=100, z=3), "gamma")]


def test_swap_meshes_three_to_one_removes_the_extra_objects(tmp: LocalPath) -> None:
    """What is left is the project of the first object alone, swapped: the other objects' model
    files, root objects, build items, model_settings blocks, plate instances and assemble items
    are gone, and nothing else changed."""
    project, alone = tmp / "three.3mf", tmp / "alone.3mf"
    named_project(project, THREE)
    named_project(alone, THREE[:1])
    new = box((0, 0, 0), (10, 20, 30))

    report = swap_meshes(project, [new])
    swap_meshes(alone, [new])

    assert zip_entries(project) == zip_entries(alone)
    assert [(r.objects, r.name, r.added) for r in report.objects] == [(1, "alpha", False)]
    assert (report.added, report.removed) == (0, 2)
    assert read_meshes(project) == read_meshes(alone)

    again = swap_meshes(project, [box((0, 0, 0), (1, 2, 3))])  # the result swaps like any project
    assert (again.removed, [m.size() for m in read_meshes(project)]) == (0, [(1, 2, 3)])


def test_swap_meshes_two_to_one_of_a_puff_kit_drops_the_file_and_its_rel(tmp: LocalPath) -> None:
    project = tmp / "kit.3mf"
    puff_kit_project(project, box((-8, -9, -1), (8, 9, 6)), box((-35, -4, -11), (10, 4, 9)))
    before = zip_entries(project)

    report = swap_meshes(project, [box((0, 0, 0), (12, 12, 4))])

    after = zip_entries(project)
    assert report.removed == 1
    assert list(after) == [name for name in before if name != "3D/Objects/object_3.model"]
    rels = after["3D/_rels/3dmodel.model.rels"].decode()
    assert "object_2.model" in rels and "object_3.model" not in rels and "rel-2" not in rels
    root = after["3D/3dmodel.model"].decode()
    assert '<object id="4"' not in root and 'objectid="4"' not in root and "object_3.model" not in root
    assert '<object id="2"' in root and '<item objectid="2"' in root
    settings = after["Metadata/model_settings.config"].decode()
    assert '<object id="4">' not in settings and '<object id="2">' in settings
    assert re.findall(r'key="object_id" value="(\d+)"', settings) == ["2"]
    assert re.findall(r'<assemble_item object_id="(\d+)"', settings) == ["2"]
    assert [(o.parent, o.id) for o in read_project_objects(project)] == [("2", "1")]
    assert [m.size() for m in read_meshes(project)] == [(12, 12, 4)]
    assert after["Metadata/plate_1.png"] == before["Metadata/plate_1.png"]


def test_swap_meshes_removes_one_part_of_a_parent_that_keeps_another(tmp: LocalPath) -> None:
    """The parent stays: only the removed part's component, mesh object and part record go; the
    model file holding both parts stays."""
    project = tmp / "pair.3mf"
    two_part_project(project, A, B)
    before = zip_entries(project)

    report = swap_meshes(project, [box((0, 0, 0), (10, 20, 30))])

    after = zip_entries(project)
    assert report.removed == 1 and [r.name for r in report.objects] == ["left"]
    assert list(after) == list(before)
    root = after["3D/3dmodel.model"].decode()
    assert root.count("<component ") == 1 and 'objectid="2"' not in root and '<item objectid="3"' in root
    child = after["3D/Objects/object_3.model"].decode()
    assert '<object id="1"' in child and '<object id="2"' not in child
    settings = after["Metadata/model_settings.config"].decode()
    assert '<part id="1"' in settings and '<part id="2"' not in settings and '<object id="3">' in settings
    assert settings.count("<model_instance>") == 1 and settings.count("<assemble_item ") == 1
    assert _offsets(settings) == [("x", "5"), ("y", "10"), ("z", "15")]
    assert [(o.parent, o.id, o.name) for o in read_project_objects(project)] == [("3", "1", "left")]


def test_swap_meshes_removes_a_parent_with_all_its_parts_and_copies(tmp: LocalPath) -> None:
    """Parent 9 places objects 2 and 3, and two build items copy it: both units go, so the parent
    goes whole with both its items; what is left is the project of object 1 alone, swapped."""
    project, alone = tmp / "plain.3mf", tmp / "alone.3mf"
    parent = (
        '  <object id="9" type="model"><components><component objectid="2"/>'
        '<component objectid="3" transform="1 0 0 0 1 0 0 0 1 10 0 0"/></components></object>\n'
    )
    plain_3mf_text(
        project,
        MODEL_HEAD + mesh_xml(A, "1") + mesh_xml(B, "2") + mesh_xml(C, "3") + parent
        + ' </resources>\n <build><item objectid="1"/><item objectid="9"/>'
        '<item objectid="9" transform="1 0 0 0 1 0 0 0 1 50 0 0"/></build>\n</model>\n',
    )
    plain_3mf_text(
        alone, MODEL_HEAD + mesh_xml(A, "1") + ' </resources>\n <build><item objectid="1"/></build>\n</model>\n'
    )
    assert [o.id for o in read_project_objects(project)] == ["1", "2", "3", "2", "3"]
    new = box((0, 0, 0), (4, 4, 4))

    report = swap_meshes(project, [new])
    swap_meshes(alone, [new])

    assert report.removed == 2 and [r.objects for r in report.objects] == [1]
    assert zip_entries(project) == zip_entries(alone)


def test_swap_meshes_removes_creality_copies_with_their_mesh(tmp: LocalPath) -> None:
    """Copies Creality-style (two parents, each with a build item, sharing one model file) go
    with their mesh: both parents, items, settings blocks and plate instances, and the file."""
    project = tmp / "copies.3mf"
    named_project(project, THREE)
    entries: dict[str, str | bytes] = {**zip_entries(project)}
    root = zip_entries(project)["3D/3dmodel.model"].decode()
    root = root.replace("object_3.model", "object_2.model").replace('objectid="3"', 'objectid="2"')
    entries["3D/3dmodel.model"] = root
    del entries["3D/Objects/object_3.model"]
    write_zip(project, entries)
    assert [(o.file, o.parent) for o in read_project_objects(project)] == [
        ("3D/Objects/object_1.model", "101"), ("3D/Objects/object_2.model", "102"), ("3D/Objects/object_2.model", "103")
    ]

    report = swap_meshes(project, [box((0, 0, 0), (1, 1, 1))])

    after = zip_entries(project)
    assert report.removed == 1
    assert [n for n in after if n.startswith("3D/")] == ["3D/3dmodel.model", "3D/Objects/object_1.model"]
    settings = after["Metadata/model_settings.config"].decode()
    assert re.findall(r'<object id="(\d+)">', settings) == ["101"]
    assert re.findall(r'key="object_id" value="(\d+)"', settings) == ["101"]
    assert [o.parent for o in read_project_objects(project)] == ["101"]


# ---------------------------------------------------------------- swap_meshes, adding objects


def _world_boxes(path: LocalPath) -> list[tuple[Vec, Vec]]:
    """The world (min, max) corners of each mesh object of the 3MF at `path`, in build order."""
    boxes: list[tuple[Vec, Vec]] = []
    for o in read_project_objects(path):
        points = [o.world.apply(v) for v in o.mesh.vertices]
        boxes.append((
            (min(p[0] for p in points), min(p[1] for p in points), min(p[2] for p in points)),
            (max(p[0] for p in points), max(p[1] for p in points), max(p[2] for p in points)),
        ))
    return boxes


def _in_a_row(boxes: list[tuple[Vec, Vec]], gap: float = 5.0) -> bool:
    """Whether each box sits `gap` to the right of the one before, on its Y centre."""
    return all(
        math.isclose(b[0][0] - a[1][0], gap) and math.isclose(b[0][1] + b[1][1], a[0][1] + a[1][1])
        for a, b in zip(boxes, boxes[1:])
    )


def test_swap_meshes_one_to_three_adds_objects_in_a_row(tmp: LocalPath) -> None:
    """Each extra mesh is a new object cloned from the last one: its own model file and rel, root
    object, build item, settings block (extruder kept, named, identity matrix, source_offset_* its
    mesh's centre), plate instance and assemble item; set in a row right of the last object, on the
    bed. The rest of the project is kept, and the result swaps like any project."""
    project = tmp / "one.3mf"
    named_project(project, TWO[:1])
    before = zip_entries(project)
    wide, small = box((0, 0, 0), (10, 20, 30)), box((5, 5, 5), (7, 9, 11))

    report = swap_meshes(project, [A, wide, small], names=["alpha", "wide", "small"])

    after = zip_entries(project)
    assert list(after) == [
        "_rels/.rels", "3D/3dmodel.model", "3D/Objects/object_1.model", "3D/Objects/object_103.model",
        "3D/Objects/object_105.model", "Metadata/project_settings.config", "Metadata/model_settings.config",
        "Metadata/plate_1.png", "3D/_rels/3dmodel.model.rels",
    ]
    for name in ("Metadata/project_settings.config", "Metadata/plate_1.png", "_rels/.rels"):
        assert after[name] == before[name], name
    assert (report.added, report.removed) == (2, 0)
    assert [(r.objects, r.name, r.added, r.old_size) for r in report.objects] == [
        (1, "alpha", False, (2, 2, 2)), (1, "wide", True, None), (1, "small", True, None)
    ]
    assert [r.new_size for r in report.objects] == [(2, 2, 2), (10, 20, 30), (2, 4, 6)]

    assert [m.size() for m in read_meshes(project)] == [(2, 2, 2), (10, 20, 30), (2, 4, 6)]
    assert [(o.parent, o.id, o.name) for o in read_project_objects(project)] == [
        ("101", "1", "alpha"), ("103", "102", "wide"), ("105", "104", "small")
    ]
    boxes = _world_boxes(project)
    assert _in_a_row(boxes) and [lo[2] for lo, _ in boxes] == pytest.approx([0, 0, 0])

    settings = after["Metadata/model_settings.config"].decode()
    assert re.findall(r'<object id="(\d+)">', settings) == ["101", "103", "105"]
    assert re.findall(r'<part id="(\d+)"', settings) == ["1", "102", "104"]
    assert re.findall(r'key="extruder" value="(\d+)"', settings) == ["1"] * 3
    assert re.findall(r'key="name" value="([^"]*)"', settings) == ["alpha", "alpha", "wide", "wide", "small", "small"]
    assert settings.count('key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"') == 3
    assert [v for _, v in _offsets(settings)] == ["0", "0", "0", "5", "10", "15", "6", "7", "8"]
    assert re.findall(r'key="object_id" value="(\d+)"', settings) == ["101", "103", "105"]
    assert re.findall(r'key="identify_id" value="(\d+)"', settings) == ["800", "801", "802"]
    root = after["3D/3dmodel.model"].decode()
    items = re.findall(r'<item objectid="(\d+)" transform="([^"]*)"', root)
    assert [i for i, _ in items] == ["101", "103", "105"]
    assert re.findall(r'<assemble_item object_id="(\d+)" instance_id="0" transform="([^"]*)"', settings) == items
    rels = after["3D/_rels/3dmodel.model.rels"].decode()
    assert re.findall(r'Target="([^"]*)"', rels) == ["/3D/Objects/object_103.model", "/3D/Objects/object_105.model"]

    again = swap_meshes(project, [B, B, B])  # the result swaps like any project
    assert (again.added, again.removed) == (0, 0)
    assert [m.size() for m in read_meshes(project)] == [(4, 6, 8)] * 3


def test_swap_meshes_added_objects_get_fresh_unique_ids(tmp: LocalPath) -> None:
    """Puff kit 2 -> 5: object ids (unique across all model files and settings records), p:UUIDs,
    rel ids and identify ids are all fresh and distinct; the new files go after object_3.model."""
    project = tmp / "kit.3mf"
    puff_kit_project(project, A, B)
    before = zip_entries(project)

    report = swap_meshes(project, [A, B, C, A, B])

    after = zip_entries(project)
    assert report.added == 3
    new_files = ["3D/Objects/object_6.model", "3D/Objects/object_8.model", "3D/Objects/object_10.model"]
    assert list(after) == [*list(before)[:5], *new_files, *list(before)[5:]]
    object_ids = [i for name, data in after.items() if name.endswith(".model") for i in re.findall(rb'<object id="(\d+)"', data)]
    assert len(object_ids) == len(set(object_ids)) == 10
    uuids = [u for name, data in after.items() if name.endswith(".model") for u in re.findall(rb'p:UUID="([^"]*)"', data)]
    assert len(uuids) == len(set(uuids))
    rels = after["3D/_rels/3dmodel.model.rels"].decode()
    assert re.findall(r'Id="([^"]*)"', rels) == ["rel-1", "rel-2", "rel-3", "rel-4", "rel-5"]
    assert re.findall(r'Target="([^"]*)"', rels)[2:] == ["/" + f for f in new_files]
    settings = after["Metadata/model_settings.config"].decode()
    identify = re.findall(r'key="identify_id" value="(\d+)"', settings)
    assert len(identify) == len(set(identify)) == 5
    assert [o.parent for o in read_project_objects(project)] == ["2", "4", "6", "8", "10"]
    assert [m.size() for m in read_meshes(project)] == [A.size(), B.size(), C.size(), A.size(), B.size()]
    boxes = _world_boxes(project)  # the row starts right of the rightmost object, not of the last
    assert _in_a_row(boxes[2:]) and math.isclose(boxes[2][0][0], max(boxes[0][1][0], boxes[1][1][0]) + 5)


def test_swap_meshes_adds_one_part_of_a_two_part_parent(tmp: LocalPath) -> None:
    """Cloned from the last part ("right", extruder 2) of a two-part parent: the new model file
    holds one mesh object, the new settings block one part."""
    project = tmp / "pair.3mf"
    two_part_project(project, A, B)

    swap_meshes(project, [A, B, C], names=["left", "right", "third"])

    after = zip_entries(project)
    child = after["3D/Objects/object_5.model"].decode()
    assert re.findall(r'<object id="(\d+)"', child) == ["4"]
    settings = after["Metadata/model_settings.config"].decode()
    block = settings[settings.index('<object id="5">') :]
    block = block[: block.index("</object>")]
    assert re.findall(r'<part id="(\d+)"', block) == ["4"]
    assert re.findall(r'key="extruder" value="(\d+)"', block) == ["1", "2"]
    assert [(o.parent, o.id, o.name) for o in read_project_objects(project)] == [
        ("3", "1", "left"), ("3", "2", "right"), ("5", "4", "third")
    ]


def test_swap_meshes_adds_objects_to_a_plain_3mf(tmp: LocalPath) -> None:
    """No settings: only a mesh <object> and a build <item> each, named by their attribute."""
    project = tmp / "plain.3mf"
    plain_3mf(project, A)
    before = zip_entries(project)

    report = swap_meshes(project, [A, B, C], names=["a", "b", "c"])

    after = zip_entries(project)
    assert list(after) == list(before) and report.added == 2
    root = after["3D/3dmodel.model"].decode()
    assert re.findall(r'<object id="(\d+)"', root) == ["1", "2", "3"]
    assert re.findall(r'<item objectid="(\d+)"', root) == ["1", "2", "3"]
    assert [(o.id, o.name) for o in read_project_objects(project)] == [("1", "a"), ("2", "b"), ("3", "c")]
    assert [m.size() for m in read_meshes(project)] == [A.size(), B.size(), C.size()]
    boxes = _world_boxes(project)
    assert _in_a_row(boxes) and [lo[2] for lo, _ in boxes] == pytest.approx([-1, -1, -1])


# ---------------------------------------------------------------- swap_meshes, placing added objects


def _centre(b: tuple[Vec, Vec]) -> tuple[float, float]:
    return ((b[0][0] + b[1][0]) / 2, (b[0][1] + b[1][1]) / 2)


def _apart(a: tuple[Vec, Vec], b: tuple[Vec, Vec], gap: float) -> bool:
    """Whether the XY footprints of `a` and `b` are at least `gap` apart along some axis."""
    return (
        b[0][0] - a[1][0] >= gap - 1e-9 or a[0][0] - b[1][0] >= gap - 1e-9
        or b[0][1] - a[1][1] >= gap - 1e-9 or a[0][1] - b[1][1] >= gap - 1e-9
    )


def _with_bed(path: LocalPath, area: list[str]) -> None:
    """Rewrites the project at `path` with `area` as its printable_area setting."""
    entries = zip_entries(path)
    entries["Metadata/project_settings.config"] = settings_json({**creality_settings(), "printable_area": area}).encode()
    write_zip(path, dict(entries))


def test_swap_meshes_places_added_objects_at_the_given_spots(tmp: LocalPath) -> None:
    """`at` has one entry per new mesh: the swapped mesh's is ignored, a None leaves its mesh to
    the row, which starts right of every object, the ones `at` placed included."""
    project = tmp / "one.3mf"
    named_project(project, TWO[:1])

    swap_meshes(project, [A, B, C, A], at=[(0, 0), (40, 60), None, (220, 10)])

    boxes = _world_boxes(project)
    assert _centre(boxes[0]) == pytest.approx((100, 100))  # swapped: kept in place
    assert _centre(boxes[1]) == pytest.approx((40, 60))
    assert _centre(boxes[3]) == pytest.approx((220, 10))
    assert boxes[2][0][0] == pytest.approx(boxes[3][1][0] + 5)  # in the row, right of the rightmost
    assert [lo[2] for lo, _ in boxes] == pytest.approx([0] * 4)


def test_swap_meshes_refuses_at_of_the_wrong_length_or_an_unknown_layout(tmp: LocalPath) -> None:
    project = tmp / "one.3mf"
    named_project(project, TWO[:1])
    before = zip_entries(project)
    with pytest.raises(ThreeMFError, match="1 positions"):
        swap_meshes(project, [A, B], at=[(1, 2)])
    with pytest.raises(ThreeMFError, match="unknown layout"):
        swap_meshes(project, [A, B], layout="grid")  # type: ignore[arg-type]
    assert zip_entries(project) == before


def test_swap_meshes_random_layout_is_seeded_inside_the_bed_and_apart(tmp: LocalPath) -> None:
    """layout="random": each added object inside the bed (printable_area), at least `gap` from
    every other object; the same seed gives the same spots, another seed other ones."""
    meshes = [A, box((0, 0, 0), (30, 20, 10)), C, B, box((0, 0, 0), (15, 40, 5))]

    def spots(name: str, seed: int) -> list[tuple[Vec, Vec]]:
        project = tmp / name
        named_project(project, TWO[:1])
        _with_bed(project, ["20x30", "150x30", "150x170", "20x170"])
        swap_meshes(project, meshes, layout="random", seed=seed, gap=3)
        return _world_boxes(project)

    boxes = spots("a.3mf", 7)
    assert boxes == spots("b.3mf", 7)
    assert boxes != spots("c.3mf", 8)
    for lo, hi in boxes[1:]:
        assert 20 <= lo[0] and hi[0] <= 150 and 30 <= lo[1] and hi[1] <= 170
    for i, a in enumerate(boxes):
        for b in boxes[i + 1 :]:
            assert _apart(a, b, 3)


def test_swap_meshes_random_layout_falls_back_to_the_row(tmp: LocalPath) -> None:
    """A bed too small for the added objects: they go in the row."""
    project = tmp / "one.3mf"
    named_project(project, TWO[:1])
    _with_bed(project, ["0x0", "10x0", "10x10", "0x10"])

    swap_meshes(project, [A, box((0, 0, 0), (30, 20, 10)), C], layout="random", seed=1)

    assert _in_a_row(_world_boxes(project))


@pytest.mark.parametrize(
    "settings, expected",
    [
        (settings_json({**creality_settings(), "printable_area": ["5x10", "305x10", "305x330", "5x330"]}), ((5, 10), (305, 330))),
        (settings_json(creality_settings()), ((0, 0), (256, 256))),
        (settings_json({**creality_settings(), "printable_area": "nonsense"}), ((0, 0), (256, 256))),
        ("not json", ((0, 0), (256, 256))),
    ],
)
def test_bed_comes_from_printable_area(settings: str, expected: tuple[XY, XY]) -> None:
    package = Package([], {"Metadata/project_settings.config": settings.encode()}, b"")
    assert _bed(package) == expected


# ---------------------------------------------------------------- put_3mfs


def test_put_3mfs_adds_the_sources_extra_objects(tmp: LocalPath) -> None:
    source, project = tmp / "source.3mf", tmp / "one.3mf"
    wide = box((0, 0, 0), (10, 20, 30))
    named_project(source, [*TWO, (wide, IDENTITY_AT.format(x=200, y=100, z=15), "wide")])
    named_project(project, TWO[:1])
    before = zip_entries(project)

    report = put_3mfs(source, project)

    assert report is not None and (report.added, report.removed) == (2, 0)
    assert [(r.name, r.added) for r in report.objects] == [("alpha", False), ("beta", True), ("wide", True)]
    assert [m.size() for m in read_meshes(project)] == [(2, 2, 2), (4, 6, 8), (10, 20, 30)]
    assert [o.name for o in read_project_objects(project)] == ["alpha", "beta", "wide"]
    after = zip_entries(project)
    for name in ("Metadata/project_settings.config", "Metadata/plate_1.png"):
        assert after[name] == before[name], name


def test_put_3mfs_removes_the_projects_extra_objects(tmp: LocalPath) -> None:
    source, project = tmp / "source.3mf", tmp / "two.3mf"
    named_project(source, [(B, IDENTITY_AT.format(x=0, y=0, z=4), "beta")])
    named_project(project, TWO)

    report = put_3mfs(source, project)

    assert report is not None and (report.added, report.removed) == (0, 1)
    assert [r.name for r in report.objects] == ["beta"]  # matched by name, not position: alpha goes
    assert read_meshes(project) == [B]
    assert [o.name for o in read_project_objects(project)] == ["beta"]
    assert "alpha" not in zip_entries(project)["Metadata/model_settings.config"].decode()


def test_put_3mfs_copies_a_plain_or_missing_dst_fresh(tmp: LocalPath) -> None:
    source = tmp / "source.3mf"
    named_project(source, TWO)
    plain = tmp / "plain.3mf"
    plain_3mf(plain, A)
    assert put_3mfs(source, plain) is None
    assert put_3mfs(source, tmp / "fresh.3mf") is None
    assert plain.read(mode="rb") == source.read(mode="rb") == (tmp / "fresh.3mf").read(mode="rb")

    not_zip = tmp / "not_zip.3mf"
    not_zip.write(b"not a zip", mode="wb")
    with pytest.raises(ThreeMFError):
        put_3mfs(source, not_zip)
    assert not_zip.read(mode="rb") == b"not a zip"


def test_put_3mfs_takes_names_from_a_plain_source(tmp: LocalPath) -> None:
    """A plain 3MF names its objects with the `name` attribute: 'beta' takes its object by name,
    the unnamed mesh the one left, whose name it keeps."""
    source, project = tmp / "source.3mf", tmp / "named.3mf"
    big, small = box((0, 0, 0), (10, 10, 10)), box((0, 0, 0), (1, 2, 3))
    plain_3mf_text(
        source,
        MODEL_HEAD + mesh_xml(big, "1").replace('id="1"', 'id="1" name="beta"') + mesh_xml(small, "2")
        + ' </resources>\n <build><item objectid="1"/><item objectid="2"/></build>\n</model>\n',
    )
    named_project(project, TWO)

    report = put_3mfs(source, project)

    assert report is not None
    assert [(r.name, r.new_size) for r in report.objects] == [("alpha", (1, 2, 3)), ("beta", (10, 10, 10))]
    assert [m.size() for m in read_meshes(project)] == [(1, 2, 3), (10, 10, 10)]
    assert [o.name for o in read_project_objects(project)] == ["alpha", "beta"]

    stl = tmp / "part.stl"  # an STL has no names: matched by position
    binary_stl(stl, big)
    stl_report = put_3mfs(stl, project)
    assert stl_report is not None and stl_report.removed == 1
    assert [m.size() for m in read_meshes(project)] == [(10, 10, 10)]
    assert [o.name for o in read_project_objects(project)] == ["alpha"]


# ---------------------------------------------------------------- spans and edits


DOC = (
    '<config>\n  <object id="1">\n    <metadata key="name" value="a"/>\n'
    "    <part id='2'><metadata key=\"x\" value=\"1\"></metadata></part>\n  </object>\n</config>\n"
).encode()


def _spans(data: bytes) -> dict[str, tuple[int, int]]:
    root, spans = _parse_spans(data, "doc", ("object", "metadata", "part"))
    return {f"{e.tag}:{e.get('key') or e.get('id')}": span for e, span in spans.items()}


def test_parse_spans_cover_indentation_and_end_tag() -> None:
    spans = _spans(DOC)
    start, end = spans["object:1"]
    assert DOC[start:end].decode().startswith('  <object id="1">') and DOC[start:end].endswith(b"</object>")
    start, end = spans["metadata:name"]
    assert DOC[start:end] == b'    <metadata key="name" value="a"/>'
    start, end = spans["metadata:x"]
    assert DOC[start:end] == b'<metadata key="x" value="1"></metadata>'  # no indentation before it


def test_parse_spans_rejects_bad_xml() -> None:
    with pytest.raises(ThreeMFError, match="doc is not valid XML"):
        _parse_spans(b"<config>", "doc", ("object",))


def test_set_attribute_replaces_or_adds() -> None:
    spans = _spans(DOC)
    text = _apply_edits(
        DOC,
        [
            _SetAttribute(spans["metadata:name"], "value", 'b&"c'),
            _SetAttribute(spans["metadata:x"], "value", "2"),
            _SetAttribute(spans["part:2"], "subtype", "normal_part"),
        ],
        "doc",
    )
    assert '<metadata key="name" value="b&amp;&quot;c"/>' in text
    assert '<metadata key="x" value="2"></metadata>' in text
    assert "<part id='2' subtype=\"normal_part\">" in text


def test_remove_and_insert_after_keep_the_lines() -> None:
    spans = _spans(DOC)
    text = _apply_edits(
        DOC,
        [_Remove(spans["metadata:name"]), _InsertAfter(spans["object:1"], '<object id="3"/>')],
        "doc",
    )
    assert text == (
        '<config>\n  <object id="1">\n'
        "    <part id='2'><metadata key=\"x\" value=\"1\"></metadata></part>\n  </object>\n"
        '  <object id="3"/>\n</config>\n'
    )


def test_edits_after_non_ascii_text_land_in_place() -> None:
    data = '<config>\n  <object id="é"/>\n  <metadata key="k" value="1"/>\n</config>\n'.encode()
    _, spans = _parse_spans(data, "doc", ("metadata",))
    (span,) = spans.values()
    assert _apply_edits(data, [_Replace(span, "  <x/>")], "doc") == '<config>\n  <object id="é"/>\n  <x/>\n</config>\n'


def test_insertions_after_one_element_keep_the_order_given() -> None:
    spans = _spans(DOC)
    text = _apply_edits(
        DOC, [_InsertAfter(spans["object:1"], f'<object id="{k}"/>') for k in (3, 4, 5)], "doc"
    )
    assert text.endswith('  </object>\n  <object id="3"/>\n  <object id="4"/>\n  <object id="5"/>\n</config>\n')


SIBLINGS = b'<model><build><item objectid="1"/><item objectid="2"/></build></model>'


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("remove", '<item objectid="1"/>\n<item objectid="3"/>'),
        ("replace", '<item objectid="1"/>\n<item objectid="3"/><x/>'),
        ("set", '<item objectid="1"/>\n<item objectid="3"/><item objectid="9"/>'),
    ],
)
def test_insertion_before_an_edit_of_the_next_sibling_at_the_same_byte(kind: str, expected: str) -> None:
    """Siblings with no whitespace between them: the insertion after the first ends where the
    second's edit starts. The insertion comes first, and the edit is applied whole."""
    _, spans = _parse_spans(SIBLINGS, "doc", ("item",))
    first, second = sorted(spans.values())
    assert first[1] == second[0]
    insert = _InsertAfter(first, '<item objectid="3"/>')
    kinds: dict[str, _XmlEdit] = {
        "remove": _Remove(second), "replace": _Replace(second, "<x/>"), "set": _SetAttribute(second, "objectid", "9")
    }
    edit = kinds[kind]
    for edits in ([insert, edit], [edit, insert]):
        assert _apply_edits(SIBLINGS, edits, "doc") == f"<model><build>{expected}</build></model>"


def test_overlapping_edits_are_refused() -> None:
    spans = _spans(DOC)
    with pytest.raises(ThreeMFError, match="two edits of doc overlap"):
        _apply_edits(DOC, [_Remove(spans["object:1"]), _SetAttribute(spans["metadata:name"], "value", "z")], "doc")
