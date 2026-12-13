import json

import pytest
from pydantic import BaseModel

from yuki.cognition.context.budget import RequestBudget
from yuki.cognition.l2.chat import ChatReply, ToolCall
from yuki.cognition.l2.client import CloudClient, CloudError
from yuki.cognition.l2.loop import (
    CLOUD_REPLY_MAX_TOKENS,
    CLOUD_REQUEST_MAX_TOKENS,
    CRISIS_SYSTEM_PROMPT,
    AgentLoop,
    make_summarize,
)
from yuki.functions.registry import FunctionRegistry


@pytest.fixture(params=["native", "langgraph"])
def loop_type(request):
    if request.param == "langgraph":
        pytest.importorskip("langgraph")
        from yuki.cognition.l2.langgraph_loop import LangGraphAgentLoop

        return LangGraphAgentLoop
    return AgentLoop


class TurnClient:
    def __init__(self, responses: list[ChatReply]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[list[dict], list[dict] | None, float | None]] = []
        self.output_limits: list[int | None] = []

    def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        timeout_s: float | None = None,
        *,
        max_tokens: int | None = None,
    ) -> ChatReply:
        self.calls.append((messages, tools, timeout_s))
        self.output_limits.append(max_tokens)
        return self._responses.pop(0)


def _tool_call(arguments: str = "{}", *, call_id: str = "call-1") -> ToolCall:
    return ToolCall(id=call_id, name="echo", arguments=arguments)


def test_run_returns_single_final_reply(loop_type) -> None:
    client = TurnClient([ChatReply("你好呀")])
    loop = loop_type(client, FunctionRegistry(), system_prompt="你是测试助手")

    result = loop.run("你好")

    assert result == {
        "text": "你好呀",
        "steps": 1,
        "interrupted": False,
        "failed": False,
    }
    messages, tools, timeout_s = client.calls[0]
    # 云 API（如 DeepSeek）拒绝多个 system 消息：主提示与偏好记忆指令必须合并为一条。
    system_messages = [m for m in messages if m["role"] == "system"]
    assert len(system_messages) == 1
    assert system_messages[0]["content"].startswith("你是测试助手")
    assert "memory.write" in system_messages[0]["content"]
    assert tools == []
    assert timeout_s is not None and 0 < timeout_s <= 15.0


def test_streaming_tool_round_retracts_draft_and_assembles_tool_fragments(loop_type) -> None:
    class Query(BaseModel):
        term: str

    queries = []
    received = []
    registry = FunctionRegistry()

    @registry.tool("search.notes", description="Search notes", params=Query)
    def search(query):
        queries.append(query.term)
        return query.term

    def chunk(delta, *, finish=None):
        return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

    def stream_post(_url, _headers, payload, _timeout):
        messages = payload["messages"]
        if len(messages) == 2:
            yield chunk({"content": "Let me check."})
            assert received == ["Let me check."]
            yield chunk({"tool_calls": [
                {"index": 1, "id": "call-1", "function": {"name": "search_", "arguments": "{"}},
                {"index": 0, "id": "call-0", "function": {"name": "search_notes", "arguments": "{"}},
            ]})
            assert received == ["Let me check.", ""]
            yield chunk({
                "content": "Hidden tool-round prose",
                "tool_calls": [
                    {"index": 0, "function": {"arguments": '"term": "first"}'}},
                    {"index": 1, "function": {"name": "notes", "arguments": '"term": "second"}'}},
                ],
            })
            yield chunk({}, finish="tool_calls")
        else:
            assert [message["tool_call_id"] for message in messages[-2:]] == ["call-0", "call-1"]
            assert received == ["Let me check.", ""]
            assert queries == ["first", "second"]
            yield chunk({"content": "Found "})
            assert received[-1] == "Found "
            yield chunk({"content": "both."})
            yield chunk({}, finish="stop")

    client = CloudClient("https://api.example.com/v1", "test", stream_post=stream_post)
    loop = loop_type(client, registry, system_prompt="test")

    result = loop.run("Look for two notes", on_delta=received.append)

    assert received == ["Let me check.", "", "Found ", "both."]
    assert result["text"] == "Found both."
    assert result["steps"] == 2


