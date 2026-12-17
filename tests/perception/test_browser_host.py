import io
import json
import struct

from yuki.perception.browser_host import _read_message, _write_message, normalize_dom_message


def test_native_message_round_trip():
    stream = io.BytesIO()
    _write_message({"text": "hello"}, stdout=stream)
    stream.seek(0)

    assert _read_message(stdin=stream) == {"text": "hello"}


def test_read_native_message_accepts_chrome_length_prefix():
    payload = json.dumps({"title": "T"}).encode("utf-8")
    stream = io.BytesIO(struct.pack("<I", len(payload)) + payload)

    assert _read_message(stdin=stream) == {"title": "T"}


def test_normalize_dom_message_marks_source_and_reason():
    result = normalize_dom_message({"text": "body", "title": "Title", "url": "https://x.test"})

    assert result["source"] == "dom"
    assert result["text"] == "body"
    assert result["title"] == "Title"
    assert result["reason"] == "native_dom"


def test_browser_binding_requires_active_document_and_os_title():
    from yuki.perception.browser_host import BrowserBinding

    binding = BrowserBinding()
    message = {
        "ts": 10, "text": "page", "viewport": "visible", "title": "Guide", "url": "https://example.org",
        "tab_id": 4, "window_id": 8, "document_id": "abc", "scroll_percent": 31,
    }
    focus = {"hwnd": 75, "app": "chrome", "title": "Guide - Google Chrome"}
    assert binding.bind(message, {**focus, "app": "notepad"}) is None
    assert binding.bind(message, {**focus, "title": "Other"}) is None
    hit = binding.bind(message, focus)
    assert hit["hwnd"] == 75
    assert hit["viewport"] == "visible"
    assert hit["scroll_percent"] == 31
    assert binding.bind({**message, "refresh": True, "document_id": "wrong"}, {}) is None
    assert binding.bind({**message, "refresh": True}, {}) == hit
