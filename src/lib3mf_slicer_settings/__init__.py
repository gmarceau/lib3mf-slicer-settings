"""Edit slicer 3MF projects (Creality Print, OrcaSlicer, Bambu Studio, PrusaSlicer) without losing
their print settings, plate layout or thumbnails."""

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
    read_stl,
    scrub_paths,
    swap_mesh,
)

__all__ = [
    "Affine",
    "Mesh",
    "PathLike",
    "SwapReport",
    "ThreeMFError",
    "Tri",
    "Vec",
    "as_path",
    "fit_mesh",
    "is_slicer_project",
    "private_paths",
    "put_3mf",
    "read_mesh",
    "read_stl",
    "scrub_paths",
    "swap_mesh",
]
