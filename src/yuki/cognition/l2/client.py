import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator


class CloudError(Exception):
    """云端调用失败（网络/超时/HTTP/解析/空响应）。"""


def _default_post(url: str, headers: dict, payload: dict, timeout: float) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:300].strip()
        except Exception:
            body = ""
        detail = f": {body}" if body else ""
        raise CloudError(f"HTTP {exc.code}{detail}") from exc
    except json.JSONDecodeError as exc:
        raise CloudError(f"invalid JSON response: {exc}") from exc


def _stream_post(url: str, headers: dict, payload: dict, timeout: float) -> Iterator[dict]:
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    deadline = time.monotonic() + timeout
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data_lines: list[str] = []
        for raw_line in response:
            if time.monotonic() >= deadline:
                raise CloudError("streaming response exceeded its timeout")
            line = raw_line.decode("utf-8").rstrip("\r\n")
            if line.startswith("data:"):
                data_lines.append(line[5:].removeprefix(" "))
            elif not line and data_lines:
                event = "\n".join(data_lines)
                data_lines.clear()
                if event.strip() == "[DONE]":
                    return
                yield json.loads(event)


class CloudClient:
    """OpenAI 兼容 chat/completions 客户端。post 可注入以便测试。"""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str | None = None,
        timeout_s: float = 10.0,
        post: Callable[[str, dict, dict, float], dict] | None = None,
        *,
        stream_post: Callable[[str, dict, dict, float], Iterator[dict]] | None = None,
        disable_thinking: bool = False,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._model = model
        self._api_key = api_key
        self._timeout = timeout_s
        self._disable_thinking = disable_thinking
        self._post = post or _default_post
        self._stream_post = stream_post or _stream_post

    def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        timeout_s: float | None = None,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> dict:
        headers, payload = self._request(messages, tools, temperature, max_tokens)
        timeout = self._timeout if timeout_s is None else timeout_s
        try:
            raw = self._post(f"{self._base}/chat/completions", headers, payload, timeout)
        except CloudError:
            raise
        except Exception as exc:
            raise CloudError(f"network error: {exc}") from exc
        if not isinstance(raw, dict) or not raw.get("choices"):
            raise CloudError("invalid response: no choices")
        return raw

    def chat_stream(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        timeout_s: float | None = None,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> Iterator[dict]:
        headers, payload = self._request(messages, tools, temperature, max_tokens)
        headers["Accept"] = "text/event-stream"
        payload["stream"] = True
        timeout = self._timeout if timeout_s is None else timeout_s
        try:
            yield from self._stream_post(f"{self._base}/chat/completions", headers, payload, timeout)
        except CloudError:
            raise
        except urllib.error.HTTPError as exc:
            exc.close()
            raise CloudError(f"streaming request returned HTTP {exc.code}") from exc
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise CloudError("invalid streaming response") from exc
        except Exception as exc:
            raise CloudError(f"streaming request failed: {exc}") from exc

    def _request(
        self, messages: list[dict], tools: list[dict] | None,
        temperature: float | None, max_tokens: int | None,
    ) -> tuple[dict, dict]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        payload: dict = {"model": self._model, "messages": messages}
        if self._disable_thinking:
            payload["thinking"] = {"type": "disabled"}
        if tools:
            payload["tools"] = tools
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        return headers, payload
