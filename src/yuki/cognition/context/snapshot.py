import re
from dataclasses import dataclass

from yuki.cognition.context.store import ProjectedSegmentSummary
from yuki.cognition.context.working import WorkingContext

_HISTORY_CUE = re.compile(r"之前|上次|前面|当时|提过|说过|原话|记得|\blast time\b|\bpreviously\b")
_QUOTED_TERM = re.compile(r'["“「『]([^"”」』]{2,64})["”」』]')
_SEARCH_TERM = re.compile(r"[a-z0-9][a-z0-9_.:/-]{2,}|[\u3400-\u9fff]{2,}")
_QUERY_SUFFIX = re.compile(r"(?:是什么|怎么处理|怎么说|怎么样|吗|呢|的设置|的名字)+$")
_RECALL_SEGMENTS = 2
_RECALL_SOURCE_LIMIT = 24
_RECALL_EXCERPTS = 3
_RECALL_EXCERPT_CHARS = 320


@dataclass(frozen=True)
class ContextSnapshot:
    """每次决策投影的只读快照。决策层只见此 schema。"""

    situation: dict | None = None
    recent_turns: tuple = ()
    summaries: tuple = ()
    fallback_turns: tuple = ()
    long_term_memory: tuple = ()
    summary_sources: tuple[ProjectedSegmentSummary, ...] = ()
    recalled_turns: tuple = ()
    companion_hint: str = ""
    topic_id: int | None = None
    companion_active: bool = False
    previous_web_query: str = ""
    skill_prompt: str = ""
    local_skill_only: bool = False


class ContextProjector:
    """把写入侧投影为只读快照（裁剪/排序/去重）。"""

    def __init__(
        self,
        max_turns: int = 20,
        *,
        fallback_turns: int = 8,
        max_summaries: int = 8,
        summary_max_tokens: int = 600,
    ) -> None:
        self._max_turns = max_turns
        self._fallback_turns = fallback_turns
        self._max_summaries = max_summaries
        self._summary_max_tokens = summary_max_tokens

    def build(
        self,
        working: WorkingContext,
        *,
        exclude_turn_id: int | None = None,
        query: str | None = None,
    ) -> ContextSnapshot:
        recent_items, summary_items, fallback_items = working.projection_items(
            recent_limit=self._max_turns,
            summary_limit=self._max_summaries * 2,
            fallback_limit=self._fallback_turns,
            exclude_turn_id=exclude_turn_id,
        )
        recent = self._turns(recent_items)
        fallback = self._turns(fallback_items)
        summaries = self._summaries(summary_items, recent_items)
        return ContextSnapshot(
            situation=working.situation(),
            recent_turns=recent,
            summaries=tuple(summary.text for summary in summaries),
            fallback_turns=fallback,
            summary_sources=summaries,
            recalled_turns=self._recall(
                query, working, summary_items, (*recent, *fallback), exclude_turn_id,
            ),
        )

    def _summaries(
        self,
        items: list[ProjectedSegmentSummary],
        recent: list[dict],
    ) -> tuple[ProjectedSegmentSummary, ...]:
        summaries = []
        used = 0
        for summary in items:
            if len(summaries) >= self._max_summaries:
                break
            if (
                recent
                and summary.first_turn_id is not None
                and summary.last_turn_id is not None
                and recent[-1]["id"] <= summary.first_turn_id <= summary.last_turn_id <= recent[0]["id"]
            ):
                continue
            tokens = max(1, (len(summary.text) + 1) // 2)
            if used + tokens > self._summary_max_tokens:
                continue
            summaries.append(summary)
            used += tokens
        return tuple(summaries)

    @staticmethod
    def _recall(
        query: str | None,
        working: WorkingContext,
        summaries: list[ProjectedSegmentSummary],
        visible_turns: tuple[dict, ...],
        exclude_turn_id: int | None,
    ) -> tuple[dict, ...]:
        terms = _recall_terms(query)
        if not terms:
            return ()

        def relevance(text: str) -> int:
            folded = text.casefold()
            return sum(len(term) for term in terms if term in folded)

        visible_ids = {turn["id"] for turn in visible_turns}
        if exclude_turn_id is not None:
            visible_ids.add(exclude_turn_id)
        ranked = [
            (relevance(summary.text), summary)
            for summary in summaries
        ]
        ranked.sort(key=lambda item: (item[0], item[1].segment_id), reverse=True)
        recalled = []
        for rank, summary in ranked[:_RECALL_SEGMENTS]:
            if not rank:
                break
            sources = working.summary_turns(summary.segment_id, limit=_RECALL_SOURCE_LIMIT)
            for turn in sources:
                if turn["id"] in visible_ids:
                    continue
                score = relevance(turn["content"])
                # A cited source can still support a paraphrased term in its summary.
                if score or turn["id"] in summary.evidence_turn_ids:
                    recalled.append((score, turn))
        recalled.sort(key=lambda item: (item[0], item[1]["id"]), reverse=True)
        return tuple(
            {**turn, "content": _recall_excerpt(turn["content"], terms)}
            for _, turn in recalled[:_RECALL_EXCERPTS]
        )

    @staticmethod
    def _turns(items: list[dict]) -> tuple[dict, ...]:
        seen = None
        turns = []
        for item in items:  # 新→旧
            role = item["role"]
            content = item["content"]
            identity = (role, content)
            if content and identity != seen:
                turns.append({
                    "id": item["id"],
                    "segment_id": item["segment_id"],
                    "content": content,
                    "role": role,
                    "kind": role,
                    "ts": item["ts"],
                })
            seen = identity
        return tuple(turns)


def _recall_terms(query: str | None) -> tuple[str, ...]:
    if not query:
        return ()
    query = query[:1200].casefold()
    quoted = _QUOTED_TERM.findall(query)
    if not quoted and not _HISTORY_CUE.search(query):
        return ()
    terms = quoted or [
        _QUERY_SUFFIX.sub("", term)
        for term in _SEARCH_TERM.findall(_HISTORY_CUE.sub(" ", query))
    ]
    return tuple(dict.fromkeys(term for term in terms if len(term) >= 2))[:8]


def _recall_excerpt(text: str, terms: tuple[str, ...]) -> str:
    if len(text) <= _RECALL_EXCERPT_CHARS:
        return text
    matches = [re.search(re.escape(term), text, re.IGNORECASE) for term in terms]
    match = max(
        (m for m in matches if m is not None),
        key=lambda m: (m.end() - m.start(), -m.start()),
        default=None,
    )
    start = max(0, match.start() - 40) if match is not None else 0
    end = start + _RECALL_EXCERPT_CHARS - 2
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
