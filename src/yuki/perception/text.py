from __future__ import annotations

import base64
import io
import re
import threading
import time
from collections import deque
from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor, TimeoutError
from concurrent.futures.process import BrokenProcessPool
from functools import cache
from hashlib import sha256
from statistics import fmean
from typing import Protocol

from yuki.config import TextConfig
from yuki.logger import get_logger
from yuki.perception.capture import FrameStore
from yuki.startup import Startup

DOM_REFRESH = "event/perception/dom_refresh"
TEXT_SERVICE = "text"
TEXT_INGEST_SERVICE = "text/ingest"

logger = get_logger("yuki.perception.text")


def _int_or_none(value) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _clean_text(text: str, max_chars: int) -> str:
    collapsed = re.sub(r"[ \t\r\f\v]+", " ", text or "")
    collapsed = re.sub(r"\n{3,}", "\n\n", collapsed)
    return collapsed.strip()[:max_chars]


def _evidence(
    *,
    source: str,
    text: str = "",
    payload: dict | None = None,
    confidence: float = 0.0,
    degraded: bool = False,
    reason: str = "",
    max_chars: int = 50000,
) -> dict:
    payload = payload or {}
    result = {
        "source": source,
        "text": _clean_text(text, max_chars),
        "title": str(payload.get("title", "")),
        "url": str(payload.get("url", "")),
        "confidence": float(confidence),
        "ts": float(payload.get("ts") or time.time()),
        "degraded": bool(degraded),
        "reason": reason,
    }
    hwnd = _int_or_none(payload.get("hwnd"))
    frame_id = _int_or_none(payload.get("frame_id"))
    frame_ts = payload.get("frame_ts")
    if hwnd is not None:
        result["hwnd"] = hwnd
    if frame_id is not None:
        result["frame_id"] = frame_id
    if type(frame_ts) in (int, float) and 0 < frame_ts < float("inf"):
        result["frame_ts"] = frame_ts
    return result


class TextProvider(Protocol):
    name: str

    def extract(self, payload: dict, frame: dict | None = None) -> dict | None: ...

    def health(self) -> dict: ...


class TextStore:
    def __init__(self, *, max_items: int = 128, max_chars: int = 50000) -> None:
        self._max_items = max(1, max_items)
        self._max_chars = max_chars
        self._items: list[dict] = []
        self._next_text_id = 0
        self._lock = threading.Condition()

    def ingest(self, payload: dict) -> dict:
        evidence = _evidence(
            source=str(payload.get("source", "dom")),
            text=str(payload.get("text", "")),
            payload=payload,
            confidence=float(payload.get("confidence", 0.95)),
            degraded=bool(payload.get("degraded", False)),
            reason=str(payload.get("reason", "")),
            max_chars=self._max_chars,
        )
        for key in ("tab_id", "window_id", "document_id", "scroll_percent"):
            if key in payload:
                evidence[key] = payload[key]
        if "viewport" in payload:
            evidence["viewport"] = _clean_text(str(payload["viewport"]), self._max_chars)
        with self._lock:
            self._next_text_id += 1
            evidence["text_id"] = self._next_text_id
            self._items.append(evidence)
            self._lock.notify_all()
            if len(self._items) > self._max_items:
                self._items = self._items[-self._max_items:]
        return dict(evidence)

    def match(self, payload: dict, *, ttl_s: float) -> dict | None:
        now = time.time()
        frame_id = _int_or_none(payload.get("frame_id"))
        hwnd = _int_or_none(payload.get("hwnd"))
        url = str(payload.get("url", ""))
        title = str(payload.get("title", ""))
        with self._lock:
            items = list(reversed(self._items))
        for item in items:
            if ttl_s and abs(now - item["ts"]) > ttl_s:
                continue
            item_hwnd = _int_or_none(item.get("hwnd"))
            if hwnd is not None and item_hwnd is not None and hwnd != item_hwnd:
                continue
            if item.get("frame_id") is not None and frame_id is not None:
                if item["frame_id"] == frame_id:
                    return dict(item)
                continue
            if item.get("document_id"):
                if hwnd is None or hwnd != item_hwnd:
                    continue
                # Only the newest document in this OS window can be active.
                if title and title != item["title"] and not title.startswith(item["title"] + " - "):
                    return None
                if "://" in url and url != item["url"]:
                    return None
                return dict(item)
            if url and item.get("url") and item["url"] != url:
                continue
            if (hwnd is not None and hwnd == item_hwnd) or (url and item["url"] == url):
                return dict(item)
        return None

    def has_binding(self, hwnd: int) -> bool:
        with self._lock:
            return any(item.get("hwnd") == hwnd and item.get("document_id") for item in self._items)

    def wait_for_refresh(self, payload: dict, request, timeout: float) -> dict | None:
        with self._lock:
            since = self._next_text_id
        request(DOM_REFRESH, {"hwnd": payload["hwnd"]})
        with self._lock:
            def fresh():
                hit = self.match(payload, ttl_s=timeout)
                return hit if hit and hit["text_id"] > since else None

            return self._lock.wait_for(fresh, timeout=timeout)


