import json
from unittest.mock import Mock

import pytest

from yuki.cognition.l2.chat import ChatReply, CloudError
from yuki.config import WebSearchConfig
from yuki.functions import web_search
from yuki.functions.registry import FunctionRegistry, ToolExecutionError

URL = "https://www.example.org/article"
SECOND = "https://news.example.co.uk/article"
QUOTE = "The train leaves at noon."
OTHER = "The train departs at 12:00."


@pytest.fixture
def tools(monkeypatch):
    monkeypatch.setenv("YUKI_TAVILY_API_KEY", "dummy-key")
    post = Mock()
    monkeypatch.setattr(web_search, "_post", post)
    client = Mock()
    registry = FunctionRegistry()
    web_search.register_web_search(registry, WebSearchConfig(), client)
    return registry, post, client


def test_read_whole_page_in_order(tools):
    registry, post, _ = tools
    text = "正文" * 1401
    post.return_value = [{"url": URL, "raw_content": text}]
    content = ""
    offset = 0
    while offset is not None:
        result = registry.call("web.read", {"url": URL + "#part", "offset": offset})
        content += result["content"]
        offset = result["next_offset"]
    assert content == text
    post.assert_called_once_with("/extract", {"urls": [URL], "format": "text"}, "dummy-key", 5.0)


@pytest.mark.parametrize(
    "url",
    [
        "file:///abc",
        "https://localhost",
        "http://127.0.0.1",
        "https://user:secret@example.com",
        "https://[::1]/",
        "https://example.com/?token=secret",
    ],
)
def test_read_rejects_nonpublic_addresses(tools, url):
    registry, post, _ = tools
    result = registry.dispatch({"name": "web_read", "arguments": {"url": url}})
    assert result["error"]["code"] == "invalid_arguments"
    assert "secret" not in str(result)
    post.assert_not_called()


def respond(path, body, key, timeout):
    if path == "/search":
        return [{"url": URL}, {"url": "https://other.example.org/doc"}, {"url": SECOND}]
    assert body["urls"] == [URL, SECOND]
    return [{"url": URL, "raw_content": QUOTE}, {"url": SECOND, "raw_content": OTHER + " " + QUOTE}]


ARGS = {"question": "The train leaves at noon.", "alternative_query": "train schedule delays"}


@pytest.mark.parametrize(
    "first,second,quote,expected",
    [
        ("supports", "supports", OTHER, "corroborated"),
        ("contradicts", "contradicts", OTHER, "disputed"),
        ("supports", "contradicts", OTHER, "conflicting"),
        ("supports", "supports", "invented quote", "insufficient"),
        ("supports", "supports", QUOTE, "insufficient"),
    ],
)
def test_grounded_verdict(tools, first, second, quote, expected):
    registry, post, client = tools
    post.side_effect = respond
    client.chat.return_value = ChatReply(
        json.dumps(
            {
                "claim": QUOTE,
                "evidence": [
                    {"source": 0, "stance": first, "quote": QUOTE},
                    {"source": 1, "stance": second, "quote": quote},
                    {"source": 3, "stance": second, "quote": OTHER},
                ],
            }
        )
    )
    result = registry.call("web.research", ARGS)
    assert result["verdict"] == expected
    assert result["sources"] == [URL, SECOND]
    assert result["searches_completed"] == 2
    assert "invented" not in str(result)
    assert len(result["evidence"]) == (1 if expected == "insufficient" else 2)
    assert "tools" not in client.chat.call_args.kwargs
    assert "dummy-key" not in str(client.chat.call_args)


def test_partial_failure_and_invalid_review(tools):
    registry, post, client = tools

    def partial(path, body, key, timeout):
        if path == "/search" and body["query"] == ARGS["question"]:
            raise ToolExecutionError("timeout")
        return respond(path, body, key, timeout)

    post.side_effect = partial
    client.chat.return_value = ChatReply("not json")
    result = registry.call("web.research", ARGS)
    assert result["searches_completed"] == 1
    assert result["verdict"] == "insufficient"
    client.chat.side_effect = CloudError("dummy-key")
    result = registry.call("web.research", ARGS)
    assert result["verdict"] == "insufficient"
    assert "dummy-key" not in str(result)


def test_no_full_text_cannot_verify(tools):
    registry, post, client = tools
    post.side_effect = lambda path, *args: [] if path == "/extract" else respond(path, *args)
    result = registry.call("web.research", ARGS)
    assert result["verdict"] == "insufficient"
    assert result["pages_read"] == 0
    client.chat.assert_not_called()
