import time

import pytest

from tests.cognition.test_hub_proactive import FakeBus
from yuki.cognition.brain.companion import DAY, Companion
from yuki.cognition.brain.hub import DecisionHub
from yuki.cognition.brain.persona import (
    YUKI_CHARACTER,
    YUKI_COMPANION_VOICE,
    YUKI_DIALOGUE_STYLE,
    YUKI_LOCAL_STYLE,
    add_dialogue_style,
)
from yuki.cognition.context.budget import content_size
from yuki.cognition.context.snapshot import ContextSnapshot
from yuki.cognition.context.store import ThreadTurnStore
from yuki.cognition.context.working import WorkingContext
from yuki.cognition.l2.view import CloudViewBuilder
from yuki.memory.manager import MemoryManager
from yuki.memory.store import MemoryStore
from yuki.topics import Topics


@pytest.fixture
def memory(tmp_path):
    manager = MemoryManager(MemoryStore(tmp_path / "test.db"))
    yield manager
    manager.close()


def scenario(memory, kind="open", sensitivity=0):
    return memory.write(
        "scenario",
        "钟楼暗门还打不开",
        sensitivity=sensitivity,
        metadata={"companion_kind": kind, "trigger": "钟楼暗门"},
    )


def test_callback_replay_across_restart(memory, tmp_path):
    mid = scenario(memory)
    now = time.time() + DAY
    path = tmp_path / "state.json"
    agent = Companion(memory, path, lambda: now)
    scene = ContextSnapshot(situation={"topic": "钟楼暗门"})
    assert agent.project(scene, "钟楼正门").topic_id is None
    match = agent.project(scene, proactive=True)
    assert match.topic_id == mid
    assert "结果未知" in CloudViewBuilder().format(match, "")
    assert agent.commit(match)
    assert "钟楼" not in path.read_text(encoding="utf8")
    agent = Companion(memory, path, lambda: now)
    assert agent.project(scene, proactive=True) is None
    assert agent.project(scene, "钟楼暗门").topic_id is None


def test_private_and_expired_sources(memory, tmp_path):
    now = time.time()
    agent = Companion(memory, tmp_path / "state.json", lambda: now)
    scenario(memory, sensitivity=1)
    assert agent.project(ContextSnapshot(), "钟楼暗门").topic_id is None
    scenario(memory)
    now += DAY * 8
    assert agent.project(ContextSnapshot(), "钟楼暗门").topic_id is None


def test_joke_cooldown_and_refusal(memory, tmp_path):
    now = time.time()
    path = tmp_path / "state.json"
    agent = Companion(memory, path, lambda: now)
    mid = scenario(memory, "joke")
    scene = ContextSnapshot(situation={"topic": "钟楼暗门"})
    assert agent.commit(agent.project(scene, proactive=True))
    assert agent.project(scene, proactive=True) is None
    now += DAY
    assert agent.project(scene, proactive=True).topic_id == mid
    agent.observe("别提了")
    assert Companion(memory, path, lambda: now).project(scene, proactive=True) is None


def test_mood_decays_and_work_suppresses(memory, tmp_path):
    now = 1234
    agent = Companion(memory, tmp_path / "state.json", lambda: now)
    agent.observe("终于过了")
    assert agent.affect() == "有点高兴"
    now += 61
    assert agent.affect() == "稍微高兴"
    now += 120
    assert not agent.affect()
    agent.observe("今天别开玩笑")
    assert agent.project(ContextSnapshot(), proactive=True) is None
    now += 301
    assert agent.project(ContextSnapshot(situation={"summary": "正在编程"}), proactive=True) is None


def test_voice_pause_completes_without_reply(memory, tmp_path):
    agent = Companion(memory, tmp_path / "state.json")
    bus = FakeBus()
    store = ThreadTurnStore(tmp_path / "thread.db")
    hub = DecisionHub(bus, context=WorkingContext(store), companion=agent)
    hub.on_user_utterance("", {"text": "我先回个消息"})
    assert not any(topic == Topics.REPLY for topic, _ in bus.published)
    assert [p.get("gesture") for t, p in bus.published if t == Topics.VOICE_TURN] == ["nod"]
    assert len(store.items()) == 1
    assert store.items()[0]["response_state"] == "completed"
    store.close()


@pytest.mark.parametrize("style", [YUKI_LOCAL_STYLE, YUKI_DIALOGUE_STYLE, YUKI_COMPANION_VOICE])
def test_keep_shared_voice_when_examples_do_not_fit(style):
    messages = [{"content": ""}]
    budget = content_size("\\n\\n" + YUKI_CHARACTER) + 20
    assert add_dialogue_style(messages, style, available=budget, current_turn="你好") >= 2
    assert messages[0]["content"].strip() == YUKI_CHARACTER


def test_withdrawn_source_cannot_be_delivered(memory, tmp_path):
    mid = scenario(memory)
    agent = Companion(memory, tmp_path / "state.json")
    scene = ContextSnapshot(situation={"topic": "钟楼暗门"})
    match = agent.project(scene, proactive=True)
    assert match.topic_id == mid
    memory.delete(mid)
    assert not agent.commit(match)
    assert agent.project(scene, proactive=True).topic_id is None


def test_resolved_before_first_callback_stays_closed(memory, tmp_path):
    scenario(memory)
    path = tmp_path / "state.json"
    agent = Companion(memory, path)
    agent.observe("钟楼暗门已经解决了")
    scene = ContextSnapshot(situation={"topic": "钟楼暗门"})
    assert Companion(memory, path).project(scene, proactive=True) is None
