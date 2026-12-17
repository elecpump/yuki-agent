import asyncio
import sqlite3
import sys
import threading
import time
from contextlib import closing
from types import SimpleNamespace

import numpy as np
import pytest

fastapi_testclient = pytest.importorskip("fastapi.testclient")
TestClient = fastapi_testclient.TestClient

from yuki import runtime_bus
from yuki.bus import BUS_HEALTH_SERVICE, BusError, BusTimeoutError
from yuki.bus_server.ws_channels import WsChannelSpec
from yuki.bus_server.gateway import (
    COGNITION_CHAT_SERVICE,
    ChatTaskStore,
    GatewayRuntime,
    create_gateway_app,
)
from yuki.cognition.assembly import (
    COGNITION_HISTORY_TURNS_SERVICE,
    COGNITION_VOICE_CANCEL_SERVICE,
    COGNITION_VOICE_START_SERVICE,
    COGNITION_VOICE_STATUS_SERVICE,
    COGNITION_VOICE_TOGGLE_SERVICE,
    CognitionAssembler,
    CognitionRuntime,
)
from yuki.config import Config
from yuki.cognition.local_model_control import LocalModelControlError
from yuki.cognition.pipeline import PerceptionPipeline
from yuki.topics import Topics

from tests.fakes import FakeBus


def _client(config=None, bus=None, local_model_control=None):
    runtime = GatewayRuntime(
        config or Config(),
        bus or FakeBus(),
        local_model_control=local_model_control,
    )
    return runtime, TestClient(create_gateway_app(runtime))


def test_skill_management_and_command_redaction(tmp_path):
    from yuki.extensions.skills import Skills
    from yuki.functions.registry import FunctionRegistry

    config = Config(extensions={
        "state_file": str(tmp_path / "overrides.json"),
        "servers": {"demo": {"command": "private-command", "tools": []}},
    })
    bus = FakeBus()
    Skills(config.extensions, FunctionRegistry(), bus)
    _, client = _client(config=config, bus=bus)
    with client:
        assert "private-command" not in client.get("/api/config").text
        assert client.get("/api/skills").json()["skills"]
        result = client.put("/api/skills", json={"name": "reading", "enabled": True})
        assert any(s["enabled"] and s["name"] == "reading" for s in result.json()["skills"])
        assert client.put("/api/skills", json={"name": "unknown"}).status_code == 400


def test_gateway_health_aggregates_hub_and_heartbeats():
    bus = FakeBus()
    bus.respond(BUS_HEALTH_SERVICE, lambda payload: {"healthy": True, "process": "bus_server"})
    runtime, client = _client(bus=bus)

    with client:
        runtime.on_heartbeat(
            Topics.HEARTBEAT,
            {"process": "perception", "healthy": True, "ts": time.time()},
        )
        response = client.get("/api/health")

    assert response.status_code == 200
    body = response.json()
    assert body["hub"]["healthy"] is True
    assert body["gateway"]["started"] is True
    assert body["processes"]["perception"]["healthy"] is True
    assert body["processes"]["perception"]["fresh"] is True
    assert body["processes"]["perception"]["last_seen_age_s"] >= 0
    assert "health/gateway" in bus.services


def test_gateway_subscribes_heartbeats_on_wire_bus():
    # 进程心跳发布在 wire bus（main 的 HealthReporter 用 remote_bus、model_worker
    # 用自己的 BusNode）；local bus 无心跳发布者。gateway 必须双 bus 订阅，
    # 否则 /api/health 的 processes 恒为空、健康面板看不到进程卡。
    local = FakeBus()
    wire = FakeBus()
    runtime = GatewayRuntime(Config(), local, wire_bus=wire)
    runtime.start()

    wire_handlers = wire.subscriptions.get(Topics.HEARTBEAT, [])
    assert wire_handlers, "wire bus must receive process heartbeats"
    wire_handlers[0](
        Topics.HEARTBEAT,
        {"process": "model_worker", "healthy": True, "ts": time.time()},
    )

    snapshot = runtime.health_snapshot()
    assert snapshot["processes"]["model_worker"]["healthy"] is True
    assert snapshot["processes"]["model_worker"]["fresh"] is True
    assert local.subscriptions.get(Topics.HEARTBEAT)


