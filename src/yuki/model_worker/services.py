from __future__ import annotations

import base64
import io
import math
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

import numpy as np
from PIL import Image

from yuki.model_worker.controller import ModelUnavailableError
from yuki.model_worker.manager import InsufficientVramError, ModelManager
from yuki.model_worker.operations import ModelOperationFailure, ModelOperationStore
from yuki.model_worker.scheduler import InferenceDeadlineExceededError, ModelInferenceScheduler
from yuki.runtime_bus import RuntimeBusProtocol

ALLOWED_ACTIONS = {"load", "unload", "reload", "preflight", "relieve_memory_pressure"}


def operation_handler(
    manager: ModelManager,
) -> Callable[[str, str | None], dict]:
    def handle(action: str, model: str | None) -> dict:
        try:
            if action == "load":
                manager.load(_required_model(model))
                return {"ok": True}
            if action == "unload":
                manager.unload(_required_model(model))
                return {"ok": True}
            if action == "reload":
                manager.reload(_required_model(model))
                return {"ok": True}
            if action == "enable":
                manager.enable(_required_model(model))
                return {"ok": True}
            if action == "disable":
                manager.disable(_required_model(model))
                return {"ok": True}
            if action == "preflight":
                return manager.preflight(model)
            if action == "relieve_memory_pressure":
                return manager.relieve_memory_pressure()
            raise ValueError("invalid_action")
        except InsufficientVramError as exc:
            raise ModelOperationFailure("insufficient_vram") from exc
        except ModelUnavailableError as exc:
            raise ModelOperationFailure(exc.error_code) from exc
        except Exception as exc:
            error_code = (
                manager.get_model_health(model).get("last_error_code")
                if model
                else None
            )
            if error_code in {"load_failed", "unload_failed", "drain_timeout"}:
                raise ModelOperationFailure(str(error_code)) from exc
            raise

    return handle


def register_management_services(
    bus: RuntimeBusProtocol,
    manager: ModelManager,
    operations: ModelOperationStore,
    *,
    policies: dict | None = None,
    legacy_wait_s: float = 2.0,
) -> None:
    def health(payload: dict) -> dict:
        model = (payload or {}).get("model")
        return (
            {"model": manager.get_model_health(str(model))}
            if model
            else manager.get_overall_status()
        )

    def submit(payload: dict) -> dict:
        payload = dict(payload or {})
        action = str(payload.get("action") or "")
        model = payload.get("model")
        if action not in ALLOWED_ACTIONS:
            raise ValueError("invalid_action")
        if action in {"load", "unload", "reload"} and not model:
            raise ValueError("model_required")
        if action == "relieve_memory_pressure" and model:
            raise ValueError("model_not_allowed")
        if model and str(model) not in manager.names():
            raise ValueError("unknown_model")
        return operations.submit(
            idempotency_key=str(payload.get("idempotency_key") or ""),
            action=action,
            model=str(model) if model else None,
            reason=str(payload.get("reason") or "") or None,
        )

    def status(payload: dict) -> dict:
        try:
            return operations.status(str((payload or {}).get("operation_id") or ""))
        except KeyError:
            return {"ok": False, "error_code": "operation_not_found"}

    def cancel(payload: dict) -> dict:
        try:
            return operations.cancel(str((payload or {}).get("operation_id") or ""))
        except KeyError:
            return {
                "ok": False,
                "error_code": "operation_not_found",
                "cancel_requested": False,
            }

    def control_local_chat(payload: dict) -> dict:
        payload = dict(payload or {})
        enabled = payload.get("enabled")
        if not isinstance(enabled, bool):
            raise ValueError("enabled_boolean_required")
        if "local_chat" not in manager.names():
            raise ValueError("unknown_model")
        return operations.submit(
            idempotency_key=str(payload.get("idempotency_key") or ""),
            action="enable" if enabled else "disable",
            model="local_chat",
            reason=str(payload.get("reason") or "") or None,
        )

    def legacy(action: str, payload: dict) -> dict:
        model = (payload or {}).get("model")
        accepted = operations.submit(
            idempotency_key=f"legacy:{action}:{model or '*'}:{time.time_ns()}",
            action=action,
            model=str(model) if model else None,
            reason="legacy_wrapper",
        )
        operation_id = accepted["operation_id"]
        deadline = time.monotonic() + legacy_wait_s
        while time.monotonic() < deadline:
            result = operations.status(operation_id)
            if result["state"] == "succeeded":
                return dict(result.get("result") or {"ok": True})
            if result["state"] in {"failed", "cancelled"}:
                return {
                    "ok": False,
                    "operation_id": operation_id,
                    "reason": result.get("error_code") or result["state"],
                }
            time.sleep(0.01)
        return {
            "ok": False,
            "operation_id": operation_id,
            "reason": "operation_pending",
        }

    bus.respond("models/health", health, lane="control")
    bus.respond(
        "models/list",
        lambda payload: {"models": manager.get_loaded_models()},
        lane="control",
    )
    bus.respond(
        "models/policy",
        lambda payload: {"policies": policies or {}},
        lane="control",
    )
    bus.respond("models/operations/submit", submit, lane="control")
    bus.respond("models/operations/status", status, lane="control")
    bus.respond("models/operations/cancel", cancel, lane="control")
    bus.respond("models/local-chat/control", control_local_chat, lane="control")
    bus.respond("models/unload", lambda payload: legacy("unload", payload))
    bus.respond("models/reload", lambda payload: legacy("reload", payload))
    bus.respond("models/preflight", lambda payload: legacy("preflight", payload))
    bus.respond(
        "models/relieve_memory_pressure",
        lambda payload: legacy("relieve_memory_pressure", payload),
    )


