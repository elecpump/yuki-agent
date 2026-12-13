import sys
import types

import numpy as np

from yuki.cognition.vad import FsmnVadBackend

from tests.fakes import RecordingCallTracker


def _install_funasr(monkeypatch, auto_model):
    fake_funasr = types.ModuleType("funasr")
    fake_funasr.AutoModel = auto_model
    monkeypatch.setitem(sys.modules, "funasr", fake_funasr)


def test_segments_loads_model_and_normalizes_values(monkeypatch):
    calls = []
    generate_calls = []

    class FakeAutoModel:
        def __init__(self, **kwargs):
            calls.append(kwargs)

        def generate(self, **kwargs):
            generate_calls.append(kwargs)
            return [{"value": [[0, 400], [500, -1], ["bad", 900], [900, 1500]]}]

    _install_funasr(monkeypatch, FakeAutoModel)
    vad = FsmnVadBackend(model="fsmn-local", device="cpu")

    segments = vad.segments(np.zeros(16000, dtype=np.float32))

    assert calls == [{
        "model": "fsmn-local",
        "ncpu": 1,
        "device": "cpu",
        "disable_update": True,
        "trust_remote_code": True,
    }]
    assert generate_calls[0]["input"].dtype == np.float32
    assert "max_end_silence_time" not in generate_calls[0]
    assert segments == [[0, 400], [900, 1000]]


def test_segments_forwards_configured_end_silence():
    class FakeModel:
        def generate(self, *, input, max_end_silence_time):
            assert max_end_silence_time == 500
            return [{"value": [[0, 20]]}]

    vad = FsmnVadBackend(model_instance=FakeModel(), end_silence_ms=500)
    assert vad.segments(np.zeros(320, dtype=np.float32)) == [[0, 20]]


def test_segments_returns_empty_on_failure(monkeypatch):
    class FakeAutoModel:
        def __init__(self, **kwargs):
            raise RuntimeError("missing model")

    _install_funasr(monkeypatch, FakeAutoModel)
    vad = FsmnVadBackend(device="cpu")

    assert vad.segments(np.zeros(320, dtype=np.float32)) == []
    assert vad.health()["degraded"] is True


def test_segments_records_call_tracker_metrics():
    tracker = RecordingCallTracker()

    class FakeModel:
        def generate(self, **kwargs):
            return [{"value": [[0, 20]]}]

    vad = FsmnVadBackend(model_instance=FakeModel(), model_registry=tracker)

    assert vad.segments(np.zeros(320, dtype=np.float32)) == [[0, 20]]

    assert tracker.success == 1
    assert tracker.failure == 0


def test_segments_records_call_tracker_failures():
    tracker = RecordingCallTracker()

    class FakeModel:
        def generate(self, **kwargs):
            raise RuntimeError("vad timeout")

    vad = FsmnVadBackend(model_instance=FakeModel(), model_registry=tracker)

    assert vad.segments(np.zeros(320, dtype=np.float32)) == []

    assert tracker.success == 0
    assert tracker.failure == 1


def test_auto_device_prefers_cpu_when_torch_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "torch", None)
    vad = FsmnVadBackend(device="auto")

    assert vad._resolve_device() == "cpu"
