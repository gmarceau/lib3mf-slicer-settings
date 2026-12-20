"""Re-exports `Tri` and `Vec` for callers that import them from here; the package root exports
them too."""

from .mesh import Tri, Vec

__all__ = ["Tri", "Vec"]