def test_gateway_health_prefers_in_process_hub_snapshot():
    class Hub:
        def health_snapshot(self):
            return {"healthy": True, "process": "bus_server", "source": "in-process"}

    bus = FakeBus()
    bus.respond(
        BUS_HEALTH_SERVICE,
        lambda payload: pytest.fail("local service bus must not query remote hub health"),
    )
    runtime = GatewayRuntime(Config(), bus, hub=Hub())

    snapshot = runtime.health_snapshot()

    assert snapshot["hub"] == {
        "healthy": True,
        "process": "bus_server",
        "source": "in-process",
    }


def test_gateway_desktop_frontend_health_contract_and_windows_cors():
    bus = FakeBus()
    bus.respond(
        BUS_HEALTH_SERVICE,
        lambda payload: {
            "healthy": True,
            "process": "bus_server",
            "components": {"proxy": {"ok": True, "last_forwarded_s": 0.5}},
        },
    )
    runtime, client = _client(bus=bus)

    with client:
        runtime.on_heartbeat(
            Topics.HEARTBEAT,
            {
                "process": "yuki",
                "ts": time.time(),
                "healthy": True,
                "components": {"cognition.brain": {"ok": True, "detail": {}}},
            },
        )
        preflight = client.options(
            "/api/health",
            headers={
                "Origin": "http://tauri.localhost",
                "Access-Control-Request-Method": "GET",
            },
        )
        with client.websocket_connect("/ws/status") as ws:
            initial = ws.receive_json()

    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == "http://tauri.localhost"
    assert initial["type"] == "health"
    assert initial["data"]["gateway"]["healthy"] is True
    assert initial["data"]["hub"]["components"]["proxy"]["ok"] is True
    assert initial["data"]["processes"]["yuki"]["fresh"] is True
    assert initial["data"]["processes"]["yuki"]["last_seen_age_s"] >= 0


def test_gateway_exposes_fixed_voice_control_endpoints():
    bus = FakeBus()
    idle = {"available": True, "state": "idle", "session_id": None, "active": False}
    listening = {"available": True, "state": "listening", "session_id": 1, "active": True}
    bus.respond(COGNITION_VOICE_STATUS_SERVICE, lambda payload: idle)
    bus.respond(COGNITION_VOICE_START_SERVICE, lambda payload: listening)
    bus.respond(COGNITION_VOICE_CANCEL_SERVICE, lambda payload: idle)
    _, client = _client(bus=bus)

    with client:
        assert client.get("/api/voice").json() == {**idle, "hotkey": None}
        assert client.post("/api/voice/listen").json() == {**listening, "hotkey": None}
        assert client.delete("/api/voice/listen").json() == {**idle, "hotkey": None}


def test_gateway_stores_hotkey_registration_in_voice_snapshot():
    bus = FakeBus()
    idle = {"available": True, "state": "idle", "session_id": None, "active": False}
    bus.respond(COGNITION_VOICE_STATUS_SERVICE, lambda payload: idle)
    _, client = _client(bus=bus)

    with client:
        assert client.get("/api/voice").json()["hotkey"] is None
        response = client.post(
            "/api/voice/hotkey",
            json={"registered": False, "error": "shortcut occupied"},
        )
        snapshot = client.get("/api/voice").json()

    assert response.status_code == 200
    assert snapshot["hotkey"] == {
        "registered": False,
        "error": "shortcut occupied",
    }


def test_voice_control_responses_preserve_hotkey_registration():
    bus = FakeBus()
    listening = {"available": True, "state": "listening", "session_id": 3, "active": True}
    bus.respond(COGNITION_VOICE_START_SERVICE, lambda payload: listening)
    _, client = _client(bus=bus)

    with client:
        client.post("/api/voice/hotkey", json={"registered": True})
        response = client.post("/api/voice/listen")

    assert response.json()["hotkey"] == {"registered": True, "error": ""}


def test_gateway_forwards_voice_toggle_to_cognition():
    bus = FakeBus()
    listening = {"available": True, "state": "listening", "session_id": 9, "active": True}
    bus.respond(COGNITION_VOICE_TOGGLE_SERVICE, lambda payload: listening)
    _, client = _client(bus=bus)

    with client:
        response = client.post("/api/voice/toggle")

    assert response.status_code == 200
    assert response.json() == {**listening, "hotkey": None}


