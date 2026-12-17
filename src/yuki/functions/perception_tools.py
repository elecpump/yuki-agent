from __future__ import annotations

from pydantic import BaseModel, Field

from yuki.functions.registry import FunctionRegistry, RateLimit
from yuki.functions.screen import ScreenQueryPort, active_observation
from yuki.perception.system_monitor import ForegroundProbe

VISION_UNDERSTAND_LIMIT = RateLimit(max_calls=3, window_seconds=60.0)


class _VisionParams(BaseModel):
    question: str | None = Field(
        default=None, description="Optional question to ground in the current screenshot."
    )


def register_perception_tools(
    registry: FunctionRegistry,
    screen: ScreenQueryPort,
    *,
    foreground_probe: ForegroundProbe | None = None,
    screen_elements_enabled: bool = False,
) -> None:
    probe = foreground_probe or ForegroundProbe()

    if "window.info" not in registry.names():

        @registry.tool(
            "window.info",
            description="Return metadata for the current foreground window.",
            params=None,
            cost="light",
        )
        def _window_info(params=None):
            observation = active_observation.get()
            result = (
                observation.target if observation and observation.target is not None
                else probe.probe()
            )
            if result is None:
                return {
                    "app": "",
                    "url": "",
                    "title": "",
                    "hwnd": None,
                    "degraded": True,
                    "reason": "no_foreground_window",
                }
            return result

    if "screen.capture" not in registry.names():

        @registry.tool(
            "screen.capture",
            description="Return the latest captured screen frame and metadata.",
            params=None,
            cost="light",
        )
        def _screen_capture(params=None):
            return screen.latest_frame()

    if "text.extract" not in registry.names():

        @registry.tool(
            "text.extract",
            description="Extract current screen text evidence from DOM, UIA, or OCR providers.",
            params=None,
            cost="light",
        )
        def _text_extract(params=None):
            return screen.current_text()

    if screen_elements_enabled and "screen.elements" not in registry.names():

        @registry.tool(
            "screen.elements",
            description=(
                "Detect likely interactive regions on the current screen with OmniParser. "
                "Returns screenshot-relative boxes and confidence scores."
            ),
            params=None,
            cost="heavy",
        )
        def _screen_elements(params=None):
            return screen.screen_elements()

    if "vision.understand" not in registry.names():

        @registry.tool(
            "vision.understand",
            description="Run deep visual understanding for the current screen.",
            params=_VisionParams,
            cost="heavy",
            rate_limit=VISION_UNDERSTAND_LIMIT,
        )
        def _vision_understand(params: _VisionParams) -> dict:
            question = (params.question or "").strip()
            if question:
                return screen.understand_screen_deep(bypass_rate_limit=True, question=question)
            return screen.understand_screen_deep(bypass_rate_limit=True)
