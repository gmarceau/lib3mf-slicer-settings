# Real slicer projects

What a slicer writes, kept as it wrote it. `tests/test_real_projects.py` runs the library on these
and checks the builders of `src/lib3mf_slicer_settings/testing.py` against them.

| File | What it is |
| --- | --- |
| `creality_print_7_3_cube.3mf` | A 26 mm cube saved by Creality Print 7.3.0.6157 (Creality K2 profile, two PETG filaments, one object "Red PETG"). The bytes are exactly the slicer's. |
| `creality_print_7_3_cube_imported.3mf` | The cube with the `source_file` and `source_*` records a part imported from a file has. The path in it (`/home/alice/models/cube.stl`) is made up, kept so the path scrub has a real-shaped case. |
| `creality_print_7_3_cube_painted.3mf` | The cube with colour paint (`paint_color`: filament 1 on four faces, 2 on two) and a seam mark (`paint_seam`). |

The two variants are the cube with one entry edited, as the slicer writes those lines; `make_variants.py`
writes them (`uv run python tests/data/make_variants.py`). Everything else in them is the slicer's.

No file here holds a private path: `private_paths` finds none in the cube, and one made-up path in the imported variant.
There is no OrcaSlicer or Bambu Studio file yet.
