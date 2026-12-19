# lib3mf-slicer-settings

Edit the 3MF projects saved by slicers (Creality Print, OrcaSlicer, Bambu Studio)
from Python **without losing their print settings, plate layout or thumbnails**.

General 3MF libraries (lib3mf, trimesh) read and write the geometry. When they write a file,
they drop the slicer's own entries (`Metadata/project_settings.config`,
`Metadata/model_settings.config`, ...). This library edits the 3MF zip in place: only the entries
it changes are rewritten, every other entry keeps its exact bytes, in the same order.

Pure Python, fully typed (`mypy --strict`). Depends on [plumbum](https://plumbum.readthedocs.io)
and [pydash](https://pydash.readthedocs.io). Paths can be plumbum `local.path`, `pathlib.Path`
or `str`.

## What it does

- **Swap the mesh** of a slicer project with a new STL or plain 3MF (e.g. a fresh OpenSCAD
  export) and keep everything else. The new mesh is centred the way Creality/Orca/Bambu store it,
  and moved so its lowest point stays on the bed.
- **Scrub local paths.** Slicers record the absolute path of every imported file
  (`source_file`), and more in their other text entries, which can reveal private folder names
  when you publish a project. `scrub_paths` cuts them down to the bare file name, wherever in
  the text entries they sit. `private_paths` lists any that remain.
- **Set print settings** (walls, infill, layer height, speeds, fan, ...) in a project, and read
  them back. Only the changed values change in the file; the slicer shows them as changed from
  the selected presets.
- **Read meshes** from binary/ASCII STL files and 3MF files — plain ones (e.g. OpenSCAD exports)
  and slicer projects whose objects all share one mesh.
- **Test helpers** (`lib3mf_slicer_settings.testing`): build small fake slicer projects, plain
  3MFs, box meshes and STLs for your own tests.

## Install

```bash
uv add git+https://github.com/gmarceau/lib3mf-slicer-settings
# or
pip install git+https://github.com/gmarceau/lib3mf-slicer-settings
```

Requires Python 3.12+.

## Use

```python
from lib3mf_slicer_settings import (
    Mesh, is_slicer_project, private_paths, put_3mf, read_mesh, scrub_paths, swap_mesh,
)

# Put a fresh OpenSCAD export into the project saved by the slicer; its settings are kept.
report = swap_mesh("hanger_print.3mf", read_mesh("hanger.stl"))
print(report.objects, report.new_size, report.dropped_paint)

# Multi-colour: one filament number per triangle (0 = the object's own), here filament 2 above 10 mm.
m = read_mesh("hanger.stl")
swap_mesh("hanger_print.3mf", Mesh(m.vertices, m.triangles, [2 if m.vertices[a][2] > 10 else 0 for a, _, _ in m.triangles]))

# Or: install a freshly generated 3MF at a path. A slicer project there keeps its settings, only
# its mesh is swapped; anything else is written as a fresh copy of the file (the report is None
# then).
if (report := put_3mf("build/hanger.3mf", "hanger_print.3mf")) is not None:
    print(report.objects, report.new_size, report.dropped_paint)

# Before publishing a project:
scrub_paths("hanger_print.3mf")        # -> how many source paths were cut down
assert private_paths("hanger_print.3mf") == []
```

### Print settings

```python
from lib3mf_slicer_settings import apply_print_settings, read_print_settings

report = apply_print_settings("hanger_print.3mf", {
    "wall_loops": 5,
    "sparse_infill_density": "40%",
    "layer_height": 0.2,
    "outer_wall_speed": 100,   # per-extruder list: the value is used for every entry
    "fan_max_speed": [50],     # or give the whole list
})
print(report.changed)          # {"wall_loops": ("2", "5"), ...}
print(read_print_settings("hanger_print.3mf")["wall_loops"])   # "5"
```

- Keys are the slicer's own names, as in `Metadata/project_settings.config` (the same names as
  in its profiles). A key the project doesn't have is an error with a suggestion
  (`wall_loop (did you mean wall_loops?)`), and nothing is written.
- Values are stored the slicer's way: `True` -> `"1"`, `0.2` -> `"0.2"`, `"40%"` as is.
- Changed keys are added to `different_settings_to_system`, in the process, filament or printer
  slot, so the slicer marks them as changed from the preset. Which key goes where comes from a
  small hand-written table in `sections.py`, plus the installed slicer's own profiles when it can
  be found (Creality Print / Orca / Bambu Studio on macOS; `LIB3MF_PROFILES` points elsewhere) —
  read at first use and cached in your user cache dir until the slicer updates (the file
  `lib3mf-slicer-settings/sections.json` is safe to delete). Keys it doesn't know are still set, and listed in
  `report.unclassified`.
- The presets stay selected (e.g. "0.28mm Standard"), with your values on top.
- Project-level only: per-object overrides (in `model_settings.config`) are not supported yet.

### Mesh swap

`swap_mesh` (and `put_3mf` onto a slicer project) works on a project holding one mesh object,
placed any number of times: every copy gets the new mesh. A project holding several mesh objects —
a part cut in two in the slicer, or a part added — is refused, and left untouched; use
`swap_meshes` for those.

`swap_meshes(project, [mesh, ...])` swaps one new mesh into each mesh object, in build order (the
order the slicer's object list shows; `read_meshes` reads the meshes in that order). Each object is
fitted to its own placement and gets its own `source_offset_*`; its name, extruder and other
per-object settings are kept. It returns a `MultiSwapReport`, one `SwapReport` per object. For now
the number of new meshes must match the number of objects. Per-triangle
painting (supports, seams, colours) can't survive a new mesh; `SwapReport.dropped_paint` tells
you when it was dropped.

- Per-triangle filament colours: give the new mesh `colors` (`Mesh(vertices, triangles,
  colors=[...])`, one filament number per triangle, 1..32, 0 = unpainted) and `swap_mesh` writes
  them as the slicer's `paint_color` attribute (`paint_color_code(4) == "1C"`), so the part prints
  in several colours. `read_mesh` reads whole-triangle paint back into `colors` (None when a
  triangle is painted in parts).
- Per-triangle seam paint: give the new mesh `seams` (one per triangle: `SEAM_ENFORCE`, `SEAM_BLOCK`
  or 0) and `swap_mesh` writes them as `paint_seam`, so the seam lands where the build says, rebuild
  after rebuild. `read_mesh` reads whole-triangle seam paint back the same way.

## How slicer projects are laid out

Creality Print, OrcaSlicer and Bambu Studio share one layout (PrusaSlicer differs):

| Entry | Content |
|---|---|
| `3D/3dmodel.model` | build items and components that place each object on the plate |
| `3D/Objects/object_N.model` | the mesh of each object, centred on its bounding box |
| `Metadata/project_settings.config` | JSON: every printer, filament and process setting |
| `Metadata/model_settings.config` | XML: object names, per-object settings, plates, source paths |
| `Metadata/plate_N.png`, ... | thumbnails |

## Develop

Uses [uv](https://docs.astral.sh/uv/) and [go-task](https://taskfile.dev):

```bash
task            # tests (pytest) + type checks (mypy --strict)
task test
task typecheck
```

Each Taskfile cmd is a single command, without shell code (a test enforces it). Logic belongs
in Python.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
