"""A turn owns its tool grants. External tools never enter the shared registry."""

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from yuki.extensions import mcp
from yuki.extensions.skills import Skill, Skills, external


@dataclass
class SkillTurn:
    catalog: Skills
    skill: Skill
    deadline: float
    tools: list[dict] = field(default_factory=list)
    allowed: dict[str, str] = field(default_factory=dict)
    guides: list[str] = field(default_factory=list)
    evidence: list[dict] = field(default_factory=list)
    visited: list[str] = field(default_factory=list)

    @property
    def instructions(self) -> str:
        return "\n".join([self.skill.instructions, *(
            f"{i}. {guide}" for i, guide in enumerate(self.guides, 1)
        )])

    def prepare(self, text: str, interrupted: Callable[[], bool] | None = None) -> None:
        self.catalog.warm(self.skill)
        registry = self.catalog.registry
        for name in self.skill.tools:
            if interrupted and interrupted():
                return
            wire = registry.wire_name(name)
            if name in registry.names():
                schema = registry.get_tool_schema(name)
                schema["function"]["name"] = wire
            else:
                try:
                    spec, tool = external(self.catalog.settings, name)
                    params = mcp.schema_for(spec, tool, self.deadline)
                    schema = {"type": "function", "function": {
                        "name": wire, "description": tool, "parameters": params,
                    }}
                except Exception:
                    self.evidence.append({"tool": wire, "unavailable": True})
                    continue
            if len(json.dumps([*self.tools, schema], ensure_ascii=False)) > 4000:
                continue
            self.tools.append(schema)
            self.allowed[wire] = name
        parts = text.strip().split(maxsplit=1)
        if not parts or parts[0].casefold() != "/" + self.skill.name:
            return
        query = parts[1] if len(parts) > 1 else ""
        order = self.skill.workflow
        index = 0
        while index < len(order):
            if time.monotonic() >= self.deadline or (interrupted and interrupted()):
                break
            key = order[index]
            self.visited.append(key)
            step = self.skill.steps[key]
            success = True
            if step.guide:
                self.guides.append(step.guide)
            else:
                server, tool = external(self.catalog.settings, step.tool, automatic=True)
                reply = mcp.invoke(server, tool, step.args, self.deadline)
                success = reply["ok"]
                self.evidence.append({"step": key, "ok": success,
                                      "data": str(reply.get("result", ""))[:350]})
            index = self.skill.next_step(index, query, success)

    def dispatch(self, name: str, args: dict) -> dict | None:
        internal = self.allowed.get(name)
        if not internal:
            return {"ok": False, "error": {"code": "tool_not_allowed"}}
        if internal.startswith("mcp."):
            server, tool = external(self.catalog.settings, internal)
            return mcp.invoke(server, tool, args, self.deadline)
        return None
