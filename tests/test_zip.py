"""Reading and rewriting the zip of a 3MF (_zip.py): read_package, write_package, and their errors."""

from __future__ import annotations

import os
import re
import zipfile

import pytest
from plumbum.path.local import LocalPath

from lib3mf_slicer_settings._zip import Package, read_package, write_package
from lib3mf_slicer_settings.common import ThreeMFError


def _plain_zip(path: LocalPath, comment: bytes = b"") -> Package:
    with zipfile.ZipFile(str(path), "w") as z:
        z.writestr("a.txt", b"a")
        z.writestr("b.txt", b"b")
        z.comment = comment
    return read_package(path)


def test_read_package(tmp: LocalPath) -> None:
    package = _plain_zip(tmp / "p.3mf", b"made by hand")
    assert [i.filename for i in package.infos] == ["a.txt", "b.txt"]
    assert package.contents == {"a.txt": b"a", "b.txt": b"b"} and package.comment == b"made by hand"
    assert package.text("a.txt") == "a" and package.text("missing") is None


def test_package_text_of_an_entry_not_utf8_is_a_threemf_error(tmp: LocalPath) -> None:
    package = _plain_zip(tmp / "p.3mf")
    bad = Package(package.infos, {**package.contents, "a.txt": b"\xff"})
    with pytest.raises(ThreeMFError, match=r"^a\.txt is not valid UTF-8"):
        bad.text("a.txt")


@pytest.mark.parametrize("data", [b"not a zip at all", b""])
def test_read_package_of_a_non_zip_is_a_threemf_error(tmp: LocalPath, data: bytes) -> None:
    path = tmp / "junk.3mf"
    path.write(data, mode="wb")
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: not a zip"):
        read_package(path)


def test_read_package_of_a_missing_file_is_a_threemf_error(tmp: LocalPath) -> None:
    path = tmp / "missing.3mf"
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: can't read"):
        read_package(path)


def test_read_package_of_a_directory_is_a_threemf_error(tmp: LocalPath) -> None:
    path = tmp / "dir.3mf"
    path.mkdir()
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: can't read"):
        read_package(path)


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads any file")
def test_read_package_of_an_unreadable_file_is_a_threemf_error(tmp: LocalPath) -> None:
    path = tmp / "unreadable.3mf"
    _plain_zip(path)
    path.chmod(0o000)
    with pytest.raises(ThreeMFError, match=rf"^{re.escape(str(path))}: can't read"):
        read_package(path)


def test_write_package_keeps_comment_and_mode_and_leaves_no_temp_file(tmp: LocalPath) -> None:
    path = tmp / "p.3mf"
    package = _plain_zip(path, b"made by hand")
    path.chmod(0o640)
    (tmp / "p.3mf.tmp").write(b"unrelated", mode="wb")  # the old fixed temp name must not be touched

    write_package(path, package, {"a.txt": "new"})

    with zipfile.ZipFile(str(path)) as z:
        assert z.comment == b"made by hand" and z.read("a.txt") == b"new" and z.read("b.txt") == b"b"
    assert path.stat().st_mode & 0o777 == 0o640
    assert sorted(p.name for p in tmp.list()) == ["p.3mf", "p.3mf.tmp"]
    assert (tmp / "p.3mf.tmp").read(mode="rb") == b"unrelated"


def test_write_package_failure_leaves_the_original_and_no_temp_file(tmp: LocalPath) -> None:
    path = tmp / "p.3mf"
    package = _plain_zip(path)
    before = path.read(mode="rb")
    with pytest.raises(ThreeMFError, match="the package has no content for: b.txt"):
        write_package(path, Package(package.infos, {"a.txt": b"a"}), {})  # "b.txt" has no content
    assert path.read(mode="rb") == before
    assert [p.name for p in tmp.list()] == ["p.3mf"]


