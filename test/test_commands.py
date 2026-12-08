"""Local subprocess behavior at the command reporting boundary."""

import io
import os
import signal
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from threading import Event as ThreadEvent
from threading import Timer, current_thread, main_thread
from time import monotonic
from types import FrameType
from unittest.mock import Mock, patch

import pytest
from docker.errors import DockerException

from it_depends._commands import CommandSession, run_command
from it_depends._output import PlainReporter
from it_depends.docker import DockerContainer, InMemoryDockerfile
from it_depends.models import Dependency, Package
from it_depends.reporting import (
    CommandFinished,
    CommandOutput,
    CommandStarted,
    Event,
    Severity,
    in_context,
    reporting_session,
)
from it_depends.resolution import resolve


def test_machine_stdout_is_preserved_and_stderr_is_streamed() -> None:
    events: list[Event] = []
    script = "import os; os.write(1, b'\\x00\\xff{\\\"value\\\":1}'); os.write(2,b'progress\\rnext\\n')"
    with reporting_session(events.append):
        result = run_command([sys.executable, "-c", script], capture_stdout=True)
    assert result.stdout == b'\x00\xff{"value":1}'
    assert [event.text for event in events if isinstance(event, CommandOutput)] == ["progress", "next"]


@pytest.mark.skipif(os.name != "posix", reason="Requires POSIX signals")
def test_interrupt_after_child_launch_reaps_the_process() -> None:
    children: list[subprocess.Popen[bytes]] = []

    def signal_after_launch(child: subprocess.Popen[bytes]) -> subprocess.Popen[bytes]:
        children.append(child)
        os.kill(os.getpid(), signal.SIGINT)
        return child

    try:
        with patch.object(subprocess.Popen, "__enter__", signal_after_launch), pytest.raises(KeyboardInterrupt):
            run_command([sys.executable, "-c", "import time; time.sleep(10)"])
        (child,) = children
        assert child.poll() is not None
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()


@pytest.mark.parametrize("status", [0, 1])
def test_command_credentials_remain_private_in_reports(tmp_path: Path, status: int) -> None:
    child = tmp_path / "child.py"
    child.write_text(
        "import sys\nprint(sys.argv[1:])\nprint(sys.argv[1:], file=sys.stderr)\nsys.exit(int(sys.argv[-1]))"
    )
    args = ["https://user:sample-password@host/repo", "-e", "TOKEN=sample-value", str(status)]
    events: list[Event] = []
    with reporting_session(events.append):
        result = run_command([sys.executable, str(child), *args], capture_stdout=True, check=False)
    assert all(arg in result.stdout.decode() for arg in args)
    started = [event for event in events if isinstance(event, CommandStarted)]
    assert len(started) == 1
    assert "sample-password" not in repr(events)
    assert "sample-value" not in repr(events)
    if status:
        with pytest.raises(subprocess.CalledProcessError) as raised:
            result.check_returncode()
        assert "sample-password" not in str(raised.value)
        assert "sample-value" not in str(raised.value)


def test_both_streams_are_drained_without_deadlock() -> None:
    script = "import os; os.write(1,b'x'*200000); os.write(2,b'y'*200000)"
    result = run_command([sys.executable, "-c", script], capture_output=True)
    assert result.stdout == b"x" * 200000
    assert result.stderr == b"y" * 200000


def test_output_is_available_before_command_exits() -> None:
    ready = ThreadEvent()

    def observe(event: Event) -> None:
        if isinstance(event, CommandOutput):
            ready.set()

    session = CommandSession()
    script = "import time; print('ready', flush=True); time.sleep(60)"
    with reporting_session(observe), session.running(), ThreadPoolExecutor() as pool:
        future = pool.submit(in_context(run_command, [sys.executable, "-c", script]))
        assert ready.wait(timeout=5)
        assert not future.done()
        session.cancel()
        with pytest.raises(subprocess.CalledProcessError):
            future.result(timeout=5)


def test_interrupt_during_reader_startup_terminates_child(tmp_path: Path) -> None:
    completed = tmp_path / "completed"
    script = "from pathlib import Path; import sys,time; time.sleep(2); Path(sys.argv[1]).touch()"
    submit = ThreadPoolExecutor.submit

    def interrupt_after_submit(executor: ThreadPoolExecutor, reader: Callable[[], bytes]) -> Future[bytes]:
        future = submit(executor, reader)
        if current_thread() is not main_thread():
            raise KeyboardInterrupt
        return future

    with patch.object(ThreadPoolExecutor, "submit", interrupt_after_submit), pytest.raises(KeyboardInterrupt):
        run_command([sys.executable, "-c", script, str(completed)])
    assert not completed.exists()


def test_failure_retains_useful_tail_and_exit_status() -> None:
    events: list[Event] = []
    script = "import sys; print('failure detail', file=sys.stderr); sys.exit(7)"
    with reporting_session(events.append), pytest.raises(subprocess.CalledProcessError) as raised:
        run_command([sys.executable, "-c", script])
    expected_status = 7
    assert raised.value.returncode == expected_status
    finished = [event for event in events if isinstance(event, CommandFinished)]
    assert finished[-1].tail == ("failure detail",)


def test_explicit_descriptors_are_not_intercepted(tmp_path: Path) -> None:
    output = tmp_path / "output"
    events: list[Event] = []
    with output.open("wb") as stream, reporting_session(events.append):
        run_command([sys.executable, "-c", "print('machine data')"], stdout=stream)
    assert output.read_bytes() == b"machine data\n"
    assert not [event for event in events if isinstance(event, CommandOutput)]


def test_cancellation_prevents_new_commands() -> None:
    with CommandSession().running() as session:
        session.cancel()
        with pytest.raises(KeyboardInterrupt):
            run_command([sys.executable, "-c", "raise RuntimeError('must not execute')"])


