import threading
import time

from yuki.bus import BusHub, BusNode


def _hub_node(port):
    hub = BusHub(base_port=port, hwm=10)
    node = BusNode(base_port=port, hwm=10)
    return hub, node


def _wait_sub(t=0.1):
    time.sleep(t)


def test_dealer_wakes_for_concurrent_responses_and_closes():
    from concurrent.futures import ThreadPoolExecutor

    hub, node = _hub_node(6024)
    try:
        node.respond("echo", lambda payload: payload)
        _wait_sub()
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda i: node.request("echo", {"i": i}), range(40)))
        assert results == [{"i": i} for i in range(40)]
        assert node.error_count == node.dropped_count == 0
    finally:
        node.close()
        hub.close()
    assert node._wake_read.fileno() == node._wake_write.fileno() == -1


def test_publish_subscribe_roundtrip():
    hub, node = _hub_node(6001)
    received = threading.Event()
    got = {}

    def on_event(topic, payload):
        got["topic"] = topic
        got["payload"] = payload
        received.set()

    node.subscribe("event/", on_event)
    _wait_sub()
    node.publish("event/awake", {"source": "hotkey"})
    assert received.wait(timeout=2.0)
    assert got["topic"] == "event/awake"
    assert got["payload"] == {"source": "hotkey"}
    hub.close()
    node.close()


def test_subscribe_filters_by_prefix():
    hub, node = _hub_node(6002)
    hits = []

    def on_awake(topic, payload):
        hits.append(payload)

    node.subscribe("event/awake", on_awake)
    _wait_sub()
    node.publish("event/reply", {"text": "hi"})
    node.publish("event/awake", {"source": "hotkey"})
    deadline = time.time() + 2.0
    while not hits and time.time() < deadline:
        time.sleep(0.05)
    assert hits == [{"source": "hotkey"}]
    hub.close()
    node.close()


def test_paused_subscriptions_apply_after_resume():
    hub, node = _hub_node(6003)
    hits = []

    def on_event(topic, payload):
        hits.append(payload)

    node.pause_subscriptions()
    node.subscribe("event/", on_event)
    _wait_sub(0.15)
    node.publish("event/awake", {"n": 1})
    time.sleep(0.15)
    assert hits == []

    node.resume_subscriptions()
    _wait_sub(0.15)
    node.publish("event/awake", {"n": 2})
    deadline = time.time() + 2.0
    while not hits and time.time() < deadline:
        time.sleep(0.05)
    assert hits == [{"n": 2}]
    hub.close()
    node.close()

def test_embedding_responder_is_independent_of_busy_work_lane():
    from concurrent.futures import ThreadPoolExecutor

    hub = BusHub(base_port=6016)
    node = BusNode(base_port=6016, work_workers=1)
    started = threading.Event()
    release = threading.Event()

    def busy(payload):
        started.set()
        release.wait(4)
        return {}

    try:
        node.respond("busy", busy)
        node.respond("model/embed", lambda payload: {"ok": True}, lane="embedding")
        _wait_sub()
        with ThreadPoolExecutor(max_workers=1) as pool:
            blocked = pool.submit(node.request, "busy", {}, timeout_ms=5000)
            try:
                assert started.wait(2)
                assert node.request("model/embed", {}, timeout_ms=1000) == {"ok": True}
                assert not blocked.done()
            finally:
                release.set()
            blocked.result()
    finally:
        node.close()
        hub.close()
