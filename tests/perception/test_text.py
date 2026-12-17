import io
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from PIL import Image

from yuki.cognition.text_client import TextClient
from yuki.config import TextConfig
from yuki.perception.capture import FrameStore
from yuki.perception.text import (
    OcrTextProvider,
    StoredDomTextProvider,
    TextExtractorChain,
    TextStore,
    UiaTextProvider,
)


class Provider:
    name = "fake"

    def __init__(self, result):
        self.result = result
        self.calls = []

    def extract(self, payload, frame=None):
        self.calls.append((payload, frame))
        return self.result

    def health(self):
        return {"ok": True, "source": self.name}


def test_text_store_matches_frame_id_before_current_hwnd():
    store = TextStore()
    first = store.ingest({
        "source": "dom",
        "text": "old frame text",
        "frame_id": 1,
        "hwnd": 100,
        "ts": time.time(),
    })
    store.ingest({
        "source": "dom",
        "text": "current hwnd text",
        "frame_id": 2,
        "hwnd": 100,
        "ts": time.time(),
    })

    assert store.match({"frame_id": 1, "hwnd": 100}, ttl_s=10)["text_id"] == first["text_id"]


def test_text_store_falls_back_when_frame_id_has_no_dom_match():
    store = TextStore()
    dom = store.ingest({
        "source": "dom",
        "text": "dom text from extension",
        "title": "Article",
        "url": "https://example.test/a",
        "ts": time.time(),
    })

    result = store.match(
        {
            "frame_id": 42,
            "hwnd": 100,
            "title": "Article",
            "url": "https://example.test/a",
        },
        ttl_s=10,
    )

    assert result["text_id"] == dom["text_id"]


def test_dom_rejects_different_frame_even_in_same_window():
    store = TextStore()
    store.ingest({
        "text": "earlier DOM",
        "hwnd": 100,
        "frame_id": 7,
        "frame_ts": 100.25,
    })
    provider = StoredDomTextProvider(store, ttl_s=10)

    result = provider.extract({"hwnd": 100, "frame_id": 8, "frame_ts": 101.25})

    assert result is None


def test_ocr_rejects_replaced_frame(monkeypatch):
    frames = FrameStore()
    requested = frames.store(png=b"old", width=1, height=1, ts=100.0, hwnd=7)
    frames.store(png=b"new", width=1, height=1, ts=102.0, hwnd=8)
    provider = OcrTextProvider(frames)
    monkeypatch.setattr(provider, "_recognize", lambda png: (png.decode("ascii"), 0.87))
    try:
        evidence = provider.extract({
            "frame_id": requested["frame_id"],
            "frame_ts": requested["ts"],
            "hwnd": requested["hwnd"],
            "ts": 101.0,
            "title": "other window",
        })
    finally:
        provider._executor.shutdown()

    assert evidence["text"] == ""
    assert evidence["reason"] == "frame_window_mismatch"


@pytest.mark.parametrize("major_version", [2, 3])
def test_ocr_uses_cpu_and_paddle_recognition_scores(monkeypatch, major_version):
    frames = FrameStore()
    png = io.BytesIO()
    Image.new("RGB", (2, 2), color=(10, 20, 30)).save(png, format="PNG")
    frames.store(png=png.getvalue(), width=2, height=2, ts=time.time())
    options = {}
    recognized_images = []

    class LegacyOCR:
        def __init__(self, **kwargs):
            options.update(kwargs)

        def ocr(self, image, *, cls):
            assert list(image[0, 0]) == [30, 20, 10]
            assert cls is False
            recognized_images.append(image)
            return [[([], ("页面", 0.92)), ([], ("screen", 0.86))]]

    class ModernOCR:
        def __init__(self, **kwargs):
            options.update(kwargs)

        def predict(self, image):
            assert list(image[0, 0]) == [30, 20, 10]
            recognized_images.append(image)
            return [{
                "rec_texts": ["页面", "screen", ""], "rec_scores": [0.92, 0.86, 0.1],
                "rec_polys": [[[0, 1], [2, 1], [2, 2], [0, 2]]],
            }]

    paddleocr = SimpleNamespace(PaddleOCR=LegacyOCR if major_version == 2 else ModernOCR)
    monkeypatch.setitem(sys.modules, "paddleocr", paddleocr)
    provider = OcrTextProvider(frames, timeout_ms=2000)
    try:
        evidence = provider.extract({})
        assert provider.extract({}) == evidence
    finally:
        provider._executor.shutdown()

    assert evidence["text"] == "页面\nscreen"
    assert evidence["confidence"] == pytest.approx(0.89)
    assert len(recognized_images) == 1
    if major_version == 3:
        assert evidence["lines"] == [{"bbox": [0, 1, 2, 2], "confidence": 0.92, "text": "页面"}]
    if major_version == 2:
        assert options["use_gpu"] is False
        assert options["lang"] == "ch"
    else:
        assert options == {
            "device": "cpu",
            "enable_mkldnn": False,
            "cpu_threads": 2,
            "text_detection_model_name": "PP-OCRv5_mobile_det",
            "text_recognition_model_name": "PP-OCRv5_mobile_rec",
            "text_det_limit_side_len": 1280,
            "text_det_limit_type": "max",
            "use_doc_orientation_classify": False,
            "use_doc_unwarping": False,
            "use_textline_orientation": False,
        }


