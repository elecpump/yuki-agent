import json
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.fakes import FakeBus
from yuki.cognition.l2.chat import ChatReply, ToolCall
from yuki.cognition.l2.loop import AgentLoop
from yuki.extensions import mcp
from yuki.extensions.skills import Settings, Skills
from yuki.extensions.turn import SkillTurn
from yuki.functions.registry import FunctionRegistry, RegistryError
from yuki.functions.service import register_function_services
from yuki.topics import Topics


def install(root, name, options="", instruction="Use concise examples."):
    file = root / name / "SKILL.md"
    file.parent.mkdir(exist_ok=True)
    file.write_text(
        f"---\nname: {name}\ndescription: demo\nenabled: true\n{options}\n---\n{instruction}",
        encoding="utf8",
    )
    return file


def setup_catalog(root, *, models=None, **kwargs):
    catalog = FunctionRegistry()
    bus = FakeBus()
    catalog.tool("example.read", description="read")(lambda _: "ok")
    catalog.tool("example.hidden", description="hidden")(lambda _: pytest.fail("leaked"))
    settings = Settings(directory=str(root), state_file=str(root / "state.json"), **kwargs)
    catalog.skills = Skills(settings, catalog, bus, models)
    register_function_services(bus, catalog)
    return catalog.skills, bus


@pytest.mark.parametrize("backend", ["native", "langgraph"])
def test_skill_filters_schema_and_dispatch_for_one_turn(tmp_path, backend):
    install(tmp_path, "demo", "tools: [example.read]\nphrases: [explain]")
    skills, _ = setup_catalog(tmp_path)
    calls = []

    class Client:
        def chat(self, messages, tools, **kwargs):
            calls.append((messages[0]["content"], tools))
            if len(calls) == 1:
                return ChatReply(tool_calls=(
                    ToolCall("1", "example_hidden"), ToolCall("2", "example_read"),
                ))
            if len(calls) == 2:
                assert "tool_not_allowed" in messages[-2]["content"]
                assert json.loads(messages[-1]["content"])["result"] == "ok"
            return ChatReply("done")

    loop = AgentLoop if backend == "native" else pytest.importorskip(
        "yuki.cognition.l2.langgraph_loop"
    ).LangGraphAgentLoop
    agent = loop(Client(), skills.registry, system_prompt="base")
    assert agent.run("explain this")["text"] == "done"
    assert "concise" in calls[0][0]
    assert [s["function"]["name"] for s in calls[0][1]] == ["example_read"]
    agent.run("hello")
    assert "concise" not in calls[-1][0] and len(calls[-1][1]) == 2
    agent.run("/demo", crisis=True)
    assert "concise" not in calls[-1][0] and calls[-1][1] is None
    with pytest.raises(RegistryError):
        skills.registry.tool("example_read", description="conflict")(lambda _: None)


def test_reload_and_saved_steps_are_scoped_to_package(tmp_path):
    install(tmp_path, "bad", "tools: [mcp.secret.lookup]")
    file = install(tmp_path, "read", "steps: {a: {guide: first}, b: {guide: second}}")
    skills, bus = setup_catalog(tmp_path)
    assert bus.request("skills/manage", {})["errors"] == ["bad"]
    assert skills.manage({"name": "read", "workflow": ["missing"]}).get("error")
    skills.manage({"name": "read", "workflow": ["b", "a"]})
    skills, _ = setup_catalog(tmp_path)
    turn = SkillTurn(skills, skills.select("/read"), time.monotonic() + 2)
    turn.prepare("/read")
    assert turn.guides == ["second", "first"]
    skills.manage({"name": "read", "enabled": False})
    skills.manage({"reload": True})
    assert not skills.select("/read")
    file.unlink()
    assert not skills.manage({"reload": True})["skills"]


def test_fresh_sources_and_window_switch(tmp_path):
    event = tmp_path / "state-event.json"
    install(tmp_path, "game", "source: game\nevents: [win]")
    install(tmp_path, "edit", "apps: [editor.exe]")
    skills, _ = setup_catalog(tmp_path, sources={"game": str(event)})
    skills.observe(Topics.FOCUS_CHANGED, {"app": "Editor.exe"})
    assert skills.select("hello").name == "edit"
    skills.observe(Topics.FOCUS_CHANGED, {"app": "other"})
    skills.observe(Topics.SITUATION_UPDATE, {"source_app": "editor.exe", "observation_ts": 1})
    assert skills.select("hello") is None
    event.write_text(json.dumps({"ts": time.time(), "event": "win"}))
    assert skills.select("hello").name == "game"
    event.write_text(json.dumps({"ts": 1, "event": "win"}))
    assert skills.select("hello") is None


def test_model_request_is_deduplicated(tmp_path):
    called = threading.Event()
    requests = []

    class Models:
        def get_model_health(self, name):
            return {"runtime_enabled": name == "vlm", "runtime_state": "unloaded"}

        def submit_operation(self, action, name, **kwargs):
            requests.append((action, name))
            called.set()

    install(tmp_path, "vision", "models: [vlm, tts]")
    skills, _ = setup_catalog(tmp_path, models=Models())
    for _ in range(2):
        skills.warm(skills.select("/vision"))
    assert called.wait(1)
    assert requests == [("load", "vlm")]


def test_workflow_runs_only_explicitly_and_stops_on_failure(tmp_path, monkeypatch):
    install(tmp_path, "book", """phrases: [read]
steps:
  a: {tool: mcp.books.read}
  b: {tool: mcp.books.read}
workflow: [a, b]""")
    server = mcp.Server(command="unused", tools=("read",), automatic=("read",))
    skills, bus = setup_catalog(tmp_path, servers={"books": server})
    calls = []
    monkeypatch.setattr(mcp, "invoke", lambda *args: calls.append(args) or {"ok": False})
    for text, count in [("read", 0), ("/book", 1)]:
        turn = SkillTurn(skills, skills.select(text), time.monotonic() + 1)
        turn.prepare(text)
        assert len(calls) == count
    assert not bus.request("functions/call", {"name": "mcp.books.read"})["ok"]
    blocked, _ = setup_catalog(tmp_path, servers={"books": {"command": "unused", "tools": ["read"]}})
    assert blocked.select("/book") is None


@pytest.mark.e2e
def test_real_mcp_stdio_glossary(tmp_path):
    pytest.importorskip("mcp")
    pytest.importorskip("jsonschema")
    root = Path(__file__).parents[1] / "extensions" / "examples"
    server = mcp.Server(command=sys.executable, args=(str(root / "glossary.py"),),
                        tools=("lookup",), automatic=("lookup",), timeout_s=10)
    skills = Skills(Settings(directory=str(root), state_file=str(tmp_path / "state.json"),
                             servers={"glossary": server}), FunctionRegistry(), FakeBus())
    skills.manage({"name": "glossary", "enabled": True})
    turn = SkillTurn(skills, skills.select("/glossary"), time.monotonic() + 20)
    turn.prepare("/glossary")
    assert all(s["ok"] for s in turn.evidence)
    assert "语音活动检测" in turn.evidence[0]["data"]
    assert "光学字符识别" in turn.evidence[1]["data"]
    assert turn.dispatch("mcp_glossary_lookup", {"term": "OCR"})["ok"]
    assert not turn.dispatch("mcp_glossary_lookup", {"term": 1})["ok"]
