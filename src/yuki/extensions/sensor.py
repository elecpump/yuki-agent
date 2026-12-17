"""Local perception plug-in interface. Producers need only the standard library."""

import argparse
import json
import math
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

MAX_BYTES = 4096
TTL_SECONDS = 10


@dataclass(frozen=True)
class Event:
    event: str
    ts: float

    def __post_init__(self) -> None:
        if not isinstance(self.event, str) or not 1 <= len(self.event.strip()) <= 80:
            raise ValueError("expected a short event label")
        if not isinstance(self.ts, (float, int)) or not math.isfinite(self.ts):
            raise ValueError("invalid timestamp")

    def fresh(self) -> bool:
        return 0 <= time.time() - self.ts <= TTL_SECONDS


def read_event(path: Path) -> Event | None:
    try:
        if not path.is_file():
            return None
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return None
        data = json.loads(raw.decode("utf-8-sig"))
        event = Event(data["event"], data["ts"])
        return event if event.fresh() else None
    except (KeyError, TypeError, ValueError, OSError, OverflowError, RecursionError):
        return None


class EventPublisher:
    """One producer owns one path. Publish a label, never raw screen or audio data."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def publish(self, label: str) -> Event:
        event = Event(label, time.time())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=self.path.parent, delete=False, mode="w", encoding="utf8",
        ) as stream:
            tmp = Path(stream.name)
        try:
            tmp.write_text(json.dumps({"event": event.event, "ts": event.ts}), encoding="utf8")
            tmp.replace(self.path)
        finally:
            tmp.unlink(missing_ok=True)
        return event


def main() -> None:
    parser = argparse.ArgumentParser(description="Publish one local Yuki perception event")
    parser.add_argument("path", type=Path)
    parser.add_argument("label")
    args = parser.parse_args()
    EventPublisher(args.path).publish(args.label)


if __name__ == "__main__":
    main()
