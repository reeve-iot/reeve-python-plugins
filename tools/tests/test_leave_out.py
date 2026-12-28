import gzip
import hashlib
import io
import tarfile
import zipfile
from pathlib import Path, PurePosixPath

import pytest

import leave_out
from leave_out import CHANGED, PLATFORMS, UNCHANGED, LeaveOutError, LeftOut

PART = LeftOut(
    "some-package",
    "1.2.3",
    PurePosixPath("some/part"),
    frozenset({"__init__.py", "deep/code.py"}),
    ("_read_part", "draw_part"),
    {"some/kept.py": hashlib.sha256(b"").hexdigest()},
)
KEPT = [f"{platform}/packages/some/__init__.py" for platform in PLATFORMS]


@pytest.fixture
def builds(tmp_path: Path) -> Path:
    for platform in PLATFORMS:
        packages = tmp_path / platform / "packages"
        for name in ("__init__.py", "kept.py", "part/__init__.py", "part/deep/code.py"):
            file = packages / "some" / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("")
        record = packages / "some_package-1.2.3.dist-info" / "RECORD"
        record.parent.mkdir()
        record.write_text("some/kept.py,,0\nsome/part/__init__.py,,0\nsome/part/deep/code.py,,0\n")
        (tmp_path / platform / "THIRD-PARTY-NOTICES.txt").write_text(f"Tests are left out. {UNCHANGED}\n")
    return tmp_path


def layer(directory: Path, *names: str, **contents: bytes) -> Path:
    path = directory / "layer.tar"
    with tarfile.open(path, "w") as tar:
        for name, content in (dict.fromkeys(names, b"") | contents).items():
            member = tarfile.TarInfo(name)
            member.size = len(content)
            tar.addfile(member, io.BytesIO(content))
    return path


def zipped() -> bytes:
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        archive.writestr("some/part/code.py", "")
    return content.getvalue()


def files_of(builds: Path) -> list[str]:
    return [file.relative_to(builds).as_posix() for file in builds.rglob("*") if file.is_file()]


def test_the_directory_is_removed_for_both_platforms(builds: Path) -> None:
    leave_out.remove(builds, [PART])

    for platform in PLATFORMS:
        packages = builds / platform / "packages"
        assert not (packages / "some/part").exists()
        assert (packages / "some/kept.py").is_file()
        assert (packages / "some_package-1.2.3.dist-info/RECORD").read_text() == "some/kept.py,,0\n"
        assert CHANGED in (builds / platform / "THIRD-PARTY-NOTICES.txt").read_text()
    leave_out.check(layer(builds, *files_of(builds)), [PART])


def test_another_version_fails(builds: Path) -> None:
    for platform in PLATFORMS:
        packages = builds / platform / "packages"
        (packages / "some_package-1.2.3.dist-info").rename(packages / "some_package-1.2.4.dist-info")
    with pytest.raises(LeaveOutError, match=r"has no some-package 1\.2\.3"):
        leave_out.remove(builds, [PART])


@pytest.mark.parametrize("version", ["1.2.2", "1.2.4"])
def test_a_second_copy_with_another_version_fails(builds: Path, version: str) -> None:
    other = builds / PLATFORMS[1] / f"packages-cp314/some_package-{version}.dist-info"
    other.mkdir(parents=True)
    (other / "RECORD").write_text("some/part/__init__.py,,0\n")
    with pytest.raises(LeaveOutError, match=f"has some-package {version}"):
        leave_out.remove(builds, [PART])
    assert (builds / PLATFORMS[1] / "packages/some/part").is_dir()


@pytest.mark.parametrize("change", ["changed", "gone"])
def test_a_file_that_the_plugin_repeats_has_to_be_the_same(builds: Path, change: str) -> None:
    file = builds / PLATFORMS[1] / "packages/some/kept.py"
    if change == "changed":
        file.write_text("new = 1\n")
    else:
        file.unlink()
    with pytest.raises(LeaveOutError, match=r"some/kept\.py is not the one"):
        leave_out.remove(builds, [PART])
    assert (builds / PLATFORMS[1] / "packages/some/part").is_dir()


