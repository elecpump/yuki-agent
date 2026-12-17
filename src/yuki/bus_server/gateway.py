import asyncio
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.websockets import WebSocketDisconnect

from yuki.bus import BUS_HEALTH_SERVICE, BusError, BusNode, BusTimeoutError
from yuki.bus_server.desktop_tasks import DesktopTask, DesktopTasks
from yuki.bus_server.ws_channels import (
    SendMessage,
    WsChannelSpec,
    create_ws_handler,
    register_ws_channel,
    ws_channels,
)
from yuki.cognition.assembly import (
    COGNITION_HISTORY_TURNS_SERVICE,
    COGNITION_VOICEPRINT_SERVICE,
    COGNITION_VOICE_CANCEL_SERVICE,
    COGNITION_VOICE_START_SERVICE,
    COGNITION_VOICE_STATUS_SERVICE,
    COGNITION_VOICE_TOGGLE_SERVICE,
)
from yuki.cognition.brain.hub import COGNITION_CHAT_SERVICE
from yuki.cognition.local_model_control import LocalChatControl, LocalModelControlError
from yuki.config import Config
from yuki.topics import Topics

ChatMode = Literal["chat", "desktop_analysis"]


class ChatRequest(BaseModel):
    text: str
    mode: ChatMode = "chat"


class DesktopTaskRequest(BaseModel):
    text: str


class VoiceprintRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["status", "enroll", "test", "cancel", "save", "delete", "level"]
    level: Literal["relaxed", "standard", "strict"] | None = None


class VoiceHotkeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    registered: bool
    error: str = ""


class LocalModelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    idempotency_key: str = Field(min_length=1)


