import json
from contextlib import nullcontext
from dataclasses import dataclass
from enum import StrEnum

from yuki.cognition.brain.classifier import VALID_EMOTION_VALUES
from yuki.cognition.call_tracker import CallTracker
from yuki.cognition.context.budget import RequestBudget, compact_json, content_size, fit_text
from yuki.logger import get_logger

logger = get_logger("yuki.cognition.brain.local.router")
ROUTER_REPLY_TOKENS = 60
ROUTER_RETRY_PROMPT = "上一次输出无效。只输出一个严格 JSON 对象，不要解释。"


class GateRoute(StrEnum):
    LOCAL = "local"
    CLOUD = "cloud"


@dataclass(frozen=True)
class RouterDecision:
    route: GateRoute
    confidence: float
    reason: str = ""
    crisis: bool = False
    emotion: str = "neutral"
    polarity: str = "neutral"

    @classmethod
    def cloud(cls, reason: str = "fallback") -> "RouterDecision":
        return cls(GateRoute.CLOUD, 0.0, reason=reason)


class LocalRouter:
    """L0 gate: classify an utterance as local or cloud after deterministic guards."""

    def __init__(
        self,
        model,
        *,
        threshold: float = 0.7,
        retry: int = 1,
        prompt_max_tokens: int = 1200,
        timeout_ms: int = 150,
        model_registry: CallTracker | None = None,
        model_name: str = "local_chat",
    ) -> None:
        self._model = model
        self._model_registry = model_registry
        self._model_name = model_name
        self._threshold = threshold
        self._retry = retry
        self._prompt_max_tokens = prompt_max_tokens
        self._timeout_ms = timeout_ms

    def warmup(self) -> None:
        if hasattr(self._model, "warmup"):
            self._model.warmup()

    def route(self, text: str, *, snapshot=None, situation: dict | None = None) -> RouterDecision:
        raw = ""
        for attempt in range(max(0, self._retry) + 1):
            messages = self._messages(
                text, snapshot=snapshot, situation=situation, retry=attempt > 0
            )
            if messages is None:
                break
            try:
                with self._model_call_tracker():
                    raw = self._model.generate(
                        messages,
                        max_new_tokens=ROUTER_REPLY_TOKENS,
                        timeout_ms=self._timeout_ms,
                    )
                    return self._parse_and_validate(raw)
            except Exception:
                logger.warning("local router failed", attempt=attempt, raw=raw, exc_info=True)
        return RouterDecision.cloud("router_failed")

    def _model_call_tracker(self):
        if self._model_registry is None:
            return nullcontext()
        return self._model_registry.track_call(self._model_name)

    def _messages(
        self,
        text: str,
        *,
        snapshot=None,
        situation: dict | None = None,
        retry: bool = False,
    ) -> list[dict] | None:
        messages = [
            {
                "role": "system",
                "content": (
                    "你是本地低延迟守门员。只输出严格 JSON，字段为 route、confidence、crisis、emotion、polarity。"
                    'route 只能取 "local" 或 "cloud"：local 表示简单对话/闲聊/情感回应，'
                    "本地模型即可自然回复；cloud 表示需要查信息、执行命令、多步推理、复杂问题，"
                    "以及任何需要长期记住的显式用户偏好或纠正。"
                    "confidence 必须是一个 0.0 到 1.0 之间的数字（如 0.9），"
                    '禁止使用 "high"/"low"/"medium" 等文字或百分数。'
                    'crisis 只能取 true 或 false：仅当用户明确表达自伤、自杀等严重危机或求助意图时为 true。'
                    'emotion 只能取 "neutral"、"joy"、"sadness"、"anxiety"、"anger"、"love"、"tired" 之一，'
                    "表示用户当前情绪。"
                    'polarity 只能取 "negative"、"positive"、"neutral" 之一，'
                    "表示用户对 agent 的反馈倾向：抱怨/嫌吵为 negative，表扬/认可为 positive，其余 neutral。"
                ),
            },
            {"role": "user", "content": ""},
        ]
        if retry:
            messages.append({"role": "user", "content": ROUTER_RETRY_PROMPT})
        budget = RequestBudget(self._prompt_max_tokens, ROUTER_REPLY_TOKENS)
        allowance = budget.remaining_chars(messages)
        recent: list[dict] = []
        payload = {
            "utterance": "",
            "recent_turns": recent,
            "situation": {},
            "routes": [item.value for item in GateRoute],
        }
        if content_size(compact_json(payload)) >= allowance:
            return None
        payload["utterance"] = fit_text(
            text,
            allowance,
            measure=lambda value: content_size(compact_json({**payload, "utterance": value})),
            keep_tail=True,
        )
        for turn in (getattr(snapshot, "recent_turns", ()) or ())[:3]:
            recent.append({
                "kind": turn.get("kind", "turn"),
                "content": str(turn.get("content", ""))[:200],
            })
            if content_size(compact_json(payload)) > allowance:
                recent.pop()
                break
        payload["situation"] = situation or getattr(snapshot, "situation", None) or {}
        if content_size(compact_json(payload)) > allowance:
            payload["situation"] = {}
        messages[1]["content"] = compact_json(payload)
        return messages

    def _parse_and_validate(self, raw: str) -> RouterDecision:
        data = _parse_json_object(raw)
        route = GateRoute(str(data.get("route", "")))
        confidence = float(data.get("confidence", 0.0))
        if not 0.0 <= confidence <= 1.0:
            raise ValueError("confidence out of range")
        crisis = data.get("crisis", False)
        if not isinstance(crisis, bool):
            raise TypeError("crisis must be boolean")
        emotion = str(data.get("emotion", "neutral"))
        polarity = str(data.get("polarity", "neutral"))
        if emotion not in VALID_EMOTION_VALUES:
            raise ValueError(f"invalid emotion: {emotion}")
        if polarity not in ("negative", "positive", "neutral"):
            raise ValueError(f"invalid polarity: {polarity}")
        if crisis:
            return RouterDecision(
                GateRoute.CLOUD,
                confidence,
                crisis=True,
                emotion=emotion,
                polarity=polarity,
                reason="crisis",
            )
        if confidence < self._threshold:
            return RouterDecision.cloud("low_confidence")
        return RouterDecision(
            route,
            confidence,
            emotion=emotion,
            polarity=polarity,
            reason="router",
        )


def _parse_json_object(raw: str) -> dict:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`").strip()
        if text.lower().startswith("json"):
            text = text[4:].strip()
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end >= start:
        text = text[start : end + 1]
    data = json.loads(text)
    if not isinstance(data, dict):
        raise TypeError("router output must be object")
    return data
