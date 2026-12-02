import base64
import time

import numpy as np

from yuki.bus_bridge import BusCompatibilityBridge, WireCodec
from yuki.runtime_bus import LocalRuntimeBus
from yuki.topics import Topics


class FakeRemoteBus:
    def __init__(self):
        self.services = {}
        self.events = []
        self.requests = []

    @property
    def error_count(self):
        return 0

    def respond(self, service, handler, *, lane="work"):
        self.services[service] = handler

    def publish(self, topic, payload, *, trace_id=None):
        self.events.append((topic, payload, trace_id))

    def request(self, service, payload, timeout_ms=2000):
        self.requests.append((service, payload, timeout_ms))
        return self.services[service](payload)

    def subscribe(self, prefix, handler):
        self.subscription = (prefix, handler)

    def pause_subscriptions(self):
        pass

    def resume_subscriptions(self):
        pass

    def bus_health(self):
        return {"healthy": True}

    def close(self):
        pass


def test_wire_codec_converts_native_audio_at_boundary():
    codec = WireCodec()
    samples = np.asarray([0.5, -0.5], dtype=np.float32)
    encoded = codec.encode_event(Topics.MIC, {"samples": samples, "sample_rate": 16000})
    assert "samples" not in encoded
    assert base64.b64decode(encoded["pcm"]) == samples.tobytes()
    decoded = codec.decode_event(Topics.MIC, encoded)
    assert decoded["samples"].tolist() == samples.tolist()
    assert decoded["samples"].flags.writeable is False


def test_bridge_proxies_services_and_mirrors_events():
    local = LocalRuntimeBus()
    remote = FakeRemoteBus()
    local.respond("echo", lambda payload: {"value": payload["value"]})
    bridge = BusCompatibilityBridge(local, remote, mirror_topic_prefixes=["event/"])
    bridge.start()
    try:
        assert remote.services["echo"]({"value": 3}) == {"value": 3}
        local.publish(Topics.CHAT_DELTA, {"request_id": "test", "text": "provisional"})
        local.publish(Topics.ASR_PARTIAL, {"session_id": 1, "text": "unconfirmed"})
        local.publish("event/test", {"ok": True})
        deadline = time.monotonic() + 1.0
        while not remote.events and time.monotonic() < deadline:
            time.sleep(0.01)
        assert remote.events == [("event/test", {"ok": True}, None)]
    finally:
        bridge.close()
        local.close()


def test_bridge_preserves_trace_id_and_proxies_services_registered_after_start():
    local = LocalRuntimeBus()
    remote = FakeRemoteBus()
    bridge = BusCompatibilityBridge(local, remote, mirror_topic_prefixes=["event/"])
    bridge.start()
    try:
        local.respond("late", lambda payload: {"value": payload["value"]})
        assert remote.services["late"]({"value": 3}) == {"value": 3}

        local.publish("event/test", {"ok": True}, trace_id="trace-bridge")
        deadline = time.monotonic() + 1.0
        while not remote.events and time.monotonic() < deadline:
            time.sleep(0.01)
        assert remote.events == [("event/test", {"ok": True}, "trace-bridge")]
    finally:
        bridge.close()
        local.close()
