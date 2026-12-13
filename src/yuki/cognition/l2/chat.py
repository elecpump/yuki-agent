from dataclasses import dataclass
from typing import Protocol


class CloudError(Exception):
    """An external model call or response failed."""


class CloudLoopError(CloudError):
    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class DesktopAnalysisUnavailable(CloudError):
    """The desktop workflow is unavailable in the current installation."""


@dataclass(frozen=True)
class ToolCall:
    """A requested tool call with its arguments serialized as JSON text."""

    id: str
    name: str
    arguments: str = "{}"


@dataclass(frozen=True)
class ChatReply:
    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class ToolCallsStarted:
    """The current streamed turn has begun requesting tools."""


@dataclass(frozen=True)
class StreamProgress:
    """The provider sent data with no visible text, tool start, or completion."""


@dataclass(frozen=True)
class ChatCompleted:
    """The complete assistant reply after the last stream fragment."""

    reply: ChatReply


ChatStreamEvent = TextDelta | ToolCallsStarted | StreamProgress | ChatCompleted


class ChatClient(Protocol):
    """Chat adapter using the common reply and existing chat request format."""

    def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        timeout_s: float | None = None,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> ChatReply: ...
