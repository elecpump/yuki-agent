import base64
import io
import threading
import time

import numpy as np
from PIL import Image

from tests.fakes import FakeBus
from yuki.cognition.pipeline import DeepRateLimiter, PerceptionPipeline, build_pipeline, scroll_band
from yuki.cognition.speech_buffer import SpeechBuffer
from yuki.cognition.vlm import VisualUnderstander
from yuki.topics import Topics


def _png_b64(color: tuple[int, int, int] = (10, 20, 30)) -> str:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color=color).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


class FakeVLM:
    def __init__(self):
        self.understand_calls = []

    def understand(self, image, cache_key=None):
        self.understand_calls.append((image, cache_key))
        return {"topic": "climate", "summary": "s", "content_type": "article", "key_points": []}


class FakeSTT:
    def recognize(self, samples, sample_rate=16000):
        return "你好"


class FakeFrameClient:
    def __init__(self, png=None):
        self.latest = {
            "frame_id": 1,
            "png": _png_b64() if png is None else png,
            "width": 4,
            "height": 4,
            "ts": 1.0,
        }
        self.latest_requests = 0

    def get_latest(self):
        self.latest_requests += 1
        return dict(self.latest)


class FakeSpeechBuffer:
    def __init__(self):
        self.reset_calls = 0
        self.frames = []

    def reset(self):
        self.reset_calls += 1
        self.frames = []

    def add_frame(self, samples):
        self.frames.append(samples)


class FakeTextClient:
    def __init__(self, evidence=None):
        self.evidence = evidence or {}
        self.calls = []

    def get_for_observation(self, observation, frame=None):
        self.calls.append((dict(observation), dict(frame or {})))
        return dict(self.evidence)


def _make_pipeline(
    bus=None,
    vlm=None,
    stt=None,
    frame_client=None,
    speech_buffer=None,
    text_client=None,
    **kwargs,
):
    return build_pipeline(
        bus or FakeBus(),
        vlm=vlm or FakeVLM(),
        stt=stt or FakeSTT(),
        frame_client=frame_client or FakeFrameClient(),
        speech_buffer=speech_buffer,
        text_client=text_client,
        **kwargs,
    )


def test_publish_situation_writes_rollout_trace(monkeypatch):
    calls = []

    class FakeTrace:
        def info(self, event, **fields):
            calls.append((event, fields))

    monkeypatch.setattr("yuki.cognition.pipeline.get_situation_logger", lambda: FakeTrace())
    pipeline = PerceptionPipeline(
        vlm=FakeVLM(),
        stt=FakeSTT(),
        frame_client=FakeFrameClient(),
        bus=FakeBus(),
        start_deep_timer=False,
        start_asr_watchdog=False,
    )
    try:
        pipeline._publish_situation({"topic": "quantum"})
        assert calls[0][0] == "situation"
        assert calls[0][1]["topic"] == "quantum"
        assert calls[0][1]["layer"] == "fast"
    finally:
        pipeline.close()


def test_pipeline_exposes_public_frame_client_and_vlm():
    bus = FakeBus()
    vlm = FakeVLM()
    frame_client = FakeFrameClient()
    pipeline = PerceptionPipeline(
        vlm=vlm,
        stt=FakeSTT(),
        frame_client=frame_client,
        bus=bus,
        start_deep_timer=False,
        start_asr_watchdog=False,
    )
    try:
        assert pipeline.frame_client is frame_client
        assert pipeline.vlm is vlm
    finally:
        pipeline.close()


