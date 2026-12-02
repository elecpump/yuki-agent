"""Cloud agent loop orchestration."""

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, TypedDict

from yuki.cognition.context.budget import RequestBudget, compact_json, fit_text
from yuki.cognition.context.snapshot import ContextSnapshot
from yuki.cognition.l2.client import CloudClient, CloudError
from yuki.cognition.l2.view import CloudViewBuilder
from yuki.functions.registry import FunctionRegistry
from yuki.memory.manager import MemoryManager

CRISIS_SYSTEM_PROMPT = (
    "你在和一位可能处于危机中的用户对话。只表达关怀、稳定情绪并建议求助，"
    "不要调用任何工具，不要追问细节。回复简短温暖。"
)

PREFERENCE_MEMORY_INSTRUCTION = (
    "仅当用户明确表达可长期复用且非敏感的偏好或纠正时，才可调用 memory.write，"
    '参数固定包含 memory_type="preference"、source="user"、sensitivity=0。'
    "涉及健康、身份、财务等敏感内容时，即使用户要求记住也不要写入；"
    "应简短说明当前不能持久保存敏感信息。"
    "不要从单次情绪、随口评价或模型推断中写入偏好；不确定时不要写。"
)

SUMMARIZE_PROMPT = (
    "请把以下内容压缩成 1-3 句简短中文摘要，保留关键事实与用户偏好，"
    "不要遗漏重要信息。"
)
SUMMARIZE_TIMEOUT_S = 2.0
DEFAULT_MAX_DURATION_S = 15.0
CLOUD_REQUEST_MAX_TOKENS = 8192
CLOUD_REPLY_MAX_TOKENS = 512
_SUMMARY_REPLY_MAX_TOKENS = 256
_REQUEST_BUDGET = RequestBudget(CLOUD_REQUEST_MAX_TOKENS, CLOUD_REPLY_MAX_TOKENS)
_BASE_MESSAGE_COUNT = 2  # the original system prompt and current user message


class _LoopResult(TypedDict):
    text: str
    steps: int
    interrupted: bool
    failed: bool


@dataclass(frozen=True)
class _LoopContext:
    crisis: bool
    on_transition: Callable[[str], None] | None
    interrupt_check: Callable[[], bool] | None
    on_delta: Callable[[str], None] | None = None


@dataclass(frozen=True)
class _LoopTurn:
    started: float
    messages: list[dict]
    tools: list[dict] | None
    step: int = 0
    tool_request: dict | None = None
    transition_sent: bool = False
    result: _LoopResult | None = None


def _failed(steps: int) -> _LoopResult:
    return {"text": "", "steps": steps, "interrupted": False, "failed": True}


def make_summarize(client: CloudClient) -> Callable[[list[str]], str]:
    def summarize(texts: list[str]) -> str:
        messages = [
            {"role": "system", "content": SUMMARIZE_PROMPT},
            {"role": "user", "content": ""},
        ]
        budget = RequestBudget(CLOUD_REQUEST_MAX_TOKENS, _SUMMARY_REPLY_MAX_TOKENS)
        messages[1]["content"] = fit_text(
            "\n".join(texts), budget.remaining_chars(messages), keep_tail=True
        )
        response = client.chat(
            messages,
            timeout_s=SUMMARIZE_TIMEOUT_S,
            max_tokens=_SUMMARY_REPLY_MAX_TOKENS,
        )
        summary = (response["choices"][0]["message"].get("content") or "").strip()
        if not summary:
            raise CloudError("empty summary")
        return summary

    return summarize


