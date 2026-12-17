import re
from collections.abc import Iterator
from dataclasses import replace
from contextlib import nullcontext

from yuki.cognition.brain.persona import DEFAULT_BASE_PROMPT, add_dialogue_style
from yuki.cognition.call_tracker import CallTracker
from yuki.cognition.context.budget import RequestBudget
from yuki.cognition.context.prompt import dialogue_text
from yuki.cognition.context.snapshot import ContextSnapshot
from yuki.memory.privacy import MemoryAccess, MemoryPurpose


_MIC_CHECK = re.compile(
    r"(?:(?:喂|哈喽|你好|hello|hi|yuki|小雪)[，,。！!？? ]*)*"
    r"(?:你?(?:能|可以)?听(?:得?到|得?见|清楚)(?:我(?:说话|的声音|说的)?|声音)?(?:了)?[吗么嘛]?|试音|麦克风测试)"
    r"[？?。！! ]*", re.IGNORECASE,
)


_INVITATIONS = (
    "想聊点什么", "想聊什么", "有什么想聊的", "有什么想说的", "有什么想分享的",
    "今天有什么想聊的", "有什么我可以帮你的", "有什么需要我帮忙的", "想和我聊聊",
    "想和你聊聊", "想聊点别的", "想说点什么",
)


def _without_stock_ending(chunks: Iterator[str]) -> Iterator[str]:
    """Hold only a possible generic invitation after an already complete sentence."""
    pending = ""
    after_sentence = False
    for chunk in chunks:
        output = []
        for char in chunk:
            if after_sentence:
                pending += char
                candidate = pending.strip()
                if any(phrase.startswith(candidate) for phrase in _INVITATIONS):
                    continue
                if any(
                    candidate.startswith(phrase)
                    and not candidate[len(phrase):].strip("吗呢呀嘛啊？?！!。～~")
                    for phrase in _INVITATIONS
                ):
                    continue
                output.append(pending)
                pending = ""
            else:
                output.append(char)
            after_sentence = char in "。！？!?～~\n"
        if output:
            yield "".join(output)
    if pending and not pending.strip().startswith(_INVITATIONS):
        yield pending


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
        include_question: bool = True,
    ) -> str:
        allowance = self._max_tokens * 3 // 2
        if max_content_chars is not None:
            allowance = min(allowance, max_content_chars)
        return dialogue_text(
            snapshot or ContextSnapshot(),
            utterance=utterance if include_question else "",
            user_label="用户：" if include_question else "",
            max_chars=allowance,
            verbatim_turns=self._verbatim_turns,
            situation_chars=1000,
            memories=(
                f"- 记忆：{str(item.get('content', ''))[:800]}"
                for item in self._memories(memory, utterance)
                if not (snapshot and snapshot.companion_active
                        and item.get("metadata", {}).get("companion_kind"))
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
        dialogue_style: str = "",
        view_builder: LocalViewBuilder | None = None,
        reply_max_tokens: int = 256,
        timeout_ms: int = 700,
        model_registry: CallTracker | None = None,
        model_name: str = "local_chat",
    ) -> None:
        self._model = model
        self._system = system_prompt or DEFAULT_BASE_PROMPT.format(persona=persona_name)
        self._dialogue_style = dialogue_style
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
        reply = (reply or "").strip()
        if self._dialogue_style:
            return "".join(_without_stock_ending(iter([reply]))).strip()
        return reply

    def generate_stream(self, utterance: str, snapshot=None, memory=None) -> Iterator[str]:
        stream = getattr(self._model, "generate_stream", None)
        if not callable(stream):
            if reply := self.generate(utterance, snapshot, memory):
                yield reply
            return
        messages = self._messages(utterance, snapshot, memory)
        if messages is not None:
            with self._model_call_tracker():
                chunks = stream(
                    messages,
                    max_new_tokens=self._reply_max_tokens,
                    timeout_ms=self._timeout_ms,
                )
                yield from _without_stock_ending(chunks) if self._dialogue_style else chunks

    def _messages(self, utterance: str, snapshot, memory) -> list[dict] | None:
        budget = RequestBudget(self._view_builder.max_tokens, self._reply_max_tokens)
        messages = [
            {"role": "system", "content": self._system},
            {"role": "user", "content": ""},
        ]
        if prompt := getattr(snapshot, "skill_prompt", ""):
            messages[0]["content"] += "\n\n" + prompt
        available = budget.remaining_chars(messages)
        if available <= len("用户："):
            return None
        available = add_dialogue_style(
            messages,
            self._dialogue_style,
            available=available,
            current_turn=f"用户：{utterance}",
        )
        if snapshot and snapshot.recent_turns:
            # Previous replies may have come from a tool-enabled cloud turn.
            available = add_dialogue_style(
                messages, "本轮没有联网工具。禁止声称已搜索、打开网页或正在后台查询。",
                available=available, current_turn=f"用户：{utterance}",
            )
        if self._dialogue_style and _MIC_CHECK.fullmatch(utterance.strip()):
            # Prior test replies are especially prone to being echoed verbatim.
            check = [
                {"role": "system", "content": messages[0]["content"]
                 + "\n本轮只需确认收到试音。引用对方的原话，保持一句话，不追问。"},
                {"role": "user", "content": utterance},
            ]
            if budget.fits(check):
                return check
        if self._dialogue_style and snapshot and snapshot.recent_turns:
            # Snapshots are newest first. Keep each speaker's role and put older
            # background before the exchange, never after the latest reply.
            recent = snapshot.recent_turns[:4]
            history = [
                {"role": "assistant" if turn["kind"] == "agent" else "user",
                 "content": turn["content"][:1200]}
                for turn in reversed(recent) if turn.get("kind") in {"agent", "user"}
            ]
            candidate = [messages[0], *history, {"role": "user", "content": utterance}]
            room = budget.remaining_chars(candidate)
            if len(history) == len(recent) and room >= 0:
                older = replace(snapshot, recent_turns=snapshot.recent_turns[len(recent):])
                if room > 64:
                    background = self._view_builder.build(
                        older, memory, utterance, max_content_chars=room - 64,
                        include_question=False,
                    ).strip()
                    if background:
                        note = {"role": "user", "content": f"【较早的背景】{background}"}
                        candidate.insert(1, note)
                return candidate
        messages[-1]["content"] = self._view_builder.build(
            snapshot, memory, utterance, max_content_chars=available
        )
        return messages

    def _model_call_tracker(self):
        if self._model_registry is None:
            return nullcontext()
        return self._model_registry.track_call(self._model_name)