def test_truncated_stream_does_not_commit_partial_text(loop_type) -> None:
    received = []

    def stream_post(_url, _headers, _payload, _timeout):
        yield {"choices": [{"index": 0, "delta": {"content": "Only partial"}}]}

    client = CloudClient("https://api.example.com/v1", "test", stream_post=stream_post)
    loop = loop_type(client, system_prompt="test")

    with pytest.raises(CloudError, match="ended without a completion"):
        loop.run("question", on_delta=received.append)
    assert received == ["Only partial"]


def test_interrupt_stops_reading_at_stream_chunk_without_content(loop_type) -> None:
    interrupted = False
    closed = False
    received = []

    def stream_post(_url, _headers, _payload, _timeout):
        nonlocal interrupted, closed
        try:
            yield {"choices": [{"index": 0, "delta": {"content": "Only partial"}}]}
            interrupted = True
            yield {"choices": []}
            pytest.fail("stream read beyond the interruption")
        finally:
            closed = True

    client = CloudClient("https://api.example.com/v1", "test", stream_post=stream_post)
    loop = loop_type(client, system_prompt="test")

    result = loop.run("question", interrupt_check=lambda: interrupted, on_delta=received.append)

    assert result == {"text": "", "steps": 0, "interrupted": True, "failed": False}
    assert received == ["Only partial"]
    assert closed


def test_run_executes_tool_and_returns_later_final_reply(loop_type) -> None:
    registry = FunctionRegistry()
    registry.tool("echo", description="回显", params=None)(lambda _: "ok")
    client = TurnClient([
        ChatReply(tool_calls=(_tool_call(),)),
        ChatReply("最终回答"),
    ])
    loop = loop_type(client, registry, system_prompt="测试")

    result = loop.run("查一下")

    assert result["text"] == "最终回答"
    assert result["steps"] == 2
    second_messages = client.calls[1][0]
    assert second_messages[-2]["role"] == "assistant"
    assert second_messages[-1]["role"] == "tool"
    assert '"ok": true' in second_messages[-1]["content"]


def test_loop_dispatches_wire_named_tool_call_to_dotted_tool(loop_type) -> None:
    registry = FunctionRegistry()
    calls: list[str] = []
    registry.tool("memory.write", description="写入记忆", params=None)(
        lambda _: calls.append("called") or {"ok": True}
    )
    tool_call = ToolCall(id="call-1", name="memory_write")
    client = TurnClient([ChatReply(tool_calls=(tool_call,)), ChatReply("写好了")])
    loop = loop_type(client, registry, system_prompt="测试")

    result = loop.run("记住我喜欢蓝色")

    assert result["text"] == "写好了"
    assert calls == ["called"]
    # 发给云 API 的工具 schema 必须使用 wire 名（点号会被 OpenAI 兼容 API 拒绝）
    schemas = {s["function"]["name"] for s in client.calls[0][1] or []}
    assert schemas == {"memory_write"}


def test_crisis_blocks_hallucinated_tool_call_without_dispatch(loop_type) -> None:
    dispatched: list[str] = []
    transitions: list[str] = []
    registry = FunctionRegistry()
    registry.tool("echo", description="回显", params=None)(
        lambda _: dispatched.append("echo") or "ok"
    )
    client = TurnClient([
        ChatReply("让我查一下", (_tool_call(),)),
        ChatReply("请立即联系身边可信任的人。"),
    ])
    loop = loop_type(client, registry, system_prompt="普通提示")

    result = loop.run(
        "我不想活了",
        crisis=True,
        on_transition=transitions.append,
    )

    assert result["text"] == "请立即联系身边可信任的人。"
    assert dispatched == []
    assert transitions == []
    assert client.calls[0][0][0]["content"] == CRISIS_SYSTEM_PROMPT
    assert client.calls[0][1] is None
    assert "crisis_tool_calls_blocked" in client.calls[1][0][-1]["content"]