def test_first_voice_toggle_does_not_load_vad_inside_the_request(monkeypatch, tmp_path):
    clock = 0.0

    def load_vad(**kwargs):
        nonlocal clock
        clock += 3.0
        return SimpleNamespace(generate=lambda **kwargs: [{"value": []}])

    monkeypatch.setitem(sys.modules, "funasr", SimpleNamespace(AutoModel=load_vad))
    monkeypatch.setattr(runtime_bus, "time", SimpleNamespace(monotonic=lambda: clock))
    config = Config(
        stt={"device": "cpu"},
        agent_loop={"desktop_checkpoint_path": str(tmp_path / "desktop.db")},
    )
    bus = runtime_bus.LocalRuntimeBus()
    pipeline = PerceptionPipeline(
        vlm=None,
        stt=None,
        frame_client=None,
        bus=bus,
        speech_buffer=CognitionAssembler(config, bus)._build_speech_buffer(),
        start_deep_timer=False,
        start_asr_watchdog=False,
    )
    runtime = object.__new__(CognitionRuntime)
    runtime.pipeline = pipeline
    bus.respond(COGNITION_VOICE_TOGGLE_SERVICE, runtime.handle_voice_toggle)
    _, client = _client(config, bus)

    try:
        frame = np.zeros(320, dtype=np.float32)
        for _ in range(60):
            pipeline.on_mic(Topics.MIC, {"samples": frame})
        with client:
            response = client.post("/api/voice/toggle")
        assert response.status_code == 200, response.json()
        assert response.json()["state"] == "listening"
        assert clock == 3.0
    finally:
        pipeline.close()
        bus.close()


def test_gateway_rejects_voice_toggle_when_stt_is_disabled():
    bus = FakeBus()
    unavailable = {"available": False, "state": "idle", "session_id": None, "active": False}
    bus.respond(COGNITION_VOICE_TOGGLE_SERVICE, lambda payload: unavailable)
    _, client = _client(bus=bus)

    with client:
        response = client.post("/api/voice/toggle")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "voice_unavailable"


@pytest.mark.parametrize(
    ("error", "status_code", "code"),
    [
        (BusError("offline"), 503, "voice_unavailable"),
        (BusTimeoutError("slow"), 504, "voice_timeout"),
    ],
)
def test_gateway_maps_voice_toggle_failures(error, status_code, code):
    bus = FakeBus()

    def fail(payload):
        raise error

    bus.respond(COGNITION_VOICE_TOGGLE_SERVICE, fail)
    _, client = _client(bus=bus)

    with client:
        response = client.post("/api/voice/toggle")

    assert response.status_code == status_code
    assert response.json()["error"]["code"] == code


def test_gateway_reads_recent_chat_history_with_bounded_limit():
    bus = FakeBus()
    requested = []

    def history(payload):
        requested.append(payload)
        return {"turns": [{"id": 2, "role": "agent", "source": "agent_reply", "content": "hi", "ts": 2.0}]}

    bus.respond(COGNITION_HISTORY_TURNS_SERVICE, history)
    _, client = _client(bus=bus)

    with client:
        response = client.get("/api/history/turns?limit=12")

    assert response.status_code == 200
    assert requested == [{"limit": 12}]
    assert response.json()["turns"][0]["id"] == 2


@pytest.mark.parametrize(
    ("error", "status_code", "code"),
    [
        (BusError("offline"), 503, "history_unavailable"),
        (BusTimeoutError("slow"), 504, "history_timeout"),
    ],
)
def test_gateway_maps_history_failures(error, status_code, code):
    bus = FakeBus()

    def fail(payload):
        raise error

    bus.respond(COGNITION_HISTORY_TURNS_SERVICE, fail)
    _, client = _client(bus=bus)

    with client:
        response = client.get("/api/history/turns")

    assert response.status_code == status_code
    assert response.json()["error"]["code"] == code


def test_gateway_rejects_out_of_range_history_limit():
    _, client = _client()

    with client:
        response = client.get("/api/history/turns?limit=51")

    assert response.status_code == 422


@pytest.mark.parametrize(
    ("error", "status_code", "code"),
    [
        (BusError("offline"), 503, "voice_unavailable"),
        (BusTimeoutError("slow"), 504, "voice_timeout"),
    ],
)
def test_gateway_maps_voice_bus_failures(error, status_code, code):
    bus = FakeBus()

    def fail(payload):
        raise error

    bus.respond(COGNITION_VOICE_START_SERVICE, fail)
    _, client = _client(bus=bus)

    with client:
        response = client.post("/api/voice/listen")

    assert response.status_code == status_code
    assert response.json()["error"]["code"] == code


