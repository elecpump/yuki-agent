from __future__ import annotations

import base64
import io
import re
import threading
import time
from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor, TimeoutError
from concurrent.futures.process import BrokenProcessPool
from functools import cache
from statistics import fmean
from typing import Protocol

from yuki.config import TextConfig
from yuki.logger import get_logger
from yuki.perception.capture import FrameStore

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
        self._lock = threading.Lock()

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
        with self._lock:
            self._next_text_id += 1
            evidence["text_id"] = self._next_text_id
            self._items.append(evidence)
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
        if frame_id is not None:
            for item in items:
                if ttl_s and now - float(item.get("ts", 0.0)) > ttl_s:
                    continue
                if _int_or_none(item.get("frame_id")) == frame_id:
                    return dict(item)
        for item in items:
            if ttl_s and now - float(item.get("ts", 0.0)) > ttl_s:
                continue
            if hwnd is not None and _int_or_none(item.get("hwnd")) == hwnd:
                if not url or not item.get("url") or item.get("url") == url:
                    return dict(item)
            if url and item.get("url") == url:
                return dict(item)
            if title and item.get("title") == title:
                return dict(item)
        return None


class StoredDomTextProvider:
    name = "dom"

    def __init__(self, store: TextStore, *, ttl_s: float) -> None:
        self._store = store
        self._ttl_s = ttl_s

    def extract(self, payload: dict, frame: dict | None = None) -> dict | None:
        hit = self._store.match(payload, ttl_s=self._ttl_s)
        if hit and hit.get("text"):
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
            text = self._text_from_control(control)
        except Exception:
            self._available = False
            logger.debug("uia text extraction failed", exc_info=True)
            return None
        if not text:
            return None
        observation = {
            key: value for key, value in payload.items() if key not in {"frame_id", "frame_ts"}
        }
        return _evidence(
            source=self.name,
            text=text,
            payload=observation,
            confidence=0.75,
            max_chars=self._max_chars,
        )

    def _text_from_control(self, control) -> str:
        chunks = []
        queue = [control]
        while queue and len("\n".join(chunks)) < self._max_chars:
            current = queue.pop(0)
            for attr in ("Name", "Value"):
                value = getattr(current, attr, "")
                if value:
                    chunks.append(str(value))
            try:
                children = current.GetChildren()
            except Exception:
                children = []
            queue.extend(children[:50])
        return "\n".join(dict.fromkeys(c.strip() for c in chunks if c and c.strip()))

    def health(self) -> dict:
        return {"ok": self._available is not False, "source": self.name}


class OcrTextProvider:
    name = "ocr"
    _load_retry_s = 30.0

    def __init__(
        self,
        frame_store: FrameStore,
        *,
        timeout_ms: int = 250,
        max_chars: int = 50000,
    ) -> None:
        self._frame_store = frame_store
        self.timeout_ms = timeout_ms
        self._timeout_s = timeout_ms / 1000.0
        self._max_chars = max_chars
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="yuki-ocr")
        self._lock = threading.Lock()
        self._job: Future[tuple[str, float] | None] | None = None
        self._job_frame: tuple[object, object, object] | None = None
        self._retry_load_at = 0.0
        self._ocr = None
        self._available = None

    def extract(self, payload: dict, frame: dict | None = None) -> dict | None:
        frame = frame or self._frame_store.latest()
        if not frame or not frame.get("png"):
            return None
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
        future, reason = self._recognition_job(frame)
        if future is not None:
            try:
                result = future.result(timeout=self._timeout_s)
            except TimeoutError:
                reason = "ocr_timeout"
            else:
                if result is not None:
                    text, confidence = result
                    if not text:
                        return None
                    return _evidence(
                        source=self.name,
                        text=text,
                        payload=capture,
                        confidence=confidence,
                        max_chars=self._max_chars,
                    )
                reason = "ocr_unavailable"
        return _evidence(
            source=self.name,
            payload=capture,
            degraded=True,
            reason=reason,
            max_chars=self._max_chars,
        )

    def _recognition_job(
        self, frame: dict
    ) -> tuple[Future[tuple[str, float] | None] | None, str]:
        frame_key = (frame.get("frame_id"), frame.get("ts"), frame.get("hwnd"))
        with self._lock:
            if time.monotonic() < self._retry_load_at:
                return None, "ocr_unavailable"
            if self._job is not None:
                same_frame = frame_key[0] is not None and frame_key == self._job_frame
                if not self._job.done():
                    return (self._job, "") if same_frame else (None, "ocr_busy")
                if same_frame and self._job.result() is not None:
                    return self._job, ""
            self._job = self._executor.submit(self._run_recognition, frame["png"])
            self._job_frame = frame_key
            return self._job, ""

    def _run_recognition(self, png: str | bytes) -> tuple[str, float] | None:
        try:
            result = self._recognize(png)
        except Exception:
            self._available = False
            logger.debug("ocr text extraction failed", exc_info=True)
            return None
        self._available = True
        return result

    def _recognize(self, png: str | bytes) -> tuple[str, float]:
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
        if callable(predict):
            matches = (
                match
                for page in predict(image)
                for match in zip(page["rec_texts"], page["rec_scores"])
            )
        else:
            matches = (
                item[1]
                for page in self._ocr.ocr(image, cls=False) or ()
                for item in page or ()
            )
        lines = [(text.strip(), float(score)) for text, score in matches if text.strip()]
        if not lines:
            return "", 0.0
        return "\n".join(text for text, _ in lines), fmean(score for _, score in lines)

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


def _recognize_in_worker(png: str | bytes) -> tuple[str, float] | None:
    provider = _worker_ocr()
    if time.monotonic() < provider._retry_load_at:
        return None
    return provider._run_recognition(png)


class ProcessOcrTextProvider(OcrTextProvider):
    """Keep Paddle's GIL-holding calls out of the audio and gateway process."""

    def __init__(self, frame_store: FrameStore, *, timeout_ms: int, max_chars: int) -> None:
        super().__init__(frame_store, timeout_ms=timeout_ms, max_chars=max_chars)
        self._closed = False
        self._pool = ProcessPoolExecutor(max_workers=1)

    def _recognize(self, png: str | bytes) -> tuple[str, float]:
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
        for provider in self._providers:
            result, provider_timed_out = self._extract_with_timeout(provider, payload, frame)
            timed_out = timed_out or provider_timed_out
            if result is None:
                continue
            if result.get("text"):
                self._last_provider = provider.name
                return result
            if result.get("degraded"):
                if result.get("reason") in {"ocr_timeout", "text_timeout"}:
                    timed_out = True
                    degraded = (provider.name, result)
                elif degraded is None:
                    degraded = (provider.name, result)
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
) -> TextExtractorChain:
    store = TextStore(max_chars=config.max_chars)
    providers: list[TextProvider] = []
    if config.dom_enabled:
        providers.append(StoredDomTextProvider(store, ttl_s=config.ttl_s))
    if config.uia_enabled:
        providers.append(UiaTextProvider(max_chars=config.max_chars))
    if config.ocr_enabled:
        providers.append(
            ProcessOcrTextProvider(
                frame_store,
                timeout_ms=config.ocr_timeout_ms,
                max_chars=config.max_chars,
            )
        )
    chain = TextExtractorChain(config=config, providers=providers)

    bus.respond(TEXT_INGEST_SERVICE, lambda payload: store.ingest(payload))
    bus.respond(TEXT_SERVICE, lambda payload: chain.extract(payload))
    return chain
