"""Edit slicer 3MF projects (Creality Print, OrcaSlicer, Bambu Studio, PrusaSlicer) without losing
their print settings, plate layout or thumbnails."""

from .settings import Change, SettingsReport, SettingValue, Stored, apply_print_settings, read_print_settings
from .threemf import (
    Affine,
    Mesh,
    PathLike,
    SwapReport,
    ThreeMFError,
    Tri,
    Vec,
    as_path,
    fit_mesh,
    is_slicer_project,
    private_paths,
    put_3mf,
    read_mesh,
    read_project_objects,
    read_stl,
    scrub_paths,
    swap_mesh,
)

__all__ = [
    "Affine",
    "Change",
    "Mesh",
    "PathLike",
    "SettingValue",
    "SettingsReport",
    "Stored",
    "SwapReport",
    "ThreeMFError",
    "Tri",
    "Vec",
    "apply_print_settings",
    "as_path",
    "fit_mesh",
    "is_slicer_project",
    "private_paths",
    "put_3mf",
    "read_mesh",
    "read_print_settings",
    "read_project_objects",
    "read_stl",
    "scrub_paths",
    "swap_mesh",
]
