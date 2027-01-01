"""Unit tests for ``it_depends.docker``.

Everything here is pure or mocked: no Docker daemon, no network, no containers.
Private helpers are exercised directly where they are the unit under test.
"""

import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest
from docker.errors import DockerException
from docker.errors import NotFound as ImageNotFound

from it_depends import __version__ as it_depends_version
from it_depends import docker as docker_mod
from it_depends.docker import (
    DockerContainer,
    Dockerfile,
    InMemoryDockerfile,
    InMemoryFile,
    _build_message,
    _discover_podman_socket,
)
from it_depends.reporting import CommandOutput, Event, Progress, reporting_session

_DOCKER_BINARY = "/usr/bin/docker"
_IMAGE_TAG = "1.0"
_TWO_STEPS = 2
_THREE_LINES = 3
_FROM_LINE = "FROM base\n"
_RUN_LINE = "RUN x\n"


class _FakeOS:
    """Minimal stand-in for the ``os`` module used by ``_discover_podman_socket``."""

    def __init__(self, euid: int, environ: dict[str, str]) -> None:
        self._euid = euid
        self.environ = environ

    def geteuid(self) -> int:
        return self._euid


class _FakePath:
    """Minimal stand-in for ``pathlib.Path`` used by ``_discover_podman_socket``.

    The probe only uses ``__truediv__``, ``is_dir``, ``is_socket`` and ``str``.
    """

    dir_exists = True
    socket_exists = True

    def __init__(self, value: object) -> None:
        self.value = str(value)

    def __truediv__(self, other: object) -> "_FakePath":
        return _FakePath(f"{self.value.rstrip('/')}/{other}")

    def is_dir(self) -> bool:
        return type(self).dir_exists

    def is_socket(self) -> bool:
        return type(self).socket_exists

    def __str__(self) -> str:
        return self.value


def _build_steps(events: list[Event]) -> list[tuple[str, int, int | None]]:
    """Pair each Docker output line with the progress visible to the reporter."""
    progress = None
    steps = []
    for event in events:
        if isinstance(event, Progress):
            assert event.total is None or event.completed <= event.total
            progress = event
        elif isinstance(event, CommandOutput):
            assert progress is not None
            steps.append((event.text, progress.completed, progress.total))
    assert progress is not None
    assert progress.finished
    assert steps
    assert (progress.completed, progress.total) == steps[-1][1:]
    return steps


def _write_dockerfile(tmp_path: Path, content: str) -> Dockerfile:
    path = tmp_path / "Dockerfile"
    path.write_text(content)
    return Dockerfile(path)


def _container(*, dockerfile: Dockerfile | None = None, tag: str | None = _IMAGE_TAG) -> DockerContainer:
    container = DockerContainer("img", dockerfile=dockerfile, tag=tag)
    # Skip ``resolve_executable`` in unit tests; the property is tested separately.
    container._docker_path = _DOCKER_BINARY  # noqa: SLF001
    return container


def _mock_client(*images: mock.Mock) -> mock.Mock:
    client = mock.Mock()
    client.images.list.return_value = list(images)
    return client


# --------------------------------------------------------------------------- #
# _discover_podman_socket
# --------------------------------------------------------------------------- #


def test_discover_podman_socket_rootless_uses_xdg_runtime_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker_mod, "os", _FakeOS(1000, {"XDG_RUNTIME_DIR": "/custom/runtime"}))
    monkeypatch.setattr(docker_mod, "Path", _FakePath)
    monkeypatch.setattr(_FakePath, "dir_exists", True)
    monkeypatch.setattr(_FakePath, "socket_exists", True)

    assert _discover_podman_socket() == "unix:///custom/runtime/podman/podman.sock"


def test_discover_podman_socket_rootless_falls_back_to_default_runtime_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(docker_mod, "os", _FakeOS(1000, {}))
    monkeypatch.setattr(docker_mod, "Path", _FakePath)
    monkeypatch.setattr(_FakePath, "dir_exists", True)
    monkeypatch.setattr(_FakePath, "socket_exists", True)

    assert _discover_podman_socket() == "unix:///run/user/1000/podman/podman.sock"


