"""Schedule optional local model work after the chat gateway starts."""

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from yuki.logger import get_logger
from yuki.shutdown import ShutdownManager

logger = get_logger("yuki.startup")


@contextmanager
def timed_stage(name: str) -> Iterator[None]:
    start = time.perf_counter()
    try:
        yield
    finally:
        elapsed_ms = round((time.perf_counter() - start) * 1000)
        logger.info("startup_stage", stage=name, elapsed_ms=elapsed_ms)


class Startup:
    def __init__(self, shutdown: ShutdownManager) -> None:
        self._shutdown = shutdown
        self._jobs: dict[str, Callable[[], object]] = {}
        self._states: dict[str, str] = {}
        self._lock = threading.Lock()

    def defer(self, name: str, job: Callable[[], object]) -> None:
        self._jobs[name] = job
        self._states[name] = "queued"

    def snapshot(self) -> dict[str, str]:
        with self._lock:
            return self._states.copy()

    def start(self) -> None:
        if self._jobs:
            threading.Thread(target=self._run, daemon=True, name="yuki-startup").start()

    def _run(self) -> None:
        # Prioritize speech, then serialize screen warmups to limit peak memory.
        for name in sorted(self._jobs, key=lambda key: key != "vad"):
            if self._shutdown.shutdown_requested:
                return
            with self._lock:
                self._states[name] = "loading"
            try:
                with timed_stage(name):
                    result = self._jobs[name]()
                state = "failed" if result is False else "ready"
            except Exception:
                logger.warning("startup_failed", stage=name, exc_info=True)
                state = "failed"
            with self._lock:
                self._states[name] = state
