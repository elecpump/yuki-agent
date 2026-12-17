"""Short-lived stdio sessions. No server starts during discovery of skill files."""

import asyncio
import json
import time
from contextvars import ContextVar
from functools import lru_cache

from pydantic import BaseModel, ConfigDict, Field


class Server(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    command: str = Field(min_length=1)
    args: tuple[str, ...] = ()
    tools: tuple[str, ...]
    # A separate operator grant for automatic, read-only workflow steps.
    automatic: tuple[str, ...] = ()
    timeout_s: float = Field(default=5, gt=0, le=30)


_discovery_deadline: ContextVar[float] = ContextVar("discovery_deadline", default=float("inf"))


async def _exchange(server: Server, name: str | None, args: dict, timeout: float):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=server.command, args=list(server.args))
    async with asyncio.timeout(timeout):
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                if name is None:
                    result = {}
                    cursor = None
                    for _ in range(10):
                        page = await client.list_tools(cursor=cursor)
                        for tool in page.tools:
                            if tool.name in server.tools:
                                result[tool.name] = tool.inputSchema
                        cursor = page.nextCursor
                        if not cursor or set(server.tools) <= result.keys():
                            break
                    return result
                reply = await client.call_tool(name, arguments=args)
                if reply.isError:
                    raise ValueError("tool failed")
                value = reply.structuredContent or [
                    item.text for item in reply.content if item.type == "text"
                ]
                return json.dumps(value, ensure_ascii=False)[:2000]


@lru_cache(maxsize=32)
def schemas(server: Server) -> dict:
    timeout = min(server.timeout_s, _discovery_deadline.get() - time.monotonic())
    if timeout <= 0:
        raise TimeoutError
    return asyncio.run(_exchange(server, None, {}, timeout))


def schema_for(server: Server, name: str, deadline: float) -> dict:
    token = _discovery_deadline.set(deadline)
    try:
        schema = schemas(server)[name]
        raw = json.dumps(schema, ensure_ascii=False)
        if len(raw) > 4000 or any(key in raw for key in ('"$ref"', '"$dynamicRef"')):
            raise ValueError("use compact inline schemas")
        return schema
    finally:
        _discovery_deadline.reset(token)


def invoke(server: Server, name: str, args: dict, deadline: float) -> dict:
    try:
        from jsonschema import Draft202012Validator

        if name not in server.tools:
            raise ValueError("not authorized")
        schema = schema_for(server, name, deadline)
        Draft202012Validator(schema).validate(args)
        remaining = min(server.timeout_s, deadline - time.monotonic())
        if remaining <= 0:
            raise TimeoutError
        value = asyncio.run(_exchange(server, name, args, remaining))
        return {"ok": True, "result": value}
    except Exception:
        return {"ok": False, "error": {"code": "external_tool_failed"}}
