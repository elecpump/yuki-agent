from dataclasses import replace

from yuki.cognition.context.budget import estimate_tokens
from yuki.cognition.context.prompt import dialogue_text
from yuki.cognition.context.snapshot import ContextSnapshot
from yuki.memory.manager import MemoryManager
from yuki.memory.privacy import MemoryAccess, MemoryPurpose

__all__ = ["CloudViewBuilder", "estimate_tokens"]

SITUATION_TOKENS = 200


class CloudViewBuilder:
    """L2 prompt projection over persistent summaries, turns, and memories."""

    def __init__(
        self,
        *,
        max_tokens: int = 1500,
        verbatim_turns: int = 4,
        memory_top_k: int = 3,
    ) -> None:
        self._max_tokens = max_tokens
        self._verbatim_turns = verbatim_turns
        self._memory_top_k = memory_top_k

    def enrich(self, snapshot: ContextSnapshot, memory: MemoryManager | None,
               utterance: str) -> ContextSnapshot:
        memories = self._retrieve_memory(memory, utterance)
        if snapshot.companion_active:
            memories = [m for m in memories if not m.get("metadata", {}).get("companion_kind")]
        return replace(snapshot, long_term_memory=tuple(memories))

    def _retrieve_memory(self, memory, utterance) -> list[dict]:
        if memory is None:
            return []
        safe = MemoryAccess(memory).query(
            utterance or "",
            purpose=MemoryPurpose.CLOUD_MODEL_CONTEXT,
            top_k=self._memory_top_k,
            min_sensitivity=0,
        )
        guaranteed = [
            memory
            for memory in safe
            if memory.get("memory_type") == "preference" or memory.get("strengthened")
        ]
        others = [m for m in safe if m not in guaranteed]
        remaining = max(0, self._memory_top_k - len(guaranteed))
        return guaranteed[: self._memory_top_k] + others[:remaining]

    def format(
        self, snapshot: ContextSnapshot, utterance: str, *, max_content_chars: int | None = None
    ) -> str:
        allowance = self._max_tokens * 3 // 2
        if max_content_chars is not None:
            allowance = min(allowance, max_content_chars)
        return dialogue_text(
            snapshot,
            utterance=utterance or "",
            user_label="用户说：",
            max_chars=allowance,
            verbatim_turns=self._verbatim_turns,
            situation_chars=SITUATION_TOKENS * 3 // 2,
            memories=(
                f"- 相关记忆：{memory['content']}" for memory in snapshot.long_term_memory
            ),
        )
