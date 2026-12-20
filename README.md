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
  the text entries they sit. `private_paths` lists any that remain, as `PrivatePath(entry, path)` pairs.
- **Set print settings** (walls, infill, layer height, speeds, fan, ...) in a project, and read
  them back. Only the changed values change in the file; the slicer shows them as changed from
  the selected presets.
- **Swap several objects** (`swap_meshes`): a kit of parts, a part cut in two. Each object gets
  its own new mesh and keeps its own placement and settings; objects are added or removed when
  the counts differ.
- **Read meshes** from binary/ASCII STL files and 3MF files — plain ones (e.g. OpenSCAD exports)
  and slicer projects, one mesh per object (`read_meshes`).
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
    Copied, Mesh, Swapped, private_paths, put_3mf, read_mesh, scrub_paths, swap_mesh,
)

# Put a fresh OpenSCAD export into the project saved by the slicer; its settings are kept.
report = swap_mesh("hanger_print.3mf", read_mesh("hanger.stl"))
print(report.copies, report.new_size, report.dropped_paint)

# Multi-colour: one filament number per triangle (0 = the object's own), here filament 2 above 10 mm.
m = read_mesh("hanger.stl")
swap_mesh("hanger_print.3mf", Mesh(m.vertices, m.triangles, [2 if m.vertices[a][2] > 10 else 0 for a, _, _ in m.triangles]))

# Or: install a freshly generated 3MF at a path. A slicer project there keeps its settings, only
# its mesh is swapped (Swapped, with the report); anything else is written as a fresh copy of the
# file (Copied).
match put_3mf("build/hanger.3mf", "hanger_print.3mf"):
    case Swapped(report):
        print(report.copies, report.new_size, report.dropped_paint)
    case Copied():
        print("fresh copy")

# Before publishing a project:
scrub_paths("hanger_print.3mf")        # -> how many source paths were cut down
assert private_paths("hanger_print.3mf") == []   # else a list of PrivatePath(entry, path)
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
  slot, so the slicer marks them as changed from the preset.
- Which key goes where comes from a small hand-written table in `sections.py`, plus the installed
  slicer's own profiles when it can be found (Creality Print / Orca / Bambu Studio on macOS;
  `LIB3MF_PROFILES` points elsewhere). The profiles are read at first use and, on macOS, cached in
  `~/Library/Caches` until the slicer updates (the file `lib3mf-slicer-settings/sections.json`
  there is safe to delete). Keys it doesn't know are still set, and listed in
  `report.unclassified`.
- The presets stay selected (e.g. "0.28mm Standard"), with your values on top.
- Project-level only: per-object overrides (in `model_settings.config`) are not supported yet.

### Mesh swap

`swap_mesh` (and `put_3mf` onto a slicer project) works on a project holding one mesh object,
placed any number of times: every copy gets the new mesh. A project holding several mesh objects —
a part cut in two in the slicer, or a part added — is refused, and left untouched; use
`swap_meshes` for those. Per-triangle painting (supports, seams, colours) can't survive a new
mesh; `SwapReport.dropped_paint` tells you when it was dropped. `swap_mesh` returns that
`SwapReport`: how many `copies` got the new mesh, the `old_size` and `new_size` of the bounding
boxes, `dropped_paint`, and the object's `name`.

Before writing, `swap_mesh` and `swap_meshes` check the edited package (`check_project`): every
XML entry parses, object ids are unique in each model file, every component `p:path` names an
entry with a rel, and every `model_settings.config` object, part, plate instance and assemble
item names an object or build item the root model has. A package that fails is not written
(`ThreeMFError`). `check_project(path)` runs the same check on any 3MF and lists what it finds.

- Per-triangle filament colours: give the new mesh `colors` (`Mesh(vertices, triangles,
  colors=[...])`, one filament number per triangle, 1..32, 0 = unpainted) and `swap_mesh` writes
  them as the slicer's `paint_color` attribute (`paint_color_code(4) == "1C"`), so the part prints
  in several colours. `read_mesh` reads whole-triangle paint back into `colors` (None when a
  triangle is painted in parts).