def test_discover_podman_socket_returns_none_without_a_runtime_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker_mod, "os", _FakeOS(1000, {"XDG_RUNTIME_DIR": "/run/user/1000"}))
    monkeypatch.setattr(docker_mod, "Path", _FakePath)
    monkeypatch.setattr(_FakePath, "dir_exists", False)
    monkeypatch.setattr(_FakePath, "socket_exists", True)

    assert _discover_podman_socket() is None


def test_discover_podman_socket_returns_none_when_the_socket_is_not_a_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(docker_mod, "os", _FakeOS(1000, {"XDG_RUNTIME_DIR": "/run/user/1000"}))
    monkeypatch.setattr(docker_mod, "Path", _FakePath)
    monkeypatch.setattr(_FakePath, "dir_exists", True)
    monkeypatch.setattr(_FakePath, "socket_exists", False)

    assert _discover_podman_socket() is None


def test_discover_podman_socket_root_uses_the_system_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker_mod, "os", _FakeOS(0, {}))
    monkeypatch.setattr(docker_mod, "Path", _FakePath)
    monkeypatch.setattr(_FakePath, "socket_exists", True)

    assert _discover_podman_socket() == "unix:///run/podman/podman.sock"


def test_discover_podman_socket_root_returns_none_when_the_system_socket_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(docker_mod, "os", _FakeOS(0, {}))
    monkeypatch.setattr(docker_mod, "Path", _FakePath)
    monkeypatch.setattr(_FakePath, "socket_exists", False)

    assert _discover_podman_socket() is None


# --------------------------------------------------------------------------- #
# Dockerfile
# --------------------------------------------------------------------------- #


def test_dockerfile_path_exists_and_dir(tmp_path: Path) -> None:
    dockerfile = _write_dockerfile(tmp_path, _FROM_LINE)

    assert dockerfile.path == tmp_path / "Dockerfile"
    assert dockerfile.exists() is True
    assert dockerfile.dir() == tmp_path


def test_dockerfile_exists_is_false_for_a_missing_file(tmp_path: Path) -> None:
    assert Dockerfile(tmp_path / "missing").exists() is False


def test_dockerfile_context_manager_returns_itself(tmp_path: Path) -> None:
    dockerfile = _write_dockerfile(tmp_path, _FROM_LINE)

    with dockerfile as entered:
        assert entered is dockerfile


@pytest.mark.parametrize(
    ("content", "count"),
    [("", 0), ("\n", 1), ("FROM base", 1), (_FROM_LINE + _RUN_LINE, 2), ("FROM base\r\nRUN x", 2)],
)
def test_dockerfile_len_counts_lines(tmp_path: Path, content: str, count: int) -> None:
    assert len(_write_dockerfile(tmp_path, content)) == count


def test_dockerfile_len_is_cached_until_the_path_changes(tmp_path: Path) -> None:
    dockerfile = _write_dockerfile(tmp_path, _FROM_LINE)
    assert len(dockerfile) == 1

    replacement = tmp_path / "Dockerfile.replacement"
    replacement.write_text(_FROM_LINE + _RUN_LINE + "FROM other\n")
    dockerfile.path = replacement

    assert len(dockerfile) == _THREE_LINES


@pytest.mark.parametrize("ending", ["", "\n", "\r\n"])
def test_dockerfile_get_line_ignores_only_line_endings(tmp_path: Path, ending: str) -> None:
    dockerfile = _write_dockerfile(tmp_path, "FROM base\r\nRUN x \nFROM base")

    assert dockerfile.get_line("FROM base" + ending) == 0
    assert dockerfile.get_line("RUN x " + ending, starting_line=1) == 1
    assert dockerfile.get_line("RUN x" + ending) is None
    assert dockerfile.get_line("FROM base" + ending, starting_line=1) == _TWO_STEPS