class StoredDomTextProvider:
    name = "dom"

    def __init__(
        self, store: TextStore, *, ttl_s: float, request=None, refresh_timeout_ms: int = 250,
    ) -> None:
        self._store = store
        self._ttl_s = ttl_s
        self._request = request
        self.timeout_ms = refresh_timeout_ms
        self._wait_s = max(0, refresh_timeout_ms - 10) / 1000

    def extract(self, payload: dict, frame: dict | None = None) -> dict | None:
        hit = self._store.match(payload, ttl_s=self._ttl_s)
        # Revalidate the active document for explicit reads, even during the TTL.
        if (self._request and payload.get("hwnd")
                and payload.get("app") in {"chrome", "msedge", "firefox"}
                and (not hit or payload.get("reason") == "tool_call")
                and self._store.has_binding(payload["hwnd"])):
            hit = self._store.wait_for_refresh(payload, self._request, self._wait_s)
        if hit:
            viewport = hit.pop("viewport", None)
            if viewport is not None and not payload.get("whole_page"):
                hit["text"] = viewport
            if hit["text"]:
                return hit
        return None

    def health(self) -> dict:
        return {"ok": True, "source": self.name}


class UiaTextProvider:
    name = "uia"

    def __init__(self, *, max_chars: int = 50000) -> None:
        self._max_chars = max_chars
        self._available = None

    def extract(self, payload: dict, frame: dict | None = None) -> dict | None:
        hwnd = _int_or_none(payload.get("hwnd"))
        if hwnd is None:
            return None
        try:
            import uiautomation as auto

            self._available = True
            control = auto.ControlFromHandle(hwnd)
            text, lines = self._text_from_control(control, payload.get("locate_control", False))
        except Exception:
            self._available = False
            logger.debug("uia text extraction failed", exc_info=True)
            return None
        if not text:
            return None
        observation = {
            key: value for key, value in payload.items() if key not in {"frame_id", "frame_ts"}
        }
        evidence = _evidence(
            source=self.name,
            text=text,
            payload=observation,
            confidence=0.75,
            max_chars=self._max_chars,
        )
        if lines:
            evidence["lines"] = lines
        return evidence

    def _text_from_control(self, control, locate: bool) -> tuple[str, list[dict]]:
        chunks, lines = [], []
        length = 0
        queue = deque([control])
        root = getattr(control, "BoundingRectangle", None) if locate else None
        while queue and length < self._max_chars:
            current = queue.popleft()
            try:
                if getattr(current, "IsPassword", False) or getattr(current, "IsOffscreen", False):
                    continue
                name = str(getattr(current, "Name", "") or "").strip()
                for value in (name, getattr(current, "Value", "")):
                    if value:
                        chunks.append(str(value).strip())
                        length += len(chunks[-1]) + 1
                if name and root and current is not control and len(lines) < 256:
                    rect = current.BoundingRectangle
                    lines.append({
                        "text": name[:160], "role": current.ControlTypeName,
                        "bbox": [rect.left - root.left, rect.top - root.top,
                                 rect.right - root.left, rect.bottom - root.top],
                        "confidence": 1.0,
                    })
                queue.extend(current.GetChildren()[:50])
            except Exception:
                logger.debug("uia control unavailable", exc_info=True)
        return "\n".join(dict.fromkeys(chunks)), lines

    def health(self) -> dict:
        return {"ok": self._available is not False, "source": self.name}