def test_ocr_timeout_keeps_dom_available_and_does_not_queue_frames(monkeypatch):
    frames = FrameStore()
    frames.store(png=b"first", width=1, height=1, ts=time.time(), hwnd=1)
    provider = OcrTextProvider(frames, timeout_ms=20)
    release_ocr = threading.Event()
    calls = []

    def recognize(png):
        calls.append(png)
        release_ocr.wait(timeout=2)
        return "from OCR", 0.95

    monkeypatch.setattr(provider, "_recognize", recognize)
    store = TextStore()
    store.ingest({"text": "from DOM", "hwnd": 2})
    chain = TextExtractorChain(
        config=TextConfig(),
        providers=[StoredDomTextProvider(store, ttl_s=2), provider],
    )
    try:
        assert chain.extract({"hwnd": 1})["reason"] == "ocr_timeout"
        assert chain.extract({"hwnd": 2})["text"] == "from DOM"
        frames.store(png=b"second", width=1, height=1, ts=time.time(), hwnd=3)
        assert chain.extract({"hwnd": 3})["reason"] == "ocr_busy"
    finally:
        release_ocr.set()
        provider._executor.shutdown()

    assert calls == [b"first"]


def test_ocr_retries_failed_model_load_after_backoff(monkeypatch):
    frames = FrameStore()
    png = io.BytesIO()
    Image.new("RGB", (1, 1)).save(png, format="PNG")
    frames.store(png=png.getvalue(), width=1, height=1, ts=time.time())
    provider = OcrTextProvider(frames, timeout_ms=2000)
    calls = []

    def load_model():
        calls.append(True)
        if len(calls) == 1:
            raise ImportError("paddleocr unavailable")
        return SimpleNamespace(
            predict=lambda _image: [{"rec_texts": ["ready"], "rec_scores": [0.9]}],
        )

    monkeypatch.setattr(provider, "_load_model", load_model)
    try:
        assert provider.extract({})["reason"] == "ocr_unavailable"
        assert not provider.health()["ok"]
        assert provider.extract({})["reason"] == "ocr_unavailable"
        assert len(calls) == 1
        provider._retry_load_at = 0.0
        assert provider.extract({})["text"] == "ready"
        assert provider.health()["ok"]
    finally:
        provider._executor.shutdown()


def test_text_client_timeout_covers_provider_budgets():
    def request(service, payload, *, timeout_ms):
        return {"timeout_ms": timeout_ms}

    bus = SimpleNamespace(request=request)
    config = TextConfig(provider_timeout_ms=70, ocr_enabled=True, ocr_timeout_ms=450)
    assert TextClient(bus, config=config).get_for_observation({})["timeout_ms"] == 810
    assert TextClient(bus, config=TextConfig()).get_for_observation({})["timeout_ms"] == 370
    explicit = TextClient(bus, timeout_ms=300, config=config)
    assert explicit.get_for_observation({})["timeout_ms"] == 300
    request = {"reason": "tool_call"}
    assert explicit.get_for_observation(request)["timeout_ms"] == 300
    assert TextClient(bus, config=config).get_for_observation(request)["timeout_ms"] == 3860
    request["deadline_monotonic_s"] = time.monotonic() - 1
    assert explicit.get_for_observation(request)["reason"] == "text_timeout"


