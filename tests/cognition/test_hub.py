import math
import sqlite3
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor

import pytest

from tests.fakes import FakeBus
from yuki.cognition.brain.hub import (
    COGNITION_AWAKE_SERVICE,
    CRISIS_FALLBACK_REPLY,
    L2_UNAVAILABLE_NOTICE,
    DecisionHub,
    build_brain,
)
from yuki.cognition.brain.local.router import GateRoute, RouterDecision
from yuki.cognition.context.snapshot import ContextProjector, ContextSnapshot
from yuki.cognition.context.store import ThreadTurnStore
from yuki.cognition.context.working import WorkingContext
from yuki.cognition.l2.bridge import CloudBridge
from yuki.cognition.l2.chat import ChatReply
from yuki.cognition.l2.client import CloudClient, CloudError
from yuki.config import Config
from yuki.functions.registry import FunctionRegistry
from yuki.memory.manager import MemoryManager
from yuki.memory.store import MemoryStore
from yuki.topics import Topics


class FakeBridge:
    def __init__(self, reply=None, error=None):
        self._reply = reply
        self._error = error
        self.calls = []

    def generate(self, utterance, snapshot=None, memory=None):
        self.calls.append((utterance, snapshot, memory))
        if self._error:
            raise self._error
        return self._reply


class FakeLoop:
    def __init__(self, result=None, transition=None, check_interrupt=False):
        self.calls = []
        self.result = result or {
            "text": "cloud reply",
            "steps": 1,
            "interrupted": False,
            "failed": False,
        }
        self.transition = transition
        self.check_interrupt = check_interrupt

    def run(
        self,
        utterance,
        context=None,
        memory=None,
        *,
        crisis=False,
        on_transition=None,
        interrupt_check=None,
    ):
        self.calls.append({
            "utterance": utterance,
            "crisis": crisis,
            "on_transition": on_transition,
            "interrupt_check": interrupt_check,
        })
        if self.check_interrupt and interrupt_check is not None and interrupt_check():
            return {"text": "", "steps": 0, "interrupted": True, "failed": False}
        if self.transition is not None and on_transition is not None:
            on_transition(self.transition)
        return dict(self.result)


class FakeRouter:
    def __init__(self, decision):
        self.decision = decision
        self.calls = []

    def route(self, text, *, snapshot=None, situation=None):
        self.calls.append((text, snapshot, situation))
        return self.decision


class FakeComposer:
    def __init__(self, reply="local reply", error=None):
        self.reply = reply
        self.error = error
        self.calls = []

    def generate(self, utterance, snapshot=None, memory=None):
        self.calls.append((utterance, snapshot, memory))
        if self.error:
            raise self.error
        return self.reply


def _reply_text(bus) -> str | None:
    for topic, payload in reversed(bus.published):
        if topic == Topics.REPLY:
            return payload["text"]
    return None


def test_awake_is_silent(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    hub = DecisionHub(bus, memory=memory)
    result = hub.handle_awake_request({"source": "hotkey", "ts": 0.0})
    assert result["spoke"] is False
    assert result["text"] == ""
    assert _reply_text(bus) is None
    memory.close()


def test_local_disabled_utterance_goes_cloud_notice(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    hub = DecisionHub(bus, memory=memory, local_enabled=False)
    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "你好"})
    assert _reply_text(bus) == L2_UNAVAILABLE_NOTICE
    reply = next(payload for topic, payload in bus.published if topic == Topics.REPLY)
    assert reply["emotion"] == "neutral"
    memory.close()


