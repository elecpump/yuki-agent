from __future__ import annotations

import heapq
import itertools
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any


class SchedulerBusyError(RuntimeError):
    pass


class InferenceDeadlineExceededError(TimeoutError):
    def __init__(self) -> None:
        super().__init__("inference_deadline_exceeded")


@dataclass(order=True)
class _Task:
    sort_key: tuple[int, int]
    fn: Callable[[], Any] = field(compare=False)
    future: Future = field(compare=False)
    enqueued_at: float = field(compare=False)
    deadline: float | None = field(compare=False)


class ModelInferenceScheduler:
    def __init__(
        self,
        *,
        concurrency: int = 1,
        interactive_queue_size: int = 32,
        background_queue_size: int = 16,
    ) -> None:
        self._interactive: list[_Task] = []
        self._background: list[_Task] = []
        self._interactive_capacity = max(1, interactive_queue_size)
        self._background_capacity = max(1, background_queue_size)
        self._sequence = itertools.count()
        self._condition = threading.Condition()
        self._stopped = False
        self._queue_wait_ms: list[float] = []
        self._threads = [
            threading.Thread(
                target=self._run,
                daemon=True,
                name=f"yuki-model-scheduler:{index}",
            )
            for index in range(max(1, concurrency))
        ]
        for thread in self._threads:
            thread.start()

    def submit(
        self,
        fn: Callable[[], Any],
        *,
        lane: str = "interactive",
        priority: int = 50,
        deadline: float | None = None,
    ) -> Future:
        if lane == "interactive":
            target, capacity = self._interactive, self._interactive_capacity
        elif lane == "background":
            target, capacity = self._background, self._background_capacity
        else:
            raise ValueError(f"unknown scheduler lane: {lane}")
        future: Future = Future()
        with self._condition:
            if self._stopped:
                raise SchedulerBusyError("scheduler_stopped")
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                raise InferenceDeadlineExceededError()
            if len(target) >= capacity:
                target[:] = [task for task in target if not task.future.cancelled()]
                heapq.heapify(target)
                if len(target) >= capacity:
                    raise SchedulerBusyError(f"{lane}_queue_full")
            heapq.heappush(
                target,
                _Task((-priority, next(self._sequence)), fn, future, now, deadline),
            )
            self._condition.notify()
        return future

    def snapshot(self) -> dict:
        with self._condition:
            now = time.monotonic()
            waits = list(self._queue_wait_ms)
            return {
                "interactive_depth": len(self._interactive),
                "background_depth": len(self._background),
                "interactive_oldest_wait_ms": self._oldest_wait_ms(self._interactive, now),
                "background_oldest_wait_ms": self._oldest_wait_ms(self._background, now),
                "queue_wait_p95_ms": _percentile(waits, 95),
                "healthy": not self._stopped and all(t.is_alive() for t in self._threads),
            }

    @staticmethod
    def _oldest_wait_ms(queued: list[_Task], now: float) -> float:
        if not queued:
            return 0.0
        return round(max(0.0, (now - min(task.enqueued_at for task in queued)) * 1000.0), 3)

    def close(self) -> None:
        with self._condition:
            self._stopped = True
            pending = self._interactive + self._background
            self._interactive.clear()
            self._background.clear()
            self._condition.notify_all()
        for task in pending:
            task.future.cancel()
        for thread in self._threads:
            thread.join(timeout=2.0)

    def _run(self) -> None:
        while True:
            with self._condition:
                while not (self._stopped or self._interactive or self._background):
                    self._condition.wait()
                if self._stopped:
                    return
                task = heapq.heappop(self._interactive or self._background)
            if not task.future.set_running_or_notify_cancel():
                continue
            now = time.monotonic()
            if task.deadline is not None and now >= task.deadline:
                task.future.set_exception(InferenceDeadlineExceededError())
                continue
            wait_ms = (now - task.enqueued_at) * 1000.0
            with self._condition:
                self._queue_wait_ms.append(wait_ms)
                if len(self._queue_wait_ms) > 256:
                    del self._queue_wait_ms[:-256]
            try:
                result = task.fn()
            except BaseException as exc:
                task.future.set_exception(exc)
            else:
                task.future.set_result(result)


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = round((len(ordered) - 1) * percentile / 100.0)
    return round(float(ordered[index]), 3)
