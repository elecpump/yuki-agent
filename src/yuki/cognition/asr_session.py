import re
import threading
import time
from collections import deque
from collections.abc import Callable

from yuki.cognition.speech_buffer import SpeechBuffer, SpeechSegmenter
from yuki.logger import get_logger

logger = get_logger("yuki.cognition.asr_session")


# Only promote likely direct addresses to user turns. Ambient transcripts
# stay local and do not reach the chat, memory or proactive event handlers.
_DIRECT_ADDRESS = re.compile(
    r"^(?:(?:你好|嗨|嘿|喂|哈喽|hey|hi)[\W_]*)?"
    r"(?:yuki(?![a-z])|优姬|优纪|由纪|尤奇|柚希|小雪)"
    r"|^(?:请问一下|请问你|(?:请|麻烦)?你?(?:能不能|可以|能)?帮我|你觉得|你怎么看)",
    re.IGNORECASE,
)


class AsrSession:
    """ASR 状态机：idle→listening→speaking/processing→idle，含 pre-roll 与超时回退。

    从 PerceptionPipeline 拆出；不依赖 bus/topic，纯逻辑可测。
    """

    def __init__(
        self,
        *,
        continuous_listening: bool = False,
        listen_timeout_s: float = 10.0,
        listen_window_s: float = 5.0,
        pre_roll_s: float = 1.2,
        audio_frame_ms: int = 20,
        clock: Callable[[], float] = time.monotonic,
        speech_buffer: SpeechSegmenter | None = None,
        on_utterance=None,
        on_partial_audio=None,
        on_partial_text: Callable[[int, str], None] | None = None,
    ) -> None:
        self._listen_timeout_s = max(0.0, float(listen_timeout_s))
        self._listen_window_s = max(0.0, float(listen_window_s))
        self._clock = clock
        self._lock = threading.RLock()
        self._speech_buffer = speech_buffer or SpeechBuffer(on_utterance=on_utterance)
        if speech_buffer is not None and on_utterance is not None:
            try:
                self._speech_buffer.on_utterance = on_utterance
            except Exception:
                logger.warning("speech buffer utterance rewire failed", exc_info=True)
        if hasattr(self._speech_buffer, "on_partial"):
            self._speech_buffer.on_partial = on_partial_audio
        self._on_partial_text = on_partial_text
        self._partial_revision = 0
        self._partial_text = ""
        pre_roll_frames = int(max(0.0, float(pre_roll_s)) * 1000 / max(1, int(audio_frame_ms)))
        self._pre_roll: deque = deque(maxlen=pre_roll_frames)
        self._state = "idle"
        self._listening = False
        self._generation = 0
        self._session_id: int | None = None
        self._last_activity = self._clock()
        self._current_timeout_s = self._listen_timeout_s
        self._continuous = continuous_listening
        self._armed = continuous_listening
        self._open_until = 0.0
        self._reply_deadline = 0.0
        self._speech_started: float | None = None
        if continuous_listening:
            self.begin(automatic=True)

    @property
    def state(self) -> str:
        return self._state

    @property
    def session_id(self) -> int | None:
        return self._session_id

    @property
    def speech_buffer(self) -> SpeechSegmenter:
        return self._speech_buffer

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "state": self._state,
                "session_id": self._session_id,
                "active": self._state in {"listening", "speaking", "processing"},
            }

    def cancel(self) -> dict:
        with self._lock:
            self._armed = False
            self._open_until = 0.0
            self._reply_deadline = 0.0
            self.return_to_idle()
            self._pre_roll.clear()
            return self.snapshot()

    def restart(self, active: bool) -> None:
        """Discard queued audio and transcripts across voiceprint mode changes."""
        with self._lock:
            self.cancel()
            if active:
                self._armed = self._continuous
                self.begin(automatic=True)

    def begin(self, *, automatic: bool = False) -> list:
        """on_awake：idle→listening，返回需回灌的 pre-roll 帧。"""
        with self._lock:
            if self._continuous and not automatic and self._state != "tts":
                self._armed = True
                self._open_until = self._clock() + self._listen_timeout_s
            if self._state != "idle":
                return []
            self._generation += 1
            self._session_id = self._generation
            self._state = "listening"
            self._speech_started = None
            self._listening = True
            self._last_activity = self._clock()
            self._current_timeout_s = self._listen_timeout_s
            pre_roll = list(self._pre_roll)
            self._speech_buffer.reset()
            return pre_roll

    def feed(self, samples) -> bool:
        """on_mic：累积 pre-roll；listening 时同时入 speech buffer，返回是否 listening。"""
        with self._lock:
            if self._state == "tts":
                return False
            if not self._continuous:
                self._pre_roll.append(samples)
            if not self._listening:
                return False
            self._add_frame_locked(samples)
            return True

    def add_frame(self, samples) -> None:
        with self._lock:
            if not self._listening:
                return
            self._add_frame_locked(samples)

    def _add_frame_locked(self, samples) -> None:
        self._speech_buffer.add_frame(samples)
        if self._listening and self.has_speech() and self._speech_started is None:
            self._speech_started = self._clock()
        if self._listening and self._state != "processing" and self.has_speech():
            self._state = "speaking"
            self._last_activity = self._clock()

    def has_speech(self) -> bool:
        has_speech = getattr(self._speech_buffer, "has_speech", None)
        if callable(has_speech):
            return bool(has_speech())
        speech = getattr(self._speech_buffer, "_speech", None)
        return bool(speech)

    def consume_utterance(self, session_id: int | None) -> bool:
        """_on_utterance 前段：确认当前会话后置为 processing。"""
        with self._lock:
            if not self._listening or self._session_id != session_id:
                return False
            self._partial_revision += 1
            self._speech_started = None
            self._state = "processing"
            self._last_activity = self._clock()
            return True

    def is_current(self, session_id: int | None) -> bool:
        with self._lock:
            if session_id is None:
                return False
            return self._listening and self._session_id == session_id

    def in_conversation(self) -> bool:
        # Use speech onset so a long answer can finish after the window expires.
        with self._lock:
            start = self._speech_started
            return (self._clock() if start is None else start) < self._open_until

    def accept_transcript(
        self, session_id: int | None, text: str, *,
        follow_up: bool = False, verified_speech: bool = False,
    ) -> bool:
        with self._lock:
            if not self.is_current(session_id):
                return False
            if not self._continuous:
                return True
            if not (verified_speech or follow_up or _DIRECT_ADDRESS.match(text.strip())):
                return False
            self._open_until = self._clock() + self._listen_window_s
            self._reply_deadline = self._clock() + 30.0
            return True

    def partial_ticket(self) -> tuple[int, int] | None:
        with self._lock:
            if self._continuous and not self.in_conversation():
                return None
            if self._session_id is None or self._state not in {"listening", "speaking"}:
                return None
            return self._session_id, self._partial_revision

    def publish_partial(self, ticket: tuple[int, int], text: str) -> None:
        with self._lock:
            if self._on_partial_text is None or self.partial_ticket() != ticket:
                return
            if text and text != self._partial_text:
                self._partial_text = text
                self._on_partial_text(ticket[0], text)

    def _clear_partial(self) -> None:
        self._partial_revision += 1
        if self._partial_text and self._session_id is not None and self._on_partial_text:
            self._partial_text = ""
            self._on_partial_text(self._session_id, "")

    def finish(self, session_id: int | None) -> None:
        """_finish_stt_session：识别完成后回 listening 或保持 speaking。"""
        with self._lock:
            if session_id is not None and self._session_id != session_id:
                return
            if not self._listening:
                return
            self._clear_partial()
            if self.has_speech():
                self._state = "speaking"
                return
            self._state = "listening"
            self._last_activity = self._clock()
            self._current_timeout_s = self._listen_window_s

    def check_due(self) -> bool:
        with self._lock:
            if self._continuous or self._state != "listening":
                return False
            if self._current_timeout_s <= 0:
                return False
            if self._clock() - self._last_activity < self._current_timeout_s:
                return False
            self.return_to_idle()
            return True

    def return_to_idle(self) -> None:
        with self._lock:
            if self._state == "tts":
                return
            self._clear_partial()
            self._generation += 1
            self._session_id = None
            self._state = "idle"
            self._listening = False
            self._current_timeout_s = self._listen_timeout_s
            self._speech_buffer.reset()

    def enter_tts(self, *, allow_interruption: bool = False) -> None:
        """Discard mic history and optionally start a fresh verified listening session."""
        with self._lock:
            if self._state == "tts":
                return
            self._clear_partial()
            self._generation += 1
            self._session_id = None
            self._state = "tts"
            self._listening = False
            self._current_timeout_s = self._listen_timeout_s
            self._pre_roll.clear()
            self._speech_buffer.reset()
            if allow_interruption and self._armed and self._continuous:
                self._state = "idle"
                self.begin(automatic=True)

    def exit_tts(self) -> None:
        """Resume continuous listening in a fresh session unless cancelled."""
        with self._lock:
            if self._state != "tts":
                if self._armed and self._listening and self._clock() < self._reply_deadline:
                    self._open_until = self._clock() + self._listen_window_s
                    self._reply_deadline = 0.0
                return
            self._generation += 1
            self._session_id = None
            self._state = "idle"
            self._listening = False
            self._current_timeout_s = self._listen_timeout_s
            self._pre_roll.clear()
            self._speech_buffer.reset()
            if self._armed:
                if self._clock() < self._reply_deadline:
                    self._open_until = self._clock() + self._listen_window_s
                self._reply_deadline = 0.0
                self.begin(automatic=True)

    def reset(self) -> None:
        with self._lock:
            self._clear_partial()
            self._pre_roll.clear()
            self._speech_buffer.reset()
