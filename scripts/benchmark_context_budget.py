"""Compare context requests with fixed inputs and local fake models."""

import argparse
import json
from collections.abc import Callable
from statistics import median
from time import perf_counter

from yuki.cognition.brain.local.compose import LocalComposer
from yuki.cognition.brain.local.router import LocalRouter
from yuki.cognition.context.snapshot import ContextSnapshot
from yuki.cognition.l2.client import CloudClient
from yuki.cognition.l2.loop import AgentLoop
from yuki.cognition.l2.view import estimate_tokens
from yuki.functions.registry import FunctionRegistry

QUESTION = "QUESTION_MARKER：请结合最新的聊天原文解释原因。"
LONG_QUESTION = "QUESTION_START " + '请回答这个问题："详细内容"。' * 140 + " QUESTION_END"
RECENT_MARKERS = tuple(f"RECENT_{index}:" for index in range(4))
SNAPSHOT = ContextSnapshot(
    situation={"topic": "当前状态" * 30},
    summaries=("老摘要" * 350,) * 3,
    fallback_turns=tuple(
        {"kind": "agent", "content": f"旧记录{index}" + "旧" * 1000, "ts": 0}
        for index in range(8)
    ),
    recent_turns=tuple(
        {"kind": "user", "content": marker + "新" * 1000, "ts": 0}
        for marker in RECENT_MARKERS
    ),
)


def _json_valid(content: str) -> bool:
    try:
        json.loads(content)
    except json.JSONDecodeError:
        return False
    return True


def _metrics(payload: dict, question: str) -> dict:
    messages = payload["messages"]
    tools = payload.get("tools") or []
    estimate_body = {"messages": messages}
    if tools:
        estimate_body["tools"] = tools
    estimate = estimate_tokens(json.dumps(estimate_body, ensure_ascii=False, separators=(",", ":")))
    user_text = "\n".join(message["content"] for message in messages if message["role"] == "user")
    output = payload.get("max_tokens")
    return {
        "estimated_prompt_tokens": estimate,
        "estimated_total_with_reserve": estimate + output if output is not None else None,
        "output_reserve": output,
        "tool_schema_count": len(tools),
        "current_question_preserved": question in user_text,
        "recent_markers_retained": sum(marker in user_text for marker in RECENT_MARKERS),
    }


class _LocalModel:
    def __init__(self, response: str) -> None:
        self._response = response
        self.payload = {}

    def generate(self, messages: list[dict], *, max_new_tokens: int, timeout_ms: int) -> str:
        del timeout_ms
        self.payload = {"messages": messages, "max_tokens": max_new_tokens}
        return self._response


def _router_long() -> dict:
    model = _LocalModel('{"route":"local","confidence":1,"crisis":false}')
    LocalRouter(model).route(LONG_QUESTION, snapshot=SNAPSHOT)
    metrics = _metrics(model.payload, LONG_QUESTION)
    user = model.payload["messages"][-1]["content"]
    metrics["router_payload_is_json"] = _json_valid(user)
    metrics["question_prefix_retained"] = "QUESTION_START" in user
    return metrics


def _local_crowded() -> dict:
    model = _LocalModel("完成")
    LocalComposer(model).generate(QUESTION, SNAPSHOT)
    return _metrics(model.payload, QUESTION)


def _cloud(*, tool_rounds: int) -> dict:
    calls = []
    registry = FunctionRegistry()
    for index in range(6):
        registry.tool(f"fixture_{index}", description="合成工具说明。" * 18, params=None)(
            lambda _: "结果" * 2000
        )

    def post(url: str, headers: dict, payload: dict, timeout: float) -> dict:
        del url, headers, timeout
        calls.append(payload)
        message = {"content": "完成"}
        if len(calls) <= tool_rounds:
            message = {
                "content": "",
                "tool_calls": [{
                    "id": f"call-{len(calls)}",
                    "type": "function",
                    "function": {"name": "fixture_0", "arguments": "{}"},
                }],
            }
        return {"choices": [{"message": message}]}

    result = AgentLoop(
        CloudClient("http://local-fixture.invalid", "synthetic", post=post),
        registry,
        system_prompt="合成系统提示。" * 30,
        summarize=lambda _: "保留旧的查询结论。",
        compact_threshold_tokens=1 if tool_rounds else 0,
        clock=lambda: 0.0,
    ).run(QUESTION, SNAPSHOT)
    metrics = _metrics(calls[-1], QUESTION)
    metrics["peak_estimated_prompt_tokens"] = max(
        _metrics(call, QUESTION)["estimated_prompt_tokens"] for call in calls
    )
    metrics["completed"] = not result["failed"]
    tool_messages = [
        message["content"] for message in calls[-1]["messages"] if message["role"] == "tool"
    ]
    if tool_messages:
        metrics["tool_results_are_json"] = all(map(_json_valid, tool_messages))
    return metrics


def _sample(scenario: Callable[[], dict], runs: int) -> dict:
    metrics = scenario()
    durations = []
    for _ in range(runs):
        started = perf_counter()
        scenario()
        durations.append(1000 * (perf_counter() - started))
    return {**metrics, "local_median_ms": round(median(durations), 3)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=30)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be at least one")
    scenarios = {
        "router_long": _router_long,
        "local_crowded": _local_crowded,
        "cloud_crowded": lambda: _cloud(tool_rounds=0),
        "cloud_tool_compaction": lambda: _cloud(tool_rounds=2),
    }
    print(json.dumps({
        name: _sample(scenario, args.runs) for name, scenario in scenarios.items()
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
