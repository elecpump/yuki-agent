"""Play model-worker PCM through a roomless LiveKit session."""
import asyncio
import threading
from collections.abc import Callable, Iterable

from livekit import rtc
from livekit.agents import Agent, AgentSession
from livekit.agents.voice import io

from yuki.interaction.audio_output import AudioPlayer


class _Speaker(io.AudioOutput):
    def __init__(self, device, rate, stopped, on_first):
        super().__init__(
            label="yuki", sample_rate=rate, capabilities=io.AudioOutputCapabilities(pause=False)
        )
        self.device = device
        self.stopped = stopped
        self.on_first = on_first
        self.position = 0.0
        self.error = None

    async def capture_frame(self, frame: rtc.AudioFrame) -> None:
        if self.stopped.is_set():
            return
        await super().capture_frame(frame)
        try:
            played = await asyncio.to_thread(
                self.device.play_stream, [bytes(frame.data)], on_first_chunk=self.on_first
            )
            self.on_first = None
            if played:
                self.position += frame.duration
        except Exception as exc:  # noqa: BLE001 - re-raised on the controller thread
            self.error = exc
            self.stopped.set()

    def flush(self) -> None:
        super().flush()
        if self._pending_playback_count:
            self.on_playback_finished(
                playback_position=self.position, interrupted=self.stopped.is_set()
            )
            self.position = 0.0

    def clear_buffer(self) -> None:
        self.stopped.set()
        self.flush()


class LiveKitPlayer:
    """One session per controller job. The controller owns ordering and cancellation."""

    def __init__(self, device: AudioPlayer, sample_rate: int) -> None:
        self._device = device
        self._rate = sample_rate
        self._stopped = threading.Event()

    def play_stream(
        self, chunks: Iterable[bytes], on_first_chunk: Callable[[], None] | None = None
    ) -> bool:
        self._stopped.clear()
        return asyncio.run(self._play(iter(chunks), on_first_chunk))

    async def _play(self, chunks, on_first) -> bool:
        sink = _Speaker(self._device, self._rate, self._stopped, on_first)
        # Input already runs Silero. Avoid loading a second turn detector for
        # this output-only session; Yuki authorizes cancellation after verification.
        session = AgentSession(turn_handling={
            "turn_detection": "manual",
            "interruption": {"enabled": False, "resume_false_interruption": False}
        })
        session.output.audio = sink
        errors = []

        async def frames():
            try:
                while not self._stopped.is_set():
                    pcm = await asyncio.to_thread(next, chunks, None)
                    if pcm is None:
                        break
                    # Keep device writes short so cancellation cuts off large model chunks.
                    size = self._rate // 50 * 2
                    for start in range(0, len(pcm), size):
                        if self._stopped.is_set():
                            return
                        part = pcm[start:start + size]
                        yield rtc.AudioFrame(part, self._rate, 1, len(part) // 2)
            except Exception as exc:  # noqa: BLE001 - forward model failures to the caller
                errors.append(exc)

        try:
            await session.start(agent=Agent(instructions="Play supplied audio only."))
            await session.say("", audio=frames(), add_to_chat_ctx=False)
            if sink.error:
                raise sink.error
            if errors:
                raise errors[0]
            return not self._stopped.is_set()
        finally:
            await session.aclose()
            close = getattr(chunks, "close", None)
            if close:
                close()

    def stop(self) -> None:
        self._stopped.set()
        self._device.stop()

    def close(self) -> None:
        self.stop()
        self._device.close()
