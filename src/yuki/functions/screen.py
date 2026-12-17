from contextvars import ContextVar
from dataclasses import dataclass
from typing import Protocol


@dataclass
class ScreenObservation:
    """One workflow attempt. Pixels and local handles never enter checkpoint state."""

    question: str
    deadline: float
    frame: dict | None = None  # {} means refresh failed. Don't retry on a different window.
    focus_generation: int | None = None
    target: dict | None = None
    lines: list[dict] | None = None
    defer_ocr: bool = False


active_observation: ContextVar[ScreenObservation | None] = ContextVar(
    "active_observation", default=None,
)


class ScreenQueryPort(Protocol):
    """Minimal screen-query surface used by perception tools."""

    def latest_frame(self) -> dict: ...

    def current_text(self) -> dict: ...

    def screen_elements(self) -> dict: ...

    def understand_screen_deep(
        self, *, bypass_rate_limit: bool | None = None, question: str | None = None
    ) -> dict: ...
