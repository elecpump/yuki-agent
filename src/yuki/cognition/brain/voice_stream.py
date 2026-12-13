"""Turn token deltas into ordered, speakable parts of one reply."""

import uuid
from collections.abc import Callable


class VoiceStream:
    def __init__(self, publish: Callable[[dict], None], clock: Callable[[], float]) -> None:
        self._publish = publish
        self._clock = clock
        self.reply_id = uuid.uuid4().hex
        self.emotion = "neutral"
        self._buffer = ""
        self._sent = ""

    def _send(self, kind: str, text: str) -> None:
        self._publish({
            "kind": kind, "text": text, "emotion": self.emotion,
            "reply_id": self.reply_id, "ts": self._clock(),
        })

    @property
    def sent_text(self) -> bool:
        return bool(self._sent)

    def reset(self) -> None:
        if self._sent:
            self._send("cancel", "")
        self._buffer = self._sent = ""

    def emit(self, text: str) -> None:
        if not text:  # A tool call superseded the model's provisional response.
            self.reset()
            return
        self._buffer += text
        while (end := self._boundary()) is not None:
            part, self._buffer = self._buffer[:end], self._buffer[end:]
            self._sent += part
            self._send("segment", part.strip())

    def _boundary(self) -> int | None:
        # Prefer complete sentences. Split long first clauses sooner for low latency.
        limit = 14 if not self._sent else 28
        for i, char in enumerate(self._buffer, 1):
            if char in "。！？!?；;\n" or (
                char == "." and self._buffer[i:i + 1].isspace()
            ) or (i >= limit and char in "，,：:" and not self._buffer[i - 2].isdigit()):
                if self._buffer[:i].strip(" 。！？!?；;，,：:\n\t"):
                    return i
            if i >= 80 and (char.isspace() or "\u4e00" <= char <= "\u9fff"):
                return i
        return None

    def finish(self, result: dict) -> None:
        if not self._sent:
            return
        text = result["rendered"]
        if not result["spoke"] or not text.startswith(self._sent.rstrip()):
            self.reset()
            return
        result["reply_id"] = self.reply_id
        tail = text[len(self._sent):].strip()
        result["stream_tail"] = tail if any(c.isalnum() for c in tail) else ""
