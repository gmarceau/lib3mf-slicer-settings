"""The kinds of settings a slicer project keeps apart."""

from __future__ import annotations

from enum import Enum


class Section(Enum):
    """Process, filament or printer settings; the values are the slicer's profile folder/type names."""

    PROCESS = "process"
    FILAMENT = "filament"
    PRINTER = "machine"
