"""In-process LangGraph execution for a single cloud text turn."""

from dataclasses import dataclass
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from yuki.cognition.l2.loop import AgentLoop, _LoopContext, _LoopResult, _LoopTurn


class _GraphState(TypedDict):
    turn: _LoopTurn


@dataclass(frozen=True)
class _GraphContext:
    loop: AgentLoop
    request: _LoopContext


def _call_model(state: _GraphState, runtime: Runtime[_GraphContext]) -> _GraphState:
    context = runtime.context
    return {"turn": context.loop._model_step(state["turn"], context.request)}


def _dispatch_tools(state: _GraphState, runtime: Runtime[_GraphContext]) -> _GraphState:
    context = runtime.context
    return {"turn": context.loop._tool_step(state["turn"], context.request)}


def _needs_next_step(state: _GraphState) -> bool:
    return state["turn"].result is None


def _build_graph():
    builder = StateGraph(_GraphState, context_schema=_GraphContext)
    builder.add_node("call_model", _call_model)
    builder.add_node("dispatch_tools", _dispatch_tools)
    builder.add_edge(START, "call_model")
    builder.add_conditional_edges("call_model", _needs_next_step, {
        True: "dispatch_tools", False: END,
    })
    builder.add_conditional_edges("dispatch_tools", _needs_next_step, {
        True: "call_model", False: END,
    })
    return builder.compile()


_TEXT_GRAPH = _build_graph()


class LangGraphAgentLoop(AgentLoop):
    """Run the shared model and tool steps as conditional graph nodes."""

    def _execute(self, turn: _LoopTurn, context: _LoopContext) -> _LoopResult:
        if turn.result is not None:
            return turn.result
        output = _TEXT_GRAPH.invoke(
            {"turn": turn},
            # Each model round can use one model node and one tool node.
            config={"recursion_limit": 2 * self._max_steps + 2},
            context=_GraphContext(self, context),
        )
        result = output["turn"].result
        assert result is not None
        return result