- Per-triangle seam paint: give the new mesh `seams` (one `Seam` per triangle: `Seam.ENFORCE`,
  `Seam.BLOCK` or `Seam.NONE`) and `swap_mesh` writes them as `paint_seam`, so the seam lands
  where the build says, rebuild after rebuild. `read_mesh` reads whole-triangle seam paint back
  the same way.

### Several objects

```python
from lib3mf_slicer_settings import put_3mfs, read_mesh, read_meshes, read_meshes_and_names, swap_meshes

# One new mesh per object; here the kit's base and lid, named as the slicer should show them.
report = swap_meshes("kit_print.3mf", [read_mesh("base.stl"), read_mesh("lid.stl")],
                     names=["base", "lid"])
for o in report.objects:
    print(o.name, o.added, o.new_size)
print(report.added, report.removed)

# The same from one multi-object 3MF: its meshes, in build order.
swap_meshes("kit_print.3mf", read_meshes("build/kit.3mf"))

# With their names too (None for an unnamed object: it keeps its name, matches by position).
meshes, names = read_meshes_and_names("build/kit.3mf")
swap_meshes("kit_print.3mf", meshes, names=names)

# Or: install a freshly generated multi-object 3MF at a path, like put_3mf.
put = put_3mfs("build/kit.3mf", "kit_print.3mf")   # Swapped(MultiSwapReport), or Copied()
```

A *mesh object* is one mesh of the project. Its copies (the same object placed several times)
are one unit: they all get the same new mesh. The order is build order, the order the slicer's
object list shows; `read_meshes` reads the meshes of an STL or 3MF in that order, one per mesh
object.

- **Match.** With `names` (one per new mesh; None for no name), a new mesh whose name is the
  name of exactly one object, and of no other new mesh, takes that object. The other new meshes
  take the remaining objects by position, in build order, so duplicate names (the two halves of a
  cut part often share one) fall back to position. Without `names`, the match is by position
  only. Given names are written as the objects' names.
- **Swapped objects.** Each is fitted to its own placement (centred where the old mesh was,
  lowest point on the bed) and gets its own `source_offset_*`. Its name (unless `names` sets
  it), extruder and per-object settings are kept.
- **More new meshes than objects:** each extra mesh becomes a new object, cloned from the last
  object of the project: its settings, extruder, rotation and plate. The model file, rels,
  build item, `model_settings.config` records and plate instance are added, with fresh ids.
- **Fewer new meshes than objects:** the objects left over are removed, with all their copies,
  model files, build items and records.
- **Only in a slicer layout.** Adding or removing objects needs each mesh in a model file of its
  own, placed by a parent object, as the slicers save them. A plain 3MF (OpenSCAD's) only swaps N
  meshes for N.
- **Placement of added objects.** `at` gives the bed position (x, y) of a mesh's centre, one
  entry per new mesh (a swapped mesh's entry is ignored). A None entry, or no `at`, leaves the
  mesh to `layout`: `"row"` (default) to the right of the rightmost object, `gap` mm apart; `"random"`
  at spots drawn from `seed` on the bed (its `printable_area`, else 256 x 256 mm), clear of the
  other objects, falling back to the row. This only matters on first open: the slicer can
  re-arrange the plate.
- **Report.** `MultiSwapReport.objects` holds one `SwapReport` per object of the result, in build
  order, the added ones last (`old_size=None`, so `added` is True); `added` and `removed` count the
  objects added and removed. `SwapReport.copies` is the number of copies of that object.
- **Stale until re-saved.** The plate thumbnails (`Metadata/plate_N.png`, ...) and the bounding
  boxes in `Metadata/plate_N.json` are left as they were; the slicer rewrites them on its next
  save.
- `put_3mfs(new_3mf, dst)` reads the meshes of `new_3mf` with their names, and calls
  `swap_meshes` on `dst` when it is a slicer project; otherwise it writes a fresh copy of
  `new_3mf` there and returns `Copied()`. `put_3mf` stays one-object.
- On error (`ThreeMFError`: no meshes, `names` or `at` of the wrong length, an unknown `layout`,
  copies of one object that differ by more than an XY shift, a different count in a plain 3MF)
  the file is left untouched.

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
