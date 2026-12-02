"""Estimate prompt size consistently across model request paths."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from math import ceil


def compact_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def estimate_tokens(text: str) -> int:
    """Estimate tokens from characters without assuming a provider tokenizer."""
    return ceil(len(text or "") / 1.5)


def content_size(text: str) -> int:
    """Characters occupied by message text inside serialized request JSON."""
    return len(compact_json(text)) - 2


def fit_text(
    text: str,
    limit: int,
    *,
    measure: Callable[[str], int] = content_size,
    keep_tail: bool = False,
) -> str:
    if measure(text) <= limit:
        return text
    if limit < measure("…"):
        return ""

    best = "…"
    low, high = 1, len(text) - 1
    while low <= high:
        size = (low + high) // 2
        tail = size // 3 if keep_tail else 0
        prefix = text[: size - tail]
        candidate = prefix + "…" + (text[-tail:] if tail else "")
        if measure(candidate) <= limit:
            best = candidate
            low = size + 1
        else:
            high = size - 1
    return best


@dataclass(frozen=True)
class RequestBudget:
    max_tokens: int
    output_tokens: int

    @staticmethod
    def prompt_chars(messages: list[dict], tools: list[dict] | None = None) -> int:
        payload = {"messages": messages}
        if tools:
            payload["tools"] = tools
        return len(compact_json(payload))

    def remaining_chars(self, messages: list[dict], tools: list[dict] | None = None) -> int:
        allowance = (self.max_tokens - self.output_tokens) * 3 // 2
        return allowance - self.prompt_chars(messages, tools)

    def fits(self, messages: list[dict], tools: list[dict] | None = None) -> bool:
        return self.remaining_chars(messages, tools) >= 0
