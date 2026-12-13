import base64
from io import BytesIO
from threading import Event, current_thread

from PIL import Image

from yuki.config import OmniParserConfig
from yuki.perception import screen_elements


def _frame(frame_id: int = 3) -> dict:
    buffer = BytesIO()
    Image.new("RGB", (80, 40)).save(buffer, format="PNG")
    return {"frame_id": frame_id, "hwnd": 20, "ts": 100.0, "png": buffer.getvalue()}


def test_screen_elements_reports_screenshot_coordinates_and_reuses_frame(monkeypatch) -> None:
    calls = []

    class Detector:
        def __init__(self, **_):
            pass

        def detect(self, image):
            calls.append(image.size)
            return [{"label": "interactable", "bbox": [1, 2, 30, 20], "confidence": 0.8}]

    monkeypatch.setattr(screen_elements, "OmniParserDetector", Detector)
    extractor = screen_elements.ScreenElements(OmniParserConfig())
    frame = _frame()
    result = extractor.extract(frame)

    assert result == {
        "source": "omniparser", "hwnd": 20, "frame_id": 3, "frame_ts": 100.0,
        "width": 80, "height": 40, "degraded": False, "element_count": 1,
        "elements": [{"label": "interactable", "bbox": [1, 2, 30, 20], "confidence": 0.8}],
    }
    result["elements"][0]["bbox"][0] = -1
    assert extractor.extract(frame)["elements"][0]["bbox"][0] == 1
    assert calls == [(80, 40)]

    frame["frame_id"] = 4
    frame["png"] = base64.b64encode(frame["png"]).decode()
    assert extractor.extract(frame)["frame_id"] == 4
    assert calls == [(80, 40), (80, 40)]


def test_screen_elements_times_out_without_queueing_other_frames(monkeypatch) -> None:
    started, release = Event(), Event()

    class Detector:
        def __init__(self, **_):
            pass

        def detect(self, _image):
            started.set()
            assert release.wait(2)
            return []

    monkeypatch.setattr(screen_elements, "OmniParserDetector", Detector)
    extractor = screen_elements.ScreenElements(OmniParserConfig(timeout_ms=30))
    frame = _frame()
    try:
        assert extractor.extract(frame)["reason"] == "omniparser_timeout"
        assert started.wait(1)
        assert extractor.extract(_frame(4))["reason"] == "omniparser_busy"
    finally:
        release.set()

    assert extractor.extract(frame)["elements"] == []
    assert extractor.extract(frame)["degraded"] is False


def test_screen_elements_runs_cuda_warmup_off_the_startup_thread(monkeypatch) -> None:
    started, release = Event(), Event()
    detected = []

    class Detector:
        def __init__(self, *, device, **_):
            assert device == "cuda"

        def warmup(self):
            assert current_thread().daemon
            started.set()
            assert release.wait(2)

        def detect(self, image):
            detected.append(image.size)
            return []

    monkeypatch.setattr(screen_elements, "OmniParserDetector", Detector)
    extractor = screen_elements.ScreenElements(OmniParserConfig(device="cuda", warmup=True))
    try:
        assert started.wait(1)
        assert extractor.extract(_frame())["reason"] == "omniparser_warming_up"
        assert extractor.extract(_frame(4))["reason"] == "omniparser_warming_up"
        assert detected == []
    finally:
        release.set()

    assert extractor._warmup_done.wait(1)
    assert extractor.extract(_frame())["degraded"] is False
    assert detected == [(80, 40)]


def test_screen_elements_can_retry_after_a_failed_warmup(monkeypatch) -> None:
    class Detector:
        def __init__(self, **_):
            pass

        def warmup(self):
            raise FileNotFoundError("model temporarily unavailable")

        def detect(self, _image):
            return []

    monkeypatch.setattr(screen_elements, "OmniParserDetector", Detector)
    extractor = screen_elements.ScreenElements(OmniParserConfig(warmup=True))
    assert extractor._warmup_done.wait(1)
    assert extractor.extract(_frame())["degraded"] is False


def test_screen_elements_reports_missing_cuda_device(monkeypatch) -> None:
    class Detector:
        def __init__(self, **_):
            pass

        def detect(self, _image):
            raise screen_elements.OmniParserDeviceUnavailable("no CUDA device")

    monkeypatch.setattr(screen_elements, "OmniParserDetector", Detector)
    extractor = screen_elements.ScreenElements(OmniParserConfig(device="cuda"))
    assert extractor.extract(_frame())["reason"] == "omniparser_device_unavailable"


def test_screen_elements_degrades_for_missing_frame_or_weights(monkeypatch) -> None:
    class MissingDetector:
        def __init__(self, **_):
            pass

        def detect(self, _image):
            raise FileNotFoundError

    monkeypatch.setattr(screen_elements, "OmniParserDetector", MissingDetector)
    extractor = screen_elements.ScreenElements(OmniParserConfig())
    assert extractor.extract({})["reason"] == "no_frame"
    assert extractor.extract({**_frame(), "png": b"broken"})["reason"] == "decode_failed"
    assert extractor.extract(_frame(4))["reason"] == "omniparser_model_missing"