class VoiceControlError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class HistoryControlError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ChatTaskStore:
    def __init__(
        self,
        *,
        retention_s: float = 300.0,
        max_entries: int = 4096,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._tasks: dict[str, dict] = {}
        self._terminal_at: dict[str, float] = {}
        self._lock = threading.Lock()
        self._retention_s = max(0.0, float(retention_s))
        self._max_entries = max(1, int(max_entries))
        self._clock = clock

    def create(self) -> str:
        task_id = uuid.uuid4().hex
        with self._lock:
            now = self._clock()
            self._prune_locked(now, reserve=1)
            self._tasks[task_id] = {
                "task_id": task_id,
                "status": "pending",
                "created_at": now,
                "result": None,
                "error": "",
            }
        return task_id

    def complete(self, task_id: str, result: dict) -> dict | None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return None
            task["status"] = "completed"
            task["result"] = dict(result)
            self._terminal_at[task_id] = self._clock()
            return dict(task)

    def fail(self, task_id: str, error: str) -> dict | None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return None
            task["status"] = "failed"
            task["error"] = error
            self._terminal_at[task_id] = self._clock()
            return dict(task)

    def cancel_requested(self, task_id: str) -> dict | None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return None
            if task["status"] == "pending":
                task["status"] = "cancel_requested"
            return dict(task)

    def get(self, task_id: str) -> dict | None:
        with self._lock:
            self._prune_locked(self._clock())
            task = self._tasks.get(task_id)
            return dict(task) if task is not None else None

    def _prune_locked(self, now: float, *, reserve: int = 0) -> None:
        expired = [
            task_id
            for task_id, terminal_at in self._terminal_at.items()
            if now - terminal_at >= self._retention_s
        ]
        for task_id in expired:
            self._tasks.pop(task_id, None)
            self._terminal_at.pop(task_id, None)
        while len(self._tasks) + reserve > self._max_entries:
            terminal = [task_id for task_id in self._tasks if task_id in self._terminal_at]
            candidates = terminal or list(self._tasks)
            oldest = min(
                candidates,
                key=lambda task_id: self._terminal_at.get(
                    task_id,
                    float(self._tasks[task_id]["created_at"]),
                ),
            )
            self._tasks.pop(oldest, None)
            self._terminal_at.pop(oldest, None)


class ConnectionManager:
    def __init__(self, *, cleanup_interval_s: float, heartbeat_timeout_s: float) -> None:
        self._cleanup_interval_s = max(1.0, float(cleanup_interval_s))
        self._heartbeat_timeout_s = max(1.0, float(heartbeat_timeout_s))
        self._connections: dict[str, dict] = {}
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._cleanup_loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        async with self._lock:
            self._connections.clear()

    async def register(self, websocket: WebSocket, channel: str) -> str:
        connection_id = uuid.uuid4().hex
        async with self._lock:
            self._connections[connection_id] = {
                "websocket": websocket,
                "channel": channel,
                "last_seen": time.monotonic(),
            }
        return connection_id

    async def unregister(self, connection_id: str) -> None:
        async with self._lock:
            self._connections.pop(connection_id, None)

    async def touch(self, connection_id: str) -> None:
        async with self._lock:
            if connection_id in self._connections:
                self._connections[connection_id]["last_seen"] = time.monotonic()

    async def _cleanup_loop(self) -> None:
        while True:
            await asyncio.sleep(self._cleanup_interval_s)
            await self._ping_and_prune()

    async def _ping_and_prune(self) -> None:
        now = time.monotonic()
        async with self._lock:
            items = list(self._connections.items())
        stale: list[str] = []
        for connection_id, entry in items:
            if now - float(entry["last_seen"]) > self._heartbeat_timeout_s:
                stale.append(connection_id)
                continue
            websocket = entry["websocket"]
            try:
                await websocket.send_json({
                    "type": "ping",
                    "channel": entry["channel"],
                    "ts": time.time(),
                })
            except Exception:
                stale.append(connection_id)
                continue
            await self.touch(connection_id)
        if stale:
            async with self._lock:
                for connection_id in stale:
                    self._connections.pop(connection_id, None)


class _ChatDeltas:
    """Coalesce incoming deltas while the current connection is busy sending."""

    def __init__(self) -> None:
        self.ready = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        self._lock = threading.Lock()
        self._text = ""
        self._reset = False
        self._truncated = False

    def add(self, text: str, reset: bool) -> None:
        with self._lock:
            wake = not self._text and not self._reset
            if reset:
                self._text = ""
                self._reset = True
                self._truncated = False
            if not self._truncated:
                # The terminal always includes the full answer. Keep a slow client's preview bounded.
                space = 64 * 1024 - len(self._text)
                self._text += text[:space]
                self._truncated = len(text) > space
            if wake and (self._text or self._reset):
                self._loop.call_soon_threadsafe(self.ready.set)

    def take(self) -> tuple[str, bool]:
        with self._lock:
            text, reset = self._text, self._reset
            self._text = ""
            self._reset = False
            self.ready.clear()
        return text, reset


class GatewayRuntime:
    def __init__(
        self,
        config: Config,
        bus,
        *,
        hub=None,
        local_model_control: LocalChatControl | None = None,
        wire_bus=None,
    ) -> None:
        self.config = config
        self.bus = bus
        self.wire_bus = wire_bus
        self.hub = hub
        self.local_model_control = local_model_control
        self.tasks = ChatTaskStore(
            retention_s=config.gateway.chat_task_retention_s,
            max_entries=config.gateway.chat_task_max_entries,
        )
        self.desktop_tasks = DesktopTasks(
            config.agent_loop.desktop_checkpoint_path, self._run_desktop_task,
        )
        self._heartbeats: dict[str, dict] = {}
        self._foreground: dict = {}
        self._text_extract: dict = {}
        self._voice_hotkey: dict | None = None
        self._status_queues: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []
        self._perception_queues: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []
        self._chat_queues: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []
        self._chat_deltas: dict[str, _ChatDeltas] = {}
        self._lock = threading.Lock()
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        self.desktop_tasks.start()
        self._started = True
        self.bus.subscribe(Topics.HEARTBEAT, self.on_heartbeat)
        # 进程心跳由各进程发布在 wire bus（main 进程 health.py 用 remote_bus，
        # model_worker 用自己的 BusNode）；local bus 上没有任何心跳发布者。
        # 只订阅 wire bus 会让 /api/health 的 processes 恒为空。
        if self.wire_bus is not None and self.wire_bus is not self.bus:
            self.wire_bus.subscribe(Topics.HEARTBEAT, self.on_heartbeat)
        self.bus.subscribe(Topics.FOCUS_CHANGED, self.on_focus_changed)
        self.bus.subscribe(Topics.SITUATION_UPDATE, self.on_situation_update)
        self.bus.subscribe(Topics.VOICE_TURN, self.on_voice_turn)
        self.bus.subscribe(Topics.CHAT_DELTA, self.on_chat_delta)
        self.bus.subscribe(Topics.ASR_PARTIAL, self.on_asr_partial)
        if hasattr(self.bus, "respond"):
            self.bus.respond("health/gateway", lambda payload: self.gateway_health())

    def stop(self) -> None:
        self._started = False
        self.desktop_tasks.close()

    def on_heartbeat(self, topic: str, payload: dict) -> None:
        process = str(payload.get("process") or "unknown")
        with self._lock:
            self._heartbeats[process] = dict(payload)
        self._broadcast(self._status_queues, {"type": "health", "data": self.cached_health_snapshot()})

    def on_focus_changed(self, topic: str, payload: dict) -> None:
        with self._lock:
            self._foreground = dict(payload)
        self._broadcast(self._perception_queues, {"type": "foreground", "data": dict(payload)})

    def on_situation_update(self, topic: str, payload: dict) -> None:
        if payload.get("layer", "fast") != "fast":
            return
        with self._lock:
            self._text_extract = dict(payload)
        self._broadcast(self._perception_queues, {"type": "text_extract", "data": dict(payload)})

    def on_voice_turn(self, topic: str, payload: dict) -> None:
        del topic
        self._broadcast(self._chat_queues, {"type": "voice_turn", "data": dict(payload)})

    def on_chat_delta(self, topic: str, payload: dict) -> None:
        del topic
        request_id = payload.get("request_id")
        text = payload.get("text")
        if not isinstance(request_id, str) or not isinstance(text, str):
            return
        with self._lock:
            stream = self._chat_deltas.get(request_id)
            if stream is not None:
                stream.add(text, payload.get("reset") is True)

    def on_asr_partial(self, topic: str, payload: dict) -> None:
        del topic
        self._broadcast(self._chat_queues, {"type": "asr_partial", "data": dict(payload)})

    def register_status_queue(self) -> asyncio.Queue:
        return self._register_queue(self._status_queues)

    def unregister_status_queue(self, worker_queue: asyncio.Queue) -> None:
        self._unregister_queue(self._status_queues, worker_queue)

    def register_perception_queue(self) -> asyncio.Queue:
        return self._register_queue(self._perception_queues)

    def unregister_perception_queue(self, worker_queue: asyncio.Queue) -> None:
        self._unregister_queue(self._perception_queues, worker_queue)

    def register_chat_queue(self) -> asyncio.Queue:
        return self._register_queue(self._chat_queues)

    def unregister_chat_queue(self, worker_queue: asyncio.Queue) -> None:
        self._unregister_queue(self._chat_queues, worker_queue)

    def _register_queue(
        self,
        queues: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]],
    ) -> asyncio.Queue:
        worker_queue: asyncio.Queue = asyncio.Queue(maxsize=32)
        loop = asyncio.get_running_loop()
        with self._lock:
            queues.append((loop, worker_queue))
        return worker_queue

    def _unregister_queue(
        self,
        queues: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]],
        worker_queue: asyncio.Queue,
    ) -> None:
        with self._lock:
            queues[:] = [
                (loop, registered_queue)
                for loop, registered_queue in queues
                if registered_queue is not worker_queue
            ]

    def _broadcast(
        self,
        queues: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]],
        message: dict,
    ) -> None:
        with self._lock:
            targets = list(queues)
        for loop, target in targets:
            loop.call_soon_threadsafe(self._put_async_queue_nowait, target, dict(message))

    @staticmethod
    def _put_async_queue_nowait(target: asyncio.Queue, message: dict) -> None:
        try:
            target.put_nowait(message)
        except asyncio.QueueFull:
            pass

    def gateway_health(self) -> dict:
        return {
            "healthy": True,
            "process": "gateway",
            "started": self._started,
            "ts": time.time(),
        }

    def health_snapshot(self) -> dict:
        try:
            if self.hub is not None:
                hub = self.hub.health_snapshot()
            else:
                hub = self.bus.request(BUS_HEALTH_SERVICE, {}, timeout_ms=1000)
        except Exception as exc:
            hub = {"healthy": False, "error": str(exc)}
        return self._health_snapshot(hub)

    def cached_health_snapshot(self) -> dict:
        return self._health_snapshot({"healthy": None, "cached": True})

    def _health_snapshot(self, hub: dict) -> dict:
        now = time.time()
        freshness_timeout_s = max(
            15.0,
            3.0 * float(self.config.health.heartbeat_interval_s),
        )
        with self._lock:
            processes = {}
            for key, value in self._heartbeats.items():
                process = dict(value)
                try:
                    last_seen_age_s = max(0.0, now - float(process["ts"]))
                except (KeyError, TypeError, ValueError):
                    last_seen_age_s = None
                process["last_seen_age_s"] = (
                    round(last_seen_age_s, 2) if last_seen_age_s is not None else None
                )
                process["fresh"] = (
                    last_seen_age_s is not None and last_seen_age_s <= freshness_timeout_s
                )
                processes[key] = process
        return {
            "gateway": self.gateway_health(),
            "hub": hub,
            "processes": processes,
        }

    def public_config(self) -> dict:
        data = self.config.model_dump(exclude={"extensions", "plugins"})
        if "bus" in data:
            data["bus"] = dict(data["bus"])
            data["bus"]["auth_token"] = "<redacted>" if data["bus"].get("auth_token") else ""
        for section, fields in {
            "memory": ("db_path", "embedding_cache_dir"),
            "soul": ("path", "cooldown_state_path"),
            "vlm": ("cache_dir",),
            "local_brain": ("cache_dir",),
        }.items():
            if section in data:
                data[section] = dict(data[section])
                for field in fields:
                    if data[section].get(field):
                        data[section][field] = "<redacted>"
        return data

    def perception_status(self) -> dict:
        with self._lock:
            perception = dict(self._heartbeats.get("perception") or {})
        components = perception.get("components") or {}
        return {"degraded": not bool(perception), "components": components, "heartbeat": perception}

    def perception_snapshot(self) -> dict:
        with self._lock:
            return {
                "foreground": dict(self._foreground),
                "text_extract": dict(self._text_extract),
            }

    def local_model_status(self) -> dict:
        if self.local_model_control is None:
            raise HTTPException(status_code=503, detail="local model control unavailable")
        return self.local_model_control.status()

    def set_local_model_enabled(self, request: LocalModelRequest) -> dict:
        if self.local_model_control is None:
            raise HTTPException(status_code=503, detail="local model control unavailable")
        return self.local_model_control.set_enabled(
            request.enabled,
            request.idempotency_key,
        )

    def local_model_operation_status(self, operation_id: str) -> dict:
        if self.local_model_control is None:
            raise HTTPException(status_code=503, detail="local model control unavailable")
        return self.local_model_control.operation_status(operation_id)

    def voice_status(self) -> dict:
        return self._with_voice_hotkey(self._voice_request(COGNITION_VOICE_STATUS_SERVICE))

    def _with_voice_hotkey(self, status: dict) -> dict:
        with self._lock:
            hotkey = dict(self._voice_hotkey) if self._voice_hotkey is not None else None
        return {**status, "hotkey": hotkey}

    def set_voice_hotkey(self, request: VoiceHotkeyRequest) -> dict:
        hotkey = {"registered": request.registered, "error": request.error}
        with self._lock:
            self._voice_hotkey = hotkey
        return dict(hotkey)

    def start_voice(self) -> dict:
        status = self._voice_request(COGNITION_VOICE_START_SERVICE)
        if not status.get("available", False):
            raise VoiceControlError("voice_unavailable", "语音功能不可用")
        return self._with_voice_hotkey(status)

    def cancel_voice(self) -> dict:
        return self._with_voice_hotkey(self._voice_request(COGNITION_VOICE_CANCEL_SERVICE))

    def toggle_voice(self) -> dict:
        status = self._voice_request(COGNITION_VOICE_TOGGLE_SERVICE)
        if not status.get("available", False):
            raise VoiceControlError("voice_unavailable", "语音功能不可用")
        return self._with_voice_hotkey(status)

    def _voice_request(self, service: str) -> dict:
        try:
            return self.request(service, {})
        except BusTimeoutError as exc:
            raise VoiceControlError("voice_timeout", "语音请求超时，请重试") from exc
        except BusError as exc:
            raise VoiceControlError("voice_unavailable", "语音功能不可用") from exc

    def history_turns(self, limit: int) -> dict:
        try:
            return self.request(COGNITION_HISTORY_TURNS_SERVICE, {"limit": limit})
        except BusTimeoutError as exc:
            raise HistoryControlError("history_timeout", "历史记录请求超时") from exc
        except BusError as exc:
            raise HistoryControlError("history_unavailable", "历史记录不可用") from exc

    def request(self, service: str, payload: dict, *, timeout_ms: int | None = None) -> dict:
        return self.bus.request(
            service,
            payload,
            timeout_ms=timeout_ms or int(self.config.health.timeout_ms),
        )

    def run_chat(self, text: str, *, mode: ChatMode = "chat", stream_task_id: str | None = None) -> dict:
        task_id = stream_task_id if stream_task_id is not None else self.tasks.create()
        payload = {"text": text, "task_id": task_id}
        if mode == "desktop_analysis":
            payload["mode"] = mode
        if stream_task_id is not None:
            payload["request_id"] = stream_task_id
        try:
            result = self.request(
                COGNITION_CHAT_SERVICE,
                payload,
                timeout_ms=int(self.config.gateway.chat_task_timeout_s * 1000),
            )
        except Exception as exc:
            return self.tasks.fail(task_id, str(exc)) or {
                "task_id": task_id,
                "status": "failed",
                "result": None,
                "error": str(exc),
            }
        return self.tasks.complete(task_id, result)

    async def stream_chat(self, text: str, send: SendMessage) -> dict:
        task_id = self.tasks.create()
        stream = _ChatDeltas()
        with self._lock:
            self._chat_deltas[task_id] = stream

        async def send_available() -> None:
            text, reset = stream.take()
            if text or reset:
                message = {
                    "type": "assistant_chunk", "task_id": task_id, "text": text,
                    "done": False, "status": "streaming",
                }
                if reset:
                    message["reset"] = True
                await send(message)

        worker = asyncio.create_task(asyncio.to_thread(self.run_chat, text, stream_task_id=task_id))
        ready = asyncio.create_task(stream.ready.wait())
        try:
            while not worker.done():
                done, _ = await asyncio.wait((worker, ready), return_when=asyncio.FIRST_COMPLETED)
                if ready in done:
                    await send_available()
                    ready = asyncio.create_task(stream.ready.wait())
            with self._lock:
                self._chat_deltas.pop(task_id)
            # Drain accepted deltas before the final reply. Late asynchronous events are discarded.
            await send_available()
            return await worker
        finally:
            with self._lock:
                self._chat_deltas.pop(task_id, None)
            ready.cancel()
            worker.cancel()
            await asyncio.gather(ready, worker, return_exceptions=True)

    def _run_desktop_task(self, task_id: str, text: str) -> dict:
        return self.request(
            COGNITION_CHAT_SERVICE,
            {"text": text, "task_id": task_id, "mode": "desktop_analysis", "checkpointed": True},
            timeout_ms=int(self.config.gateway.chat_task_timeout_s * 1000),
        )