def test_gateway_rejects_start_when_stt_is_disabled():
    bus = FakeBus()
    unavailable = {"available": False, "state": "idle", "session_id": None, "active": False}
    bus.respond(COGNITION_VOICE_START_SERVICE, lambda payload: unavailable)
    _, client = _client(bus=bus)

    with client:
        response = client.post("/api/voice/listen")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "voice_unavailable"


def test_gateway_health_marks_stale_or_invalid_heartbeats_not_fresh():
    runtime, _ = _client(config=Config(health={"heartbeat_interval_s": 5.0}))
    runtime.on_heartbeat(
        Topics.HEARTBEAT,
        {"process": "stale", "healthy": True, "ts": time.time() - 16.0},
    )
    runtime.on_heartbeat(
        Topics.HEARTBEAT,
        {"process": "missing-ts", "healthy": True},
    )

    snapshot = runtime.cached_health_snapshot()

    assert snapshot["processes"]["stale"]["fresh"] is False
    assert snapshot["processes"]["stale"]["last_seen_age_s"] >= 16.0
    assert snapshot["processes"]["missing-ts"]["fresh"] is False
    assert snapshot["processes"]["missing-ts"]["last_seen_age_s"] is None


def test_gateway_does_not_expose_memory_management_endpoints():
    runtime, client = _client(bus=FakeBus())

    with client:
        assert client.get("/api/memory").status_code == 404
        assert client.get("/api/memory/7").status_code == 404
        assert client.delete("/api/memory/7").status_code == 404

    assert runtime._started is False


@pytest.mark.parametrize(
    "request_mode,forwarded_mode",
    [({}, {}), ({"mode": "chat"}, {}), ({"mode": "desktop_analysis"}, {"mode": "desktop_analysis"})],
)
def test_gateway_chat_rest_uses_cognition_chat_rpc_and_stores_task(request_mode, forwarded_mode):
    bus = FakeBus()
    calls = []

    def chat(payload):
        calls.append(payload)
        return {"text": f"reply:{payload['text']}", "ts": 1.0, "spoke": True}

    bus.respond(COGNITION_CHAT_SERVICE, chat)
    _, client = _client(bus=bus)

    with client:
        response = client.post("/api/chat", json={"text": "你好", **request_mode})
        body = response.json()
        task = client.get(f"/api/chat/{body['task_id']}").json()

    assert response.status_code == 200
    assert calls == [{"text": "你好", "task_id": body["task_id"], **forwarded_mode}]
    assert body["status"] == "completed"
    assert body["result"]["text"] == "reply:你好"
    assert task == body
    assert not any(topic == Topics.REPLY for topic, _ in bus.published)


def _desktop_config(tmp_path):
    return Config(agent_loop={"desktop_checkpoint_path": str(tmp_path / "desktop-tasks.db")})


def _wait_for_desktop_task(client, url, status):
    deadline = time.monotonic() + 3
    while True:
        response = client.get(url)
        assert response.status_code == 200
        task = response.json()
        if task["status"] == status or time.monotonic() >= deadline:
            assert task["status"] == status
            return task
        time.sleep(0.01)


def test_gateway_returns_desktop_task_id_before_worker_finishes_and_resumes_idempotently(tmp_path):
    bus = FakeBus()
    calls = []
    started = threading.Event()
    release = threading.Event()
    reply = {"text": "桌面分析完成", "ts": 1.0, "spoke": True}

    def chat(payload):
        calls.append(payload)
        started.set()
        assert release.wait(timeout=3)
        return reply

    bus.respond(COGNITION_CHAT_SERVICE, chat)
    _, client = _client(config=_desktop_config(tmp_path), bus=bus)

    with client:
        try:
            created = client.post("/api/chat/desktop-tasks", json={"text": " 分析窗口 "})
            assert created.status_code == 202
            task_id = created.json()["task_id"]
            assert created.json() == {
                "task_id": task_id, "status": "pending", "result": None, "error": "",
            }
            assert started.wait(timeout=3)
            url = f"/api/chat/desktop-tasks/{task_id}"
            assert client.get(url).json()["status"] == "running"
            active = client.post(f"{url}/resume")
            assert active.status_code == 202
            assert active.json()["status"] == "running"
        finally:
            release.set()
        completed = _wait_for_desktop_task(client, url, "completed")
        assert completed["result"] == reply
        assert client.post(f"{url}/resume").json() == completed

    assert calls == [{
        "text": "分析窗口", "task_id": task_id, "mode": "desktop_analysis", "checkpointed": True,
    }]