def test_dockerfile_get_line_returns_none_for_an_unknown_command(tmp_path: Path) -> None:
    dockerfile = _write_dockerfile(tmp_path, _FROM_LINE + _RUN_LINE)

    assert dockerfile.get_line("RUN unknown\n") is None


@pytest.mark.parametrize("start", [-1, 1, 99])
def test_dockerfile_get_line_returns_none_for_an_out_of_range_starting_line(tmp_path: Path, start: int) -> None:
    dockerfile = _write_dockerfile(tmp_path, _FROM_LINE)

    assert dockerfile.get_line(_FROM_LINE, starting_line=start) is None


# --------------------------------------------------------------------------- #
# InMemoryFile / InMemoryDockerfile
# --------------------------------------------------------------------------- #


def test_in_memory_file_stores_its_fields() -> None:
    in_memory = InMemoryFile("script.sh", b"#!/bin/sh\n")

    assert in_memory.filename == "script.sh"
    assert in_memory.content == b"#!/bin/sh\n"


def test_in_memory_dockerfile_path_before_entering_is_a_dummy_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    dockerfile = InMemoryDockerfile(_FROM_LINE)

    assert dockerfile.path == tmp_path / "dummy"


def test_in_memory_dockerfile_writes_content_and_local_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    dockerfile = InMemoryDockerfile(_FROM_LINE, [InMemoryFile("script.sh", b"#!/bin/sh\n")])

    with dockerfile:
        path = dockerfile.path
        tmpdir = path.parent
        assert path.read_text() == _FROM_LINE
        assert (tmpdir / "script.sh").read_bytes() == b"#!/bin/sh\n"

    assert not path.exists()
    assert not tmpdir.exists()
    with pytest.raises(ValueError, match="only has a valid path when inside of its context manager"):
        _ = dockerfile.path


def test_in_memory_dockerfile_nested_entries_keep_the_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    dockerfile = InMemoryDockerfile(_FROM_LINE)

    with dockerfile:
        path = dockerfile.path
        with dockerfile:
            assert dockerfile.path == path
            assert path.exists()
        assert path.exists()

    assert not path.exists()


def test_in_memory_dockerfile_reindexes_on_reentry() -> None:
    dockerfile = InMemoryDockerfile(_FROM_LINE)
    with dockerfile:
        assert len(dockerfile) == 1

    dockerfile.content += _RUN_LINE
    with dockerfile:
        assert len(dockerfile) == _TWO_STEPS
        assert dockerfile.get_line("RUN x", starting_line=1) == 1


# --------------------------------------------------------------------------- #
# DockerContainer: construction and cached attributes
# --------------------------------------------------------------------------- #


def test_build_message_raises_on_a_docker_error_line() -> None:
    line = json.dumps({"error": "pull access denied"}).encode()

    with pytest.raises(DockerException, match=r"Docker build failed for img:1\.0: pull access denied"):
        _build_message(line, "img:1.0")


def test_build_message_rejects_a_non_string_stream() -> None:
    line = json.dumps({"stream": 1}).encode()

    with pytest.raises(DockerException, match="invalid build output"):
        _build_message(line, "img:1.0")


def test_container_defaults_to_the_package_version() -> None:
    container = DockerContainer("img")

    assert container.image_name == "img"
    assert container.tag == it_depends_version
    assert container.dockerfile is None
    assert container.name == f"img:{it_depends_version}"


def test_container_uses_an_explicit_tag() -> None:
    container = DockerContainer("img", tag=_IMAGE_TAG)

    assert container.name == f"img:{_IMAGE_TAG}"


def test_container_docker_path_is_resolved_once(monkeypatch: pytest.MonkeyPatch) -> None:
    resolve = mock.Mock(return_value=_DOCKER_BINARY)
    monkeypatch.setattr(docker_mod, "resolve_executable", resolve)
    container = DockerContainer("img")

    assert container.docker_path == _DOCKER_BINARY
    assert container.docker_path == _DOCKER_BINARY
    resolve.assert_called_once_with("docker")


