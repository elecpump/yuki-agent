import base64
import binascii
import io
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from hashlib import sha256
from typing import Any

from PIL import Image

from yuki.cognition.asr_session import AsrSession
from yuki.cognition.desktop_intent import compare_recent_scene
from yuki.cognition.frame_client import FrameClient
from yuki.cognition.situation import (
    build_situation_update,
    cache_key_for,
    deep_cache_key_for,
    frame_id_for,
    scroll_band,
    source_id_for,
)
from yuki.cognition.speech_buffer import SpeechSegmenter
from yuki.cognition.stt import SpeechRecognizer
from yuki.cognition.text_client import TextClient
from yuki.cognition.vlm import VisualUnderstander
from yuki.cognition.voiceprint import Voiceprint
from yuki.functions.screen import active_observation
from yuki.extensions.scenes import page_hint, progress
from yuki.logger import get_logger, get_situation_logger
from yuki.model_client import VlmClient
from yuki.topics import Topics

__all__ = [
    "DeepRateLimiter", "PerceptionPipeline", "build_pipeline", "cache_key_for",
    "decode_png_b64", "scroll_band",
]

logger = get_logger("yuki.cognition.pipeline")


def decode_png_b64(png_b64: str | bytes) -> Image.Image | None:
    try:
        raw = png_b64 if isinstance(png_b64, bytes) else base64.b64decode(png_b64)
        return Image.open(io.BytesIO(raw)).convert("RGB")
    except (ValueError, OSError):
        logger.warning("png decode failed")
        return None


class _PerceptionWorker:
    """Bounded FIFO. Previews keep only the latest job, completed utterances queue in order."""

    def __init__(self, name: str, *, capacity: int = 1) -> None:
        self._name = name
        self._condition = threading.Condition()
        self._pending: deque[tuple[Callable[..., None], tuple, dict]] = deque(maxlen=capacity)
        self._closed = False
        self._thread: threading.Thread | None = None

    def submit(self, fn: Callable[..., None], *args: Any, **kwargs: Any) -> None:
        with self._condition:
            if self._closed:
                return
            if len(self._pending) == self._pending.maxlen and len(self._pending) > 1:
                logger.warning("perception queue full, dropping oldest job", worker=self._name)
            self._pending.append((fn, args, kwargs))
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, daemon=True, name=self._name)
                self._thread.start()
            self._condition.notify()

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._pending and not self._closed:
                    self._condition.wait()
                if self._closed:
                    return
                job = self._pending.popleft()
            fn, args, kwargs = job
            try:
                fn(*args, **kwargs)
            except Exception:
                logger.exception("background perception job failed", worker=self._name)

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._pending.clear()
            self._condition.notify()
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)


class DeepRateLimiter:
    """Single arbiter for expensive VLM deep understanding attempts."""

    def __init__(self, interval_s: float = 300.0, clock: Callable[[], float] = time.monotonic) -> None:
        self._interval_s = max(0.0, float(interval_s))
        self._clock = clock
        self._last_deep: float | None = None
        self._lock = threading.Lock()

    def allow(self, *, bypass: bool = False, now: float | None = None) -> bool:
        now = self._clock() if now is None else now
        with self._lock:
            if bypass or self._last_deep is None or now - self._last_deep >= self._interval_s:
                self._last_deep = now
                return True
            return False


