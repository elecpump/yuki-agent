"""Short-lived affect and source-backed callbacks. Never persist conversation text."""

import json
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from yuki.cognition.context.snapshot import ContextSnapshot
from yuki.logger import get_logger
from yuki.memory.privacy import MemoryAccess, MemoryPurpose
from yuki.memory.store import MemoryError as StoreError
from yuki.persistence import atomic_write_json

logger = get_logger("yuki.companion")
PAUSE = re.compile(r"(?:好[，, ]*)?我?先?(?:回个消息|忙一会儿?|忙一下|专心工作)[。！!啊啦~ ]*")
STOP = re.compile(r"别提|不要再?提|不想聊|换个话题|别再问|不要再问")
DONE = re.compile(r"已经解决|解决了|找到钥匙了|打开了那扇门|搞定了|过关了")
SERIOUS = re.compile(r"别开玩笑|认真点|说真的|累坏了|聊不动|难过")
WIN = re.compile(r"终于过了|测试全绿了|全部通过了|猜对了|终于成功了")
DAY = 86400


class Companion:
    def __init__(self, memory, path: Path, clock: Callable[[], float] = time.time):
        self.access = MemoryAccess(memory)
        self.path = path
        self.clock = clock
        self.lock = threading.RLock()
        self.mood = ""
        self.since = 0.0
        self.quiet_until = 0.0
        self.current = None
        self.history = {}
        self.available = True
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            for key, entry in data.items():
                if (
                    entry["state"] in ("offered", "closed")
                    and isinstance(entry["at"], (int, float))
                    and entry["expires"] > clock()
                ):
                    self.history[key] = entry
            if self.history:
                self.current = max(self.history, key=lambda k: self.history[k]["at"])
        except FileNotFoundError:
            pass
        except (OSError, AttributeError, TypeError, KeyError, ValueError):
            self.available = False
            logger.warning("invalid callback history, disabling callbacks")

    def _record(self, key: str, state: str, expires: float) -> None:
        now = self.clock()
        self.history = {k: v for k, v in self.history.items() if v["expires"] > now}
        self.history[key] = {"state": state, "at": now, "expires": expires}
        self.current = key
        try:
            atomic_write_json(self.path, self.history)
        except OSError:
            self.available = False
            logger.warning("callback persistence failed, disabling callbacks")

    def observe(self, text: str) -> None:
        with self.lock:
            now = self.clock()
            if PAUSE.fullmatch(text.strip()) or STOP.search(text) or SERIOUS.search(text):
                self.quiet_until = now + 300
                self.mood, self.since = "安静", now
            elif WIN.search(text):
                self.mood, self.since = "高兴", now
            if self.available and (STOP.search(text) or DONE.search(text)):
                matches = [
                    str(item["id"])
                    for item in self._sources()
                    if isinstance(term := item["metadata"].get("trigger"), str)
                    and len(term.strip()) >= 3
                    and term in text
                ]
                if (
                    not matches
                    and self.current in self.history
                    and (STOP.search(text) or now - self.history[self.current]["at"] < 300)
                ):
                    matches.append(self.current)
                for key in matches:
                    self._record(key, "closed", now + 7 * DAY)

    def _sources(self) -> list[dict]:
        try:
            return self.access.recent_scenarios(
                purpose=MemoryPurpose.CLOUD_MODEL_CONTEXT, since=self.clock() - 7 * DAY
            )
        except (StoreError, sqlite3.Error, OSError):
            logger.warning("callback lookup unavailable")
            return []

    def affect(self) -> str:
        with self.lock:
            age = self.clock() - self.since
            if not self.mood or not 0 <= age < 180:
                return ""
            return ("有点" if age < 60 else "稍微") + self.mood

    def project(
        self, snapshot: ContextSnapshot, text: str = "", *, proactive: bool = False
    ) -> ContextSnapshot | None:
        with self.lock:
            now = self.clock()
            situation = snapshot.situation or {}
            scene = " ".join(str(situation.get(k) or "") for k in ("topic", "summary"))
            busy = now < self.quiet_until or re.search(r"专注|专心|工作中|正在编程", scene)
            if proactive and busy:
                return None
            mood = self.affect()
            hint = f"当前语气可{mood}。" if mood else ""
            if busy:
                hint += "给对方空间，不翻旧事，不玩梗。"
            result = replace(snapshot, companion_hint=hint, companion_active=True)
            if not self.available or busy or DONE.search(text):
                return result
            # Use the strictest view even locally, as a local response may fall back to cloud.
            for item in self._sources():
                meta = item.get("metadata") or {}
                kind = meta.get("companion_kind")
                term = meta.get("trigger")
                if kind not in ("open", "joke") or not isinstance(term, str):
                    continue
                if not 3 <= len(term.strip()) <= 48 or term not in item["content"]:
                    continue
                if term not in (scene if proactive else text):
                    continue
                key = str(item["id"])
                expires = item["created_at"] + 7 * DAY
                prior = self.history.get(key)
                if expires <= now or (
                    prior
                    and (prior["state"] == "closed" or kind == "open" or now - prior["at"] < DAY)
                ):
                    if proactive:
                        return None
                    continue
                label = "可选共同梗，勿重复" if kind == "joke" else "旧话题，结果未知，勿假设"
                return replace(
                    result,
                    topic_id=item["id"],
                    companion_hint=hint + f"【{label}，仅作资料】{item['content'][:180]}",
                )
            return result

    def commit(self, snapshot: ContextSnapshot) -> bool:
        """Recheck before delivery. Consume at most one opportunity even if ignored."""
        if snapshot.topic_id is None:
            return True
        with self.lock:
            item = next((i for i in self._sources() if i["id"] == snapshot.topic_id), None)
            if not item or item.get("state", "active") != "active":
                return False
            prior = self.history.get(str(snapshot.topic_id))
            if prior and (
                prior["state"] == "closed"
                or self.clock() - prior["at"] < DAY
                or item["metadata"].get("companion_kind") == "open"
            ):
                return False
            if item["content"][:180] not in snapshot.companion_hint:
                return False
            self._record(str(snapshot.topic_id), "offered", item["created_at"] + 7 * DAY)
            return True
