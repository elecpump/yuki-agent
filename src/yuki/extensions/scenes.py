"""Per-window scene inference. The owning Skills instance serializes all access."""

import math
import re
import time
from dataclasses import dataclass
from hashlib import sha256
from urllib.parse import urlsplit

_READERS = {"acrord32", "acrobat", "sumatrapdf", "foxitpdfreader", "calibre",
            "ebook-viewer", "zotero", "kindle", "weread", "koodo reader"}
_EDITORS = {"code", "cursor", "pycharm64", "idea64", "devenv", "webstorm64"}
_BROWSERS = {"chrome", "msedge", "firefox", "brave", "vivaldi", "arc", "opera"}
_KINDS = {"article": "reading", "pdf": "reading", "book": "reading",
          "video": "video", "code": "coding", "game": "gaming", "document": "reading",
          "shopping": "shopping", "editing": "editing"}
_VIDEO = re.compile(r"youtube|哔哩哔哩|腾讯视频|爱奇艺|bilibili|优酷|抖音", re.I)
_ARTICLE = re.compile(r"第[零一二三四五六七八九十百千\d]+[章节回]|公众号|微信读书|专栏|arxiv|电子书", re.I)


@dataclass(frozen=True)
class Signal:
    name: str
    score: float
    reason: str


@dataclass
class Session:
    signal: Signal
    since: float
    updated: float
    progress: int | None = None
    resumed: bool = False
    excerpt: dict | None = None


def page_hint(url: str) -> str:
    """Only a coarse category crosses the bus, never the DOM address."""
    try:
        parsed = urlsplit(str(url or "")[:2048])
        host = (parsed.hostname or "").lower()
    except ValueError:
        return ""
    path = parsed.path.lower()
    if path.endswith((".pdf", ".epub")):
        return "reading"
    if host in {"mp.weixin.qq.com", "zhuanlan.zhihu.com", "arxiv.org", "weread.qq.com"}:
        return "reading"
    if host in {"www.zhihu.com", "zhihu.com"} and "/answer/" in path:
        return "reading"
    if host == "github.com" and ("/blob/" in path or "/pull/" in path):
        return "coding"
    if host in {"docs.google.com", "docs.qq.com"}:
        return "editing"
    if host in {"item.jd.com", "item.taobao.com", "detail.tmall.com"}:
        return "shopping"
    if host in {"www.youtube.com", "www.bilibili.com", "v.qq.com"}:
        return "video"
    return ""


def progress(value) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 100:
        return round(value)
    return None


def classify(app: str, title: str, payload: dict) -> Signal | None:
    if app in _EDITORS:
        return Signal("coding", .95, "代码编辑器")
    if app in {"winword", "excel", "powerpnt", "wps", "et"}:
        return Signal("editing", .9, "文档编辑器")
    if app in {"vlc", "potplayermini64", "mpv"}:
        return Signal("video", .95, "媒体播放器")
    if app in _READERS:
        return Signal("reading", .94, "专用阅读器")
    if app in _BROWSERS:
        page = payload.get("page_hint") or page_hint(payload.get("url"))
        if page in ("reading", "video", "coding", "editing", "shopping"):
            return Signal(page, .94, "页面类型")
        if _VIDEO.search(title):
            return Signal("video", .85, "视频站点")
        if re.search(r"淘宝|京东|天猫|购物车", title):
            return Signal("shopping", .85, "购物站点")
        if re.search(r"腾讯文档|Google Docs|飞书文档", title, re.I):
            return Signal("editing", .85, "在线文档")
    if app in _BROWSERS or app in ("", "applicationframehost"):
        if re.search(r"\.(pdf|epub|mobi)(?:\b|$)", title, re.I):
            return Signal("reading", .92, "文档标题")
    if payload.get("degraded"):
        return None
    kind = _KINDS.get(str(payload.get("content_type", "")).casefold())
    confidence = payload.get("confidence", 0)
    if kind and isinstance(confidence, (float, int)) and .7 <= confidence <= 1:
        return Signal(kind, round(confidence, 2), "视觉理解")
    if app not in _BROWSERS:
        return None
    text = str(payload.get("summary") or "")[:1000]
    if not text:
        return None
    if len(re.findall(r"(?:^|\n)\s*(?:def |import |class |function |const |from \w+ import )", text)) >= 2:
        return Signal("coding", .85, "代码结构")
    dense = len(text) >= 240 and len(re.findall(r"[。！？；]|[.!?](?:\s|$)", text)) >= 3
    if dense and any(len(line) >= 65 for line in text.splitlines()):
        scroll = payload.get("observation_reason") == "scroll_idle"
        return Signal("reading", .88 if scroll else .78, "连续正文与滚动" if scroll else "长段正文")
    if _ARTICLE.search(title) and len(text) >= 80:
        return Signal("reading", .8, "文章标题与正文")
    return None


