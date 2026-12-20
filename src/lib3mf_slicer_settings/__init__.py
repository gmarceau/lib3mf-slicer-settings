"""Edit slicer 3MF projects (Creality Print, OrcaSlicer, Bambu Studio) without losing
their print settings, plate layout or thumbnails."""

from ._layout import XY, Layout
from .check import check_project
from .common import StrPath, ThreeMFError
from .mesh import SEAM_BLOCK, SEAM_ENFORCE, Mesh, Seam, Tri, Vec, paint_color_code
from .project import MeshObject, is_slicer_project, read_mesh, read_meshes, read_meshes_and_names, read_project_objects
from .scrub import PrivatePath, private_paths, scrub_paths
from .section import Section
from .settings import Change, SettingsReport, SettingValue, Stored, apply_print_settings, read_print_settings
from .swap import Copied, MultiSwapReport, SwapReport, Swapped, put_3mf, put_3mfs, swap_mesh, swap_meshes

__all__ = [
    "SEAM_BLOCK",
    "SEAM_ENFORCE",
    "XY",
    "Change",
    "Copied",
    "Layout",
    "Mesh",
    "MeshObject",
    "MultiSwapReport",
    "PrivatePath",
    "Seam",
    "Section",
    "SettingValue",
    "SettingsReport",
    "Stored",
    "StrPath",
    "SwapReport",
    "Swapped",
    "ThreeMFError",
    "Tri",
    "Vec",
    "apply_print_settings",
    "check_project",
    "is_slicer_project",
    "paint_color_code",
    "private_paths",
    "put_3mf",
    "put_3mfs",
    "read_mesh",
    "read_meshes",
    "read_meshes_and_names",
    "read_print_settings",
    "read_project_objects",
    "scrub_paths",
    "swap_mesh",
    "swap_meshes",
]
