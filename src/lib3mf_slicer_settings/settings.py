"""Read and change the print settings stored in a slicer project (Creality Print, OrcaSlicer,
Bambu Studio).

The settings are one flat JSON object in Metadata/project_settings.config, every value a string
("5", "40%", "0.2") or a list of strings (one per extruder or filament). The slicer also lists the
keys the user changed from the selected presets in `different_settings_to_system`: one ';'-joined
string for the process, one per filament, then one for the printer. `apply_print_settings` adds the
keys it changes there, so the slicer shows them as changed from the preset.
"""

from __future__ import annotations

import difflib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import TypeGuard

import pydash as py_

from ._zip import PROJECT_SETTINGS, Package, read_package, write_package
from .common import PathLike, ThreeMFError, format_number
from .section import Section
from .sections import SECTION_OF

DIFFERENT_KEYS = "different_settings_to_system"
RESERVED_KEYS = frozenset({DIFFERENT_KEYS, "print_settings_id", "filament_settings_id", "printer_settings_id"})
"""Keys that link the project to its presets; `apply_print_settings` refuses to set them."""

Scalar = str | int | float | bool
"""One setting value as the caller may give it (bools and numbers become strings)."""
SettingValue = Scalar | list[Scalar] | tuple[Scalar, ...]
"""A setting the caller sets: one value, or a list/tuple of them (one per extruder/filament)."""
Stored = str | list[str]
"""A setting as the slicers store it: one string, or one per extruder/filament."""


@dataclass(frozen=True)
class SettingsReport:
    changed: dict[str, tuple[Stored, Stored]] = field(default_factory=dict)
    """key -> (old value, new value), as stored in the file."""
    unclassified: list[str] = field(default_factory=list)
    """Changed keys not known as process, filament or printer settings, so not marked as changed
    from the preset (the slicer may show them as unchanged)."""


def _stored(value: Scalar) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, float):
        return format_number(value)
    return str(value)


def _new_value(key: str, old: Stored, value: SettingValue) -> Stored:
    if isinstance(old, list):
        if not old:
            raise ThreeMFError(f"{key}: the project stores an empty list for it, so there is nothing to fill")
        if not isinstance(value, (list, tuple)):
            return [_stored(value)] * len(old)  # one value for every extruder / filament
        if len(value) != len(old):
            raise ThreeMFError(f"{key}: expected {len(old)} values (one per extruder/filament), got {len(value)}")
        return [_stored(v) for v in value]
    if isinstance(value, (list, tuple)):
        raise ThreeMFError(f"{key}: takes a single value, got a list")
    return _stored(value)


def _is_stored(value: object) -> TypeGuard[Stored]:
    return isinstance(value, str) or (isinstance(value, list) and all(isinstance(v, str) for v in value))


def _validate(config: Mapping[str, object], project: PathLike) -> dict[str, Stored]:
    """The settings as the slicers store them: a string, or a list of strings, per key. A value of
    any other type is a ThreeMFError (the project is not what this library expects)."""
    bad: list[str] = []
    stored: dict[str, Stored] = {}
    for key, value in config.items():
        if _is_stored(value):
            stored[key] = value
        else:
            bad.append(key)
    if bad:
        raise ThreeMFError(
            f"{project}: {PROJECT_SETTINGS}: non-string value(s): {', '.join(sorted(bad))} "
            "(expected a string, or a list of strings, per key)"
        )
    return stored


def _load(project: PathLike) -> tuple[Package, str, dict[str, Stored]]:
    """The project's package, its settings text (kept for the rewrite) and the settings parsed and
    validated to Stored."""
    package = read_package(project)
    if PROJECT_SETTINGS not in package.contents:
        raise ThreeMFError(f"{project}: no {PROJECT_SETTINGS} (not a Creality/Orca/Bambu project)")
    try:
        text = package.contents[PROJECT_SETTINGS].decode("utf-8")
        parsed: object = json.loads(text)
    except ValueError as e:  # UnicodeDecodeError, JSONDecodeError
        raise ThreeMFError(f"{project}: {PROJECT_SETTINGS} is not valid UTF-8 JSON ({e})") from e
    if not isinstance(parsed, dict):
        raise ThreeMFError(f"{project}: {PROJECT_SETTINGS} is not a JSON object")
    return package, text, _validate(parsed, project)


