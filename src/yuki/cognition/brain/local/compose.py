from collections.abc import Iterator
from contextlib import nullcontext

from yuki.cognition.brain.persona import DEFAULT_BASE_PROMPT
from yuki.cognition.call_tracker import CallTracker
from yuki.cognition.context.budget import RequestBudget
from yuki.cognition.context.prompt import dialogue_text
from yuki.cognition.context.snapshot import ContextSnapshot
from yuki.memory.privacy import MemoryAccess, MemoryPurpose


class LocalViewBuilder:
    def __init__(
        self,
        *,
        max_tokens: int = 6000,
        verbatim_turns: int = 4,
        memory_top_k: int = 3,
    ) -> None:
        self._max_tokens = max_tokens
        self._verbatim_turns = verbatim_turns
        self._memory_top_k = memory_top_k

    @property
    def max_tokens(self) -> int:
        return self._max_tokens

    def build(
        self,
        snapshot: ContextSnapshot | None,
        memory,
        utterance: str,
        *,
        max_content_chars: int | None = None,
    ) -> str:
        allowance = self._max_tokens * 3 // 2
        if max_content_chars is not None:
            allowance = min(allowance, max_content_chars)
        return dialogue_text(
            snapshot or ContextSnapshot(),
            utterance=utterance or "",
            user_label="用户：",
            max_chars=allowance,
            verbatim_turns=self._verbatim_turns,
            situation_chars=1000,
            memories=(
                f"- 记忆：{str(item.get('content', ''))[:800]}"
                for item in self._memories(memory, utterance)
            ),
        )

    def _memories(self, memory, utterance: str) -> list[dict]:
        if memory is None:
            return []
        access = MemoryAccess(memory)
        queried = access.query(
            utterance or "",
            purpose=MemoryPurpose.LOCAL_MODEL_CONTEXT,
            top_k=self._memory_top_k,
            min_sensitivity=0,
        )
        seen = {item.get("id") for item in queried}
        guaranteed = [
            item
            for item in access.list(
                purpose=MemoryPurpose.LOCAL_MODEL_CONTEXT,
                memory_type="preference",
            )
            if item.get("id") not in seen
        ][: max(0, self._memory_top_k - len(queried))]
        return queried + guaranteed


class LocalComposer:
    def __init__(
        self,
        model,
        *,
        persona_name: str = "yuki",
        system_prompt: str | None = None,
        view_builder: LocalViewBuilder | None = None,
        reply_max_tokens: int = 256,
        timeout_ms: int = 700,
        model_registry: CallTracker | None = None,
        model_name: str = "local_chat",
    ) -> None:
        self._model = model
        self._system = system_prompt or DEFAULT_BASE_PROMPT.format(persona=persona_name)
        self._view_builder = view_builder or LocalViewBuilder()
        self._reply_max_tokens = reply_max_tokens
        self._timeout_ms = timeout_ms
        self._model_registry = model_registry
        self._model_name = model_name

    def set_system_prompt(self, text: str) -> None:
        self._system = text

    def generate(self, utterance: str, snapshot=None, memory=None) -> str:
        messages = self._messages(utterance, snapshot, memory)
        if messages is None:
            return ""
        with self._model_call_tracker():
            reply = self._model.generate(
                messages,
                max_new_tokens=self._reply_max_tokens,
                timeout_ms=self._timeout_ms,
            )
        return (reply or "").strip()

    def generate_stream(self, utterance: str, snapshot=None, memory=None) -> Iterator[str]:
        stream = getattr(self._model, "generate_stream", None)
        if not callable(stream):
            if reply := self.generate(utterance, snapshot, memory):
                yield reply
            return
        messages = self._messages(utterance, snapshot, memory)
        if messages is not None:
            with self._model_call_tracker():
                yield from stream(
                    messages,
                    max_new_tokens=self._reply_max_tokens,
                    timeout_ms=self._timeout_ms,
                )

    def _messages(self, utterance: str, snapshot, memory) -> list[dict] | None:
        budget = RequestBudget(self._view_builder.max_tokens, self._reply_max_tokens)
        messages = [
            {"role": "system", "content": self._system},
            {"role": "user", "content": ""},
        ]
        available = budget.remaining_chars(messages)
        if available <= len("用户："):
            return None
        messages[1]["content"] = self._view_builder.build(
            snapshot, memory, utterance, max_content_chars=available
        )
        return messages

    def _model_call_tracker(self):
        if self._model_registry is None:
            return nullcontext()
        return self._model_registry.track_call(self._model_name)
