"""Which keys of Metadata/project_settings.config are process, filament or printer settings.

The baseline below is hand-written: the keys a program realistically sets, a few dozen of them
(the generated 709-key table of slicer-profile keys is gone with its generator). A key outside it
is nobody's guess: its value is applied all the same, it just isn't marked as changed from the
preset (and shows up in SettingsReport.unclassified). The keys the old generator left out as
ambiguous (in more than one kind of profile) are left out here too.
"""

from __future__ import annotations

from .section import Section

_BASELINE: tuple[tuple[Section, tuple[str, ...]], ...] = (
    (
        Section.PROCESS,
        (
            "bottom_shell_layers",
            "bridge_speed",
            "brim_width",
            "enable_support",
            "inital_layer_height",
            "layer_height",
            "line_width",
            "outer_wall_speed",
            "skirt_loops",
            "sparse_infill_density",
            "sparse_infill_pattern",
            "support_type",
            "top_shell_layers",
            "top_surface_pattern",
            "wall_loops",
        ),
    ),
    (
        Section.FILAMENT,
        (
            "chamber_temperature",
            "close_fan_the_first_x_layers",
            "fan_cooling_layer_time",
            "fan_max_speed",
            "filament_diameter",
            "filament_flow_ratio",
            "filament_type",
            "full_fan_speed_layer",
            "hot_plate_temp",
            "nozzle_temperature",
            "slow_down_for_layer_cooling",
            "temperature_vitrification",
        ),
    ),
    (
        Section.PRINTER,
        (
            "gcode_flavor",
            "machine_max_acceleration_extruding",
            "max_layer_height",
            "min_layer_height",
            "nozzle_diameter",
            "nozzle_type",
            "printable_area",
            "printable_height",
            "printer_model",
            "printer_variant",
            "retraction_length",
            "z_offset",
        ),
    ),
)
"""The keys per section, as tuples so a duplicate can be asserted out, not silently collapsed."""

BASELINE: dict[str, Section] = {key: section for section, keys in _BASELINE for key in keys}
"""The built-in section table: 39 keys a script sets (unclassified beyond it, no guessing)."""


def section_of(key: str) -> Section | None:
    """The section `key` belongs to (process, filament or printer), or None when it is not in the
    baseline table: the classification settings.py marks changed keys with, and reports in
    SettingsReport.unclassified."""
    return BASELINE.get(key)
