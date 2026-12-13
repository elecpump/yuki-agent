import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from yuki.cognition.l2.chat import (
    ChatCompleted,
    ChatReply,
    ChatStreamEvent,
    CloudError,
    StreamProgress,
    TextDelta,
    ToolCall,
    ToolCallsStarted,
)


def _read_reply(response: object) -> ChatReply:
    choices = response.get("choices") if isinstance(response, dict) else None
    if not isinstance(choices, list) or not choices:
        raise CloudError("invalid response: no choices")
    choice = choices[0]
    message = choice.get("message") if isinstance(choice, dict) else None
    if not isinstance(message, dict):
        raise CloudError("invalid response: no assistant message")
    text = message.get("content")
    if text is not None and not isinstance(text, str):
        raise CloudError("invalid response: assistant content must be text")
    calls = message.get("tool_calls") or []
    if not isinstance(calls, list):
        raise CloudError("invalid response: tool calls must be a list")
    return ChatReply(text or "", tuple(_read_tool_call(call) for call in calls))


def _read_tool_call(call: object) -> ToolCall:
    if not isinstance(call, dict):
        raise CloudError("invalid response: malformed tool call")
    function = call.get("function") or {}
    if not isinstance(function, dict):
        raise CloudError("invalid response: malformed tool call")
    call_id = call.get("id") or ""
    name = function.get("name") or ""
    if not isinstance(call_id, str) or not isinstance(name, str):
        raise CloudError("invalid response: malformed tool call")
    arguments = function.get("arguments", "{}")
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments, ensure_ascii=False)
    return ToolCall(call_id, name, arguments)


@dataclass
class _ToolFragments:
    id: str = ""
    name: str = ""
    arguments: str = ""


def _add_tool_fragment(tools: dict[int, _ToolFragments], fragment: dict) -> None:
    index = fragment.get("index")
    if type(index) is not int or index < 0:
        raise CloudError("streaming tool call has an invalid index")
    tool = tools.setdefault(index, _ToolFragments())
    tool.id += fragment.get("id") or ""
    function = fragment.get("function") or {}
    tool.name += function.get("name") or ""
    tool.arguments += function.get("arguments") or ""


def _read_stream(chunks: Iterator[dict]) -> Iterator[ChatStreamEvent]:
    text: list[str] = []
    tools: dict[int, _ToolFragments] = {}
    for chunk in chunks:
        if not isinstance(chunk, dict) or chunk.get("error"):
            raise CloudError("cloud provider returned an invalid stream chunk")
        choice = next(
            (item for item in chunk.get("choices") or [] if item.get("index", 0) == 0),
            None,
        )
        if choice is None:
            yield StreamProgress()
            continue

        delta = choice.get("delta") or {}
        fragments = delta.get("tool_calls") or []
        started_tools = bool(fragments and not tools)
        for fragment in fragments:
            _add_tool_fragment(tools, fragment)
        if started_tools:
            yield ToolCallsStarted()

        content = delta.get("content")
        has_text = isinstance(content, str) and bool(content)
        if has_text:
            text.append(content)
            yield TextDelta(content)

        finish_reason = choice.get("finish_reason")
        if finish_reason:
            if finish_reason == "tool_calls" and not tools:
                raise CloudError("assistant stream ended without its tool calls")
            if any(not tool.id or not tool.name for tool in tools.values()):
                raise CloudError("assistant stream ended with incomplete tool calls")
            calls = tuple(
                ToolCall(tool.id, tool.name, tool.arguments) for _, tool in sorted(tools.items())
            )
            yield ChatCompleted(ChatReply("".join(text), calls))
            return
        if not started_tools and not has_text:
            yield StreamProgress()
    raise CloudError("assistant stream ended without a completion")


def _default_post(url: str, headers: dict, payload: dict, timeout: float) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:300].strip()
        except Exception:
            body = ""
        detail = f": {body}" if body else ""
        raise CloudError(f"HTTP {exc.code}{detail}") from exc
    except json.JSONDecodeError as exc:
        raise CloudError(f"invalid JSON response: {exc}") from exc


def _stream_post(url: str, headers: dict, payload: dict, timeout: float) -> Iterator[dict]:
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    deadline = time.monotonic() + timeout
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data_lines: list[str] = []
        for raw_line in response:
            if time.monotonic() >= deadline:
                raise CloudError("streaming response exceeded its timeout")
            line = raw_line.decode("utf-8").rstrip("\r\n")
            if line.startswith("data:"):
                data_lines.append(line[5:].removeprefix(" "))
            elif not line and data_lines:
                event = "\n".join(data_lines)
                data_lines.clear()
                if event.strip() == "[DONE]":
                    return
                yield json.loads(event)


class CloudClient:
    """OpenAI 兼容 chat/completions 客户端。post 可注入以便测试。"""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str | None = None,
        timeout_s: float = 10.0,
        post: Callable[[str, dict, dict, float], dict] | None = None,
        *,
        stream_post: Callable[[str, dict, dict, float], Iterator[dict]] | None = None,
        disable_thinking: bool = False,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._model = model
        self._api_key = api_key
        self._timeout = timeout_s
        self._disable_thinking = disable_thinking
        self._post = post or _default_post
        self._stream_post = stream_post or _stream_post

    def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        timeout_s: float | None = None,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> ChatReply:
        headers, payload = self._request(messages, tools, temperature, max_tokens)
        timeout = self._timeout if timeout_s is None else timeout_s
        try:
            raw = self._post(f"{self._base}/chat/completions", headers, payload, timeout)
        except CloudError:
            raise
        except Exception as exc:
            raise CloudError(f"network error: {exc}") from exc
        return _read_reply(raw)

    def chat_stream(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        timeout_s: float | None = None,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> Iterator[ChatStreamEvent]:
        headers, payload = self._request(messages, tools, temperature, max_tokens)
        headers["Accept"] = "text/event-stream"
        payload["stream"] = True
        timeout = self._timeout if timeout_s is None else timeout_s
        try:
            chunks = self._stream_post(f"{self._base}/chat/completions", headers, payload, timeout)
            try:
                yield from _read_stream(chunks)
            finally:
                close = getattr(chunks, "close", None)
                if callable(close):
                    close()
        except CloudError:
            raise
        except urllib.error.HTTPError as exc:
            exc.close()
            raise CloudError(f"streaming request returned HTTP {exc.code}") from exc
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise CloudError("invalid streaming response") from exc
        except Exception as exc:
            raise CloudError(f"streaming request failed: {exc}") from exc

    def _request(
        self, messages: list[dict], tools: list[dict] | None,
        temperature: float | None, max_tokens: int | None,
    ) -> tuple[dict, dict]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        payload: dict = {"model": self._model, "messages": messages}
        if self._disable_thinking:
            payload["thinking"] = {"type": "disabled"}
        if tools:
            payload["tools"] = tools
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        return headers, payload
