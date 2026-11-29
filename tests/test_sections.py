"""Tests for the section table of src/.../sections.py: the hand-written BASELINE (the keys a
script sets) plus the runtime derivation from the installed slicer's profiles, merged over it.
(The 709-key generated table and its generator are gone.)

test_settings.py monkeypatches settings.section_of away, so this module is never asserted there;
these tests hold it to its shape: 39 baseline keys, no key in two sections, the four keys the old
generator found ambiguous kept out, the derivation reading a fake profiles tree, discovery order,
and apply-level marking through the baseline alone and through the derived table.

The suite must never read the real /Applications or the user's real cache: conftest's autouse
isolated_sections fixture patches _profiles_dir and _cache_path to None and resets the memo
around every test (without the reset the first derive pins the table and later patches are
vacuous); the tests here re-patch them to tmp fixtures.
"""

from __future__ import annotations

import json
import sys
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from plumbum.path.local import LocalPath

import lib3mf_slicer_settings.sections as sections
from lib3mf_slicer_settings import apply_print_settings, read_print_settings
from lib3mf_slicer_settings.common import StrPath
from lib3mf_slicer_settings.section import Section
from lib3mf_slicer_settings.sections import BASELINE, _BASELINE, profile_keys, reset_memo, section_of

real_discovery = sections._profiles_dir  # captured before conftest's autouse fixture patches the name
real_cache_path = sections._cache_path

# The four keys the old generator found in more than one kind of profile: left out of the
# baseline on purpose, like the generated table left them out (they stay unclassified).
AMBIGUOUS = (
    "include",
    "material_flow_dependent_temperature",
    "material_flow_temp_graph",
    "pre_start_fan_time",
)


def fake_tree(root: Path) -> Path:
    """A profiles tree: <vendor>/{process,filament,machine}/*.json, the shapes the real one has
    (a nested filament folder, a machine_model profile, a vendor file at the top level)."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "V.json").write_text("{}", encoding="utf-8")
    (root / "V" / "process").mkdir(parents=True)
    (root / "V" / "process" / "p.json").write_text(
        json.dumps({"type": "process", "layer_height": "1", "p_only": "1"}), encoding="utf-8"
    )
    (root / "V" / "filament").mkdir(parents=True)
    (root / "V" / "filament" / "f.json").write_text(
        json.dumps({"type": "filament", "nozzle_temperature": "1", "f_only": "1"}), encoding="utf-8"
    )
    (root / "V" / "filament" / "BRAND").mkdir()
    (root / "V" / "filament" / "BRAND" / "g.json").write_text(
        json.dumps({"type": "filament", "hot_plate_temp": "1"}), encoding="utf-8"
    )
    (root / "V" / "machine").mkdir(parents=True)
    (root / "V" / "machine" / "m.json").write_text(
        json.dumps({"type": "machine", "nozzle_diameter": "1", "m_only": "1"}), encoding="utf-8"
    )
    (root / "V" / "machine" / "model.json").write_text(
        json.dumps({"type": "machine_model", "bed_model": "1"}), encoding="utf-8"
    )
    return root


def project(
    path: StrPath,
    settings: str = '{"layer_height": "0.2", "wall_loops": "5", "different_settings_to_system": ["", "", ""]}',
) -> Path:
    """A 3MF whose project_settings.config is `settings` (a dst list, by default)."""
    with zipfile.ZipFile(str(path), "w") as z:
        z.writestr("Metadata/project_settings.config", settings)
    return Path(str(path))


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
    path = project(tmp / "proj.3mf", '{"layer_height": "0.2", "brim_ears_detection_length": "5"}')
    report = apply_print_settings(path, {"brim_ears_detection_length": 3})
    assert read_print_settings(path)["brim_ears_detection_length"] == "3"  # applied all the same
    assert read_print_settings(path).get("different_settings_to_system") is None  # nothing marked
    assert report.unclassified == ["brim_ears_detection_length"]
    assert not report.changes["brim_ears_detection_length"].marked


@pytest.mark.parametrize("key", sorted(AMBIGUOUS))
def test_the_ambiguous_keys_stay_unclassified(key: str) -> None:
    assert section_of(key) is None


# ---------------------------------------------------------------- runtime derivation


def test_profile_keys_reads_the_tree_and_skips_what_is_not_a_profile(tmp_path: Path) -> None:
    """The walk that reads the slicer's profiles: nested vendor folders in, the top-level vendor
    file and other-typed profiles (machine_model) out, PROFILE_META keys out, unreadable files
    skipped rather than fatal."""
    root = fake_tree(tmp_path)
    assert profile_keys(root, Section.PROCESS) == {"layer_height", "p_only"}
    assert profile_keys(root, Section.FILAMENT) == {"nozzle_temperature", "f_only", "hot_plate_temp"}
    assert profile_keys(root, Section.PRINTER) == {"nozzle_diameter", "m_only"}

    (root / "V" / "process" / "bad.json").write_text("{not json", encoding="utf-8")
    (root / "V" / "process" / "list.json").write_text("[1]", encoding="utf-8")
    (root / "V" / "process" / "inherits.json").write_text(
        json.dumps({"type": "process", "inherits": "base", "deep_only": "1"}), encoding="utf-8"
    )
    assert profile_keys(root, Section.PROCESS) == {"layer_height", "p_only", "deep_only"}


def test_derived_table_drops_ambiguous_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A key in two kinds of profiles drops out of the derived table; the baseline's answer for
    it survives the merge, and for a key the baseline doesn't know either, None stands."""
    root = fake_tree(tmp_path)
    (root / "V" / "process" / "shared.json").write_text(
        json.dumps({"type": "process", "wall_loops": "1", "stray_shared": "1"}), encoding="utf-8"
    )
    (root / "V" / "machine" / "shared.json").write_text(
        json.dumps({"type": "machine", "wall_loops": "1", "stray_shared": "1"}), encoding="utf-8"
    )
    monkeypatch.setattr(sections, "_profiles_dir", lambda: root)

    assert section_of("wall_loops") is Section.PROCESS  # ambiguous, baseline wins
    assert section_of("p_only") is Section.PROCESS  # derived only
    assert section_of("m_only") is Section.PRINTER
    assert section_of("stray_shared") is None  # ambiguous, baseline doesn't know it
    assert section_of("made_up_key") is None


