import time

from yuki.bus import BusError, BusTimeoutError
from yuki.config import TextConfig
from yuki.logger import get_logger

TEXT_SERVICE = "text"
_DEFAULT_TIMEOUT_MS = 200
_REQUEST_MARGIN_MS = 40

logger = get_logger("yuki.cognition.text_client")


class TextClient:
    """text REQ/REP client: fetches gated text evidence from perception."""

    def __init__(
        self,
        bus,
        timeout_ms: int | None = None,
        *,
        config: TextConfig | None = None,
    ) -> None:
        self._bus = bus
        self._request_timeout_ms = timeout_ms
        if timeout_ms is None and config is not None and config.enabled:
            fast_providers = int(config.dom_enabled) + int(config.uia_enabled)
            provider_budget_ms = fast_providers * config.provider_timeout_ms
            if config.dom_enabled:
                provider_budget_ms += max(0, config.dom_refresh_timeout_ms - config.provider_timeout_ms)
            if config.ocr_enabled:
                self._request_timeout_ms = max(
                    _DEFAULT_TIMEOUT_MS,
                    provider_budget_ms + config.ocr_request_timeout_ms + _REQUEST_MARGIN_MS,
                )
                provider_budget_ms += config.ocr_timeout_ms
            timeout_ms = max(_DEFAULT_TIMEOUT_MS, provider_budget_ms + _REQUEST_MARGIN_MS)
        self._timeout_ms = _DEFAULT_TIMEOUT_MS if timeout_ms is None else timeout_ms

    def get_for_observation(self, observation: dict, frame: dict | None = None) -> dict:
        payload = dict(observation or {})
        if frame:
            payload.setdefault("frame_id", frame.get("frame_id"))
            payload.setdefault("hwnd", frame.get("hwnd"))
            payload.setdefault("frame_ts", frame.get("ts"))
        timeout_ms = self._timeout_ms
        if payload.get("reason") == "tool_call" and self._request_timeout_ms is not None:
            timeout_ms = self._request_timeout_ms
        deadline = payload.get("deadline_monotonic_s")
        if isinstance(deadline, (float, int)):
            timeout_ms = min(timeout_ms, int((deadline - time.monotonic()) * 1000))
            if timeout_ms <= 0:
                return {"text": "", "degraded": True, "reason": "text_timeout"}
        try:
            return self._bus.request(TEXT_SERVICE, payload, timeout_ms=timeout_ms)
        except (BusError, BusTimeoutError, RuntimeError):
            logger.debug("text request failed, falling back", exc_info=True)
            return {}
