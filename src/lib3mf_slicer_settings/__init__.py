"""Edit slicer 3MF projects (Creality Print, OrcaSlicer, Bambu Studio) without losing
their print settings, plate layout or thumbnails."""

from .common import StrPath, ThreeMFError
from .section import Section
from .settings import Change, SettingsReport, SettingValue, Stored, apply_print_settings, read_print_settings
from .threemf import (
    SEAM_BLOCK,
    SEAM_ENFORCE,
    XY,
    Layout,
    Mesh,
    MeshObject,
    MultiSwapReport,
    SwapReport,
    is_slicer_project,
    paint_color_code,
    private_paths,
    put_3mf,
    put_3mfs,
    read_mesh,
    read_meshes,
    read_project_objects,
    scrub_paths,
    swap_mesh,
    swap_meshes,
)

__all__ = [
    "SEAM_BLOCK",
    "SEAM_ENFORCE",
    "XY",
    "Change",
    "Layout",
    "Mesh",
    "MeshObject",
    "MultiSwapReport",
    "Section",
    "SettingValue",
    "SettingsReport",
    "Stored",
    "StrPath",
    "SwapReport",
    "ThreeMFError",
    "apply_print_settings",
    "is_slicer_project",
    "paint_color_code",
    "private_paths",
    "put_3mf",
    "put_3mfs",
    "read_mesh",
    "read_meshes",
    "read_print_settings",
    "read_project_objects",
    "scrub_paths",
    "swap_mesh",
    "swap_meshes",
]