def test_container_client_is_created_once(monkeypatch: pytest.MonkeyPatch) -> None:
    client = mock.Mock()
    from_env = mock.Mock(return_value=client)
    monkeypatch.setattr(docker_mod.docker, "from_env", from_env)
    container = DockerContainer("img")

    assert container.client is client
    assert container.client is client
    from_env.assert_called_once_with()


def test_pull_returns_the_pulled_image(monkeypatch: pytest.MonkeyPatch) -> None:
    image = mock.Mock(tags=[f"img:{_IMAGE_TAG}"])
    run_command = mock.Mock()
    monkeypatch.setattr(docker_mod, "run_command", run_command)
    container = _container()
    container._client = _mock_client(image)  # noqa: SLF001

    assert container.pull() is image
    run_command.assert_called_once_with([_DOCKER_BINARY, "pull", f"img:{_IMAGE_TAG}"])


def test_pull_latest_uses_the_latest_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    image = mock.Mock(tags=["img:latest"])
    run_command = mock.Mock()
    monkeypatch.setattr(docker_mod, "run_command", run_command)
    container = _container()
    container._client = _mock_client(image)  # noqa: SLF001

    assert container.pull(latest=True) is image
    run_command.assert_called_once_with([_DOCKER_BINARY, "pull", "img:latest"])


def test_pull_raises_when_the_image_is_missing_after_pulling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(docker_mod, "run_command", mock.Mock())
    container = _container()
    container._client = _mock_client(mock.Mock(tags=["other:2.0"]))  # noqa: SLF001

    with pytest.raises(ImageNotFound):
        container.pull()


def test_pull_warns_and_raises_when_the_docker_command_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        docker_mod,
        "run_command",
        mock.Mock(side_effect=subprocess.CalledProcessError(1, "docker")),
    )
    diagnostic = mock.Mock()
    monkeypatch.setattr(docker_mod, "diagnostic", diagnostic)
    container = _container()
    container._client = _mock_client()  # noqa: SLF001

    with pytest.raises(ImageNotFound):
        container.pull()

    diagnostic.assert_called_once()
    assert diagnostic.call_args.args[0] is docker_mod.Severity.WARNING
    assert "Failed to pull Docker image" in diagnostic.call_args.args[2]


# --------------------------------------------------------------------------- #
# DockerContainer.run
# --------------------------------------------------------------------------- #


def test_run_interactive_builds_the_expected_command(monkeypatch: pytest.MonkeyPatch) -> None:
    container = _container()
    rebuild = mock.Mock()
    monkeypatch.setattr(container, "rebuild", rebuild)
    call = mock.Mock(return_value=7)
    monkeypatch.setattr(docker_mod.subprocess, "call", call)

    result = container.run("echo", "hi")

    expected = [_DOCKER_BINARY, "run", "-it", "--rm", f"img:{_IMAGE_TAG}", "echo", "hi"]
    rebuild.assert_called_once_with()
    call.assert_called_once_with(expected, cwd=str(Path.cwd()), stdout=sys.stderr)
    assert isinstance(result, subprocess.CompletedProcess)
    assert result.returncode == call.return_value