def test_gateway_recovers_desktop_task_status_after_reopening_database(tmp_path):
    config = _desktop_config(tmp_path)
    bus = FakeBus()
    calls = []

    def chat(payload):
        calls.append(payload)
        return {"text": "续跑完成", "spoke": True}

    bus.respond(COGNITION_CHAT_SERVICE, chat)
    _, client = _client(config=config, bus=bus)
    with client:
        task_id = client.post("/api/chat/desktop-tasks", json={"text": "分析页面"}).json()["task_id"]
        url = f"/api/chat/desktop-tasks/{task_id}"
        _wait_for_desktop_task(client, url, "completed")

    # Simulate a previous process exiting with a job still in progress.
    with closing(sqlite3.connect(config.agent_loop.desktop_checkpoint_path)) as db, db:
        db.execute(
            "UPDATE desktop_tasks SET status = 'running', result = NULL WHERE task_id = ?",
            (task_id,),
        )

    _, restarted = _client(config=config, bus=bus)
    with restarted:
        interrupted = restarted.get(url).json()
        assert interrupted["status"] == "interrupted"
        assert len(calls) == 1
        resumed = restarted.post(f"{url}/resume")
        assert resumed.status_code == 202
        assert resumed.json()["task_id"] == task_id
        _wait_for_desktop_task(restarted, url, "completed")

    assert len(calls) == 2
    assert calls[0] == calls[1]


def test_gateway_preserves_actionable_desktop_task_failure_for_resume(tmp_path):
    bus = FakeBus()
    calls = []

    def chat(payload):
        calls.append(payload)
        if len(calls) == 1:
            return {
                "text": "请先启用云端模型。",
                "spoke": False,
                "reason": "desktop_analysis_unavailable",
            }
        return {"text": "续跑完成", "spoke": True, "reason": "desktop_analysis"}

    bus.respond(COGNITION_CHAT_SERVICE, chat)
    _, client = _client(config=_desktop_config(tmp_path), bus=bus)

    with client:
        created = client.post("/api/chat/desktop-tasks", json={"text": "分析页面"}).json()
        url = f"/api/chat/desktop-tasks/{created['task_id']}"
        failed = _wait_for_desktop_task(client, url, "failed")
        assert failed["result"] is None
        assert failed["error"] == "请先启用云端模型。"
        assert client.post(f"{url}/resume").status_code == 202
        _wait_for_desktop_task(client, url, "completed")

    assert len(calls) == 2
    assert calls[0] == calls[1]


def test_gateway_rejects_empty_desktop_task_and_unknown_task_id(tmp_path):
    _, client = _client(config=_desktop_config(tmp_path))
    url = "/api/chat/desktop-tasks"

    with client:
        assert client.post(url, json={"text": " "}).status_code == 400
        assert client.get(f"{url}/unknown").status_code == 404
        assert client.post(f"{url}/unknown/resume").status_code == 404


def test_gateway_does_not_expose_soul_endpoint():
    _, client = _client(bus=FakeBus())

    with client:
        response = client.get("/api/soul")

    assert response.status_code == 404


@pytest.mark.parametrize("request_mode", [{}, {"mode": "desktop_analysis"}])
def test_gateway_ws_chat_wraps_single_rpc_reply_as_done_chunk(request_mode):
    bus = FakeBus()
    calls = []

    def chat(payload):
        calls.append(payload)
        return {
            "text": "pong",
            "ts": 1.0,
            "spoke": True,
            "reason": "chat_local",
            "emotion": "warm",
            "user_turn_id": 10,
            "agent_turn_id": 11,
        }

    bus.respond(COGNITION_CHAT_SERVICE, chat)
    _, client = _client(bus=bus)

    with client, client.websocket_connect("/ws/chat") as ws:
        ws.send_json({"type": "user_input", "text": "ping", **request_mode})
        message = ws.receive_json()

    assert message["type"] == "assistant_chunk"
    assert message["text"] == "pong"
    assert message["done"] is True
    assert message["status"] == "completed"
    assert message["reason"] == "chat_local"
    assert message["ts"] == 1.0
    assert message["spoke"] is True
    assert message["emotion"] == "warm"
    assert message["user_turn_id"] == 10
    assert message["turn_id"] == 11
    assert calls == [{"text": "ping", "task_id": message["task_id"], **request_mode}]


