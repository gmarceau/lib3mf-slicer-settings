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
from .common import StrPath, ThreeMFError, format_number, text_patches
from .section import Section
from .sections import section_of

DIFFERENT_KEYS = "different_settings_to_system"
RESERVED_KEYS = frozenset({DIFFERENT_KEYS, "print_settings_id", "filament_settings_id", "printer_settings_id"})
"""Keys that link the project to its presets; `apply_print_settings` refuses to set them."""

Scalar = str | int | float | bool
"""One setting value as the caller may give it (bools and numbers become strings)."""
SettingValue = Scalar | list[Scalar]
"""A setting the caller sets: one value, or a list of them (one per extruder/filament)."""
Stored = str | list[str]
"""A setting as the slicers store it: one string, or one per extruder/filament."""


@dataclass(frozen=True)
class Change:
    """What happened to one setting the caller set."""

    old: Stored
    """The value as the project stored it."""
    new: Stored
    """The value now stored, in the slicer's own format."""
    section: Section | None
    """The section the key belongs to (process, filament or printer), or None when the key is not
    in sections.py's table (its baseline, plus the installed slicer's profiles when found)."""
    marked: bool
    """Whether the key is listed in different_settings_to_system as changed from the preset:
    False when the project keeps no such list (and names no filament presets to start one by),
    or when the key's section isn't known."""


@dataclass(frozen=True)
class SettingsReport:
    """What apply_print_settings changed in a project's print settings."""

    changes: Mapping[str, Change] = field(default_factory=dict)
    """The keys that changed: key -> Change."""

    @property
    def changed(self) -> dict[str, tuple[Stored, Stored]]:
        """The changed keys, as key -> (old value, new value), as stored in the file."""
        return {key: (change.old, change.new) for key, change in self.changes.items()}

    @property
    def unclassified(self) -> list[str]:
        """Changed keys not known as process, filament or printer settings, so not marked as
        changed from the preset (the slicer may show them as unchanged)."""
        return [key for key, change in self.changes.items() if change.section is None]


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
        if not isinstance(value, list):
            return [_stored(value)] * len(old)  # one value for every extruder / filament
        if len(value) != len(old):
            raise ThreeMFError(f"{key}: expected {len(old)} values (one per extruder/filament), got {len(value)}")
        return [_stored(v) for v in value]
    if isinstance(value, list):
        raise ThreeMFError(f"{key}: takes a single value, got a list")
    return _stored(value)


def _is_stored(value: object) -> TypeGuard[Stored]:
    return isinstance(value, str) or (isinstance(value, list) and all(isinstance(v, str) for v in value))


def _validate(config: Mapping[str, object], project: StrPath) -> dict[str, Stored]:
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


@dataclass(frozen=True)
class ParsedSettings:
    """A project's print settings as loaded: the raw text of Metadata/project_settings.config
    (kept for the rewrite) and the same settings parsed and validated to Stored."""

    text: str
    config: dict[str, Stored]


def _parse(package: Package, project: StrPath) -> ParsedSettings:
    """The project's settings as loaded: the raw text (kept for the rewrite) and the settings
    parsed and validated to Stored."""
    try:
        text = package.text(PROJECT_SETTINGS)
        parsed: object = json.loads(text) if text is not None else None
    except ValueError as e:  # UnicodeDecodeError, JSONDecodeError
        raise ThreeMFError(f"{project}: {PROJECT_SETTINGS} is not valid UTF-8 JSON ({e})") from e
    if text is None:
        raise ThreeMFError(f"{project}: no {PROJECT_SETTINGS} (not a Creality/Orca/Bambu project)")
    if not isinstance(parsed, dict):
        raise ThreeMFError(f"{project}: {PROJECT_SETTINGS} is not a JSON object")
    return ParsedSettings(text, _validate(parsed, project))


def read_print_settings(project: StrPath) -> dict[str, Stored]:
    """Every setting of the project, as stored (strings, or lists of strings)."""
    return _parse(read_package(project), project).config


@dataclass
class ChangedFromPreset:
    """The keys the user changed from the selected presets, as the slicer keeps them in
    different_settings_to_system: one ';'-joined string for the process, one per filament, then
    one for the printer. Construction validates the slots (ValueError), so every instance
    round-trips: add() has a slot to mark for each section, and to_slots() writes a list parse()
    accepts."""

    process: str
    filaments: list[str]
    printer: str

    def __post_init__(self) -> None:
        if not self.filaments:
            raise ValueError(
                "ChangedFromPreset needs at least one filament slot: add() would mark nothing for "
                "Section.FILAMENT, and to_slots() would write a list parse() rejects"
            )
        if not all(isinstance(s, str) for s in (self.process, *self.filaments, self.printer)):
            raise ValueError(
                "ChangedFromPreset slots must all be strings: to_slots() would write a list "
                "parse() rejects"
            )

    @classmethod
    def parse(cls, slots: Stored | None) -> ChangedFromPreset | None:
        """The changed-from-preset list as the project stores it, or None when the project has
        none to keep up to date (absent, shorter than process + filaments + printer, or not
        strings)."""
        if not isinstance(slots, list) or len(slots) < 3 or not all(isinstance(s, str) for s in slots):
            return None
        return cls(slots[0], slots[1:-1], slots[-1])

    def add(self, key: str, section: Section) -> None:
        """Marks `key` as changed from the preset, in the slot of its section (each slot lists it
        once, after the keys already there)."""
        if section is Section.PROCESS:
            self.process = _joined(self.process, key)
        elif section is Section.FILAMENT:
            self.filaments = [_joined(slot, key) for slot in self.filaments]
        else:
            self.printer = _joined(self.printer, key)

    def to_slots(self) -> list[str]:
        """The list to store back in different_settings_to_system."""
        return [self.process, *self.filaments, self.printer]