_OcrResult = tuple[str, float] | tuple[str, float, list[dict]]


def _crop_ocr_corner(png: str | bytes, corner: str) -> tuple[bytes, int, int]:
    from PIL import Image

    raw = png if isinstance(png, bytes) else base64.b64decode(png)
    with Image.open(io.BytesIO(raw)) as image:
        width, height = (image.width + 1) // 2, (image.height + 2) // 3
        x = 0 if "左" in corner else image.width - width
        y = 0 if "上" in corner else image.height - height
        buffer = io.BytesIO()
        image.crop((x, y, x + width, y + height)).save(buffer, "PNG")
        return buffer.getvalue(), x, y


class OcrTextProvider:
    name = "ocr"
    _load_retry_s = 30.0

    def __init__(
        self,
        frame_store: FrameStore,
        *,
        timeout_ms: int = 250,
        request_timeout_ms: int | None = None,
        max_chars: int = 50000,
    ) -> None:
        self._frame_store = frame_store
        self.timeout_ms = timeout_ms
        self._timeout_s = timeout_ms / 1000.0
        self._request_timeout_s = (request_timeout_ms or timeout_ms) / 1000.0
        self._max_chars = max_chars
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="yuki-ocr")
        self._lock = threading.Lock()
        self._job: Future[_OcrResult | None] | None = None
        self._job_frame: tuple[object, object, object, bytes, str] | None = None
        self._retry_load_at = 0.0
        self._ocr = None
        self._available = None

    def extract(self, payload: dict, frame: dict | None = None) -> dict | None:
        frame = frame or self._frame_store.latest()
        if not frame or not frame.get("png"):
            return None
        if any(
            payload.get(field) is not None and payload[field] != frame.get(key)
            for field, key in (("frame_id", "frame_id"), ("frame_ts", "ts"), ("hwnd", "hwnd"))
        ):
            return _evidence(
                source=self.name, payload=payload, degraded=True, reason="frame_window_mismatch",
            )
        frame_ts = frame.get("ts")
        capture = {
            **payload,
            "hwnd": frame.get("hwnd"),
            "frame_id": frame.get("frame_id"),
            "frame_ts": frame_ts,
            "ts": frame_ts,
        }
        if _int_or_none(payload.get("hwnd")) != _int_or_none(capture["hwnd"]):
            capture.pop("title", None)
            capture.pop("url", None)
        corner = payload.get("ocr_corner")
        if corner not in ("左上角", "右上角", "左下角", "右下角"):
            corner = ""
        timeout = self._request_timeout_s if payload.get("reason") == "tool_call" else self._timeout_s
        deadline = payload.get("deadline_monotonic_s")
        if isinstance(deadline, (float, int)):
            timeout = min(timeout, deadline - time.monotonic())
            if timeout <= 0:
                return _evidence(source=self.name, payload=capture, degraded=True, reason="ocr_timeout")
        future, reason = self._recognition_job(frame, corner)
        if future is not None:
            try:
                result = future.result(timeout=timeout)
            except TimeoutError:
                reason = "ocr_timeout"
            else:
                if result is not None:
                    text, confidence = result[:2]
                    if not text:
                        return None
                    evidence = _evidence(
                        source=self.name,
                        text=text,
                        payload=capture,
                        confidence=confidence,
                        max_chars=self._max_chars,
                    )
                    if len(result) == 3:
                        evidence["lines"] = result[2]
                    return evidence
                reason = "ocr_unavailable"
        return _evidence(
            source=self.name,
            payload=capture,
            degraded=True,
            reason=reason,
            max_chars=self._max_chars,
        )

    def _recognition_job(
        self, frame: dict, corner: str,
    ) -> tuple[Future[_OcrResult | None] | None, str]:
        png = frame["png"]
        digest = sha256(png.encode() if isinstance(png, str) else png).digest()
        # Reuse only recognition, never metadata, across identical captures of one window.
        hwnd = frame.get("hwnd")
        frame_key = (
            hwnd, None if hwnd else frame.get("frame_id"), None if hwnd else frame.get("ts"),
            digest, corner,
        )
        with self._lock:
            if time.monotonic() < self._retry_load_at:
                return None, "ocr_unavailable"
            if self._job is not None:
                same_frame = bool(hwnd or frame.get("frame_id")) and frame_key == self._job_frame
                if not self._job.done():
                    return (self._job, "") if same_frame else (None, "ocr_busy")
                if same_frame and self._job.result() is not None:
                    return self._job, ""
            self._job = self._executor.submit(self._run_recognition, png, corner)
            self._job_frame = frame_key
            return self._job, ""

    def _run_recognition(self, png: str | bytes, corner: str = "") -> _OcrResult | None:
        try:
            if corner:
                png, x, y = _crop_ocr_corner(png, corner)
            result = self._recognize(png)
            if corner and len(result) == 3:
                for line in result[2]:
                    left, top, right, bottom = line["bbox"]
                    line["bbox"] = [left + x, top + y, right + x, bottom + y]
        except Exception:
            self._available = False
            logger.debug("ocr text extraction failed", exc_info=True)
            return None
        self._available = True
        return result

    def _recognize(self, png: str | bytes) -> _OcrResult:
        import numpy as np
        from PIL import Image

        raw = png if isinstance(png, bytes) else base64.b64decode(png)
        with Image.open(io.BytesIO(raw)) as decoded:
            # PaddleOCR receives BGR arrays, as produced by OpenCV image loading.
            image = np.asarray(decoded.convert("RGB"))[:, :, ::-1].copy()
        if self._ocr is None:
            try:
                self._ocr = self._load_model()
            except Exception:
                with self._lock:
                    self._retry_load_at = time.monotonic() + self._load_retry_s
                raise
        predict = getattr(self._ocr, "predict", None)
        lines = []

        def add(text, score, polygon):
            if not text.strip():
                return
            line = {"text": text.strip(), "confidence": float(score)}
            points = np.asarray(polygon)
            if points.ndim == 2 and points.shape[1] == 2 and len(points):
                line["bbox"] = [*points.min(axis=0).tolist(), *points.max(axis=0).tolist()]
            lines.append(line)

        if callable(predict):
            for page in predict(image):
                polygons = page.get("rec_polys", [])
                for i, (text, score) in enumerate(zip(page["rec_texts"], page["rec_scores"])):
                    add(text, score, polygons[i] if i < len(polygons) else None)
        else:
            for page in self._ocr.ocr(image, cls=False) or ():
                for polygon, (text, score) in page or ():
                    add(text, score, polygon)
        if not lines:
            return "", 0.0
        return (
            "\n".join(line["text"] for line in lines),
            fmean(line["confidence"] for line in lines),
            [line for line in lines if "bbox" in line][:256],
        )

    @staticmethod
    def _load_model():
        from paddleocr import PaddleOCR

        if callable(getattr(PaddleOCR, "predict", None)):
            return PaddleOCR(
                device="cpu",
                # Paddle static inference on Windows can fail with the oneDNN kernels.
                enable_mkldnn=False,
                cpu_threads=2,
                text_detection_model_name="PP-OCRv5_mobile_det",
                text_recognition_model_name="PP-OCRv5_mobile_rec",
                text_det_limit_side_len=1280,
                text_det_limit_type="max",
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
                use_textline_orientation=False,
            )
        return PaddleOCR(use_gpu=False, use_angle_cls=False, lang="ch", show_log=False)

    def health(self) -> dict:
        return {"ok": self._available is not False, "source": self.name}


