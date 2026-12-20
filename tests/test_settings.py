from __future__ import annotations

import json
import re
from collections.abc import Callable

import pytest
from plumbum.path.local import LocalPath

from lib3mf_slicer_settings import (
    Change,
    SettingsReport,
    SettingValue,
    Stored,
    ThreeMFError,
    apply_print_settings,
    read_print_settings,
)
from lib3mf_slicer_settings.section import Section
from lib3mf_slicer_settings.settings import (
    RESERVED_KEYS,
    ChangedFromPreset,
    _check_keys,
    _update_config,
    dump_project_settings,
)
from lib3mf_slicer_settings.testing import box, creality_project, creality_settings, plain_3mf, settings_json

from .conftest import zip_entries

SETTINGS = "Metadata/project_settings.config"
PLACED = "1 0 0 0 1 0 0 0 1 0 0 1"

CREALITY_SETTINGS = """\
{
    "accel_to_decel_enable": "1",
    "activate_air_filtration": [
        "0",
        "0"
    ],
    "different_settings_to_system": [
        "enable_prime_tower;layer_height;wall_loops;bottom_shell_layers;brim_type;brim_width",
        "",
        "",
        ""
    ],
    "fan_max_speed": [
        "90",
        "90"
    ],
    "layer_height": "0.16",
    "machine_end_gcode": "{if print_sequence == \\"by object\\"}\\nG91\\nG1 X2 Y2 Z1 F24000\\nG90\\nG1 Z{max_layer_z+2} F600\\n{endif}\\nEND_PRINT",
    "printer_notes": "Buse de 0,4 mm à l'Ouest",
    "wall_loops": "3"
}
"""
"""An excerpt of what Creality Print 7.3 saves in project_settings.config: keys, order and layout
as saved (lists, escaped quotes and newlines, 4-space indent, trailing newline). Only
`printer_notes` is made up: no project at hand holds a non-ASCII value, so that the slicers write
one as raw UTF-8 is assumed, not checked against a real file."""

CREALITY_SETTINGS_APPLIED = """\
{
    "accel_to_decel_enable": "1",
    "activate_air_filtration": [
        "0",
        "0"
    ],
    "different_settings_to_system": [
        "enable_prime_tower;layer_height;wall_loops;bottom_shell_layers;brim_type;brim_width",
        "fan_max_speed",
        "fan_max_speed",
        ""
    ],
    "fan_max_speed": [
        "60",
        "60"
    ],
    "layer_height": "0.2",
    "machine_end_gcode": "{if print_sequence == \\"by object\\"}\\nG91\\nG1 X2 Y2 Z1 F24000\\nG90\\nG1 Z{max_layer_z+2} F600\\n{endif}\\nEND_PRINT",
    "printer_notes": "Buse de 0,4 mm à l'Ouest",
    "wall_loops": "3"
}
"""
"""CREALITY_SETTINGS after setting layer_height to 0.2 and fan_max_speed to 60: only those values
and the preset slots change."""


def project(tmp: LocalPath, filaments: int = 1) -> LocalPath:
    path = tmp / "proj.3mf"
    creality_project(path, [(box((-1, -1, -1), (1, 1, 1)), PLACED)], settings=settings_json(creality_settings(filaments)))
    return path


def stored(path: LocalPath) -> dict[str, Stored]:
    return read_print_settings(path)


def test_sets_scalars_and_lists_and_keeps_everything_else(tmp: LocalPath) -> None:
    path = project(tmp)
    before = zip_entries(path)

    report = apply_print_settings(
        path, {"wall_loops": 5, "sparse_infill_density": "40%", "layer_height": 0.2, "outer_wall_speed": 100}
    )

    after = zip_entries(path)
    assert list(after) == list(before)
    assert all(after[n] == before[n] for n in before if n != SETTINGS)
    settings = stored(path)
    assert settings["wall_loops"] == "5"
    assert settings["sparse_infill_density"] == "40%"
    assert settings["layer_height"] == "0.2"
    assert settings["outer_wall_speed"] == ["100"]
    assert report.changed["wall_loops"] == ("2", "5")
    assert report.changed["outer_wall_speed"] == (["200"], ["100"])
    assert report.unclassified == []
    assert report.changes["wall_loops"] == Change("2", "5", Section.PROCESS, True)
    assert report.changes["outer_wall_speed"] == Change(["200"], ["100"], Section.PROCESS, True)


def config(filaments: int = 1) -> dict[str, Stored]:
    return dict(creality_settings(filaments))