class AgentLoop:
    """Run a cloud model until it produces a final reply."""

    def __init__(
        self,
        client: CloudClient,
        registry: FunctionRegistry | None = None,
        *,
        system_prompt: str,
        view_builder: CloudViewBuilder | None = None,
        summarize: Callable[[list[str]], str] | None = None,
        max_steps: int = 3,
        max_duration_s: float = DEFAULT_MAX_DURATION_S,
        transition_fallback: str = "让我看一下……",
        tool_result_max_chars: int = 2000,
        compact_threshold_tokens: int = 0,
        clock: Callable[[], float] = time.monotonic,
        **_: Any,
    ) -> None:
        self._client = client
        self._registry = registry
        self._system = system_prompt
        self._summarize = summarize or make_summarize(client)
        self._view_builder = view_builder or CloudViewBuilder()
        self._max_steps = max_steps
        self._max_duration_s = max_duration_s
        self._transition_fallback = transition_fallback
        self._tool_result_max_chars = tool_result_max_chars
        self._compact_threshold_tokens = compact_threshold_tokens
        self._clock = clock

    def set_system_prompt(self, text: str) -> None:
        self._system = text

    def run(
        self,
        utterance: str,
        context: ContextSnapshot | None = None,
        memory: MemoryManager | None = None,
        *,
        crisis: bool = False,
        on_transition: Callable[[str], None] | None = None,
        interrupt_check: Callable[[], bool] | None = None,
        on_delta: Callable[[str], None] | None = None,
        **_: Any,
    ) -> _LoopResult:
        run_context = _LoopContext(crisis, on_transition, interrupt_check, on_delta)
        turn = self._prepare(utterance, context, memory, crisis=crisis)
        return self._execute(turn, run_context)

    def _execute(self, turn: _LoopTurn, context: _LoopContext) -> _LoopResult:
        while turn.result is None:
            turn = self._model_step(turn, context)
            if turn.result is None:
                turn = self._tool_step(turn, context)
        return turn.result

    def _prepare(
        self,
        utterance: str,
        context: ContextSnapshot | None,
        memory: MemoryManager | None,
        *,
        crisis: bool,
    ) -> _LoopTurn:
        started = self._clock()
        snapshot = context or ContextSnapshot()
        enriched = self._view_builder.enrich(snapshot, memory, utterance)
        system_content = (
            CRISIS_SYSTEM_PROMPT
            if crisis
            else f"{self._system}\n\n{PREFERENCE_MEMORY_INSTRUCTION}"
        )
        messages = [{"role": "system", "content": system_content}]
        messages.append({"role": "user", "content": ""})
        tools = (
            None
            if crisis
            else self._registry.tool_schemas(wire_names=True)
            if self._registry is not None
            else None
        )
        available = _REQUEST_BUDGET.remaining_chars(messages, tools)
        if available <= len("用户说："):
            raise CloudError("cloud request budget cannot fit system, tools and current question")
        if isinstance(self._view_builder, CloudViewBuilder):
            messages[1]["content"] = self._view_builder.format(
                enriched, utterance, max_content_chars=available
            )
        else:
            messages[1]["content"] = self._view_builder.format(enriched, utterance)
        if not _REQUEST_BUDGET.fits(messages, tools):
            raise CloudError("assembled cloud request exceeds prompt budget")
        return _LoopTurn(
            started,
            messages,
            tools,
            result=_failed(self._max_steps) if self._max_steps <= 0 else None,
        )

    def _remaining(self, turn: _LoopTurn) -> float:
        return self._max_duration_s - (self._clock() - turn.started)

    @staticmethod
    def _interrupted(context: _LoopContext, steps: int) -> _LoopResult | None:
        if context.interrupt_check is not None and context.interrupt_check():
            return {"text": "", "steps": steps, "interrupted": True, "failed": False}
        return None

    def _stopped(
        self, turn: _LoopTurn, context: _LoopContext, steps: int
    ) -> _LoopResult | None:
        if result := self._interrupted(context, steps):
            return result
        return _failed(steps) if self._remaining(turn) <= 0 else None

    def _model_step(self, turn: _LoopTurn, context: _LoopContext) -> _LoopTurn:
        steps = turn.step
        if result := self._interrupted(context, steps):
            return replace(turn, result=result)
        remaining = self._remaining(turn)
        if remaining <= 0:
            return replace(turn, result=_failed(steps))
        messages = turn.messages.copy()
        compaction_attempted = self._maybe_compact(messages, tools=turn.tools, budget_s=remaining)
        remaining = self._remaining(turn)
        if remaining <= 0:
            return replace(turn, result=_failed(steps))
        if compaction_attempted and (result := self._interrupted(context, steps)):
            return replace(turn, result=result)
        self._fit_tool_history(messages, turn.tools)
        chat_options = {
            "tools": turn.tools, "timeout_s": remaining, "max_tokens": CLOUD_REPLY_MAX_TOKENS,
        }
        chat_stream = getattr(self._client, "chat_stream", None)
        streaming = context.on_delta is not None and callable(chat_stream)
        if streaming:
            message, stopped = self._read_stream(
                chat_stream(messages, **chat_options), turn, context
            )
            if stopped is not None:
                return replace(turn, result=stopped)
        else:
            response = self._client.chat(messages, **chat_options)
            message = response["choices"][0]["message"]
        if result := self._stopped(turn, context, steps):
            return replace(turn, result=result)
        if message is None:
            raise CloudError("assistant stream ended without a completion")
        if message.get("tool_calls"):
            return replace(turn, messages=messages, tool_request=message, step=steps + 1)
        content = (message.get("content") or "").strip()
        if not content:
            raise CloudError("empty assistant reply")
        if result := self._stopped(turn, context, steps):
            return replace(turn, result=result)
        if not streaming and context.on_delta is not None:
            context.on_delta(content)
        return replace(turn, result={
            "text": content, "steps": steps + 1, "interrupted": False, "failed": False,
        })

    def _read_stream(
        self, chunks, turn: _LoopTurn, context: _LoopContext
    ) -> tuple[dict | None, _LoopResult | None]:
        content: list[str] = []
        tools: dict[int, dict] = {}
        draft_started = False
        assert context.on_delta is not None
        try:
            for chunk in chunks:
                if stopped := self._stopped(turn, context, turn.step):
                    return None, stopped
                if not isinstance(chunk, dict) or chunk.get("error"):
                    raise CloudError("cloud provider returned an invalid stream chunk")
                choice = next(
                    (item for item in chunk.get("choices") or [] if item.get("index", 0) == 0),
                    None,
                )
                if choice is None:
                    continue
                delta = choice.get("delta") or {}
                for fragment in delta.get("tool_calls") or []:
                    if not tools and draft_started:
                        context.on_delta("")  # Clear provisional prose before dispatching tools.
                    _add_tool_fragment(tools, fragment)
                text = delta.get("content")
                if isinstance(text, str) and text:
                    content.append(text)
                    if not tools:
                        visible = text if draft_started else text.lstrip()
                        if visible:
                            context.on_delta(visible)
                            draft_started = True
                finish_reason = choice.get("finish_reason")
                if finish_reason:
                    if finish_reason == "tool_calls" and not tools:
                        raise CloudError("assistant stream ended without its tool calls")
                    if any(
                        not tool["id"] or not tool["function"]["name"] for tool in tools.values()
                    ):
                        raise CloudError("assistant stream ended with incomplete tool calls")
                    return {
                        "content": "".join(content),
                        "tool_calls": [tools[index] for index in sorted(tools)],
                    }, None
        finally:
            close = getattr(chunks, "close", None)
            if callable(close):
                close()
        return None, None

    def _tool_step(self, turn: _LoopTurn, context: _LoopContext) -> _LoopTurn:
        message = turn.tool_request
        assert message is not None
        steps = turn.step - 1
        transition_sent = turn.transition_sent
        if not context.crisis and context.on_transition is not None and not transition_sent:
            if stopped := self._interrupted(context, steps):
                return replace(turn, result=stopped)
            transition = (message.get("content") or "").strip()
            context.on_transition(transition or self._transition_fallback)
            transition_sent = True
            if stopped := self._interrupted(context, steps):
                return replace(turn, result=stopped)
        tool_calls = message["tool_calls"]
        messages = [*turn.messages, {
            "role": "assistant",
            "content": message.get("content") or "",
            "tool_calls": tool_calls,
        }]
        for call in tool_calls:
            if context.crisis:
                serialized = json.dumps({
                    "ok": False,
                    "error": {
                        "code": "crisis_tool_calls_blocked",
                        "message": "tools are disabled in crisis mode",
                    },
                }, ensure_ascii=False)
            else:
                if stopped := self._stopped(turn, context, steps):
                    return replace(turn, result=stopped)
                tool_result = self._dispatch_tool(call)
                if stopped := self._stopped(turn, context, steps):
                    return replace(turn, result=stopped)
                serialized = _encode_tool_result(tool_result, max_chars=self._tool_result_max_chars)
            messages.append({
                "role": "tool",
                "tool_call_id": call.get("id", ""),
                "content": serialized,
            })
        return replace(
            turn,
            messages=messages,
            tool_request=None,
            transition_sent=transition_sent,
            result=_failed(turn.step) if turn.step >= self._max_steps else None,
        )

    def _dispatch_tool(self, call: dict) -> dict:
        function = call.get("function") or {}
        raw_arguments = function.get("arguments", "{}")
        try:
            arguments = (
                json.loads(raw_arguments) if isinstance(raw_arguments, str) else raw_arguments
            )
            if not isinstance(arguments, dict):
                raise TypeError("tool arguments must be a JSON object")
        except (TypeError, ValueError) as exc:
            return {
                "ok": False,
                "error": {"code": "invalid_tool_arguments", "message": str(exc)},
            }
        if self._registry is None:
            return {"ok": False, "error": {"message": "no registry"}}
        return self._registry.dispatch({"name": function.get("name", ""), "arguments": arguments})

    def _fit_tool_history(self, messages: list[dict], tools: list[dict] | None) -> None:
        if _REQUEST_BUDGET.fits(messages, tools):
            return
        starts = _tool_group_starts(messages)
        if starts:
            for newer_start in starts[1:]:
                candidate = [*messages[:_BASE_MESSAGE_COUNT], *messages[newer_start:]]
                if _REQUEST_BUDGET.fits(candidate, tools):
                    messages[:] = candidate
                    return
            del messages[_BASE_MESSAGE_COUNT:starts[-1]]
            for index in range(_BASE_MESSAGE_COUNT + 1, len(messages)):
                message = messages[index]
                if message["role"] == "tool" and len(message["content"]) > 128:
                    result = json.loads(message["content"])
                    messages[index] = {
                        **message, "content": _encode_tool_result(result, max_chars=128)
                    }
            if _REQUEST_BUDGET.fits(messages, tools):
                return
        raise CloudError("cloud request exceeds prompt budget after trimming tool history")

    def _maybe_compact(
        self, messages: list[dict], *, tools: list[dict] | None, budget_s: float
    ) -> bool:
        if self._compact_threshold_tokens <= 0:
            return False
        if budget_s <= SUMMARIZE_TIMEOUT_S:
            return False
        threshold_chars = self._compact_threshold_tokens * 3 // 2
        if _REQUEST_BUDGET.prompt_chars(messages, tools) <= threshold_chars:
            return False
        tool_assistants = _tool_group_starts(messages)
        if len(tool_assistants) <= 1:
            return False
        last_completed_pair = tool_assistants[-1]
        removed = messages[_BASE_MESSAGE_COUNT:last_completed_pair]
        try:
            summary = self._summarize([
                json.dumps(message, ensure_ascii=False) for message in removed
            ])
        except Exception:  # noqa: BLE001 - an optional summary must not interrupt the tool loop
            return True
        if not summary:
            return True
        messages[:] = [
            *messages[:_BASE_MESSAGE_COUNT],
            {"role": "user", "content": f"（已完成工具过程摘要）{summary}"},
            *messages[last_completed_pair:],
        ]
        return True


