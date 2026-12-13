"""User-facing cloud failures. Never interpolate exception messages or response bodies."""

import re
import ssl
from urllib.error import HTTPError, URLError

from yuki.cognition.l2.chat import CloudError, CloudLoopError

L2_UNAVAILABLE_NOTICE = "云端未能生成回复，请稍后重试。"

LOOP_HINTS = {
    "context_timeout": "本地准备对话上下文超时，尚未向云端发送请求，请重试。",
    "timeout": "本轮对话处理超时，请缩短问题或稍后重试。",
    "max_steps": "本轮已达到工具调用次数上限，请把任务拆成几步。",
}

_HTTP_HINTS = {
    400: "请求参数无效，请检查模型名称、上下文长度和接口参数。",
    401: "身份验证失败，请检查云端 API 密钥是否有效。",
    402: "账户余额或额度不足，请检查云端账户。",
    403: "访问被拒绝，请检查密钥权限和模型访问权限。",
    404: "接口或模型不存在，请检查云端地址和模型名称。",
    408: "请求超时，请稍后重试。",
    413: "请求内容过长，请缩短问题或新建对话。",
    422: "请求格式不受支持，请检查模型和接口参数。",
    429: "请求频率或配额达到上限，请稍后重试或检查配额。",
}


def cloud_failure_hint(exc: Exception) -> str:
    if isinstance(exc, CloudLoopError):
        return LOOP_HINTS.get(exc.reason, L2_UNAVAILABLE_NOTICE)
    cause = exc.__cause__ or exc
    status = cause.code if isinstance(cause, HTTPError) else None
    if isinstance(exc, CloudError) and not status:
        match = re.match(r"(?:streaming request returned )?HTTP ([1-5][0-9]{2})\b", str(exc))
        if match:
            status = int(match[1])
    if status:
        fallback = "服务异常，请稍后重试。" if status >= 500 else "请求失败，请检查云端配置。"
        return f"云端 HTTP {status}，{_HTTP_HINTS.get(status, fallback)}"
    reason = cause.reason if isinstance(cause, URLError) else cause
    if isinstance(reason, TimeoutError) or str(exc) == "streaming response exceeded its timeout":
        return "云端请求超时，请检查网络或稍后重试。"
    if isinstance(reason, ssl.SSLError):
        return "云端安全连接失败，请检查证书、系统时间和代理设置。"
    if isinstance(cause, (URLError, ConnectionError, OSError)):
        return "无法连接云端，请检查网络、代理和云端地址。"
    if isinstance(exc, CloudError):
        if "request budget" in str(exc):
            return "对话上下文超出请求上限，请缩短问题或新建对话。"
        if str(exc).startswith(("invalid", "assistant stream", "cloud provider", "empty")):
            return "云端返回的内容为空、格式异常或传输中断，请重试并检查模型兼容性。"
    return L2_UNAVAILABLE_NOTICE