def test_gateway_rejects_unsupported_chat_mode_on_http_and_ws():
    bus = FakeBus()
    bus.respond(COGNITION_CHAT_SERVICE, lambda payload: pytest.fail(f"Unexpected RPC {payload}"))
    _, client = _client(bus=bus)
    bad_request = {"text": "你好", "mode": "unsupported"}

    with client:
        response = client.post("/api/chat", json=bad_request)
        with client.websocket_connect("/ws/chat") as ws:
            ws.send_json({"type": "user_input", **bad_request})
            message = ws.receive_json()

    assert response.status_code == 422
    assert message == {
        "type": "assistant_chunk",
        "task_id": "",
        "text": "",
        "done": True,
        "status": "failed",
        "error": "不支持的聊天模式",
    }


def test_gateway_streams_deltas_and_resets_only_to_requesting_socket():
    bus = FakeBus()
    runtime, client = _client(bus=bus)
    reset_ready = threading.Event()
    final_ready = threading.Event()

    def chat(payload):
        task_id = payload["task_id"]
        if payload["text"] != "stream":
            assert "request_id" not in payload
            return {"text": "classic final"}
        assert payload["request_id"] == task_id
        runtime.on_chat_delta(Topics.CHAT_DELTA, {"request_id": "spoofed-id", "text": "unrouted"})
        runtime.on_chat_delta(Topics.CHAT_DELTA, {"request_id": task_id, "text": "provisional"})
        assert reset_ready.wait(5)
        runtime.on_chat_delta(
            Topics.CHAT_DELTA, {"request_id": task_id, "text": "", "reset": True},
        )
        assert final_ready.wait(5)
        runtime.on_chat_delta(Topics.CHAT_DELTA, {"request_id": task_id, "text": "real "})
        return {"text": "real answer", "user_turn_id": 4, "agent_turn_id": 5}

    bus.respond(COGNITION_CHAT_SERVICE, chat)
    with client, client.websocket_connect("/ws/chat") as first, client.websocket_connect(
        "/ws/chat",
    ) as second:
        first.send_json({"text": "stream", "stream": True, "request_id": "spoofed-id"})
        chunk = first.receive_json()
        try:
            task_id = chunk["task_id"]
            assert task_id != "spoofed-id"
            assert chunk == {
                "type": "assistant_chunk", "task_id": task_id, "text": "provisional",
                "done": False, "status": "streaming",
            }
            second.send_json({"text": "classic"})
            assert second.receive_json()["text"] == "classic final"
            reset_ready.set()
            reset = first.receive_json()
            assert reset == {**chunk, "text": "", "reset": True}
        finally:
            reset_ready.set()
            final_ready.set()
        assert first.receive_json() == {**chunk, "text": "real "}
        final = first.receive_json()
        assert final["done"] is True
        assert final["text"] == "real answer"
        assert final["task_id"] == task_id
        assert (final["user_turn_id"], final["turn_id"]) == (4, 5)
        runtime.on_chat_delta(Topics.CHAT_DELTA, {"request_id": task_id, "text": "late"})
        asr = {"text": "partial", "session_id": 2, "ts": 3.0}
        runtime.on_asr_partial(Topics.ASR_PARTIAL, asr)
        assert first.receive_json() == second.receive_json() == {"type": "asr_partial", "data": asr}


def test_gateway_removes_stream_subscription_when_socket_disconnects():
    bus = FakeBus()
    runtime, client = _client(bus=bus)
    allow_reply = threading.Event()

    def chat(payload):
        runtime.on_chat_delta(
            Topics.CHAT_DELTA, {"request_id": payload["request_id"], "text": "part"},
        )
        assert allow_reply.wait(5)
        return {"text": "final"}

    bus.respond(COGNITION_CHAT_SERVICE, chat)
    with client:
        try:
            with client.websocket_connect("/ws/chat") as socket:
                socket.send_json({"text": "stream", "stream": True})
                task_id = socket.receive_json()["task_id"]

            assert task_id not in runtime._chat_deltas
        finally:
            allow_reply.set()