def test_chat_request_does_not_publish_reply(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    hub = DecisionHub(bus, memory=memory, local_enabled=False)

    result = hub.handle_chat_request({"text": "你好"})

    assert result["text"] == L2_UNAVAILABLE_NOTICE
    assert result["spoke"] is True
    assert result["emotion"] == "neutral"
    assert _reply_text(bus) is None
    assert all(topic not in {Topics.VOICE_TURN, Topics.CHAT_DELTA} for topic, _ in bus.published)
    memory.close()


def test_text_chat_streams_local_reply_and_persists_it_once(tmp_path):
    bus = FakeBus()
    context = WorkingContext(ThreadTurnStore(tmp_path / "thread.db"))

    class Composer:
        def generate_stream(self, _utterance, *, snapshot, memory):
            yield "你好"
            assert bus.published[-1] == (Topics.CHAT_DELTA, {"request_id": "chat-1", "text": "你好"})
            assert [item["role"] for item in context.items()] == ["user"]
            yield "，很高兴见到你。"

    hub = DecisionHub(
        bus, context=context, local_enabled=True,
        local_router=FakeRouter(RouterDecision(GateRoute.LOCAL, 1.0)),
        local_composer=Composer(),
    )
    try:
        final = hub.handle_chat_request({"text": "打个招呼", "request_id": "chat-1"})

        assert final["text"] == "你好，很高兴见到你。"
        assert [
            payload["text"] for topic, payload in bus.published if topic == Topics.CHAT_DELTA
        ] == ["你好", "，很高兴见到你。"]
        assert [item["content"] for item in context.items()] == [final["text"], "打个招呼"]
        assert all(topic not in {Topics.VOICE_TURN, Topics.REPLY} for topic, _ in bus.published)
    finally:
        context.close()


@pytest.mark.parametrize("request_id", ["", "  chat-1", "chat\n1", "x" * 129, None])
def test_text_chat_rejects_invalid_stream_request_id(request_id):
    bus = FakeBus()
    hub = DecisionHub(bus)

    with pytest.raises(ValueError, match="invalid chat request ID"):
        hub.handle_chat_request({"text": "你好", "request_id": request_id})
    assert bus.published == []


@pytest.mark.parametrize("local", [False, True])
def test_partial_chat_stream_marks_turn_failed_without_fallback(tmp_path, local):
    bus = FakeBus()
    context = WorkingContext(ThreadTurnStore(tmp_path / "thread.db"))
    cloud_calls = []

    class Composer:
        def generate_stream(self, _utterance, *, snapshot, memory):
            yield "这条回复还没说完"
            raise TimeoutError("test local timeout")

    def stream_post(_url, _headers, _payload, _timeout):
        cloud_calls.append("stream")
        yield {"choices": [{"index": 0, "delta": {"content": "这条回复还没说完"}}]}
        raise TimeoutError("test cloud timeout")

    def unexpected_legacy(*_args):
        pytest.fail("partial output must not make the loop retry through legacy chat")

    client = CloudClient(
        "https://api.example.com/v1", "test", post=unexpected_legacy, stream_post=stream_post
    )
    hub = DecisionHub(
        bus, context=context, bridge=CloudBridge(client), local_enabled=local,
        local_router=FakeRouter(RouterDecision(GateRoute.LOCAL, 1.0)),
        local_composer=Composer(),
    )
    try:
        with pytest.raises(RuntimeError, match="文本回复生成中断") as error:
            hub.handle_chat_request({"text": "继续", "request_id": "chat-2"})

        if not local:
            assert "云端请求超时" in str(error.value)
        [turn] = list(context.items())
        assert turn["role"] == "user"
        assert turn["response_state"] == "failed"
        assert bus.published == [
            (Topics.CHAT_DELTA, {"request_id": "chat-2", "text": "这条回复还没说完"}),
        ]
        assert cloud_calls == ([] if local else ["stream"])
    finally:
        context.close()


def test_chat_request_is_not_interrupted_by_voice_probe(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    loop = FakeLoop(check_interrupt=True)
    hub = DecisionHub(bus, memory=memory, loop=loop, local_enabled=False)
    hub.on_user_utterance_probe(
        Topics.USER_UTTERANCE,
        {"text": "语音输入", "ts": time.time() + 1.0},
    )

    result = hub.handle_chat_request({"text": "桌面聊天请求"})

    assert loop.calls[0]["interrupt_check"] is None
    assert result["text"] == "cloud reply"
    assert _reply_text(bus) is None
    memory.close()


def test_cloud_bridge_uses_separate_executors_for_chat_and_voice(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    bridge = FakeBridge()
    bridge.loop = FakeLoop(transition="语音过渡")
    bridge.text_loop = FakeLoop(
        result={"text": "文字回复", "steps": 1, "interrupted": False, "failed": False},
    )
    hub = build_brain(bus, memory=memory, bridge=bridge, config=Config())

    chat = hub.handle_chat_request({"text": "桌面聊天请求"})

    assert chat["text"] == "文字回复"
    assert [call["utterance"] for call in bridge.text_loop.calls] == ["桌面聊天请求"]
    assert bridge.text_loop.calls[0]["on_transition"] is None
    assert bridge.text_loop.calls[0]["interrupt_check"] is None
    assert bridge.loop.calls == []
    assert _reply_text(bus) is None

    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "语音输入", "ts": time.time()})

    assert [call["utterance"] for call in bridge.loop.calls] == ["语音输入"]
    assert bridge.loop.calls[0]["interrupt_check"] is not None
    assert len(bridge.text_loop.calls) == 1
    replies = [payload for topic, payload in bus.published if topic == Topics.REPLY]
    assert [payload["kind"] for payload in replies] == ["transition", "final"]
    assert replies[0]["reply_id"] == replies[1]["reply_id"]
    memory.close()


def test_ordinary_reply_can_recover_a_cited_turn_from_an_older_segment(tmp_path):
    store = ThreadTurnStore(tmp_path / "thread.db", segment_max_turns=2)
    context = WorkingContext(store)
    try:
        source = store.add_user("ERR_CONFIG_42 表示部署目录里的配置缺失。", at=1)
        store.add_agent("我记下这个原因。", at=2, reply_to_turn_id=source)
        job = store.claim_segment_summary(at=3)
        assert job is not None
        store.complete_segment_summary(
            job.segment_id, "讨论过 ERR_CONFIG_42。", model="probe", prompt_version="v2",
            attempt=job.attempt, evidence_turn_ids=(source,),
        )
        recent = store.add_user("我们还聊了别的话题。", at=4)
        store.add_agent("是的。", at=5, reply_to_turn_id=recent)

        class Cloud:
            def chat(self, messages, tools=None, timeout_s=None, *, max_tokens=None):
                prompt = messages[-1]["content"]
                assert f"Turn {source}" in prompt
                assert "部署目录里的配置缺失" in prompt
                return ChatReply("之前的原因是配置缺失。")

        hub = DecisionHub(
            FakeBus(), bridge=CloudBridge(Cloud()), context=context,
            projector=ContextProjector(max_turns=2),
        )

        result = hub.handle_chat_request({"text": "上次说的「ERR_CONFIG_42」是什么意思？"})

        assert result["text"] == "之前的原因是配置缺失。"
    finally:
        context.close()


def test_desktop_analysis_runs_through_bridge_and_persists_text_reply(tmp_path):
    pytest.importorskip("langgraph")
    calls = []

    class Cloud:
        def chat(self, messages, tools=None, timeout_s=None, *, max_tokens=None):
            assert tools is None
            assert max_tokens > 0
            assert "Build failed because the config file is missing" in messages[-1]["content"]
            calls.append(timeout_s)
            return ChatReply("先检查配置文件路径。")

    registry = FunctionRegistry()

    @registry.tool("text.extract", description="test screen evidence")
    def extract(_):
        return {"text": "Build failed because the config file is missing", "confidence": 0.95}

    context = WorkingContext(ThreadTurnStore(tmp_path / "thread.db"))
    bus = FakeBus()
    composer = FakeComposer()
    hub = DecisionHub(
        bus,
        bridge=CloudBridge(Cloud(), registry),
        context=context,
        local_enabled=True,
        local_router=FakeRouter(RouterDecision(GateRoute.LOCAL, 1.0)),
        local_composer=composer,
    )

    try:
        result = hub.handle_chat_request({"text": "这个错误怎么解决？", "mode": "desktop_analysis"})

        assert result["reason"] == "desktop_analysis"
        assert result["text"] == "先检查配置文件路径。"
        assert [turn["content"] for turn in hub.history_turns(2)["turns"]] == [
            "先检查配置文件路径。", "这个错误怎么解决？",
        ]
        assert len(calls) == 1
        assert 0 < calls[0] <= 15
        assert composer.calls == []
        assert _reply_text(bus) is None
    finally:
        context.close()


@pytest.mark.parametrize("task", [{}, {"checkpointed": True, "task_id": "desktop-task"}])
def test_desktop_analysis_respects_existing_crisis_route(task):
    loop = FakeLoop()
    hub = DecisionHub(
        FakeBus(),
        loop=loop,
        local_enabled=True,
        local_router=FakeRouter(RouterDecision(GateRoute.CLOUD, 1.0, crisis=True)),
    )

    result = hub.handle_chat_request({"text": "需要帮助", "mode": "desktop_analysis", **task})

    assert result["reason"] == "crisis"
    assert loop.calls[0]["crisis"] is True


def test_desktop_analysis_reports_when_cloud_is_disabled():
    hub = DecisionHub(FakeBus())

    result = hub.handle_chat_request({"text": "分析这个页面", "mode": "desktop_analysis"})

    assert result["reason"] == "desktop_analysis_unavailable"
    assert "启用云端模型" in result["text"]


def test_checkpointed_desktop_analysis_resumes_and_persists_one_reply(tmp_path):
    pytest.importorskip("langgraph.checkpoint.sqlite")
    screen_reads = []
    registry = FunctionRegistry()

    @registry.tool("text.extract", description="test screen evidence")
    def extract(_):
        screen_reads.append("screen")
        return {"text": "The build is waiting for a required settings file", "confidence": 0.95}

    class Cloud:
        def __init__(self, failing):
            self.failing = failing
            self.calls = 0

        def chat(self, messages, *, timeout_s=None, max_tokens=None):
            self.calls += 1
            if self.failing:
                raise CloudError("simulated disconnect before synthesis completed")
            assert "required settings file" in messages[-1]["content"]
            return ChatReply("检查设置文件。")

    checkpoint_path = str(tmp_path / "desktop.db")
    history_path = tmp_path / "thread.db"
    payload = {
        "text": "这个错误怎么解决？",
        "mode": "desktop_analysis",
        "task_id": "durable-task",
        "checkpointed": True,
    }

    first_context = WorkingContext(ThreadTurnStore(history_path))
    first_model = Cloud(failing=True)
    first_hub = DecisionHub(
        FakeBus(),
        bridge=CloudBridge(first_model, registry, desktop_checkpoint_path=checkpoint_path),
        context=first_context,
    )
    try:
        failed = first_hub.handle_chat_request(payload)
        assert failed["reason"] == "desktop_analysis_failed"
        assert not failed["spoke"]
        assert [turn["role"] for turn in first_context.items()] == ["user"]
    finally:
        first_context.close()

    recovered_context = WorkingContext(ThreadTurnStore(history_path))
    recovered_model = Cloud(failing=False)
    recovered_hub = DecisionHub(
        FakeBus(),
        bridge=CloudBridge(recovered_model, registry, desktop_checkpoint_path=checkpoint_path),
        context=recovered_context,
    )
    try:
        completed = recovered_hub.handle_chat_request(payload)
        repeated = recovered_hub.handle_chat_request(payload)

        assert completed["text"] == "检查设置文件。"
        assert completed["user_turn_id"] == failed["user_turn_id"]
        assert repeated == completed
        assert [turn["role"] for turn in recovered_context.items()] == ["agent", "user"]
        assert recovered_context.items()[-1]["response_state"] == "completed"
        assert screen_reads == ["screen"]
        assert first_model.calls == recovered_model.calls == 1
    finally:
        recovered_context.close()


def test_checkpointed_desktop_analysis_allows_chat_and_shares_in_flight_result(
    tmp_path, monkeypatch,
):
    desktop_started = threading.Event()
    duplicate_waiting = threading.Event()
    release_desktop = threading.Event()
    desktop_calls = []

    class ObservedFuture(Future):
        def result(self, timeout=None):
            duplicate_waiting.set()
            return super().result(timeout=timeout)

    class Bridge(FakeBridge):
        def analyze_desktop(self, text, *, task_id):
            desktop_calls.append((text, task_id))
            desktop_started.set()
            assert release_desktop.wait(5)
            return "桌面回复"

    monkeypatch.setattr("yuki.cognition.brain.hub.Future", ObservedFuture)
    context = WorkingContext(ThreadTurnStore(tmp_path / "thread.db"))
    bus = FakeBus()
    hub = DecisionHub(bus, bridge=Bridge("普通回复"), context=context)
    task = {
        "text": "检查当前屏幕", "mode": "desktop_analysis",
        "task_id": "desktop-task", "checkpointed": True,
    }
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            desktop = pool.submit(hub.handle_chat_request, task)
            try:
                assert desktop_started.wait(2)
                duplicate = pool.submit(hub.handle_chat_request, task)
                assert duplicate_waiting.wait(2)
                with pytest.raises(ValueError, match="different utterance"):
                    hub.handle_chat_request({**task, "text": "这是另一个问题"})

                chat = pool.submit(hub.handle_chat_request, {"text": "普通对话"})
                reply = chat.result(timeout=2)
                assert reply["text"] == "普通回复"
                voice = pool.submit(hub.on_user_utterance, Topics.USER_UTTERANCE, {"text": "语音对话"})
                voice.result(timeout=2)
                assert not desktop.done() and not duplicate.done()
                assert [turn["content"] for turn in hub.history_turns()["turns"]] == [
                    "普通回复", "语音对话", "普通回复", "普通对话", task["text"],
                ]
            finally:
                release_desktop.set()

            result = desktop.result(timeout=2)
            assert duplicate.result(timeout=2) == result

        assert result["text"] == "桌面回复"
        assert hub.handle_chat_request(task) == result
        assert desktop_calls == [(task["text"], task["task_id"])]
        assert [payload["text"] for topic, payload in bus.published if topic == Topics.REPLY] == [
            "普通回复",
        ]
        turns = {turn["id"]: turn for turn in context.items()}
        for answer in (result, reply):
            assert turns[answer["agent_turn_id"]]["reply_to_turn_id"] == answer["user_turn_id"]
            assert turns[answer["user_turn_id"]]["response_state"] == "completed"
    finally:
        context.close()


def test_non_finite_voice_probe_is_ignored_instead_of_poisoning_future_loops(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    loop = FakeLoop(check_interrupt=True)
    hub = DecisionHub(bus, memory=memory, loop=loop, local_enabled=False)
    hub.on_user_utterance_probe(
        Topics.USER_UTTERANCE,
        {"text": "invalid timestamp", "ts": float("inf")},
    )

    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "你好", "ts": time.time()})

    assert _reply_text(bus) == "cloud reply"
    assert math.isfinite(hub._pending_input_ts)
    memory.close()