def test_marks_changed_keys_in_the_right_preset_slot() -> None:
    updated, _report = _update_config(
        config(filaments=2), {"wall_loops": 5, "fan_max_speed": 50, "retraction_length": 1.2, "skirt_loops": 1}
    )
    assert updated["different_settings_to_system"] == [
        "skirt_loops;sparse_infill_pattern;wall_loops",  # existing keys kept, no duplicates
        "fan_max_speed",
        "fan_max_speed",
        "retraction_length",
    ]
    assert updated["fan_max_speed"] == ["50", "50"]


def test_changed_from_preset_parse_add_and_to_slots() -> None:
    preset = ChangedFromPreset.parse(["skirt_loops", "", "", ""])
    assert preset is not None
    assert (preset.process, preset.filaments, preset.printer) == ("skirt_loops", ["", ""], "")
    preset.add("wall_loops", Section.PROCESS)
    preset.add("wall_loops", Section.PROCESS)  # a slot lists a key once
    preset.add("fan_max_speed", Section.FILAMENT)
    preset.add("retraction_length", Section.PRINTER)
    assert preset.to_slots() == ["skirt_loops;wall_loops", "fan_max_speed", "fan_max_speed", "retraction_length"]


@pytest.mark.parametrize("slots", [None, [], ["a", "b"], ["a", "b", 3], "a;b;c"])
def test_changed_from_preset_parse_rejects_unusable_slots(slots: Stored | None) -> None:
    assert ChangedFromPreset.parse(slots) is None


@pytest.mark.parametrize(
    ("process", "filaments", "printer", "message"),
    [
        ("skirt_loops", [], "retraction_length", "at least one filament slot"),
        ("skirt_loops", ["fan_max_speed", 3], "retraction_length", "must all be strings"),
    ],
)
def test_changed_from_preset_construction_rejects_invalid_states(
    process: str, filaments: list[str], printer: str, message: str
) -> None:
    # an empty filament list would make add(FILAMENT) silently mark nothing while _mark_changed
    # still reports marked=True, and to_slots() would write a list parse() itself rejects — the
    # next apply would silently stop marking
    with pytest.raises(ValueError, match=message):
        ChangedFromPreset(process, filaments, printer)


def test_changed_from_preset_round_trips_through_to_slots_and_parse() -> None:
    preset = ChangedFromPreset.parse(["skirt_loops", "", "retraction_length"])
    assert preset is not None
    preset.add("wall_loops", Section.PROCESS)
    preset.add("fan_max_speed", Section.FILAMENT)
    out = preset.to_slots()
    assert out == ["skirt_loops;wall_loops", "fan_max_speed", "retraction_length"]
    # to_slots() writes a list parse() accepts (at least process + filaments + printer): the next
    # apply keeps marking changed keys instead of silently stopping
    again = ChangedFromPreset.parse(out)
    assert again is not None and again.to_slots() == out


def test_reports_keys_it_cannot_classify() -> None:
    updated, report = _update_config(config(), {"unknown_to_the_profiles": 1})
    assert report.unclassified == ["unknown_to_the_profiles"]
    assert report.changes["unknown_to_the_profiles"] == Change("0", "1", None, False)
    assert updated["unknown_to_the_profiles"] == "1"


def test_formats_values_like_the_slicer() -> None:
    updated, _ = _update_config(
        config(filaments=2), {"enable_support": True, "layer_height": 0.12000000001, "fan_max_speed": [40, 60.0]}
    )
    assert updated["enable_support"] == "1"
    assert updated["layer_height"] == "0.12"
    assert updated["fan_max_speed"] == ["40", "60"]


def test_unknown_keys_are_an_error_with_a_hint() -> None:
    with pytest.raises(ThreeMFError, match=r"^unknown setting\(s\): wall_loop \(did you mean wall_loops\?\), zzz$"):
        _check_keys(config(), ["layer_height", "wall_loop", "zzz"])


@pytest.mark.parametrize("key", sorted(RESERVED_KEYS))
def test_reserved_keys_are_an_error(key: str) -> None:
    with pytest.raises(ThreeMFError, match=rf"reserved setting\(s\).*: {key}$"):
        _check_keys(config(), ["wall_loops", key])


def test_empty_list_in_the_project_is_an_error() -> None:
    settings: dict[str, Stored] = {**config(), "extra_list": []}
    with pytest.raises(ThreeMFError, match=r"extra_list.*empty list.*nothing to fill"):
        _update_config(settings, {"extra_list": 1})


