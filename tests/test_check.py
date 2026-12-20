"""check_project: every reference in a 3MF resolves (check.py), and swaps refuse to write a
package where one doesn't."""

from __future__ import annotations

import pytest
from plumbum.path.local import LocalPath

from lib3mf_slicer_settings import ThreeMFError, check_project, swap_mesh
from lib3mf_slicer_settings.testing import box, creality_project, named_project, plain_3mf

from .conftest import IDENTITY_AT, replace_entry, swap_meshes, zip_entries

A, B = box((-1, -1, -1), (1, 1, 1)), box((-2, -3, -4), (2, 3, 4))
TWO = [(A, IDENTITY_AT.format(x=100, y=100, z=1), "alpha"), (B, IDENTITY_AT.format(x=150, y=100, z=4), "beta")]
ROOT, RELS, SETTINGS = "3D/3dmodel.model", "3D/_rels/3dmodel.model.rels", "Metadata/model_settings.config"


def _edit(path: LocalPath, name: str, old: str, new: str) -> None:
    text = zip_entries(path)[name].decode()
    assert old in text
    replace_entry(path, name, text.replace(old, new, 1))


def test_the_builders_projects_are_clean(tmp: LocalPath) -> None:
    named_project(tmp / "named.3mf", TWO)
    creality_project(tmp / "one.3mf", [(A, IDENTITY_AT.format(x=0, y=0, z=1))])
    plain_3mf(tmp / "plain.3mf", A)
    for name in ("named.3mf", "one.3mf", "plain.3mf"):
        assert check_project(tmp / name) == [], name


@pytest.mark.parametrize(
    ("name", "old", "new", "problem"),
    [
        (SETTINGS, "</config>", "", f"{SETTINGS}: not well-formed XML"),
        ("3D/Objects/object_2.model", 'id="2"', 'id="2"><mesh/></object><object id="2"', "object id 2 used 2 times"),
        (ROOT, 'p:path="/3D/Objects/object_2.model"', 'p:path="/3D/Objects/gone.model"', "p:path /3D/Objects/gone.model names no entry"),
        (RELS, 'Target="/3D/Objects/object_2.model"', 'Target="/3D/Objects/other.model"', f"p:path /3D/Objects/object_2.model has no rel in {RELS}"),
        (SETTINGS, '<object id="102"', '<object id="999"', "<object> 999 names no root object"),
        (SETTINGS, '<part id="2"', '<part id="7"', "<part> 7 of <object> 102 names none of its components"),
        (SETTINGS, '<metadata key="object_id" value="102"/>', '<metadata key="object_id" value="9"/>', "<model_instance> of object 9 names no build item"),
        (SETTINGS, 'assemble_item object_id="102"', 'assemble_item object_id="9"', "<assemble_item> of object 9 names no build item"),
    ],
    ids=["bad XML", "duplicate id", "missing entry", "no rel", "settings object", "settings part", "plate instance", "assemble item"],
)
def test_check_project_finds_each_broken_reference(tmp: LocalPath, name: str, old: str, new: str, problem: str) -> None:
    project = tmp / "named.3mf"
    named_project(project, TWO)
    _edit(project, name, old, new)
    problems = check_project(project)
    assert len(problems) == 1 and problem in problems[0], problems


def test_swaps_refuse_to_write_broken_references(tmp: LocalPath) -> None:
    """The check runs on the package a swap is about to write: a project whose settings name a
    missing object is refused, and left untouched."""
    project = tmp / "named.3mf"
    named_project(project, TWO)
    _edit(project, SETTINGS, '<object id="102"', '<object id="999"')
    before = zip_entries(project)
    with pytest.raises(ThreeMFError, match=r"broken references: .*<object> 999 names no root object"):
        swap_meshes(project, [A, B])
    assert zip_entries(project) == before

    one = tmp / "one.3mf"
    creality_project(one, [(A, IDENTITY_AT.format(x=0, y=0, z=1))])
    _edit(one, SETTINGS, '<part id="1"', '<part id="77"')
    before = zip_entries(one)
    with pytest.raises(ThreeMFError, match="names none of its components"):
        swap_mesh(one, B)
    assert zip_entries(one) == before