def _add_tool_fragment(tools: dict[int, dict], fragment: dict) -> None:
    index = fragment.get("index")
    if type(index) is not int or index < 0:
        raise CloudError("streaming tool call has an invalid index")
    tool = tools.setdefault(index, {
        "id": "", "type": "function", "function": {"name": "", "arguments": ""},
    })
    tool["id"] += fragment.get("id") or ""
    function = fragment.get("function") or {}
    tool["function"]["name"] += function.get("name") or ""
    tool["function"]["arguments"] += function.get("arguments") or ""


def _tool_group_starts(messages: list[dict]) -> list[int]:
    return [
        index for index, message in enumerate(messages)
        if message.get("role") == "assistant" and message.get("tool_calls")
    ]


def _non_json_tool_value(value: object) -> dict:
    # Do not serialize native buffers into model prompts.
    return {"omitted_type": type(value).__name__}


def _encode_tool_result(result: object, *, max_chars: int) -> str:
    serialized = json.dumps(result, ensure_ascii=False, default=_non_json_tool_value)
    if len(serialized) <= max_chars:
        return serialized
    envelope = {"truncated": True, "message": "工具结果已截断", "preview": ""}
    if isinstance(result, dict) and isinstance(result.get("ok"), bool):
        envelope["ok"] = result["ok"]
    if len(compact_json(envelope)) > max_chars:
        minimal = compact_json({"truncated": True})
        return minimal if len(minimal) <= max_chars else "{}"
    envelope["preview"] = fit_text(
        serialized, max_chars, measure=lambda value: len(compact_json({**envelope, "preview": value}))
    )
    return compact_json(envelope)
