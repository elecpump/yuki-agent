"""Immutable skill definitions, per-turn selection and runtime management."""

import json
import re
import threading
import time
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from yuki.extensions import mcp
from yuki.extensions.scenes import SceneEngine
from yuki.extensions.sensor import Event, read_event
from yuki.topics import Topics


class Definition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Settings(Definition):
    directory: str = "extensions/skills"
    state_file: str = "data/skills.json"
    servers: dict[str, mcp.Server] = Field(default_factory=dict)
    sources: dict[str, str] = Field(default_factory=dict)
    scene_dwell_s: float = Field(default=2, ge=0, le=30)
    scene_resume_s: float = Field(default=120, ge=0, le=1800)
    scene_idle_s: float = Field(default=900, ge=10, le=7200)


class Step(Definition):
    tool: str = ""
    guide: str = Field(default="", max_length=160)
    args: dict = Field(default_factory=dict)


class Branch(Definition):
    contains: str = Field(default="", max_length=60)
    matched: str = ""
    otherwise: str = "$end"


class Skill(Definition):
    name: str = Field(pattern=r"^[a-z][a-z0-9-]{0,39}$")
    description: str = Field(min_length=1, max_length=200)
    instructions: str = Field(min_length=1, max_length=1600)
    enabled: bool = False
    backend: Literal["auto", "cloud", "local"] = "auto"
    priority: int = Field(default=0, ge=0, le=100)
    phrases: tuple[str, ...] = ()
    apps: tuple[str, ...] = ()
    scenes: tuple[Literal["reading", "video", "coding", "editing", "shopping", "gaming"], ...] = ()
    quiet: bool = False
    source: str = ""
    events: tuple[str, ...] = ()
    tools: tuple[str, ...] = Field(default=(), max_length=12)
    models: tuple[Literal["vlm", "tts", "stt"], ...] = ()
    steps: dict[str, Step] = Field(default_factory=dict, max_length=8)
    workflow: tuple[str, ...] = Field(default=(), max_length=5)
    branches: dict[str, Branch] = Field(default_factory=dict)

    @property
    def requires_tools(self) -> bool:
        return bool(self.tools or any(s.tool for s in self.steps.values()))

    def next_step(self, index: int, query: str, success: bool) -> int:
        """Runtime and dry runs use exactly the same forward-only transitions."""
        key = self.workflow[index]
        branch = self.branches.get(key)
        target = "" if success else "$end"
        if branch:
            matched = (success if self.steps[key].tool
                       else branch.contains.casefold() in query.casefold())
            target = branch.matched if matched else branch.otherwise
        if target == "$end":
            return len(self.workflow)
        return self.workflow.index(target, index + 1) if target else index + 1

    def preview(self, query: str, failures: list[str]) -> list[str]:
        path = []
        index = 0
        while index < len(self.workflow):
            key = self.workflow[index]
            path.append(key)
            index = self.next_step(index, query, not self.steps[key].tool or key not in failures)
        return path

    @model_validator(mode="after")
    def validate_refs(self):
        if len(set(self.workflow)) != len(self.workflow) or set(self.workflow) - self.steps.keys():
            raise ValueError("invalid workflow")
        if any(not s.strip() for s in (*self.phrases, *self.apps, *self.events)):
            raise ValueError("empty trigger")
        if bool(self.events) != bool(self.source):
            raise ValueError("source and events must be specified together")
        if len(set(self.tools)) != len(self.tools):
            raise ValueError("duplicate tool")
        if self.backend == "local" and self.requires_tools:
            raise ValueError("local skills only support guide steps")
        if any(not k.strip() or k == "$end" for k in self.steps):
            raise ValueError("invalid step identifier")
        for key, branch in self.branches.items():
            if key not in self.workflow:
                raise ValueError("inactive branch")
            if self.steps[key].tool and branch.contains:
                raise ValueError("tool branches use success or failure")
            allowed = {"", "$end", *self.workflow[self.workflow.index(key) + 1:]}
            if branch.matched not in allowed or branch.otherwise not in allowed:
                raise ValueError("branch must lead forward")
        return self


def load_skill(path: Path) -> Skill:
    if path.stat().st_size > 32768:
        raise ValueError("oversized file")
    head, body = path.read_text(encoding="utf-8-sig").removeprefix("---\n").split("\n---\n", 1)
    skill = Skill(instructions=body.strip(), **yaml.safe_load(head))
    if skill.name != path.parent.name:
        raise ValueError("directory name mismatch")
    return skill


def external(settings: Settings, name: str, *, automatic: bool = False):
    prefix, server, tool = name.split(".", 2)
    spec = settings.servers[server]
    if (prefix != "mcp" or tool not in spec.tools
            or (automatic and tool not in spec.automatic)):
        raise ValueError("not granted")
    return spec, tool


