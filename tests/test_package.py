"""The public type surface: a mypy --strict caller of the package root must be able to name what
the root hands out — read_project_objects returns list[MeshObject] and Change.section is a
Section, so both have to be importable from the root (and exported, since strict mode forbids
implicit re-exports), not reachable only through their private-feeling modules."""

from __future__ import annotations

import zipfile

from plumbum.path.local import LocalPath

from lib3mf_slicer_settings import (
    MeshObject,
    MultiSwapReport,
    Section,
    SwapReport,
    read_project_objects,
)
from lib3mf_slicer_settings._xmledit import _Span
from lib3mf_slicer_settings.mesh import Affine
from lib3mf_slicer_settings.testing import box


def test_section_is_reachable_from_the_root() -> None:
    """Change.section is a Section, so a caller of apply_print_settings can annotate and compare
    with the enum from the package root, like the settings tests do with Section.PROCESS."""
    assert [s.value for s in Section] == ["process", "filament", "machine"]


def test_mesh_object_is_constructible_and_annotatable_from_the_root() -> None:
    """A caller can name MeshObject and build one from the root, fields included."""
    obj: MeshObject = MeshObject(
        file="3D/Objects/object_1.model",
        id="1",
        mesh=box((0, 0, 0), (1, 1, 1)),
        painted=False,
        world=Affine(),
        mesh_span=_Span(3, 5, 9),
    )
    assert obj.file == "3D/Objects/object_1.model" and obj.id == "1"
    assert obj.painted is False and obj.mesh_span == (3, 5, 9)


def test_multi_swap_report_is_constructible_from_the_root() -> None:
    """swap_meshes returns a MultiSwapReport: a caller names it from the root, and each of its
    objects is a SwapReport with the object's name and whether it was added."""
    one = SwapReport(1, None, (2, 2, 2), False, name="puff")
    report: MultiSwapReport = MultiSwapReport(objects=(one,), removed=0)
    assert report.objects[0].name == "puff" and report.objects[0].added and report.added == 1
    assert SwapReport(1, (1, 1, 1), (2, 2, 2), False).name is None


def test_read_project_objects_types_as_list_of_mesh_object(one_box_project: LocalPath) -> None:
    """The annotation the rename was for: read_project_objects' result assigned to list[MeshObject]
    — the root type — with each object carrying the span of its <mesh> element in its file's
    bytes."""
    objects: list[MeshObject] = read_project_objects(one_box_project)
    (obj,) = objects
    assert obj.file == "3D/Objects/object_1.model" and obj.id == "1"
    assert obj.world.apply((0, 0, 0)) == (0, 0, 1)

    with zipfile.ZipFile(str(one_box_project)) as z:
        text = z.read(obj.file).decode()
    _, start, end = obj.mesh_span
    region = text[start:end]
    assert region.startswith("<mesh>") and region.endswith("</mesh>")