class PerceptionPipeline:
    """纯感知管线：产出结构化理解事件，不产生任何回复。

    发布 event/perception/situation_update 与 event/perception/user_utterance，
    由 Brain（DecisionHub）作为 context 消费并决策是否主动评论。
    """

    def __init__(
        self,
        vlm: VisualUnderstander,
        stt: SpeechRecognizer,
        frame_client: FrameClient,
        bus,
        speech_buffer: SpeechSegmenter | None = None,
        text_client: TextClient | None = None,
        text_summary_chars: int = 500,
        text_key_point_chars: int = 160,
        deep_interval_s: float = 300.0,
        user_bypass_rate_limit: bool = True,
        voiceprint: Voiceprint | None = None,
        continuous_listening: bool = False,
        listen_timeout_s: float = 10.0,
        listen_window_s: float = 5.0,
        pre_roll_s: float = 1.2,
        audio_sample_rate: int = 16000,
        audio_frame_ms: int = 20,
        clock: Callable[[], float] = time.monotonic,
        start_deep_timer: bool = True,
        start_asr_watchdog: bool = True,
        *,
        respond_to_verified_speech: bool = False,
        verified_interruption: bool = False,
        vlm_enabled: bool = True,
        background_vlm_enabled: bool = False,
        screen_element_extractor: Callable[[dict], dict] | None = None,
    ) -> None:
        self._vlm = vlm
        self._vlm_enabled = vlm_enabled
        self._stt = stt
        self._voiceprint = voiceprint
        self._respond_to_verified_speech = respond_to_verified_speech
        self._verified_interruption = verified_interruption and continuous_listening
        self._interruptible_reply: dict | None = None
        self._last_voice_result: dict | None = None
        self._resume_voice = False
        self._manual_until = 0.0
        self._frame_client = frame_client
        self._text_client = text_client or TextClient(bus)
        self._screen_element_extractor = screen_element_extractor
        self._bus = bus
        self._text_summary_chars = text_summary_chars
        self._text_key_point_chars = text_key_point_chars
        self._user_bypass_rate_limit = user_bypass_rate_limit
        self._clock = clock
        self._deep_interval_s = max(0.0, float(deep_interval_s))
        self._deep_limiter = DeepRateLimiter(self._deep_interval_s, clock=clock)
        self._observation_lock = threading.Lock()
        self._foreground_hwnd: int | None = None
        self._focus: dict = {}
        self._focus_generation = 0
        self._latest_observation: dict | None = None
        self._last_understood_frame: tuple[str, int, float | None] | None = None
        self._deep_timer_stop = threading.Event()
        self._deep_timer_thread: threading.Thread | None = None
        self._asr = AsrSession(
            continuous_listening=continuous_listening,
            listen_timeout_s=listen_timeout_s,
            listen_window_s=listen_window_s,
            pre_roll_s=pre_roll_s,
            audio_frame_ms=audio_frame_ms,
            clock=clock,
            speech_buffer=speech_buffer,
            on_utterance=self._on_utterance,
            on_partial_audio=self._on_partial_audio,
            on_partial_text=self._publish_asr_partial,
        )
        self._listen_timeout_s = max(0.0, float(listen_timeout_s))
        self._listen_window_s = max(0.0, float(listen_window_s))
        self._asr_lock = threading.RLock()  # 兼容旧测试访问
        self._asr_watchdog_stop = threading.Event()
        self._asr_watchdog_thread: threading.Thread | None = None
        self._audio_sample_rate = int(audio_sample_rate)
        self._audio_frame_ms = int(audio_frame_ms)
        self._fast_worker = _PerceptionWorker("yuki-cognition-fast_worker")
        self._deep_worker = (
            _PerceptionWorker("yuki-cognition-deep_worker")
            if vlm_enabled and background_vlm_enabled else None
        )
        self._stt_worker = _PerceptionWorker("yuki-cognition-stt", capacity=8)
        self._stt_preview_worker = _PerceptionWorker("yuki-cognition-stt-preview")
        if self._deep_worker is not None and start_deep_timer:
            self._start_deep_timer()
        if start_asr_watchdog:
            self._start_asr_watchdog()

    def _frame_for_payload(self, payload: dict) -> dict:
        if payload.get("frame_id") is not None and isinstance(self._frame_client, FrameClient):
            return self._frame_client.get_stored()
        return self._frame_client.get_latest()

    def _frame_matches_observation(self, payload: dict, frame: dict | None) -> bool:
        if payload.get("frame_id") is not None and (
            not frame or frame.get("frame_id") != payload["frame_id"]
            or (payload.get("frame_ts") is not None and payload["frame_ts"] != frame.get("ts"))
        ):
            return False
        payload_hwnd = self._int_or_none(payload.get("hwnd"))
        frame_hwnd = self._int_or_none(frame.get("hwnd")) if frame else None
        if payload_hwnd is not None and frame_hwnd is not None:
            return payload_hwnd == frame_hwnd
        return True

    @staticmethod
    def _int_or_none(value) -> int | None:
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _on_utterance(self, samples) -> None:
        session_id = self._asr.session_id
        follow_up = self._asr.in_conversation()
        if not self._asr.consume_utterance(session_id):
            return
        self._stt_worker.submit(self._recognize_utterance, samples, session_id, follow_up)

    def _on_partial_audio(self, samples) -> None:
        if self._voiceprint and self._voiceprint.filtering:
            return
        ticket = self._asr.partial_ticket()
        if ticket is not None:
            self._stt_preview_worker.submit(self._recognize_partial, samples, ticket)

    def _recognize_partial(self, samples, ticket: tuple[int, int]) -> None:
        if self._asr.partial_ticket() != ticket:
            return
        recognize = getattr(self._stt, "recognize_partial", self._stt.recognize)
        try:
            text = str(recognize(samples, sample_rate=self._audio_sample_rate) or "").strip()
        except Exception:
            logger.debug("partial speech recognition failed", exc_info=True)
            return
        self._asr.publish_partial(ticket, text)

    def _publish_asr_partial(self, session_id: int, text: str) -> None:
        self._bus.publish(Topics.ASR_PARTIAL, {"session_id": session_id, "text": text, "ts": time.time()})

    def _recognize_utterance(
        self, samples, session_id: int | None = None, follow_up: bool = False
    ) -> None:
        outcome = "stale_session"
        try:
            speaker = self._check_speaker(samples, session_id) if self._voiceprint else "unverified"
            if speaker not in {"matched", "unverified"}:
                outcome = speaker
                return
            playing = self._interruptible_reply
            if playing is not None and speaker != "matched":
                outcome = "unverified"
                return
            try:
                transcript = self._stt.recognize(samples, sample_rate=self._audio_sample_rate)
                text = (transcript or "").strip()
            except Exception:
                outcome = "stt_error"
                logger.exception("stt recognition failed")
                return
            if not text:
                outcome = "empty_transcript"
                return
            if not self._asr.accept_transcript(
                session_id, text, follow_up=follow_up,
                verified_speech=(
                    self._respond_to_verified_speech or playing is not None
                ) and speaker == "matched",
            ):
                outcome = "not_addressed"
                return
            if playing is not None and self._interruptible_reply is playing:
                self._bus.publish(Topics.VOICE_INTERRUPT, {"reply_id": playing.get("reply_id")})
            self._bus.publish(Topics.USER_UTTERANCE, {
                "text": text,
                "duration_s": round(len(samples) / self._audio_sample_rate, 2),
                "ts": time.time(),
            })
            outcome = "accepted"
        finally:
            with self._asr_lock:
                if self._asr.is_current(session_id):
                    self._last_voice_result = {"reason": outcome, "ts": time.time()}
                self._asr.finish(session_id)

    def _process_content_ready_fast(self, topic: str, payload: dict) -> None:
        frame = self._frame_for_payload(payload) or {}
        if frame_id_for(payload, frame) is None:
            return
        if not self._frame_matches_observation(payload, frame):
            return
        context = self._understand_observation_fast(payload, frame)
        if context is None:
            return
        update = build_situation_update(
            payload,
            frame,
            context,
            layer="fast",
            confidence=context.get("confidence", 0.6),
        )
        with self._observation_lock:
            if self._latest_observation is payload:
                self._publish_situation(update)

    def _process_content_ready_deep_if_needed(self, topic: str, payload: dict) -> None:
        frame = self._frame_for_payload(payload)
        if not self._frame_matches_observation(payload, frame):
            return
        if frame_id_for(payload, frame or {}) is None:
            return
        if payload.get("reason") != "visual_change":
            evidence = self._safe_text_evidence(payload, frame)
            if not self._needs_deep(evidence):
                return
        self._process_content_ready_deep(topic, payload, frame=frame, bypass=False)

    def _process_content_ready_deep(
        self,
        topic: str,
        payload: dict,
        *,
        frame: dict | None = None,
        bypass: bool = False,
    ) -> dict | None:
        if frame is None:
            frame = self._frame_for_payload(payload) or {}
        frame_id = frame_id_for(payload, frame)
        if frame_id is None:
            return None
        if not self._frame_matches_observation(payload, frame):
            logger.info(
                "deep understanding skipped: latest frame window mismatch",
                source_id=source_id_for(payload),
            )
            return None
        source_id = source_id_for(payload)
        frame_key = (source_id, frame_id, frame.get("ts", payload.get("frame_ts")))
        with self._observation_lock:
            if self._latest_observation is not None and self._latest_observation is not payload:
                return None
            if frame_key == self._last_understood_frame:
                return None
        if not self._deep_limiter.allow(bypass=bypass):
            logger.info("deep understanding skipped by rate limit", source_id=source_id)
            return None
        context = self._understand_observation_deep(payload, frame)
        if context is None:
            context = {"topic": "", "summary": "", "content_type": "unknown",
                       "key_points": [], "degraded": True, "reason": "no_frame"}
        update = build_situation_update(
            payload,
            frame,
            context,
            layer="deep",
            confidence=0.0 if context.get("degraded") else 0.85,
            reason=context.get("reason", ""),
        )
        with self._observation_lock:
            if self._latest_observation is not None and self._latest_observation is not payload:
                return None
            if not update["degraded"]:
                self._last_understood_frame = frame_key
            self._publish_situation(update)
        return update

    def _safe_text_evidence(self, payload: dict, frame: dict | None) -> dict:
        try:
            return self._text_client.get_for_observation(payload, frame)
        except Exception:
            logger.exception("fast text evidence failed")
            return {"text": "", "degraded": True, "reason": "text_failed"}

    def _understand_observation_fast(self, payload: dict, frame: dict | None) -> dict | None:
        evidence = self._safe_text_evidence(payload, frame)
        text = str(evidence.get("text", "") or "")
        if text:
            return self._context_from_text(evidence, payload)

        return {
            "topic": "",
            "summary": "",
            "content_type": "unknown",
            "key_points": [],
            "degraded": True,
            "reason": evidence.get("reason", "no_text") or "no_text",
            "confidence": 0.0,
        }

    def _understand_observation_deep(
        self, payload: dict, frame: dict | None, *, question: str | None = None,
    ) -> dict | None:
        if not frame or not frame.get("png"):
            return None
        png = frame["png"]
        request = active_observation.get()
        remote = isinstance(self._vlm, VlmClient)
        comparison = bool(question and compare_recent_scene(question))
        corner = re.search(r"(?:放大|仔细看).{0,6}(左上|右上|左下|右下)", question or "")
        if (remote and not comparison and not corner and isinstance(png, bytes)
                and len(png) <= self._vlm.max_png_bytes):
            image = png
            fingerprint = "png:" + sha256(png).hexdigest()
        else:
            image = decode_png_b64(png)
            if image is None:
                return {"topic": "", "degraded": True, "reason": "decode_failed"}
            if comparison:
                previous = decode_png_b64(frame["previous_png"]) if frame.get("previous_png") else None
                if not previous:
                    return {"degraded": True, "reason": "no_previous_scene"}
                image.thumbnail((768, 432))
                pair = Image.new("RGB", (previous.width + image.width, max(previous.height, image.height)))
                pair.paste(previous)
                pair.paste(image, (previous.width, 0))
                image = pair
                age = frame.get("previous_age_s")
                question = (
                    f"左图为约 {age} 秒前，右图为现在。只能比较两帧可见差异。{question}"
                    "按「之前：…；现在：…」逐帧列全所问各项。若问位置，每帧都要"
                    "说明目标在同一个固定参照物的哪一侧，不能把拼图排列当作运动。"
                )
            elif corner:
                x = 0 if "左" in corner[1] else image.width * 2 // 5
                y = 0 if "上" in corner[1] else image.height * 2 // 5
                image = image.crop((x, y, x + image.width - image.width * 2 // 5,
                                    y + image.height - image.height * 2 // 5))
                question = f"截图已裁剪至原窗口{corner[1]}区域。{question}"
            fingerprint = f"{image.width}x{image.height}:{sha256(image.tobytes()).hexdigest()}"
        cache_key = deep_cache_key_for(payload, image_fingerprint=fingerprint, question=question)
        if question is not None:
            if remote and request:
                return self._vlm.understand_for_question(
                    image, question, cache_key=cache_key, deadline=request.deadline,
                )
            return self._vlm.understand_for_question(image, question, cache_key=cache_key)
        return self._vlm.understand(image, cache_key=cache_key)

    def _understand_observation(self, payload: dict, frame: dict | None) -> dict | None:
        context = self._understand_observation_fast(payload, frame)
        if not self._vlm_enabled or (context is not None and not context.get("degraded")):
            return context
        deep_context = self._understand_observation_deep(payload, frame)
        return deep_context if deep_context is not None else context

    def _context_from_text(self, evidence: dict, payload: dict) -> dict:
        text = self._normalize_text(str(evidence.get("text", "")))
        title = str(evidence.get("title") or payload.get("title") or "").strip()
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        topic = self._topic_from_text(title, lines)
        summary = text[: self._text_summary_chars]
        points = [
            line[: self._text_key_point_chars]
            for line in lines
            if self._looks_like_key_point(line)
        ][:5]
        if not points:
            points = [line[: self._text_key_point_chars] for line in lines[:5]]
        return {
            "topic": topic,
            "summary": summary,
            "content_type": f"text/{evidence.get('source', 'unknown')}",
            "page_hint": page_hint(evidence.get("url", "")),
            "scroll_percent": progress(evidence.get("scroll_percent")),
            "key_points": points,
            "confidence": 0.55 if evidence.get("source") == "ocr" else 0.6,
            "degraded": False,
            "reason": f"text_{evidence.get('source', 'unknown')}",
        }

    def _normalize_text(self, text: str) -> str:
        text = re.sub(r"[ \t\r\f\v]+", " ", text or "")
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

    def _topic_from_text(self, title: str, lines: list[str]) -> str:
        if title:
            return title[:80]
        for line in lines:
            if 4 <= len(line) <= 80:
                return line[:80]
        return (lines[0] if lines else "")[:80]

    def _looks_like_key_point(self, line: str) -> bool:
        stripped = line.lstrip()
        if stripped.startswith(("#", "-", "*", "•")):
            return True
        return bool(re.match(r"^\d+[.)]", stripped))

    def on_content_ready(self, topic: str, payload: dict) -> None:
        payload = dict(payload)
        with self._observation_lock:
            self._latest_observation = payload
            self._fast_worker.submit(self._process_content_ready_fast, topic, payload)
            if self._deep_worker is not None:
                self._deep_worker.submit(self._process_content_ready_deep_if_needed, topic, payload)

    def on_focus_changed(self, topic: str, payload: dict) -> None:
        hwnd = self._int_or_none(payload.get("hwnd"))
        if hwnd is not None:
            with self._observation_lock:
                self._foreground_hwnd = hwnd
                self._focus = {k: payload[k] for k in ("hwnd", "app", "title", "url") if k in payload}
                self._focus_generation += 1
                self._latest_observation = None
        if payload.get("content_ready_deferred"):
            return
        self.on_content_ready(topic, payload)

    def _publish_situation(self, data: dict) -> None:
        data.setdefault("source_id", "unknown")
        data.setdefault("scroll_band", "unknown")
        data.setdefault("key_points", [])
        data.setdefault("layer", "fast")
        data.setdefault("confidence", 0.0)
        data.setdefault("ts", time.time())
        self._bus.publish(Topics.SITUATION_UPDATE, data)
        get_situation_logger().info(
            "situation",
            **{
                key: data[key]
                for key in ("source_id", "topic", "summary", "layer", "degraded")
                if key in data
            },
        )

    def _check_speaker(self, samples, session_id: int | None) -> str:
        vp = self._voiceprint
        with self._asr_lock:
            if not self._asr.is_current(session_id):
                return "stale_session"
            if not vp.filtering:
                return "unverified"
            if vp.mode == "idle" and self._clock() < self._manual_until:
                self._manual_until = 0.0
                return "unverified"
            if vp.broken and vp.mode == "idle":
                return "voiceprint_unavailable"
        # Model loading and CPU inference must not block stop/cancel.
        try:
            vector = vp.measure(samples)
        except Exception:
            logger.exception("voiceprint extraction failed")
            with self._asr_lock:
                if self._asr.is_current(session_id):
                    vp.score = None
                    vp.message = "声纹提取失败，请检查 CAM++ 模型和语音依赖"
            return "voiceprint_error"
        with self._asr_lock:
            if not self._asr.is_current(session_id):
                return "stale_session"
            if vp.accept(vector):
                return "matched"
            if vp.mode != "idle":
                return "voiceprint_setup"
            return "too_short" if vector is None else "voiceprint_mismatch"

    def voiceprint_control(self, payload: dict) -> dict:
        vp = self._voiceprint
        if vp is None:
            return {"error": "语音识别未启用"}
        with self._asr_lock:
            action = payload.get("action", "status")
            if action == "status":
                return vp.status()
            if self._asr.state == "tts" or self._interruptible_reply is not None:
                return {"error": "请等 Yuki 说完再操作"}
            was_idle = vp.mode == "idle"
            if was_idle:
                self._resume_voice = self._asr.snapshot()["active"]
            try:
                vp.command(action, payload.get("level"))
            except ValueError as exc:
                return {"error": str(exc)}
            except OSError:
                return {"error": "无法写入或删除本地声纹文件"}
            self._manual_until = 0.0
            self._asr.restart(vp.mode != "idle" or self._resume_voice)
            return vp.status()

    def on_awake(self, topic: str, payload: dict) -> None:
        with self._asr_lock:
            if self._voiceprint and self._voiceprint.mode != "idle":
                return
            if self._interruptible_reply is not None:
                return
            if payload.get("source") == "hotkey" and self._asr.state != "tts":
                self._manual_until = self._clock() + 10
            pre_roll = self._asr.begin()
            for samples in pre_roll:
                self._asr.add_frame(samples)

    def voice_status(self) -> dict:
        with self._asr_lock:
            status = self._asr.snapshot()
            if self._respond_to_verified_speech:
                status["respond_to_verified_speech"] = True
            if self._last_voice_result is not None:
                status["last_result"] = self._last_voice_result.copy()
            return status

    def cancel_voice(self) -> dict:
        with self._asr_lock:
            self._manual_until = 0.0
            if self._voiceprint:
                self._voiceprint.stop()
            return self._asr.cancel()

    def on_mic(self, topic: str, payload: dict) -> None:
        import numpy as np
        native = payload.get("samples")
        if native is not None:
            samples = np.asarray(native, dtype=np.float32).reshape(-1)
        else:
            pcm_b64 = payload.get("pcm", "")
            if not pcm_b64:
                return
            try:
                raw = base64.b64decode(pcm_b64)
            except (TypeError, ValueError, binascii.Error):
                logger.warning("mic frame decode failed")
                return
            samples = np.frombuffer(raw, dtype=np.float32)
        self._asr.feed(samples)

    def on_tts_speaking(self, topic: str, payload: dict) -> None:
        with self._asr_lock:
            self._manual_until = 0.0
            if self._voiceprint and self._voiceprint.mode != "idle":
                self._voiceprint.stop()
                self._asr.restart(self._resume_voice)
            allowed = bool(
                self._verified_interruption and self._voiceprint
                and self._voiceprint.status()["enrolled"] and not self._voiceprint.broken
            )
            self._interruptible_reply = payload if allowed else None
            self._asr.enter_tts(allow_interruption=allowed)

    def on_tts_finished(self, topic: str, payload: dict) -> None:
        with self._asr_lock:
            self._interruptible_reply = None
            self._asr.exit_tts()

    def check_asr_due(self) -> bool:
        with self._asr_lock:
            vp = self._voiceprint
            if vp and vp.mode != "idle":
                if vp.clock() >= vp.deadline:
                    self.voiceprint_control({"action": "cancel"})
                    vp.message = "操作超时，未保存的样本已清除"
                    return True
                return False
            return self._asr.check_due()

    def understand_screen(self) -> dict:
        frame = self._frame_client.get_latest()
        if not frame or not frame.get("png"):
            return {"topic": "", "degraded": True, "reason": "no_frame"}
        payload = {
            "reason": "awake",
            "frame_id": frame.get("frame_id") if frame else None,
            "hwnd": frame.get("hwnd") if frame else None,
        }
        context = self._understand_observation(payload, frame)
        if context is None:
            return {"topic": "", "degraded": True, "reason": "no_frame"}
        return context

    def latest_frame(self) -> dict:
        request = active_observation.get()
        if request is None:
            return self._frame_client.get_latest()
        if request.frame is None:
            with self._observation_lock:
                request.target = dict(self._focus)
                request.focus_generation = self._focus_generation
            request.frame = {}
            if compare_recent_scene(request.question) and isinstance(self._frame_client, FrameClient):
                frame = self._frame_client.get_comparison()
            else:
                frame = self._frame_client.get_latest()
            if frame and self._frame_matches_foreground(frame):
                request.frame = frame
            elif frame:
                request.target = {}
        return request.frame

    def screen_elements(self) -> dict:
        if self._screen_element_extractor is None:
            return {"elements": [], "degraded": True, "reason": "omniparser_disabled"}

        frame = self.latest_frame()
        if not frame or not frame.get("png"):
            return {"elements": [], "degraded": True, "reason": "no_frame"}
        if self._frame_matches_foreground(frame):
            result = self._screen_element_extractor(frame)
            if self._frame_matches_foreground(frame):
                return result
        return {
            "source": "omniparser", "frame_id": frame.get("frame_id"),
            "hwnd": frame.get("hwnd"), "frame_ts": frame.get("ts"),
            "elements": [], "degraded": True, "reason": "frame_window_mismatch",
        }

    def _frame_matches_foreground(self, frame: dict) -> bool:
        with self._observation_lock:
            request = active_observation.get()
            if request and request.focus_generation != self._focus_generation:
                request.target = {}
                return False
            return self._foreground_hwnd is None or frame.get("hwnd") == self._foreground_hwnd

    @property
    def frame_client(self) -> FrameClient:
        return self._frame_client

    @property
    def vlm(self) -> VisualUnderstander:
        return self._vlm

    @property
    def stt(self) -> SpeechRecognizer:
        return self._stt

    @property
    def speech_buffer(self) -> SpeechSegmenter:
        return self._asr.speech_buffer

    def current_text(self) -> dict:
        frame = self.latest_frame()
        if not frame or frame.get("frame_id") is None or not frame.get("png"):
            return {"text": "", "degraded": True, "reason": "no_frame"}
        mismatch = {"text": "", "degraded": True, "reason": "frame_window_mismatch"}
        if not self._frame_matches_foreground(frame):
            return mismatch
        request = active_observation.get()
        payload = {
            **self._focus, "reason": "tool_call",
            "defer_ocr": bool(request and request.defer_ocr and self._vlm_enabled),
            "locate_control": bool(request and re.search(
                r"按钮|控件|图标|位置|布局|button|icon|layout", request.question, re.IGNORECASE,
            )),
            "whole_page": bool(request and re.search(
                r"整页|全文|整个页面|整篇|whole page|entire page", request.question, re.IGNORECASE,
            )),
            "frame_id": frame["frame_id"], "hwnd": frame.get("hwnd"),
        }
        if request:
            payload["deadline_monotonic_s"] = request.deadline
        if request and not payload["whole_page"] and not payload["locate_control"]:
            corners = re.findall(r"(?:左|右)(?:上|下)角", request.question)
            if len(corners) == 1 and re.search(r"编号|批次|号码|版本号|时间|读出", request.question):
                payload["ocr_corner"] = corners[0]
        evidence = self._safe_text_evidence(payload, frame)
        if not self._frame_matches_foreground(frame) or not self._frame_matches_observation(
            evidence, frame,
        ):
            return mismatch
        if request:
            request.lines = evidence.get("lines")
        return evidence or {"text": "", "degraded": True, "reason": "text_unavailable"}

    def understand_screen_deep(
        self, *, bypass_rate_limit: bool | None = None, question: str | None = None,
    ) -> dict:
        if not self._vlm_enabled:
            return {"topic": "", "degraded": True, "reason": "vlm_disabled"}
        frame = self.latest_frame()
        if not frame or not frame.get("png"):
            return {"topic": "", "degraded": True, "reason": "no_frame"}
        if not self._frame_matches_foreground(frame):
            return {"topic": "", "degraded": True, "reason": "frame_window_mismatch"}
        payload = {
            "reason": "user_request",
            "frame_id": frame.get("frame_id") if frame else None,
            "hwnd": frame.get("hwnd") if frame else None,
        }
        frame_id = frame_id_for(payload, frame or {})
        if frame_id is None:
            return {"topic": "", "degraded": True, "reason": "no_frame"}
        bypass = self._user_bypass_rate_limit if bypass_rate_limit is None else bypass_rate_limit
        if not self._deep_limiter.allow(bypass=bypass):
            return {"topic": "", "degraded": True, "reason": "rate_limited"}
        frame_ts = frame.get("ts")
        payload["source_id"] = f"frame:{payload['hwnd']}:{frame_id}:{frame_ts}"
        question = (question or "").strip() or None
        if question and not compare_recent_scene(question) and not re.search(
            r"刚才|之前|上次|变化过程|earlier|previous", question, re.IGNORECASE,
        ):
            payload["source_id"] = f"window:{payload['hwnd']}:{self._focus_generation}"
        context = self._understand_observation_deep(payload, frame, question=question)
        if not self._frame_matches_foreground(frame):
            return {"topic": "", "degraded": True, "reason": "frame_window_mismatch"}
        if context is None:
            return {"topic": "", "degraded": True, "reason": "no_frame"}
        return {**context, "frame_id": frame_id, "hwnd": payload["hwnd"], "frame_ts": frame_ts}

    def check_deep_due(self) -> None:
        with self._observation_lock:
            if self._deep_worker is not None and self._latest_observation is not None:
                self._deep_worker.submit(
                    self._process_content_ready_deep, Topics.CONTENT_READY, self._latest_observation,
                )

    def warmup_vlm(self) -> None:
        if self._vlm_enabled:
            self._vlm.warmup()

    def warmup_stt(self) -> None:
        warmup = getattr(self._stt, "warmup", None)
        if callable(warmup):
            warmup()

    def close(self) -> None:
        self._asr_watchdog_stop.set()
        if self._asr_watchdog_thread is not None and self._asr_watchdog_thread.is_alive():
            self._asr_watchdog_thread.join(timeout=2.0)
        self._deep_timer_stop.set()
        if self._deep_timer_thread is not None and self._deep_timer_thread.is_alive():
            self._deep_timer_thread.join(timeout=2.0)
        self._fast_worker.close()
        if self._deep_worker is not None:
            self._deep_worker.close()
        self._asr.cancel()
        close_buffer = getattr(self.speech_buffer, "close", None)
        if callable(close_buffer):
            close_buffer()
        self._stt_preview_worker.close()
        self._stt_worker.close()

    def _needs_deep(self, evidence: dict) -> bool:
        text = str(evidence.get("text", "") or "").strip()
        if not text:
            return True
        if evidence.get("degraded"):
            return True
        confidence = evidence.get("confidence")
        try:
            return float(confidence) < 0.6
        except (TypeError, ValueError):
            return False

    def _start_deep_timer(self) -> None:
        if self._deep_interval_s <= 0:
            return

        def run() -> None:
            while not self._deep_timer_stop.wait(self._deep_interval_s):
                self.check_deep_due()

        self._deep_timer_thread = threading.Thread(
            target=run,
            daemon=True,
            name="yuki-cognition-deep-timer",
        )
        self._deep_timer_thread.start()

    def _start_asr_watchdog(self) -> None:
        if not self._voiceprint and self._listen_timeout_s <= 0 and self._listen_window_s <= 0:
            return

        def run() -> None:
            while not self._asr_watchdog_stop.wait(0.1):
                self.check_asr_due()

        self._asr_watchdog_thread = threading.Thread(
            target=run,
            daemon=True,
            name="yuki-cognition-asr-watchdog",
        )
        self._asr_watchdog_thread.start()


def build_pipeline(
    bus,
    *,
    vlm=None,
    stt=None,
    frame_client=None,
    speech_buffer=None,
    text_client=None,
    text_summary_chars: int = 500,
    text_key_point_chars: int = 160,
    deep_interval_s: float = 300.0,
    user_bypass_rate_limit: bool = True,
    voiceprint: Voiceprint | None = None,
    continuous_listening: bool = False,
    respond_to_verified_speech: bool = False,
    verified_interruption: bool = False,
    listen_timeout_s: float = 10.0,
    listen_window_s: float = 5.0,
    pre_roll_s: float = 1.2,
    vlm_enabled: bool = True,
    background_vlm_enabled: bool = False,
    screen_element_extractor: Callable[[dict], dict] | None = None,
) -> PerceptionPipeline:
    pipeline = PerceptionPipeline(
        vlm=vlm or VisualUnderstander(),
        stt=stt or SpeechRecognizer(),
        voiceprint=voiceprint,
        respond_to_verified_speech=respond_to_verified_speech,
        verified_interruption=verified_interruption,
        frame_client=frame_client or FrameClient(bus),
        bus=bus,
        speech_buffer=speech_buffer,
        text_client=text_client,
        text_summary_chars=text_summary_chars,
        text_key_point_chars=text_key_point_chars,
        deep_interval_s=deep_interval_s,
        user_bypass_rate_limit=user_bypass_rate_limit,
        continuous_listening=continuous_listening,
        listen_timeout_s=listen_timeout_s,
        listen_window_s=listen_window_s,
        pre_roll_s=pre_roll_s,
        vlm_enabled=vlm_enabled,
        background_vlm_enabled=background_vlm_enabled,
        screen_element_extractor=screen_element_extractor,
    )
    bus.subscribe(Topics.CONTENT_READY, pipeline.on_content_ready)
    bus.subscribe(Topics.FOCUS_CHANGED, pipeline.on_focus_changed)
    bus.subscribe(Topics.AWAKE, pipeline.on_awake)
    bus.subscribe(Topics.MIC, pipeline.on_mic)
    bus.subscribe(Topics.TTS_SPEAKING, pipeline.on_tts_speaking)
    bus.subscribe(Topics.TTS_FINISHED, pipeline.on_tts_finished)
    return pipeline