_Chunk = TypeVar("_Chunk", bytes, str)


@dataclass
class _StreamingJob(Generic[_Chunk]):
    job_id: str
    condition: threading.Condition = field(
        default_factory=lambda: threading.Condition(threading.RLock())
    )
    chunks: dict[int, _Chunk] = field(default_factory=dict)
    next_seq: int = 1
    delivered: bool = False
    done: bool = False
    error: str | None = None
    cancelled: threading.Event = field(default_factory=threading.Event)
    future: Future | None = None
    last_access: float = field(default_factory=time.monotonic)


class _StreamingJobStore(Generic[_Chunk]):
    _model_name: str
    _priority: int
    _error_code: str
    _chunk_key: str

    def __init__(
        self,
        manager: ModelManager,
        scheduler: ModelInferenceScheduler,
        *,
        max_chunks: int = 32,
        ttl_s: float = 60.0,
        oom_retry: int = 0,
    ) -> None:
        self._manager = manager
        self._scheduler = scheduler
        self._max_chunks = max(1, max_chunks)
        self._ttl_s = ttl_s
        self._oom_retry = max(0, oom_retry)
        self._jobs: dict[str, _StreamingJob[_Chunk]] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        cleanup_interval_s = min(1.0, max(0.01, self._ttl_s / 2.0))
        self._cleanup_thread = threading.Thread(
            target=self._cleanup_loop,
            args=(cleanup_interval_s,),
            daemon=True,
            name=f"yuki-{self._model_name}-job-cleanup",
        )
        self._cleanup_thread.start()

    def start(self, payload: dict) -> dict:
        job_id = str(payload.get("job_id") or "")
        if not job_id:
            raise ValueError("job_id_required")
        self._cleanup()
        with self._lock:
            if self._stop.is_set():
                raise RuntimeError(f"{self._model_name}_job_store_stopped")
            if job_id in self._jobs:
                raise ValueError("job_id_exists")
            job = _StreamingJob[_Chunk](job_id)
            self._jobs[job_id] = job

        def produce() -> None:
            if job.cancelled.is_set():
                return
            invocation = 0

            def emit(chunk: _Chunk) -> None:
                with job.condition:
                    if job.cancelled.is_set():
                        return
                    if len(job.chunks) >= self._max_chunks:
                        job.error = "client_slow"
                        job.cancelled.set()
                        return
                    job.chunks[job.next_seq] = chunk
                    job.next_seq += 1
                    job.condition.notify_all()

            def generate(model: Any) -> None:
                nonlocal invocation
                if job.cancelled.is_set():
                    return
                invocation += 1
                if invocation > 1:
                    with job.condition:
                        if job.delivered:
                            raise RuntimeError(f"{self._model_name}_retry_after_delivery")
                        job.chunks.clear()
                        job.next_seq = 1
                self._stream(model, payload, job.cancelled, emit)

            try:
                self._manager.run_inference(
                    self._model_name,
                    generate,
                    oom_retry=self._oom_retry,
                )
            except Exception:
                with job.condition:
                    if not job.cancelled.is_set():
                        job.error = self._error_code
            finally:
                with job.condition:
                    job.done = True
                    job.condition.notify_all()

        try:
            future = self._scheduler.submit(produce, lane="interactive", priority=self._priority)
        except Exception:
            with self._lock:
                self._jobs.pop(job_id, None)
            raise
        with job.condition:
            job.future = future
            if job.cancelled.is_set():
                future.cancel()
        return {"job_id": job_id, "accepted": True}

    def _stream(
        self, model: Any, payload: dict, cancelled: threading.Event, emit: Callable[[_Chunk], None]
    ) -> None:
        raise NotImplementedError

    def _serialize_chunk(self, chunk: _Chunk) -> str:
        raise NotImplementedError

    def next(self, payload: dict) -> dict:
        job = self._job(str(payload.get("job_id") or ""))
        after_seq = int(payload.get("after_seq") or 0)
        wait_s = min(max(float(payload.get("wait_ms") or 0) / 1000.0, 0.0), 5.0)
        deadline = time.monotonic() + wait_s
        with job.condition:
            for sequence in [seq for seq in job.chunks if seq <= after_seq]:
                job.chunks.pop(sequence, None)
            while True:
                available = [seq for seq in job.chunks if seq > after_seq]
                if available:
                    sequence = min(available)
                    job.delivered = True
                    return {
                        "ready": True,
                        "seq": sequence,
                        self._chunk_key: self._serialize_chunk(job.chunks[sequence]),
                        "done": False,
                    }
                if job.done:
                    return {
                        "ready": False,
                        "done": True,
                        "error": job.error,
                    }
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"ready": False, "done": False}
                job.condition.wait(timeout=remaining)

    def cancel(self, payload: dict) -> dict:
        job = self._job(str(payload.get("job_id") or ""))
        self._stop_job(job)
        return {}

    @staticmethod
    def _stop_job(job: _StreamingJob) -> None:
        with job.condition:
            job.cancelled.set()
            if job.future is not None:
                job.future.cancel()
            job.done = True
            job.condition.notify_all()

    def close(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        with self._lock:
            jobs = list(self._jobs.values())
            self._jobs.clear()
        for job in jobs:
            self._stop_job(job)
        self._cleanup_thread.join(timeout=2.0)

    def _job(self, job_id: str) -> _StreamingJob[_Chunk]:
        self._cleanup()
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                job.last_access = time.monotonic()
        if job is None:
            raise KeyError(f"{self._model_name}_job_not_found")
        return job

    def _cleanup(self) -> None:
        now = time.monotonic()
        with self._lock:
            expired = [
                job
                for job in self._jobs.values()
                if now - job.last_access >= self._ttl_s
            ]
            for job in expired:
                self._jobs.pop(job.job_id, None)
        for job in expired:
            self._stop_job(job)

    def _cleanup_loop(self, interval_s: float) -> None:
        while not self._stop.wait(interval_s):
            self._cleanup()


class TtsJobStore(_StreamingJobStore[bytes]):
    _model_name = "tts"
    _priority = 80
    _error_code = "synthesis_failed"
    _chunk_key = "pcm_b64"

    def _stream(
        self, model: Any, payload: dict, cancelled: threading.Event, emit: Callable[[bytes], None]
    ) -> None:
        chunks = model.synthesize_stream(
            str(payload.get("text") or ""),
            emotion_vector=payload.get("emotion_vector"),
            ref_audio=payload.get("ref_audio"),
            lang=payload.get("lang"),
            presegmented=bool(payload.get("presegmented")),
        )
        for chunk in chunks:
            emit(bytes(chunk))
            if cancelled.is_set():
                break

    def _serialize_chunk(self, chunk: bytes) -> str:
        return base64.b64encode(chunk).decode("ascii")


class LocalChatJobStore(_StreamingJobStore[str]):
    _model_name = "local_chat"
    _priority = 100
    _error_code = "local_generation_failed"
    _chunk_key = "text"

    def _stream(
        self, model: Any, payload: dict, cancelled: threading.Event, emit: Callable[[str], None]
    ) -> None:
        model.generate_stream(
            list(payload.get("messages") or []),
            on_text=emit,
            cancelled=cancelled,
            max_new_tokens=int(payload.get("max_new_tokens") or 256),
            timeout_ms=payload.get("timeout_ms"),
        )

    def _serialize_chunk(self, chunk: str) -> str:
        return chunk

    def cancel(self, payload: dict) -> dict:
        with self._lock:
            job = self._jobs.pop(str(payload.get("job_id") or ""), None)
        if job is not None:
            self._stop_job(job)
        return {}


def register_local_chat_stream_services(
    bus: RuntimeBusProtocol,
    manager: ModelManager,
    scheduler: ModelInferenceScheduler,
    *,
    oom_retry: int = 0,
) -> LocalChatJobStore:
    jobs = LocalChatJobStore(manager, scheduler, oom_retry=oom_retry)
    bus.respond("model/local_generate_start", jobs.start)
    bus.respond("model/local_generate_next", jobs.next, lane="stream")
    bus.respond("model/local_generate_cancel", jobs.cancel, lane="control")
    return jobs


def register_inference_services(
    bus: RuntimeBusProtocol,
    manager: ModelManager,
    scheduler: ModelInferenceScheduler,
    *,
    oom_retry: int = 0,
    speech_scheduler: ModelInferenceScheduler | None = None,
) -> TtsJobStore | None:
    def run(
        model: str,
        callback: Callable[[Any], Any],
        *,
        lane: str,
        priority: int,
        deadline: float | None = None,
    ) -> Any:
        def execute() -> Any:
            return manager.run_inference(
                model,
                callback,
                oom_retry=oom_retry,
            )

        future = scheduler.submit(execute, lane=lane, priority=priority, deadline=deadline)
        if deadline is None:
            return future.result()
        try:
            return future.result(timeout=max(0.0, deadline - time.monotonic()))
        except TimeoutError:
            if future.done():
                return future.result()
            future.cancel()
            raise InferenceDeadlineExceededError() from None

    def vlm(payload: dict, *, question: bool = False) -> dict:
        raw_deadline = payload.get("deadline_monotonic_s")
        deadline = float(raw_deadline) if raw_deadline is not None else None
        if deadline is not None and not math.isfinite(deadline):
            raise ValueError("invalid_inference_deadline")
        try:
            if deadline is not None and time.monotonic() >= deadline:
                raise InferenceDeadlineExceededError()
            if manager.get_model_health("vlm")["runtime_state"] == "loading":
                return {"context": {
                    "topic": "", "summary": "", "content_type": "unknown", "key_points": [],
                    "can_answer": False, "degraded": True, "reason": "vlm_warming_up",
                }}
            raw = base64.b64decode(str(payload.get("image_png_b64") or ""))
            image = Image.open(io.BytesIO(raw)).convert("RGB")

            def infer(model: Any) -> dict:
                if deadline is not None and time.monotonic() >= deadline:
                    raise InferenceDeadlineExceededError()
                if question:
                    return model.understand_for_question(
                        image,
                        str(payload.get("question") or ""),
                        cache_key=payload.get("cache_key"),
                    )
                return model.understand(image, cache_key=payload.get("cache_key"))

            context = run(
                "vlm", infer, lane="interactive" if question else "background",
                priority=60 if question else 30, deadline=deadline,
            )
        except InferenceDeadlineExceededError as exc:
            context = {
                "topic": "", "summary": "", "content_type": "unknown", "key_points": [],
                "degraded": True, "reason": str(exc),
            }
            if question:
                context["can_answer"] = False
        return {"context": context}

    def stt(payload: dict) -> dict:
        partial = payload.get("partial") is True
        deadline = None
        if partial:
            now = time.monotonic()
            raw_deadline = payload.get("deadline_monotonic_s")
            deadline = float(raw_deadline) if raw_deadline is not None else now + 1.5
            if not math.isfinite(deadline) or deadline <= now:
                return {"text": ""}
        if payload.get("encoding") != "pcm_s16le":
            raise ValueError("unsupported_audio_encoding")
        pcm = np.frombuffer(
            base64.b64decode(str(payload.get("samples_b64") or "")),
            dtype="<i2",
        )
        samples = pcm.astype(np.float32) / 32767.0
        try:
            text = run(
                "stt",
                lambda model: model.recognize(samples, int(payload.get("sample_rate") or 16000)),
                lane="background" if partial else "interactive",
                priority=40 if partial else 90,
                deadline=deadline,
            )
        except InferenceDeadlineExceededError:
            return {"text": ""}
        return {"text": text}

    def local_generate(payload: dict) -> dict:
        text = run(
            "local_chat",
            lambda model: model.generate(
                list(payload.get("messages") or []),
                max_new_tokens=int(payload.get("max_new_tokens") or 256),
                timeout_ms=payload.get("timeout_ms"),
            ),
            lane="interactive",
            priority=100,
        )
        return {"text": text}

    def embed(payload: dict) -> dict:
        deadline = float(payload.get("deadline_monotonic_s", time.monotonic() + 15))
        if not math.isfinite(deadline):
            raise ValueError("invalid_inference_deadline")

        def infer(model):
            if time.monotonic() >= deadline:
                raise InferenceDeadlineExceededError()
            return model.embed(list(payload.get("texts") or []))

        if time.monotonic() >= deadline:
            raise InferenceDeadlineExceededError()
        # The embedding responder is already serialized, independent of the GPU queue.
        vectors = manager.run_inference("embedding", infer, oom_retry=oom_retry)
        return {"vectors": vectors}

    bus.respond("model/vlm_understand", lambda payload: vlm(payload))
    bus.respond(
        "model/vlm_understand_question",
        lambda payload: vlm(payload, question=True),
    )
    bus.respond("model/stt_recognize", stt)
    bus.respond("model/local_generate", local_generate)
    if "embedding" in manager.names():
        bus.respond("model/embed", embed, lane="embedding")

    tts_jobs = None
    if "tts" in manager.names():
        tts_jobs = TtsJobStore(manager, speech_scheduler or scheduler, oom_retry=oom_retry)
        bus.respond("model/tts_synthesize", tts_jobs.start)
        bus.respond("model/tts_next", tts_jobs.next, lane="stream")
        bus.respond("model/tts_cancel", tts_jobs.cancel, lane="control")
    return tts_jobs


def _required_model(model: str | None) -> str:
    if not model:
        raise ValueError("model_required")
    return model
