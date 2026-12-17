from yuki.extensions.skills import Skills
from yuki.functions.tool_manager import (
    ArgumentValidationError,
    Cost,
    FunctionError,
    FunctionTool,
    RateLimit,
    RateLimitedError,
    RateLimiter,
    RegistryError,
    ToolDefinition,
    ToolExecutionError,
    ToolManager,
    ToolNotFoundError,
)


class FunctionRegistry(ToolManager):
    skills: Skills | None = None


__all__ = [
    "ArgumentValidationError",
    "Cost",
    "FunctionError",
    "FunctionRegistry",
    "FunctionTool",
    "RateLimit",
    "RateLimitedError",
    "RateLimiter",
    "RegistryError",
    "ToolDefinition",
    "ToolExecutionError",
    "ToolManager",
    "ToolNotFoundError",
]