@cache
def _worker_ocr() -> OcrTextProvider:
    # Construct once in the child. Only PNG bytes and recognition results cross
    # the process boundary, never the frame store or the native model.
    return OcrTextProvider(FrameStore())


def _recognize_in_worker(png: str | bytes) -> _OcrResult | None:
    provider = _worker_ocr()
    if time.monotonic() < provider._retry_load_at:
        return None
    return provider._run_recognition(png)


def _warmup_worker_ocr() -> bool:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (320, 96), "white")
    ImageDraw.Draw(image).text((30, 25), "Yuki 123", fill="black", font_size=30)
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return _recognize_in_worker(buffer.getvalue()) is not None


class ProcessOcrTextProvider(OcrTextProvider):
    """Keep Paddle's GIL-holding calls out of the audio and gateway process."""

    def __init__(
        self, frame_store: FrameStore, *, timeout_ms: int, max_chars: int,
        request_timeout_ms: int | None = None,
    ) -> None:
        super().__init__(
            frame_store, timeout_ms=timeout_ms, max_chars=max_chars,
            request_timeout_ms=request_timeout_ms,
        )
        self._closed = False
        self._pool = ProcessPoolExecutor(max_workers=1)

    def warmup(self) -> Future[bool]:
        # The single child serializes this with subsequent requests. Never pin a user frame.
        return self._pool.submit(_warmup_worker_ocr)

    def _recognize(self, png: str | bytes) -> _OcrResult:
        # The existing single-flight executor bounds caller latency and prevents
        # queueing new frames while a previous inference is still running.
        try:
            result = self._pool.submit(_recognize_in_worker, png).result()
        except BrokenProcessPool:
            with self._lock:
                if not self._closed:
                    self._pool.shutdown(wait=False, cancel_futures=True)
                    self._pool = ProcessPoolExecutor(max_workers=1)
                    self._retry_load_at = time.monotonic() + self._load_retry_s
            raise
        if result is None:
            raise RuntimeError("OCR worker unavailable")
        return result

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._pool.shutdown(wait=False, cancel_futures=True)


