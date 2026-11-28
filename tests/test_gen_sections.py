"""tools/gen_sections.py on a fake <profiles>/<vendor>/{process,filament,machine}/ tree."""

from __future__ import annotations

import importlib.util
import json
from types import ModuleType
from typing import Any

from plumbum.path.local import LocalPath

from lib3mf_slicer_settings.section import Section

from .conftest import REAL_ROOT


def _load_tool() -> ModuleType:
    """Imports tools/gen_sections.py (tools/ is not a package)."""
    path = REAL_ROOT / "tools" / "gen_sections.py"
    spec = importlib.util.spec_from_file_location("gen_sections", str(path))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gen = _load_tool()


def profile(root: LocalPath, relative: str, kind: str, *keys: str) -> None:
    """Writes <root>/<relative> as a profile of type `kind` holding `keys`."""
    path = root / relative
    path.dirname.mkdir()
    data: dict[str, Any] = {"type": kind, "name": path.stem, "inherits": "base", **dict.fromkeys(keys, "1")}
    path.write(json.dumps(data), encoding="utf-8")


def fake_tree(root: LocalPath) -> LocalPath:
    profile(root, "V/process/p.json", "process", "layer_height", "speed")
    profile(root, "V/filament/f.json", "filament", "nozzle_temperature")
    profile(root, "V/filament/BRAND/g.json", "filament", "filament_flow_ratio")
    profile(root, "V/machine/m.json", "machine", "nozzle_diameter", "shared")
    profile(root, "V/machine/model.json", "machine_model", "bed_model", "model_id")
    profile(root, "V/process/q.json", "process", "shared")
    (root / "V.json").write("{}", encoding="utf-8")
    return root


def test_profile_keys_reads_nested_folders_and_skips_meta_keys(tmp: LocalPath) -> None:
    root = fake_tree(tmp)
    assert gen.profile_keys(root, "filament") == {"nozzle_temperature", "filament_flow_ratio"}
    assert gen.profile_keys(root, "process") == {"layer_height", "speed", "shared"}


def test_profile_keys_skips_profiles_of_other_types(tmp: LocalPath) -> None:
    root = fake_tree(tmp)
    assert gen.profile_keys(root, "machine") == {"nozzle_diameter", "shared"}


def test_profile_keys_ignores_unreadable_json_and_files_outside_sections(tmp: LocalPath) -> None:
    root = fake_tree(tmp)
    (root / "V" / "process" / "bad.json").write("{not json", encoding="utf-8")
    (root / "V" / "process" / "list.json").write("[1]", encoding="utf-8")
    profile(root, "V/other/o.json", "process", "stray")
    assert gen.profile_keys(root, "process") == {"layer_height", "speed", "shared"}


def test_ambiguous_keys_are_those_in_more_than_one_kind() -> None:
    found = {"process": {"a", "shared"}, "filament": {"b"}, "machine": {"shared", "c"}}
    assert gen.ambiguous_keys(found) == {"shared"}


def run_generated(text: str) -> dict[str, Section]:
    """Executes the generated sections.py text as a module of the package and returns its SECTION_OF."""
    scope: dict[str, Any] = {"__package__": "lib3mf_slicer_settings"}
    exec(text, scope)  # noqa: S102 - the generated module is one assignment
    table: dict[str, Section] = scope["SECTION_OF"]
    return table


def test_render_leaves_out_ambiguous_keys_and_lists_them(tmp: LocalPath) -> None:
    found = {section: gen.profile_keys(fake_tree(tmp), section) for section in gen.SECTIONS}
    text: str = gen.render(found, "fake profiles")
    assert run_generated(text) == {
        "layer_height": Section.PROCESS,
        "speed": Section.PROCESS,
        "nozzle_temperature": Section.FILAMENT,
        "filament_flow_ratio": Section.FILAMENT,
        "nozzle_diameter": Section.PRINTER,
    }
    assert "from fake profiles" in text
    assert "left out: shared." in text


def test_render_escapes_keys() -> None:
    found = {"process": {'we"ird\\key'}, "filament": set(), "machine": set()}
    assert run_generated(gen.render(found, "x")) == {'we"ird\\key': Section.PROCESS}


def test_sections_map_to_section_members_by_profile_type() -> None:
    assert {kind: Section[name].value for kind, name in gen.SECTIONS.items()} == {kind: kind for kind in gen.SECTIONS}


def test_counts_exclude_ambiguous_keys() -> None:
    found = {"process": {"a", "shared"}, "filament": {"b"}, "machine": {"shared", "c"}}
    assert gen.counts(found) == {"process": 1, "filament": 1, "machine": 1}
