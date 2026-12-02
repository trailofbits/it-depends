"""Tests for the CMake resolver's argument parsing and availability checks."""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import pytest

from it_depends.cmake import CMakeResolver
from it_depends.reporting import Diagnostic, Event, reporting_session
from it_depends.repository import SourceRepository


class TestGetNames(TestCase):
    """Tests for CMakeResolver._get_names, which is pure."""

    def setUp(self) -> None:
        self.resolver = CMakeResolver()

    def test_returns_nothing_without_a_names_keyword(self) -> None:
        assert self.resolver._get_names(["FIND_LIBRARY", "foo"], ["REQUIRED"]) == []  # noqa: SLF001

    def test_returns_everything_after_names_when_no_keyword_matches(self) -> None:
        assert self.resolver._get_names(["FIND_LIBRARY", "NAMES", "a", "b"], []) == ["a", "b"]  # noqa: SLF001

    def test_returns_nothing_when_names_is_last(self) -> None:
        assert self.resolver._get_names(["FIND_LIBRARY", "NAMES"], []) == []  # noqa: SLF001

    def test_stops_at_the_first_matching_keyword(self) -> None:
        args = ["FIND_LIBRARY", "NAMES", "a", "b", "REQUIRED", "c"]
        assert self.resolver._get_names(args, ["REQUIRED"]) == ["a", "b"]  # noqa: SLF001

    def test_stops_on_a_keyword_prefix(self) -> None:
        # startswith is what the implementation tests, not equality.
        args = ["NAMES", "a", "PATHS", "/usr"]
        assert self.resolver._get_names(args, ["PATH"]) == ["a"]  # noqa: SLF001

    def test_splits_semicolon_separated_names(self) -> None:
        assert self.resolver._get_names(["NAMES", "a;b;c"], []) == ["a", "b", "c"]  # noqa: SLF001

    def test_uses_the_first_names_keyword(self) -> None:
        args = ["NAMES", "a", "NAMES", "b"]
        assert self.resolver._get_names(args, []) == ["a", "NAMES", "b"]  # noqa: SLF001


class TestIsAvailable(TestCase):
    """Tests for CMakeResolver.is_available."""

    def setUp(self) -> None:
        # The resolver is a singleton, so a tool path cached by an earlier test
        # would otherwise short-circuit the resolution below. Patching scopes the
        # reset to this test and restores the cached value when it ends.
        patcher = patch.object(CMakeResolver(), "_tool_path", None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_unavailable_when_parse_cmake_is_missing(self) -> None:
        with patch("it_depends.cmake.cmake_parsing", None):
            availability = CMakeResolver().is_available()
        assert availability.is_available is False
        assert "parse_cmake" in (availability.reason or "")

    def test_unavailable_when_the_cmake_binary_is_missing(self) -> None:
        with (
            patch("it_depends.cmake.cmake_parsing", object()),
            patch("it_depends.cmake.resolve_executable", side_effect=FileNotFoundError),
        ):
            availability = CMakeResolver().is_available()
        assert availability.is_available is False
        assert "cmake" in (availability.reason or "")

    def test_available_when_both_are_present(self) -> None:
        with (
            patch("it_depends.cmake.cmake_parsing", object()),
            patch("it_depends.cmake.resolve_executable", return_value="/usr/bin/cmake"),
        ):
            availability = CMakeResolver().is_available()
        assert availability.is_available is True


class TestToolPath(TestCase):
    """Tests for CMakeResolver.tool_path caching."""

    def setUp(self) -> None:
        # See TestIsAvailable.setUp.
        patcher = patch.object(CMakeResolver(), "_tool_path", None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_resolves_once_and_caches(self) -> None:
        resolver = CMakeResolver()
        with patch("it_depends.cmake.resolve_executable", return_value="/usr/bin/cmake") as mock:
            assert resolver.tool_path == "/usr/bin/cmake"
            assert resolver.tool_path == "/usr/bin/cmake"
        assert mock.call_count == 1

    def test_the_resolver_is_shared_so_the_path_is_cached_across_constructions(self) -> None:
        # CMakeResolver() hands back the same instance, so a second construction
        # does not re-resolve. Worth pinning: it is why a cached tool path leaks
        # between tests unless setUp scopes it (see above).
        with patch("it_depends.cmake.resolve_executable", return_value="/usr/bin/cmake") as mock:
            first = CMakeResolver()
            second = CMakeResolver()
            assert first is second
            assert first.tool_path == "/usr/bin/cmake"
            assert second.tool_path == "/usr/bin/cmake"
        assert mock.call_count == 1


@pytest.mark.skipif(shutil.which("cmake") is None, reason="Requires CMake")
def test_trace_keeps_source_intact_and_reads_relative_project_files(tmp_path: Path) -> None:
    source = tmp_path / "project"
    source.mkdir()
    script = tmp_path / "original"
    script.write_text("cmake_minimum_required(VERSION 3.16)\nproject(sample NONE)\ninclude(version.cmake)\n")
    (source / "CMakeLists.txt").symlink_to(script)
    (source / "version.cmake").write_text("set(sample_VERSION 1.2.3)\n")
    modified_ns = script.stat().st_mtime_ns
    result = CMakeResolver().resolve_from_source(SourceRepository(source))
    assert result is not None
    assert result.name == "sample"
    assert str(result.version) == "1.2.3"
    assert script.stat().st_mtime_ns == modified_ns


@pytest.mark.skipif(shutil.which("cmake") is None, reason="Requires CMake")
@pytest.mark.parametrize("relative", ["../shared.cmake", "../../shared.cmake"])
def test_trace_includes_dependencies_from_ancestors(tmp_path: Path, relative: str) -> None:
    source = tmp_path / "nested" / "component with spaces"
    source.mkdir(parents=True)
    script = source / "CMakeLists.txt"
    script.write_text(
        "cmake_minimum_required(VERSION 3.16)\nproject(sample NONE)\n"
        f'set(shared "${{CMAKE_CURRENT_LIST_DIR}}/{relative}")\n'
        'if(EXISTS "${shared}")\ninclude("${shared}")\nendif()\n'
    )
    (source / relative).write_text("find_package(ItDependsTraceProbe CONFIG QUIET)\n")
    with patch("it_depends.cmake.file_to_package", return_value="trace-probe-dev"):
        result = CMakeResolver().resolve_from_source(SourceRepository(source))
    assert result is not None
    dependencies = {dependency.package_full_name for dependency in result.dependencies}
    assert dependencies == {"ubuntu:trace-probe-dev"}


@pytest.mark.skipif(shutil.which("cmake") is None, reason="Requires CMake")
def test_failed_configure_reports_only_dependencies_reached(tmp_path: Path) -> None:
    script = tmp_path / "CMakeLists.txt"
    script.write_text(
        "cmake_minimum_required(VERSION 3.16)\nproject(sample NONE)\n"
        "find_package(ItDependsBefore CONFIG QUIET)\n"
        'message(FATAL_ERROR "probe stops configure")\n'
        "find_package(ItDependsAfter CONFIG QUIET)\n"
    )
    original = script.read_bytes()
    events: list[Event] = []
    with (
        patch("it_depends.cmake.file_to_package", side_effect=["before-dev", "after-dev"]),
        reporting_session(events.append),
    ):
        result = CMakeResolver().resolve_from_source(SourceRepository(tmp_path))
    assert result is not None
    dependencies = {dependency.package_full_name for dependency in result.dependencies}
    assert dependencies == {"ubuntu:before-dev"}
    messages = [event.message for event in events if isinstance(event, Diagnostic)]
    assert any("dependency results may be incomplete" in message for message in messages)
    assert any("probe stops configure" in message for message in messages)
    assert script.read_bytes() == original


@pytest.mark.skipif(shutil.which("cmake") is None, reason="Requires CMake")
def test_configure_file_cannot_overwrite_source_file(tmp_path: Path) -> None:
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.16)\nproject(sample NONE)\n"
        'configure_file(new.in "${CMAKE_CURRENT_SOURCE_DIR}/generated.txt" COPYONLY)\n'
    )
    (tmp_path / "new.in").write_text("regenerated\n")
    generated = tmp_path / "generated.txt"
    generated.write_text("original\n")
    events: list[Event] = []
    with reporting_session(events.append):
        result = CMakeResolver().resolve_from_source(SourceRepository(tmp_path))
    assert result is not None
    assert generated.read_text() == "original\n"
    assert any(
        isinstance(event, Diagnostic) and "dependency results may be incomplete" in event.message for event in events
    )