def test_gateway_mounts_injected_custom_channel():
    spec = WsChannelSpec(
        route="/ws/custom",
        channel_name="custom",
        initial_message=lambda runtime: {"type": "custom", "data": "hello"},
    )
    runtime = GatewayRuntime(Config(), FakeBus())

    with TestClient(create_gateway_app(runtime, channels=[spec])) as client:
        with client.websocket_connect("/ws/custom") as ws:
            assert ws.receive_json() == {"type": "custom", "data": "hello"}


def test_gateway_ws_status_pushes_heartbeat_updates():
    bus = FakeBus()
    bus.respond(BUS_HEALTH_SERVICE, lambda payload: {"healthy": True})
    runtime, client = _client(bus=bus)

    with client:
        with client.websocket_connect("/ws/status") as ws:
            initial = ws.receive_json()
            runtime.on_heartbeat(Topics.HEARTBEAT, {"process": "cognition", "healthy": True})
            update = ws.receive_json()

    assert initial["type"] == "health"
    assert update["type"] == "health"
    assert update["data"]["processes"]["cognition"]["healthy"] is True


def test_gateway_heartbeat_broadcast_does_not_request_hub_health():
    class CountingBus(FakeBus):
        def __init__(self):
            super().__init__()
            self.requests = []

        def request(self, service, payload, timeout_ms=2000):
            self.requests.append((service, payload, timeout_ms))
            return super().request(service, payload, timeout_ms=timeout_ms)

    bus = CountingBus()
    runtime = GatewayRuntime(Config(), bus)

    runtime.on_heartbeat(Topics.HEARTBEAT, {"process": "cognition", "healthy": True})

    assert bus.requests == []
    assert runtime.cached_health_snapshot()["processes"]["cognition"]["healthy"] is True


def test_gateway_ws_status_unregisters_queue_on_client_disconnect():
    runtime, client = _client()

    with client:
        with client.websocket_connect("/ws/status") as ws:
            assert ws.receive_json()["type"] == "health"
            assert len(runtime._status_queues) == 1

        deadline = time.monotonic() + 1.0
        while runtime._status_queues and time.monotonic() < deadline:
            time.sleep(0.01)

    assert runtime._status_queues == []


def test_gateway_ws_perception_pushes_focus_and_text_updates():
    runtime, client = _client()

    with client:
        with client.websocket_connect("/ws/perception") as ws:
            assert ws.receive_json()["type"] == "snapshot"
            runtime.on_focus_changed(Topics.FOCUS_CHANGED, {"app": "chrome"})
            focus = ws.receive_json()
            runtime.on_situation_update(
                Topics.SITUATION_UPDATE,
                {"layer": "fast", "summary": "visible text"},
            )
            text = ws.receive_json()

    assert focus == {"type": "foreground", "data": {"app": "chrome"}}
    assert text == {"type": "text_extract", "data": {"layer": "fast", "summary": "visible text"}}


def test_gateway_broadcasts_voice_turns_to_chat_connections():
    asyncio.run(_assert_gateway_broadcasts_voice_turns_to_chat_connections())


async def _assert_gateway_broadcasts_voice_turns_to_chat_connections():
    bus = FakeBus()
    runtime = GatewayRuntime(Config(), bus)
    runtime.start()
    updates = runtime.register_chat_queue()
    payload = {
        "kind": "user",
        "turn_id": 7,
        "reply_to_turn_id": None,
        "text": "hello",
        "ts": 7.0,
    }

    runtime.on_voice_turn(Topics.VOICE_TURN, payload)
    message = await asyncio.wait_for(updates.get(), timeout=1.0)

    assert Topics.VOICE_TURN in bus.subscriptions
    assert message == {"type": "voice_turn", "data": payload}


def test_gateway_config_redacts_bus_auth_token():
    config = Config(
        bus={"auth_token": "secret"},
        memory={"db_path": "C:/Users/me/yuki.db"},
        soul={"path": "C:/Users/me/soul.json", "cooldown_state_path": "C:/Users/me/cooldown.json"},
    )
    runtime, client = _client(config=config)

    with client:
        body = client.get("/api/config").json()

    assert body["bus"]["auth_token"] == "<redacted>"
    assert body["memory"]["db_path"] == "<redacted>"
    assert body["soul"]["path"] == "<redacted>"
    assert body["soul"]["cooldown_state_path"] == "<redacted>"
    assert "history_dir" not in body["gateway"]


