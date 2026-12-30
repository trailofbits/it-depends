"""Check a built distribution and its installation under Python 3.13."""

import sys
import tarfile
from importlib.metadata import distribution
from pathlib import Path
from zipfile import ZipFile

import tomllib

import it_depends


def check_distribution(archive: Path) -> None:
    project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]
    installed = distribution("it-depends")
    assert it_depends.__version__ == installed.version == project["version"]
    assert Path(it_depends.__file__).samefile(installed.locate_file("it_depends/__init__.py"))
    assert installed.metadata["License-Expression"] == project["license"]
    assert set(installed.metadata.get_all("License-File")) == {"LICENSE", "COPYING"}

    stem = f"it_depends-{installed.version}"
    for name in ("LICENSE", "COPYING"):
        expected = Path(name).read_bytes()
        if archive.suffix == ".whl":
            with ZipFile(archive) as wheel:
                assert wheel.read(f"{stem}.dist-info/licenses/{name}") == expected
        else:
            with tarfile.open(archive) as sdist:
                member = sdist.extractfile(f"{stem}/{name}")
                assert member is not None
                assert member.read() == expected


if __name__ == "__main__":
    check_distribution(Path(sys.argv[1]))
