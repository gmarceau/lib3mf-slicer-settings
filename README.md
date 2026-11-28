# lib3mf-slicer-settings

Edit the 3MF projects saved by slicers (Creality Print, OrcaSlicer, Bambu Studio, PrusaSlicer)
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
  and stays on the bed if its height changed.
- **Scrub local paths.** Slicers record the absolute path of every imported file
  (`source_file`), which can reveal private folder names when you publish a project.
  `scrub_paths` cuts them down to the bare file name. `private_paths` lists any that remain.
- **Read meshes** from binary/ASCII STL and plain 3MF files.
- **Test helpers** (`lib3mf_slicer_settings.testing`): build small fake slicer projects, plain
  3MFs, box meshes and STLs for your own tests.

Planned: set print settings (walls, infill, layer height, speeds, ...) in a project from Python.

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
    is_slicer_project, private_paths, put_3mf, read_mesh, scrub_paths, swap_mesh,
)

# Put a fresh OpenSCAD export into the project saved by the slicer; its settings are kept.
report = swap_mesh("hanger_print.3mf", read_mesh("hanger.stl"))
print(report.objects, report.new_size, report.dropped_paint)

# Or: overwrite a plain 3MF, but only swap the mesh if the destination is a slicer project.
print(put_3mf("build/hanger.3mf", "hanger_print.3mf"))

# Before publishing a project:
scrub_paths("hanger_print.3mf")        # -> how many source paths were cut down
assert private_paths("hanger_print.3mf") == []
```

`swap_mesh` refuses projects holding several objects of different shapes, because it can't tell
which one to replace. It replaces every copy when they are all the same shape. Per-triangle
painting (supports, seams, colours) can't survive a new mesh; `SwapReport.dropped_paint` tells
you when it was dropped.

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
