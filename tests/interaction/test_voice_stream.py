import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.fakes import FakeBus
from tests.interaction.test_interaction import FakeHotkeys
from tests.interaction.test_tts_controller import FakePlayer, _wait_until
from yuki.cognition.brain.hub import DecisionHub
from yuki.cognition.brain.local.router import GateRoute, RouterDecision
from yuki.cognition.brain.voice_stream import VoiceStream
from yuki.cognition.l2.bridge import CloudBridge
from yuki.cognition.l2.client import CloudClient
from yuki.config import Config
from yuki.interaction.agent import InteractionAgent
from yuki.interaction.tts_controller import TtsController
from yuki.topics import Topics


class DispatchBus(FakeBus):
    def publish(self, topic, payload):
        super().publish(topic, payload)
        for callback in self.subscriptions.get(topic, []):
            callback(topic, payload)


class SpeechModel:
    def __init__(self):
        self.flags = []
        self.tones = []

    def synthesize_stream(self, text, emotion_vector=None, *, presegmented=False):
        self.flags.append(presegmented)
        self.tones.append(emotion_vector)
        yield text.encode()


@pytest.mark.parametrize("local", [True, False])
def test_voice_plays_first_sentence_before_last_token_and_never_replays(local):
    paused = threading.Event()
    resume = threading.Event()

    def tokens():
        yield "第一"
        yield "句。"
        paused.set()
        assert resume.wait(3)
        yield "接下来！还有"
        yield "尾句"

    class Router:
        def route(self, *args, **kwargs):
            return RouterDecision(GateRoute.LOCAL, 1.0)

    class Composer:
        def generate_stream(self, *args, **kwargs):
            yield from tokens()

    def stream_post(*args):
        for token in tokens():
            yield {"choices": [{"delta": {"content": token}}]}
        yield {"choices": [{"delta": {}, "finish_reason": "stop"}]}

    bus = DispatchBus()
    player = FakePlayer()
    controller = TtsController(SpeechModel(), player, bus)
    agent = InteractionAgent(Config(), bus=bus, hotkeys=FakeHotkeys(), tts=controller)
    agent.setup()
    client = CloudClient("https://example.com", "test", stream_post=stream_post)
    hub = DecisionHub(
        bus, local_enabled=local, local_router=Router(), local_composer=Composer(),
        bridge=CloudBridge(client),
    )
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                hub.on_user_utterance, Topics.USER_UTTERANCE, {"text": "你好", "ts": time.time()}
            )
            try:
                assert paused.wait(2)
                _wait_until(lambda: bool(player.events))
                assert player.events == [("write", "第一句。".encode())]
                assert not future.done()
            finally:
                resume.set()
            future.result(timeout=2)
        _wait_until(lambda: not controller.is_active)
        assert b"".join(pcm for _, pcm in player.events).decode() == "第一句。接下来！还有尾句"
        events = [t for t, _ in bus.published if t in (Topics.TTS_SPEAKING, Topics.TTS_FINISHED)]
        assert events == [Topics.TTS_SPEAKING, Topics.TTS_FINISHED]
        replies = [p for t, p in bus.published if t == Topics.REPLY]
        assert replies[-1]["text"] == "第一句。接下来！还有尾句"
        assert len({p["reply_id"] for p in replies}) == 1
    finally:
        agent.teardown()


def test_voice_reset_and_cancel_do_not_play_stale_tail():
    bus = DispatchBus()
    player = FakePlayer()
    model = SpeechModel()
    controller = TtsController(model, player, bus)
    agent = InteractionAgent(Config(), bus=bus, hotkeys=FakeHotkeys(), tts=controller)
    agent.setup()
    try:
        stream = VoiceStream(lambda p: bus.publish(Topics.REPLY, p), time.time)
        stream.emit("数值为3.14")
        assert not bus.published
        stream.emit("。暂存内容")
        _wait_until(lambda: controller.is_active)
        stream.emit("")
        _wait_until(lambda: not controller.is_active)
        controller.speak("过期尾句", kind="stream_end", reply_id=stream.reply_id)
        controller.speak("新回复", reply_id="new")
        _wait_until(lambda: ("write", "新回复".encode()) in player.events)
        assert [v.decode() for k, v in player.events if k == "write"] == ["数值为3.14。", "新回复"]
        assert model.flags == [True, False]
    finally:
        agent.teardown()