def test_interrupted_voice_loop_cancels_published_transition(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    loop = FakeLoop(
        transition="让我看看",
        result={"text": "", "steps": 1, "interrupted": True, "failed": False},
    )
    hub = DecisionHub(bus, memory=memory, loop=loop, local_enabled=False)

    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "查一下", "ts": 1.0})

    replies = [payload for topic, payload in bus.published if topic == Topics.REPLY]
    assert [payload["kind"] for payload in replies] == ["transition", "cancel"]
    assert replies[0]["reply_id"] == replies[1]["reply_id"]
    memory.close()


def test_crisis_loop_uses_crisis_mode_and_interrupt_falls_back(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    loop = FakeLoop(
        result={"text": "", "steps": 1, "interrupted": True, "failed": False},
    )
    router = FakeRouter(RouterDecision(GateRoute.CLOUD, 1.0, crisis=True))
    hub = DecisionHub(bus, memory=memory, loop=loop, local_router=router, local_enabled=True)

    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "我想死", "ts": 1.0})

    assert loop.calls[0]["crisis"] is True
    replies = [payload for topic, payload in bus.published if topic == Topics.REPLY]
    assert [payload["kind"] for payload in replies] == ["final"]
    assert replies[0]["text"] == CRISIS_FALLBACK_REPLY
    assert replies[0]["emotion"] == "sadness"
    memory.close()


