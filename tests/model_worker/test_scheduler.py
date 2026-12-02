import queue
import threading
from types import SimpleNamespace

import pytest

from yuki.model_worker import scheduler as scheduler_module
from yuki.model_worker.scheduler import ModelInferenceScheduler, SchedulerBusyError


def test_scheduler_uses_bounded_queues():
    release = threading.Event()
    started = threading.Event()
    scheduler = ModelInferenceScheduler(concurrency=1, interactive_queue_size=1)

    def block():
        started.set()
        release.wait(1.0)

    first = scheduler.submit(block)
    assert started.wait(1.0)
    second = scheduler.submit(lambda: 2)
    try:
        with pytest.raises(SchedulerBusyError, match="interactive_queue_full"):
            scheduler.submit(lambda: 3)
    finally:
        release.set()
        first.result(timeout=1.0)
        assert second.result(timeout=1.0) == 2
        scheduler.close()


def test_interactive_work_runs_before_queued_background_work():
    release = threading.Event()
    started = threading.Event()
    order = []
    scheduler = ModelInferenceScheduler(concurrency=1)

    def blocker():
        started.set()
        release.wait(1.0)

    active = scheduler.submit(blocker)
    assert started.wait(1.0)
    background = scheduler.submit(lambda: order.append("background"), lane="background")
    interactive = scheduler.submit(lambda: order.append("interactive"), lane="interactive")
    release.set()
    active.result(timeout=1.0)
    interactive.result(timeout=1.0)
    background.result(timeout=1.0)
    scheduler.close()

    assert order == ["interactive", "background"]


def test_interactive_submission_wakes_idle_scheduler(monkeypatch):
    waiting_for_background = threading.Event()
    release = threading.Event()
    get = queue.PriorityQueue.get

    def hold_blocking_get(target, block=True, timeout=None):
        if block and timeout is not None:
            waiting_for_background.set()
            release.wait(2.0)
        return get(target, block, timeout)

    monkeypatch.setattr(queue.PriorityQueue, "get", hold_blocking_get)
    scheduler = ModelInferenceScheduler()
    try:
        waiting_for_background.wait(0.05)
        assert scheduler.submit(lambda: "interactive").result(timeout=0.5) == "interactive"
        assert scheduler.submit(lambda: "background", lane="background").result(
            timeout=0.5
        ) == "background"
    finally:
        release.set()
        scheduler.close()


def test_scheduler_skips_background_work_that_expires_in_queue(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    expired_work_ran = threading.Event()
    now = 0.0
    monkeypatch.setattr(scheduler_module, "time", SimpleNamespace(monotonic=lambda: now))
    scheduler = ModelInferenceScheduler()

    def block():
        started.set()
        release.wait(2.0)

    try:
        active = scheduler.submit(block)
        assert started.wait(1.0)
        expired = scheduler.submit(expired_work_ran.set, lane="background", deadline=1.0)
        now = 1.0
        release.set()
        active.result(timeout=1.0)
        with pytest.raises(TimeoutError, match="inference_deadline_exceeded"):
            expired.result(timeout=1.0)
        assert not expired_work_ran.is_set()
    finally:
        release.set()
        scheduler.close()


def test_cancelled_background_work_does_not_take_up_queue_capacity():
    started = threading.Event()
    release = threading.Event()
    scheduler = ModelInferenceScheduler(background_queue_size=1)

    def block():
        started.set()
        release.wait(2.0)

    try:
        scheduler.submit(block)
        assert started.wait(1.0)
        pending = scheduler.submit(lambda: None, lane="background")
        with pytest.raises(SchedulerBusyError, match="background_queue_full"):
            scheduler.submit(lambda: None, lane="background")
        assert pending.cancel()
        replacement = scheduler.submit(lambda: "latest", lane="background")
        release.set()
        assert replacement.result(timeout=1.0) == "latest"
    finally:
        release.set()
        scheduler.close()