def test_run_non_interactive_passes_mounts_env_privileged_and_stdio(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    container = _container()
    monkeypatch.setattr(container, "rebuild", mock.Mock())
    completed: subprocess.CompletedProcess[bytes] = subprocess.CompletedProcess([_DOCKER_BINARY, "run"], 0)
    run = mock.Mock(return_value=completed)
    monkeypatch.setattr(docker_mod, "run_command", run)
    monkeypatch.chdir(tmp_path)
    mount_source = tmp_path / "source"

    result = container.run(
        "ls",
        interactive=False,
        mounts=[(mount_source, "/mnt"), (Path("rel"), Path("/abs"))],
        env={"A": 'va"lue', "B": "two words"},
        privileged=True,
        stdin=1,
        stdout=2,
        stderr=3,
        cwd="/work",
    )

    expected = [
        _DOCKER_BINARY,
        "run",
        "--rm",
        "-v",
        f"{mount_source}:/mnt:cached",
        "-v",
        f"{tmp_path / 'rel'}:/abs:cached",
        "-e",
        'A=va"lue',
        "-e",
        "B=two words",
        "--privileged=true",
        f"img:{_IMAGE_TAG}",
        "ls",
    ]
    assert result is completed
    run.assert_called_once_with(expected, check=False, stdin=1, stdout=2, stderr=3, cwd="/work")


def test_run_rejects_stdio_options_with_interactive(monkeypatch: pytest.MonkeyPatch) -> None:
    container = _container()
    monkeypatch.setattr(container, "rebuild", mock.Mock())

    with pytest.raises(ValueError, match="all of `stdin`, `stdout`, and `stderr` must be `None`"):
        container.run("x", stdout=1)


def test_run_requires_the_image_without_build_if_necessary(monkeypatch: pytest.MonkeyPatch) -> None:
    container = _container()
    monkeypatch.setattr(container, "exists", mock.Mock(return_value=None))

    with pytest.raises(ValueError, match="Re-run with `build_if_necessary=True`"):
        container.run("x", rebuild=False, build_if_necessary=False)


def test_run_pulls_when_no_dockerfile_left_the_image_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    container = _container()
    monkeypatch.setattr(container, "exists", mock.Mock(return_value=None))
    pull = mock.Mock()
    monkeypatch.setattr(container, "pull", pull)

    with pytest.raises(ValueError, match="does not exist!"):
        container.run("x", rebuild=False)

    pull.assert_called_once_with()


def test_run_rebuilds_the_dockerfile_then_raises_when_still_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    dockerfile = mock.Mock(spec=Dockerfile)
    dockerfile.exists.return_value = True
    container = _container(dockerfile=dockerfile)
    exists = mock.Mock(return_value=None)
    monkeypatch.setattr(container, "exists", exists)
    rebuild = mock.Mock()
    monkeypatch.setattr(container, "rebuild", rebuild)

    with pytest.raises(ValueError, match="does not exist"):
        container.run("x", rebuild=False)

    rebuild.assert_called_once_with()
    assert exists.call_count == _TWO_STEPS


def test_run_skips_the_build_when_the_image_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    container = _container()
    monkeypatch.setattr(container, "exists", mock.Mock(return_value=mock.Mock()))
    rebuild = mock.Mock()
    pull = mock.Mock()
    monkeypatch.setattr(container, "rebuild", rebuild)
    monkeypatch.setattr(container, "pull", pull)
    completed: subprocess.CompletedProcess[bytes] = subprocess.CompletedProcess([_DOCKER_BINARY, "run"], 0)
    run = mock.Mock(return_value=completed)
    monkeypatch.setattr(docker_mod, "run_command", run)

    assert container.run("true", rebuild=False, interactive=False) is completed

    rebuild.assert_not_called()
    pull.assert_not_called()
    assert run.call_args.kwargs["cwd"] == str(Path.cwd())


# --------------------------------------------------------------------------- #
# DockerContainer.rebuild
# --------------------------------------------------------------------------- #


def test_rebuild_pulls_when_no_dockerfile_is_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    container = _container()
    pull = mock.Mock()
    monkeypatch.setattr(container, "pull", pull)

    container.rebuild()

    pull.assert_called_once_with()


def test_rebuild_raises_when_the_dockerfile_does_not_exist() -> None:
    dockerfile = mock.Mock(spec=Dockerfile)
    dockerfile.exists.return_value = False
    container = _container(dockerfile=dockerfile)

    with pytest.raises(ValueError, match=r"Could not find the Dockerfile\."):
        container.rebuild()


def test_rebuild_parses_step_totals_from_the_stream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dockerfile = _write_dockerfile(tmp_path, _FROM_LINE + _RUN_LINE)
    container = _container(dockerfile=dockerfile)
    api = mock.Mock()
    api.build.return_value = iter(
        [
            json.dumps({"stream": "Step 1/2 : FROM base\n"}).encode(),
            b"not json",
            json.dumps({"not_stream": 1}).encode(),
            (json.dumps({"stream": "Step 2/2 : RUN x\n"}) + "\n" + json.dumps({"stream": ""})).encode(),
        ]
    )
    monkeypatch.setattr(docker_mod, "_discover_podman_socket", lambda: "unix:///sock")
    monkeypatch.setattr(docker_mod.docker, "APIClient", mock.Mock(return_value=api))
    events: list[Event] = []
    with reporting_session(events.append):
        container.rebuild()

    api.build.assert_called_once_with(
        path=str(tmp_path),
        rm=True,
        tag=f"img:{_IMAGE_TAG}",
        nocache=False,
        forcerm=True,
    )
    assert _build_steps(events) == [("Step 1/2 : FROM base", 1, 2), ("Step 2/2 : RUN x", 2, 2)]


def _rebuild_with_output(
    dockerfile: Dockerfile,
    streams: list[str],
    *,
    nocache: bool = False,
) -> list[tuple[str, int, int | None]]:
    container = _container(dockerfile=dockerfile)
    events: list[Event] = []
    with (
        mock.patch.object(docker_mod, "_discover_podman_socket", return_value=None),
        mock.patch.object(docker_mod.docker, "from_env") as client,
        reporting_session(events.append),
    ):
        build = client.return_value.api.build
        build.return_value = [json.dumps({"stream": stream + "\n"}).encode() for stream in streams]
        container.rebuild(nocache=nocache)
    assert build.call_args.kwargs["nocache"] is nocache
    return _build_steps(events)


def test_rebuild_preserves_output_with_invalid_step_numbers(tmp_path: Path) -> None:
    dockerfile = _write_dockerfile(tmp_path, _FROM_LINE + "RUN echo 'Step 42 : processing'\n")
    streams = [
        "Step 1 : FROM base",
        "Step 42/9 : processing",
        "Step 2/2 : RUN echo 'Step 42 : processing'",
        "Step 42 : processing",
        "Step 1 : restarting",
    ]

    assert _rebuild_with_output(dockerfile, streams) == [
        (streams[0], 1, 2),
        (streams[1], 1, 2),
        (streams[2], 2, 2),
        (streams[3], 2, 2),
        (streams[4], 2, 2),
    ]


@pytest.mark.parametrize("ending", ["\n", "", "\r\n"])
def test_rebuild_advances_each_step_without_an_explicit_total(tmp_path: Path, ending: str) -> None:
    """A repeated command must advance to the next line regardless of the file ending (#329)."""
    dockerfile = _write_dockerfile(tmp_path, _FROM_LINE + _RUN_LINE + "RUN x" + ending)
    streams = ["Step 1 : FROM base", "Step 2 : RUN x", "Step 3 : RUN x"]

    assert _rebuild_with_output(dockerfile, streams, nocache=True) == [
        (streams[0], 1, 3),
        (streams[1], 2, 3),
        (streams[2], 3, 3),
    ]


@pytest.mark.parametrize(
    ("prefix", "steps", "first_progress"),
    [
        ("", ("1", "2/3", "3/3"), (1, 3)),
        ("# comment\n", ("1/3", "2", "3"), (1, 3)),
        ("# comment\n\n\n", ("1", "2/3", "3"), (4, 6)),
    ],
    ids=["estimated-to-explicit", "explicit-to-omitted", "estimate-exceeds-total"],
)
def test_rebuild_keeps_the_first_explicit_total(
    tmp_path: Path,
    prefix: str,
    steps: tuple[str, str, str],
    first_progress: tuple[int, int],
) -> None:
    commands = ["FROM base", "RUN x", "RUN y"]
    dockerfile = _write_dockerfile(tmp_path, prefix + "\n".join(commands) + "\n")
    streams = [f"Step {step} : {command}" for step, command in zip(steps, commands, strict=True)]

    assert _rebuild_with_output(dockerfile, streams) == [
        (streams[0], *first_progress),
        (streams[1], 2, 3),
        (streams[2], 3, 3),
    ]
