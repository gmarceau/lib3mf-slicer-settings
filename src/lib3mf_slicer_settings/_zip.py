"""Read a 3MF (a zip) whole, and write it back with some entries replaced and every other byte kept."""

from __future__ import annotations

import os
import stat
import tempfile
import time
import zipfile
import zlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from plumbum import local

from .common import StrPath, ThreeMFError, as_path

PROJECT_SETTINGS = "Metadata/project_settings.config"
MODEL_SETTINGS = "Metadata/model_settings.config"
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

    def strict_text(self, name: str) -> str | None:
        """Entry `name` decoded as UTF-8, or None if there is no such entry — a ThreeMFError when
        the entry is not valid UTF-8 (`text` would raise the bare UnicodeDecodeError)."""
        data = self.contents.get(name)
        if data is None:
            return None
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as e:
            raise ThreeMFError(f"{name} is not valid UTF-8 ({e})") from e


def read_package(path: StrPath) -> Package:
    """Every entry of the zip at `path`. A file that isn't a valid zip, or can't be read, is a
    ThreeMFError."""
    try:
        with zipfile.ZipFile(path) as z:
            infos = z.infolist()
            return Package(infos, {i.filename: z.read(i.filename) for i in infos}, z.comment)
    except (zipfile.BadZipFile, zlib.error) as e:
        raise ThreeMFError(f"{path}: not a zip / 3MF file, or corrupt ({e})") from e
    except OSError as e:
        raise ThreeMFError(f"{path}: can't read it ({e})") from e


def write_package(
    path: StrPath,
    package: Package,
    replace: Mapping[str, str],
    *,
    add: Mapping[str, str] | None = None,
    remove: Iterable[str] = (),
) -> None:
    """Writes `package` to `path` (which must exist), with the same entries in the same order,
    the text of those in `replace` swapped in and those in `remove` left out. Each entry of `add`
    is inserted after the last entry of its folder (after the one `add` put there before it, in
    `add`'s order), with that entry's compression and date; an entry whose folder has none goes
    at the end, deflated. Keeps the zip comment and the file mode of `path`; goes through a unique
    temp file next to it, removed on error. A `replace` or `remove` key matching no entry, a key
    both replaced and removed, an `add` key naming an entry the package already has, or an entry
    of `package` with no content, is a ThreeMFError naming the bad keys, raised before anything is
    written — a mismatched name can't silently drop a requested change."""
    dest = as_path(path)
    entry_names = {info.filename for info in package.infos}
    unmatched = sorted(set(replace) - entry_names)
    if unmatched:
        raise ThreeMFError(f"no zip entry to replace: {', '.join(unmatched)}")
    removed = set(remove)
    unmatched = sorted(removed - entry_names)
    if unmatched:
        raise ThreeMFError(f"no zip entry to remove: {', '.join(unmatched)}")
    both = sorted(removed & set(replace))
    if both:
        raise ThreeMFError(f"zip entries both replaced and removed: {', '.join(both)}")
    clash = sorted(set(add or {}) & entry_names)
    if clash:
        raise ThreeMFError(f"zip entries to add already exist: {', '.join(clash)}")
    missing = sorted(entry_names - set(package.contents))
    if missing:
        raise ThreeMFError(f"the package has no content for: {', '.join(missing)}")
    fd, name = tempfile.mkstemp(prefix=dest.name + ".", suffix=".tmp", dir=dest.dirname)
    os.close(fd)
    tmp = local.path(name)
    try:
        with zipfile.ZipFile(tmp, "w") as out:
            out.comment = package.comment
            for info, data in _with_added(package, replace, removed, add or {}):
                out.writestr(info, data)
        tmp.chmod(stat.S_IMODE(dest.stat().st_mode))
        tmp.move(dest)
    finally:
        if tmp.exists():
            tmp.delete()


def _folder(name: str) -> str:
    return name.rpartition("/")[0]


def _with_added(
    package: Package, replace: Mapping[str, str], removed: set[str], add: Mapping[str, str]
) -> list[tuple[zipfile.ZipInfo, bytes]]:
    """The entries write_package writes, in order, with their bytes: `package`'s kept ones
    (`replace` swapped in), and each of `add` after the last entry of its folder (`write_package`)."""
    entries = [
        (info, replace[info.filename].encode("utf-8") if info.filename in replace else package.contents[info.filename])
        for info in package.infos
        if info.filename not in removed
    ]
    for name, text in add.items():
        folder = _folder(name)
        after = max((k for k, (info, _) in enumerate(entries) if _folder(info.filename) == folder), default=None)
        if after is None:
            info = zipfile.ZipInfo(name, time.localtime()[:6])
            info.compress_type = zipfile.ZIP_DEFLATED
            entries.append((info, text.encode("utf-8")))
        else:
            sibling = entries[after][0]
            info = zipfile.ZipInfo(name, sibling.date_time)
            info.compress_type = sibling.compress_type
            entries.insert(after + 1, (info, text.encode("utf-8")))
    return entries
