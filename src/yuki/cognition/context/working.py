import threading
import time

from yuki.cognition.context.store import ProjectedSegmentSummary, ResponseState, TurnStore


class WorkingContext:
    """写入侧：追加持久化会话轮次并维护当前情境。

    决策用 ContextProjector 投影只读快照，不直接读本对象。
    """

    def __init__(self, store: TurnStore) -> None:
        self._store = store
        self._situation: dict | None = None
        self._closed = False
        self._lock = threading.RLock()

    def add_user(self, text: str, *, request_id: str | None = None) -> int | None:
        with self._lock:
            return self._store.add_user(text, at=time.time(), request_id=request_id)

    def add_agent(
        self,
        text: str,
        *,
        reply_to_turn_id: int | None = None,
        at: float | None = None,
    ) -> int | None:
        with self._lock:
            return self._store.add_agent(
                text,
                at=time.time() if at is None else at,
                reply_to_turn_id=reply_to_turn_id,
            )

    def completed_reply(self, request_id: str, text: str) -> dict | None:
        with self._lock:
            return self._store.completed_reply(request_id, text)

    def mark_response(self, user_turn_id: int, state: ResponseState) -> None:
        with self._lock:
            self._store.mark_response(user_turn_id, state)

    def update_situation(self, payload: dict) -> None:
        with self._lock:
            self._situation = payload

    def situation(self) -> dict | None:
        with self._lock:
            return self._situation

    def turn_count(self) -> int:
        with self._lock:
            return len(self._store.items())

    def items(self) -> list[dict]:
        with self._lock:
            return self._store.items()

    def projection_items(
        self,
        *,
        recent_limit: int = 20,
        summary_limit: int = 16,
        fallback_limit: int = 8,
        exclude_turn_id: int | None = None,
    ) -> tuple[list[dict], list[ProjectedSegmentSummary], list[dict]]:
        with self._lock:
            return self._store.projection_items(
                recent_limit=recent_limit,
                summary_limit=summary_limit,
                fallback_limit=fallback_limit,
                exclude_turn_id=exclude_turn_id,
            )

    def summary_turns(self, segment_id: int, *, limit: int) -> list[dict]:
        with self._lock:
            return self._store.summary_turns(segment_id, limit=limit)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._store.close()
            self._closed = True