def test_incomplete_utf8_and_long_lines_are_bounded() -> None:
    events: list[Event] = []
    script = "import os; os.write(2,b'x'*20000+b'\\xff')"
    with reporting_session(events.append):
        run_command([sys.executable, "-c", script])
    lines = [event.text for event in events if isinstance(event, CommandOutput)]
    line_limit = 8192
    assert all(len(line) <= line_limit for line in lines)
    assert lines[-1].endswith("\ufffd")


def test_process_start_failure_is_reported(tmp_path: Path) -> None:
    events: list[Event] = []
    with reporting_session(events.append), pytest.raises(FileNotFoundError):
        run_command([str(tmp_path / "missing")])
    assert isinstance(events[-1], CommandFinished)
    assert events[-1].returncode != 0


@pytest.mark.skipif(os.name != "posix", reason="Requires process groups")
def test_cancellation_stops_descendants_that_ignore_termination() -> None:
    ready = ThreadEvent()

    def observe(event: Event) -> None:
        if isinstance(event, CommandOutput) and event.text == "ready":
            ready.set()

    script = (
        "import os, signal, time\n"
        "if os.fork() == 0:\n"
        " signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        " print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    session = CommandSession()
    with reporting_session(observe), ThreadPoolExecutor() as pool, session.running():
        future = pool.submit(in_context(run_command, [sys.executable, "-c", script]))
        assert ready.wait(timeout=5)
        session.cancel()
        with pytest.raises(subprocess.CalledProcessError):
            future.result(timeout=5)


@pytest.mark.skipif(os.name != "posix", reason="Requires process groups and SIGUSR1")
@pytest.mark.parametrize("stream", [1, 2], ids=["stdout", "stderr"])
def test_interruption_stops_descendant_pipes_after_parent_exit(stream: int) -> None:
    ready = ThreadEvent()
    interrupted_at = 0.0
    timer = Timer(0.2, os.kill, args=(os.getpid(), signal.SIGUSR1))

    def interrupt(_signum: int, _frame: FrameType | None) -> None:
        nonlocal interrupted_at
        interrupted_at = monotonic()
        raise KeyboardInterrupt

    def observe(event: Event) -> None:
        if isinstance(event, CommandOutput) and event.text == "parent exited":
            timer.start()
            ready.set()

    script = (
        "import os, signal, time\n"
        "parent = os.getpid()\n"
        "if os.fork(): os._exit(0)\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "while os.getppid() == parent: time.sleep(0.01)\n"
        f"os.write({stream}, b'parent exited\\n')\n"
        "time.sleep(3)\n"
    )
    previous_handler = signal.signal(signal.SIGUSR1, interrupt)
    try:
        with reporting_session(observe), pytest.raises(KeyboardInterrupt):
            run_command([sys.executable, "-c", script])
        assert ready.is_set()
        maximum_cleanup_delay = 1.5
        assert monotonic() - interrupted_at < maximum_cleanup_delay
    finally:
        timer.cancel()
        if ready.is_set():
            timer.join()
        signal.signal(signal.SIGUSR1, previous_handler)


@pytest.mark.parametrize("podman_socket", [None, "unix:///unused"], ids=["docker", "podman"])
def test_docker_build_error_cannot_be_reported_as_success(podman_socket: str | None) -> None:
    client = Mock()
    client.build.return_value = [b'{"error":"invalid build step"}\n']
    events: list[Event] = []
    with (
        InMemoryDockerfile("FROM scratch\n") as dockerfile,
        patch("it_depends.docker._discover_podman_socket", return_value=podman_socket),
        patch("it_depends.docker.docker.from_env", return_value=Mock(api=client)),
        patch("it_depends.docker.docker.APIClient", return_value=client),
        reporting_session(events.append),
    ):
        container = DockerContainer("example/image", dockerfile)
        with pytest.raises(DockerException, match="invalid build step"):
            container.rebuild()
    finished = [event for event in events if isinstance(event, CommandFinished)]
    assert finished[-1].returncode != 0


def test_expected_probe_failure_is_not_an_error_diagnostic() -> None:
    stream = io.StringIO()
    with reporting_session(PlainReporter(stream=stream)):
        result = run_command(
            [sys.executable, "-c", "import sys; sys.exit(1)"],
            check=False,
            failure_severity=Severity.DEBUG,
        )
    assert result.returncode != 0
    assert "ERROR" not in stream.getvalue()


@pytest.mark.skipif(os.name != "posix", reason="Requires POSIX signals")
@pytest.mark.parametrize("existing_session", [False, True])
def test_api_interrupt_cancels_resolution_worker(tmp_path: Path, *, existing_session: bool) -> None:
    completed = tmp_path / "completed"
    script = (
        "import os, pathlib, sys, time; print(os.getpid(), flush=True); "
        "time.sleep(4); pathlib.Path(sys.argv[1]).touch()"
    )
    child_pids: list[int] = []

    def observe(event: Event) -> None:
        if isinstance(event, CommandOutput):
            child_pids.append(int(event.text))
            os.kill(os.getpid(), signal.SIGINT)

    def resolve_dependency(_dep: Dependency) -> list[Package]:
        run_command([sys.executable, "-c", script, str(completed)])
        return []

    session = CommandSession()
    dep = Dependency.from_string("pip:example")
    with (
        patch.object(dep.resolver, "resolve", resolve_dependency),
        reporting_session(observe),
        session.running() if existing_session else nullcontext(),
    ):
        with pytest.raises(KeyboardInterrupt):
            resolve(dep, max_workers=2)
        if existing_session:
            assert session.cancelled
    assert len(child_pids) == 1
    assert not completed.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(child_pids[0], 0)
