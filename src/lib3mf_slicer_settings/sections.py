"""Which keys of Metadata/project_settings.config are process, filament or printer settings.

The baseline is hand-written: the keys a program realistically sets, a few dozen of them. On top
of it, the installed slicer's own profiles are read at first use (a one-second walk of
<profiles>/<vendor>/{process,filament,machine}/*.json; LIB3MF_PROFILES points elsewhere) and the
keys they classify win, so a slicer-equipped machine knows every key the slicer knows — fresh
across slicer updates, where a shipped table goes stale. The derived table is cached in the user
cache dir (lib3mf-slicer-settings/sections.json) until the profiles change, so the walk runs
once per slicer update; deleting the file is always safe. A key outside both is nobody's guess:
its value is applied all the same, it just isn't marked as changed from the preset (and shows up
in SettingsReport.unclassified). The keys the old generator left out as ambiguous (in more than
one kind of profile) are left out of the baseline too, and drop out of the derived table.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
from pathlib import Path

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

# Keys every profile carries about the profile itself, not about printing.
PROFILE_META = {
    "compatible_printers", "compatible_printers_condition", "compatible_prints", "compatible_prints_condition",
    "description", "filament_id", "from", "inherits", "instantiation", "is_custom_defined", "name",
    "renamed_from", "setting_id", "type", "version",
}
_KIND_OF: dict[str, Section] = {s.value: s for s in Section}
"""Profile folder / type name -> the matching Section (the folder names are the type names)."""

_APP_BUNDLES = (
    "Creality Print.app",
    "OrcaSlicer.app",
    "Bambu Studio.app",
)
"""The slicer app bundles read profiles from (bundle names beyond Creality are untested; the
walk is the same wherever it starts, so a wrong name only falls through to the next candidate)."""

_PROFILES_BASES: tuple[Path, ...] = (Path("/Applications"), Path.home() / "Applications") if sys.platform == "darwin" else ()
"""Where the bundles are looked for: macOS only so far. A tuple, so tests can swap it and the
suite never touches the real /Applications."""

CACHE_VERSION = 1
"""The cache's format stamp: bump it on any change to PROFILE_META, profile_keys or the ambiguity
rule, so a cache written by an older version of this module is re-derived, not served."""

_MERGED: dict[str, Section] | None = None
"""The memo of the merged table, so the profiles are read once per process, at first use."""


def _profiles_dir() -> Path | None:
    """The slicer's profiles folder, or None: LIB3MF_PROFILES first (a value that isn't a folder
    is ignored, like an unset one), then the first of the known app bundles that is installed.
    First found wins; the Orca-family keys are shared, so which app answered barely matters."""
    override = os.environ.get("LIB3MF_PROFILES")
    if override and Path(override).is_dir():
        return Path(override)
    for base in _PROFILES_BASES:
        for bundle in _APP_BUNDLES:
            profiles = base / bundle / "Contents" / "Resources" / "profiles"
            if profiles.is_dir():
                return profiles
    return None


def _cache_path() -> Path | None:
    """Where the derived table is cached between processes, in the user cache dir (hand-rolled,
    no dependency): macOS ~/Library/Caches, Windows %LOCALAPPDATA%, else $XDG_CACHE_HOME or
    ~/.cache. None when there is no such dir (no LOCALAPPDATA, no home): no cache, in-memory only."""
    try:
        if sys.platform == "darwin":
            base = Path.home() / "Library" / "Caches"
        elif sys.platform == "win32":
            local = os.environ.get("LOCALAPPDATA")
            if not local:
                return None
            base = Path(local)
        else:
            xdg = os.environ.get("XDG_CACHE_HOME")
            base = Path(xdg) if xdg and Path(xdg).is_absolute() else Path.home() / ".cache"  # XDG: relative = unset
    except RuntimeError:  # Path.home() with no home to find
        return None
    return base / "lib3mf-slicer-settings" / "sections.json"


def _fingerprint(profiles: Path) -> list[int]:
    """What the cache is checked against: [newest mtime_ns, total bytes] of the profile files,
    [0, 0] for an empty tree. A slicer update rewrites the files, so both move. Blind spots,
    accepted: a same-size swap that preserves mtimes (cp -p of an equal-length edit), and an
    edit that leaves every mtime older than the newest one — re-derive by deleting the cache.
    A file that vanishes between listing and stat is skipped, not fatal."""
    newest = total = 0
    for path in profiles.rglob("*.json"):
        try:
            stat = path.stat()
        except OSError:
            continue
        newest = max(newest, stat.st_mtime_ns)
        total += stat.st_size
    return [newest, total]


def _load_cache(cache: Path, source: str, fingerprint: list[int]) -> dict[str, Section] | None:
    """The derived table from the cache, or None when it is missing, unreadable, not JSON, of
    another CACHE_VERSION, from another profiles folder, stale, or of any other shape than the
    one _store_cache writes — every miss means re-derive, never an error."""
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # missing, unreadable, not UTF-8, not JSON
        return None
    if not isinstance(data, dict):
        return None
    if data.get("version") != CACHE_VERSION or data.get("source") != source or data.get("fingerprint") != fingerprint:
        return None
    table = data.get("sections")
    if not isinstance(table, dict) or set(table) != set(_KIND_OF):
        return None
    derived: dict[str, Section] = {}
    for folder, keys in table.items():
        if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
            return None
        derived.update(dict.fromkeys(keys, _KIND_OF[folder]))
    return derived


def _store_cache(cache: Path, source: str, fingerprint: list[int], derived: dict[str, Section]) -> None:
    """Writes the cache atomically (a temp file renamed over it: concurrent writers can't
    interleave, the last one wins). A cache dir that can't be written is no error — the table
    just lives in memory for this process."""
    payload = {
        "version": CACHE_VERSION,
        "source": source,
        "fingerprint": fingerprint,
        "sections": {s.value: sorted(key for key, section in derived.items() if section is s) for s in Section},
    }
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=cache.parent, prefix=".sections.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(payload, file)
            os.replace(temp, cache)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp)
            raise
    except OSError:
        pass


def profile_keys(profiles: Path, section: Section) -> set[str]:
    """Keys of the profiles of type `section` (folder name = type name) that sit in a matching
    folder anywhere under a vendor folder: <profiles>/<vendor>/.../<folder>/<name>.json. Profiles
    of other types (e.g. "machine_model" in machine/) and unreadable files are skipped."""
    folder = section.value
    keys: set[str] = set()
    for path in profiles.rglob("*.json"):
        parts = path.relative_to(profiles).parts
        if folder not in parts[1:-1]:  # below the vendor folder; top-level <vendor>.json stays out
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # unreadable or not JSON: skipped, not fatal
            continue
        if isinstance(data, dict) and data.get("type") == folder:
            keys |= set(data) - PROFILE_META
    return keys


def _derived() -> dict[str, Section]:
    """The sections read from the installed slicer's profiles: every key of the process,
    filament and machine profiles, with the keys that sit in more than one kind dropped (the
    baseline's answer for them survives the merge). No slicer found, or a walk that fails: {} —
    the baseline alone, never an error past this module. The table is cached on disk (keyed by
    the profiles folder and its fingerprint), so the one-second read runs once per slicer update,
    not once per process; a fresh cache costs a stat walk (~60 ms) and a small JSON read.
    Two threads racing the first section_of() may both derive: duplicate work, same answer, no lock."""
    profiles = _profiles_dir()
    if profiles is None:
        return {}  # nothing to cache either: no cache file is written
    source = str(profiles)
    cache = _cache_path()
    try:
        fingerprint = _fingerprint(profiles)  # before the read: a change mid-read only re-derives
        if cache is not None and (cached := _load_cache(cache, source, fingerprint)) is not None:
            return cached
        found = {section: profile_keys(profiles, section) for section in Section}
    except OSError:  # the walk itself failed (permissions, a vanishing folder): baseline only
        return {}
    ambiguous = {key for keys in found.values() for key in keys if sum(key in other for other in found.values()) > 1}
    derived = {key: section for section, keys in found.items() for key in keys - ambiguous}
    if cache is not None:
        _store_cache(cache, source, fingerprint, derived)
    return derived


def section_of(key: str) -> Section | None:
    """The section `key` belongs to (process, filament or printer), or None when no table knows
    it: the classification settings.py marks changed keys with, and reports in
    SettingsReport.unclassified. The first call reads the installed slicer's profiles — from the
    cache when it is fresh, else a one-second walk that refills it; only the apply path can reach
    this — and later calls answer from the memo."""
    global _MERGED
    if _MERGED is None:
        _MERGED = {**BASELINE, **_derived()}
    return _MERGED.get(key)


def reset_memo() -> None:
    """For tests: the next section_of() re-derives instead of answering from the memo."""
    global _MERGED
    _MERGED = None
