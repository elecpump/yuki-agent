from tests.fakes import RecordingCallTracker
from yuki.cognition.brain.local.compose import LocalComposer, LocalViewBuilder
from yuki.cognition.context.budget import RequestBudget
from yuki.cognition.context.snapshot import ContextSnapshot
from yuki.memory.manager import MemoryManager
from yuki.memory.store import MemoryStore


class FakeModel:
    def __init__(self):
        self.messages = []

    def generate(self, messages, **kwargs):
        self.messages.append((messages, kwargs))
        return "本地回答"


def test_local_composer_generates_short_reply(tmp_path):
    model = FakeModel()
    memory = MemoryManager(MemoryStore(tmp_path / "m.db"))
    memory.write("preference", "喜欢简短回答", sensitivity=1)
    composer = LocalComposer(model, view_builder=LocalViewBuilder(max_tokens=600))
    reply = composer.generate("请回答简短一点", ContextSnapshot(), memory)
    assert reply == "本地回答"
    assert "喜欢简短回答" in model.messages[0][0][1]["content"]
    memory.close()


def test_local_composer_records_call_tracker_metrics(tmp_path):
    tracker = RecordingCallTracker()
    composer = LocalComposer(FakeModel(), model_registry=tracker)

    assert composer.generate("hi", ContextSnapshot(), None)

    assert tracker.success == 1
    assert tracker.failure == 0


def test_local_view_builder_includes_pending_summary_fallback_turns():
    snapshot = ContextSnapshot(
        fallback_turns=({"kind": "agent", "content": "上一段原文", "ts": 0.0},),
    )

    view = LocalViewBuilder(max_tokens=1000).build(snapshot, None, "当前问题")

    assert "上一段原文" in view


def test_local_view_builder_uses_remaining_budget_for_active_segment_candidates():
    snapshot = ContextSnapshot(
        recent_turns=tuple(
            {"kind": "user", "content": f"活跃轮次{i}", "ts": 0.0}
            for i in range(7)
        ),
    )

    view = LocalViewBuilder(max_tokens=1000, verbatim_turns=4).build(
        snapshot,
        None,
        "继续",
    )

    assert "活跃轮次6" in view


def test_local_view_builder_respects_budget():
    view = LocalViewBuilder(max_tokens=20).build(
        ContextSnapshot(recent_turns=tuple(
            {"kind": "user", "content": "很长的旧对话" * 100} for _ in range(5)
        )),
        None,
        "短问题",
    )
    assert len(view) < 200


def test_local_view_builder_never_drops_current_utterance_when_budget_is_full():
    view = LocalViewBuilder(max_tokens=20).build(
        ContextSnapshot(
            situation={"topic": "很长情境" * 100},
            recent_turns=(
                {"kind": "user", "content": "很长旧对话" * 100},
            ),
        ),
        None,
        "CURRENT_QUESTION_SHOULD_SURVIVE" * 10,
    )

    assert "CURRENT_QUESTION" in view


def test_local_request_budgets_system_and_output_before_unrelated_history():
    model = FakeModel()
    composer = LocalComposer(
        model, system_prompt="固定系统提示" * 30, view_builder=LocalViewBuilder(max_tokens=800),
    )
    snapshot = ContextSnapshot(
        summaries=("旧历史记录" * 1000,),
        recent_turns=tuple(
            {"kind": "user", "content": f"最近一轮{index}" + "细节" * 200} for index in range(4)
        ),
    )
    assert composer.generate("本次问题", snapshot) == "本地回答"
    messages, options = model.messages[0]

    assert RequestBudget(800, options["max_new_tokens"]).fits(messages)
    content = messages[1]["content"]
    assert "本次问题" in content
    assert all(f"最近一轮{index}" in content for index in range(4))
    assert "旧历史记录" not in content


def test_local_request_reserves_full_utterance_before_optional_dialogue_style():
    model = FakeModel()
    system_prompt = "保留原来的人格设定。"
    dialogue_style = "用一句自然的口语接话，用户专注时保持安静。" * 8
    composer = LocalComposer(
        model,
        system_prompt=system_prompt,
        dialogue_style=dialogue_style,
        view_builder=LocalViewBuilder(max_tokens=250),
        reply_max_tokens=64,
    )

    assert composer.generate("在吗？") == "本地回答"
    short_messages, _ = model.messages[-1]
    assert dialogue_style in short_messages[0]["content"]

    utterance = "这次我想讲讲今天发生的事，从中午说起。" * 6
    assert composer.generate(utterance) == "本地回答"
    long_messages, _ = model.messages[-1]
    assert long_messages[0]["content"] == system_prompt
    assert utterance in long_messages[1]["content"]
    assert RequestBudget(250, 64).fits(long_messages)


def test_companion_keeps_roles_and_omits_prior_canned_mic_check():
    model = FakeModel()
    composer = LocalComposer(model, dialogue_style="自然接话")
    snapshot = ContextSnapshot(recent_turns=(
        {"kind": "agent", "content": "想聊点什么？"},
        {"kind": "user", "content": "试音"},
    ))
    composer.generate("喂喂，听得到吗？", snapshot)
    check = model.messages[-1][0]
    assert len(check) == 2
    assert check[-1]["content"] == "喂喂，听得到吗？"
    assert "想聊点什么" not in str(check)
    composer.generate("刚刚说什么了", snapshot)
    messages = model.messages[-1][0]
    assert messages[1:] == [
        {"role": "user", "content": "试音"},
        {"role": "assistant", "content": "想聊点什么？"},
        {"role": "user", "content": "刚刚说什么了"},
    ]


def test_companion_drops_only_generic_trailing_invitation_across_chunks():
    class Model:
        def generate_stream(self, *args, **kwargs):
            yield "你改了三遍。"
            yield "想聊"
            yield "点什么吗？"

        def generate(self, *args, **kwargs):
            return "我听到了。有什么想聊的吗？"

    composer = LocalComposer(Model(), dialogue_style="自然接话")
    chunks = composer.generate_stream("今天好累")
    assert next(chunks) == "你改了三遍。"
    assert list(chunks) == []
    assert composer.generate("你好") == "我听到了。"
    composer._model.generate = lambda *a, **kw: "我听到了。想聊点什么具体的改动？"
    assert composer.generate("你好") == "我听到了。想聊点什么具体的改动？"
