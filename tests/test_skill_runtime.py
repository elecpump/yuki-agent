import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from tests.fakes import FakeBus
from yuki.cognition.brain.hub import DecisionHub
from yuki.cognition.brain.local.compose import LocalComposer
from yuki.cognition.brain.local.router import GateRoute, RouterDecision
from yuki.extensions import mcp, sensor
from yuki.extensions.skills import Settings, Skill, Skills
from yuki.extensions.turn import SkillTurn
from yuki.functions.registry import FunctionRegistry
from yuki.topics import Topics

ROOT = Path(__file__).parents[1]
GUIDES = {
    "short": {"guide": "start here"},
    "detail": {"guide": "give detail"},
    "test": {"guide": "quiz"},
}
BRANCHES = {"short": {"contains": "brief", "matched": "test", "otherwise": ""}}


def skill(**kwargs):
    fields = dict(name="demo", description="demo", instructions="be clear",
                  enabled=True, steps=GUIDES, workflow=list(GUIDES), branches=BRANCHES)
    return Skill.model_validate({**fields, **kwargs})


def catalog(tmp_path, **kwargs):
    settings = Settings(directory=str(tmp_path), state_file=str(tmp_path / "state.json"),
                        **kwargs)
    registry = FunctionRegistry()
    registry.skills = Skills(settings, registry, FakeBus())
    return registry.skills


def write_skill(tmp_path, name, **kwargs):
    folder = tmp_path / name
    folder.mkdir(exist_ok=True)
    fields = {"name": name, "description": name, "enabled": True, **kwargs}
    body = "---\n" + json.dumps(fields) + "\n---\nunique-style"
    (folder / "SKILL.md").write_text(body, encoding="utf8")


def test_branch_editor_persists_and_rejects_loops(tmp_path):
    write_skill(tmp_path, "demo", steps=GUIDES, workflow=list(GUIDES))
    skills = catalog(tmp_path)
    response = skills.manage({"name": "demo", "branches": BRANCHES})
    assert response["skills"][0]["branches"]["short"]["matched"] == "test"
    for invalid in ("short", "missing"):
        update = {"name": "demo", "branches": {"short": {"matched": invalid}}}
        assert "error" in skills.manage(update)
    assert "error" in skills.manage({"name": "demo", "workflow": ["test", "short"]})
    restored = catalog(tmp_path)
    assert restored.select("/demo").branches == skill().branches
    assert restored.manage({"name": "demo", "reset": True})["skills"][0]["branches"] == {}


@pytest.mark.parametrize(("query", "path"), [
    ("/demo BRIEF answer", ["short", "test"]),
    ("/demo full answer", ["short", "detail", "test"]),
    ("demo", []),
])
def test_guide_paths(tmp_path, query, path):
    turn = SkillTurn(catalog(tmp_path), skill(), time.monotonic() + 2)
    turn.prepare(query)
    assert turn.visited == path


@pytest.mark.parametrize("success", [True, False])
def test_tool_branch(tmp_path, monkeypatch, success):
    item = skill(steps={**GUIDES, "short": {"tool": "mcp.demo.read"}},
                 branches={"short": {"matched": "test", "otherwise": "detail"},
                           "detail": {"matched": "$end"}})
    server = mcp.Server(command="unused", tools=("read",), automatic=("read",))
    turn = SkillTurn(catalog(tmp_path, servers={"demo": server}), item, time.monotonic() + 2)
    monkeypatch.setattr(mcp, "invoke", lambda *args: {"ok": success})
    turn.prepare("/demo")
    assert turn.visited == ["short", "test" if success else "detail"]
    assert item.preview("", [] if success else ["short"]) == turn.visited
    assert turn.evidence[0]["ok"] == success
    with pytest.raises(ValidationError):
        skill(steps=item.steps, backend="local")


def test_preview_does_not_mutate_skill_or_run_external_commands(tmp_path, monkeypatch):
    write_skill(tmp_path, "demo", steps={"lookup": {"tool": "mcp.demo.read"},
                                       "fallback": {"guide": "no data"}},
                workflow=["lookup", "fallback"],
                branches={"lookup": {"matched": "$end", "otherwise": "fallback"}})
    server = mcp.Server(command="unused", tools=("read",), automatic=("read",))
    skills = catalog(tmp_path, servers={"demo": server})
    monkeypatch.setattr(mcp, "invoke", lambda *args: pytest.fail("unexpected external call"))
    assert skills.manage({"name": "demo", "preview": ""}) == {"path": ["lookup"]}
    assert skills.manage({"name": "demo", "preview": "", "failures": ["lookup"]}) == {
        "path": ["lookup", "fallback"],
    }
    assert not (tmp_path / "state.json").exists()