def test_periodic_callback_does_not_drop_trigger_while_running(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    fired: list[int] = []
    first_started = threading.Event()
    release_first = threading.Event()
    second_finished = threading.Event()

    def callback():
        fired.append(1)
        if len(fired) == 1:
            first_started.set()
            assert release_first.wait(1.0)
        if len(fired) == 2:
            second_finished.set()

    hub = DecisionHub(
        bus,
        memory=memory,
        loop=FakeLoop(),
        local_enabled=False,
        periodic=[callback],
        periodic_interval=2,
    )
    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "一", "ts": 1.0})
    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "二", "ts": 2.0})
    assert first_started.wait(1.0)
    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "三", "ts": 3.0})
    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "四", "ts": 4.0})
    release_first.set()

    assert second_finished.wait(1.0)
    assert len(fired) == 2
    memory.close()


def test_utterance_observer_runs_after_context_is_updated(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    observed = []
    context = WorkingContext(ThreadTurnStore(tmp_path / "thread.db"))
    hub = DecisionHub(
        bus,
        memory=memory,
        loop=FakeLoop(),
        local_enabled=False,
        context=context,
        projector=ContextProjector(),
        utterance_observers=[lambda text: observed.append((text, context.turn_count()))],
    )

    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "你好", "ts": 1.0})

    assert observed == [("你好", 2)]
    context.close()
    memory.close()


