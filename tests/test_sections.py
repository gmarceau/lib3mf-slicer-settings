"""Tests for the hand-written baseline of src/.../sections.py: the section table that
settings.py marks changed keys with. (The 709-key generated table and its generator are gone.)

test_settings.py monkeypatches settings.section_of away, so the baseline itself is never asserted
there; these tests hold it to its shape: 39 keys, no key in two sections, the four keys the old
generator found ambiguous (in more than one kind of profile) kept out, and an apply marking
through the real baseline.
"""

from __future__ import annotations

import zipfile

import pytest
from plumbum.path.local import LocalPath

from lib3mf_slicer_settings import apply_print_settings, read_print_settings
from lib3mf_slicer_settings.section import Section
from lib3mf_slicer_settings.sections import BASELINE, _BASELINE, section_of

# The four keys the old generator found in more than one kind of profile: left out of the
# baseline on purpose, like the generated table left them out (they stay unclassified).
AMBIGUOUS = (
    "include",
    "material_flow_dependent_temperature",
    "material_flow_temp_graph",
    "pre_start_fan_time",
)


def test_baseline_holds_the_keys_a_script_sets() -> None:
    """39 keys, all three sections, every key unique across sections, the ambiguous four out."""
    assert len(BASELINE) == 39
    assert sum(len(keys) for _section, keys in _BASELINE) == len(BASELINE)  # no key in two sections
    assert set(BASELINE.values()) == set(Section)
    assert not (set(AMBIGUOUS) & set(BASELINE))
    assert section_of("layer_height") is Section.PROCESS
    assert section_of("fan_max_speed") is Section.FILAMENT
    assert section_of("nozzle_diameter") is Section.PRINTER


def test_unknown_keys_are_none_not_a_guess() -> None:
    assert section_of("made_up_key") is None
    assert section_of("brim_ears_detection_length") is None  # in the slicer's profiles, not here


def test_apply_marks_changed_keys_through_the_baseline(tmp: LocalPath) -> None:
    """The settings module's own section_of, unpatched: a changed baseline key is marked as
    changed from the preset, in the slot of its section."""
    path = tmp / "proj.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(
            "Metadata/project_settings.config",
            '{"layer_height": "0.2", "wall_loops": "5", "different_settings_to_system": ["", "", ""]}',
        )
    report = apply_print_settings(path, {"layer_height": 0.28, "wall_loops": 3})
    assert read_print_settings(path)["different_settings_to_system"] == ["layer_height;wall_loops", "", ""]
    assert report.changes["layer_height"].marked and report.changes["wall_loops"].marked
    assert report.unclassified == []


def test_apply_leaves_unknown_keys_unclassified_not_unmarked(tmp: LocalPath) -> None:
    path = tmp / "proj.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Metadata/project_settings.config", '{"layer_height": "0.2", "brim_ears_detection_length": "5"}')
    report = apply_print_settings(path, {"brim_ears_detection_length": 3})
    assert read_print_settings(path)["brim_ears_detection_length"] == "3"  # applied all the same
    assert read_print_settings(path).get("different_settings_to_system") is None  # nothing marked
    assert report.unclassified == ["brim_ears_detection_length"]
    assert not report.changes["brim_ears_detection_length"].marked


@pytest.mark.parametrize("key", sorted(AMBIGUOUS))
def test_the_ambiguous_keys_stay_unclassified(key: str) -> None:
    assert section_of(key) is None
