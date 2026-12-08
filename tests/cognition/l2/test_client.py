import io
import json
import urllib.error

import pytest

from yuki.cognition.l2.client import CloudClient, CloudError


def test_chat_posts_correct_request():
    captured = {}

    def fake_post(url, headers, payload, timeout):
        captured.update(url=url, headers=headers, payload=payload, timeout=timeout)
        return {"choices": [{"message": {"content": "hi"}}]}

    client = CloudClient("https://api.example.com/v1", "m1", api_key="k", timeout_s=5.0, post=fake_post)
    result = client.chat([{"role": "user", "content": "x"}], tools=[{"type": "function"}])
    assert result["choices"][0]["message"]["content"] == "hi"
    assert captured["url"] == "https://api.example.com/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer k"
    assert captured["payload"]["model"] == "m1"
    assert captured["payload"]["tools"] == [{"type": "function"}]
    assert "thinking" not in captured["payload"]
    assert captured["timeout"] == 5.0


def test_chat_can_disable_thinking():
    captured = {}

    def fake_post(url, headers, payload, timeout):
        captured.update(payload)
        return {"choices": [{"message": {"content": "hi"}}]}

    client = CloudClient(
        "https://api.deepseek.com/v1", "deepseek-flash", post=fake_post, disable_thinking=True
    )

    result = client.chat([{"role": "user", "content": "hi"}], max_tokens=100)
    assert result["choices"][0]["message"]["content"] == "hi"
    assert captured["thinking"] == {"type": "disabled"}
    assert captured["max_tokens"] == 100


def test_chat_without_api_key_omits_auth():
    captured = {}

    def fake_post(url, headers, payload, timeout):
        captured["headers"] = headers
        return {"choices": [{"message": {"content": "x"}}]}

    client = CloudClient("https://api.example.com/v1", "m1", post=fake_post)
    client.chat([{"role": "user", "content": "x"}])
    assert "Authorization" not in captured["headers"]


def test_chat_propagates_cloud_error():
    def fake_post(url, headers, payload, timeout):
        raise CloudError("HTTP 429")

    client = CloudClient("https://api.example.com/v1", "m1", post=fake_post)
    with pytest.raises(CloudError, match="429"):
        client.chat([])


def test_chat_maps_network_error_to_cloud_error():
    def fake_post(url, headers, payload, timeout):
        raise TimeoutError("timed out")

    client = CloudClient("https://api.example.com/v1", "m1", post=fake_post)
    with pytest.raises(CloudError):
        client.chat([])


def test_chat_rejects_missing_choices():
    def fake_post(url, headers, payload, timeout):
        return {}

    client = CloudClient("https://api.example.com/v1", "m1", post=fake_post)
    with pytest.raises(CloudError, match="choices"):
        client.chat([])


def test_default_post_real_urllib_path(monkeypatch):
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": "hi"}}]}).encode("utf-8")

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr("yuki.cognition.l2.client.urllib.request.urlopen", fake_urlopen)
    client = CloudClient("https://api.example.com/v1", "m1", timeout_s=5.0)
    result = client.chat([{"role": "user", "content": "x"}])
    assert result["choices"][0]["message"]["content"] == "hi"
    assert captured["url"] == "https://api.example.com/v1/chat/completions"
    assert captured["timeout"] == 5.0


def test_default_post_maps_http_error_to_cloud_error(monkeypatch):
    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)

    monkeypatch.setattr("yuki.cognition.l2.client.urllib.request.urlopen", fake_urlopen)
    client = CloudClient("https://api.example.com/v1", "m1", timeout_s=5.0)
    with pytest.raises(CloudError, match="429"):
        client.chat([{"role": "user", "content": "x"}])


def test_default_post_includes_error_body_in_cloud_error(monkeypatch):
    import io

    def fake_urlopen(req, timeout=None):
        body = b'{"error": {"message": "Model Not Exist", "type": "invalid_request_error"}}'
        raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(body))

    monkeypatch.setattr("yuki.cognition.l2.client.urllib.request.urlopen", fake_urlopen)
    client = CloudClient("https://api.example.com/v1", "m1", timeout_s=5.0)
    with pytest.raises(CloudError, match="Model Not Exist"):
        client.chat([{"role": "user", "content": "x"}])


def test_chat_accepts_per_call_timeout():
    captured = {}

    def fake_post(url, headers, payload, timeout):
        captured["timeout"] = timeout
        return {"choices": [{"message": {"content": "hi"}}]}

    client = CloudClient("https://api.example.com/v1", "m1", timeout_s=10.0, post=fake_post)
    client.chat([{"role": "user", "content": "x"}], timeout_s=2.0)
    assert captured["timeout"] == 2.0
    client.chat([{"role": "user", "content": "x"}])
    assert captured["timeout"] == 10.0


def test_chat_stream_posts_sse_request_and_reads_each_event(monkeypatch):
    first = {"choices": [{"index": 0, "delta": {"content": "你好"}}]}
    last = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
    body = io.BytesIO(
        b": heartbeat\r\n\r\n"
        + b"data: {\n"
        + f"data: {json.dumps(first, ensure_ascii=False)[1:]}\r\n\r\n".encode()
        + f"data: {json.dumps(last)}\n\ndata: [DONE]\n\n".encode()
    )
    captured = {}

    def fake_urlopen(request, timeout):
        captured.update(
            headers=dict(request.header_items()),
            payload=json.loads(request.data),
            timeout=timeout,
        )
        return body

    monkeypatch.setattr("yuki.cognition.l2.client.urllib.request.urlopen", fake_urlopen)
    client = CloudClient("https://api.example.com/v1", "m1", api_key="k")
    stream = client.chat_stream([], timeout_s=2, max_tokens=32)

    assert next(stream) == first
    assert not body.closed
    assert list(stream) == [last]
    assert body.closed
    assert captured["headers"]["Accept"] == "text/event-stream"
    assert captured["headers"]["Authorization"] == "Bearer k"
    assert captured["payload"] == {"model": "m1", "messages": [], "stream": True, "max_tokens": 32}
    assert captured["timeout"] == 2
