import json

import pytest

from yuki.cognition.assembly import (
    COGNITION_HISTORY_TURNS_SERVICE,
    COGNITION_VOICE_CANCEL_SERVICE,
    COGNITION_VOICE_START_SERVICE,
    COGNITION_VOICE_STATUS_SERVICE,
    COGNITION_VOICE_TOGGLE_SERVICE,
    CognitionAssembler,
    CognitionRuntime,
)
from yuki.cognition.brain.hub import COGNITION_AWAKE_SERVICE
from yuki.cognition.brain.soul import SoulStore
from yuki.cognition.context.store import ThreadTurnStore
from yuki.cognition.l2.chat import ChatReply
from yuki.config import Config
from yuki.functions.service import FUNCTIONS_CALL_SERVICE
from yuki.memory.manager import MemoryManager
from yuki.memory.service import MEMORY_SERVICES
from yuki.memory.store import MemoryStore
from yuki.model_client import RemoteModelRegistry, VlmClient
from yuki.topics import Topics

from tests.fakes import FakeBus


class FakePipeline:
    def __init__(self):
        self.warmups = 0
        self.stt_warmups = 0
        self.voice = {"state": "idle", "session_id": None, "active": False}
        self.awake_payloads = []

    @property
    def frame_client(self):
        return getattr(self, "_frame_client", None)

    @property
    def vlm(self):
        return getattr(self, "_vlm", None)

    @property
    def stt(self):
        return getattr(self, "_stt", None)

    @property
    def speech_buffer(self):
        return getattr(self, "_speech_buffer", None)

    def warmup_vlm(self):
        self.warmups += 1

    def warmup_stt(self):
        self.stt_warmups += 1

    def voice_status(self):
        return dict(self.voice)

    def on_awake(self, topic, payload):
        self.awake_payloads.append((topic, dict(payload)))
        self.voice = {"state": "listening", "session_id": 1, "active": True}

    def cancel_voice(self):
        self.voice = {"state": "idle", "session_id": None, "active": False}
        return dict(self.voice)


def test_cognition_runtime_does_not_invent_chat_session_id():
    class Hub:
        def handle_chat_request(self, payload):
            return payload

    runtime = object.__new__(CognitionRuntime)
    runtime.hub = Hub()

    assert runtime.handle_chat_request({"text": "你好"}) == {
        "text": "你好",
        "task_id": "",
    }


def test_cognition_runtime_starts_and_cancels_frontend_voice_session():
    pipeline = FakePipeline()
    runtime = object.__new__(CognitionRuntime)
    runtime.pipeline = pipeline
    runtime.voice_available = True

    started = runtime.handle_voice_start({"source": "untrusted"})
    assert started == {"available": True, "state": "listening", "session_id": 1, "active": True}
    assert pipeline.awake_payloads[0][0] == Topics.AWAKE
    assert pipeline.awake_payloads[0][1]["source"] == "frontend"

    assert runtime.handle_voice_cancel({}) == {
        "available": True,
        "state": "idle",
        "session_id": None,
        "active": False,
    }


def test_cognition_runtime_reports_voice_unavailable_when_stt_is_disabled():
    pipeline = FakePipeline()
    runtime = object.__new__(CognitionRuntime)
    runtime.pipeline = pipeline
    runtime.voice_available = False

    assert runtime.handle_voice_start({}) == {
        "available": False,
        "state": "idle",
        "session_id": None,
        "active": False,
    }
    assert pipeline.awake_payloads == []


def test_cognition_runtime_toggles_voice_from_current_state():
    pipeline = FakePipeline()
    runtime = object.__new__(CognitionRuntime)
    runtime.pipeline = pipeline
    runtime.voice_available = True

    assert runtime.handle_voice_toggle({})["state"] == "listening"
    assert runtime.handle_voice_toggle({})["state"] == "idle"


def test_cognition_runtime_toggle_does_not_start_when_voice_is_unavailable():
    pipeline = FakePipeline()
    runtime = object.__new__(CognitionRuntime)
    runtime.pipeline = pipeline
    runtime.voice_available = False

    assert runtime.handle_voice_toggle({}) == {
        "available": False,
        "state": "idle",
        "session_id": None,
        "active": False,
    }
    assert pipeline.awake_payloads == []