def test_local_disabled_utterance_uses_cloud_when_available(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    bridge = FakeBridge(reply="cloud reply")
    hub = DecisionHub(bus, memory=memory, bridge=bridge, local_enabled=False)
    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "讲个笑话"})
    assert _reply_text(bus) == "cloud reply"
    assert bridge.calls[0][0] == "讲个笑话"
    memory.close()


def test_cloud_reply_uses_router_judged_emotion(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    decision = RouterDecision(GateRoute.CLOUD, 0.9, emotion="anger")
    hub = DecisionHub(
        bus,
        memory=memory,
        bridge=FakeBridge(reply="我听到了"),
        local_router=FakeRouter(decision),
        local_enabled=True,
    )

    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "气死我了"})

    reply = next(payload for topic, payload in bus.published if topic == Topics.REPLY)
    assert reply["emotion"] == "anger"
    memory.close()


def test_cloud_failure_notice_is_always_neutral(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    hub = DecisionHub(
        bus,
        memory=memory,
        bridge=FakeBridge(error=CloudError("boom")),
        local_enabled=False,
    )

    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "气死我了"})

    reply = next(payload for topic, payload in bus.published if topic == Topics.REPLY)
    assert reply["text"] == L2_UNAVAILABLE_NOTICE
    assert reply["emotion"] == "neutral"
    memory.close()


def test_crisis_uses_router_decision_and_static_fallback(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    router = FakeRouter(RouterDecision(GateRoute.CLOUD, 1.0, crisis=True))
    hub = DecisionHub(bus, memory=memory, local_router=router, local_enabled=True)
    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "我不想活了"})
    assert len(router.calls) == 1
    assert _reply_text(bus) == CRISIS_FALLBACK_REPLY
    memory.close()


def test_crisis_can_use_cloud_before_static_fallback(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    bridge = FakeBridge(reply="crisis cloud")
    router = FakeRouter(RouterDecision(GateRoute.CLOUD, 1.0, crisis=True))
    hub = DecisionHub(
        bus,
        memory=memory,
        bridge=bridge,
        local_router=router,
        local_enabled=True,
    )
    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "我想死"})
    assert _reply_text(bus) == "crisis cloud"
    memory.close()


def test_crisis_words_follow_model_route_when_not_flagged(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    decision = RouterDecision(GateRoute.LOCAL, 0.9)
    composer = FakeComposer(reply="local reply")
    hub = DecisionHub(
        bus,
        memory=memory,
        local_router=FakeRouter(decision),
        local_composer=composer,
        local_enabled=True,
    )
    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "我不想活了"})
    assert _reply_text(bus) == "local reply"
    assert composer.calls[0][0] == "我不想活了"
    memory.close()


def test_chat_local_route_uses_composer(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    decision = RouterDecision(GateRoute.LOCAL, 0.9)
    composer = FakeComposer(reply="local hi")
    hub = DecisionHub(
        bus,
        memory=memory,
        local_router=FakeRouter(decision),
        local_composer=composer,
        local_enabled=True,
    )
    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "你好"})
    assert _reply_text(bus) == "local hi"
    assert composer.calls[0][0] == "你好"
    memory.close()


def test_runtime_local_switch_changes_the_next_chat_route(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    router = FakeRouter(RouterDecision(GateRoute.LOCAL, 0.9))
    hub = DecisionHub(
        bus,
        memory=memory,
        loop=FakeLoop(),
        local_router=router,
        local_composer=FakeComposer(reply="local reply"),
        local_enabled=True,
    )

    assert hub.local_enabled() is True
    hub.set_local_enabled(False)
    assert hub.handle_chat_request({"text": "关闭后"})["text"] == "cloud reply"
    assert router.calls == []

    hub.set_local_enabled(True)
    assert hub.handle_chat_request({"text": "重新开启"})["text"] == "local reply"
    assert router.calls[0][0] == "重新开启"
    memory.close()


def test_chat_local_failure_falls_to_cloud_notice(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    decision = RouterDecision(GateRoute.LOCAL, 0.9)
    hub = DecisionHub(
        bus,
        memory=memory,
        local_router=FakeRouter(decision),
        local_composer=FakeComposer(reply=""),
        local_enabled=True,
    )
    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "你好"})
    assert _reply_text(bus) == L2_UNAVAILABLE_NOTICE
    memory.close()