@pytest.mark.skipif(shutil.which("cmake") is None, reason="Requires CMake")
def test_configure_subprocess_writes_relative_output_in_build_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.16)\nproject(sample NONE)\n"
        'execute_process(COMMAND "${CMAKE_COMMAND}" -E touch marker.txt)\n'
        'if(EXISTS "${CMAKE_BINARY_DIR}/marker.txt")\nset(sample_VERSION 1.2.3)\nendif()\n'
    )
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.chdir(caller)
    result = CMakeResolver().resolve_from_source(SourceRepository(tmp_path))
    assert result is not None
    assert str(result.version) == "1.2.3"
    assert not (caller / "marker.txt").exists()


@pytest.mark.parametrize("trace_content", [None, b""], ids=["missing", "empty"])
def test_failed_configure_without_trace_reports_context(tmp_path: Path, trace_content: bytes | None) -> None:
    (tmp_path / "CMakeLists.txt").write_text("project(sample NONE)\n")

    def configure(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if trace_content is not None:
            prefix = "--trace-redirect="
            trace_option = next(arg for arg in args if arg.startswith(prefix))
            Path(trace_option.removeprefix(prefix)).write_bytes(trace_content)
        return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"No generator")

    resolver = CMakeResolver()
    with (
        patch.object(resolver, "_tool_path", "cmake"),
        patch("it_depends.cmake.execute", side_effect=configure),
        pytest.raises(RuntimeError, match="CMake produced no dependency trace") as error,
    ):
        resolver.resolve_from_source(SourceRepository(tmp_path))
    assert str(tmp_path) in str(error.value)
    assert "No generator" in str(error.value)


@pytest.mark.skipif(shutil.which("cmake") is None, reason="Requires CMake")
def test_abrupt_exit_during_configure_preserves_cmake_input(tmp_path: Path) -> None:
    source = tmp_path / "CMakeLists.txt"
    source.write_text("project(original NONE)\n")
    code = """
import os, sys
from pathlib import Path
from it_depends import cmake
from it_depends.repository import SourceRepository
cmake.execute = lambda *args, **kwargs: os._exit(130)
cmake.CMakeResolver().resolve_from_source(SourceRepository(Path(sys.argv[1])))
"""
    scratch = tmp_path / "temp"
    scratch.mkdir()
    result = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)], env=os.environ | {"TMPDIR": str(scratch)}, check=False
    )
    expected_status = 130
    assert result.returncode == expected_status
    assert source.read_text() == "project(original NONE)\n"