@pytest.mark.parametrize("key", ["A.txt", "/a.txt", "c.txt"])  # case, leading slash, wrong name
def test_write_package_with_an_unmatched_replace_key_is_a_threemf_error(tmp: LocalPath, key: str) -> None:
    path = tmp / "p.3mf"
    package = _plain_zip(path)
    before = path.read(mode="rb")
    with pytest.raises(ThreeMFError, match=f"no zip entry to replace: {re.escape(key)}"):
        write_package(path, package, {key: "new"})
    assert path.read(mode="rb") == before
    assert [p.name for p in tmp.list()] == ["p.3mf"]


def test_write_package_round_trips_a_successful_replace(tmp: LocalPath) -> None:
    path = tmp / "p.3mf"
    package = _plain_zip(path, b"made by hand")

    write_package(path, package, {"a.txt": "new", "b.txt": "newer"})

    reread = read_package(path)
    assert [i.filename for i in reread.infos] == ["a.txt", "b.txt"]
    assert reread.contents == {"a.txt": b"new", "b.txt": b"newer"} and reread.comment == b"made by hand"


def test_write_package_removes_entries_and_keeps_the_order_of_the_rest(tmp: LocalPath) -> None:
    path = tmp / "p.3mf"
    with zipfile.ZipFile(str(path), "w") as z:
        for name in ("a.txt", "b.txt", "c.txt"):
            z.writestr(name, name.encode())
    package = read_package(path)

    write_package(path, package, {"c.txt": "new"}, remove=["b.txt"])

    reread = read_package(path)
    assert [i.filename for i in reread.infos] == ["a.txt", "c.txt"]
    assert reread.contents == {"a.txt": b"a.txt", "c.txt": b"new"}


@pytest.mark.parametrize(
    ("replace", "remove", "message"),
    [
        ({}, ["c.txt"], "no zip entry to remove: c.txt"),
        ({"a.txt": "new"}, ["a.txt"], "zip entries both replaced and removed: a.txt"),
    ],
    ids=["missing", "also replaced"],
)
def test_write_package_with_a_bad_remove_key_is_a_threemf_error(
    tmp: LocalPath, replace: dict[str, str], remove: list[str], message: str
) -> None:
    path = tmp / "p.3mf"
    package = _plain_zip(path)
    before = path.read(mode="rb")
    with pytest.raises(ThreeMFError, match=message):
        write_package(path, package, replace, remove=remove)
    assert path.read(mode="rb") == before
    assert [p.name for p in tmp.list()] == ["p.3mf"]


def test_write_package_inserts_added_entries_after_their_folder(tmp: LocalPath) -> None:
    """An added entry goes after the last entry of its folder, with its compression and date (after
    the one added before it there); one whose folder has none goes at the end, deflated."""
    path = tmp / "p.3mf"
    with zipfile.ZipFile(str(path), "w") as z:
        z.writestr(zipfile.ZipInfo("3D/a.model", (2020, 1, 2, 3, 4, 6)), b"a")
        z.writestr(zipfile.ZipInfo("Metadata/x.config", (2021, 1, 1, 0, 0, 0)), b"x", zipfile.ZIP_DEFLATED)
    package = read_package(path)

    write_package(path, package, {}, add={"3D/b.model": "b", "Other/new.txt": "n", "3D/c.model": "c"})

    with zipfile.ZipFile(str(path)) as z:
        infos = z.infolist()
        assert [i.filename for i in infos] == ["3D/a.model", "3D/b.model", "3D/c.model", "Metadata/x.config", "Other/new.txt"]
        assert [i.compress_type for i in infos] == [zipfile.ZIP_STORED] * 3 + [zipfile.ZIP_DEFLATED] * 2
        assert infos[1].date_time == infos[0].date_time
        assert [z.read(i) for i in infos] == [b"a", b"b", b"c", b"x", b"n"]


def test_write_package_refuses_to_add_an_entry_it_has(tmp: LocalPath) -> None:
    path = tmp / "p.3mf"
    package = _plain_zip(path)
    before = path.read(mode="rb")
    with pytest.raises(ThreeMFError, match="zip entries to add already exist: a.txt"):
        write_package(path, package, {}, add={"a.txt": "new"})
    assert path.read(mode="rb") == before
