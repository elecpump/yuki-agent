import time

import pytest

from tests.fakes import FakeBus
from yuki.cognition.brain.hub import DecisionHub
from yuki.cognition.l2.chat import ChatReply
from yuki.cognition.l2.loop import AgentLoop
from yuki.extensions.scenes import SceneEngine, classify, page_hint
from yuki.extensions.skills import Settings, Skills
from yuki.functions.registry import FunctionRegistry
from yuki.topics import Topics


@pytest.mark.parametrize(("app", "title", "scene"), [
    ("sumatrapdf", "Book", "reading"),
    ("chrome", "Paper.pdf - Chrome", "reading"),
    ("code", "Paper.pdf - Visual Studio Code", "coding"),
    ("msedge", "观看 · 哔哩哔哩", "video"),
    ("chrome", "腾讯文档", "editing"),
    ("chrome", "京东购物车", "shopping"),
])
def test_application_and_title(app, title, scene):
    assert classify(app, title, {}).name == scene


def test_weak_signals_are_ignored():
    assert not page_hint("https://mp.weixin.qq.com.example.org/s/123")
    assert classify("chrome", "知乎", {"summary": "搜索 消息 登录"}) is None
    assert classify("chrome", "Chat", {"summary": "你好！\n" * 90}) is None
    assert classify("chrome", "tab", {"content_type": "article", "confidence": .5}) is None
    assert classify("chrome", "tab", {"content_type": "article", "confidence": .8,
                                       "degraded": True}) is None
    prose = {"summary": "作者在这一段说明了概念的由来，然后给出具体例子。" * 18}
    assert classify("chrome", "tab", prose).name == "reading"
    assert classify("chrome", "YouTube", prose).name == "video"
    assert classify("chrome", "tab", {"content_type": "article", "confidence": .85}).name == "reading"


def test_pause_restore_and_expiry_without_leaking_title():
    now = [100.]
    engine = SceneEngine(clock=lambda: now[0], dwell_s=2, resume_s=30, idle_s=90)
    book = {"app": "chrome", "title": "private.pdf", "hwnd": 9}
    other = {"app": "wechat", "title": "friend", "hwnd": 8}
    engine.observe(book, True, 100)
    assert engine.status()["state"] == "pending"
    now[0] = 103
    engine.observe({"source_app": "chrome", "source_title": "private.pdf", "hwnd": 9,
                    "scroll_percent": 65}, False, 103)
    assert engine.status()["progress"] == 65
    now[0] = 104
    engine.observe(other, True, 104)
    assert engine.status()["state"] == "paused"
    assert not engine.observe(book, True, 103)
    assert "private" not in str(engine.status())
    now[0] = 105
    engine.observe(book, True, 105)
    assert engine.status()["resumed"] and engine.status()["progress"] == 65
    assert engine.status()["state"] == "active"
    now[0] = 106
    engine.observe(other, True, 106)
    now[0] = 137
    assert engine.status()["state"] == "idle"
    engine.observe(book, True, 137)
    assert engine.status()["progress"] is None
    now[0] = 228
    assert engine.status()["state"] == "idle"


def test_reading_switches_and_quiets_proactive_without_breaking_search(tmp_path):
    bus = FakeBus()
    registry = FunctionRegistry()
    registry.tool("web.search", description="search")(lambda _: None)
    settings = Settings(state_file=str(tmp_path / "skills.json"), scene_dwell_s=0)
    skills = registry.skills = Skills(settings, registry, bus)
    hub = DecisionHub(bus, registry=registry)
    calls = []

    class Client:
        def chat(self, messages, tools, **kwargs):
            calls.append((messages[0]["content"], tools))
            return ChatReply("ok")

    loop = AgentLoop(Client(), registry, system_prompt="base")
    try:
        skills.observe(Topics.FOCUS_CHANGED, {"app": "chrome", "title": "paper.pdf"})
        assert skills.select("这段是什么意思").name == "reading"
        assert hub._quiet_scene()
        loop.run("这段是什么意思")
        assert "区分作者观点" in calls[-1][0]
        loop.run("帮我查今天的新闻")
        assert calls[-1][1][0]["function"]["name"] == "web_search"
        skills.manage({"name": "debugging", "enabled": True})
        assert skills.select("/debugging 报错").name == "debugging"
        assert skills.select("帮我分析报错").name == "debugging"
        skills.observe(Topics.FOCUS_CHANGED, {"app": "chrome", "title": "YouTube"})
        assert not hub._quiet_scene()
        assert skills.select("继续") is None
        skills.observe(Topics.FOCUS_CHANGED, {"app": "chrome", "title": "paper.pdf"})
        assert skills.scene_status()["resumed"]
        skills.manage({"name": "reading", "enabled": False})
        assert not hub._quiet_scene() and not skills.select("继续")
    finally:
        hub.close()


def test_stable_browser_observation_and_stale_results(tmp_path):
    skills = Skills(Settings(directory="extensions/skills", scene_dwell_s=0,
                             state_file=str(tmp_path / "state.json")), FunctionRegistry(), FakeBus())
    skills.observe(Topics.FOCUS_CHANGED, {"app": "chrome", "title": "Page"})
    event = {"source_app": "chrome", "source_title": "Page", "observation_ts": time.time(),
             "page_hint": "reading", "scroll_percent": 18, "summary": "private excerpt"}
    skills.observe(Topics.SITUATION_UPDATE, event)
    assert skills.scene_status()["progress"] == 18
    assert skills.current_context(event) == event
    skills.observe(Topics.FOCUS_CHANGED, {"app": "chrome", "title": "New tab",
                                          "ts": event["observation_ts"] + .1})
    skills.observe(Topics.SITUATION_UPDATE, event)
    assert skills.select("这是什么") is None
    assert skills.reading_context() is None
    assert skills.current_context(event) is None
    skills.observe(Topics.FOCUS_CHANGED, {"app": "chrome", "title": "Page",
                                          "ts": event["observation_ts"] + .2})
    assert skills.reading_context()["summary"] == "private excerpt"
    assert "private" not in str(skills.scene_status())
    skills.observe(Topics.SITUATION_UPDATE, {**event, "summary": "fresh",
                                           "observation_ts": event["observation_ts"] + .3})
    assert skills.reading_context() is None