def test_update_config_is_pure_no_partial_application() -> None:
    settings: dict[str, Stored] = {**config(), "extra_list": []}
    pristine: dict[str, Stored] = {**config(), "extra_list": []}
    # wall_loops would apply, extra_list raises: nothing is applied, not even wall_loops
    with pytest.raises(ThreeMFError, match="extra_list.*empty list"):
        _update_config(settings, {"wall_loops": 5, "extra_list": 1})
    assert settings == pristine
    updated, report = _update_config(settings, {"wall_loops": 5})
    assert updated is not settings and updated["wall_loops"] == "5"
    assert report.changed == {"wall_loops": ("2", "5")}
    assert settings == pristine  # the caller's dict is never touched, on error or on success


@pytest.mark.parametrize(
    ("settings", "message"),
    [({"fan_max_speed": [1, 2]}, "expected 1 values"), ({"wall_loops": [1, 2]}, "single value")],
)
def test_value_shape_must_match(settings: dict[str, SettingValue], message: str) -> None:
    with pytest.raises(ThreeMFError, match=message):
        _update_config(config(), settings)


def test_no_change_reports_nothing() -> None:
    updated, report = _update_config(
        config(), {"wall_loops": 2, "sparse_infill_density": "15%", "outer_wall_speed": 200}
    )
    assert report == SettingsReport() and report.changes == {} and updated == config()


def test_configs_without_the_preset_list_still_work() -> None:
    settings: dict[str, Stored] = {"layer_height": "0.2", "wall_loops": "5"}
    updated, report = _update_config(settings, {"wall_loops": 3})
    assert report.changed == {"wall_loops": ("5", "3")} and report.unclassified == []
    # the key is classified, but the project has no preset list to mark it in: not unclassified,
    # yet not marked either (what the coarse (changed, unclassified) report couldn't tell apart)
    assert report.changes["wall_loops"] == Change("5", "3", Section.PROCESS, False)
    assert updated == {"layer_height": "0.2", "wall_loops": "3"} and settings == {
        "layer_height": "0.2",
        "wall_loops": "5",
    }


@pytest.mark.parametrize("write", [dump_project_settings, settings_json], ids=["library", "testing"])
def test_settings_are_written_like_creality_print_writes_them(write: Callable[[dict[str, Stored]], str]) -> None:
    assert write(json.loads(CREALITY_SETTINGS)) == CREALITY_SETTINGS


def test_apply_keeps_the_layout_creality_print_saved(tmp: LocalPath) -> None:
    path = tmp / "proj.3mf"
    creality_project(path, [(box((-1, -1, -1), (1, 1, 1)), PLACED)], settings=CREALITY_SETTINGS)

    apply_print_settings(path, {"layer_height": 0.2, "fan_max_speed": 60})

    assert zip_entries(path)[SETTINGS].decode() == CREALITY_SETTINGS_APPLIED


