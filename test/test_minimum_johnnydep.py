"""CLI compatibility with the minimum supported JohnnyDep release."""

import importlib.metadata
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(importlib.metadata.version("johnnydep") != "1.20.6", reason="Requires minimum JohnnyDep")
def test_minimum_johnnydep_keeps_json_stdout_clean(tmp_path: Path) -> None:
    assert importlib.util.find_spec("loguru") is None
    source = tmp_path / "fixture"
    source.mkdir()
    (source / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools"]\nbuild-backend = "setuptools.build_meta"\n'
        '\n[project]\nname = "local-review-fixture"\nversion = "1.0.0"\n'
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "it_depends",
            "--trust",
            "--log-level",
            "error",
            "--depth-limit",
            "1",
            "--max-workers",
            "1",
            "--database",
            ":memory:",
            str(source),
        ],
        cwd=tmp_path,
        env=os.environ | {"PIP_NO_INDEX": "1", "PIP_NO_BUILD_ISOLATION": "false", "PIP_CACHE_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr
    assert "pip:local-review-fixture" in json.loads(result.stdout)
    assert "init johnnydist" not in result.stdout
