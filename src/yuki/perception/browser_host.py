from __future__ import annotations

import json
import struct
import sys
import threading
import time

from yuki.bus import BusError, BusNode
from yuki.config import Config
from yuki.perception.system_monitor import ForegroundProbe
from yuki.perception.text import DOM_REFRESH, TEXT_INGEST_SERVICE


def _read_message(stdin=None) -> dict | None:
    stdin = stdin or sys.stdin.buffer
    raw_length = stdin.read(4)
    if not raw_length:
        return None
    if len(raw_length) != 4:
        raise EOFError("truncated native messaging length")
    message_length = struct.unpack("<I", raw_length)[0]
    if message_length <= 0:
        return {}
    raw = stdin.read(message_length)
    if len(raw) != message_length:
        raise EOFError("truncated native messaging payload")
    return json.loads(raw.decode("utf-8"))


def _write_message(payload: dict, stdout=None) -> None:
    stdout = stdout or sys.stdout.buffer
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    stdout.write(struct.pack("<I", len(raw)))
    stdout.write(raw)
    stdout.flush()


def normalize_dom_message(message: dict) -> dict:
    return {
        **{k: message[k] for k in ("tab_id", "document_id", "window_id", "viewport",
                                    "scroll_percent") if k in message},
        "source": "dom",
        "text": str(message.get("text", "")),
        "title": str(message.get("title", "")),
        "url": str(message.get("url", "")),
        "hwnd": message.get("hwnd"),
        "frame_id": message.get("frame_id"),
        "confidence": float(message.get("confidence", 0.95)),
        "ts": float(message.get("ts") or time.time()),
        "reason": "native_dom",
    }


class BrowserBinding:
    """Bind a focused document to an OS window. Browser window IDs are not HWNDs."""

    def __init__(self) -> None:
        self.target: dict = {}

    def bind(self, message: dict, focus: dict) -> dict | None:
        ids = {k: message.get(k) for k in ("tab_id", "window_id", "document_id")}
        title = str(message.get("title", "")).strip()
        window_title = str(focus.get("title", ""))
        if message.get("refresh"):
            target = self.target
            if not target or any(target[k] != v for k, v in ids.items()):
                return None
            if title != target["title"] or message.get("url") != target["url"]:
                return None
        else:
            self.target = {}
            if not (focus.get("hwnd") and focus.get("app") in {"chrome", "msedge", "firefox"}
                    and title and (window_title == title or window_title.startswith(title + " - "))
                    and all(v is not None for v in ids.values())):
                return None
            self.target = {
                **ids, "hwnd": focus["hwnd"], "title": title, "url": message.get("url"),
            }
        return {**normalize_dom_message(message), "hwnd": self.target["hwnd"]}


def run_host(bus=None, stdin=None, stdout=None) -> None:
    config = Config.from_env()
    bus = bus or BusNode(
        base_port=config.bus.base_port,
        hwm=config.bus.hwm,
        auth_token=config.bus.auth_token,
        max_msg_size=config.bus.max_msg_size,
    )
    binding = BrowserBinding()
    probe = ForegroundProbe()
    write_lock = threading.Lock()

    def refresh(_topic, payload):
        target = binding.target
        if target and target["hwnd"] == payload.get("hwnd"):
            with write_lock:
                _write_message({"kind": "yuki_refresh", **target}, stdout)

    bus.subscribe(DOM_REFRESH, refresh)
    try:
        while True:
            message = _read_message(stdin)
            if message is None:
                return
            evidence = binding.bind(message, probe.probe() or {})
            if evidence is None:
                continue
            try:
                bus.request(TEXT_INGEST_SERVICE, evidence)
            except BusError:
                continue
    finally:
        if hasattr(bus, "close"):
            bus.close()


def main() -> None:
    run_host()


if __name__ == "__main__":
    main()
