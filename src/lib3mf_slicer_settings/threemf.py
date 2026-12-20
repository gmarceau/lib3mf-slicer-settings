"""The old home of the mesh types, kept so callers that import `Tri` and `Vec` from here still
work: import them from the package root instead."""

from .mesh import Tri, Vec

__all__ = ["Tri", "Vec"]
