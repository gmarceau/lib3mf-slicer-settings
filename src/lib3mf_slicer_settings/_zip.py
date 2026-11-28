"""Read a 3MF (a zip) whole, and write it back with some entries replaced and every other byte kept."""

from __future__ import annotations

import os
import stat
import tempfile
import zipfile
import zlib
from collections.abc import Mapping
from dataclasses import dataclass

from plumbum import local

from .common import PathLike, ThreeMFError, as_path

PROJECT_SETTINGS = "Metadata/project_settings.config"
MODEL_SETTINGS = "Metadata/model_settings.config"
SLICER_CONFIGS = (PROJECT_SETTINGS, "Metadata/Slic3r_PE.config")
DEFAULT_ROOT_MODEL = "3D/3dmodel.model"


@dataclass(frozen=True)
class Package:
    """The entries of a zip, in order, with their bytes."""

    infos: list[zipfile.ZipInfo]
    contents: dict[str, bytes]
    comment: bytes = b""

    def text(self, name: str) -> str | None:
        """Entry `name` decoded as UTF-8, or None if there is no such entry."""
        data = self.contents.get(name)
        return None if data is None else data.decode("utf-8")


def read_package(path: PathLike) -> Package:
    """Every entry of the zip at `path`. A file that isn't a valid zip is a ThreeMFError."""
    try:
        with zipfile.ZipFile(path) as z:
            infos = z.infolist()
            return Package(infos, {i.filename: z.read(i.filename) for i in infos}, z.comment)
    except (zipfile.BadZipFile, zlib.error) as e:
        raise ThreeMFError(f"{path}: not a zip / 3MF file, or corrupt ({e})") from e


def write_package(path: PathLike, package: Package, replace: Mapping[str, str]) -> None:
    """Writes `package` to `path` (which must exist), with the same entries in the same order,
    the text of those in `replace` swapped in. Keeps the zip comment and the file mode of `path`;
    goes through a unique temp file next to it, removed on error."""
    dest = as_path(path)
    fd, name = tempfile.mkstemp(prefix=dest.name + ".", suffix=".tmp", dir=dest.dirname)
    os.close(fd)
    tmp = local.path(name)
    try:
        with zipfile.ZipFile(tmp, "w") as out:
            out.comment = package.comment
            for info in package.infos:
                data = replace[info.filename].encode("utf-8") if info.filename in replace else package.contents[info.filename]
                out.writestr(info, data)
        tmp.chmod(stat.S_IMODE(dest.stat().st_mode))
        tmp.move(dest)
    finally:
        if tmp.exists():
            tmp.delete()