def read_print_settings(project: PathLike) -> dict[str, Stored]:
    """Every setting of the project, as stored (strings, or lists of strings)."""
    return _load(project)[2]


def _mark_changed(config: dict[str, Stored], keys: list[str]) -> list[str]:
    """Adds `keys` to the right slot of different_settings_to_system. Returns those it couldn't place."""
    slots = config.get(DIFFERENT_KEYS)
    if not isinstance(slots, list) or len(slots) < 3 or not all(isinstance(s, str) for s in slots):
        return []  # no list to keep up to date
    targets_of = {
        Section.PROCESS: [0],
        Section.FILAMENT: list(range(1, len(slots) - 1)),
        Section.PRINTER: [len(slots) - 1],
    }
    unclassified: list[str] = []
    for key in keys:
        section = SECTION_OF.get(key)
        targets = targets_of[section] if section else []
        if not targets:
            unclassified.append(key)
        for i in targets:
            slots[i] = ";".join(py_.uniq([k for k in slots[i].split(";") if k] + [key]))
    return unclassified


def _check_keys(config: Mapping[str, Stored], keys: Iterable[str]) -> None:
    """Raises ThreeMFError if a key is reserved (RESERVED_KEYS) or not in `config` (with the
    closest known key as a hint)."""
    keys = list(keys)
    reserved = [k for k in keys if k in RESERVED_KEYS]
    if reserved:
        raise ThreeMFError(f"reserved setting(s), they link the project to its presets: {', '.join(reserved)}")
    unknown = [k for k in keys if k not in config]
    if unknown:
        hints = []
        for key in unknown:
            close = difflib.get_close_matches(key, list(config), n=1)
            hints.append(f"{key} (did you mean {close[0]}?)" if close else key)
        raise ThreeMFError(f"unknown setting(s): {', '.join(hints)}")


def _update_config(config: dict[str, Stored], settings: Mapping[str, SettingValue]) -> SettingsReport:
    """Stores `settings` in `config` (in place, keys already checked) and marks the changed keys in
    different_settings_to_system. A bad value shape raises ThreeMFError, possibly after `config`
    was partly updated."""
    changed: dict[str, tuple[Stored, Stored]] = {}
    for key, value in settings.items():
        old = config[key]
        new = _new_value(key, old, value)
        if new != old:
            changed[key] = (old, new)
            config[key] = new
    if not changed:
        return SettingsReport()
    return SettingsReport(changed, _mark_changed(config, list(changed)))


def dump_project_settings(config: Mapping[str, Stored], trailing_newline: bool = True) -> str:
    """`config` as JSON formatted like Creality Print / Orca write project_settings.config:
    4-space indent, non-ASCII kept, optional trailing newline."""
    return json.dumps(config, indent=4, ensure_ascii=False) + ("\n" if trailing_newline else "")


def apply_print_settings(project: PathLike, settings: Mapping[str, SettingValue]) -> SettingsReport:
    """Sets print settings in a slicer project, e.g. {"wall_loops": 5, "sparse_infill_density": "40%",
    "layer_height": 0.2}. Keys are the slicer's own names; they must already be in the project (a
    typo is an error, nothing is written), except the preset links in RESERVED_KEYS, which are
    refused. A single value given for a per-extruder/filament list is
    used for every entry. Every other entry of the 3MF keeps its exact bytes; the file is not
    rewritten if nothing changes."""
    package, original, config = _load(project)
    try:
        _check_keys(config, settings)
    except ThreeMFError as e:
        raise ThreeMFError(f"{project}: {e}") from e
    report = _update_config(config, settings)
    if report.changed:
        text = dump_project_settings(config, trailing_newline=original.endswith("\n"))
        write_package(project, package, {PROJECT_SETTINGS: text})
    return report
