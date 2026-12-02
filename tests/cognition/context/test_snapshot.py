from dataclasses import FrozenInstanceError

import pytest

from yuki.cognition.context.snapshot import ContextProjector, ContextSnapshot
from yuki.cognition.context.store import ThreadTurnStore
from yuki.cognition.context.working import WorkingContext


@pytest.fixture()
def context(tmp_path):
    value = WorkingContext(ThreadTurnStore(tmp_path / "m.db"))
    yield value
    value.close()


def test_project_fills_situation_and_recent_turns(context):
    ctx = context
    ctx.update_situation({"topic": "量子计算", "sensitive": False})
    ctx.add_user("你好")
    ctx.add_agent("我在")
    snap = ContextProjector().build(ctx)
    assert snap.situation["topic"] == "量子计算"
    assert [t["content"] for t in snap.recent_turns] == ["我在", "你好"]
    assert [t["kind"] for t in snap.recent_turns] == ["agent", "user"]


def test_project_dedups_consecutive_repeats(context):
    ctx = context
    ctx.add_user("嗯嗯")
    ctx.add_user("嗯嗯")
    ctx.add_agent("好")
    snap = ContextProjector().build(ctx)
    assert [t["content"] for t in snap.recent_turns] == ["好", "嗯嗯"]


def test_project_caps_max_turns(context):
    ctx = context
    for i in range(30):
        ctx.add_user(f"t{i}")
    snap = ContextProjector(max_turns=5).build(ctx)
    assert len(snap.recent_turns) == 5
    assert snap.recent_turns[0]["content"] == "t29"  # 新→旧


def test_snapshot_is_frozen():
    snap = ContextSnapshot(recent_turns=({"content": "x", "kind": "user", "ts": 0.0},))
    with pytest.raises(FrozenInstanceError):
        snap.recent_turns = ()


def test_project_keeps_recent_turns_across_segment_boundary(tmp_path):
    store = ThreadTurnStore(tmp_path / "thread.db", segment_max_turns=2)
    context = WorkingContext(store)
    first_user_id = store.add_user("上一问", at=100.0)
    store.add_agent("上一答", at=101.0, reply_to_turn_id=first_user_id)
    current_user_id = store.add_user("当前问题", at=102.0)

    snapshot = ContextProjector(fallback_turns=8).build(
        context,
        exclude_turn_id=current_user_id,
    )

    assert [turn["content"] for turn in snapshot.recent_turns] == ["上一答", "上一问"]
    assert snapshot.fallback_turns == ()
    context.close()


def test_project_preserves_roles_ids_and_disables_fallback_at_zero(tmp_path):
    store = ThreadTurnStore(tmp_path / "thread.db", segment_max_turns=2)
    context = WorkingContext(store)
    store.add_user("更早的问题", at=100.0)
    store.add_agent("更早的回复", at=101.0)
    user_id = store.add_user("一样的文字", at=102.0)
    agent_id = store.add_agent("一样的文字", at=103.0, reply_to_turn_id=user_id)
    current_id = store.add_user("当前问题", at=104.0)

    snapshot = ContextProjector(max_turns=2, fallback_turns=0).build(
        context, exclude_turn_id=current_id,
    )

    assert [(turn["id"], turn["role"]) for turn in snapshot.recent_turns] == [
        (agent_id, "agent"), (user_id, "user"),
    ]
    assert snapshot.fallback_turns == ()
    context.close()


def test_project_skips_oversized_new_summary_and_fills_from_older_one(tmp_path):
    store = ThreadTurnStore(tmp_path / "thread.db", segment_max_turns=1)
    context = WorkingContext(store)
    for index, summary in enumerate(("能放下", "大" * 30), 1):
        store.add_user(f"原文 {index}", at=float(index))
        job = store.claim_segment_summary(at=float(index))
        assert job is not None
        store.complete_segment_summary(
            job.segment_id, summary, model="fake", prompt_version="v1", attempt=job.attempt,
        )

    snapshot = ContextProjector(
        max_turns=0, max_summaries=1, summary_max_tokens=4,
    ).build(context)

    assert snapshot.summaries == ("能放下",)
    context.close()


def test_project_recalls_bounded_legacy_originals_for_a_historical_query(tmp_path):
    store = ThreadTurnStore(tmp_path / "thread.db", segment_max_turns=2)
    context = WorkingContext(store)
    source_id = store.add_user("NeonDB 终于恢复，解决办法是清理过期连接。", at=100.0)
    store.add_agent("收到。", at=101.0)
    job = store.claim_segment_summary(at=102.0)
    assert job is not None
    store.complete_segment_summary(
        job.segment_id, "讨论了 NeonDB 连接问题。", model="legacy",
        prompt_version="v1", attempt=job.attempt,
    )
    store.add_user("换个话题。", at=103.0)
    store.add_agent("好。", at=104.0)
    projector = ContextProjector(max_turns=2)

    assert projector.build(context, query="NeonDB 是什么").recalled_turns == ()
    recalled = projector.build(context, query="记得上次「NeonDB」怎么处理吗？").recalled_turns

    assert [turn["id"] for turn in recalled] == [source_id]
    assert "清理过期连接" in recalled[0]["content"]
    context.close()