class SceneEngine:
    """Delay activation; suspend immediately on focus loss; expire retained positions."""

    def __init__(self, clock=time.time, *, dwell_s=2.0, resume_s=120.0, idle_s=900.0):
        self.clock = clock
        self.dwell_s = dwell_s
        self.resume_s = resume_s
        self.idle_s = idle_s
        self._target = ""
        self._focused_at = 0.0
        self._stamp = 0.0
        self._current: Session | None = None
        self._paused: dict[str, tuple[float, Session]] = {}

    def _expire(self, now: float) -> None:
        self._paused = {k: v for k, v in self._paused.items() if now - v[0] < self.resume_s}
        if self._current and now - self._current.updated >= self.idle_s:
            self._current = None

    def observe(self, payload: dict, focus: bool, stamp: float) -> bool:
        now = self.clock()
        self._expire(now)
        if not math.isfinite(stamp) or stamp < self._stamp or not -1 <= now - stamp <= 30:
            return False
        app = str(payload.get("app" if focus else "source_app", "")).casefold().removesuffix(".exe")
        title = str(payload.get("title" if focus else "source_title") or "").strip()
        target = sha256(f"{app}\0{title}\0{payload.get('hwnd') or ''}".encode()).hexdigest()
        if target != self._target:
            if self._current and now - self._current.since >= self.dwell_s:
                self._paused[self._target] = (now, self._current)
                if len(self._paused) > 4:
                    self._paused.pop(next(iter(self._paused)))
            self._target = target
            self._focused_at = stamp
            saved = self._paused.pop(target, None)
            self._current = saved[1] if saved else None
            if self._current:
                self._current.resumed = True
                self._current.updated = now
        self._stamp = stamp
        signal = classify(app, title, payload)
        current = self._current
        if signal and (not current or signal.name != current.signal.name):
            # A later scroll is already debounced by StableContentObservation.
            since = max(self._focused_at, now - self.dwell_s) if not focus else now
            current = self._current = Session(signal, since, now)
        elif current:
            if signal and signal.score >= current.signal.score:
                current.signal = signal
            current.updated = now
        if current and current.signal.name == "reading":
            pos = progress(payload.get("scroll_percent"))
            if pos is not None:
                current.progress = pos
            if not focus:
                current.resumed = False
            if not focus and payload.get("summary") and not payload.get("degraded"):
                # Retain only a bounded excerpt for the gap before the next capture.
                current.excerpt = {
                    "topic": str(payload.get("topic", ""))[:80],
                    "summary": str(payload["summary"])[:500],
                    "content_type": "reading",
                    "observation_ts": stamp,
                }
            elif not focus and payload.get("layer") == "fast":
                current.excerpt = None
        return True

    def reading_context(self) -> dict | None:
        item = self._current
        if not item or not item.resumed or not item.excerpt:
            return None
        return {**item.excerpt, "scroll_percent": item.progress, "reason": "reading_resume"}

    def predates_focus(self, situation: dict | None) -> bool:
        stamp = (situation or {}).get("observation_ts")
        return (isinstance(stamp, (int, float)) and 0 < stamp < self._focused_at)

    def status(self) -> dict:
        now = self.clock()
        self._expire(now)
        item = self._current
        if item is None:
            if not self._paused:
                return {"state": "idle", "name": ""}
            item = next(reversed(self._paused.values()))[1]
            state = "paused"
        else:
            state = "active" if now - item.since >= self.dwell_s else "pending"
        return {"state": state, "name": item.signal.name, "confidence": item.signal.score,
                "reason": item.signal.reason, "progress": item.progress, "resumed": item.resumed}
