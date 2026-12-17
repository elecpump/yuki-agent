import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import ClassVar

from yuki.logger import get_logger
from yuki.topics import Topics

logger = get_logger("yuki.interaction.tts_controller")


class EmotionMapper:
    _VECTORS: ClassVar[dict[str, list[float]]] = {
        "joy": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "anger": [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "sadness": [0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "anxiety": [0.0, 0.0, 0.0, 0.6, 0.0, 0.4, 0.0, 0.0],
        "love": [0.6, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.4],
        "tired": [0.0, 0.0, 0.3, 0.0, 0.0, 0.7, 0.0, 0.0],
    }

    def map(self, emotion: object) -> list[float] | None:
        value = getattr(emotion, "value", emotion)
        if not isinstance(value, str):
            return None
        vector = self._VECTORS.get(value.lower())
        return list(vector) if vector is not None else None


@dataclass(frozen=True)
class _SpeechJob:
    generation: int
    text: str
    emotion: object
    kind: str = "final"
    reply_id: str | None = None
    parts: deque[str | None] | None = None
    cancelled: threading.Event = field(default_factory=threading.Event, compare=False)
    done: threading.Event = field(default_factory=threading.Event, compare=False)


class _StaleJob(RuntimeError):
    pass


class TtsController:
    """Asynchronous, kind-aware speech synthesis and playback controller."""

    def __init__(
        self,
        model,
        player,
        bus,
        *,
        emotion_mapper=None,
        transition_grace_s: float = 0.8,
    ) -> None:
        self._model = model
        self._player = player
        self._bus = bus
        self._emotion_mapper = emotion_mapper or EmotionMapper()
        self._transition_grace_s = max(0.0, float(transition_grace_s))
        self._condition = threading.Condition(threading.RLock())
        self._generation = 0
        self._interrupted_ids: deque[str] = deque(maxlen=32)
        self._pending: _SpeechJob | None = None
        self._processing_job: _SpeechJob | None = None
        self._active_job: _SpeechJob | None = None
        self._tts_is_active = False
        self._stopping = False
        self._thread = threading.Thread(
            target=self._run,
            daemon=True,
            name="yuki-tts-controller",
        )
        self._thread.start()

    @property
    def is_active(self) -> bool:
        with self._condition:
            return self._tts_is_active

    def warmup(self) -> None:
        warmup = getattr(self._model, "warmup", None)
        if callable(warmup):
            warmup()

    def health(self) -> dict:
        check = getattr(self._model, "health", None)
        detail = check() if callable(check) else {}
        return {**detail, "active": self.is_active}

    def _is_current(self, job: _SpeechJob) -> bool:
        with self._condition:
            return not self._stopping and not job.cancelled.is_set()

    @staticmethod
    def _same_identified_reply(job: _SpeechJob, reply_id: str | None) -> bool:
        return bool(reply_id) and job.reply_id == reply_id

    def _has_final_locked(self) -> bool:
        return any(
            job is not None and job.kind == "final" and not job.cancelled.is_set()
            for job in (self._pending, self._processing_job)
        )

    def speak(
        self,
        text: str,
        emotion: object = "neutral",
        *,
        kind: str = "final",
        reply_id: str | None = None,
    ) -> None:
        text = str(text).strip()
        if not text and kind != "stream_end":
            return
        streaming = kind in {"segment", "stream_end"}
        if streaming and not reply_id:
            return
        stop_active = False
        grace_job: _SpeechJob | None = None
        with self._condition:
            if self._stopping or reply_id in self._interrupted_ids:
                return
            if streaming:
                for job in (self._pending, self._processing_job):
                    if (
                        job is not None and job.parts is not None
                        and job.reply_id == reply_id and not job.cancelled.is_set()
                    ):
                        if text:
                            job.parts.append(text)
                        if kind == "stream_end":
                            job.parts.append(None)
                        self._condition.notify_all()
                        return
                if kind == "stream_end":
                    return
            kind = "transition" if kind == "transition" else "final"
            if kind == "transition":
                if self._has_final_locked():
                    return
                if self._processing_job is not None and not self._processing_job.cancelled.is_set():
                    return
                if self._pending is not None:
                    self._pending.cancelled.set()
            else:
                if self._pending is not None:
                    self._pending.cancelled.set()
                    self._pending = None
                processing = self._processing_job
                if processing is not None and not processing.cancelled.is_set():
                    matching_transition = (
                        processing.kind == "transition"
                        and self._same_identified_reply(processing, reply_id)
                    )
                    if matching_transition and self._active_job is processing:
                        grace_job = processing
                    else:
                        processing.cancelled.set()
                        stop_active = self._active_job is processing

            self._generation += 1
            self._pending = _SpeechJob(
                self._generation,
                text,
                emotion,
                kind=kind,
                reply_id=reply_id,
                parts=deque() if streaming else None,
            )
            self._condition.notify_all()

        if stop_active:
            self._cancel_model()
            self._player.stop()
        if grace_job is not None:
            self._stop_transition_after_grace(grace_job)

    def _stop_transition_after_grace(self, job: _SpeechJob) -> None:
        def expire() -> None:
            should_stop = False
            with self._condition:
                if (
                    not self._stopping
                    and self._active_job is job
                    and not job.cancelled.is_set()
                ):
                    job.cancelled.set()
                    should_stop = True
            if should_stop:
                self._cancel_model()
                self._player.stop()

        timer = threading.Timer(self._transition_grace_s, expire)
        timer.daemon = True
        timer.start()

    def cancel(self, reply_id: str | None) -> None:
        if not reply_id:
            return
        stop_active = False
        with self._condition:
            pending = self._pending
            if (
                pending is not None
                and (pending.kind == "transition" or pending.parts is not None)
                and pending.reply_id == reply_id
            ):
                pending.cancelled.set()
                self._pending = None
            processing = self._processing_job
            if (
                processing is not None
                and (processing.kind == "transition" or processing.parts is not None)
                and processing.reply_id == reply_id
                and not processing.cancelled.is_set()
            ):
                processing.cancelled.set()
                stop_active = self._active_job is processing
            self._condition.notify_all()
        if stop_active:
            self._cancel_model()
            self._player.stop()

    def interrupt(self, reply_id: str | None) -> None:
        """Stop only the audible reply and ignore any of its late segments."""
        with self._condition:
            job = self._active_job
            if job is None or job.reply_id != reply_id:
                return
            if reply_id:
                self._interrupted_ids.append(reply_id)
                if self._pending and self._pending.reply_id == reply_id:
                    self._pending.cancelled.set()
                    self._pending = None
            job.cancelled.set()
            self._condition.notify_all()
        self._cancel_model()
        self._player.stop()

    def stop(self) -> None:
        should_cancel = False
        with self._condition:
            if self._stopping:
                return
            if self._pending is not None:
                self._pending.cancelled.set()
            self._pending = None
            if self._processing_job is not None:
                self._processing_job.cancelled.set()
                should_cancel = True
            self._condition.notify_all()
        if should_cancel:
            self._cancel_model()
        self._player.stop()

    def _cancel_model(self) -> None:
        cancel = getattr(self._model, "cancel", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:
                logger.debug("TTS model cancellation failed", exc_info=True)

    def _publish(self, topic: str, job: _SpeechJob) -> None:
        self._bus.publish(
            topic,
            {
                "text": job.text,
                "ts": time.time(),
                "kind": job.kind,
                "reply_id": job.reply_id,
            },
        )

    def _mark_speaking(self, job: _SpeechJob) -> None:
        with self._condition:
            if self._stopping or job.cancelled.is_set():
                raise _StaleJob()
            self._tts_is_active = True
            self._active_job = job
        try:
            self._publish(Topics.TTS_SPEAKING, job)
        except Exception:
            with self._condition:
                if self._active_job is job:
                    self._tts_is_active = False
                    self._active_job = None
            raise

    def _finish(self, job: _SpeechJob) -> None:
        with self._condition:
            if not self._tts_is_active or self._active_job is not job:
                return
            self._tts_is_active = False
            self._active_job = None
        try:
            self._publish(Topics.TTS_FINISHED, job)
        except Exception:
            logger.exception("failed to publish TTS finished")

    def _console_fallback(self, job: _SpeechJob) -> None:
        if self._is_current(job):
            print(f"[yuki] {job.text}", flush=True)

    def _guarded_chunks(self, job: _SpeechJob, chunks):
        iterator = iter(chunks)
        try:
            for chunk in iterator:
                if not self._is_current(job):
                    return
                yield chunk
        finally:
            close = getattr(iterator, "close", None)
            if callable(close):
                close()

    @staticmethod
    def _prepend(first: bytes, iterator):
        try:
            yield first
            yield from iterator
        finally:
            close = getattr(iterator, "close", None)
            if callable(close):
                close()

    def _sentences(self, job: _SpeechJob):
        assert job.parts is not None
        part = job.text
        first = True
        while True:
            # Start a complete first sentence immediately. Give tiny interjections
            # and unfinished clauses a brief chance to join the next delta.
            with self._condition:
                if len(part) <= 24 and not job.parts:
                    complete = len(part) > 3 and part.endswith(("。", "！", "？", ".", "!", "?"))
                    if not first or not complete:
                        self._condition.wait_for(
                            lambda: job.parts or not self._is_current(job),
                            timeout=0.08 if first else 0.45,
                        )
                if not self._is_current(job):
                    return
                while job.parts and job.parts[0]:
                    following = job.parts[0]
                    space = " " if part[-1].isascii() and following[0].isascii() else ""
                    if len(part) + len(space) + len(following) > 60:
                        break
                    part += space + job.parts.popleft()
            first = False
            yield part
            with self._condition:
                ready = self._condition.wait_for(
                    lambda: job.parts or not self._is_current(job), timeout=30
                )
                if not ready or not self._is_current(job):
                    return
                part = job.parts.popleft()
            if part is None:
                return

    def _stream_audio(self, job: _SpeechJob, emotion_vector):
        # Keep synthesis ahead of blocking sound-card writes, with bounded PCM buffering.
        audio = queue.Queue(maxsize=8)
        closed = threading.Event()

        def put(item) -> bool:
            while not closed.is_set() and self._is_current(job):
                try:
                    audio.put(item, timeout=0.05)
                    return True
                except queue.Full:
                    pass
            return False

        def produce() -> None:
            try:
                for sentence in self._sentences(job):
                    if closed.is_set() or not self._is_current(job):
                        return
                    for pcm in self._model.synthesize_stream(
                        sentence, emotion_vector=emotion_vector, presegmented=True
                    ):
                        if not put(pcm):
                            return
            except Exception as exc:
                put(exc)
            finally:
                put(None)

        producer = threading.Thread(target=produce, daemon=True, name="yuki-tts-prefetch")
        producer.start()
        try:
            while self._is_current(job):
                try:
                    chunk = audio.get(timeout=0.05)
                except queue.Empty:
                    continue
                if chunk is None:
                    break
                if isinstance(chunk, Exception):
                    raise chunk
                yield chunk
        finally:
            closed.set()
            if producer.is_alive():
                job.cancelled.set()
                with self._condition:
                    self._condition.notify_all()
                self._cancel_model()
                producer.join(timeout=1)

    def _process(self, job: _SpeechJob) -> None:
        if not self._is_current(job):
            return
        spoke = False

        def on_first_chunk() -> None:
            nonlocal spoke
            if not self._is_current(job):
                raise _StaleJob()
            self._mark_speaking(job)
            spoke = True

        try:
            emotion_vector = self._emotion_mapper.map(job.emotion)
            chunks = (
                self._stream_audio(job, emotion_vector) if job.parts is not None
                else iter(self._model.synthesize_stream(job.text, emotion_vector=emotion_vector))
            )
            if not self._is_current(job):
                close = getattr(chunks, "close", None)
                if callable(close):
                    close()
                return
            first = next(chunks, None)
            if first is None:
                self._console_fallback(job)
                return
            if not self._is_current(job):
                close = getattr(chunks, "close", None)
                if callable(close):
                    close()
                return
            completed = self._player.play_stream(
                self._guarded_chunks(job, self._prepend(first, chunks)),
                on_first_chunk=on_first_chunk,
            )
            if completed and not spoke:
                self._console_fallback(job)
        except _StaleJob:
            pass
        except Exception:
            if self._is_current(job):
                logger.exception("TTS synthesis or playback failed")
                self._console_fallback(job)
        finally:
            if spoke:
                self._finish(job)

    def _run(self) -> None:
        while True:
            with self._condition:
                while self._pending is None and not self._stopping:
                    self._condition.wait()
                if self._stopping:
                    return
                job, self._pending = self._pending, None
                self._processing_job = job
            try:
                self._process(job)
            finally:
                with self._condition:
                    if self._processing_job is job:
                        self._processing_job = None
                    job.done.set()
                    self._condition.notify_all()

    def shutdown(self) -> None:
        with self._condition:
            if self._stopping:
                return
            self._stopping = True
            if self._pending is not None:
                self._pending.cancelled.set()
            self._pending = None
            if self._processing_job is not None:
                self._processing_job.cancelled.set()
            active_job = self._active_job if self._tts_is_active else None
            self._tts_is_active = False
            self._active_job = None
            self._condition.notify_all()
        self._player.stop()
        self._cancel_model()
        if active_job is not None:
            try:
                self._publish(Topics.TTS_FINISHED, active_job)
            except Exception:
                logger.exception("failed to publish TTS finished during shutdown")
        self._thread.join(timeout=2.0)
        if self._thread.is_alive():
            logger.warning("TTS worker did not stop before shutdown timeout")
            return
        self._player.close()