def _error_response(code: str, message: str, status_code: int, details: dict | None = None):
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message, "details": details or {}}},
    )


async def _chat_message_handler(
    runtime: GatewayRuntime, message: dict, send: SendMessage,
) -> dict | None:
    if message.get("type") == "interrupt":
        task = runtime.tasks.cancel_requested(str(message.get("task_id", "")))
        runtime.bus.publish("chat/interrupt", {"task_id": message.get("task_id")})
        return {"type": "interrupt_ack", "task": task}
    text = str(message.get("text") or message.get("user_input") or "")
    try:
        request = ChatRequest.model_validate({**message, "text": text})
        if message.get("stream") is True and request.mode == "chat":
            task = await runtime.stream_chat(request.text, send)
        else:
            task = await asyncio.to_thread(runtime.run_chat, request.text, mode=request.mode)
    except WebSocketDisconnect:
        raise
    except Exception as exc:
        return {
            "type": "assistant_chunk",
            "task_id": "",
            "text": "",
            "done": True,
            "status": "failed",
            "error": "不支持的聊天模式" if isinstance(exc, ValidationError) else str(exc),
        }
    result = task.get("result") or {}
    return {
        "type": "assistant_chunk",
        "task_id": task["task_id"],
        "text": result.get("text", ""),
        "reason": result.get("reason", ""),
        "ts": result.get("ts"),
        "spoke": result.get("spoke"),
        "emotion": result.get("emotion"),
        "user_turn_id": result.get("user_turn_id"),
        "turn_id": result.get("agent_turn_id"),
        "done": True,
        "status": task["status"],
        "error": task.get("error", ""),
    }