def test_decision_trace_includes_route(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    records = []
    hub = DecisionHub(bus, memory=memory, local_enabled=False)
    hub._trace_logger = type("L", (), {"info": lambda self, _evt, **kw: records.append(kw)})()
    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "你好"})
    assert records[0]["route"] == "cloud"
    assert records[0]["reply_id"]
    assert "tier" not in records[0]
    assert "intent" not in records[0]
    memory.close()


class FakeContext:
    def __init__(self):
        self.users = []
        self.agents = []
        self.situations = []
        self.snap = ContextSnapshot()

    def add_user(self, text):
        self.users.append(text)

    def add_agent(self, text):
        self.agents.append(text)

    def update_situation(self, payload):
        self.situations.append(payload)


class FakeProjector:
    def build(self, working):
        return working.snap


def test_hub_writes_context_without_double_write(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    ctx = FakeContext()
    hub = DecisionHub(
        bus,
        memory=memory,
        context=ctx,
        projector=FakeProjector(),
        local_enabled=False,
    )
    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "你好"})
    assert ctx.users == ["你好"]
    assert ctx.agents == [L2_UNAVAILABLE_NOTICE]
    memory.close()


def test_hub_persists_user_before_generation_and_links_reply(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    turn_store = ThreadTurnStore(tmp_path / "thread.db")
    context = WorkingContext(turn_store)

    class InspectingBridge:
        def generate(self, utterance, snapshot=None, memory=None):
            turns = turn_store.items()
            assert [(turn["role"], turn["response_state"]) for turn in turns] == [
                ("user", "pending")
            ]
            assert snapshot.recent_turns == ()
            return "已经记下了"

    hub = DecisionHub(
        bus,
        memory=memory,
        bridge=InspectingBridge(),
        context=context,
        projector=ContextProjector(),
        local_enabled=False,
    )

    result = hub.handle_chat_request({"text": "别忘了这句话"})

    turns = turn_store.items()
    assert [(turn["role"], turn["content"]) for turn in turns] == [
        ("agent", "已经记下了"),
        ("user", "别忘了这句话"),
    ]
    assert turns[0]["reply_to_turn_id"] == turns[1]["id"]
    assert turns[1]["response_state"] == "completed"
    assert result["user_turn_id"] == turns[1]["id"]
    assert result["agent_turn_id"] == turns[0]["id"]
    turn_store.close()
    memory.close()


def test_voice_utterance_publishes_persisted_user_and_reply_turns(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    turn_store = ThreadTurnStore(tmp_path / "thread.db")
    context = WorkingContext(turn_store)
    hub = DecisionHub(
        bus,
        memory=memory,
        bridge=FakeBridge(reply="语音回复"),
        context=context,
        projector=ContextProjector(),
        local_enabled=False,
        clock=lambda: 42.0,
    )

    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "语音问题", "ts": 41.0})

    events = [payload for topic, payload in bus.published if topic == Topics.VOICE_TURN]
    assert events == [
        {
            "kind": "user",
            "turn_id": 1,
            "reply_to_turn_id": None,
            "text": "语音问题",
            "ts": 41.0,
        },
        {
            "kind": "reply",
            "turn_id": 2,
            "reply_to_turn_id": 1,
            "text": "语音回复",
            "ts": 42.0,
        },
    ]
    turn_store.close()
    memory.close()


def test_history_turns_returns_latest_non_proactive_turns(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    turn_store = ThreadTurnStore(tmp_path / "thread.db")
    context = WorkingContext(turn_store)
    context.add_agent("主动问候")
    user_id = context.add_user("第一问")
    context.add_agent("第一答", reply_to_turn_id=user_id)
    second_id = context.add_user("第二问")
    context.add_agent("第二答", reply_to_turn_id=second_id)
    hub = DecisionHub(bus, memory=memory, context=context, projector=ContextProjector())

    result = hub.history_turns(2)

    assert [(turn["role"], turn["content"]) for turn in result["turns"]] == [
        ("agent", "第二答"),
        ("user", "第二问"),
    ]
    assert all(turn["source"] != "proactive" for turn in result["turns"])
    assert set(result["turns"][0]) == {"id", "role", "source", "content", "ts"}
    turn_store.close()
    memory.close()


def test_interrupted_voice_utterance_publishes_only_the_user_turn(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    turn_store = ThreadTurnStore(tmp_path / "thread.db")
    context = WorkingContext(turn_store)
    loop = FakeLoop(
        result={"text": "", "steps": 1, "interrupted": True, "failed": False},
    )
    hub = DecisionHub(
        bus,
        memory=memory,
        loop=loop,
        context=context,
        projector=ContextProjector(),
        local_enabled=False,
    )

    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "先停一下", "ts": 41.0})

    events = [payload for topic, payload in bus.published if topic == Topics.VOICE_TURN]
    assert [(event["kind"], event["text"]) for event in events] == [("user", "先停一下")]
    assert turn_store.items()[0]["response_state"] == "interrupted"
    turn_store.close()
    memory.close()


