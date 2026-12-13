from unittest.mock import Mock

import numpy as np

from yuki.cognition.asr_session import AsrSession
from yuki.cognition.pipeline import PerceptionPipeline
from yuki.cognition.speech_buffer import SpeechBuffer
from yuki.topics import Topics


def test_gate_skips_silence_and_returns_to_idle_after_false_alarm():
    vad = Mock()
    vad.segments.return_value = []
    buf = SpeechBuffer(vad=vad, gate_silence=True, vad_interval_ms=200)
    frame = np.zeros(320, dtype=np.float32)
    for _ in range(500):
        buf.add_frame(frame)
    vad.segments.assert_not_called()
    buf._gate = Mock()
    buf._gate.is_speech.return_value = True
    for _ in range(3):
        buf.add_frame(frame)
    assert len(vad.segments.call_args.args[0]) == 15 * 320
    buf._gate.is_speech.return_value = False
    for _ in range(60):
        buf.add_frame(frame)
    calls = vad.segments.call_count
    for _ in range(100):
        buf.add_frame(frame)
    assert vad.segments.call_count == calls


def test_continuous_session_survives_timeout_but_respects_cancel_and_tts():
    now = [0.0]
    session = AsrSession(continuous_listening=True, clock=lambda: now[0])
    first = session.session_id
    now[0] = 60
    assert not session.check_due()
    assert session.partial_ticket() is None
    assert not session.accept_transcript(first, "欢迎收看今天的节目")
    assert session.accept_transcript(first, "嘿，Yuki，今天几号？")
    session.enter_tts()
    assert not session.feed(np.ones(320))
    now[0] += 8
    session.exit_tts()
    assert not session.is_current(first)
    assert session.state == "listening"
    assert session.in_conversation()
    now[0] += 6
    assert not session.in_conversation()
    session.cancel()
    session.enter_tts()
    session.exit_tts()
    assert session.state == "idle"
    assert not session.feed(np.ones(320))
    assert session.begin() == []
    assert session.in_conversation()
    session.enter_tts()
    session.cancel()
    session.exit_tts()
    assert session.state == "idle"


def test_only_addressed_speech_and_followups_are_published():
    bus = Mock()
    stt = Mock()
    stt.recognize.side_effect = ["欢迎收看", "帮我看看这个", "第二个", "下期再见"]
    now = [1.0]
    pipeline = PerceptionPipeline(
        Mock(),
        stt,
        Mock(),
        bus,
        continuous_listening=True,
        clock=lambda: now[0],
        start_deep_timer=False,
        start_asr_watchdog=False,
    )
    pipeline._stt_worker.submit = lambda fn, *args: fn(*args)
    try:
        for t in (1, 2, 4, 11):
            now[0] = t
            pipeline._on_utterance(np.zeros(320, dtype=np.float32))
        assert [
            call.args[1]["text"]
            for call in bus.publish.call_args_list
            if call.args[0] == Topics.USER_UTTERANCE
        ] == ["帮我看看这个", "第二个"]
    finally:
        pipeline.close()