def test_live_uia_does_not_claim_requested_frame_identity(monkeypatch):
    control = SimpleNamespace(Name="live text", Value="", GetChildren=list)
    uia = SimpleNamespace(ControlFromHandle=lambda _hwnd: control)
    monkeypatch.setitem(sys.modules, "uiautomation", uia)

    evidence = UiaTextProvider().extract({"frame_id": 7, "frame_ts": 100.25, "hwnd": 100})

    assert evidence["text"] == "live text"
    assert evidence["hwnd"] == 100
    assert "frame_id" not in evidence
    assert "frame_ts" not in evidence


def test_text_chain_uses_first_available_provider():
    first = Provider(None)
    second = Provider({
        "source": "uia",
        "text": "Article title\n- key point",
        "title": "Article",
        "url": "",
        "confidence": 0.8,
        "degraded": False,
        "reason": "",
    })
    chain = TextExtractorChain(
        config=TextConfig(),
        providers=[first, second],
    )

    result = chain.extract({"class_name": "Chrome_WidgetWin_1", "title": "Article"})

    assert result["source"] == "uia"
    assert result["text"].startswith("Article title")
    assert len(first.calls) == 1
    assert len(second.calls) == 1


def test_text_chain_times_out_slow_provider_and_tries_next():
    release = threading.Event()

    class SlowProvider(Provider):
        name = "slow"

        def extract(self, payload, frame=None):
            self.calls.append((payload, frame))
            release.wait(timeout=2.0)
            return self.result

    slow = SlowProvider({
        "source": "slow",
        "text": "late",
        "confidence": 0.1,
        "degraded": False,
        "reason": "",
    })
    fast = Provider({
        "source": "fast",
        "text": "fast text",
        "title": "Article",
        "url": "",
        "confidence": 0.9,
        "degraded": False,
        "reason": "",
    })
    chain = TextExtractorChain(
        config=TextConfig(provider_timeout_ms=20),
        providers=[slow, fast],
    )

    started = time.monotonic()
    try:
        result = chain.extract({"class_name": "Chrome_WidgetWin_1", "title": "Article"})
    finally:
        release.set()

    assert time.monotonic() - started < 0.5
    assert result["source"] == "fast"
    assert len(slow.calls) == 1
    assert len(fast.calls) == 1


def test_text_chain_reports_timeout_only_when_no_fallback_produces_text():
    class TimedOutProvider(Provider):
        name = "timed_out"

        def extract(self, payload, frame=None):
            raise TimeoutError

    empty = Provider(None)
    with_timeout = TextExtractorChain(config=TextConfig(), providers=[TimedOutProvider(None), empty])
    without_timeout = TextExtractorChain(config=TextConfig(), providers=[empty])

    assert with_timeout.extract({})["reason"] == "text_timeout"
    assert without_timeout.extract({})["reason"] == "no_text"


def test_text_store_respects_ttl():
    store = TextStore()
    store.ingest({"source": "dom", "text": "stale", "hwnd": 1, "ts": time.time() - 10})

    assert store.match({"hwnd": 1}, ttl_s=1) is None


def test_production_ocr_runs_off_process_and_closes_pool(monkeypatch):
    from unittest.mock import Mock

    from tests.fakes import FakeBus
    from yuki.perception import text

    pool = Mock()
    pool.submit.return_value.result.return_value = ("hello", 0.95)
    monkeypatch.setattr(text, "ProcessPoolExecutor", lambda max_workers: pool)
    chain = text.build_text_services(
        FakeBus(),
        config=TextConfig(dom_enabled=False, uia_enabled=False, ocr_enabled=True),
        frame_store=FrameStore(),
    )
    try:
        result = chain.extract({}, {"png": b"frame", "frame_id": 1})
        assert result["text"] == "hello"
        assert pool.submit.call_args_list[0].args == (text._warmup_worker_ocr,)
        assert pool.submit.call_count == 2
        pool.submit.assert_called_with(text._recognize_in_worker, b"frame")
    finally:
        chain.close()
    pool.shutdown.assert_called_once()