def test_hub_marks_user_turn_interrupted_when_no_reply_is_committed(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    turn_store = ThreadTurnStore(tmp_path / "thread.db")
    context = WorkingContext(turn_store)
    loop = FakeLoop(
        result={"text": "", "steps": 1, "interrupted": True, "failed": False},
    )
    hub = DecisionHub(
        bus,
        memory=memory,
        loop=loop,
        context=context,
        projector=ContextProjector(),
        local_enabled=False,
    )

    result = hub.handle_chat_request({"text": "先停一下"})

    assert result["spoke"] is False
    assert turn_store.items()[0]["response_state"] == "interrupted"
    turn_store.close()
    memory.close()


def test_hub_marks_failed_and_does_not_publish_when_reply_persistence_fails(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    thread_path = tmp_path / "thread.db"
    turn_store = ThreadTurnStore(thread_path)
    context = WorkingContext(turn_store)
    with sqlite3.connect(thread_path) as connection:
        connection.execute(
            """
            CREATE TRIGGER reject_agent_turn
            BEFORE INSERT ON thread_turns
            WHEN NEW.role = 'agent'
            BEGIN
                SELECT RAISE(ABORT, 'agent persistence failed');
            END
            """
        )
    hub = DecisionHub(
        bus,
        memory=memory,
        bridge=FakeBridge(reply="不会成功提交"),
        context=context,
        projector=ContextProjector(),
        local_enabled=False,
    )

    try:
        with pytest.raises(sqlite3.IntegrityError, match="agent persistence failed"):
            hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "请回答"})

        assert _reply_text(bus) is None
        assert turn_store.items()[0]["response_state"] == "failed"
    finally:
        turn_store.close()
        memory.close()


def test_hub_marks_user_turn_failed_when_generation_raises(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    turn_store = ThreadTurnStore(tmp_path / "thread.db")
    context = WorkingContext(turn_store)

    class ExplodingRouter:
        def route(self, text, *, snapshot=None, situation=None):
            raise RuntimeError("generation exploded")

    hub = DecisionHub(
        bus,
        memory=memory,
        local_router=ExplodingRouter(),
        context=context,
        projector=ContextProjector(),
        local_enabled=True,
    )

    try:
        with pytest.raises(RuntimeError, match="generation exploded"):
            hub.handle_chat_request({"text": "触发异常"})

        assert turn_store.items()[0]["response_state"] == "failed"
    finally:
        turn_store.close()
        memory.close()


def test_select_situation_prefers_deep_for_same_source(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    hub = DecisionHub(bus, memory=memory)
    hub.on_situation_update(
        Topics.SITUATION_UPDATE,
        {"layer": "fast", "source_id": "article-1", "topic": "fast"},
    )
    hub.on_situation_update(
        Topics.SITUATION_UPDATE,
        {"layer": "deep", "source_id": "article-1", "topic": "deep"},
    )
    assert hub._context["topic"] == "deep"
    memory.close()


def test_select_situation_does_not_replace_newer_fast_with_old_deep():
    hub = DecisionHub(FakeBus())
    hub.on_situation_update(Topics.SITUATION_UPDATE, {
        "layer": "deep", "source_id": "same-page", "frame_id": 9,
        "frame_ts": 100.0, "topic": "older content",
    })
    hub.on_situation_update(Topics.SITUATION_UPDATE, {
        "layer": "fast", "source_id": "same-page", "frame_id": 9,
        "frame_ts": 200.0, "topic": "latest content",
    })

    assert hub._context["topic"] == "latest content"


def test_single_turn_writer_no_double_write(tmp_path):
    bus = FakeBus()
    manager = MemoryManager(MemoryStore(tmp_path / "m.db"))
    working = WorkingContext(ThreadTurnStore(tmp_path / "thread.db"))
    hub = DecisionHub(bus, memory=manager, context=working, local_enabled=False)
    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "你好"})
    assert working.turn_count() == 2
    contents = [it["content"] for it in working.items()]
    assert "你好" in contents
    assert L2_UNAVAILABLE_NOTICE in contents
    working.close()
    manager.close()


def test_build_brain_subscribes_and_configures(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    build_brain(
        bus,
        memory=memory,
        registry=FunctionRegistry(),
        config=Config(persona={"snapshots_path": str(tmp_path / "persona.json")}),
    )
    assert COGNITION_AWAKE_SERVICE in bus.services
    assert Topics.AWAKE not in bus.subscriptions
    assert Topics.USER_UTTERANCE in bus.subscriptions
    assert len(bus.subscriptions[Topics.USER_UTTERANCE]) == 2
    assert Topics.SITUATION_UPDATE in bus.subscriptions
    memory.close()


def test_cloud_failure_returns_notice(tmp_path):
    bus = FakeBus()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    hub = DecisionHub(
        bus,
        memory=memory,
        bridge=FakeBridge(error=CloudError("boom")),
        local_enabled=False,
    )
    hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "讲个笑话"})
    assert _reply_text(bus) == L2_UNAVAILABLE_NOTICE
    memory.close()


