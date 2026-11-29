"""The public type surface: a mypy --strict caller of the package root must be able to name what
the root hands out — read_project_objects returns list[MeshObject] and Change.section is a
Section, so both have to be importable from the root (and exported, since strict mode forbids
implicit re-exports), not reachable only through their private-feeling modules."""

from __future__ import annotations

import zipfile

from plumbum.path.local import LocalPath

from lib3mf_slicer_settings import MeshObject, Section, read_project_objects
from lib3mf_slicer_settings.testing import box, creality_project
from lib3mf_slicer_settings.threemf import Affine

IDENTITY_AT = "1 0 0 0 1 0 0 0 1 {x} {y} {z}"


def test_section_is_reachable_from_the_root() -> None:
    """Change.section is a Section, so a caller of apply_print_settings can annotate and compare
    with the enum from the package root, like the settings tests do with Section.PROCESS."""
    assert [s.value for s in Section] == ["process", "filament", "machine"]


def test_mesh_object_is_constructible_and_annotatable_from_the_root() -> None:
    """A caller can name MeshObject and build one from the root — fields included, the span a
    plain (start, end) tuple nobody needs a private type to write down."""
    obj: MeshObject = MeshObject(
        file="3D/Objects/object_1.model",
        id="1",
        mesh=box((0, 0, 0), (1, 1, 1)),
        painted=False,
        world=Affine(),
        mesh_span=(5, 9),
    )
    assert obj.file == "3D/Objects/object_1.model" and obj.id == "1"
    assert obj.painted is False and obj.mesh_span == (5, 9)


def test_read_project_objects_types_as_list_of_mesh_object(tmp: LocalPath) -> None:
    """The annotation the rename was for: read_project_objects' result assigned to list[MeshObject]
    — the root type — with each object carrying the span of its <mesh> element in its file's
    bytes."""
    project = tmp / "proj.3mf"
    creality_project(project, [(box((-1, -1, -1), (1, 1, 1)), IDENTITY_AT.format(x=0, y=0, z=1))])
    objects: list[MeshObject] = read_project_objects(project)
    (obj,) = objects
    assert obj.file == "3D/Objects/object_1.model" and obj.id == "1"
    assert obj.world.apply((0, 0, 0)) == (0, 0, 1)

    with zipfile.ZipFile(str(project)) as z:
        text = z.read(obj.file).decode()
    start, end = obj.mesh_span
    region = text[start:end]
    assert region.lstrip(" \t").startswith("<mesh>") and region.rstrip().endswith("</mesh>")