def _wait_for_topic(bus, topic, timeout=1.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        events = [p for t, p in bus.published if t == topic]
        if events:
            return events[0]
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {topic}")


def _wait_for_situation_layer(bus, layer, timeout=1.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        events = [p for t, p in bus.published if t == Topics.SITUATION_UPDATE and p.get("layer") == layer]
        if events:
            return events[0]
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for situation layer {layer}")


def test_pipeline_focus_publishes_situation_update():
    bus = FakeBus()
    _make_pipeline(bus=bus, background_vlm_enabled=True)
    bus.subscriptions[Topics.FOCUS_CHANGED][0]("event/focus_changed",
        {"app": "chrome", "url": "https://x.com/a", "title": "A"})
    payload = _wait_for_situation_layer(bus, "deep")
    assert payload["topic"] == "climate"
    assert payload["source_id"] == "https://x.com/a"
    assert payload["layer"] == "deep"
    assert payload["confidence"] == 0.85
    assert "scroll_band" in payload
    assert payload["degraded"] is False
    # 管线不直接回复
    assert not any(t == Topics.REPLY for t, _ in bus.published)


def test_pipeline_content_ready_publishes_situation_update():
    bus = FakeBus()
    _make_pipeline(bus=bus, background_vlm_enabled=True)
    bus.subscriptions[Topics.CONTENT_READY][0](
        "event/perception/content_ready",
        {"app": "chrome", "url": "https://x.com/a", "title": "A", "reason": "scroll_idle"},
    )
    payload = _wait_for_situation_layer(bus, "deep")
    assert payload["topic"] == "climate"
    assert payload["source_id"] == "https://x.com/a"
    assert payload["situation_id"] == "frame:1"
    assert payload["frame_id"] == 1
    assert payload["frame_ts"] == 1.0
    assert payload["frame_width"] == 4
    assert payload["frame_height"] == 4
    assert payload["observation_reason"] == "scroll_idle"
    assert payload["cache_key"] == "https://x.com/a"


def test_pipeline_drops_content_ready_when_frame_was_replaced():
    bus = FakeBus()
    pipeline = _make_pipeline(bus=bus, background_vlm_enabled=True)
    try:
        payload = {"frame_id": 42, "reason": "scroll_idle"}
        pipeline._latest_observation = payload
        pipeline._process_content_ready_fast(Topics.CONTENT_READY, payload)
        pipeline._process_content_ready_deep(Topics.CONTENT_READY, payload)
        assert not bus.published
    finally:
        pipeline.close()


def test_pipeline_content_ready_uses_text_evidence_before_vlm():
    bus = FakeBus()
    vlm = FakeVLM()
    text_client = FakeTextClient({
        "source": "dom",
        "text": "Document heading\n- first point\n- second point",
        "title": "Document title",
        "url": "https://mp.weixin.qq.com/s/private-article",
        "scroll_percent": 42,
        "confidence": 0.95,
        "degraded": False,
        "reason": "native_dom",
    })
    build_pipeline(
        bus,
        vlm=vlm,
        stt=FakeSTT(),
        frame_client=FakeFrameClient(),
        text_client=text_client,
        background_vlm_enabled=True,
    )

    bus.subscriptions[Topics.CONTENT_READY][0](
        "event/perception/content_ready",
        {
            "app": "chrome",
            "url": "https://x.com/doc",
            "title": "Document title",
            "reason": "focus_changed",
            "frame_id": 1,
        },
    )

    payload = _wait_for_topic(bus, Topics.SITUATION_UPDATE)
    assert vlm.understand_calls == []
    assert payload["topic"] == "Document title"
    assert payload["layer"] == "fast"
    assert payload["confidence"] == 0.6
    assert payload["content_type"] == "text/dom"
    assert payload["reason"] == "text_dom"
    assert payload["page_hint"] == "reading"
    assert payload["scroll_percent"] == 42
    assert payload["scroll_band"] == "25-50"
    assert "private-article" not in str(payload)
    assert payload["key_points"] == ["- first point", "- second point"]


def test_default_screen_observation_does_not_call_vlm_until_explicit_request():
    bus = FakeBus()
    vlm = FakeVLM()
    pipeline = _make_pipeline(bus=bus, vlm=vlm, text_client=FakeTextClient())
    try:
        pipeline.on_content_ready(Topics.CONTENT_READY, {"title": "Screen"})
        pipeline.check_deep_due()
        fast = _wait_for_situation_layer(bus, "fast")
        assert fast["reason"] == "no_text"
        assert vlm.understand_calls == []

        result = pipeline.understand_screen_deep()
        assert result["topic"] == "climate"
        assert len(vlm.understand_calls) == 1
    finally:
        pipeline.close()


def test_pipeline_skips_unidentified_frames():
    class UnidentifiedFrameClient:
        def get_latest(self):
            return {
                "png": _png_b64(),
                "width": 4,
                "height": 4,
                "ts": 1.0,
            }

    vlm = FakeVLM()
    bus = FakeBus()
    build_pipeline(
        bus,
        vlm=vlm,
        stt=FakeSTT(),
        frame_client=UnidentifiedFrameClient(),
        background_vlm_enabled=True,
    )

    bus.subscriptions[Topics.CONTENT_READY][0](
        "event/perception/content_ready",
        {"app": "chrome", "url": "https://x.com/a", "title": "A"},
    )

    assert vlm.understand_calls == []
    assert not any(t == Topics.SITUATION_UPDATE for t, _ in bus.published)


def test_pipeline_ignores_deferred_focus_changed():
    bus = FakeBus()
    build_pipeline(bus, vlm=FakeVLM(),                    stt=FakeSTT(), frame_client=FakeFrameClient())
    bus.subscriptions[Topics.FOCUS_CHANGED][0](
        "event/focus_changed",
        {
            "app": "chrome",
            "url": "https://x.com/a",
            "title": "A",
            "content_ready_deferred": True,
        },
    )
    assert not any(t == Topics.SITUATION_UPDATE for t, _ in bus.published)


def test_pipeline_awake_no_direct_reply():
    bus = FakeBus()
    build_pipeline(bus, vlm=FakeVLM(),                    stt=FakeSTT(), frame_client=FakeFrameClient())
    bus.subscriptions[Topics.AWAKE][0]("event/awake", {"source": "hotkey", "ts": 0.0})
    assert not any(t == Topics.REPLY for t, _ in bus.published)


def test_pipeline_understand_screen_returns_vlm_context():
    bus = FakeBus()
    pipeline = build_pipeline(bus, vlm=FakeVLM(),                               stt=FakeSTT(), frame_client=FakeFrameClient())
    context = pipeline.understand_screen()
    assert context["topic"] == "climate"
    assert context["content_type"] == "article"
    assert not any(t == Topics.REPLY for t, _ in bus.published)


def test_pipeline_exposes_authoritative_voice_status_and_cancel():
    pipeline = _make_pipeline()
    try:
        assert pipeline.voice_status() == {
            "state": "idle",
            "session_id": None,
            "active": False,
        }

        pipeline.on_awake(Topics.AWAKE, {"source": "frontend"})
        assert pipeline.voice_status()["state"] == "listening"
        assert pipeline.cancel_voice() == {
            "state": "idle",
            "session_id": None,
            "active": False,
        }
    finally:
        pipeline.close()


class _PreviewVad:
    def segments(self, samples):
        voiced = np.flatnonzero(samples)
        if not len(voiced):
            return []
        return [[0, (int(voiced[-1]) + 1) // 16]]


def _feed_voice_frames(pipeline, level, count=5):
    frame = np.full(320, level, dtype=np.float32)
    for _ in range(count):
        pipeline.on_mic(Topics.MIC, {"samples": frame})


def test_pipeline_publishes_voice_preview_before_final_utterance():
    class PreviewSTT(FakeSTT):
        def recognize_partial(self, samples, sample_rate=16000):
            return "临时字幕"

    bus = FakeBus()
    buffer = SpeechBuffer(
        vad=_PreviewVad(), vad_interval_ms=20, end_silence_ms=100, partial_interval_ms=100,
    )
    pipeline = _make_pipeline(bus=bus, stt=PreviewSTT(), speech_buffer=buffer)
    try:
        pipeline.on_awake(Topics.AWAKE, {})
        session_id = pipeline.voice_status()["session_id"]
        _feed_voice_frames(pipeline, 0.2)
        preview = _wait_for_topic(bus, Topics.ASR_PARTIAL)
        assert preview["text"] == "临时字幕"
        assert preview["session_id"] == session_id
        assert not any(topic == Topics.USER_UTTERANCE for topic, _ in bus.published)

        _feed_voice_frames(pipeline, 0)
        assert _wait_for_topic(bus, Topics.USER_UTTERANCE)["text"] == "你好"
        pipeline.close()
        assert [event["text"] for topic, event in bus.published if topic == Topics.ASR_PARTIAL] == [
            "临时字幕", "",
        ]
    finally:
        pipeline.close()


def test_cancel_discards_a_partial_result_from_old_voice_session():
    started = threading.Event()
    release = threading.Event()

    class BlockingPreviewSTT(FakeSTT):
        def recognize_partial(self, samples, sample_rate=16000):
            started.set()
            release.wait(timeout=2)
            return "旧字幕"

    bus = FakeBus()
    buffer = SpeechBuffer(vad=_PreviewVad(), vad_interval_ms=20, partial_interval_ms=100)
    pipeline = _make_pipeline(bus=bus, stt=BlockingPreviewSTT(), speech_buffer=buffer)
    try:
        pipeline.on_awake(Topics.AWAKE, {})
        _feed_voice_frames(pipeline, 0.2)
        assert started.wait(timeout=1)
        pipeline.cancel_voice()
        pipeline.on_awake(Topics.AWAKE, {})
        release.set()
        pipeline.close()
        assert not any(topic in {Topics.ASR_PARTIAL, Topics.USER_UTTERANCE}
                       for topic, _ in bus.published)
    finally:
        release.set()
        pipeline.close()


def test_pipeline_tts_events_duck_and_restore_asr():
    sb = FakeSpeechBuffer()
    bus = FakeBus()
    pipeline = build_pipeline(
        bus,
        vlm=FakeVLM(),
        stt=FakeSTT(),
        frame_client=FakeFrameClient(),
        speech_buffer=sb,
    )
    assert Topics.TTS_SPEAKING in bus.subscriptions
    assert Topics.TTS_FINISHED in bus.subscriptions

    bus.subscriptions[Topics.AWAKE][0](Topics.AWAKE, {"source": "hotkey"})
    bus.subscriptions[Topics.TTS_SPEAKING][0](Topics.TTS_SPEAKING, {"text": "reply"})
    assert pipeline._asr.state == "tts"

    pcm = base64.b64encode(np.ones(320, dtype=np.float32).tobytes()).decode("ascii")
    bus.subscriptions[Topics.MIC][0](Topics.MIC, {"pcm": pcm, "sample_rate": 16000})
    assert sb.frames == []

    bus.subscriptions[Topics.TTS_FINISHED][0](Topics.TTS_FINISHED, {"text": "reply"})
    assert pipeline._asr.state == "idle"
    pipeline.close()


def test_pipeline_understand_screen_uses_text_evidence_before_vlm():
    vlm = FakeVLM()
    pipeline = _make_pipeline(
        vlm=vlm,
        text_client=FakeTextClient({
            "source": "uia",
            "text": "Awake document\n1. immediate point",
            "title": "Awake title",
            "url": "",
            "confidence": 0.8,
            "degraded": False,
            "reason": "",
        }),
    )

    context = pipeline.understand_screen()

    assert vlm.understand_calls == []
    assert context["topic"] == "Awake title"
    assert context["content_type"] == "text/uia"
    assert context["key_points"] == ["1. immediate point"]


def test_pipeline_latest_frame_and_current_text_use_clients():
    frame_client = FakeFrameClient()
    frame_client.latest["hwnd"] = 123
    text_client = FakeTextClient({"source": "dom", "text": "current"})
    pipeline = _make_pipeline(frame_client=frame_client, text_client=text_client)

    assert pipeline.latest_frame()["frame_id"] == 1
    evidence = pipeline.current_text()

    assert evidence["text"] == "current"
    observation, frame = text_client.calls[-1]
    assert observation["reason"] == "tool_call"
    assert observation["frame_id"] == 1
    assert observation["hwnd"] == 123
    assert frame["frame_id"] == 1


def test_screen_elements_waits_for_the_new_foreground_window_frame():
    frame_client = FakeFrameClient()
    frame_client.latest["hwnd"] = 123
    detected = []

    def extract(frame):
        detected.append(frame["hwnd"])
        return {"elements": [], "degraded": False}

    pipeline = _make_pipeline(frame_client=frame_client, screen_element_extractor=extract)
    try:
        pipeline.on_focus_changed(
            Topics.FOCUS_CHANGED, {"hwnd": 456, "content_ready_deferred": True},
        )
        result = pipeline.screen_elements()
        assert result["reason"] == "frame_window_mismatch"
        assert result["hwnd"] == 123
        assert detected == []

        frame_client.latest.update(hwnd=456, frame_id=2, ts=2.0)
        assert pipeline.screen_elements()["degraded"] is False
        assert detected == [456]
    finally:
        pipeline.close()


def test_screen_elements_discards_detection_if_foreground_switches_during_inference():
    frame_client = FakeFrameClient()
    frame_client.latest["hwnd"] = 123

    def extract(frame):
        pipeline.on_focus_changed(
            Topics.FOCUS_CHANGED, {"hwnd": 456, "content_ready_deferred": True},
        )
        return {"elements": [{"bbox": [0, 0, 4, 4]}], "degraded": False}

    pipeline = _make_pipeline(frame_client=frame_client, screen_element_extractor=extract)
    try:
        result = pipeline.screen_elements()
        assert result["reason"] == "frame_window_mismatch"
        assert result["elements"] == []
    finally:
        pipeline.close()


def test_pipeline_stt_on_mic_publishes_utterance():
    sb = FakeSpeechBuffer()
    bus = FakeBus()
    pipeline = build_pipeline(bus, vlm=FakeVLM(),                               stt=FakeSTT(), frame_client=FakeFrameClient(), speech_buffer=sb)
    bus.subscriptions[Topics.AWAKE][0]("event/awake", {"source": "hotkey", "ts": 0.0})
    bus.published = []
    pcm = base64.b64encode(np.zeros(320, dtype=np.float32).tobytes()).decode("ascii")
    bus.subscriptions[Topics.MIC][0]("audio/mic", {"pcm": pcm, "sample_rate": 16000, "ts": 0.0})
    assert len(sb.frames) == 1
    sb.on_utterance = pipeline._on_utterance
    sb.on_utterance(np.zeros(320, dtype=np.float32))
    payload = _wait_for_topic(bus, Topics.USER_UTTERANCE)
    assert payload["text"] == "你好"


def test_pipeline_mic_before_awake_is_blocked():
    sb = FakeSpeechBuffer()
    bus = FakeBus()
    build_pipeline(bus, vlm=FakeVLM(),                    stt=FakeSTT(), frame_client=FakeFrameClient(), speech_buffer=sb)
    pcm = base64.b64encode(np.zeros(320, dtype=np.float32).tobytes()).decode("ascii")
    bus.subscriptions[Topics.MIC][0]("audio/mic", {"pcm": pcm, "sample_rate": 16000, "ts": 0.0})
    assert sb.frames == []
    assert bus.published == []


def test_pipeline_mic_before_awake_is_kept_as_pre_roll():
    sb = FakeSpeechBuffer()
    bus = FakeBus()
    pipeline = build_pipeline(
        bus,
        vlm=FakeVLM(),
        stt=FakeSTT(),
        frame_client=FakeFrameClient(),
        speech_buffer=sb,
        pre_roll_s=0.04,
    )
    first = np.ones(320, dtype=np.float32)
    second = np.ones(320, dtype=np.float32) * 2
    for samples in (first, second):
        pcm = base64.b64encode(samples.tobytes()).decode("ascii")
        bus.subscriptions[Topics.MIC][0]("audio/mic", {"pcm": pcm, "sample_rate": 16000})

    bus.subscriptions[Topics.AWAKE][0]("event/awake", {"source": "hotkey", "ts": 0.0})

    assert len(sb.frames) == 2
    np.testing.assert_array_equal(sb.frames[0], first)
    np.testing.assert_array_equal(sb.frames[1], second)
    pipeline.close()


def test_pipeline_awake_resets_speech_buffer():
    sb = FakeSpeechBuffer()
    bus = FakeBus()
    build_pipeline(bus, vlm=FakeVLM(),                    stt=FakeSTT(), frame_client=FakeFrameClient(), speech_buffer=sb)
    sb.frames = [np.zeros(320, dtype=np.float32)]
    bus.subscriptions[Topics.AWAKE][0]("event/awake", {"source": "hotkey", "ts": 0.0})
    assert sb.reset_calls == 1
    assert sb.frames == []


def test_pipeline_awake_timeout_returns_to_idle():
    now = [10.0]
    sb = FakeSpeechBuffer()
    pipeline = PerceptionPipeline(
        vlm=FakeVLM(),
        stt=FakeSTT(),
        frame_client=FakeFrameClient(),
        bus=FakeBus(),
        speech_buffer=sb,
        listen_timeout_s=1.0,
        clock=lambda: now[0],
        start_deep_timer=False,
        start_asr_watchdog=False,
    )

    pipeline.on_awake("event/awake", {"source": "hotkey"})
    now[0] += 0.9
    assert pipeline.check_asr_due() is False
    now[0] += 0.2
    assert pipeline.check_asr_due() is True
    assert pipeline._asr.state == "idle"
    assert sb.reset_calls == 2


def test_pipeline_listen_window_timeout_after_empty_stt():
    now = [10.0]

    class EmptySTT(FakeSTT):
        def recognize(self, samples, sample_rate=16000):
            return ""

    pipeline = PerceptionPipeline(
        vlm=FakeVLM(),
        stt=EmptySTT(),
        frame_client=FakeFrameClient(),
        bus=FakeBus(),
        speech_buffer=FakeSpeechBuffer(),
        listen_window_s=0.5,
        clock=lambda: now[0],
        start_deep_timer=False,
        start_asr_watchdog=False,
    )

    pipeline.on_awake("event/awake", {"source": "hotkey"})
    session_id = pipeline._asr.session_id
    pipeline._recognize_utterance(np.zeros(320, dtype=np.float32), session_id)
    assert pipeline._asr.state == "listening"
    now[0] += 0.6
    assert pipeline.check_asr_due() is True
    assert pipeline._asr.state == "idle"


def test_pipeline_discards_stale_stt_result():
    bus = FakeBus()
    pipeline = PerceptionPipeline(
        vlm=FakeVLM(),
        stt=FakeSTT(),
        frame_client=FakeFrameClient(),
        bus=bus,
        speech_buffer=FakeSpeechBuffer(),
        start_deep_timer=False,
        start_asr_watchdog=False,
    )

    pipeline.on_awake("event/awake", {"source": "hotkey"})
    stale_session = pipeline._asr.session_id
    pipeline._asr.return_to_idle()
    pipeline._recognize_utterance(np.zeros(320, dtype=np.float32), stale_session)

    assert not any(t == Topics.USER_UTTERANCE for t, _ in bus.published)


def test_pipeline_focus_passes_decoded_pil_image_to_vlm():
    vlm = FakeVLM()
    pipeline = _make_pipeline(vlm=vlm, background_vlm_enabled=True)
    pipeline.on_focus_changed("event/focus", {"title": "t", "url": "u"})
    deadline = time.monotonic() + 1.0
    while not vlm.understand_calls and time.monotonic() < deadline:
        time.sleep(0.01)
    image = vlm.understand_calls[0][0]
    assert isinstance(image, Image.Image)
    assert not isinstance(image, str)


def test_pipeline_focus_cache_key_uses_source_id_and_image_fingerprint():
    vlm = FakeVLM()
    pipeline = _make_pipeline(vlm=vlm, background_vlm_enabled=True)
    pipeline.on_focus_changed(
        "event/focus_changed", {"title": "T", "url": "https://x.com/a", "scroll_percent": 30}
    )
    deadline = time.monotonic() + 1.0
    while not vlm.understand_calls and time.monotonic() < deadline:
        time.sleep(0.01)
    assert vlm.understand_calls[0][1].startswith("https://x.com/a|image:4x4:")


def test_scroll_band_clamps_to_valid_range():
    assert scroll_band(100) == "75-100"
    assert scroll_band(130) == "75-100"
    assert scroll_band(-10) == "0-25"
    assert scroll_band("30") == "25-50"


def test_pipeline_focus_skips_placeholder_frame():
    vlm = FakeVLM()
    bus = FakeBus()
    _make_pipeline(
        bus=bus, vlm=vlm, frame_client=FakeFrameClient(png=""), background_vlm_enabled=True,
    )
    bus.subscriptions[Topics.FOCUS_CHANGED][0]("event/focus_changed", {"title": "t", "url": "u"})
    fast = _wait_for_situation_layer(bus, "fast")
    assert vlm.understand_calls == []
    assert fast["degraded"] is True
    assert fast["reason"] == "no_text"


def test_pipeline_understand_screen_skips_placeholder_frame():
    vlm = FakeVLM()
    pipeline = _make_pipeline(vlm=vlm, frame_client=FakeFrameClient(png=""))
    assert pipeline.understand_screen() == {"topic": "", "degraded": True, "reason": "no_frame"}
    assert vlm.understand_calls == []


def test_pipeline_focus_publishes_degraded_on_vlm_failure():
    class BoomVLM(FakeVLM):
        def understand(self, image, cache_key=None):
            return {"topic": "", "summary": "", "content_type": "unknown",
                    "key_points": [], "degraded": True, "reason": "inference_failed"}

    bus = FakeBus()
    _make_pipeline(bus=bus, vlm=BoomVLM(), background_vlm_enabled=True)
    bus.subscriptions[Topics.FOCUS_CHANGED][0]("event/focus_changed", {"title": "t", "url": "u"})
    event = _wait_for_situation_layer(bus, "deep")
    assert event["degraded"] is True
    assert event["reason"] == "inference_failed"


def test_pipeline_content_ready_does_not_block_on_slow_vlm():
    class BlockingVLM(FakeVLM):
        def __init__(self):
            super().__init__()
            self.started = threading.Event()
            self.release = threading.Event()

        def understand(self, image, cache_key=None):
            self.started.set()
            self.release.wait(timeout=2.0)
            return super().understand(image, cache_key=cache_key)

    bus = FakeBus()
    vlm = BlockingVLM()
    pipeline = build_pipeline(
        bus,
        vlm=vlm,
        stt=FakeSTT(),
        frame_client=FakeFrameClient(),
        background_vlm_enabled=True,
    )

    started = time.monotonic()
    pipeline.on_content_ready("event/perception/content_ready", {"title": "t", "url": "u"})
    elapsed = time.monotonic() - started

    assert elapsed < 0.2
    assert vlm.started.wait(timeout=1.0)
    fast = _wait_for_situation_layer(bus, "fast")
    assert fast["degraded"] is True
    assert fast["reason"] == "no_text"

    vlm.release.set()
    _wait_for_topic(bus, Topics.SITUATION_UPDATE)


def test_fast_and_deep_workers_do_not_block_each_other():
    class BlockingVLM(FakeVLM):
        def __init__(self):
            super().__init__()
            self.started = threading.Event()
            self.release = threading.Event()

        def understand(self, image, cache_key=None):
            self.started.set()
            self.release.wait(timeout=2.0)
            return super().understand(image, cache_key=cache_key)

    bus = FakeBus()
    vlm = BlockingVLM()
    pipeline = _make_pipeline(bus=bus, vlm=vlm, background_vlm_enabled=True)
    pipeline.on_content_ready("event/perception/content_ready", {"title": "t", "url": "u"})

    fast = _wait_for_situation_layer(bus, "fast")
    assert fast["reason"] == "no_text"
    assert vlm.started.wait(timeout=1.0)
    assert not any(
        t == Topics.SITUATION_UPDATE and p.get("layer") == "deep"
        for t, p in bus.published
    )
    vlm.release.set()
    deep = _wait_for_situation_layer(bus, "deep")
    assert deep["topic"] == "climate"


def test_deep_rate_limiter_blocks_until_interval():
    limiter = DeepRateLimiter(300.0, clock=lambda: 0.0)
    assert limiter.allow(now=1000.0) is True
    assert limiter.allow(now=1299.0) is False
    assert limiter.allow(now=1300.0) is True


def test_content_ready_deep_is_rate_limited():
    bus = FakeBus()
    vlm = FakeVLM()
    pipeline = _make_pipeline(bus=bus, vlm=vlm, background_vlm_enabled=True)

    pipeline.on_content_ready("event/perception/content_ready", {"title": "t", "url": "u"})
    _wait_for_situation_layer(bus, "deep")
    bus.published = []

    pipeline.on_content_ready("event/perception/content_ready", {"title": "t", "url": "u"})
    _wait_for_situation_layer(bus, "fast")
    time.sleep(0.05)

    assert len(vlm.understand_calls) == 1
    assert not any(
        t == Topics.SITUATION_UPDATE and p.get("layer") == "deep"
        for t, p in bus.published
    )


def test_deep_cache_only_reuses_unchanged_screen_content(monkeypatch):
    vlm = VisualUnderstander()
    inferred = []

    def infer(image):
        red = image.getpixel((0, 0))[0]
        inferred.append(red)
        return {"summary": str(red)}

    monkeypatch.setattr(vlm, "_infer", infer)
    frame_client = FakeFrameClient()
    bus = FakeBus()
    pipeline = _make_pipeline(
        bus=bus, vlm=vlm, frame_client=frame_client, deep_interval_s=0, background_vlm_enabled=True,
    )
    try:
        for frame_id, red in ((1, 10), (2, 200), (3, 200)):
            frame_client.latest.update(
                frame_id=frame_id, ts=float(frame_id), png=_png_b64((red, 20, 30)),
            )
            bus.published.clear()
            pipeline.on_content_ready(Topics.CONTENT_READY, {"url": "https://x.com/doc"})
            result = _wait_for_situation_layer(bus, "deep")
            assert result["frame_id"] == frame_id
            assert result["summary"] == str(red)
    finally:
        pipeline.close()

    assert inferred == [10, 200]


def test_periodic_check_refreshes_new_frames_from_same_source():
    frame_client = FakeFrameClient()
    bus = FakeBus()
    pipeline = _make_pipeline(
        bus=bus, frame_client=frame_client, deep_interval_s=0, background_vlm_enabled=True,
    )
    try:
        pipeline.on_content_ready(Topics.CONTENT_READY, {"url": "https://x.com/doc"})
        assert _wait_for_situation_layer(bus, "deep")["frame_id"] == 1

        bus.published.clear()
        frame_client.latest.update(frame_id=2, ts=2.0, png=_png_b64((200, 20, 30)))
        pipeline.check_deep_due()

        assert _wait_for_situation_layer(bus, "deep")["frame_id"] == 2
    finally:
        pipeline.close()


def test_deep_result_is_discarded_after_newer_observation(monkeypatch):
    vlm = FakeVLM()
    started = threading.Event()
    release = threading.Event()

    def understand(image, cache_key=None):
        if image.getpixel((0, 0))[0] == 10:
            started.set()
            release.wait(timeout=2)
        return {"summary": "result"}

    monkeypatch.setattr(vlm, "understand", understand)
    frame_client = FakeFrameClient()
    bus = FakeBus()
    pipeline = _make_pipeline(
        bus=bus, vlm=vlm, frame_client=frame_client, deep_interval_s=0, background_vlm_enabled=True,
    )
    try:
        pipeline.on_content_ready(Topics.CONTENT_READY, {"url": "https://x.com/doc"})
        assert started.wait(timeout=1)

        frame_client.latest.update(frame_id=2, ts=2.0, png=_png_b64((200, 20, 30)))
        pipeline.on_content_ready(Topics.CONTENT_READY, {"url": "https://x.com/other"})
        release.set()

        assert _wait_for_situation_layer(bus, "deep")["frame_id"] == 2
    finally:
        release.set()
        pipeline.close()


def test_periodic_check_retries_degraded_result_for_same_frame(monkeypatch):
    vlm = FakeVLM()
    attempts = iter((True, False))

    def understand(image, cache_key=None):
        return {"summary": "result", "degraded": next(attempts)}

    monkeypatch.setattr(vlm, "understand", understand)
    bus = FakeBus()
    pipeline = _make_pipeline(bus=bus, vlm=vlm, deep_interval_s=0, background_vlm_enabled=True)
    try:
        pipeline.on_content_ready(Topics.CONTENT_READY, {"url": "https://x.com/doc"})
        assert _wait_for_situation_layer(bus, "deep")["degraded"] is True

        bus.published.clear()
        pipeline.check_deep_due()

        assert _wait_for_situation_layer(bus, "deep")["degraded"] is False
    finally:
        pipeline.close()


def test_user_requested_deep_vision_cache_distinguishes_questions(monkeypatch):
    vlm = VisualUnderstander()
    inferred = []

    def infer(image, question):
        inferred.append(question)
        return {"summary": question, "can_answer": True}

    monkeypatch.setattr(vlm, "_infer_for_question", infer)
    pipeline = _make_pipeline(vlm=vlm)
    try:
        first = pipeline.understand_screen_deep(question="  图表的趋势是什么？  ")
        second = pipeline.understand_screen_deep(question="图例是什么颜色？")
        repeated = pipeline.understand_screen_deep(question="图表的趋势是什么？")
    finally:
        pipeline.close()

    assert first["summary"] == repeated["summary"] == "图表的趋势是什么？"
    assert second["summary"] == "图例是什么颜色？"
    assert first["can_answer"] is True
    assert inferred == ["图表的趋势是什么？", "图例是什么颜色？"]


def test_user_requested_deep_bypasses_rate_limit():
    vlm = FakeVLM()
    frame_client = FakeFrameClient()
    pipeline = _make_pipeline(vlm=vlm, frame_client=frame_client)

    first = pipeline.understand_screen_deep()
    # A restarted capture source may reuse a frame ID at a new timestamp.
    frame_client.latest["ts"] = 2.0
    second = pipeline.understand_screen_deep()

    assert first["topic"] == "climate"
    assert first["frame_id"] == second["frame_id"] == frame_client.latest["frame_id"]
    assert first["frame_ts"] == 1.0
    assert second["frame_ts"] == frame_client.latest["ts"]
    assert first["hwnd"] == frame_client.latest.get("hwnd")
    assert second["topic"] == "climate"
    assert len(vlm.understand_calls) == 2
    assert vlm.understand_calls[0][1] != vlm.understand_calls[1][1]


def test_current_text_distinguishes_unavailable_rpc_from_no_text():
    text_client = FakeTextClient()
    pipeline = PerceptionPipeline(
        vlm=FakeVLM(),
        stt=FakeSTT(),
        frame_client=FakeFrameClient(),
        bus=FakeBus(),
        text_client=text_client,
        start_deep_timer=False,
        start_asr_watchdog=False,
    )
    try:
        result = pipeline.current_text()
        text_client.evidence = {"text": "", "degraded": True, "reason": "no_text"}
        absent_text = pipeline.current_text()
    finally:
        pipeline.close()

    assert result["text"] == ""
    assert result["degraded"] is True
    assert result["reason"] == "text_unavailable"
    assert absent_text["reason"] == "no_text"


def test_user_requested_deep_can_respect_rate_limit_when_disabled():
    vlm = FakeVLM()
    pipeline = PerceptionPipeline(
        vlm=vlm,
        stt=FakeSTT(),
        frame_client=FakeFrameClient(),
        bus=FakeBus(),
        user_bypass_rate_limit=False,
        start_deep_timer=False,
    )

    first = pipeline.understand_screen_deep()
    second = pipeline.understand_screen_deep()

    assert first["topic"] == "climate"
    assert second["reason"] == "rate_limited"
    assert len(vlm.understand_calls) == 1


def test_periodic_check_fills_missing_deep_result():
    bus = FakeBus()
    vlm = FakeVLM()
    pipeline = _make_pipeline(
        bus=bus,
        vlm=vlm,
        background_vlm_enabled=True,
        text_client=FakeTextClient({
            "source": "dom",
            "text": "Document heading",
            "title": "Document title",
            "confidence": 0.95,
            "degraded": False,
        }),
    )
    pipeline.on_content_ready(
        "event/perception/content_ready",
        {"title": "Document title", "url": "https://x.com/doc"},
    )
    _wait_for_situation_layer(bus, "fast")
    assert vlm.understand_calls == []

    pipeline.check_deep_due()
    deep = _wait_for_situation_layer(bus, "deep")

    assert deep["topic"] == "climate"
    assert vlm.understand_calls


def test_deep_skips_frame_with_mismatched_window():
    bus = FakeBus()
    vlm = FakeVLM()
    pipeline = _make_pipeline(bus=bus, vlm=vlm)
    frame = {
        "frame_id": 5,
        "png": _png_b64(),
        "width": 4,
        "height": 4,
        "ts": 2.0,
        "hwnd": 999,
    }
    result = pipeline._process_content_ready_deep(
        "event/perception/content_ready",
        {"app": "chrome", "url": "https://x.com/a", "title": "A", "hwnd": 42},
        frame=frame,
        bypass=True,
    )
    assert result is None
    assert vlm.understand_calls == []
    assert not any(t == Topics.SITUATION_UPDATE for t, _ in bus.published)


def test_deep_runs_when_frame_window_matches():
    bus = FakeBus()
    vlm = FakeVLM()
    pipeline = _make_pipeline(bus=bus, vlm=vlm)
    frame = {
        "frame_id": 5,
        "png": _png_b64(),
        "width": 4,
        "height": 4,
        "ts": 2.0,
        "hwnd": 42,
    }
    update = pipeline._process_content_ready_deep(
        "event/perception/content_ready",
        {"app": "chrome", "url": "https://x.com/a", "title": "A", "hwnd": 42},
        frame=frame,
        bypass=True,
    )
    assert update is not None
    assert update["situation_id"] == "frame:5"
    assert vlm.understand_calls


def test_pipeline_utterance_callback_does_not_block_on_slow_stt():
    class BlockingSTT(FakeSTT):
        def __init__(self):
            self.started = threading.Event()
            self.release = threading.Event()

        def recognize(self, samples, sample_rate=16000):
            self.started.set()
            self.release.wait(timeout=2.0)
            return "hello"

    bus = FakeBus()
    stt = BlockingSTT()
    pipeline = build_pipeline(
        bus,
        vlm=FakeVLM(),
        stt=stt,
        frame_client=FakeFrameClient(),
    )
    bus.subscriptions[Topics.AWAKE][0]("event/awake", {"source": "hotkey", "ts": 0.0})

    started = time.monotonic()
    pipeline._on_utterance(np.zeros(320, dtype=np.float32))
    elapsed = time.monotonic() - started

    assert elapsed < 0.2
    assert stt.started.wait(timeout=1.0)
    assert not any(t == Topics.USER_UTTERANCE for t, _ in bus.published)

    stt.release.set()
    _wait_for_topic(bus, Topics.USER_UTTERANCE)


def test_direct_question_cache_uses_content_and_focus_generation():
    from yuki.model_client import VlmClient

    bus = FakeBus()
    calls = []
    bus.respond("model/vlm_understand_question", lambda payload: calls.append(payload) or {})
    frame_client = FakeFrameClient()
    frame_client.latest.update(hwnd=7, png=base64.b64decode(_png_b64()))
    pipeline = _make_pipeline(bus=bus, frame_client=frame_client, vlm=VlmClient(bus))
    try:
        pipeline.understand_screen_deep(question="图表是什么颜色？")
        frame_client.latest.update(frame_id=2, ts=2.0)
        pipeline.understand_screen_deep(question="图表是什么颜色？")
        pipeline.on_focus_changed("", {"hwnd": 7, "content_ready_deferred": True})
        pipeline.understand_screen_deep(question="图表是什么颜色？")
        assert calls[0]["image_png_b64"] == _png_b64()
        assert calls[0]["cache_key"] == calls[1]["cache_key"]
        assert calls[1]["cache_key"] != calls[2]["cache_key"]
    finally:
        pipeline.close()


def test_recent_comparison_uses_two_ordered_images_or_declines():
    calls = []

    class Vlm:
        def understand_for_question(self, image, question, **kwargs):
            calls.append((image, question))
            return {"summary": "changed"}

    frame_client = FakeFrameClient()
    pipeline = _make_pipeline(vlm=Vlm(), frame_client=frame_client)
    try:
        question = "看看屏幕，刚才有什么变化？"
        result = pipeline.understand_screen_deep(question=question)
        assert result["reason"] == "no_previous_scene"
        assert not calls
        frame_client.latest.update(previous_png=_png_b64((255, 0, 0)), previous_age_s=3)
        pipeline.understand_screen_deep(question=question)
        pair, prompt = calls[0]
        assert pair.size == (8, 4)
        assert pair.getpixel((0, 0)) == (255, 0, 0)
        assert pair.getpixel((4, 0)) == (10, 20, 30)
        assert "3 秒前" in prompt
        pipeline.understand_screen_deep(question="请放大右上角")
        assert calls[1][0].size == (3, 3)
    finally:
        pipeline.close()