def test_invalid_tool_arguments_return_error_without_dispatch(loop_type) -> None:
    dispatched: list[str] = []
    registry = FunctionRegistry()
    registry.tool("echo", description="回显", params=None)(
        lambda _: dispatched.append("echo") or "ok"
    )
    client = TurnClient([
        ChatReply(tool_calls=(_tool_call("{invalid"),)),
        ChatReply("参数有误，无法执行。"),
    ])
    loop = loop_type(client, registry, system_prompt="测试")

    result = loop.run("执行")

    assert result["text"] == "参数有误，无法执行。"
    assert dispatched == []
    assert "invalid_tool_arguments" in client.calls[1][0][-1]["content"]


def test_tool_loop_emits_only_one_transition(loop_type) -> None:
    transitions: list[str] = []
    registry = FunctionRegistry()
    registry.tool("echo", description="回显", params=None)(lambda _: "ok")
    client = TurnClient([
        ChatReply("第一次查询", (_tool_call(),)),
        ChatReply("第二次查询", (_tool_call(),)),
        ChatReply("完成"),
    ])
    loop = loop_type(client, registry, system_prompt="测试")

    result = loop.run("查询", on_transition=transitions.append)

    assert result["text"] == "完成"
    assert transitions == ["第一次查询"]


def test_interrupt_during_model_call_discards_final_reply(loop_type) -> None:
    interrupted = False

    class InterruptingClient(TurnClient):
        def chat(self, messages, tools=None, timeout_s=None, *, max_tokens=None):
            nonlocal interrupted
            response = super().chat(
                messages, tools=tools, timeout_s=timeout_s, max_tokens=max_tokens
            )
            interrupted = True
            return response

    client = InterruptingClient([ChatReply("过期回复")])
    loop = loop_type(client, FunctionRegistry(), system_prompt="测试")

    result = loop.run("你好", interrupt_check=lambda: interrupted)

    assert result == {
        "text": "",
        "steps": 0,
        "interrupted": True,
        "failed": False,
    }


def test_interrupt_at_final_return_boundary_discards_stale_reply(loop_type) -> None:
    checks = iter([False, False, True])
    client = TurnClient([ChatReply("过期回复")])
    loop = loop_type(client, FunctionRegistry(), system_prompt="测试")

    result = loop.run("你好", interrupt_check=lambda: next(checks))

    assert result == {
        "text": "",
        "steps": 0,
        "interrupted": True,
        "failed": False,
    }


def test_tool_result_is_truncated_before_next_model_call(loop_type) -> None:
    registry = FunctionRegistry()
    registry.tool("echo", description="回显", params=None)(lambda _: "长" * 5000)
    client = TurnClient([
        ChatReply(tool_calls=(_tool_call(),)),
        ChatReply("完成"),
    ])
    loop = loop_type(
        client,
        registry,
        system_prompt="测试",
        tool_result_max_chars=100,
    )

    loop.run("查询")

    tool_content = client.calls[1][0][-1]["content"]
    assert len(tool_content) <= 100
    assert json.loads(tool_content)["truncated"] is True


def test_reply_returned_after_deadline_is_discarded(loop_type) -> None:
    ticks = iter([0.0, 0.0, 0.0, 2.0])
    client = TurnClient([ChatReply("过期回复")])
    loop = loop_type(
        client,
        FunctionRegistry(),
        system_prompt="测试",
        max_duration_s=1.0,
        clock=lambda: next(ticks),
    )

    result = loop.run("你好")

    assert result == {
        "text": "",
        "steps": 0,
        "interrupted": False,
        "failed": True,
        "failure_reason": "timeout",
    }
    assert client.calls[0][2] == 1.0