def test_unknown_keys_are_an_error_and_nothing_is_written(tmp: LocalPath) -> None:
    path = project(tmp)
    before = zip_entries(path)
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: unknown setting\(s\): wall_loop \(did you"):
        apply_print_settings(path, {"layer_height": 0.2, "wall_loop": 5})
    assert zip_entries(path) == before


def test_reserved_keys_are_an_error_and_nothing_is_written(tmp: LocalPath) -> None:
    path = project(tmp)
    before = zip_entries(path)
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: reserved setting\(s\).*: print_settings_id$"):
        apply_print_settings(path, {"wall_loops": 5, "print_settings_id": "x"})
    assert zip_entries(path) == before


def test_bad_value_is_an_error_and_nothing_is_written(tmp: LocalPath) -> None:
    path = project(tmp)
    before = zip_entries(path)
    # a value-shape error carries the project prefix, like every apply error
    with pytest.raises(
        ThreeMFError, match=rf"^{re.escape(str(path))}: wall_loops: takes a single value, got a list$"
    ):
        apply_print_settings(path, {"layer_height": 0.2, "wall_loops": [1, 2]})
    assert zip_entries(path) == before


def test_no_change_leaves_the_file_untouched(tmp: LocalPath) -> None:
    path = project(tmp)
    stamp = path.stat().st_mtime_ns
    report = apply_print_settings(path, {"wall_loops": 2, "sparse_infill_density": "15%", "outer_wall_speed": 200})
    assert report.changed == {} and path.stat().st_mtime_ns == stamp


def test_keeps_the_files_own_formatting(tmp: LocalPath) -> None:
    path = tmp / "proj.3mf"
    creality_project(path, [(box((-1, -1, -1), (1, 1, 1)), PLACED)])  # {"layer_height": "0.2", "wall_loops": "5"}
    report = apply_print_settings(path, {"wall_loops": 3})
    assert report.changed == {"wall_loops": ("5", "3")}
    # compact, and no trailing newline: kept as is, only the changed value's bytes are swapped
    assert zip_entries(path)[SETTINGS].decode() == '{"layer_height": "0.2", "wall_loops": "3"}'


@pytest.mark.parametrize("space", ["", " "], ids=["no-space", "space-before-colon"])
def test_rewrites_only_the_changed_values_not_the_formatting(tmp: LocalPath, space: str) -> None:
    path = tmp / "proj.3mf"
    original = (
        f'{{\r\n  "layer_height"{space}: "0.2",\r\n  "wall_loops"{space}: "5",\r\n'
        f'  "fan_max_speed"{space}: ["90"],\r\n  "different_settings_to_system"{space}: ["", "", ""]\r\n}}'
    )
    creality_project(path, [(box((-1, -1, -1), (1, 1, 1)), PLACED)], settings=original)
    report = apply_print_settings(path, {"wall_loops": 3, "fan_max_speed": [30]})
    # 2-space indent, CRLF, no trailing newline, a space before the colon or none: everything but
    # the changed values is kept as is
    assert zip_entries(path)[SETTINGS].decode() == (
        f'{{\r\n  "layer_height"{space}: "0.2",\r\n  "wall_loops"{space}: "3",\r\n'
        f'  "fan_max_speed"{space}: ["30"],\r\n  "different_settings_to_system"{space}: '
        f'["wall_loops", "fan_max_speed", ""]\r\n}}'
    )
    assert report.changes["fan_max_speed"] == Change(["90"], ["30"], Section.FILAMENT, True)


@pytest.mark.parametrize(
    ("indent", "eol"), [("  ", "\r\n"), ("\t", "\n"), ("    ", "\r\n")], ids=["2-space-crlf", "tabs-lf", "4-space-crlf"]
)
def test_multiline_list_values_keep_their_layout(tmp: LocalPath, indent: str, eol: str) -> None:
    path = tmp / "proj.3mf"
    original = eol.join(
        [
            "{",
            f'{indent}"layer_height": "0.2",',
            f'{indent}"wall_loops": "5",',
            f'{indent}"fan_max_speed": [',
            f'{indent}{indent}"90"',
            f'{indent}],',
            f'{indent}"different_settings_to_system": [',
            f'{indent}{indent}"",',
            f'{indent}{indent}"",',
            f'{indent}{indent}""',
            f'{indent}]',
            "}",
        ]
    )
    creality_project(path, [(box((-1, -1, -1), (1, 1, 1)), PLACED)], settings=original)
    report = apply_print_settings(path, {"wall_loops": 3, "fan_max_speed": [30]})
    # 4-space, 2-space or tab indent, LF or CRLF, no trailing newline: the multi-line list values
    # keep their layout — the user-set fan_max_speed, and the preset-slot list the apply rewrites —
    # re-indented at their key's column, while the changed scalar stays on its line
    assert zip_entries(path)[SETTINGS].decode() == eol.join(
        [
            "{",
            f'{indent}"layer_height": "0.2",',
            f'{indent}"wall_loops": "3",',
            f'{indent}"fan_max_speed": [',
            f'{indent}{indent}"30"',
            f'{indent}],',
            f'{indent}"different_settings_to_system": [',
            f'{indent}{indent}"wall_loops",',
            f'{indent}{indent}"fan_max_speed",',
            f'{indent}{indent}""',
            f'{indent}]',
            "}",
        ]
    )
    assert report.changed == {"wall_loops": ("5", "3"), "fan_max_speed": (["90"], ["30"])}


def test_starts_the_preset_list_when_the_slicer_saved_none(tmp: LocalPath) -> None:
    """A project saved with nothing changed from its presets has no different_settings_to_system;
    without one the slicer reloads the presets over the applied values, so the apply starts it,
    one slot per filament."""
    settings = creality_settings(filaments=2)
    del settings["different_settings_to_system"]
    path = tmp / "proj.3mf"
    creality_project(path, [(box((-1, -1, -1), (1, 1, 1)), PLACED)], settings=settings_json(settings))
    report = apply_print_settings(path, {"wall_loops": 3, "fan_max_speed": 30})
    assert stored(path)["different_settings_to_system"] == ["wall_loops", "fan_max_speed", "fan_max_speed", ""]
    assert report.changes["wall_loops"].marked
    # the new list is appended inline after the last key, the rest of the file is kept as is
    assert zip_entries(path)[SETTINGS].decode().endswith(
        ',\n    "different_settings_to_system": ["wall_loops", "fan_max_speed", "fan_max_speed", ""]\n}\n'
    )


def test_adds_the_preset_list_keeping_the_formatting(tmp: LocalPath) -> None:
    path = tmp / "proj.3mf"
    original = '{\r\n  "wall_loops": "5",\r\n  "filament_settings_id": ["PETG"]\r\n}'
    creality_project(path, [(box((-1, -1, -1), (1, 1, 1)), PLACED)], settings=original)
    apply_print_settings(path, {"wall_loops": 3})
    assert zip_entries(path)[SETTINGS].decode() == (
        '{\r\n  "wall_loops": "3",\r\n  "filament_settings_id": ["PETG"],\r\n'
        '  "different_settings_to_system": ["wall_loops", "", ""]\r\n}'
    )


def test_no_preset_list_without_filament_presets_or_a_marked_key(tmp: LocalPath) -> None:
    path = tmp / "proj.3mf"
    creality_project(path, [(box((-1, -1, -1), (1, 1, 1)), PLACED)])  # {"layer_height": "0.2", "wall_loops": "5"}
    assert not apply_print_settings(path, {"wall_loops": 3}).changes["wall_loops"].marked
    assert "different_settings_to_system" not in stored(path)
    path = tmp / "proj2.3mf"
    creality_project(
        path, [(box((-1, -1, -1), (1, 1, 1)), PLACED)], settings='{"made_up": "1", "filament_settings_id": ["PETG"]}'
    )
    apply_print_settings(path, {"made_up": 2})  # unclassified: nothing to mark, no list started
    assert "different_settings_to_system" not in stored(path)


def test_read_print_settings(tmp: LocalPath) -> None:
    settings = read_print_settings(project(tmp))
    assert settings["wall_loops"] == "2" and settings["fan_max_speed"] == ["90"]


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ('{"wall_loops": ', "not valid UTF-8 JSON"),
        (b'{"name": "\xff"}', "not valid UTF-8 JSON"),
        ('["wall_loops"]', "not a JSON object"),
    ],
)
def test_unreadable_settings_are_a_threemf_error(tmp: LocalPath, settings: str | bytes, message: str) -> None:
    path = tmp / "proj.3mf"
    creality_project(path, [(box((-1, -1, -1), (1, 1, 1)), PLACED)], settings=settings)
    before = zip_entries(path)
    for call in (read_print_settings, lambda p: apply_print_settings(p, {"wall_loops": 5})):
        with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: {SETTINGS} is {message}"):
            call(path)
    assert zip_entries(path) == before


