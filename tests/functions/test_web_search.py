import json
from unittest.mock import MagicMock

import pytest

from yuki.config import WebSearchConfig
from yuki.functions.registry import FunctionRegistry
from yuki.functions.web_search import register_web_search


@pytest.fixture
def search(monkeypatch):
    connection = MagicMock()
    monkeypatch.setattr("yuki.functions.web_search.HTTPSConnection", connection)
    monkeypatch.setenv("TEST_SEARCH_KEY", "test-secret")
    registry = FunctionRegistry()
    register_web_search(registry, WebSearchConfig(api_key_env="TEST_SEARCH_KEY", timeout_s=2))
    response = connection.return_value.getresponse.return_value.__enter__.return_value
    response.status = 200
    response.read.return_value = b'{"results":[]}'
    return registry, connection, response


def test_disabled_or_missing_key(monkeypatch):
    registry = FunctionRegistry()
    monkeypatch.delenv("YUKI_TAVILY_API_KEY", raising=False)
    register_web_search(registry, WebSearchConfig())
    monkeypatch.setenv("YUKI_TAVILY_API_KEY", "test-secret")
    register_web_search(registry, WebSearchConfig(enabled=False))
    assert registry.names() == []


def test_search_wire_request_and_sources(search):
    registry, connection, response = search
    item = {"title": "新闻", "url": "https://example.org/", "content": "文" * 500}
    response.read.return_value = json.dumps({"results": [item, item, {"url": "file:///x"}]})
    args = {"query": " 新闻 ", "topic": "news", "time_range": "week"}
    reply = registry.dispatch({"name": "web_search", "arguments": args})
    connection.assert_called_once_with("api.tavily.com", timeout=2)
    request = connection.return_value.request.call_args
    assert request.args == ("POST", "/search")
    assert request.kwargs["headers"]["Authorization"] == "Bearer test-secret"
    assert json.loads(request.kwargs["body"]) == {
        **args,
        "query": "新闻",
        "max_results": 3,
        "search_depth": "basic",
    }
    (result,) = reply["result"]["results"]
    assert result["url"] == item["url"]
    assert len(result["snippet"]) == 280
    assert "test-secret" not in str(registry.tool_schemas())


@pytest.mark.parametrize(
    "args",
    [
        {"query": " "},
        {"query": "x" * 401},
        {"query": "x", "max_results": 6},
        {"query": "x", "api_key": "override"},
    ],
)
def test_invalid_search_never_sent(search, args):
    registry, connection, _ = search
    reply = registry.dispatch({"name": "web_search", "arguments": args})
    assert reply["error"]["code"] == "invalid_arguments"
    connection.assert_not_called()


@pytest.mark.parametrize("failure", ["timeout", "http", "invalid", "missing"])
def test_failure_hides_provider_details(search, failure):
    registry, connection, response = search
    if failure == "timeout":
        connection.return_value.request.side_effect = TimeoutError("test-secret")
    elif failure == "http":
        response.status = 429
        response.read.return_value = b"test-secret"
    else:
        response.read.return_value = b"test-secret" if failure == "invalid" else b"{}"
    reply = registry.dispatch({"name": "web_search", "arguments": {"query": "test"}})
    assert reply["error"]["code"] == "handler_error"
    assert "test-secret" not in str(reply)
    assert connection.return_value.close.call_count == (2 if failure == "timeout" else 1)


def test_rate_limit_and_empty_results(search):
    registry, connection, _ = search
    call = {"name": "web_search", "arguments": {"query": "test"}}
    for _ in range(10):
        assert registry.dispatch(call) == {"ok": True, "result": {"results": []}}
    assert registry.dispatch(call)["error"]["code"] == "rate_limited"
    assert connection.call_count == 10


def test_search_filters_wrong_subject_place_and_date_before_retry(search):
    registry, connection, response = search

    def item(title):
        return {"title": title, "url": "https://example.org/" + title}

    response.read.side_effect = [
        json.dumps(
            {
                "results": [
                    item("Mobile Weather"),
                    item("南京火车票 2026年12月13日"),
                    item("南京天气 2026年12月10日"),
                    item("上海天气 2026年12月13日"),
                ]
            }
        ),
        json.dumps({"results": [item("南京天气 2026-12-13")]}),
    ]
    result = registry.call(
        "web.search",
        {
            "query": "南京 今天 天气 2026年12月13日",
            "focus": "南京",
            "time_range": "day",
        },
    )
    assert result["retried"] and result["effective_time_range"] is None
    assert [row["title"] for row in result["results"]] == ["南京天气 2026-12-13"]
    bodies = [json.loads(c.kwargs["body"]) for c in connection.return_value.request.call_args_list]
    assert bodies[0]["time_range"] == "day" and "time_range" not in bodies[1]
    assert all("focus" not in body for body in bodies)


def test_news_no_match_falls_back_once(search):
    registry, _, response = search
    response.read.side_effect = [b'{"results":[]}', b'{"results":[]}']
    result = registry.call("web.search", {"query": "Python", "topic": "news"})
    assert result["effective_topic"] == "general"
    assert response.read.call_count == 2


def test_search_recovers_transient_timeout(search):
    registry, connection, _ = search
    connection.return_value.request.side_effect = [TimeoutError(), None]
    result = registry.call("web.search", {"query": "Python"})
    assert result["retried"] is True
    assert connection.return_value.request.call_count == 2
