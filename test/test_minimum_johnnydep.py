"""CLI compatibility with the minimum supported JohnnyDep release."""

import importlib.metadata
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from it_depends._cli import main
from it_depends.pip import PipResolver


@pytest.mark.skipif(importlib.metadata.version("johnnydep") != "1.20.6", reason="Requires minimum JohnnyDep")
@pytest.mark.timeout(90)
def test_minimum_johnnydep_keeps_json_stdout_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    assert importlib.util.find_spec("loguru") is None
    source = tmp_path / "fixture"
    source.mkdir()
    (source / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools"]\nbuild-backend = "setuptools.build_meta"\n'
        '\n[project]\nname = "local-review-fixture"\nversion = "1.0.0"\n'
    )
    # This test exercises JohnnyDep's wheel metadata and logging. Native tracing builds a Docker image.
    monkeypatch.setattr(PipResolver, "docker_setup", lambda _self: None)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setenv("PIP_NO_BUILD_ISOLATION", "false")
    monkeypatch.setenv("PIP_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "it-depends",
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
    )
    main()
    stdout = capfd.readouterr().out
    assert "pip:local-review-fixture" in json.loads(stdout)
    assert "init johnnydist" not in stdout
