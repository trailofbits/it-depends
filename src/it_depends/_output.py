"""Line-oriented CLI diagnostics and scoped third-party logging adapters."""

from __future__ import annotations

import logging
import shlex
import sys
import traceback
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from importlib import import_module, util
from threading import RLock
from typing import TYPE_CHECKING

from it_depends.reporting import (
    CommandFinished,
    CommandOutput,
    CommandStarted,
    Diagnostic,
    Event,
    Progress,
    Severity,
    emit,
    has_reporter,
    plain_text,
)

if TYPE_CHECKING:
    from collections.abc import Generator
    from typing import IO, Protocol

    import loguru

    class _BoundLogger(Protocol):
        def bind(self, **values: object) -> _BoundLogger: ...


try:
    from loguru import logger
    from loguru._defaults import LOGURU_AUTOINIT
except ModuleNotFoundError as error:
    if error.name != "loguru":
        raise
    _dependency_logger = None
    LOGURU_AUTOINIT = False
else:
    _dependency_logger = logger

_default_loguru_sink: int | None = 0 if LOGURU_AUTOINIT and sys.stderr is not None else None
_adapters = ExitStack()
_adapter_lock = RLock()
_adapter_users = 0


class PlainReporter:
    """Write conventional diagnostics and task boundaries to stderr."""

    def __init__(self, level: str = "info", *, stream: IO[str] | None = None) -> None:
        level_names = getattr(logging, "getLevelNamesMapping", None)
        if level_names is not None:
            numeric_level = level_names().get(level.upper())
        else:
            # Python 3.10 has no getLevelNamesMapping() for registered level names.
            numeric_level = logging.getLevelName(level.upper())  # ty: ignore[deprecated]
        try:
            self.level = Severity(logging.DEBUG if numeric_level == logging.NOTSET else numeric_level)
        except ValueError as error:
            msg = f"Unknown log level {level!r}; use debug, info, warning, error, or critical"
            raise ValueError(msg) from error
        self.stream = sys.stderr if stream is None else stream
        self.lock = RLock()
        self.tasks: set[int] = set()
        self.commands: dict[int, str] = {}

    def start(self) -> None:
        """Begin CLI presentation; plain diagnostics require no terminal setup."""

    def stop(self) -> None:
        """End CLI presentation; plain diagnostics remain immediately available."""

    def __call__(self, event: Event) -> None:
        """Render a diagnostic or task boundary without terminal controls."""
        with self.lock:
            if isinstance(event, Progress):
                self._progress(event)
            elif isinstance(event, Diagnostic):
                self._diagnostic(event)
            elif isinstance(event, (CommandStarted, CommandOutput, CommandFinished)):
                self._command(event)

    def _command(self, event: CommandStarted | CommandOutput | CommandFinished) -> None:
        if isinstance(event, CommandStarted):
            label = shlex.join(event.argv)
            self.commands[event.command_id] = label
            message = f"Running: {label}"
        elif isinstance(event, CommandOutput):
            label = self.commands.get(event.command_id, "command")
            message = f"{label} [{event.stream}]: {event.text}"
        else:
            label = self.commands.pop(event.command_id, "command")
            message = f"Cancelled: {label}" if event.cancelled else f"{label} exited with status {event.returncode}"
            if event.returncode and not event.cancelled:
                message += "\n" + "\n".join(event.tail)
                self._diagnostic(Diagnostic(event.severity, "it_depends.command", message))
                return
        self._diagnostic(Diagnostic(Severity.INFO, "it_depends.command", message))

    def _progress(self, event: Progress) -> None:
        if not event.finished and event.task_id in self.tasks:
            return
        self.tasks.add(event.task_id)
        state = "Stopped" if event.failed else "Finished" if event.finished else "Starting"
        self._diagnostic(Diagnostic(Severity.INFO, "it_depends", f"{state}: {event.label}"))
        if event.finished:
            self.tasks.discard(event.task_id)

    def _diagnostic(self, event: Diagnostic) -> None:
        if event.severity < self.level:
            return
        timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        prefix = f"{timestamp} {event.severity.name} {plain_text(event.source)}: "
        lines = plain_text(event.message).splitlines() or [""]
        if event.detail and self.level == Severity.DEBUG:
            lines.extend(plain_text(event.detail).splitlines())
        for line in lines:
            self.stream.write(f"{prefix}{line}\n")
        self.stream.flush()


