"""CLI-owned interrupt handling and terminal restoration."""

from __future__ import annotations

import os
import signal
from contextlib import contextmanager
from threading import Event as ThreadEvent
from threading import Thread, current_thread, main_thread
from typing import TYPE_CHECKING

from it_depends._dashboard import RichReporter

if TYPE_CHECKING:
    from collections.abc import Generator
    from types import FrameType

    from it_depends._commands import CommandSession
    from it_depends._output import PlainReporter


@contextmanager
def cli_interrupts(reporter: PlainReporter, commands: CommandSession) -> Generator[None, None, None]:
    """Restore presentation on interruption; a repeated interrupt forces CLI termination."""
    if current_thread() is not main_thread():
        yield
        return
    interrupted = False
    previous = signal.getsignal(signal.SIGINT)
    requested = ThreadEvent()

    def cancel_after_request() -> None:
        requested.wait()
        commands.cancel()

    worker = Thread(target=cancel_after_request, name="it-depends-cancel", daemon=True)

    def interrupt(_signum: int, _frame: FrameType | None) -> None:
        nonlocal interrupted
        if interrupted:
            try:
                commands.cancel(force=True, wait=False)
                notice = b"\nForced exit after interruption.\n"
                if isinstance(reporter, RichReporter) and reporter.live is not None:
                    notice = b"\x1b[?25h" + notice
                os.write(2, notice)
            finally:
                os._exit(130)
        interrupted = True
        requested.set()
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGINT, interrupt)
        worker.start()
        yield
    finally:
        try:
            signal.signal(signal.SIGINT, previous)
        finally:
            requested.set()
            if worker.is_alive():
                worker.join()
