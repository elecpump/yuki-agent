import base64
import io
import threading
import time
from abc import ABC, abstractmethod
from typing import Callable

from PIL import Image

from yuki.logger import get_logger
from yuki.perception.scroll import ScrollIdleDetector

logger = get_logger("yuki.perception.capture")


class FrameCapture(ABC):
    """帧捕获抽象：真实实现为 WGC，测试用 fake。"""

    on_frame: Callable[[bytes, dict], None] | None = None

    @abstractmethod
    def start(self) -> None: ...

    @abstractmethod
    def stop(self) -> None: ...


class WgcCapture(FrameCapture):
    """Windows Graphics Capture 适配器（薄壳，真实桌面会话）。"""

    def __init__(self, window_hwnd: int, min_update_interval: int = 300) -> None:
        self.window_hwnd = window_hwnd
        self._min_update_interval = min_update_interval
        self._capture = None
        self._control = None
        self._generation = 0
        self._next_frame = 0.0
        self._running = False
        self._lock = threading.RLock()

    def start(self) -> None:
        with self._lock:
            self._running = True
            if not self.window_hwnd:
                return
            self._start_locked()

    def _start_locked(self) -> None:
        if self._capture is not None:
            return
        import windows_capture

        self._capture = windows_capture.WindowsCapture(
            window_hwnd=self.window_hwnd,
            minimum_update_interval=self._min_update_interval,
        )
        generation = self._generation
        self._next_frame = 0.0
        self._capture.frame_handler = lambda frame, control: self._handle_frame(
            frame, control, generation
        )
        self._capture.closed_handler = self._handle_closed
        try:
            self._control = self._capture.start_free_threaded()
        except Exception:
            self._capture = None
            self._generation += 1
            raise

    def update_window(self, window_hwnd: int) -> None:
        with self._lock:
            window_hwnd = int(window_hwnd or 0)
            if window_hwnd == self.window_hwnd:
                return
            was_running = self._running
            self._close_locked()
            self.window_hwnd = window_hwnd
            if was_running and self.window_hwnd:
                self._start_locked()

    def _handle_closed(self) -> None:
        logger.debug("wgc capture closed")

    def _handle_frame(self, frame, control, generation: int | None = None) -> None:
        # Never block on the lifecycle lock here: stop() may join this callback.
        if generation is not None and generation != self._generation:
            return
        now = time.monotonic()
        if self.on_frame is None or now < self._next_frame:
            return
        self._next_frame = now + self._min_update_interval / 1000
        hwnd = self.window_hwnd
        try:
            png = self._frame_to_png(frame)
            if generation is not None and generation != self._generation:
                return
            self.on_frame(
                png,
                {
                    "width": frame.width,
                    "height": frame.height,
                    "ts": time.time(),
                    "hwnd": hwnd,
                },
            )
        except Exception:
            logger.exception("wgc frame callback failed")

    def _frame_to_png(self, frame) -> bytes:
        # Avoid materializing a strided 3-channel NumPy view for each BGRA frame.
        image = Image.fromarray(frame.frame_buffer).convert("RGB")
        buf = io.BytesIO()
        image.save(buf, format="PNG", compress_level=1)
        return buf.getvalue()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._close_locked()

    def _close_locked(self) -> None:
        if self._capture is None:
            return
        self._generation += 1
        capture, self._capture = self._capture, None
        control, self._control = self._control, None
        try:
            if control is not None:
                control.stop()
            elif hasattr(capture, "close"):
                capture.close()
        except Exception:
            logger.warning("wgc capture stop failed", exc_info=True)