def test_gateway_does_not_expose_recorder_output_as_chat_history():
    _, client = _client()

    with client:
        assert client.get("/api/history/sessions").status_code == 404
        assert client.get("/api/history/recording-id").status_code == 404


def test_gateway_reads_local_model_control_status():
    expected = {
        "available": True,
        "enabled": False,
        "target_enabled": False,
        "state": "disabled",
        "runtime_state": "disabled",
        "loaded": False,
        "active_calls": 0,
        "operation": None,
        "last_error": "",
    }

    class Control:
        def status(self):
            return expected

    _, client = _client(local_model_control=Control())

    with client:
        response = client.get("/api/local-model")

    assert response.status_code == 200
    assert response.json() == expected


def test_gateway_submits_local_model_switch_as_async_operation():
    calls = []

    class Control:
        def set_enabled(self, enabled, idempotency_key):
            calls.append((enabled, idempotency_key))
            return {
                "operation_id": "op-1",
                "accepted": True,
                "target_enabled": enabled,
            }

    _, client = _client(local_model_control=Control())

    with client:
        response = client.put(
            "/api/local-model",
            json={"enabled": False, "idempotency_key": "request-1"},
        )

    assert response.status_code == 202
    assert response.json() == {
        "operation_id": "op-1",
        "accepted": True,
        "target_enabled": False,
    }
    assert calls == [(False, "request-1")]


@pytest.mark.parametrize("extra_field", ["model", "action"])
def test_gateway_rejects_local_model_switch_extra_fields(extra_field):
    class Control:
        def set_enabled(self, enabled, idempotency_key):
            raise AssertionError("validation must reject extra fields before dispatch")

    _, client = _client(local_model_control=Control())

    with client:
        response = client.put(
            "/api/local-model",
            json={
                "enabled": False,
                "idempotency_key": "request-1",
                extra_field: "local_chat",
            },
        )

    assert response.status_code == 422


def test_gateway_reads_local_model_operation_status():
    expected = {
        "operation_id": "op-1",
        "target_enabled": True,
        "state": "recovering",
        "error_code": None,
    }

    class Control:
        def operation_status(self, operation_id):
            assert operation_id == "op-1"
            return expected

    _, client = _client(local_model_control=Control())

    with client:
        response = client.get("/api/local-model/operations/op-1")

    assert response.status_code == 200
    assert response.json() == expected


@pytest.mark.parametrize(
    ("code", "status_code"),
    [
        ("local_model_operation_not_found", 404),
        ("local_model_config_disabled", 409),
        ("local_model_operation_in_progress", 409),
        ("idempotency_key_conflict", 409),
        ("model_worker_unavailable", 503),
        ("model_worker_timeout", 504),
    ],
)
def test_gateway_maps_local_model_control_errors(code, status_code):
    class Control:
        def operation_status(self, operation_id):
            del operation_id
            raise LocalModelControlError(code)

    _, client = _client(local_model_control=Control())

    with client:
        response = client.get("/api/local-model/operations/op-1")

    assert response.status_code == status_code
    assert response.json() == {
        "error": {"code": code, "message": code, "details": {}},
    }


def test_chat_task_store_missing_ids_are_safe():
    store = ChatTaskStore()

    assert store.complete("missing", {"text": "x"}) is None
    assert store.fail("missing", "boom") is None


def test_chat_task_store_expires_terminal_tasks_and_enforces_capacity():
    now = [100.0]
    store = ChatTaskStore(retention_s=5.0, max_entries=2, clock=lambda: now[0])

    first = store.create()
    store.complete(first, {"text": "done"})
    now[0] = 106.0
    second = store.create()

    assert store.get(first) is None
    third = store.create()
    fourth = store.create()
    assert store.get(second) is None
    assert store.get(third) is not None
    assert store.get(fourth) is not None


def test_voiceprint_controls_accept_only_fixed_actions():
    from yuki.cognition.assembly import COGNITION_VOICEPRINT_SERVICE

    bus = FakeBus()
    bus.respond(COGNITION_VOICEPRINT_SERVICE, lambda payload: {"mode": payload["action"]})
    _, client = _client(bus=bus)
    with client:
        url = "/api/voice/voiceprint"
        assert client.post(url, json={"action": "enroll"}).json() == {"mode": "enroll"}
        assert client.post(url, json={"action": "upload"}).status_code == 422
        assert client.post(url, json={"action": "save", "path": "other"}).status_code == 422
