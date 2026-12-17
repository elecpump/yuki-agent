import threading
from unittest.mock import Mock

import numpy as np
import pytest

from tests.fakes import FakeBus
from yuki.cognition.assembly import CognitionAssembler
from yuki.cognition.pipeline import PerceptionPipeline
from yuki.config import Config
from yuki.interaction.audio_output import AudioPlayer
from yuki.interaction.tts_controller import TtsController
from yuki.topics import Topics


def test_backend_is_optional(monkeypatch, tmp_path):
    assert Config().voice.backend == "native"
    monkeypatch.setenv("YUKI_VOICE_BACKEND", "livekit")
    assert Config.load(tmp_path / "config.yaml").voice.backend == "livekit"


def test_sdk_silence_reset_and_close():
    pytest.importorskip("livekit.plugins.silero")
    from yuki.voice.silero import SileroBuffer

    cfg = Config(voice={"backend": "livekit"})
    buffer = CognitionAssembler(cfg, FakeBus())._build_speech_buffer()
    assert isinstance(buffer, SileroBuffer)
    buffer.on_utterance = Mock()
    try:
        for _ in range(4):
            buffer.add_frame(np.zeros(320, dtype=np.float32))
            buffer.reset()
        for _ in range(50):
            buffer.add_frame(np.zeros(320, dtype=np.float32))
        buffer.on_utterance.assert_not_called()
    finally:
        buffer.close()
        buffer.close()
    assert not buffer._thread.is_alive()


@pytest.mark.parametrize("rate", [24000, 22050])
def test_sdk_roomless_pcm_and_stop(rate):
    pytest.importorskip("livekit.agents")
    from yuki.voice.playback import LiveKitPlayer

    device = Mock()
    device.closed = False
    device._closed = False
    player = LiveKitPlayer(AudioPlayer(sample_rate=rate, stream_factory=lambda: device), rate)
    first = Mock()
    data = np.arange(2301, dtype="<i2").tobytes()
    try:
        assert player.play_stream([data[:500], data[500:]], first)
        assert b"".join(c.args[0] for c in device.write.call_args_list) == data
        first.assert_called_once()
        device.write.reset_mock()
        device.write.side_effect = lambda piece: player.stop()
        assert not player.play_stream([data])
        assert device.write.call_count == 1
    finally:
        player.close()


@pytest.mark.parametrize("enrolled,matched", [(True, True), (True, False), (False, False)])
def test_interruption_requires_an_enrolled_speaker(enrolled, matched):
    bus = FakeBus()
    vp = Mock(mode="idle", filtering=enrolled, broken=False)
    vp.status.return_value = {"enrolled": enrolled}
    vp.accept.return_value = matched
    stt = Mock()
    stt.recognize.return_value = "等一下"
    pipeline = PerceptionPipeline(
        Mock(), stt, Mock(), bus, continuous_listening=True, voiceprint=vp,
        verified_interruption=True, start_deep_timer=False, start_asr_watchdog=False,
    )
    try:
        pipeline.on_tts_speaking("", {"reply_id": "old"})
        if enrolled:
            pipeline._recognize_utterance(np.ones(16000), pipeline._asr.session_id)
        else:
            assert pipeline.voice_status()["state"] == "tts"
        assert [t for t, _ in bus.published] == (
            [Topics.VOICE_INTERRUPT, Topics.USER_UTTERANCE] if matched else []
        )
        assert stt.recognize.called == matched
        pipeline.on_tts_finished("", {"reply_id": "old"})
        assert pipeline.voice_status()["state"] == "listening"
    finally:
        pipeline.close()


def test_interrupt_ignores_old_ids_and_late_segments():
    active = threading.Event()
    stopped = threading.Event()
    player = Mock()
    model = Mock()
    model.synthesize_stream.side_effect = lambda *a, **kw: iter([b"pcm"])

    def play(chunks, on_first_chunk):
        next(chunks)
        on_first_chunk()
        active.set()
        return not stopped.wait(2)

    player.play_stream.side_effect = play
    player.stop.side_effect = stopped.set
    controller = TtsController(model, player, FakeBus())
    try:
        controller.speak("你好", reply_id="one")
        assert active.wait(2)
        controller.interrupt("other")
        assert not stopped.is_set()
        controller.interrupt("one")
        assert stopped.is_set()
        controller.speak("旧回复", kind="segment", reply_id="one")
        assert controller._pending is None
        model.cancel.assert_called_once()
    finally:
        controller.shutdown()
