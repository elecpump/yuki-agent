import base64
import time

import numpy as np
import pytest

from yuki.bus import BusTimeoutError
from yuki.model_client import (
    EmbeddingClient,
    LocalChatModelClient,
    RemoteModelRegistry,
    SttClient,
    TtsClient,
    VlmClient,
)


class FakeBus:
    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = []

    def request(self, service, payload, timeout_ms=2000):
        self.calls.append((service, payload, timeout_ms))
        response = self.responses.get(service, {})
        if isinstance(response, Exception):
            raise response
        if isinstance(response, list):
            return response.pop(0)
        return response


def test_vlm_client_encodes_png_and_degrades_on_timeout():
    bus = FakeBus({"model/vlm_understand": BusTimeoutError("late")})
    client = VlmClient(bus, timeout_ms=825)

    started = time.monotonic()
    result = client.understand(b"png", cache_key="frame")

    assert result["degraded"] is True
    _, payload, timeout_ms = bus.calls[0]
    assert payload["image_png_b64"] == base64.b64encode(b"png").decode()
    assert timeout_ms == 825
    assert started + 0.825 <= payload["deadline_monotonic_s"] <= time.monotonic() + 0.825


def test_stt_client_uses_pcm_s16le_and_dynamic_timeout():
    bus = FakeBus({"model/stt_recognize": {"text": "hello"}})
    client = SttClient(bus)

    assert client.recognize(np.asarray([1.0, -1.0], dtype=np.float32), 2) == "hello"
    service, payload, timeout_ms = bus.calls[0]
    assert service == "model/stt_recognize"
    assert payload["encoding"] == "pcm_s16le"
    assert np.frombuffer(base64.b64decode(payload["samples_b64"]), dtype="<i2").tolist() == [32767, -32767]
    assert timeout_ms == 6000
    assert "partial" not in payload


def test_stt_partial_sends_deadline_and_degrades_on_timeout():
    bus = FakeBus({"model/stt_recognize": BusTimeoutError("late")})
    start = time.monotonic()

    assert SttClient(bus).recognize_partial(np.zeros(1600, dtype=np.float32)) == ""

    service, payload, timeout_ms = bus.calls[0]
    assert service == "model/stt_recognize"
    assert payload["partial"] is True
    assert timeout_ms == 1500
    assert start + 1.5 <= payload["deadline_monotonic_s"] <= time.monotonic() + 1.5


def test_local_chat_and_embedding_clients_mirror_interfaces():
    bus = FakeBus(
        {
            "model/local_generate": {"text": "hi"},
            "model/embed": {"vectors": [[1, 2]]},
        }
    )
    assert LocalChatModelClient(bus).generate([{"role": "user", "content": "x"}]) == "hi"
    assert EmbeddingClient(bus).embed(["x"]) == [[1.0, 2.0]]


def test_local_chat_stream_yields_text_and_releases_job_on_close():
    bus = FakeBus({
        "model/local_generate_start": {"accepted": True},
        "model/local_generate_next": [
            {"ready": False, "done": False},
            {"ready": True, "seq": 1, "text": "你好。"},
            {"ready": True, "seq": 2, "text": "我在。"},
        ],
    })
    stream = LocalChatModelClient(bus).generate_stream([{"role": "user", "content": "hello"}])
    assert not bus.calls
    assert next(stream) == "你好。"
    assert next(stream) == "我在。"
    stream.close()

    job_id = bus.calls[0][1]["job_id"]
    assert [call[1]["after_seq"] for call in bus.calls if call[0].endswith("_next")] == [0, 0, 1]
    assert bus.calls[-1][:2] == ("model/local_generate_cancel", {"job_id": job_id})


def test_tts_client_long_poll_and_cancel():
    bus = FakeBus(
        {
            "model/tts_synthesize": {"job_id": "ignored", "accepted": True},
            "model/tts_next": [
                {"ready": False, "done": False},
                {
                    "ready": True,
                    "seq": 1,
                    "pcm_b64": base64.b64encode(b"pcm").decode(),
                    "done": False,
                },
                {"ready": False, "done": True},
            ],
            "model/tts_cancel": {},
        }
    )
    client = TtsClient(bus, wait_ms=10)
    chunks = client.synthesize_stream("hello", presegmented=True)
    assert bus.calls[0][1]["presegmented"] is True
    assert next(chunks) == b"pcm"
    client.cancel()
    assert any(call[0] == "model/tts_cancel" for call in bus.calls)
    chunks.close()


def test_tts_client_rejects_non_contiguous_sequence():
    bus = FakeBus(
        {
            "model/tts_synthesize": {"accepted": True},
            "model/tts_next": {
                "ready": True,
                "seq": 2,
                "pcm_b64": base64.b64encode(b"pcm").decode(),
                "done": False,
            },
        }
    )
    chunks = TtsClient(bus, wait_ms=10).synthesize_stream("hello")

    with pytest.raises(RuntimeError, match="tts_sequence_gap"):
        next(chunks)


def test_remote_registry_uses_async_operation_services():
    bus = FakeBus(
        {
            "models/operations/submit": {"operation_id": "op", "accepted": True},
            "models/operations/status": {"state": "queued"},
        }
    )
    registry = RemoteModelRegistry(bus)
    submitted = registry.submit_operation("load", "vlm", idempotency_key="key")
    assert submitted["operation_id"] == "op"
    assert registry.operation_status("op")["state"] == "queued"


def test_remote_registry_controls_only_local_chat_through_dedicated_service():
    bus = FakeBus(
        {"models/local-chat/control": {"operation_id": "op", "accepted": True}}
    )
    registry = RemoteModelRegistry(bus, timeout_ms=321)

    result = registry.set_local_chat_enabled(
        False,
        idempotency_key="toggle",
        reason="user_request",
    )

    assert result == {"operation_id": "op", "accepted": True}
    assert bus.calls == [
        (
            "models/local-chat/control",
            {
                "enabled": False,
                "idempotency_key": "toggle",
                "reason": "user_request",
            },
            321,
        )
    ]


def test_memory_lookup_reserves_time_for_cloud_reply():
    from yuki.memory.embedding import MemoryEmbeddingIndexer

    bus = FakeBus({"model/embed": BusTimeoutError("busy")})
    provider = EmbeddingClient(bus)
    indexer = MemoryEmbeddingIndexer(None, provider)
    with pytest.raises(BusTimeoutError):
        indexer.search("query", top_k=1)
    with pytest.raises(BusTimeoutError):
        provider.embed(["index"])
    assert [call[2] for call in bus.calls] == [1500, 15000]
    query, index = [call[1]["deadline_monotonic_s"] for call in bus.calls]
    assert index - query == pytest.approx(13.5, abs=0.1)


def test_vlm_question_respects_workflow_deadline():
    bus = FakeBus()
    client = VlmClient(bus)
    deadline = time.monotonic() + 1.0
    client.understand_for_question(b"image", "?", deadline=deadline)
    _, payload, timeout_ms = bus.calls[0]
    assert 0 < timeout_ms <= 1000
    assert payload["deadline_monotonic_s"] <= deadline
    result = client.understand_for_question(b"image", "?", deadline=0)
    assert result["reason"] == "inference_deadline_exceeded"
    assert len(bus.calls) == 1