@pytest.mark.parametrize(
    "settings",
    ['{"wall_loops": 5}', '{"fan_max_speed": [30, 60]}', '{"layer_height": null}', '{"obj": {"a": "b"}}'],
)
def test_non_string_values_are_a_threemf_error(tmp: LocalPath, settings: str) -> None:
    path = tmp / "proj.3mf"
    creality_project(path, [(box((-1, -1, -1), (1, 1, 1)), PLACED)], settings=settings)
    before = zip_entries(path)
    for call in (read_print_settings, lambda p: apply_print_settings(p, {"wall_loops": 5})):
        with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: {SETTINGS}: non-string value\(s\)"):
            call(path)
    assert zip_entries(path) == before


def test_non_zip_is_a_threemf_error(tmp: LocalPath) -> None:
    path = tmp / "junk.3mf"
    path.write(b"not a zip at all", mode="wb")
    for call in (read_print_settings, lambda p: apply_print_settings(p, {"wall_loops": 5})):
        with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: not a zip"):
            call(path)


def test_missing_project_is_a_threemf_error(tmp: LocalPath) -> None:
    path = tmp / "missing.3mf"
    for call in (read_print_settings, lambda p: apply_print_settings(p, {"wall_loops": 5})):
        with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: can't read"):
            call(path)


def test_plain_3mf_has_no_settings(tmp: LocalPath) -> None:
    plain_3mf(tmp / "plain.3mf", box((0, 0, 0), (1, 1, 1)))
    with pytest.raises(ThreeMFError, match="not a Creality/Orca/Bambu project"):
        apply_print_settings(tmp / "plain.3mf", {"wall_loops": 5})