def _joined(slot: str, key: str) -> str:
    return ";".join(py_.uniq([k for k in slot.split(";") if k] + [key]))


def _preset_slots(config: Mapping[str, Stored]) -> ChangedFromPreset | None:
    """The project's changed-from-preset list. A slicer saves none when nothing differs from the
    presets, yet without one it reloads the preset values over the project's on open, so a
    project that names its filament presets (a list in filament_settings_id) starts from empty
    slots, one per filament. None: no list, and no filament presets to size one by."""
    preset = ChangedFromPreset.parse(config.get(DIFFERENT_KEYS))
    if preset is not None or DIFFERENT_KEYS in config:
        return preset
    filaments = config.get("filament_settings_id")
    if not isinstance(filaments, list) or not filaments:
        return None
    return ChangedFromPreset("", [""] * len(filaments), "")


def _mark_changed(
    config: Mapping[str, Stored], keys: Iterable[str]
) -> tuple[list[str] | None, dict[str, bool]]:
    """The different_settings_to_system slots with `keys` marked as changed from the preset, in
    the slot of their section (None: no list to keep up to date, or none worth creating as
    nothing got marked), and, per key, whether it was marked: False when there is no list, or the
    key's section isn't known."""
    preset = _preset_slots(config)
    if preset is None:
        return None, dict.fromkeys(keys, False)
    marked: dict[str, bool] = {}
    for key in keys:
        section = section_of(key)
        if section is None:
            marked[key] = False
        else:
            preset.add(key, section)
            marked[key] = True
    if DIFFERENT_KEYS not in config and not any(marked.values()):
        return None, marked
    return preset.to_slots(), marked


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


def _update_config(
    config: Mapping[str, Stored], settings: Mapping[str, SettingValue]
) -> tuple[dict[str, Stored], SettingsReport]:
    """`config` with `settings` stored in it (keys already checked), as a fresh dict, and the
    report of what changed. Pure: every new value is computed first (a bad value shape raises
    before anything is applied), then the edits and the changed keys' marking in
    different_settings_to_system go into a fresh copy of `config` — the caller's dict is never
    touched."""
    edits: dict[str, tuple[Stored, Stored]] = {}
    for key, value in settings.items():
        old = config[key]
        new = _new_value(key, old, value)
        if new != old:
            edits[key] = (old, new)
    updated = dict(config)
    if not edits:
        return updated, SettingsReport()
    for key, (_, new) in edits.items():
        updated[key] = new
    slots, marked = _mark_changed(config, edits)
    if slots is not None:
        updated[DIFFERENT_KEYS] = slots
    return updated, SettingsReport(
        {key: Change(old, new, section_of(key), marked[key]) for key, (old, new) in edits.items()}
    )


def dump_project_settings(config: Mapping[str, Stored], trailing_newline: bool = True) -> str:
    """`config` as JSON formatted like Creality Print / Orca write project_settings.config:
    4-space indent, non-ASCII kept, optional trailing newline."""
    return json.dumps(config, indent=4, ensure_ascii=False) + ("\n" if trailing_newline else "")


def _value_spans(text: str) -> dict[str, tuple[int, int]]:
    """The character span of every top-level setting's value in the settings JSON `text`, so a
    rewrite can swap only those values and keep every other byte. The settings are a flat JSON
    object of strings and lists of strings (validated on load), so walking object members is
    enough."""
    decoder = json.JSONDecoder()

    def skip(i: int) -> int:
        while i < len(text) and text[i] in " \t\r\n":
            i += 1
        return i

    spans: dict[str, tuple[int, int]] = {}
    i = skip(0)  # the text is a JSON object (validated on load): the first non-space is its '{'
    i = skip(i + 1)
    while i < len(text) and text[i] != "}":
        key, i = decoder.raw_decode(text, i)
        i = skip(i)  # to the ':' that always follows a JSON object key (a key is always a string)
        i = skip(i + 1)
        _, end = decoder.raw_decode(text, i)
        spans[key] = (i, end)
        i = skip(end)
        if i < len(text) and text[i] == ",":
            i = skip(i + 1)
    return spans