class _LoggingBridge(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        if not has_reporter():
            self._emit_last_resort(record)
            return
        severity = min(Severity, key=lambda value: abs(value - record.levelno))
        detail = "".join(traceback.format_exception(*record.exc_info)) if record.exc_info else ""
        emit(Diagnostic(severity, record.name, record.getMessage(), detail))

    def _emit_last_resort(self, record: logging.LogRecord) -> None:
        """Preserve fallback output when this bridge is the only reachable handler."""
        fallback = logging.lastResort
        if fallback is None or record.levelno < fallback.level:
            return
        current: logging.Logger | None = logging.getLogger(record.name)
        while current is not None:
            if any(handler is not self for handler in current.handlers):
                return
            current = current.parent if current.propagate else None
        fallback.handle(record)


class _LegacyJohnnydepLogger:
    """Deliver JohnnyDep's structlog messages through the active reporter."""

    def __init__(self, original: _BoundLogger, source: str) -> None:
        self.original = original
        self.source = source

    def bind(self, **values: object) -> _LegacyJohnnydepLogger:
        """Keep JohnnyDep's bound context for calls outside a reporting session."""
        return _LegacyJohnnydepLogger(self.original.bind(**values), self.source)

    def __getattr__(self, name: str) -> object:
        method = getattr(self.original, name)
        severity = {
            "debug": Severity.DEBUG,
            "info": Severity.INFO,
            "warning": Severity.WARNING,
            "warn": Severity.WARNING,
            "error": Severity.ERROR,
            "exception": Severity.ERROR,
            "critical": Severity.CRITICAL,
        }.get(name)
        if severity is None:
            return method

        def report(message: object, *args: object, **kwargs: object) -> object:
            if not has_reporter():
                return method(message, *args, **kwargs)
            emit(Diagnostic(severity, self.source, str(message)))
            return None

        return report


def _loguru_message(message: loguru.Message) -> None:
    record = message.record
    severity = min(Severity, key=lambda value: abs(value - record["level"].no))
    error = record["exception"]
    detail = ""
    if error is not None:
        detail = "".join(traceback.format_exception(error.type, error.value, error.traceback))
    emit(Diagnostic(severity, record["name"] or "johnnydep", record["message"], detail))


def _stderr_message(message: loguru.Message) -> None:
    sys.stderr.write(str(message))


def _reports_johnnydep(record: loguru.Record) -> bool:
    return has_reporter() and (record["name"] or "").partition(".")[0] == "johnnydep"


def _unreported_stderr(message: loguru.Message) -> None:
    if not _reports_johnnydep(message.record):
        _stderr_message(message)


@contextmanager
def _loguru_reporting() -> Generator[None, None, None]:
    global _default_loguru_sink  # noqa: PLW0603 - Track only the default sink owned by Loguru.
    dependency_logger = _dependency_logger
    if dependency_logger is None:
        yield
        return
    sink = dependency_logger.add(
        _loguru_message,
        level="DEBUG",
        filter=_reports_johnnydep,
        enqueue=False,
    )
    fallback = None
    if _default_loguru_sink is not None:
        try:
            dependency_logger.remove(_default_loguru_sink)
        except ValueError:
            _default_loguru_sink = None
        else:
            fallback = dependency_logger.add(_unreported_stderr, enqueue=False)
    try:
        yield
    finally:
        dependency_logger.remove(sink)
        if fallback is not None:
            dependency_logger.remove(fallback)
            _default_loguru_sink = dependency_logger.add(_stderr_message)


@contextmanager
def _stdlib_reporting() -> Generator[None, None, None]:
    handler = _LoggingBridge()
    with ExitStack() as cleanup:
        for name in ("docker", "urllib3", "httpx", "unearth"):
            dependency_namespace = logging.getLogger(name)
            dependency_namespace.addHandler(handler)
            cleanup.callback(dependency_namespace.removeHandler, handler)
        yield


@contextmanager
def _legacy_johnnydep_reporting() -> Generator[None, None, None]:
    if util.find_spec("johnnydep.pipper") is None:
        yield
        return
    with ExitStack() as cleanup:
        for name, attribute in (("johnnydep.lib", "logger"), ("johnnydep.pipper", "log")):
            module = import_module(name)
            original = getattr(module, attribute)
            setattr(module, attribute, _LegacyJohnnydepLogger(original, name))
            cleanup.callback(setattr, module, attribute, original)
        yield


@contextmanager
def third_party_reporting() -> Generator[None, None, None]:
    """Route dependency diagnostics using the current analysis context."""
    global _adapter_users  # noqa: PLW0603 - Share adapter installation across CLI sessions.
    with _adapter_lock:
        if _adapter_users == 0:
            with ExitStack() as adapters:
                adapters.enter_context(_stdlib_reporting())
                adapters.enter_context(_loguru_reporting())
                adapters.enter_context(_legacy_johnnydep_reporting())
                _adapters.callback(adapters.pop_all().close)
        _adapter_users += 1
    try:
        yield
    finally:
        with _adapter_lock:
            _adapter_users -= 1
            if _adapter_users == 0:
                _adapters.close()