def test_cloud_failure_after_first_sentence_cancels_stream_before_notice():
    def stream_post(*args):
        yield {"choices": [{"delta": {"content": "第一句话。下一段"}}]}
        raise TimeoutError("sensitive details")

    bus = FakeBus()
    client = CloudClient("https://example.com", "test", stream_post=stream_post)
    hub = DecisionHub(bus, bridge=CloudBridge(client), local_enabled=False)
    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "测试", "ts": time.time()})
    replies = [p for t, p in bus.published if t == Topics.REPLY]
    assert [p["kind"] for p in replies] == ["segment", "cancel", "final"]
    assert replies[0]["reply_id"] == replies[1]["reply_id"]
    assert "超时" in replies[-1]["text"]
    assert "stream_tail" not in replies[-1]
    assert "sensitive" not in replies[-1]["text"]


def test_local_stream_cancels_on_new_input():
    class Router:
        def route(self, *args, **kwargs):
            return RouterDecision(GateRoute.LOCAL, 1.0)

    class Composer:
        def generate_stream(self, *args, **kwargs):
            yield "第一句。"
            hub.on_user_utterance_probe(Topics.USER_UTTERANCE, {"ts": time.time() + 1})
            yield "旧的下一句。"

    bus = FakeBus()
    hub = DecisionHub(bus, local_enabled=True, local_router=Router(), local_composer=Composer())
    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "你好", "ts": time.time()})
    assert [p["kind"] for t, p in bus.published if t == Topics.REPLY] == ["segment", "cancel"]


@pytest.mark.parametrize(
    ("text", "waits"),
    [("这是完整句子。", []), ("好呀！", [0.08]), ("还没有说完，", [0.08])],
)
def test_first_part_waits_only_for_short_or_incomplete_phrases(text, waits):
    from collections import deque
    from unittest.mock import patch

    from yuki.interaction.tts_controller import _SpeechJob

    controller = TtsController(SpeechModel(), FakePlayer(), FakeBus())
    job = _SpeechJob(1, text, "neutral", parts=deque())
    try:
        with patch.object(controller._condition, "wait_for") as wait:
            parts = controller._sentences(job)
            assert next(parts) == text
            assert [call.kwargs["timeout"] for call in wait.call_args_list] == waits
            job.parts.append("下一句。")
            assert next(parts) == "下一句。"
            assert wait.call_args.kwargs["timeout"] == 0.45
    finally:
        controller.shutdown()


def test_tiny_interjection_joins_next_phrase_and_preserves_end():
    player = FakePlayer()
    controller = TtsController(SpeechModel(), player, FakeBus())
    try:
        controller.speak("好呀！", kind="segment", reply_id="a")
        controller.speak("我知道了。", kind="segment", reply_id="a")
        controller.speak("嗯。", kind="stream_end", reply_id="a")
        _wait_until(lambda: bool(player.events) and not controller.is_active)
        parts = [chunk.decode() for _, chunk in player.events]
        assert parts[0].startswith("好呀！我知道了。")
        assert "".join(parts) == "好呀！我知道了。嗯。"
    finally:
        controller.shutdown()


def test_grouping_keeps_one_tone_and_limits_text_per_call():
    player = FakePlayer()
    model = SpeechModel()
    controller = TtsController(model, player, FakeBus())
    try:
        with controller._condition:
            controller.speak("今天天气很好。", "joy", kind="segment", reply_id="a")
            for part in ("我们去散步吧！", "长" * 55):
                controller.speak(part, "sadness", kind="segment", reply_id="a")
            controller.speak("", kind="stream_end", reply_id="a")
        _wait_until(lambda: len(player.events) == 2)
        assert [chunk.decode() for _, chunk in player.events] == [
            "今天天气很好。我们去散步吧！", "长" * 55,
        ]
        assert model.tones[0] and model.tones[0] == model.tones[1]
    finally:
        controller.shutdown()