def _rendered_value(text: str, start: int, end: int, value: Stored) -> str:
    """The replacement for the value at text[start:end], written the way that value is written in
    the file: compact when it sits on one line (every scalar, and lists the file writes inline),
    or json.dumps re-indented to the key's column with the file's own indent unit and line endings
    when it is written over several lines — a changed list keeps the layout the slicer wrote it
    with. Only a list is ever multi-line, and a changed value is a list exactly when the stored
    one is (a scalar fills every entry of a stored list, a list for a stored scalar is an error),
    so the replacement always has the original's shape."""
    original = text[start:end]
    if "\n" not in original:
        return json.dumps(value, ensure_ascii=False)
    eol = "\r\n" if "\r\n" in original else "\n"
    line_start = text.rfind("\n", 0, start) + 1
    line_prefix = text[line_start:start]  # '  "fan_max_speed": ' up to the value's first character
    key_indent = line_prefix[: len(line_prefix) - len(line_prefix.lstrip(" \t"))]
    # the settings are flat, every key sits one indent level deep: its indentation is the unit
    rendered = json.dumps(value, indent=key_indent, ensure_ascii=False)
    first, *rest = rendered.split("\n")
    return eol.join([first, *(key_indent + line for line in rest)])


def _rewritten(original: str, before: Mapping[str, Stored], after: Mapping[str, Stored]) -> str:
    """The new settings as text, keeping the original's formatting. When the file is written the
    way the slicers write it (regenerating the settings as loaded reproduces the file byte for
    byte), the whole file is regenerated; otherwise only the values that changed are swapped in,
    each in its own layout (a multi-line list stays multi-line, with the file's indent and line
    endings; a scalar or an inline list stays on its line), so the indent, line endings, ordering
    and unknown keys of everything else are kept exactly."""
    trailing = original.endswith("\n")
    if dump_project_settings(before, trailing_newline=trailing) == original:
        return dump_project_settings(after, trailing_newline=trailing)
    spans = _value_spans(original)
    changed = {key for key, value in after.items() if before.get(key) != value}
    # every changed key but a new one has a span (`before` is this very text parsed); every patch
    # reads only inside its own value's span, so they are all computed against the original text,
    # and the splices run back to front, so a changed value never shifts another one's span
    patches = [
        (start, end, _rendered_value(original, start, end, after[key]))
        for key, (start, end) in spans.items()
        if key in changed
    ]
    added = [key for key in after if key not in spans]  # only different_settings_to_system
    if added:
        patches.append(_added_members(original, spans, {key: after[key] for key in added}))
    return text_patches(original, patches)


def _added_members(
    text: str, spans: Mapping[str, tuple[int, int]], members: Mapping[str, Stored]
) -> tuple[int, int, str]:
    """The patch adding `members` after the object's last one (the object is never empty: every
    key set is already in it), each inline on its own line indented like that last key, or on
    the same line when the object is written on one line."""
    last_start, last_end = max(spans.values())
    line_start = text.rfind("\n", 0, last_start) + 1
    prefix = text[line_start:last_start]  # '    "last_key": '
    indent = prefix[: len(prefix) - len(prefix.lstrip(" \t"))]
    eol = "\r\n" if "\r\n" in text else "\n" if "\n" in text else ""
    sep = "," + (eol + indent if eol else " ")
    new = "".join(
        f"{sep}{json.dumps(key, ensure_ascii=False)}: {json.dumps(value, ensure_ascii=False)}"
        for key, value in members.items()
    )
    return (last_end, last_end, new)


def apply_print_settings(project: StrPath, settings: Mapping[str, SettingValue]) -> SettingsReport:
    """Sets print settings in a slicer project, e.g. {"wall_loops": 5, "layer_height": 0.2}. Keys
    must already be in the project (a typo is a ThreeMFError with a hint); the RESERVED_KEYS preset
    links are refused. A single value for a per-extruder/filament list fills every entry. The
    section a changed key is marked in comes from sections.py's table: the built-in baseline, plus
    the installed slicer's profiles read at first use when it can be found (LIB3MF_PROFILES
    points elsewhere; cached in ~/Library/Caches on macOS until they change); a key neither knows is
    still set, unmarked. Untouched
    bytes are kept: the other entries of the 3MF are written back unchanged, and inside the
    settings only the changed values are swapped in — unless the file is already written the
    slicers' way, which is regenerated byte for byte. Nothing is written when nothing changes, and
    a bad key, a bad value shape (list where one value is due, wrong length, empty list in the
    project) or a non-slicer project is a ThreeMFError, also without writing; every error message
    carries the project's path."""
    package = read_package(project)
    parsed = _parse(package, project)
    try:
        _check_keys(parsed.config, settings)
        updated, report = _update_config(parsed.config, settings)
    except ThreeMFError as e:
        raise ThreeMFError(f"{project}: {e}") from e
    if report.changes:
        write_package(project, package, {PROJECT_SETTINGS: _rewritten(parsed.text, parsed.config, updated)})
    return report