def _register_default_ws_channels() -> None:
    register_ws_channel(WsChannelSpec(
        route="/ws/status",
        channel_name="status",
        initial_message=lambda runtime: {"type": "health", "data": runtime.health_snapshot()},
        queue_factory=lambda runtime: runtime.register_status_queue(),
        unregister_queue=lambda runtime, q: runtime.unregister_status_queue(q),
    ))
    register_ws_channel(WsChannelSpec(
        route="/ws/chat",
        channel_name="chat",
        queue_factory=lambda runtime: runtime.register_chat_queue(),
        unregister_queue=lambda runtime, q: runtime.unregister_chat_queue(q),
        streaming_handler=_chat_message_handler,
    ))
    register_ws_channel(WsChannelSpec(
        route="/ws/perception",
        channel_name="perception",
        initial_message=lambda runtime: {"type": "snapshot", "data": runtime.perception_snapshot()},
        queue_factory=lambda runtime: runtime.register_perception_queue(),
        unregister_queue=lambda runtime, q: runtime.unregister_perception_queue(q),
    ))


_register_default_ws_channels()


def create_gateway_app(
    runtime: GatewayRuntime,
    channels: list[WsChannelSpec] | None = None,
) -> FastAPI:
    connections = ConnectionManager(
        cleanup_interval_s=runtime.config.gateway.cleanup_interval_s,
        heartbeat_timeout_s=runtime.config.gateway.ws_heartbeat_timeout_s,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        runtime.start()
        await connections.start()
        try:
            yield
        finally:
            await connections.stop()
            runtime.stop()

    app = FastAPI(title="Yuki Gateway", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=runtime.config.gateway.cors_origins,
        allow_origin_regex=runtime.config.gateway.cors_origin_regex,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException):
        code = {
            400: "bad_request",
            404: "not_found",
            408: "timeout",
        }.get(exc.status_code, "http_error")
        return _error_response(code, str(exc.detail), exc.status_code)

    @app.exception_handler(LocalModelControlError)
    async def local_model_control_error_handler(
        request: Request,
        exc: LocalModelControlError,
    ):
        del request
        status_code = {
            "local_model_operation_not_found": 404,
            "local_model_config_disabled": 409,
            "local_model_operation_in_progress": 409,
            "idempotency_key_conflict": 409,
            "model_worker_unavailable": 503,
            "model_worker_timeout": 504,
        }.get(exc.code, 500)
        return _error_response(exc.code, str(exc), status_code)

    @app.exception_handler(VoiceControlError)
    async def voice_control_error_handler(request: Request, exc: VoiceControlError):
        del request
        status_code = {
            "voice_unavailable": 503,
            "voice_timeout": 504,
        }.get(exc.code, 500)
        return _error_response(exc.code, str(exc), status_code)

    @app.exception_handler(HistoryControlError)
    async def history_control_error_handler(request: Request, exc: HistoryControlError):
        del request
        status_code = {
            "history_unavailable": 503,
            "history_timeout": 504,
        }.get(exc.code, 500)
        return _error_response(exc.code, str(exc), status_code)

    @app.exception_handler(Exception)
    async def exception_handler(request: Request, exc: Exception):
        return _error_response("internal_error", str(exc), 500)

    @app.get("/api/health")
    def health() -> dict:
        return runtime.health_snapshot()

    @app.get("/api/skills")
    def list_skills() -> dict:
        return runtime.request("skills/manage", {})

    @app.put("/api/skills")
    def update_skills(payload: dict) -> dict:
        if "name" in payload and not isinstance(payload["name"], str):
            raise HTTPException(status_code=400, detail="invalid skill")
        result = runtime.request("skills/manage", payload)
        if result.get("error"):
            raise HTTPException(status_code=400, detail=result["error"])
        return result

    @app.get("/api/local-model")
    def local_model_status() -> dict:
        return runtime.local_model_status()

    @app.put("/api/local-model", status_code=202)
    def set_local_model(request: LocalModelRequest) -> dict:
        return runtime.set_local_model_enabled(request)

    @app.get("/api/local-model/operations/{operation_id}")
    def local_model_operation(operation_id: str) -> dict:
        return runtime.local_model_operation_status(operation_id)

    @app.post("/api/chat")
    def chat(request: ChatRequest) -> dict:
        return runtime.run_chat(request.text, mode=request.mode)

    @app.post("/api/chat/desktop-tasks", status_code=202)
    def create_desktop_task(request: DesktopTaskRequest) -> DesktopTask:
        text = request.text.strip()
        if not text:
            raise HTTPException(status_code=400, detail="请输入桌面分析的问题。")
        return runtime.desktop_tasks.create(text)

    @app.get("/api/chat/desktop-tasks/{task_id}")
    def desktop_task(task_id: str) -> DesktopTask:
        task = runtime.desktop_tasks.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="桌面分析任务不存在。")
        return task

    @app.post("/api/chat/desktop-tasks/{task_id}/resume", status_code=202)
    def resume_desktop_task(task_id: str) -> DesktopTask:
        task = runtime.desktop_tasks.resume(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="桌面分析任务不存在。")
        return task

    @app.get("/api/history/turns")
    def history_turns(limit: int = Query(default=50, ge=1, le=50)) -> dict:
        return runtime.history_turns(limit)

    @app.get("/api/chat/{task_id}")
    def chat_task(task_id: str) -> dict:
        task = runtime.tasks.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="chat task not found")
        return task

    @app.get("/api/config")
    def config() -> dict:
        return runtime.public_config()

    @app.get("/api/perception/status")
    def perception_status() -> dict:
        return runtime.perception_status()

    @app.post("/api/voice/voiceprint")
    def voiceprint(request: VoiceprintRequest) -> dict:
        try:
            result = runtime.request(COGNITION_VOICEPRINT_SERVICE, request.model_dump())
        except BusError as exc:
            raise VoiceControlError("voice_unavailable", "声纹服务不可用") from exc
        if "error" in result:
            raise HTTPException(status_code=409, detail=result["error"])
        return result

    @app.get("/api/voice")
    def voice_status() -> dict:
        return runtime.voice_status()

    @app.post("/api/voice/listen")
    def start_voice() -> dict:
        return runtime.start_voice()

    @app.post("/api/voice/hotkey")
    def set_voice_hotkey(request: VoiceHotkeyRequest) -> dict:
        return runtime.set_voice_hotkey(request)

    @app.post("/api/voice/toggle")
    def toggle_voice() -> dict:
        return runtime.toggle_voice()

    @app.delete("/api/voice/listen")
    def cancel_voice() -> dict:
        return runtime.cancel_voice()

    for spec in (channels if channels is not None else ws_channels()):
        app.router.add_websocket_route(spec.route, create_ws_handler(spec, connections, runtime))

    return app