def test_chat_cloud_error_is_actionable_and_redacted(tmp_path):
    from urllib.error import HTTPError

    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    try:
        error = CloudError("private response")
        error.__cause__ = HTTPError("private url", 401, "private key", {}, None)
        hub = DecisionHub(FakeBus(), memory=memory, local_enabled=False,
                          bridge=FakeBridge(error=error))
        reply = hub.handle_chat_request({"text": "你好"})["text"]
        assert "401" in reply and "密钥" in reply
        assert "private" not in reply
    finally:
        memory.close()


@pytest.mark.parametrize("status, expected", [(402, "余额"), (429, "配额"), (503, "服务异常")])
def test_cloud_stream_status_before_first_token(status, expected):
    from urllib.error import HTTPError

    def stream_post(*args):
        raise HTTPError("private url", status, "private key", {}, None)

    client = CloudClient("https://example.com", "test", stream_post=stream_post)
    hub = DecisionHub(FakeBus(), bridge=CloudBridge(client), local_enabled=False)
    reply = hub.handle_chat_request({"text": "你好", "request_id": "chat-1"})["text"]
    assert str(status) in reply and expected in reply
    assert "private" not in reply


@pytest.mark.parametrize("voice", [True, False])
@pytest.mark.parametrize("question", ["你看得到我的桌面吗？", "Uki,我现在的桌面显示的是什么？"])
def test_ordinary_screen_request_uses_live_evidence_even_when_routed_local(voice, question):
    pytest.importorskip("langgraph")
    bus, registry, calls = FakeBus(), FunctionRegistry(), []

    @registry.tool("text.extract", description="test")
    def read(_):
        calls.append("screen")
        return {"text": "正在显示文件管理器中的下载目录，当前选中了春游照片这个文件夹。"}

    @registry.tool("memory.query", description="test")
    def query(_):
        pytest.fail("a question about the live screen does not need personal memories")

    class Cloud:
        def chat(self, messages, **kwargs):
            assert "春游照片" in messages[-1]["content"]
            calls.append("answer")
            return ChatReply("你打开了下载目录，选中了春游照片。")

    composer = FakeComposer()
    hub = DecisionHub(
        bus, bridge=CloudBridge(Cloud(), registry), local_enabled=True,
        local_router=FakeRouter(RouterDecision(GateRoute.LOCAL, 1.0)), local_composer=composer,
    )
    if voice:
        hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": question, "ts": time.time()})
        answer = _reply_text(bus)
    else:
        answer = hub.handle_chat_request({"text": question, "request_id": "chat"})["text"]
    assert calls == ["screen", "answer"]
    assert "春游照片" in answer
    assert not composer.calls


@pytest.mark.parametrize("text", [
    "别看我的屏幕", "我看到桌面上有个文件", "教我怎么识别桌面的文字",
    "我想换桌面壁纸", "我在看屏幕，等会再说", "桌面是什么？", "帮我看看桌面客户端的代码", "你听得到吗？",
])
def test_screen_mentions_do_not_force_desktop_mode(text):
    from yuki.cognition.desktop_intent import requests_screen

    assert not requests_screen(text)


def test_live_screen_failure_reports_only_verified_window_without_cloud():
    pytest.importorskip("langgraph")
    registry = FunctionRegistry()

    @registry.tool("text.extract", description="test")
    def read(_):
        return {"text": "", "degraded": True, "reason": "ocr_timeout"}

    @registry.tool("window.info", description="test")
    def window(_):
        return {"title": "编辑器"}

    hub = DecisionHub(FakeBus(), bridge=CloudBridge(object(), registry), local_enabled=False)
    answer = hub.handle_chat_request({"text": "帮我识别一下桌面"})["text"]
    assert "编辑器" in answer and "还没读到" in answer


def test_web_followups_override_local_guess_then_release(tmp_path):
    memory = MemoryManager(MemoryStore(tmp_path / "web.db"))
    loop = FakeLoop()
    composer = FakeComposer()
    hub = DecisionHub(
        FakeBus(), memory=memory, loop=loop,
        local_router=FakeRouter(RouterDecision(GateRoute.LOCAL, 0.9)),
        local_composer=composer, local_enabled=True,
    )
    try:
        for text in ("查一查南京今天的天气。", "你用的啥关键词，让你查南京的，为什么能查到美国来？",
                     "查好了没？", "打开气象局首页看一看。"):
            assert hub.handle_chat_request({"text": text})["text"] == "cloud reply"
        assert not composer.calls
        assert hub.handle_chat_request({"text": "今天有点累"})["text"] == "local reply"
        assert hub.handle_chat_request({"text": "继续"})["text"] == "local reply"
        assert len(loop.calls) == 4
    finally:
        memory.close()