def test_cognition_runtime_toggle_does_not_interrupt_tts():
    pipeline = FakePipeline()
    pipeline.voice = {"state": "tts", "session_id": None, "active": False}
    runtime = object.__new__(CognitionRuntime)
    runtime.pipeline = pipeline
    runtime.voice_available = True

    assert runtime.handle_voice_toggle({})["state"] == "tts"
    assert pipeline.awake_payloads == []


def test_cognition_assembler_builds_runtime_and_registers_services(tmp_path):
    bus = FakeBus()
    pipeline = FakePipeline()
    memory = MemoryManager(MemoryStore(tmp_path / "mem.db"))

    runtime = CognitionAssembler(
        Config(persona={"snapshots_path": str(tmp_path / "persona.json")}),
        bus,
        pipeline=pipeline,
        memory=memory,
        model_registry=RemoteModelRegistry(bus),
    ).assemble()

    try:
        assert runtime.pipeline is pipeline
        assert runtime.memory is memory
        assert runtime.model_registry is not None
        assert runtime.local_model_control is not None
        assert runtime.hub is not None
        assert runtime.context is not None
        assert runtime.persona_store is not None
        assert runtime.persona_refresh is not None
        assert pipeline.warmups == 0
        assert pipeline.stt_warmups == 1
        assert all(service in bus.services for service in MEMORY_SERVICES)
        assert FUNCTIONS_CALL_SERVICE in bus.services
        assert COGNITION_AWAKE_SERVICE in bus.services
        assert COGNITION_VOICE_START_SERVICE in bus.services
        assert COGNITION_VOICE_CANCEL_SERVICE in bus.services
        assert COGNITION_VOICE_STATUS_SERVICE in bus.services
        assert COGNITION_VOICE_TOGGLE_SERVICE in bus.services
        assert COGNITION_HISTORY_TURNS_SERVICE in bus.services
        assert Topics.USER_UTTERANCE in bus.subscriptions
        assert Topics.SITUATION_UPDATE in bus.subscriptions
        names = runtime.registry.names()
        assert "window.info" in names
        assert "screen.capture" in names
        assert "text.extract" in names
        assert "vision.understand" in names
        assert "screen.elements" not in names
        assert "perception.deep_understand_screen" not in names
    finally:
        runtime.local_model_control.close()
        runtime.context.close()
        memory.close()


def test_assembler_exposes_configured_screen_elements_using_latest_frame(tmp_path, monkeypatch):
    model_path = str(tmp_path / "icon_detect.pt")
    frame = {"frame_id": 42, "hwnd": 5, "ts": 3.0, "png": "screenshot"}
    elements = [{"bbox": [0, 0, 10, 20], "confidence": 0.95}]

    class FrameClient:
        def get_latest(self):
            return frame

    class FakeScreenElements:
        def __init__(self, config, *, startup=None):
            assert config.model_path == model_path

        def extract(self, captured_frame):
            assert captured_frame == frame
            return {"frame_id": captured_frame["frame_id"], "elements": elements}

    monkeypatch.setattr("yuki.cognition.assembly.ScreenElements", FakeScreenElements)
    config = Config(
        omniparser={"enabled": True, "model_path": model_path},
        cloud={"enabled": False},
        persona={"snapshots_path": str(tmp_path / "persona.json")},
        soul={"path": str(tmp_path / "soul.json")},
        stt={"warmup": False},
    )
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "mem.db"))
    runtime = CognitionAssembler(
        config, bus, frame_client=FrameClient(), memory=memory,
    ).assemble()
    try:
        result = bus.request(FUNCTIONS_CALL_SERVICE, {"name": "screen.elements"})
        assert result["result"] == {"frame_id": 42, "elements": elements}
    finally:
        runtime.pipeline.close()
        runtime.context.close()
        memory.close()