class Skills:
    def __init__(self, settings: Settings, registry, bus, models=None) -> None:
        self.settings = settings
        self.registry = registry
        self.models = models
        self.scenes = SceneEngine(dwell_s=settings.scene_dwell_s,
                                  resume_s=settings.scene_resume_s, idle_s=settings.scene_idle_s)
        self._lock = threading.RLock()
        self._events: dict[str, Event] = {}
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        self._app: str | None = None
        self._seen = 0.0
        self._requested: dict[str, float] = {}
        self._items: dict[str, Skill] = {}
        self._errors: dict[str, str] = {}
        self._state: dict = {}
        self._path = Path(settings.state_file)
        if self._path.is_file():
            try:
                parsed = json.loads(self._path.read_text(encoding="utf8"))
                if isinstance(parsed, dict):
                    self._state = parsed
            except (OSError, ValueError):
                pass
        self.reload()
        bus.subscribe(Topics.FOCUS_CHANGED, self.observe)
        bus.subscribe(Topics.SITUATION_UPDATE, self.observe)
        bus.respond("skills/manage", self.manage)

    def start(self) -> None:
        if not self.settings.sources or self._worker is not None:
            return
        self._stop.clear()
        self._worker = threading.Thread(
            target=self._watch, name="yuki-skill-sensors", daemon=True,
        )
        self._worker.start()

    def close(self) -> None:
        self._stop.set()
        if self._worker is not None:
            self._worker.join(timeout=1)
            if not self._worker.is_alive():
                self._worker = None

    def _watch(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                sources = {s.source for s in self._items.values() if s.enabled and s.source}
            events = {}
            for name in sources:
                event = read_event(Path(self.settings.sources[name]))
                if event:
                    events[name] = event
            with self._lock:
                if self._stop.is_set():
                    return
                for skill in self._items.values():
                    event = events.get(skill.source)
                    if (skill.enabled and event and event.event in skill.events
                            and event != self._events.get(skill.source)):
                        self.warm(skill)
                self._events = events
            self._stop.wait(0.25)

    def observe(self, topic: str, payload: dict) -> None:
        focus = topic == Topics.FOCUS_CHANGED
        try:
            stamp = float(payload.get("ts" if focus else "observation_ts", 0))
        except (ValueError, TypeError):
            return
        if focus and not stamp:
            stamp = time.time()
        with self._lock:
            if not self.scenes.observe(payload, focus, stamp):
                return
            if self._seen <= stamp <= time.time() + 1:
                self._app = str(payload.get("app" if focus else "source_app", "")).casefold()
                self._seen = stamp
                if focus:
                    for item in self._items.values():
                        if item.enabled and any(a.casefold() == self._app for a in item.apps):
                            self.warm(item)

    def scene_status(self) -> dict:
        with self._lock:
            status = self.scenes.status()
            candidates = [s for s in self._items.values() if s.enabled and status["name"] in s.scenes]
            selected = max(candidates, key=lambda s: (s.priority, s.name), default=None)
            active = selected if status["state"] == "active" else None
            return {**status, "skill": active.name if active else "",
                    "quiet": bool(active and active.quiet)}

    def reading_context(self) -> dict | None:
        with self._lock:
            status = self.scene_status()
            if status["name"] == "reading" and status["skill"]:
                return self.scenes.reading_context()
            return None

    def current_context(self, situation: dict | None) -> dict | None:
        """Don't reuse the previous window's evidence while the new capture is pending."""
        with self._lock:
            if restored := self.reading_context():
                return restored
            return None if self.scenes.predates_focus(situation) else situation

    def reload(self) -> None:
        items = {}
        errors = {}
        mcp.schemas.cache_clear()
        for path in sorted(Path(self.settings.directory).glob("*/SKILL.md")):
            try:
                item = load_skill(path)
                used = {self.registry.wire_name(n) for n in self.registry.names()}
                for name in item.tools:
                    if name in self.registry.names():
                        continue
                    external(self.settings, name)
                    wire = self.registry.wire_name(name)
                    if wire in used or not re.fullmatch("[a-zA-Z0-9_-]{1,64}", wire):
                        raise ValueError("ambiguous tool")
                    used.add(wire)
                for step in item.steps.values():
                    if bool(step.tool) == bool(step.guide):
                        raise ValueError("choose either a guide or a read-only tool")
                    if step.tool:
                        external(self.settings, step.tool, automatic=True)
                if item.source and item.source not in self.settings.sources:
                    raise ValueError("unknown event source")
                override = self._state.get(item.name, {})
                saved = {k: v for k, v in override.items()
                         if k in ("enabled", "workflow", "branches")}
                if "workflow" in saved:
                    # A renamed or removed step must not make the editor inaccessible.
                    saved["workflow"] = [k for k in saved["workflow"] if k in item.steps]
                try:
                    items[item.name] = Skill.model_validate({**item.model_dump(), **saved})
                except ValueError:
                    # Package changes can invalidate saved edges. Never silently run
                    # a different workflow in that case.
                    items[item.name] = item.model_copy(update={"enabled": False})
                    errors[item.name] = "已保存的分支与新版不兼容，已停用。请重置步骤。"
            except KeyError:
                errors[path.parent.name] = "找不到已授权的 MCP 服务或工具"
            except (ValueError, TypeError, yaml.YAMLError):
                errors[path.parent.name] = "检查文件格式、目录名、触发条件、步骤和工具授权"
            except Exception:
                errors[path.parent.name] = "读取技能文件失败"
        with self._lock:
            self._items, self._errors = items, errors

    def manage(self, payload: dict) -> dict:
        with self._lock:
            if payload.get("reload"):
                self.reload()
            if "name" in payload:
                name = payload["name"]
                if name not in self._items:
                    return {"error": "unknown_skill"}
                item = self._items[name]
                if "preview" in payload:
                    query = payload["preview"]
                    failures = payload.get("failures", [])
                    if (not isinstance(query, str) or len(query) > 500
                            or not isinstance(failures, list) or len(failures) > 8):
                        return {"error": "invalid_preview"}
                    return {"path": item.preview(query, failures)}
                values = {k: payload[k] for k in ("enabled", "workflow", "branches")
                          if k in payload}
                if name in self._errors and not payload.get("reset"):
                    return {"error": "reset_required"}
                if payload.get("reset"):
                    try:
                        original = load_skill(Path(self.settings.directory) / name / "SKILL.md")
                    except Exception:
                        return {"error": "reload_required"}
                    if original.steps != item.steps:
                        return {"error": "reload_required"}
                    values = original.model_dump(mode="json", include={"workflow", "branches"})
                try:
                    item = Skill.model_validate({**item.model_dump(), **values})
                    state = {**self._state, name: {
                        **self._state.get(name, {}), **values,
                    }}
                    self._path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = self._path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(state), encoding="utf8")
                    tmp.replace(self._path)
                except (OSError, ValueError):
                    return {"error": "invalid_skill_update"}
                self._state = state
                self._items[name] = item
                self._errors.pop(name, None)
            return {"errors": list(self._errors), "reasons": self._errors.copy(), "skills": [
                s.model_dump(include={"name", "description", "enabled", "tools", "workflow",
                                      "apps", "phrases", "models", "backend", "branches", "scenes",
                                      "source", "events"}, mode="json")
                | {"steps": {key: step.tool or step.guide for key, step in s.steps.items()},
                   "tool_steps": [key for key, step in s.steps.items() if step.tool]}
                for s in self._items.values()
            ]}

    def _event(self, skill: Skill) -> bool:
        if self._worker is None:
            event = read_event(Path(self.settings.sources[skill.source]))
        else:
            with self._lock:
                event = self._events.get(skill.source)
        return bool(event and event.fresh() and event.event in skill.events)

    def select(
        self, text: str, situation: dict | None = None, *, allow_scene: bool = True,
    ) -> Skill | None:
        with self._lock:
            items = list(self._items.values())
            app, seen = self._app, self._seen
            scene_skill = self.scene_status()["skill"] if allow_scene else ""
        text = text.strip().casefold()
        if not text:
            return None
        if app is None and situation:
            app = str(situation.get("source_app", "")).casefold()
            seen = situation.get("observation_ts", 0)
        if not isinstance(seen, (int, float)) or not 0 <= time.time() - seen <= 30:
            app = None
        matches = []
        for skill in items:
            if not skill.enabled:
                continue
            if text.startswith("/"):
                if text.split()[0] == "/" + skill.name:
                    return skill
                continue
            phrase = any(p.casefold() in text for p in skill.phrases)
            foreground = any(a.casefold() == app for a in skill.apps)
            event = bool(skill.source) and self._event(skill)
            scene_match = skill.name == scene_skill
            if phrase or foreground or event or scene_match:
                matches.append((phrase, event, scene_match, skill.priority, skill.name, skill))
        return max(matches)[-1] if matches else None

    def warm(self, skill: Skill) -> None:
        if not self.models:
            return
        for name in skill.models:
            with self._lock:
                now = time.monotonic()
                if now - self._requested.get(name, -100) < 30:
                    continue
                self._requested[name] = now
            threading.Thread(target=self._load, args=(name,), daemon=True).start()

    def _load(self, name: str) -> None:
        try:
            status = self.models.get_model_health(name)
            if status.get("runtime_enabled") and status.get("runtime_state") == "unloaded":
                self.models.submit_operation("load", name, reason="skill")
        except Exception:
            pass
