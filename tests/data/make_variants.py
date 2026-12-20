"""Writes the variants of the Creality Print cube (creality_print_7_3_cube.3mf): the real save
with a few lines edited, as the slicer writes them after the same change in its window.

    uv run python tests/data/make_variants.py
"""

from __future__ import annotations

import sys
import zipfile
from collections.abc import Callable
from pathlib import Path

HERE = Path(__file__).parent
CUBE = HERE / "creality_print_7_3_cube.3mf"

MODEL_SETTINGS = "Metadata/model_settings.config"
OBJECT_FILE = "3D/Objects/object_1.model"

MATRIX = '      <metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>\n'
IMPORT_PATH = "/home/alice/models/cube.stl"
"""A made-up path: the slicer writes the absolute path of the imported file, which `scrub_paths` cuts."""
SOURCE_RECORDS = (
    f'      <metadata key="source_file" value="{IMPORT_PATH}"/>\n'
    '      <metadata key="source_object_id" value="0"/>\n'
    '      <metadata key="source_volume_id" value="0"/>\n'
    '      <metadata key="source_offset_x" value="13"/>\n'
    '      <metadata key="source_offset_y" value="13"/>\n'
    '      <metadata key="source_offset_z" value="13"/>\n'
)
"""The records of a part imported from a file, as in a real save: the file's centre is (13, 13, 13)."""

# (triangle line, the same with paint): colour 1 ("4") on four faces, colour 2 ("8") on two,
# a seam enforcer ("4") on one more.
PAINTED_TRIANGLES = {
    '<triangle v1="0" v2="1" v3="2"/>': '<triangle v1="0" v2="1" v3="2" paint_color="4"/>',
    '<triangle v1="0" v2="2" v3="3"/>': '<triangle v1="0" v2="2" v3="3" paint_color="4"/>',
    '<triangle v1="4" v2="5" v3="6"/>': '<triangle v1="4" v2="5" v3="6" paint_color="8"/>',
    '<triangle v1="4" v2="6" v3="7"/>': '<triangle v1="4" v2="6" v3="7" paint_color="8"/>',
    '<triangle v1="0" v2="4" v3="7"/>': '<triangle v1="0" v2="4" v3="7" paint_color="4"/>',
    '<triangle v1="0" v2="7" v3="1"/>': '<triangle v1="0" v2="7" v3="1" paint_color="4"/>',
    '<triangle v1="1" v2="7" v3="6"/>': '<triangle v1="1" v2="7" v3="6" paint_seam="4"/>',
}


def replaced(text: str, old: str, new: str) -> str:
    """`text` with the one occurrence of `old` replaced by `new`."""
    assert text.count(old) == 1, old
    return text.replace(old, new)


def imported(settings: str) -> str:
    return replaced(settings, MATRIX, MATRIX + SOURCE_RECORDS)


def painted(model: str) -> str:
    for old, new in PAINTED_TRIANGLES.items():
        model = replaced(model, old, new)
    return model


VARIANTS: dict[str, tuple[str, Callable[[str], str]]] = {
    "creality_print_7_3_cube_imported.3mf": (MODEL_SETTINGS, imported),
    "creality_print_7_3_cube_painted.3mf": (OBJECT_FILE, painted),
}


def write_variant(name: str, entry: str, edit: Callable[[str], str]) -> None:
    """Writes tests/data/`name`: the cube with `entry` run through `edit`, every other entry
    (and the order, dates and compression of all) as the slicer saved it."""
    with zipfile.ZipFile(CUBE) as src, zipfile.ZipFile(HERE / name, "w") as dst:
        for info in src.infolist():
            data = src.read(info)
            if info.filename == entry:
                data = edit(data.decode("utf-8")).encode("utf-8")
            dst.writestr(info, data, compress_type=info.compress_type)


def main() -> None:
    for name, (entry, edit) in VARIANTS.items():
        write_variant(name, entry, edit)
        print(f"wrote {name}", file=sys.stderr)


if __name__ == "__main__":
    main()