def test_assembler_disables_vlm_tool_without_requesting_frame_or_model(tmp_path):
    def unexpected_request(_payload):
        pytest.fail("disabled VLM must not request a screenshot or invoke the model")

    config = Config(
        vlm={"enabled": False, "background_enabled": True},
        cloud={"enabled": False},
        persona={"snapshots_path": str(tmp_path / "persona.json")},
        soul={"path": str(tmp_path / "soul.json")},
        stt={"warmup": False},
    )
    bus = FakeBus()
    bus.respond("frame", unexpected_request)
    bus.respond("model/vlm_understand_question", unexpected_request)
    memory = MemoryManager(MemoryStore(tmp_path / "mem.db"))
    runtime = CognitionAssembler(config, bus, vlm=VlmClient(bus), memory=memory).assemble()
    try:
        result = bus.request(FUNCTIONS_CALL_SERVICE, {
            "name": "vision.understand", "arguments": {"question": "图表趋势是什么？"},
        })
        assert result["result"] == {"topic": "", "degraded": True, "reason": "vlm_disabled"}
    finally:
        runtime.pipeline.close()
        runtime.context.close()
        memory.close()


def test_cloud_missing_api_key_skips_cloud_components(tmp_path, monkeypatch):
    monkeypatch.delenv("YUKI_CLOUD_API_KEY", raising=False)
    bus = FakeBus()
    pipeline = FakePipeline()
    runtime = CognitionAssembler(
        Config(
            cloud={"enabled": True},
            memory={"db_path": str(tmp_path / "mem.db")},
            persona={"snapshots_path": str(tmp_path / "persona.json")},
        ),
        bus,
        pipeline=pipeline,
    ).assemble()
    try:
        assert runtime.bridge is None
        assert runtime.thread_maintenance_scheduler is None
    finally:
        runtime.context.close()
        runtime.memory.close()


@pytest.mark.parametrize(
    ("persona_name", "enabled", "has_examples"),
    [("yuki", True, True), ("yuki", False, False), ("another_persona", True, False)],
)
def test_assembled_cloud_dialogue_uses_companion_voice_alongside_saved_soul(
    tmp_path, monkeypatch, persona_name, enabled, has_examples
):
    class RecordingChatClient:
        def chat(self, messages, **kwargs):
            self.system_prompt = messages[0]["content"]
            return ChatReply("行，那你接着说。")

    client = RecordingChatClient()
    monkeypatch.setattr(CognitionAssembler, "_build_cloud_client", lambda _: client)
    config = Config(
        persona_name=persona_name,
        persona={
            "snapshots_path": str(tmp_path / "persona.json"),
            "companion_voice_enabled": enabled,
        },
        soul={"path": str(tmp_path / "soul.json")},
        memory={"db_path": str(tmp_path / "mem.db"), "vector_enabled": False},
    )
    saved_soul = SoulStore(config.soul.path, persona_name)
    saved_soul.ensure()
    saved_soul.set_personality_description("已有的人格描述")
    runtime = CognitionAssembler(config, FakeBus(), pipeline=FakePipeline()).assemble()

    try:
        assert runtime.bridge.generate("我回来了，刚才说到哪？") == "行，那你接着说。"
        assert client.system_prompt.startswith("已有的人格描述")
        assert ("【虚构的对话示例】" in client.system_prompt) == has_examples
        assert runtime.soul_store.load_or_default()["personality_description"] == "已有的人格描述"
    finally:
        runtime.hub.close()
        runtime.context.close()
        runtime.memory.close()