class TextExtractorChain:
    def __init__(
        self,
        *,
        config: TextConfig,
        providers: list[TextProvider],
    ) -> None:
        self._config = config
        self._providers = providers
        self._last_provider = ""
        self._provider_timeout_s = config.provider_timeout_ms / 1000.0
        self._provider_executor = ThreadPoolExecutor(
            max_workers=max(1, len(providers)),
            thread_name_prefix="yuki-text-provider",
        )
        self._provider_timeouts: dict[str, int] = {}

    def extract(self, payload: dict, frame: dict | None = None) -> dict:
        payload = dict(payload or {})
        if frame:
            payload.setdefault("frame_id", frame.get("frame_id"))
            payload.setdefault("hwnd", frame.get("hwnd"))
            payload.setdefault("frame_ts", frame.get("ts"))
        timed_out = False
        degraded = None
        limited = None
        for provider in self._providers:
            if payload.get("defer_ocr") and isinstance(provider, OcrTextProvider):
                return {**(limited or {"text": "", "reason": "no_text"}), "ocr_deferred": True}
            result, provider_timed_out = self._extract_with_timeout(provider, payload, frame)
            timed_out = timed_out or provider_timed_out
            if result is None:
                continue
            if result.get("text"):
                if provider.name == "uia" and (
                    len(result["text"].strip()) < 24
                    or re.fullmatch(
                        r"(?:文件|编辑|查找|查看|选择|帮助|扩展|程序|窗口|工具|搜索|收藏夹|菜单|"
                        r"最小化|还原|关闭|最大化|system|minimize|restore|close|maximize|\s)+",
                        result["text"], re.IGNORECASE,
                    )
                ):
                    limited = result
                    continue
                self._last_provider = provider.name
                return result
            if result.get("degraded"):
                if result.get("reason") in {"ocr_timeout", "text_timeout"}:
                    timed_out = True
                    degraded = (provider.name, result)
                elif degraded is None:
                    degraded = (provider.name, result)
        if limited:
            self._last_provider = "uia"
            return limited
        if degraded is not None:
            provider_name, result = degraded
            if not timed_out or result.get("reason") in {"ocr_timeout", "text_timeout"}:
                self._last_provider = provider_name
                return result
        return _evidence(
            source="none",
            payload=payload,
            degraded=True,
            reason="text_timeout" if timed_out else "no_text",
            max_chars=self._config.max_chars,
        )

    def _extract_with_timeout(
        self,
        provider: TextProvider,
        payload: dict,
        frame: dict | None,
    ) -> tuple[dict | None, bool]:
        if isinstance(provider, OcrTextProvider):
            # OCR already bounds its wait and runs in a dedicated executor.
            result = provider.extract(payload, frame)
            timed_out = bool(result and result.get("reason") == "ocr_timeout")
            if timed_out:
                self._record_timeout(provider.name)
            return result, timed_out
        timeout_s = getattr(provider, "timeout_ms", None)
        timeout_s = (
            float(timeout_s) / 1000.0
            if timeout_s is not None
            else self._provider_timeout_s
        )
        future = self._provider_executor.submit(provider.extract, payload, frame)
        try:
            return future.result(timeout=timeout_s), False
        except TimeoutError:
            future.cancel()
            self._record_timeout(provider.name)
            return None, True
        except Exception:
            logger.debug("text provider failed", provider=provider.name, exc_info=True)
            return None, False

    def close(self) -> None:
        self._provider_executor.shutdown(wait=False, cancel_futures=True)
        for provider in self._providers:
            if isinstance(provider, ProcessOcrTextProvider):
                provider.close()

    def _record_timeout(self, provider: str) -> None:
        self._provider_timeouts[provider] = self._provider_timeouts.get(provider, 0) + 1
        logger.warning("text provider timed out", provider=provider)

    def health(self) -> dict:
        return {
            "ok": True,
            "providers": [provider.health() for provider in self._providers],
            "last_provider": self._last_provider,
            "provider_timeouts": dict(self._provider_timeouts),
        }


def build_text_services(
    bus,
    *,
    config: TextConfig,
    frame_store: FrameStore,
    startup: Startup | None = None,
) -> TextExtractorChain:
    store = TextStore(max_chars=config.max_chars)
    providers: list[TextProvider] = []
    if config.dom_enabled:
        providers.append(StoredDomTextProvider(
            store, ttl_s=config.ttl_s, request=bus.publish,
            refresh_timeout_ms=config.dom_refresh_timeout_ms,
        ))
    if config.uia_enabled:
        providers.append(UiaTextProvider(max_chars=config.max_chars))
    if config.ocr_enabled:
        ocr = ProcessOcrTextProvider(
            frame_store, timeout_ms=config.ocr_timeout_ms, max_chars=config.max_chars,
            request_timeout_ms=config.ocr_request_timeout_ms,
        )
        if config.ocr_warmup:
            if startup is None:
                ocr.warmup()
            else:
                startup.defer("ocr", lambda: ocr.warmup().result(timeout=90))
        providers.append(ocr)
    chain = TextExtractorChain(config=config, providers=providers)

    bus.respond(TEXT_INGEST_SERVICE, lambda payload: store.ingest(payload))
    bus.respond(TEXT_SERVICE, lambda payload: chain.extract(payload))
    return chain