def test_derivation_is_memoized_once_per_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The profiles are walked once: section_of pins the merged table on first use, and the memo
    is reused (a second walk would double the reads the counter sees)."""
    root = fake_tree(tmp_path)
    calls = [0]

    def counting_profiles_dir() -> Path | None:
        calls[0] += 1
        return root

    monkeypatch.setattr(sections, "_profiles_dir", counting_profiles_dir)
    assert section_of("p_only") is Section.PROCESS
    assert section_of("f_only") is Section.FILAMENT
    assert calls == [1]  # the tree was walked once, not once per lookup


def test_discovery_prefers_the_env_override_and_ignores_a_bogus_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LIB3MF_PROFILES wins when it names a folder; a value that isn't one (unset, misspelled,
    deleted) is ignored, not an error — discovery falls through. The /Applications walk is
    platform-gated, and the candidate roots are injected, so the real ones are never touched."""
    monkeypatch.setattr(sections, "_PROFILES_BASES", (tmp_path / "nothing_here",))
    monkeypatch.delenv("LIB3MF_PROFILES", raising=False)
    assert real_discovery() is None  # nothing set, no bundle: baseline only

    monkeypatch.setenv("LIB3MF_PROFILES", str(tmp_path))
    assert real_discovery() == tmp_path

    monkeypatch.setenv("LIB3MF_PROFILES", str(tmp_path / "not_there"))
    assert real_discovery() is None  # a path that doesn't exist: ignored, not an error

    monkeypatch.delenv("LIB3MF_PROFILES", raising=False)
    monkeypatch.setattr(sections, "_PROFILES_BASES", ())
    assert real_discovery() is None  # no candidates: baseline only