class SnapshotCapture(FrameCapture):
    """Open WGC only for one settled observation or a direct frame request."""

    def __init__(self, window_hwnd: int, dwell_s: float) -> None:
        self.window_hwnd = window_hwnd
        self._delay = max(0.3, dwell_s)
        self._condition = threading.Condition()
        self._capture_lock = threading.Lock()
        self._deadline: float | None = None
        self._generation = 0
        self._worker: threading.Thread | None = None

    def start(self) -> None:
        with self._condition:
            if self._worker is not None:
                return
            self._worker = threading.Thread(target=self._run, name="yuki-snapshot", daemon=True)
            self._worker.start()
            self.schedule()

    def stop(self) -> None:
        with self._condition:
            worker, self._worker = self._worker, None
            self._generation += 1
            self._deadline = None
            self._condition.notify_all()
        if worker is not None:
            worker.join(timeout=2)

    def update_window(self, window_hwnd: int) -> None:
        with self._condition:
            self.window_hwnd = int(window_hwnd or 0)
            self.schedule()

    def schedule(self) -> None:
        with self._condition:
            self._generation += 1
            self._deadline = time.monotonic() + self._delay if self.window_hwnd else None
            self._condition.notify_all()

    def _run(self) -> None:
        while True:
            with self._condition:
                if self._worker is not threading.current_thread():
                    return
                if self._deadline is None:
                    self._condition.wait()
                    continue
                remaining = self._deadline - time.monotonic()
                if remaining > 0:
                    self._condition.wait(remaining)
                    continue
                generation = self._generation
                self._deadline = None
            self.snapshot(generation)

    def snapshot(self, generation: int | None = None) -> bool:
        with self._capture_lock:
            with self._condition:
                if self._worker is None or not self.window_hwnd:
                    return False
                if generation is not None and generation != self._generation:
                    return False
                generation = self._generation
                hwnd = self.window_hwnd
            ready = threading.Event()
            result = []

            def receive(png: bytes, meta: dict) -> None:
                if not ready.is_set():
                    result.append((png, meta))
                    ready.set()

            capture = WgcCapture(hwnd)
            capture.on_frame = receive
            try:
                capture.start()
                if not ready.wait(1.0):
                    return False
            except Exception:
                logger.warning("window snapshot failed", exc_info=True)
                return False
            finally:
                capture.stop()
            with self._condition:
                if generation != self._generation or self.on_frame is None:
                    return False
                self.on_frame(*result[0])
                return True


class NullCapture(FrameCapture):
    """无捕获降级：start/stop 空操作，从不触发 on_frame（frame 服务仍返回空负载）。"""

    def start(self) -> None:
        return

    def stop(self) -> None:
        return


class FrameStrategy:
    """帧策略：滚动中暂停截屏（纯逻辑）。"""

    def __init__(
        self,
        idle: ScrollIdleDetector,
        require_idle: bool = False,
    ) -> None:
        self._idle = idle
        self._require_idle = require_idle

    def should_capture(self) -> bool:
        if self._require_idle and not self._idle.is_idle():
            return False
        return True


class FrameStore:
    """Keeps the most recently captured frame; frame_id stays monotonic for event identity."""

    def __init__(self) -> None:
        self._latest: dict = {
            "png": b"",
            "width": 0,
            "height": 0,
            "ts": 0.0,
        }
        self._next_frame_id = 0
        self._lock = threading.Lock()

    def store(
        self,
        *,
        png: bytes | None = None,
        png_b64: str | None = None,
        width: int,
        height: int,
        ts: float,
        hwnd: int | None = None,
    ) -> dict:
        if png is None:
            png = base64.b64decode(png_b64 or "")
        with self._lock:
            self._next_frame_id += 1
            snapshot = {
                "frame_id": self._next_frame_id,
                "png": bytes(png),
                "width": width,
                "height": height,
                "ts": ts,
            }
            if hwnd is not None:
                snapshot["hwnd"] = int(hwnd)
            self._latest = dict(snapshot)
            return dict(snapshot)

    def latest(self) -> dict:
        with self._lock:
            return dict(self._latest)


def make_frame_service(
    bus,
    capture: FrameCapture,
    strategy: FrameStrategy,
    *,
    hwnd: int | None = None,
    on_frame_stored: Callable[[dict], None] | None = None,
) -> FrameStore:
    """注册 frame REQ/REP 服务：返回最新帧（PNG base64 + 元数据）。

    应用 FrameStrategy 门控：滚动中暂停截屏不更新 latest。
    """
    store = FrameStore()

    def notify_stored(snapshot: dict) -> None:
        if on_frame_stored is None:
            return
        try:
            on_frame_stored(snapshot)
        except Exception:
            logger.exception("frame stored callback failed")

    def on_frame(png: bytes, meta: dict) -> None:
        if not strategy.should_capture():
            return
        frame_hwnd = meta.get("hwnd", hwnd or getattr(capture, "window_hwnd", None))
        snapshot = store.store(
            png=png,
            width=meta["width"],
            height=meta["height"],
            ts=meta["ts"],
            hwnd=frame_hwnd,
        )
        notify_stored(snapshot)

    capture.on_frame = on_frame

    def handler(payload: dict) -> dict:
        if isinstance(capture, SnapshotCapture) and payload.get("refresh"):
            if not strategy.should_capture() or not capture.snapshot():
                return {}
        return store.latest()

    bus.respond("frame", handler)
    return store