def test_bound_dom_matches_viewport_or_whole_page_and_never_crosses_windows():
    store = TextStore()
    store.ingest({
        "hwnd": 11, "document_id": "a", "title": "Guide", "viewport": "middle",
        "text": "top middle bottom", "url": "https://example.org", "scroll_percent": 55,
    })
    provider = StoredDomTextProvider(store, ttl_s=2)
    target = {"hwnd": 11, "title": "Guide - Google Chrome", "frame_id": 9}
    assert provider.extract(target)["text"] == "middle"
    assert provider.extract({**target, "whole_page": True})["text"] == "top middle bottom"
    assert provider.extract({**target, "hwnd": 12}) is None
    assert provider.extract({**target, "title": "Other"}) is None
    assert "frame_id" not in provider.extract(target)


def test_expired_browser_snapshot_is_refreshed():
    store = TextStore()
    store.ingest({"hwnd": 5, "document_id": "doc", "text": "old", "ts": time.time() - 10})

    def request(topic, payload):
        assert topic == "event/perception/dom_refresh"
        store.ingest({**payload, "text": "new"})

    provider = StoredDomTextProvider(store, ttl_s=1, request=request, refresh_timeout_ms=500)
    assert provider.extract({"hwnd": 5, "app": "chrome"})["text"] == "new"


def test_menu_text_does_not_block_ocr():
    menu = Provider({"source": "uia", "text": "文件 编辑 查找 查看 选择 帮助 扩展 程序 窗口 工具 搜索 收藏夹"})
    menu.name = "uia"
    fallback = Provider({"source": "ocr", "text": "Traceback: missing dependency"})
    chain = TextExtractorChain(config=TextConfig(), providers=[menu, fallback])
    try:
        assert chain.extract({})["source"] == "ocr"
    finally:
        chain.close()


def test_uia_coordinates_are_relative_and_private_fields_are_skipped(monkeypatch):
    def control(name, left, top, *, private=False):
        return SimpleNamespace(
            Name=name, GetChildren=list, ControlTypeName="ButtonControl", IsPassword=private,
            BoundingRectangle=SimpleNamespace(left=left, top=top, right=left + 80, bottom=top + 24),
        )

    root = control("Editor", 300, 100)
    root.GetChildren = lambda: [control("Save", 320, 110), control("secret", 400, 110, private=True)]
    monkeypatch.setitem(sys.modules, "uiautomation", SimpleNamespace(ControlFromHandle=lambda _: root))
    evidence = UiaTextProvider().extract({"hwnd": 1, "locate_control": True})
    assert evidence["text"] == "Editor\nSave"
    assert evidence["lines"] == [{
        "text": "Save", "bbox": [20, 10, 100, 34], "role": "ButtonControl", "confidence": 1.0,
    }]


def test_ocr_reuse_is_scoped_to_pixels_window_and_region(monkeypatch):
    buffer = io.BytesIO()
    Image.new("RGB", (300, 180)).save(buffer, format="PNG")
    frame = {"frame_id": 1, "hwnd": 8, "ts": 1, "png": buffer.getvalue()}
    provider = OcrTextProvider(FrameStore(), timeout_ms=1000)
    calls = []

    def recognize(png):
        with Image.open(io.BytesIO(png)) as image:
            calls.append(image.size)
        return "ABC", 0.9, [{"text": "ABC", "confidence": 0.9, "bbox": [2, 4, 6, 8]}]

    monkeypatch.setattr(provider, "_recognize", recognize)
    chain = TextExtractorChain(config=TextConfig(), providers=[provider])
    try:
        assert chain.extract({"defer_ocr": True}, frame)["ocr_deferred"] is True
        assert calls == []
        corner = {"ocr_corner": "右下角"}
        assert chain.extract(corner, frame)["lines"][0]["bbox"] == [152, 124, 156, 128]
        frame.update(frame_id=2, ts=2)
        hit = chain.extract(corner, frame)
        assert hit["frame_id"] == 2 and hit["frame_ts"] == 2
        assert hit["lines"][0]["bbox"] == [152, 124, 156, 128]
        chain.extract({}, frame)
        chain.extract({}, {**frame, "hwnd": 9})
        assert calls == [(150, 60), (300, 180), (300, 180)]
    finally:
        chain.close()
