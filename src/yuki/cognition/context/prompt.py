"""Choose context with one retention order and render it in conversation order."""

from collections.abc import Iterable

from yuki.cognition.context.budget import content_size, fit_text
from yuki.cognition.context.snapshot import ContextSnapshot


def dialogue_text(
    snapshot: ContextSnapshot,
    *,
    utterance: str,
    user_label: str,
    max_chars: int,
    verbatim_turns: int,
    situation_chars: int,
    memories: Iterable[str],
) -> str:
    remaining = max_chars
    used_lines = 0

    def take(line: str, *, limit: int | None = None, clip: bool = False) -> str:
        nonlocal remaining, used_lines
        separator = 2 if used_lines else 0  # serialized newline
        allowance = remaining - separator
        if limit is not None:
            allowance = min(allowance, limit)
        if not line or allowance <= 0:
            return ""
        if content_size(line) > allowance:
            if not clip:
                return ""
            line = fit_text(line, allowance)
        remaining -= content_size(line) + separator
        used_lines += 1
        return line

    question = fit_text(user_label + utterance, remaining, keep_tail=True)
    take(question)
    recalled_turns = snapshot.recalled_turns
    recalled = []
    if recalled_turns:
        # Explicit historical queries reserve a quarter of remaining space for their evidence.
        share = remaining // (4 * len(recalled_turns)) - 2
        for turn in recalled_turns:
            prefix = f"（补查原文 Turn {turn['id']}）"
            if share > content_size(prefix) + 12:
                recalled.append(take(_turn_line(turn, prefix=prefix), limit=share, clip=True))
    recent = list(snapshot.recent_turns)
    verbatim = recent[:verbatim_turns]
    # Preserve a representative excerpt of each recent turn before optional older context.
    excerpts = [
        take(
            _turn_line(turn),
            limit=max(0, remaining // (len(verbatim) - index) - 2),
            clip=True,
        )
        for index, turn in enumerate(verbatim)
    ]
    situation = snapshot.situation or {}
    bits = (situation.get("topic"), situation.get("summary"), *(situation.get("key_points") or []))
    situation_text = " ".join(str(bit) for bit in bits if bit)[:situation_chars]
    current_situation = take(f"当前情境：{situation_text}" if situation_text else "", clip=True)
    hint = take(snapshot.companion_hint)
    remembered = [take(memory) for memory in memories]
    more_recent = [take(_turn_line(turn)) for turn in recent[verbatim_turns:]]
    summaries = [take(f"（摘要）{summary}") for summary in snapshot.summaries]
    fallback = [take(_turn_line(turn, prefix="（历史原文）")) for turn in snapshot.fallback_turns]
    return "\n".join(filter(None, (
        current_situation, *summaries, *fallback, *recalled, hint, *remembered,
        *reversed(more_recent), *reversed(excerpts), question,
    )))


def _turn_line(turn: dict, *, prefix: str = "") -> str:
    return f"{prefix}[{turn.get('kind', 'turn')}] {str(turn.get('content', ''))[:1200]}"
