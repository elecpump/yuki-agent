import threading

from yuki.app.main import YukiApp
from yuki.cognition.assembly import COGNITION_CHAT_SERVICE, CognitionAssembler
from yuki.cognition.l2.chat import ChatReply
from yuki.config import Config
from yuki.health import HealthStatus
from yuki.runtime_bus import LocalRuntimeBus
from yuki.shutdown import ShutdownManager


class FakeHub:
    def __init__(self):
        self.closed = False

    def health_snapshot(self):
        return {"healthy": True}

    def close(self):
        self.closed = True


def test_chat_available_during_vad_warmup(tmp_path, monkeypatch):
    gateway_started = threading.Event()
    loading = threading.Event()
    release = threading.Event()
    screen_started = threading.Event()

    class Gateway:
        start = staticmethod(gateway_started.set)
        stop = staticmethod(gateway_started.clear)

    def load_vad(self):
        assert gateway_started.is_set()
        loading.set()
        release.wait(5)
        raise RuntimeError("offline")

    prompts = []

    class ChatClient:
        def chat(self, messages, **kwargs):
            prompts.append(messages[0]["content"])
            return ChatReply("你好呀。")

    monkeypatch.setattr(CognitionAssembler, "_build_cloud_client", lambda _: ChatClient())
    monkeypatch.setattr("yuki.cognition.vad.FsmnVadBackend.load", load_vad)
    config = Config(
        gateway={"enabled": True},
        extensions={"state_file": str(tmp_path / "skills.json")},
        memory={"db_path": str(tmp_path / "memory.db")},
        persona={"snapshots_path": str(tmp_path / "persona.json")},
        soul={"path": str(tmp_path / "soul.json")},
        cloud={"enabled": True},
    )
    app = YukiApp(config, hub=FakeHub(), remote_bus=FakeRemoteBus(), gateway=Gateway())
    app.agents = [agent for agent in app.agents if agent.name == "cognition"]
    app.startup.defer("ocr", screen_started.set)
    try:
        app.setup()
        assert loading.wait(1)
        assert app.startup.snapshot() == {"vad": "loading", "ocr": "queued"}
        reply = app.local_bus.request(COGNITION_CHAT_SERVICE, {"text": "你好"})
        assert reply["text"] == "你好呀。"
        app.local_bus.request("skills/manage", {"name": "reading", "enabled": True})
        app.local_bus.request(COGNITION_CHAT_SERVICE, {"text": "/reading 一段原文"})
        assert "用一个具体例子" in prompts[-1]
        assert not screen_started.is_set()
        release.set()
        assert screen_started.wait(1)
        assert app.health.collect()["components"]["startup"]["detail"]["vad"] == "failed"
    finally:
        release.set()
        app.close()


class FakeRemoteBus:
    def __init__(self):
        self.services = {}
        self.closed = False
        self.error_count = 0
        self.dropped_count = 0

    def respond(self, service, handler, *, lane="work"):
        self.services[service] = handler

    def publish(self, topic, payload, *, trace_id=None):
        pass

    def bus_health(self):
        return {"healthy": True}

    def close(self):
        self.closed = True


class FakeAgent:
    def __init__(self, name, shutdown, events):
        self.name = name
        self.shutdown = shutdown
        self.events = events

    def setup(self):
        self.events.append(f"setup:{self.name}")

    def loop(self):
        self.events.append(f"loop:{self.name}")
        self.shutdown.wait(1.0)

    def teardown(self):
        self.events.append(f"teardown:{self.name}")

    def health_components(self):
        return {"component": lambda: HealthStatus(True)}


def test_app_coordinates_shared_agents_and_reverse_teardown():
    events = []
    shutdown = ShutdownManager()
    local = LocalRuntimeBus()
    remote = FakeRemoteBus()
    agents = [FakeAgent(name, shutdown, events) for name in ("a", "b", "c")]
    app = YukiApp(
        Config(),
        hub=FakeHub(),
        remote_bus=remote,
        local_bus=local,
        shutdown=shutdown,
        agents=agents,
    )

    app.setup()
    app.close()

    assert events[:3] == ["setup:a", "setup:b", "setup:c"]
    assert events[-3:] == ["teardown:c", "teardown:b", "teardown:a"]
    assert "health/yuki" in remote.services
    assert remote.closed is True


def test_app_injects_cognition_local_model_control_into_gateway(monkeypatch):
    events = []
    shutdown = ShutdownManager()
    local = LocalRuntimeBus()
    remote = FakeRemoteBus()
    cognition = FakeAgent("cognition", shutdown, events)
    cognition.local_model_control = object()
    created = []

    class FakeGateway:
        def __init__(self, config, **kwargs):
            del config
            created.append(kwargs)

        def start(self):
            events.append("gateway:start")

        def stop(self):
            events.append("gateway:stop")

    monkeypatch.setattr("yuki.app.main.GatewayServer", FakeGateway)
    app = YukiApp(
        Config(gateway={"enabled": True}),
        hub=FakeHub(),
        remote_bus=remote,
        local_bus=local,
        shutdown=shutdown,
        agents=[cognition],
    )

    app.setup()
    app.close()

    assert created[0]["local_model_control"] is cognition.local_model_control
