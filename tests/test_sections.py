"""Smoke tests for the shipped SECTION_OF table (src/.../sections.py).

test_settings.py monkeypatches SECTION_OF away, so the generated table is
never asserted there; these tests import the real one so a bad regeneration
of sections.py fails instead of shipping with task check green.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from lib3mf_slicer_settings import sections
from lib3mf_slicer_settings.section import Section
from lib3mf_slicer_settings.sections import SECTION_OF

STABLE: Mapping[str, Section] = {
    "layer_height": Section.PROCESS,
    "fan_max_speed": Section.FILAMENT,
    "nozzle_diameter": Section.PRINTER,
}

# A dozen well-known keys per section, read off the shipped table: enough to
# catch a systematic mix-up without hardcoding the 700 lines of sections.py.
WELL_KNOWN: Mapping[Section, tuple[str, ...]] = {
    Section.PROCESS: (
        "layer_height",
        "inital_layer_height",
        "line_width",
        "wall_loops",
        "sparse_infill_density",
        "sparse_infill_pattern",
        "top_shell_layers",
        "bottom_shell_layers",
        "enable_support",
        "support_type",
        "brim_width",
        "bridge_speed",
    ),
    Section.FILAMENT: (
        "filament_type",
        "filament_diameter",
        "filament_flow_ratio",
        "nozzle_temperature",
        "fan_max_speed",
        "close_fan_the_first_x_layers",
        "fan_cooling_layer_time",
        "full_fan_speed_layer",
        "slow_down_for_layer_cooling",
        "chamber_temperature",
        "hot_plate_temp",
        "temperature_vitrification",
    ),
    Section.PRINTER: (
        "nozzle_diameter",
        "nozzle_type",
        "gcode_flavor",
        "max_layer_height",
        "min_layer_height",
        "machine_max_acceleration_extruding",
        "printable_area",
        "printable_height",
        "printer_model",
        "printer_variant",
        "retraction_length",
        "z_offset",
    ),
}

# One entry of the dict literal in sections.py, e.g. "    'brim_width': Section.PROCESS,".
ENTRY = re.compile(r"^    '([^']+)': Section\.([A-Z]+),$", re.MULTILINE)


def test_stable_keys_are_marked_in_their_section() -> None:
    assert {key: SECTION_OF[key] for key in STABLE} == STABLE


def test_all_three_sections_have_keys() -> None:
    assert set(SECTION_OF.values()) == set(Section)


def test_a_dozen_well_known_keys_per_section_resolve() -> None:
    for section, keys in WELL_KNOWN.items():
        assert len(keys) >= 12
        for key in keys:
            assert SECTION_OF[key] == section, key


def test_no_key_is_duplicated_or_contradictory() -> None:
    """A repeated key in the dict literal silently collapses; the source must have none."""
    entries = ENTRY.findall(Path(sections.__file__).read_text(encoding="utf-8"))
    assert len(entries) == len(SECTION_OF)
    for key, name in entries:
        assert SECTION_OF[key] == Section[name], key