def test_compaction_folds_only_older_completed_tool_pairs(loop_type) -> None:
    registry = FunctionRegistry()
    registry.tool("echo", description="回显", params=None)(lambda _: "ok")
    client = TurnClient([
        ChatReply(tool_calls=(_tool_call(),)),
        ChatReply(tool_calls=(_tool_call(),)),
        ChatReply("完成"),
    ])
    loop = loop_type(
        client,
        registry,
        system_prompt="测试",
        compact_threshold_tokens=1,
        summarize=lambda _: "已完成过程摘要",
    )

    result = loop.run("查询")

    assert result["text"] == "完成"
    final_messages = client.calls[2][0]
    assert final_messages[1] == client.calls[0][0][1]
    summary_index = next(
        index
        for index, message in enumerate(final_messages)
        if "已完成过程摘要" in message.get("content", "")
    )
    assert final_messages[summary_index]["role"] == "user"
    assert final_messages[summary_index + 1]["role"] == "assistant"
    assert final_messages[summary_index + 2]["role"] == "tool"


def test_request_eviction_keeps_question_and_complete_newest_tool_group(loop_type) -> None:
    registry = FunctionRegistry()
    registry.tool("echo", description="回显", params=None)(lambda _: "结果" * 6000)
    responses = [
        ChatReply(tool_calls=(_tool_call(call_id=str(step)),)) for step in range(7)
    ] + [ChatReply("完成")]
    client = TurnClient(responses)
    loop = loop_type(client, registry, system_prompt="合成的系统指令" * 80, max_steps=8)

    assert loop.run("QUERY_MARKER")["text"] == "完成"
    budget = RequestBudget(CLOUD_REQUEST_MAX_TOKENS, CLOUD_REPLY_MAX_TOKENS)
    assert all(budget.fits(messages, tools) for messages, tools, _ in client.calls)
    assert client.output_limits == [CLOUD_REPLY_MAX_TOKENS] * len(client.calls)
    final_messages = client.calls[-1][0]
    assert "QUERY_MARKER" in final_messages[1]["content"]
    assert len(final_messages) < 2 + 7 * 2
    assert final_messages[-2]["tool_calls"][0]["id"] == final_messages[-1]["tool_call_id"] == "6"
    for request, _, _ in client.calls:
        for left, right in zip(request[2::2], request[3::2], strict=True):
            assert left["tool_calls"][0]["id"] == right["tool_call_id"]


def test_irreducible_request_does_not_dispatch_to_cloud(loop_type) -> None:
    client = TurnClient([])
    loop = loop_type(client, FunctionRegistry(), system_prompt="固定指令" * 5000)

    with pytest.raises(CloudError, match="request budget"):
        loop.run("问题")

    assert client.calls == []


def test_compaction_is_skipped_when_deadline_cannot_cover_summary_timeout(loop_type) -> None:
    registry = FunctionRegistry()
    registry.tool("echo", description="回显", params=None)(lambda _: "ok")
    client = TurnClient([
        ChatReply(tool_calls=(_tool_call(),)),
        ChatReply(tool_calls=(_tool_call(),)),
        ChatReply("完成"),
    ])
    summaries: list[list[str]] = []
    loop = loop_type(
        client,
        registry,
        system_prompt="测试",
        max_duration_s=2.0,
        compact_threshold_tokens=1,
        summarize=lambda texts: summaries.append(texts) or "摘要",
        clock=lambda: 0.0,
    )

    result = loop.run("查询")

    assert result["text"] == "完成"
    assert summaries == []


def test_compaction_time_is_deducted_from_next_model_timeout(loop_type) -> None:
    class Clock:
        now = 0.0

        def __call__(self):
            return self.now

    clock = Clock()
    registry = FunctionRegistry()
    registry.tool("echo", description="回显", params=None)(lambda _: "ok")
    client = TurnClient([
        ChatReply(tool_calls=(_tool_call(),)),
        ChatReply(tool_calls=(_tool_call(),)),
        ChatReply("完成"),
    ])

    def summarize(_):
        clock.now += 2.0
        return "摘要"

    loop = loop_type(
        client,
        registry,
        system_prompt="测试",
        max_duration_s=10.0,
        compact_threshold_tokens=1,
        summarize=summarize,
        clock=clock,
    )

    loop.run("查询")

    assert client.calls[2][2] == 8.0


