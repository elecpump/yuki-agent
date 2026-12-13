import threading
from unittest.mock import Mock

import numpy as np

from yuki.cognition.pipeline import PerceptionPipeline
from yuki.cognition.voiceprint import Voiceprint
from yuki.topics import Topics

VOICE = np.eye(192, dtype=np.float32)[0]
OTHER = np.eye(192, dtype=np.float32)[1]
AUDIO = np.ones(64000, dtype=np.float32)


def enroll(vp):
    vp.command("enroll")
    assert not vp.accept(None)
    assert not vp.draft
    assert not vp.accept(VOICE)
    assert not vp.accept(OTHER)
    assert len(vp.draft) == 1
    vp.accept(VOICE)
    vp.accept(VOICE)
    assert not vp.path.exists()
    vp.command("save")


def test_profile_lifecycle(tmp_path):
    path = tmp_path / "profile.json"
    vp = Voiceprint(path, Mock())
    enroll(vp)
    vp.command("level", "strict")
    vp = Voiceprint(path, Mock())
    assert vp.level == "strict"
    assert vp.accept(VOICE)
    assert not vp.accept(OTHER)
    vp.command("enroll")
    vp.accept(OTHER)
    vp.command("cancel")
    assert vp.accept(VOICE)
    assert "embedding" not in vp.status()
    vp.command("delete")
    assert not vp.filtering and not path.exists()


def test_speaker_gate_before_stt_and_one_shot_override(tmp_path):
    clock = [1.0]
    vp = Voiceprint(tmp_path / "profile.json", Mock(return_value=OTHER), lambda: clock[0])
    stt = Mock()
    stt.recognize.return_value = "Yuki，今天几号"
    pipeline = PerceptionPipeline(
        Mock(),
        stt,
        Mock(),
        Mock(),
        continuous_listening=True,
        voiceprint=vp,
        start_asr_watchdog=False,
        start_deep_timer=False,
        clock=lambda: clock[0],
    )
    pipeline._stt_worker.submit = lambda fn, *args: fn(*args)
    control = pipeline.voiceprint_control
    try:
        control({"action": "enroll"})
        for _ in range(3):
            pipeline._on_utterance(AUDIO)
        assert control({"action": "save"})["enrolled"]
        vp.extract.return_value = VOICE
        pipeline._on_partial_audio(AUDIO)
        pipeline._on_utterance(AUDIO)
        stt.recognize.assert_not_called()
        assert not pipeline._stt_preview_worker._thread
        pipeline.on_awake("", {"source": "hotkey"})
        pipeline._on_utterance(AUDIO)
        pipeline._on_utterance(AUDIO)
        assert stt.recognize.call_count == 1
        vp.extract.return_value = OTHER
        control({"action": "test"})
        pipeline._on_utterance(AUDIO)
        assert control({})["score"] == 1
        assert stt.recognize.call_count == 1
        clock[0] += 121
        assert pipeline.check_asr_due()
        assert control({})["mode"] == "idle"
        pipeline._on_utterance(AUDIO)
        assert stt.recognize.call_count == 2
        vp.extract.side_effect = RuntimeError("missing model")
        pipeline._on_utterance(AUDIO)
        assert stt.recognize.call_count == 2
        pipeline.cancel_voice()
        control({"action": "enroll"})
        previous = pipeline._asr.session_id
        control({"action": "cancel"})
        pipeline._recognize_utterance(AUDIO, previous)
        assert pipeline.voice_status()["state"] == "idle"
        assert stt.recognize.call_count == 2
    finally:
        pipeline.close()


def test_corrupt_profile_does_not_disable_filtering(tmp_path):
    path = tmp_path / "profile.json"
    path.write_text("{}", encoding="utf-8")
    vp = Voiceprint(path, Mock())
    assert vp.filtering and vp.broken
    assert not vp.accept(VOICE)


def test_verified_speech_accepts_questions_and_chat_without_wake_or_followup(tmp_path):
    now = [100.0]
    vp = Voiceprint(tmp_path / "profile.json", Mock(return_value=VOICE))
    enroll(vp)
    stt, bus = Mock(), Mock()
    stt.recognize.side_effect = ["今天几号？", "今天还挺开心。", "随便聊聊"]
    pipeline = PerceptionPipeline(
        Mock(), stt, Mock(), bus, voiceprint=vp,
        continuous_listening=True, respond_to_verified_speech=True,
        start_asr_watchdog=False, start_deep_timer=False, clock=lambda: now[0],
    )
    pipeline._stt_worker.submit = lambda fn, *args: fn(*args)
    try:
        pipeline._on_utterance(AUDIO)
        assert pipeline.voice_status()["last_result"]["reason"] == "accepted"
        now[0] += 60
        pipeline._on_utterance(AUDIO)
        vp.extract.return_value = OTHER
        pipeline._on_utterance(AUDIO)
        assert pipeline.voice_status()["last_result"]["reason"] == "voiceprint_mismatch"
        pipeline.voiceprint_control({"action": "delete"})
        now[0] += 60
        pipeline._on_utterance(AUDIO)
        assert pipeline.voice_status()["last_result"]["reason"] == "not_addressed"
        assert [c.args[1]["text"] for c in bus.publish.call_args_list
                if c.args[0] == Topics.USER_UTTERANCE] == ["今天几号？", "今天还挺开心。"]
    finally:
        pipeline.close()


def test_final_speech_segments_queue_in_order_during_slow_recognition():
    started, release, done = threading.Event(), threading.Event(), threading.Event()
    seen = []

    def recognize(samples, sample_rate):
        if not seen:
            started.set()
            release.wait(3)
        seen.append(int(samples[0]))
        if len(seen) == 3:
            done.set()
        return "Yuki"

    stt = Mock()
    stt.recognize.side_effect = recognize
    pipeline = PerceptionPipeline(
        Mock(), stt, Mock(), Mock(), continuous_listening=True,
        start_asr_watchdog=False, start_deep_timer=False,
    )
    try:
        pipeline._on_utterance(AUDIO)
        assert started.wait(1)
        pipeline._on_utterance(AUDIO * 2)
        pipeline._on_utterance(AUDIO * 3)
        release.set()
        assert done.wait(1)
        assert seen == [1, 2, 3]
    finally:
        release.set()
        pipeline.close()
