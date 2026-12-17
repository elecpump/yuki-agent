import io
import sys
import types

import numpy as np
from PIL import Image

from tests.fakes import FakeBus
from yuki.perception.capture import (
    FrameStrategy,
    WgcCapture,
    make_frame_service,
)
from yuki.perception.scroll import ScrollIdleDetector


class FakeCapture:
    def __init__(self):
        self.on_frame = None
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True


class FakeStrategy:
    def __init__(self, results):
        self.results = results if isinstance(results, list) else [results]
        self.calls = []

    def should_capture(self):
        result = self.results[min(len(self.results) - 1, len(self.calls))]
        self.calls.append(result)
        return result


def _png_bytes(color=(10, 20, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buf, format="PNG")
    return buf.getvalue()


def test_strategy_allows_normal_window():
    idle = ScrollIdleDetector(idle_ms=300)
    strategy = FrameStrategy(idle=idle)
    assert strategy.should_capture() is True


def test_strategy_requires_idle_when_requested():
    idle = ScrollIdleDetector(idle_ms=300)
    strategy = FrameStrategy(idle=idle, require_idle=True)
    idle.on_scroll_activity()
    assert strategy.should_capture() is False


def test_make_frame_service_registers_frame_and_returns_latest():
    idle = ScrollIdleDetector(idle_ms=300)
    strategy = FrameStrategy(idle=idle)
    capture = FakeCapture()
    bus = FakeBus()

    make_frame_service(bus, capture, strategy)

    handler = bus.services.get("frame")
    assert handler is not None
    assert handler({}) == {
        "png": b"",
        "width": 0,
        "height": 0,
        "ts": 0.0,
    }

    png = _png_bytes()
    capture.on_frame(png, {"width": 64, "height": 48, "ts": 1.5})

    result = handler({})
    assert result["png"] == png
    assert result["width"] == 64
    assert result["height"] == 48
    assert result["ts"] == 1.5


def test_make_frame_service_stores_real_frame_when_normal():
    capture = FakeCapture()
    bus = FakeBus()
    strategy = FakeStrategy(results=[True])

    make_frame_service(bus, capture, strategy)

    png = _png_bytes()
    capture.on_frame(png, {"width": 64, "height": 48, "ts": 1.5})

    result = bus.services["frame"]({})
    assert result["png"] == png


def test_make_frame_service_notifies_when_frame_is_stored():
    capture = FakeCapture()
    bus = FakeBus()
    strategy = FakeStrategy(results=[True])
    stored = []
    make_frame_service(
        bus,
        capture,
        strategy,
        on_frame_stored=stored.append,
    )

    png = _png_bytes()
    capture.on_frame(png, {"width": 64, "height": 48, "ts": 1.5})

    assert len(stored) == 1
    assert stored[0]["frame_id"] == 1
    assert stored[0]["png"] == png
    assert stored[0]["width"] == 64
    assert stored[0]["height"] == 48
    assert stored[0]["ts"] == 1.5


def test_make_frame_service_keeps_latest_when_suppressed():
    capture = FakeCapture()
    bus = FakeBus()
    strategy = FakeStrategy(results=[True, False])

    make_frame_service(bus, capture, strategy)

    first = _png_bytes(color=(1, 2, 3))
    capture.on_frame(first, {"width": 64, "height": 48, "ts": 1.0})
    assert bus.services["frame"]({})["png"] == first

    second = _png_bytes(color=(9, 9, 9))
    capture.on_frame(second, {"width": 64, "height": 48, "ts": 2.0})

    result = bus.services["frame"]({})
    assert result["png"] == first
    assert result["ts"] == 1.0


class FakeNativeFrame:
    def __init__(self, frame_buffer):
        self.frame_buffer = frame_buffer
        self.width = frame_buffer.shape[1]
        self.height = frame_buffer.shape[0]
        self.timespan = 0

    def convert_to_bgr(self):
        return FakeNativeFrame(self.frame_buffer[:, :, :3])


def test_wgc_frame_to_png_from_frame_buffer():
    frame_buffer = np.zeros((48, 64, 3), dtype=np.uint8)
    frame_buffer[:, :, 0] = 255
    capture = WgcCapture(window_hwnd=1234)
    png = capture._frame_to_png(FakeNativeFrame(frame_buffer))
    img = Image.open(io.BytesIO(png))
    assert img.size == (64, 48)
    assert img.getpixel((0, 0)) == (0, 0, 255)


def test_bgra_capture_converts_color_and_skips_row_padding():
    capture = WgcCapture(window_hwnd=1234)
    for stride in (2, 4):
        buffer = np.zeros((2, stride, 4), dtype=np.uint8)
        buffer[:, 0] = (10, 20, 230, 255)
        buffer[:, 1] = (255, 15, 10, 255)
        png = capture._frame_to_png(FakeNativeFrame(buffer[:, :2]))
        with Image.open(io.BytesIO(png)) as image:
            assert image.getpixel((0, 1)) == (230, 20, 10)
            assert image.getpixel((1, 1)) == (10, 15, 255)


def test_wgc_start_wires_frame_and_closed_handlers(monkeypatch):
    class FakeWindowsCapture:
        def __init__(self, **kwargs):
            self.frame_handler = None
            self.closed_handler = None
            self.kwargs = kwargs
            self.started_free_threaded = False

        def start_free_threaded(self):
            self.started_free_threaded = True

    monkeypatch.setitem(
        sys.modules, "windows_capture", types.SimpleNamespace(WindowsCapture=FakeWindowsCapture)
    )

    capture = WgcCapture(window_hwnd=1234)
    stored = []
    capture.on_frame = lambda png, meta: stored.append((png, meta))

    capture.start()

    native = capture._capture
    assert isinstance(native, FakeWindowsCapture)
    assert native.started_free_threaded is True
    assert native.kwargs["draw_border"] is False
    assert callable(native.frame_handler)
    assert callable(native.closed_handler)

    frame_buffer = np.zeros((48, 64, 4), dtype=np.uint8)
    native.frame_handler(FakeNativeFrame(frame_buffer), object())

    assert len(stored) == 1
    png, meta = stored[0]
    img = Image.open(io.BytesIO(png))
    assert img.size == (64, 48)
    assert meta["width"] == 64
    assert meta["height"] == 48
    assert "ts" in meta


def test_wgc_update_window_restarts_running_capture(monkeypatch):
    created = []

    class FakeWindowsCapture:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.started_free_threaded = False
            self.closed = False
            created.append(self)

        def start_free_threaded(self):
            self.started_free_threaded = True

        def close(self):
            self.closed = True

    monkeypatch.setitem(
        sys.modules, "windows_capture", types.SimpleNamespace(WindowsCapture=FakeWindowsCapture)
    )

    capture = WgcCapture(window_hwnd=1001)
    capture.start()
    capture.update_window(2002)

    assert [native.kwargs["window_hwnd"] for native in created] == [1001, 2002]
    assert all(native.kwargs["draw_border"] is False for native in created)
    assert created[0].closed is True
    assert created[1].started_free_threaded is True
    assert capture.window_hwnd == 2002


def test_wgc_start_without_hwnd_waits_for_update(monkeypatch):
    created = []

    class FakeWindowsCapture:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            created.append(self)

        def start_free_threaded(self):
            pass

        def close(self):
            pass

    monkeypatch.setitem(
        sys.modules, "windows_capture", types.SimpleNamespace(WindowsCapture=FakeWindowsCapture)
    )

    capture = WgcCapture(window_hwnd=0)
    capture.start()
    capture.update_window(3003)

    assert [native.kwargs["window_hwnd"] for native in created] == [3003]


def test_wgc_on_frame_callback_stores_real_png():
    capture = WgcCapture(window_hwnd=1234)
    stored = []
    capture.on_frame = lambda png, meta: stored.append((png, meta))
    frame_buffer = np.zeros((48, 64, 4), dtype=np.uint8)
    capture._handle_frame(FakeNativeFrame(frame_buffer), object())
    assert len(stored) == 1
    png, meta = stored[0]
    img = Image.open(io.BytesIO(png))
    assert img.size == (64, 48)
    assert meta["width"] == 64
    assert meta["height"] == 48
    assert "ts" in meta


def test_switch_and_stop_release_native_threads_and_ignore_late_frames(monkeypatch):
    from unittest.mock import Mock

    first, second = Mock(), Mock()
    factory = Mock(side_effect=[first, second])
    monkeypatch.setitem(sys.modules, "windows_capture", types.SimpleNamespace(WindowsCapture=factory))
    capture = WgcCapture(1001)
    capture.on_frame = Mock()
    encode = Mock(return_value=b"png")
    monkeypatch.setattr(capture, "_frame_to_png", encode)
    capture.start()
    old = first.frame_handler
    capture.update_window(2002)
    first.start_free_threaded.return_value.stop.assert_called_once_with()
    frame = FakeNativeFrame(np.zeros((8, 8, 4), dtype=np.uint8))
    old(frame, None)
    encode.assert_not_called()
    second.frame_handler(frame, None)
    assert capture.on_frame.call_args.args[1]["hwnd"] == 2002
    capture.stop()
    capture.stop()
    second.start_free_threaded.return_value.stop.assert_called_once_with()
    second.frame_handler(frame, None)
    encode.assert_called_once()


def test_capture_throttles_before_png_encoding(monkeypatch):
    from unittest.mock import Mock

    clock = [10.0]
    monkeypatch.setattr("yuki.perception.capture.time.monotonic", lambda: clock[0])
    cap = WgcCapture(123, min_update_interval=300)
    cap.on_frame = Mock()
    encode = Mock(return_value=b"png")
    monkeypatch.setattr(cap, "_frame_to_png", encode)
    frame = FakeNativeFrame(np.zeros((8, 8, 4), dtype=np.uint8))
    for t in [10.0, 10.02, 10.1, 10.31]:
        clock[0] = t
        cap._handle_frame(frame, None)
    assert encode.call_count == 2


def test_snapshot_capture_only_runs_after_settling_or_explicit_request(monkeypatch):
    import threading
    import time

    from yuki.perception import capture as mod

    calls = []
    stopped = threading.Event()

    class Native:
        def __init__(self, hwnd):
            self.hwnd = hwnd

        def start(self):
            calls.append(self.hwnd)
            self.on_frame(b"png", {"width": 1, "height": 1, "ts": time.time(), "hwnd": self.hwnd})

        def stop(self):
            stopped.set()

    monkeypatch.setattr(mod, "WgcCapture", Native)
    cap = mod.SnapshotCapture(0, dwell_s=0.05)
    bus = FakeBus()
    make_frame_service(bus, cap, FakeStrategy(True))
    cap.start()
    try:
        cap.update_window(1)
        cap.update_window(2)
        cap.schedule()
        assert not calls
        assert stopped.wait(1)
        assert bus.services["frame"]({})["hwnd"] == 2
        time.sleep(0.1)
        assert calls == [2]
        assert bus.services["frame"]({"refresh": True})["frame_id"] == 2
        assert calls == [2, 2]
        cap.schedule()
    finally:
        cap.stop()
    time.sleep(0.1)
    assert calls == [2, 2]


def test_dynamic_capture_deduplicates_before_encoding_and_clears_history(monkeypatch):
    import io
    import time

    from PIL import Image

    from tests.fakes import FakeBus as EventBus
    from yuki.perception import capture as mod
    from yuki.perception.observation import StableContentObservation

    encoded = []
    color = "black"

    class Native:
        accept_image = None

        def __init__(self, hwnd):
            self.hwnd = hwnd

        def start(self):
            image = Image.new("RGB", (160, 90), color)
            out = io.BytesIO()
            if not self.accept_image or self.accept_image(image):
                image.save(out, format="PNG")
                encoded.append(color)
            self.on_frame(out.getvalue(), {
                "width": 160, "height": 90, "ts": time.time(), "hwnd": self.hwnd,
            })

        def stop(self):
            pass

    monkeypatch.setattr(mod, "WgcCapture", Native)
    cap = mod.SnapshotCapture(0, dwell_s=60)
    bus = EventBus()
    observation = StableContentObservation(bus, dwell_s=0)
    make_frame_service(bus, cap, FakeStrategy(True), on_frame_stored=observation.on_frame_stored)
    cap.start()
    try:
        cap.update_window(1, interval=60)
        observation.on_focus_changed({"hwnd": 1})
        cap.snapshot(cap._generation)
        assert cap.snapshot(cap._generation, periodic=True) == {}
        assert encoded == ["black"]
        color = "white"
        assert cap.snapshot(cap._generation, periodic=True)["frame_id"] == 2
        assert bus.published[-1][1]["reason"] == "visual_change"
        assert "previous_png" in cap.snapshot(compare=True)
        assert "previous_png" not in cap.snapshot()
        cap.update_window(2, interval=60)
        assert "previous_png" not in cap.snapshot(compare=True)
    finally:
        cap.stop()
        observation.close()


def test_scene_history_expires_and_detects_subtitle_changes(monkeypatch):
    from PIL import Image

    from yuki.perception import scenes

    clock = [1.0]
    monkeypatch.setattr(scenes.time, "monotonic", lambda: clock[0])
    history = scenes.SceneHistory(0.06)
    image = Image.new("RGB", (96, 54))
    sample = scenes.signature(image)
    history.add(sample, image)
    image.paste("white", (8, 42, 88, 44))
    assert scenes.changed(history.baseline(), scenes.signature(image), 0.06)
    clock[0] += 31
    assert history.baseline() is None