def test_discovery_finds_a_bundle_before_falling_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The first installed bundle among the candidates answers (~/Applications included);
    nothing installed: None. The real /Applications is never touched — the candidate list is
    swapped for tmp paths, and Creality (first candidate) is absent, proving the order."""
    bundles = tmp_path / "Applications"
    for name in ("OrcaSlicer.app", "Bambu Studio.app"):  # not the first candidate: proves order
        (bundles / name / "Contents" / "Resources" / "profiles").mkdir(parents=True)
    monkeypatch.setattr(sections, "_APP_BUNDLES", ("Creality Print.app", "OrcaSlicer.app", "Bambu Studio.app"))
    monkeypatch.setattr(sections, "_PROFILES_BASES", (bundles,))
    monkeypatch.delenv("LIB3MF_PROFILES", raising=False)
    assert real_discovery() == bundles / "OrcaSlicer.app" / "Contents" / "Resources" / "profiles"

    empty = tmp_path / "emptyApplications"
    empty.mkdir()
    monkeypatch.setattr(sections, "_PROFILES_BASES", (empty,))
    assert real_discovery() is None


def test_read_paths_never_derive_nor_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """read_print_settings classifies nothing, so no profile is walked and no cache file is
    written; only an apply that changes keys triggers it (and fills the cache)."""
    root = fake_tree(tmp_path)
    monkeypatch.setattr(sections, "_profiles_dir", lambda: root)
    (tmp_path / "cache").mkdir()
    monkeypatch.setattr(sections, "_cache_path", lambda: tmp_path / "cache" / "sections.json")
    read_print_settings(project(tmp_path / "p.3mf"))
    assert not (tmp_path / "cache" / "sections.json").exists()  # nothing derived, nothing cached
    assert sections._MERGED is None  # the memo untouched

    apply_print_settings(project(tmp_path / "p2.3mf", '{"layer_height": "0.2", "p_only": "1"}'), {"p_only": "2"})
    assert sections._MERGED is not None  # the apply did derive
    assert (tmp_path / "cache" / "sections.json").exists()  # and cached what it derived


def test_apply_marks_derived_keys(tmp: LocalPath, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A key only the slicer's profiles know is marked all the same: the derived table answers
    where the baseline can't."""
    root = fake_tree(tmp_path)
    monkeypatch.setattr(sections, "_profiles_dir", lambda: root)
    path = project(tmp_path / "proj.3mf", '{"layer_height": "0.2", "p_only": "1", "different_settings_to_system": ["", "", ""]}')

    report = apply_print_settings(path, {"p_only": "2"})

    assert read_print_settings(path)["different_settings_to_system"] == ["p_only", "", ""]
    assert report.changes["p_only"].marked and report.unclassified == []


def test_derivation_failure_degrades_to_the_baseline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A walk that dies (the whole profiles read raises, e.g. permissions at the top) is
    contained: the baseline answers, no exception past the module. File-level failure is
    different — an unreadable single profile is skipped, not fatal (test above)."""
    root = fake_tree(tmp_path)
    monkeypatch.setattr(sections, "_profiles_dir", lambda: root)

    def boom(_profiles: Path, _section: Section) -> set[str]:
        raise OSError("unreadable")

    monkeypatch.setattr(sections, "profile_keys", boom)
    assert section_of("layer_height") is Section.PROCESS  # baseline still answers
    assert section_of("p_only") is None  # derived nothing (the walk failed)


# ---------------------------------------------------------------- the JSON cache


def cached_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, list[int]]:
    """A fake profiles tree found by discovery, a cache path in tmp, and a counter of the
    profile reads (profile_keys runs once per section, so one derive counts 3)."""
    root = fake_tree(tmp_path / "profiles")
    cache = tmp_path / "cache" / "sections.json"
    monkeypatch.setattr(sections, "_profiles_dir", lambda: root)
    monkeypatch.setattr(sections, "_cache_path", lambda: cache)
    reads = [0]
    original = sections.profile_keys

    def counting(profiles: Path, section: Section) -> set[str]:
        reads[0] += 1
        return original(profiles, section)

    monkeypatch.setattr(sections, "profile_keys", counting)
    return root, cache, reads


def test_the_cache_round_trips_and_spares_the_walk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The first derive writes the cache; a later process (memo reset) answers from it without
    reading a single profile, with the same table."""
    root, cache, reads = cached_tree(tmp_path, monkeypatch)
    assert section_of("p_only") is Section.PROCESS
    assert reads == [3]
    data = json.loads(cache.read_text(encoding="utf-8"))
    assert data["version"] == sections.CACHE_VERSION and data["source"] == str(root)
    assert data["sections"] == {
        "process": ["layer_height", "p_only"],
        "filament": ["f_only", "hot_plate_temp", "nozzle_temperature"],
        "machine": ["m_only", "nozzle_diameter"],
    }
    first = dict(sections._MERGED or {})

    reset_memo()  # a new process
    assert section_of("m_only") is Section.PRINTER
    assert reads == [3]  # read from the cache: the profiles were walked once in all
    assert sections._MERGED == first
    assert not list(cache.parent.glob(".sections.*"))  # no temp file left behind