def test_episode_cloud_request_filters_related_memories_from_topic_lookup(tmp_path, monkeypatch):
    database = tmp_path / "memory.db"
    memory = MemoryManager(MemoryStore(database))
    contents = ["tea public probe", "tea private probe", "tea restricted probe"]
    memory_ids = [
        memory.write("preference", content, sensitivity=sensitivity, metadata={"probe": "internal"})
        for sensitivity, content in enumerate(contents)
    ]
    thread = ThreadTurnStore(database, episode_idle_s=10)
    try:
        thread.add_user("tea", at=100.0)
        assert thread.close_idle_episode(at=120.0) is not None
    finally:
        thread.close()

    requests = []

    def capture_request(_url, _headers, payload, _timeout):
        requests.append(json.loads(payload["messages"][-1]["content"].splitlines()[1]))
        return {"choices": [{"message": {"content": '{"candidates": []}'}}]}

    monkeypatch.setenv("YUKI_CLOUD_API_KEY", "test-key")
    monkeypatch.setattr("yuki.cognition.l2.client._default_post", capture_request)
    runtime = CognitionAssembler(
        Config(
            cloud={"enabled": True},
            persona={"snapshots_path": str(tmp_path / "persona.json"), "enable_llm_refine": False},
            soul={
                "path": str(tmp_path / "soul.json"),
                "cooldown_state_path": str(tmp_path / "cooldown.json"),
                "snapshots_dir": str(tmp_path / "snapshots"),
            },
        ),
        FakeBus(),
        pipeline=FakePipeline(),
        memory=memory,
    ).assemble()

    scheduler = runtime.thread_maintenance_scheduler
    try:
        assert scheduler.tick() is True
        assert requests[0]["related_active_memories"] == [
            {
                "id": memory_ids[0],
                "memory_type": "preference",
                "content": contents[0],
                "revision": 1,
            }
        ]
    finally:
        scheduler.close()
        runtime.context.close()
        memory.close()


def test_cognition_assembler_uses_persistent_thread_store(tmp_path):
    bus = FakeBus()
    pipeline = FakePipeline()
    db_path = tmp_path / "mem.db"
    config = Config(
        memory={"db_path": str(db_path)},
        thread={"segment_max_turns": 3, "episode_idle_s": 10},
        persona={"snapshots_path": str(tmp_path / "persona.json")},
    )
    runtime = CognitionAssembler(config, bus, pipeline=pipeline).assemble()

    try:
        assert isinstance(runtime.context._store, ThreadTurnStore)
        runtime.handle_chat_request({"text": "需要持久化"})
    finally:
        runtime.context.close()
        runtime.memory.close()

    reopened = ThreadTurnStore(db_path)
    try:
        assert any(turn["content"] == "需要持久化" for turn in reopened.items())
    finally:
        reopened.close()


def test_cognition_assembler_wires_vector_memory_from_config(tmp_path):
    bus = FakeBus()
    pipeline = FakePipeline()

    runtime = CognitionAssembler(
        Config(
            memory={
                "db_path": str(tmp_path / "mem.db"),
                "vector_enabled": True,
                "embedding_dimension": 64,
            },
            persona={"snapshots_path": str(tmp_path / "persona.json")},
        ),
        bus,
        pipeline=pipeline,
    ).assemble()

    try:
        assert runtime.memory._vector_enabled is True
        assert runtime.memory._embedding_indexer._cache_manager is runtime.cache_manager
        memory_id = runtime.memory.write("preference", "assembler vector memory")
        assert runtime.memory._store.embeddings_count() == 1
        assert runtime.memory.query("asembler", top_k=1)[0]["id"] == memory_id
    finally:
        runtime.context.close()
        runtime.memory.close()


def test_cognition_assembler_builds_speech_buffer_from_config(tmp_path):
    bus = FakeBus()
    assembler = CognitionAssembler(
        Config(
            stt={
                "enabled": False,
                "device": "cuda:0",
                "vad": {
                    "model": "fsmn-local",
                    "vad_interval_ms": 200,
                    "end_silence_ms": 600,
                    "max_utterance_s": 3.0,
                },
            },
            persona={"snapshots_path": str(tmp_path / "persona.json")},
        ),
        bus,
    )

    speech_buffer = assembler._build_speech_buffer()

    assert speech_buffer._vad._model_id == "fsmn-local"
    assert speech_buffer._vad._device == "cuda:0"
    assert speech_buffer._vad._gate.disabled() is True
    assert speech_buffer._vad_interval_samples == 3200
    assert speech_buffer._end_silence_ms == 600
    assert speech_buffer._max_samples == 48000
