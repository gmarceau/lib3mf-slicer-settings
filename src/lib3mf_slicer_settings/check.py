"""Checking that the references inside a 3MF all resolve.

`check_project` lists what is broken in a 3MF: an XML entry that doesn't parse, an object id
used twice in one model file, a component p:path to a missing entry or with no rel, a
model_settings.config record naming an object or build item the root model doesn't have.
swap_mesh and swap_meshes run the same check on the package they are about to write, and
refuse to write a broken one.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Mapping

from ._xmledit import PROD_NS, RELS_NS, _q
from ._zip import read_package
from .common import DEFAULT_ROOT_MODEL, MODEL_RELS, MODEL_SETTINGS, StrPath


def check_project(path: StrPath) -> list[str]:
    """What is broken in the 3MF at `path` (`_problems`), one line each; empty when nothing is."""
    return _problems(read_package(path).contents)


def _is_xml(name: str, data: bytes) -> bool:
    """Whether entry `name` should be XML: a .model, .rels or .xml, or a .config that starts
    like XML (project_settings.config is JSON)."""
    if name.endswith((".model", ".rels", ".xml")):
        return True
    return name.endswith(".config") and data.lstrip().startswith(b"<")


def _problems(entries: Mapping[str, bytes]) -> list[str]:
    """What is broken in the zip entries `entries`: every XML entry parses; object ids are
    unique in each model file; every component p:path names an entry listed in
    3D/_rels/3dmodel.model.rels; every model_settings.config <object> names a root object, its
    <part>s components of that object, and its <model_instance>s and <assemble_item>s objects a
    build item places."""
    problems: list[str] = []
    trees: dict[str, ET.Element] = {}
    for name, data in entries.items():
        if _is_xml(name, data):
            try:
                trees[name] = ET.fromstring(data)
            except ET.ParseError as e:
                problems.append(f"{name}: not well-formed XML ({e})")

    rels = trees.get(MODEL_RELS)
    relationships = [] if rels is None else rels.iter(_q("Relationship", RELS_NS))
    targets = {r.get("Target", "").lstrip("/") for r in relationships}
    for name, tree in trees.items():
        if not name.endswith(".model"):
            continue
        ids = [o.get("id") for o in tree.iter(_q("object"))]
        problems += [
            f"{name}: object id {oid} used {ids.count(oid)} times" for oid in dict.fromkeys(ids) if ids.count(oid) > 1
        ]
        for component in tree.iter(_q("component")):
            if (path := component.get(_q("path", PROD_NS))) is None:
                continue
            if path.lstrip("/") not in entries:
                problems.append(f"{name}: component p:path {path} names no entry")
            elif path.lstrip("/") not in targets:
                problems.append(f"{name}: component p:path {path} has no rel in {MODEL_RELS}")

    root, settings = trees.get(DEFAULT_ROOT_MODEL), trees.get(MODEL_SETTINGS)
    if root is None or settings is None:
        return problems
    components = {
        o.get("id"): {c.get("objectid") for c in o.iter(_q("component"))} for o in root.iter(_q("object"))
    }
    placed = {i.get("objectid") for i in root.iter(_q("item"))}
    for obj in settings.findall("object"):
        oid = obj.get("id")
        if oid not in components:
            problems.append(f"{MODEL_SETTINGS}: <object> {oid} names no root object")
            continue
        if components[oid]:
            problems += [
                f"{MODEL_SETTINGS}: <part> {part.get('id')} of <object> {oid} names none of its components"
                for part in obj.findall("part")
                if part.get("id") not in components[oid]
            ]
    for instance in settings.iter("model_instance"):
        object_id = next((m.get("value") for m in instance.findall("metadata") if m.get("key") == "object_id"), None)
        if object_id not in placed:
            problems.append(f"{MODEL_SETTINGS}: <model_instance> of object {object_id} names no build item")
    for item in settings.iter("assemble_item"):
        if item.get("object_id") not in placed:
            problems.append(f"{MODEL_SETTINGS}: <assemble_item> of object {item.get('object_id')} names no build item")
    return problems