def test_a_changed_profiles_tree_re_derives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A slicer update (a profile rewritten: new size, new mtime) makes the cache stale."""
    root, _cache, reads = cached_tree(tmp_path, monkeypatch)
    assert section_of("new_key") is None
    (root / "V" / "process" / "p.json").write_text(
        json.dumps({"type": "process", "layer_height": "1", "p_only": "1", "new_key": "1"}), encoding="utf-8"
    )
    reset_memo()
    assert section_of("new_key") is Section.PROCESS
    assert reads == [6]


def test_another_profiles_folder_re_derives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A cache written for one slicer is not served for another (LIB3MF_PROFILES switched)."""
    _root, _cache, reads = cached_tree(tmp_path, monkeypatch)
    section_of("p_only")
    other = fake_tree(tmp_path / "other")
    monkeypatch.setattr(sections, "_profiles_dir", lambda: other)
    reset_memo()
    section_of("p_only")
    assert reads == [6]


@pytest.mark.parametrize(
    "corrupt",
    [
        pytest.param(lambda d: {**d, "version": sections.CACHE_VERSION + 1}, id="wrong-version"),
        pytest.param(lambda d: {**d, "fingerprint": [0, 0]}, id="stale-fingerprint"),
        pytest.param(lambda d: {**d, "sections": ["layer_height"]}, id="sections-list"),
        pytest.param(lambda d: {**d, "sections": 7}, id="sections-int"),
        pytest.param(lambda d: {**d, "sections": {**d["sections"], "bogus": ["x"]}}, id="unknown-folder"),
        pytest.param(lambda d: {**d, "sections": {**d["sections"], "process": 7}}, id="folder-int"),
        pytest.param(lambda d: {**d, "sections": {**d["sections"], "process": [7]}}, id="key-int"),
        pytest.param(lambda d: {k: v for k, v in d.items() if k != "sections"}, id="no-sections"),
        pytest.param(lambda d: [d], id="top-level-list"),
        pytest.param(lambda d: "{not json", id="not-json"),
    ],
)
def test_a_bad_cache_is_a_miss_not_a_crash(
    corrupt: Callable[[Any], Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever the cache file holds — another version, a stale fingerprint, any other shape,
    not even JSON — it is re-derived (and rewritten whole), never an exception."""
    _root, cache, reads = cached_tree(tmp_path, monkeypatch)
    section_of("p_only")
    good = json.loads(cache.read_text(encoding="utf-8"))
    bad = corrupt(good)
    cache.write_text(bad if isinstance(bad, str) else json.dumps(bad), encoding="utf-8")

    reset_memo()
    assert section_of("p_only") is Section.PROCESS
    assert section_of("layer_height") is Section.PROCESS
    assert reads == [6]  # re-derived
    assert json.loads(cache.read_text(encoding="utf-8")) == good  # and the cache repaired


def test_an_unwritable_cache_dir_derives_in_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A cache dir that can't be created (a file sits where it should be) is no error: the table
    is derived and kept in memory, every process re-reads the profiles."""
    root, _cache, reads = cached_tree(tmp_path, monkeypatch)
    (tmp_path / "blocker").write_text("", encoding="utf-8")
    monkeypatch.setattr(sections, "_cache_path", lambda: tmp_path / "blocker" / "sections.json")
    assert section_of("p_only") is Section.PROCESS
    reset_memo()
    assert section_of("p_only") is Section.PROCESS
    assert reads == [6]
    assert root.is_dir()


def test_no_slicer_writes_no_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = tmp_path / "cache" / "sections.json"
    monkeypatch.setattr(sections, "_cache_path", lambda: cache)
    assert section_of("layer_height") is Section.PROCESS
    assert section_of("p_only") is None
    assert not cache.parent.exists()


@pytest.mark.parametrize(
    ("platform", "env", "expected"),
    [
        ("darwin", {}, "home/Library/Caches"),
        ("linux", {}, "home/.cache"),
        ("linux", {"XDG_CACHE_HOME": "/xdg"}, "/xdg"),
        ("linux", {"XDG_CACHE_HOME": "relative"}, "home/.cache"),  # XDG: a relative value is ignored
        ("win32", {"LOCALAPPDATA": "/local"}, "/local"),
        ("win32", {}, None),
    ],
)
def test_the_cache_lives_in_the_user_cache_dir(
    platform: str, env: dict[str, str], expected: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    for name in ("XDG_CACHE_HOME", "LOCALAPPDATA"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    if expected is None:
        assert real_cache_path() is None
    else:
        base = tmp_path / expected if expected.startswith("home") else Path(expected)
        assert real_cache_path() == base / "lib3mf-slicer-settings" / "sections.json"