class GatewayServer:
    def __init__(
        self,
        config: Config,
        bus=None,
        *,
        hub=None,
        local_model_control: LocalChatControl | None = None,
        wire_bus=None,
    ) -> None:
        self.config = config
        self._owns_bus = bus is None
        self.bus = bus or BusNode(
            base_port=config.bus.base_port,
            hwm=config.bus.hwm,
            auth_token=config.bus.auth_token,
            max_msg_size=config.bus.max_msg_size,
        )
        self.runtime = GatewayRuntime(
            config,
            self.bus,
            hub=hub,
            local_model_control=local_model_control,
            wire_bus=wire_bus,
        )
        self.app = create_gateway_app(self.runtime)
        self._server = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        import uvicorn

        uvicorn_config = uvicorn.Config(
            self.app,
            host=self.config.gateway.host,
            port=self.config.gateway.port,
            log_level="warning",
        )
        self._server = uvicorn.Server(uvicorn_config)
        self._thread = threading.Thread(target=self._server.run, name="yuki-gateway")
        self._thread.start()
        # Uvicorn sets started after binding the listener, not when the thread starts.
        deadline = time.monotonic() + self.config.supervisor.startup_grace_s
        while not self._server.started:
            if not self._thread.is_alive():
                raise RuntimeError("Gateway exited before binding its listener")
            if time.monotonic() >= deadline:
                self._server.should_exit = True
                raise TimeoutError("Gateway did not start within startup_grace_s")
            self._thread.join(timeout=0.01)

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        self.runtime.stop()
        if self._owns_bus and hasattr(self.bus, "close"):
            self.bus.close()