def test_interrupt_after_compaction_prevents_next_model_call(loop_type) -> None:
    interrupted = False
    registry = FunctionRegistry()
    registry.tool("echo", description="回显", params=None)(lambda _: "ok")
    client = TurnClient([
        ChatReply(tool_calls=(_tool_call(),)),
        ChatReply(tool_calls=(_tool_call(),)),
    ])

    def summarize(_):
        nonlocal interrupted
        interrupted = True
        return "摘要"

    loop = loop_type(
        client,
        registry,
        system_prompt="测试",
        max_duration_s=10.0,
        compact_threshold_tokens=1,
        summarize=summarize,
        clock=lambda: 0.0,
    )

    result = loop.run("查询", interrupt_check=lambda: interrupted)

    assert result["interrupted"] is True
    assert len(client.calls) == 2


def test_make_summarize_rejects_empty_summary() -> None:
    client = TurnClient([ChatReply("   ")])

    with pytest.raises(CloudError, match="empty summary"):
        make_summarize(client)(["需要压缩的内容"])


def test_context_timeout_is_distinguished_from_cloud_timeout(loop_type):
    ticks = iter([0.0, 2.0])
    client = TurnClient([])
    loop = loop_type(
        client, FunctionRegistry(), system_prompt="测试", max_duration_s=1.0,
        clock=lambda: next(ticks),
    )
    result = loop.run("你好")
    assert result["failure_reason"] == "context_timeout"
    assert not client.calls


def test_research_turn_has_separate_time_budget(loop_type) -> None:
    now = [0.0]
    registry = FunctionRegistry()

    @registry.tool("web.research", description="research")
    def research(_):
        now[0] += 18
        return {"verdict": "insufficient"}

    call = ToolCall(id="research-1", name="web_research")
    client = TurnClient([ChatReply(tool_calls=(call,)), ChatReply("证据不足"), ChatReply("你好")])
    loop = loop_type(client, registry, system_prompt="test", clock=lambda: now[0],
                     max_duration_s=15, research_duration_s=40)
    assert loop.run("核验")["text"] == "证据不足"
    assert client.calls[1][2] == 22
    assert loop.run("你好")["text"] == "你好"
    assert client.calls[2][2] == 15


@pytest.mark.parametrize("question,expected", [
    ("查一查南京今天的天气。", "general"), ("今天有哪些科技新闻？", "news"),
])
def test_web_mode_context_and_final_round(loop_type, question, expected, monkeypatch):
    from datetime import date
    from unittest.mock import Mock
    from yuki.cognition.context.snapshot import ContextSnapshot

    log = Mock()
    monkeypatch.setattr("yuki.cognition.l2.loop.get_toolcall_logger", lambda: log)
    registry = FunctionRegistry()
    observed = []

    class Params(BaseModel):
        topic: str
        query: str

    @registry.tool("web.search", description="search", params=Params)
    def search(params):
        observed.append(params.topic)
        return {"results": []}

    args = json.dumps({"query": "unique-private-test", "topic": "news"})
    call = ToolCall(id="search-1", name="web_search", arguments=args)
    client = TurnClient([ChatReply(tool_calls=(call,)), ChatReply("没有结果"), ChatReply("查询词")])
    loop = loop_type(client, registry, system_prompt="test", max_steps=2, web_duration_s=30)
    result = loop.run(question)
    assert observed == [expected]
    assert date.today().isoformat() in client.calls[0][0][0]["content"]
    assert client.calls[1][1] is None
    assert client.calls[1][2] > 15
    assert result["web_used"] and result["web_query"] == "unique-private-test"
    loop.run("什么关键词？", ContextSnapshot(previous_web_query=result["web_query"]))
    assert "unique-private-test" in client.calls[2][0][1]["content"]
    assert "unique-private-test" not in str(log.info.call_args_list)
    assert log.info.call_count == 1
