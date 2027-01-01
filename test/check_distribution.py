"""Check a built distribution and its installation."""

import sys
import tarfile
import tomllib
from importlib.metadata import distribution
from pathlib import Path
from zipfile import ZipFile

import it_depends


def check_distribution(archive: Path) -> None:
    project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]
    installed = distribution("it-depends")
    assert it_depends.__version__ == installed.version == project["version"]
    module_path = installed.locate_file("it_depends/__init__.py")
    assert isinstance(module_path, Path)
    assert Path(it_depends.__file__).samefile(module_path)
    assert installed.metadata["Requires-Python"] == project["requires-python"]
    assert installed.metadata["License-Expression"] == project["license"]
    assert set(installed.metadata.get_all("License-File", [])) == {"LICENSE", "COPYING"}

    stem = f"it_depends-{installed.version}"
    licenses = {name: Path(name).read_bytes() for name in ("LICENSE", "COPYING")}
    if archive.suffix == ".whl":
        with ZipFile(archive) as wheel:
            assert not any(name.startswith("test/") for name in wheel.namelist())
            for name, expected in licenses.items():
                assert wheel.read(f"{stem}.dist-info/licenses/{name}") == expected
    else:
        with tarfile.open(archive) as sdist:
            tests = [*Path("test").glob("*.py"), *Path("test/repos").glob("*.expected.json")]
            missing = {f"{stem}/{path.as_posix()}" for path in tests} - set(sdist.getnames())
            assert not missing, f"Missing test files in {archive}: {sorted(missing)}"
            for name, expected in licenses.items():
                member = sdist.extractfile(f"{stem}/{name}")
                assert member is not None
                assert member.read() == expected


if __name__ == "__main__":
    check_distribution(Path(sys.argv[1]))
