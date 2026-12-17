"""LiveKit Silero segmentation with callbacks serialized by AsrSession.feed."""
import asyncio
import threading
from collections import deque

import numpy as np
from livekit import rtc
from livekit.agents.vad import VADEventType
from livekit.plugins import silero

from yuki.config import SttConfig
from yuki.logger import get_logger

logger = get_logger("yuki.voice.silero")


class SileroBuffer:
    def __init__(self, config: SttConfig) -> None:
        self.on_utterance = None
        self.on_partial = None
        self._limit = int(config.vad.max_utterance_s * 16000)
        self._partial = config.partial_interval_ms * 16
        self._vad = silero.VAD.load(
            min_silence_duration=config.vad.end_silence_ms / 1000,
            max_buffered_speech=config.vad.max_utterance_s + 1,
        )
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever, daemon=True, name="yuki-silero"
        )
        self._thread.start()
        self._task = None
        self._stream = None
        self._closed = False
        self.reset()

    def reset(self) -> None:
        # Old events must never enter a new wake, voiceprint or playback session.
        self._events = deque()
        self._speaking = False
        self._pending = 0
        if not self._closed:
            self._loop.call_soon_threadsafe(self._discard)

    def _discard(self) -> None:
        if self._task and not self._task.done():
            # Allow the reader to start even when a reset follows the first frame
            # in the same loop tick. Its finally block owns the SDK stream.
            self._loop.call_soon(self._task.cancel)
        self._task = self._stream = None

    def _push(self, events, pcm) -> None:
        if self._task is None or self._task.done():
            self._stream = self._vad.stream()
            self._task = self._loop.create_task(self._listen(self._stream, events))
        self._stream.push_frame(rtc.AudioFrame(pcm, 16000, 1, len(pcm) // 2))

    async def _listen(self, stream, events) -> None:
        parts = []
        length = last = 0
        try:
            async for event in stream:
                kind = event.type
                if kind == VADEventType.END_OF_SPEECH:
                    if length:
                        events.append(("final", np.concatenate(parts)))
                    parts = []
                    length = last = 0
                    continue
                if kind == VADEventType.START_OF_SPEECH:
                    events.append(("start", None))
                elif kind == VADEventType.INFERENCE_DONE:
                    events.append(("processed", sum(f.samples_per_channel for f in event.frames)))
                    if not event.speaking:
                        continue
                else:
                    continue
                for f in event.frames:
                    samples = np.frombuffer(f.data, dtype="<i2").astype(np.float32) / 32768
                    parts.append(samples)
                    length += len(samples)
                if length >= self._limit:
                    events.append(("final", np.concatenate(parts)))
                    parts = []
                    length = last = 0
                elif self._partial and length - last >= self._partial:
                    events.append(("partial", np.concatenate(parts)))
                    last = length
        except Exception:
            logger.exception("LiveKit VAD stream failed")
            events.append(("failed", None))
        finally:
            await stream.aclose()

    def add_frame(self, samples: np.ndarray) -> None:
        if self._closed:
            return
        while self._events:
            kind, value = self._events.popleft()
            if kind == "processed":
                self._pending -= value
            elif kind == "start":
                self._speaking = True
            elif kind == "partial" and self.on_partial:
                self.on_partial(value)
            elif kind == "final":
                self._speaking = False
                if self.on_utterance:
                    self.on_utterance(value)
            elif kind == "failed":
                self.reset()
        if self._pending > 32000:
            logger.warning("LiveKit VAD backlog exceeded two seconds, dropping stale audio")
            self.reset()
        pcm = np.clip(samples * 32768, -32768, 32767).astype("<i2").tobytes()
        self._pending += len(pcm) // 2
        self._loop.call_soon_threadsafe(self._push, self._events, pcm)

    def has_speech(self) -> bool:
        return self._speaking

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True

        async def shutdown():
            self._discard()
            tasks = asyncio.all_tasks() - {asyncio.current_task()}
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await self._loop.shutdown_default_executor()

        try:
            asyncio.run_coroutine_threadsafe(shutdown(), self._loop).result(timeout=5)
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=2)
            if not self._thread.is_alive():
                self._loop.close()