@pytest.mark.parametrize("change", ["more", "fewer", "none"])
def test_other_files_fail(builds: Path, change: str) -> None:
    part = builds / PLATFORMS[1] / "packages/some/part"
    match change:
        case "more":
            (part / "new.py").write_text("")
        case "fewer":
            (part / "deep/code.py").unlink()
        case _:
            part.rename(part.with_name("moved"))
    with pytest.raises(LeaveOutError, match="does not have the files that are left out"):
        leave_out.remove(builds, [PART])


def test_notices_with_another_text_fail(builds: Path) -> None:
    (builds / PLATFORMS[0] / "THIRD-PARTY-NOTICES.txt").write_text("Other words.")
    with pytest.raises(LeaveOutError, match="any more"):
        leave_out.remove(builds, [PART])


@pytest.mark.parametrize(
    "name",
    [
        "linux-arm64/packages/some/part/other.py",
        "linux-arm64/packages-cp314/some/part/__init__.py",
        "linux-x64/packages/some/moved/code.py",
        "linux-x64/packages/some/__pycache__/code.cpython-314.pyc",
        "linux-x64/packages-cp315/some/code.cpython-315-x86_64-linux-gnu.so",
    ],
)
def test_a_file_that_is_back_in_the_package_is_found(tmp_path: Path, name: str) -> None:
    leave_out.check(layer(tmp_path, *KEPT), [PART])
    with pytest.raises(LeaveOutError, match="is to be left out"):
        leave_out.check(layer(tmp_path, *KEPT, name), [PART])


@pytest.mark.parametrize("name", ["packages/some/other.py", "packages-cp314/some/other.pyc", "other.txt"])
@pytest.mark.parametrize("content", [b"def _read_part(data):\n", b"\xe3\x00\xfadraw_part\x00"])
def test_the_code_is_found_in_a_file_with_another_name(tmp_path: Path, name: str, content: bytes) -> None:
    path = f"linux-arm64/{name}"
    leave_out.check(layer(tmp_path, *KEPT, **{path: b"def read(data):\n"}), [PART])
    with pytest.raises(LeaveOutError, match=f"{path} has (_read_part|draw_part), which is to be left out"):
        leave_out.check(layer(tmp_path, *KEPT, **{path: content}), [PART])


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("a.egg", b""),
        ("a.whl", b""),
        ("a.zip", b""),
        ("a.tar.gz", b""),
        ("data.bin", zipped()),
        ("more.bin", gzip.compress(b"")),
    ],
)
def test_an_archive_fails_as_nobody_looks_into_it(tmp_path: Path, name: str, content: bytes) -> None:
    path = f"linux-x64/packages/{name}"
    with pytest.raises(LeaveOutError, match=f"{path} is an archive"):
        leave_out.check(layer(tmp_path, *KEPT, **{path: content}), [PART])


def test_a_package_without_the_library_is_not_taken_for_a_clean_one(tmp_path: Path) -> None:
    with pytest.raises(LeaveOutError, match="has no some for linux-arm64"):
        leave_out.check(layer(tmp_path, "linux-x64/packages/some/__init__.py"), [PART])


def test_the_table_of_a_plugin_is_read(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.leave-out.some-package]\nversion = "1.2.3"\ndirectory = "some/part"\n'
        'files = ["__init__.py", "deep/code.py"]\nmarks = ["_read_part", "draw_part"]\n'
        f'[tool.leave-out.some-package.repeated]\n"some/kept.py" = "{PART.repeated["some/kept.py"]}"\n'
    )
    assert leave_out.read(tmp_path) == [PART]
    (tmp_path / "pyproject.toml").write_text("[project]\n")
    assert leave_out.read(tmp_path) == []
