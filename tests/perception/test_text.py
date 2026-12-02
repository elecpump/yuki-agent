import sys
import threading
import time
from types import SimpleNamespace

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


def test_dom_fallback_preserves_original_capture_metadata():
    store = TextStore()
    store.ingest({
        "text": "earlier DOM",
        "hwnd": 100,
        "frame_id": 7,
        "frame_ts": 100.25,
    })
    provider = StoredDomTextProvider(store, ttl_s=10)

    result = provider.extract({"hwnd": 100, "frame_id": 8, "frame_ts": 101.25})

    assert result["frame_id"] == 7
    assert result["frame_ts"] == 100.25
    assert result["hwnd"] == 100


def test_ocr_reports_the_frame_it_processed_instead_of_the_request_frame(monkeypatch):
    frames = FrameStore()
    requested = frames.store(png=b"old", width=1, height=1, ts=100.0, hwnd=7)
    processed = frames.store(png=b"new", width=1, height=1, ts=102.0, hwnd=8)
    provider = OcrTextProvider(frames)
    monkeypatch.setattr(provider, "_recognize", lambda png: png.decode("ascii"))
    try:
        evidence = provider.extract({
            "frame_id": requested["frame_id"],
            "frame_ts": requested["ts"],
            "hwnd": requested["hwnd"],
        })
    finally:
        provider._executor.shutdown()

    assert evidence["text"] == "new"
    assert evidence["frame_id"] == processed["frame_id"]
    assert evidence["frame_ts"] == processed["ts"]
    assert evidence["hwnd"] == processed["hwnd"]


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
