from typing import Literal

from yuki.cognition.context.snapshot import ContextSnapshot
from yuki.cognition.desktop_intent import current_screen_only
from yuki.cognition.l2.chat import ChatClient, CloudError, CloudLoopError, DesktopAnalysisUnavailable
from yuki.cognition.l2.loop import DEFAULT_MAX_DURATION_S, AgentLoop, make_summarize
from yuki.cognition.l2.view import CloudViewBuilder
from yuki.functions.registry import FunctionRegistry
from yuki.memory.manager import MemoryManager

REFINE_PROMPT = (
    "把以下人格描述润色得更自然、更有温度,保持语义不变。"
    "只输出润色后的文本:"
)

DEFAULT_PERSONA_PROMPT = (
    "你是{persona}，一个温柔的中文语音陪伴 agent。"
    "回复简短自然（1-3 句），贴合陪伴场景。"
    "不替用户操作系统或浏览器。"
    "用户提到自伤/自杀等危机时，优先表达关怀并建议求助。"
    "可以用工具查询记忆，但不要捏造记忆内容。"
)


class CloudBridge:
    """L2 云桥：请求构建 + 工具调用多轮 + 失败抛 CloudError。"""

    def __init__(
        self,
        client: ChatClient,
        registry: FunctionRegistry | None = None,
        system_prompt: str | None = None,
        max_turns: int = 3,
        persona_name: str = "yuki",
        view_builder: CloudViewBuilder | None = None,
        loop_kw: dict | None = None,
        *,
        text_backend: Literal["native", "langgraph"] = "native",
        desktop_checkpoint_path: str | None = None,
    ) -> None:
        self._client = client
        self._registry = registry
        self._max_turns = max_turns
        self._system = system_prompt or DEFAULT_PERSONA_PROMPT.format(persona=persona_name)
        self._view_builder = view_builder or CloudViewBuilder()
        loop_options = {
            **(loop_kw or {}),
            "system_prompt": self._system,
            "view_builder": self._view_builder,
            "summarize": make_summarize(client),
            "max_steps": max_turns,
        }
        self.loop = AgentLoop(client, registry, **loop_options)
        self._desktop_timeout_s = loop_options.get("max_duration_s", DEFAULT_MAX_DURATION_S)
        self._desktop_checkpoint_path = desktop_checkpoint_path
        self._text_loop: AgentLoop | None = None
        if text_backend == "langgraph":
            try:
                from yuki.cognition.l2.langgraph_loop import LangGraphAgentLoop
            except ModuleNotFoundError as exc:
                if exc.name != "langgraph":
                    raise
                raise RuntimeError(
                    "agent_loop.text_backend=langgraph requires pip install -e '.[langgraph]'"
                ) from exc
            self._text_loop = LangGraphAgentLoop(client, registry, **loop_options)

    @property
    def text_loop(self) -> AgentLoop:
        return self._text_loop if self._text_loop is not None else self.loop

    def set_system_prompt(self, text: str) -> None:
        self._system = text
        self.loop.set_system_prompt(text)
        if self._text_loop is not None:
            self._text_loop.set_system_prompt(text)

    def refine_persona(self, text: str) -> str:
        messages = [
            {"role": "system", "content": REFINE_PROMPT},
            {"role": "user", "content": text},
        ]
        response = self._client.chat(messages, timeout_s=5.0)
        return response.text.strip()

    def analyze_desktop(self, utterance: str, *, task_id: str | None = None) -> str:
        if self._registry is None:
            raise DesktopAnalysisUnavailable("桌面分析所需的屏幕和记忆工具不可用。")
        if task_id is not None and self._desktop_checkpoint_path is None:
            raise DesktopAnalysisUnavailable("桌面分析的恢复存储不可用。")
        try:
            from yuki.cognition.l2.desktop_workflow import run_desktop_workflow
            return run_desktop_workflow(
                utterance,
                client=self._client,
                registry=self._registry,
                timeout_s=self._desktop_timeout_s,
                thread_id=task_id,
                live_only=task_id is None and current_screen_only(utterance),
                checkpoint_path=self._desktop_checkpoint_path if task_id is not None else None,
            )
        except ModuleNotFoundError as exc:
            if exc.name not in {"langgraph", "langgraph.checkpoint.sqlite"}:
                raise
            raise DesktopAnalysisUnavailable(
                "桌面分析需要安装 LangGraph 可选依赖（pip install -e '.[langgraph]'）。"
            ) from exc

    def generate(
        self,
        utterance: str,
        context: ContextSnapshot | None = None,
        memory: MemoryManager | None = None,
    ) -> str:
        try:
            result = self.text_loop.run(utterance, context or ContextSnapshot(), memory)
            text = (result.get("text") or "").strip()
            if result.get("failed"):
                reason = result.get("failure_reason", "max_steps")
                if reason == "max_steps":
                    raise CloudLoopError(reason, f"tool loop exceeded max_turns={self._max_turns}")
                raise CloudLoopError(reason, "agent turn timed out")
            if result.get("interrupted"):
                raise CloudError("agent loop interrupted")
            if not text:
                raise CloudError("empty assistant reply")
            return text
        except CloudError:
            raise
        except Exception as exc:
            raise CloudError(f"generate failed: {exc}") from exc