@pytest.mark.parametrize("stream", [True, False])
def test_local_composer_sees_only_this_turn_guidance(tmp_path, stream):
    write_skill(tmp_path, "demo", steps=GUIDES, workflow=list(GUIDES),
                branches=BRANCHES, backend="local")
    skills = catalog(tmp_path)
    calls = []

    class Local:
        def route(self, *args, **kwargs):
            return RouterDecision(GateRoute.CLOUD, 0.8)

        def generate(self, messages, **kwargs):
            calls.append(messages[0]["content"])
            return "OK"

        def generate_stream(self, messages, **kwargs):
            yield self.generate(messages)

    class Cloud:
        def generate(self, *args, **kwargs):
            pytest.fail("must not send a local skill to cloud")

    model = Local()
    composer = LocalComposer(model)
    hub = DecisionHub(FakeBus(), registry=skills.registry, bridge=Cloud(),
                      local_enabled=True, local_router=model, local_composer=composer)
    try:
        payload = {"text": "/demo brief"}
        if stream:
            payload["request_id"] = "test"
        assert hub.handle_chat_request(payload)["text"] == "OK"
        assert "unique-style" in calls[0] and "quiz" in calls[0]
        assert "give detail" not in calls[0]
        composer.generate("ordinary")
        assert "unique-style" not in calls[-1]
        model.generate = lambda *args, **kwargs: ""
        assert hub.handle_chat_request({"text": "/demo"})["reason"] == "local_skill_failed"
        hub.set_local_enabled(False)
        assert hub.handle_chat_request({"text": "/demo"})["reason"] == "local_skill_unavailable"
    finally:
        hub.close()


def test_sensor_watcher_lifecycle_and_expiry(tmp_path, monkeypatch):
    write_skill(tmp_path, "demo", source="app", events=["win"])
    path = tmp_path / "app.json"
    skills = catalog(tmp_path, sources={"app": str(path)})
    publisher = sensor.EventPublisher(path)
    with pytest.raises(ValueError):
        publisher.publish("")
    path.write_bytes(b"!" * 4097)
    assert sensor.read_event(path) is None
    skills.start()
    try:
        publisher.publish("win")
        deadline = time.monotonic() + 2
        while not skills.select("hello") and time.monotonic() < deadline:
            time.sleep(0.01)
        assert skills.select("hello").name == "demo"
        monkeypatch.setattr(sensor, "TTL_SECONDS", 0)
        assert skills.select("hello") is None
    finally:
        skills.close()
    assert skills._worker is None


@pytest.mark.e2e
def test_external_game_sensor_exports_only_the_label(tmp_path):
    out = tmp_path / "game.json"
    bus = FakeBus()
    registry = FunctionRegistry()
    settings = Settings(directory=str(ROOT / "extensions/examples"), sources={"game": str(out)},
                        state_file=str(tmp_path / "preferences.json"))
    skills = registry.skills = Skills(settings, registry, bus)
    skills.manage({"name": "level-complete", "enabled": True})
    prompts = []

    class Model:
        def route(self, *args, **kwargs):
            return RouterDecision(GateRoute.LOCAL, 1)

        def generate(self, messages, **kwargs):
            prompts.append(messages[0]["content"])
            return "OK"

    model = Model()
    hub = DecisionHub(bus, registry=registry, local_enabled=True, local_router=model,
                      local_composer=LocalComposer(model))
    skills.start()
    try:
        hub.handle_chat_request({"text": "怎么样"})
        assert "通关事件" not in prompts[-1]
        subprocess.run(
            [sys.executable, str(ROOT / "extensions/examples/game_events.py"), str(out)],
            input="IGNORED raw data\nLEVEL_COMPLETE private detail\n",
            text=True, check=True, timeout=8,
        )
        assert sensor.read_event(out).event == "level_complete"
        assert "private" not in out.read_text()
        deadline = time.monotonic() + 3
        while not skills.select("怎么样") and time.monotonic() < deadline:
            time.sleep(0.02)
        hub.on_user_utterance(Topics.USER_UTTERANCE, {"text": "怎么样"})
        assert "通关事件" in prompts[-1] and "private" not in prompts[-1]
        skills.manage({"name": "level-complete", "enabled": False})
        hub.handle_chat_request({"text": "怎么样"})
        assert "通关事件" not in prompts[-1]
    finally:
        skills.close()
        hub.close()
