import json
from importlib import import_module
from threading import Barrier

import pytest

from yuki.cognition.l2.client import CloudClient, CloudError
from yuki.functions.memory_tools import register_memory_functions
from yuki.functions.perception_tools import register_perception_tools
from yuki.functions.registry import FunctionRegistry

pytest.importorskip("langgraph")
workflow = import_module("yuki.cognition.l2.desktop_workflow")


def _model(calls):
    def post(_url, _headers, payload, timeout):
        calls.append((payload, timeout))
        return {"choices": [{"message": {"content": "这是基于证据的分析。"}}]}

    return CloudClient("http://test.invalid/v1", "test-model", post=post)


def _sources(calls):
    return json.loads(calls[0][0]["messages"][1]["content"])["证据"]


def test_desktop_reads_screen_and_public_memory_in_parallel():
    registry = FunctionRegistry()
    concurrent = Barrier(2, timeout=2)
    question = "当前窗口的错误和之前的一样吗？"

    @registry.tool("text.extract", description="test screen")
    def screen(_):
        concurrent.wait()
        return {"text": "The current build reports missing dependency A.", "title": "Editor"}

    class Memory:
        def __init__(self):
            self.touched = []

        def query(self, text, **_):
            assert text == question
            concurrent.wait()
            return [
                {"id": 1, "content": "Earlier build lacked dependency B.", "sensitivity": 0},
                {"id": 2, "content": "private memory", "sensitivity": 1},
            ]

        def touch(self, memory_id):
            self.touched.append(memory_id)

    memory = Memory()
    register_memory_functions(registry, memory)

    @registry.tool("vision.understand", description="test vision")
    def vision(_):
        pytest.fail("sufficient text should skip vision")

    calls = []
    answer = workflow.run_desktop_workflow(
        question, client=_model(calls), registry=registry, timeout_s=5,
    )

    assert answer == "这是基于证据的分析。"
    assert len(calls) == 1
    assert "tools" not in calls[0][0]
    assert _sources(calls) == {
        "屏幕文字": {
            "status": "可用", "text": "Editor\nThe current build reports missing dependency A.",
        },
        "历史记忆": {"status": "可用", "text": "Earlier build lacked dependency B."},
        "视觉摘要": {"status": "未调用", "text": ""},
    }
    assert memory.touched == [1]


@pytest.mark.parametrize("can_answer", [True, False])
def test_desktop_chart_question_reads_vision_despite_high_confidence_text(can_answer):
    registry = FunctionRegistry()
    question = "图里的柱状图从 Q2 到 Q3 怎么变化？"
    vision_calls = []
    capture = {"hwnd": 5, "frame_id": 7, "frame_ts": 100.0}

    class Screen:
        def latest_frame(self):
            return capture

        def current_text(self):
            return {
                **capture,
                "text": "Dashboard overview, monthly reports, account settings, and help center.",
                "confidence": 0.95,
            }

        def understand_screen_deep(self, *, bypass_rate_limit, question):
            vision_calls.append((bypass_rate_limit, question))
            return {**capture, "summary": "The bar rises from 20 to 35.", "can_answer": can_answer}

        def screen_elements(self):
            pytest.fail("a chart question should use pixel semantics instead of detecting controls")

    register_perception_tools(registry, Screen(), screen_elements_enabled=True)
    calls = []
    workflow.run_desktop_workflow(question, client=_model(calls), registry=registry, timeout_s=5)

    assert vision_calls == [(True, question)]
    assert _sources(calls)["屏幕文字"]["status"] == "可用"
    assert _sources(calls)["视觉摘要"] == {
        "status": "可用" if can_answer else "证据不足",
        "text": "The bar rises from 20 to 35." if can_answer else "",
        "frame_id": 7,
        "frame_ts": 100.0,
    }


@pytest.mark.parametrize("captured_hwnd", [5, 6])
@pytest.mark.parametrize(("question", "text"), [
    ("当前窗口的可交互区域是怎么布局的？", "Dashboard overview and account settings with reports."),
    ("分析当前窗口的布局", ""),
])
def test_desktop_uses_omniparser_for_layout(captured_hwnd, question, text):
    registry = FunctionRegistry()
    vision_calls = []
    capture = {"hwnd": 5, "frame_id": 7, "frame_ts": 100.0}

    class Screen:
        def current_text(self):
            return {**capture, "text": text}

        def screen_elements(self):
            return {
                **capture, "hwnd": captured_hwnd, "width": 800, "height": 600,
                "elements": [{"bbox": [20, 30, 40, 60], "confidence": 0.9}],
            }

        def understand_screen_deep(self, *, bypass_rate_limit, question):
            vision_calls.append(question)
            return {**capture, "summary": "The header contains a navigation bar."}

    register_perception_tools(registry, Screen(), screen_elements_enabled=True)
    calls = []
    workflow.run_desktop_workflow(question, client=_model(calls), registry=registry, timeout_s=5)

    layout = _sources(calls)["控件位置"]
    if captured_hwnd == 5:
        assert vision_calls == []
        assert layout["status"] == "内容有限"
        assert layout["frame_id"] == 7
        assert "(20, 30, 40, 60)" in layout["text"]
    else:
        assert vision_calls == [question]
        assert layout == {"status": "不可用", "text": ""}


@pytest.mark.parametrize("low_quality", [
    {"text": "短文字"},
    {"text": "a" * 5000, "degraded": True},
    {"text": "a long but uncertain optical recognition", "confidence": 0.4},
])
def test_desktop_uses_vision_for_low_quality_text_and_keeps_partial_results(low_quality):
    registry = FunctionRegistry()

    @registry.tool("text.extract", description="test screen")
    def screen(_):
        return {**low_quality, "hwnd": 5, "other_data": "hidden screen attachment"}

    @registry.tool("vision.understand", description="test vision")
    def vision(_):
        return {
            "hwnd": 5,
            "topic": "Build output",
            "summary": "Visible editor screenshot",
            "key_points": ["Bad import"],
            "image": "raw image attachment",
        }

    calls = []
    workflow.run_desktop_workflow("分析屏幕", client=_model(calls), registry=registry, timeout_s=5)

    assert len(calls) == 1
    sources = _sources(calls)
    assert sources["屏幕文字"]["status"] == "内容有限"
    assert len(sources["屏幕文字"]["text"]) <= 4000
    assert sources["历史记忆"] == {"status": "不可用", "text": ""}
    assert sources["视觉摘要"]["text"] == "Build output\nVisible editor screenshot\nBad import"
    assert "attachment" not in calls[0][0]["messages"][1]["content"]


def test_desktop_drops_vision_from_a_different_window():
    registry = FunctionRegistry()

    @registry.tool("text.extract", description="test screen")
    def screen(_):
        return {"hwnd": 5, "text": "这是一条短报错"}

    @registry.tool("vision.understand", description="test vision")
    def vision(_):
        return {"hwnd": 6, "summary": "different window evidence"}

    calls = []
    workflow.run_desktop_workflow("分析报错", client=_model(calls), registry=registry, timeout_s=5)

    assert _sources(calls)["视觉摘要"] == {"status": "不可用", "text": ""}
    assert _sources(calls)["屏幕文字"]["text"] == "这是一条短报错"


def test_desktop_replaces_weak_text_when_the_same_window_has_a_new_frame():
    registry = FunctionRegistry()

    @registry.tool("text.extract", description="older frame")
    def screen(_):
        return {"hwnd": 5, "frame_id": 7, "frame_ts": 100.0, "text": "OLD_SCREEN"}

    @registry.tool("vision.understand", description="newer frame")
    def vision(_):
        # Frame IDs may restart with the capture process.
        return {"hwnd": 5, "frame_id": 7, "frame_ts": 150.0, "summary": "NEW_SCREEN"}

    calls = []
    workflow.run_desktop_workflow("分析报错", client=_model(calls), registry=registry, timeout_s=5)

    sources = _sources(calls)
    assert not sources["屏幕文字"]["text"]
    assert sources["视觉摘要"]["text"] == "NEW_SCREEN"
    assert sources["视觉摘要"]["frame_ts"] == 150.0


def test_desktop_uses_screen_text_for_a_single_follow_up_memory_query():
    registry = FunctionRegistry()
    question = "这个错误和之前一样吗？"

    @registry.tool("text.extract", description="test screen")
    def screen(_):
        return {"title": "browser", "text": "ERR_CONNECTION_RESET\nCheck your network connection"}

    class Memory:
        def __init__(self):
            self.queries = []

        def query(self, text, **_):
            self.queries.append(text)
            if text == "ERR_CONNECTION_RESET":
                return [{"id": 1, "content": "Earlier browser had ERR_CONNECTION_RESET."}]
            return []

        def touch(self, _memory_id):
            pass

    memory = Memory()
    register_memory_functions(registry, memory)
    calls = []
    workflow.run_desktop_workflow(question, client=_model(calls), registry=registry, timeout_s=5)

    assert memory.queries == [question, "ERR_CONNECTION_RESET"]
    assert _sources(calls)["历史记忆"]["text"] == "Earlier browser had ERR_CONNECTION_RESET."


def test_desktop_skips_cloud_without_usable_evidence():
    calls = []
    answer = workflow.run_desktop_workflow(
        "分析屏幕", client=_model(calls), registry=FunctionRegistry(), timeout_s=5,
    )

    assert "没有读到可用的屏幕" in answer
    assert calls == []


def test_desktop_uses_remaining_budget_and_discards_late_model_result(monkeypatch):
    now = 0.0
    monkeypatch.setattr(workflow, "monotonic", lambda: now)
    registry = FunctionRegistry()

    @registry.tool("text.extract", description="test screen")
    def screen(_):
        nonlocal now
        now = 2.0
        return {"text": "The current build reports missing dependency A."}

    def post(_url, _headers, _payload, timeout):
        nonlocal now
        assert timeout == 3.0
        now = 5.0
        return {"choices": [{"message": {"content": "late reply"}}]}

    client = CloudClient("http://test.invalid/v1", "test-model", post=post)
    with pytest.raises(CloudError, match="shared timeout"):
        workflow.run_desktop_workflow("分析报错", client=client, registry=registry, timeout_s=5)


def test_desktop_resumes_sqlite_checkpoint_without_reading_sources_again(tmp_path):
    pytest.importorskip("langgraph.checkpoint.sqlite")
    path = tmp_path / "checkpoints" / "desktop.sqlite3"
    task = {"thread_id": "request-1", "checkpoint_path": path}
    question = "这个报错之前出现过吗？"
    registry = FunctionRegistry()
    reads = []

    @registry.tool("text.extract", description="test screen")
    def screen(_):
        reads.append("screen")
        return {"text": "The current build reports missing dependency A.", "image": "unused frame"}

    class Memory:
        def query(self, _text, **_):
            reads.append("memory")
            return [{"id": 1, "content": "An earlier build lacked dependency B."}]

        def touch(self, _memory_id):
            pass

    register_memory_functions(registry, Memory())

    def unavailable(_url, _headers, _payload, _timeout):
        raise CloudError("model unavailable")

    client = CloudClient("http://test.invalid/v1", "test-model", post=unavailable)
    with pytest.raises(CloudError, match="model unavailable"):
        workflow.run_desktop_workflow(
            question, client=client, registry=registry, timeout_s=5, **task,
        )

    assert path.is_file()
    assert b"unused frame" not in path.read_bytes()
    assert sorted(reads) == ["memory", "screen"]

    calls = []
    answer = workflow.run_desktop_workflow(
        question, client=_model(calls), registry=FunctionRegistry(), timeout_s=5, **task,
    )

    assert answer == "这是基于证据的分析。"
    assert _sources(calls)["屏幕文字"]["text"] == "The current build reports missing dependency A."
    assert _sources(calls)["历史记忆"]["text"] == "An earlier build lacked dependency B."
    assert workflow.run_desktop_workflow(
        question, client=client, registry=FunctionRegistry(), timeout_s=5, **task,
    ) == answer
    assert len(calls) == 1


def test_desktop_checkpoint_id_cannot_be_reused_for_another_question(tmp_path):
    pytest.importorskip("langgraph.checkpoint.sqlite")
    task = {"thread_id": "request-1", "checkpoint_path": tmp_path / "desktop.sqlite3"}
    calls = []
    workflow.run_desktop_workflow(
        "分析屏幕", client=_model(calls), registry=FunctionRegistry(), timeout_s=5, **task,
    )

    with pytest.raises(ValueError, match="belongs to another question"):
        workflow.run_desktop_workflow(
            "解释相似问题", client=_model(calls), registry=FunctionRegistry(), timeout_s=5, **task,
        )
    assert calls == []


def test_expired_vision_keeps_desktop_task_retryable(tmp_path):
    pytest.importorskip("langgraph.checkpoint.sqlite")
    registry = FunctionRegistry()

    @registry.tool("vision.understand", description="expired vision request")
    def temporarily_unavailable(_):
        return {"degraded": True, "reason": "inference_deadline_exceeded"}

    calls = []
    with pytest.raises(CloudError, match="temporarily unavailable"):
        workflow.run_desktop_workflow(
            "分析屏幕", client=_model(calls), registry=registry, timeout_s=5,
            thread_id="expired-vision", checkpoint_path=tmp_path / "desktop.sqlite3",
        )
    assert calls == []


def test_desktop_resumes_retryable_sources_instead_of_caching_no_evidence(tmp_path):
    pytest.importorskip("langgraph.checkpoint.sqlite")
    task = {"thread_id": "retry-sources", "checkpoint_path": tmp_path / "desktop.sqlite3"}
    broken_registry = FunctionRegistry()

    def temporarily_unavailable(_):
        raise TimeoutError("synthetic tool timeout")

    for name in ("text.extract", "memory.query", "vision.understand"):
        broken_registry.tool(name, description="failed source")(temporarily_unavailable)

    calls = []
    with pytest.raises(CloudError, match="temporarily unavailable"):
        workflow.run_desktop_workflow(
            "分析屏幕", client=_model(calls), registry=broken_registry, timeout_s=5, **task,
        )
    assert calls == []

    registry = FunctionRegistry()

    @registry.tool("text.extract", description="recovered source")
    def screen(_):
        return {"text": "A recovered source has enough frame evidence"}

    def model_unavailable(_url, _headers, _payload, _timeout):
        raise CloudError("synthetic model unavailable")

    with pytest.raises(CloudError, match="model unavailable"):
        workflow.run_desktop_workflow(
            "分析屏幕", client=CloudClient("http://test.invalid/v1", "test", post=model_unavailable),
            registry=registry, timeout_s=5, **task,
        )

    answer = workflow.run_desktop_workflow(
        "分析屏幕", client=_model(calls), registry=FunctionRegistry(), timeout_s=5, **task,
    )

    assert answer == "这是基于证据的分析。"
    assert _sources(calls)["屏幕文字"]["text"] == "A recovered source has enough frame evidence"


@pytest.mark.parametrize("question", ["看看当前画面发生了什么", "看看屏幕，角色穿的是什么衣服？"])
def test_scene_question_needs_pixels_despite_long_menu_or_available_boxes(question):
    registry = FunctionRegistry()

    class Screen:
        def current_text(self):
            return {"text": "编辑 文件 搜索 选项 打开 帮助 扩展 设置 工具 文档 打开菜单" * 2}

        def screen_elements(self):
            pytest.fail("anonymous boxes cannot answer a scene question")

        def understand_screen_deep(self, **kwargs):
            return {"summary": "一件蓝色外套"}

    register_perception_tools(registry, Screen(), screen_elements_enabled=True)
    calls = []
    workflow.run_desktop_workflow(
        question, client=_model(calls), registry=registry, timeout_s=5, live_only=True,
    )
    assert _sources(calls)["视觉摘要"]["text"] == "一件蓝色外套"


def test_desktop_attempt_reuses_pixels_across_tools_and_rejects_failed_refresh():
    from tests.fakes import FakeBus
    from yuki.cognition.frame_client import FrameClient
    from yuki.cognition.pipeline import PerceptionPipeline
    from yuki.functions.screen import active_observation

    bus, registry, requests, seen = FakeBus(), FunctionRegistry(), [], []
    frame = {"hwnd": 7, "frame_id": 1, "ts": 7.0, "png": b"test"}
    bus.respond("frame", lambda payload: requests.append(payload) or dict(frame))
    bus.respond("text", lambda payload: seen.append(payload["frame_id"]) or {"text": ""})

    def detect(image):
        seen.append(image["frame_id"])
        return {"elements": [], "hwnd": 7}

    pipeline = PerceptionPipeline(
        None, None, FrameClient(bus), bus, screen_element_extractor=detect,
        start_asr_watchdog=False,
    )
    register_perception_tools(registry, pipeline, screen_elements_enabled=True)
    try:
        for _ in range(2):
            workflow.run_desktop_workflow(
                "看看屏幕布局", client=_model([]), registry=registry, timeout_s=5, live_only=True,
            )
            frame.clear()
        assert active_observation.get() is None
        assert requests == [{"refresh": True}, {"refresh": True}]
        assert seen == [1, 1]
    finally:
        pipeline.close()


def test_layout_uses_text_inside_control_and_locates_unique_label():
    from yuki.functions.screen import active_observation

    registry = FunctionRegistry()

    class Screen:
        def current_text(self):
            request = active_observation.get()
            request.frame = {"width": 800, "height": 600}
            request.lines = [{"text": "保存", "bbox": [25, 35, 35, 45], "confidence": 0.93}]
            return {"text": "保存", "hwnd": 7, "frame_id": 1}

        def screen_elements(self):
            return {
                "elements": [{"bbox": [20, 30, 40, 60]}], "width": 800, "height": 600,
                "hwnd": 7, "frame_id": 1,
            }

        def understand_screen_deep(self, **kwargs):
            assert "颜色" in kwargs["question"]
            return {"can_answer": True, "summary": "左上角，蓝色", "hwnd": 7, "frame_id": 1}

    register_perception_tools(registry, Screen(), screen_elements_enabled=True)
    for question, expected in [("看看屏幕布局", "框内文字「保存」"), ("保存按钮在哪", "(25, 35, 35, 45)")]:
        calls = []
        workflow.run_desktop_workflow(
            question, client=_model(calls), registry=registry, timeout_s=5, live_only=True,
        )
        assert expected in _sources(calls)["控件位置"]["text"]
    calls = []
    workflow.run_desktop_workflow(
        "保存按钮在哪？什么颜色？", client=_model(calls), registry=registry, timeout_s=5, live_only=True,
    )
    assert "蓝色" in _sources(calls)["视觉摘要"]["text"]


def test_concurrent_screen_requests_keep_their_own_frames():
    from concurrent.futures import ThreadPoolExecutor

    from yuki.functions.screen import active_observation

    registry = FunctionRegistry()
    both_captured = Barrier(2, timeout=3)

    class Screen:
        def current_text(self):
            request = active_observation.get()
            request.frame = {"tag": request.question}
            both_captured.wait()
            return {"text": ""}

        def understand_screen_deep(self, **kwargs):
            return {"summary": active_observation.get().frame["tag"]}

    register_perception_tools(registry, Screen())

    def run(question):
        calls = []
        workflow.run_desktop_workflow(
            question, client=_model(calls), registry=registry, timeout_s=5, live_only=True,
        )
        return _sources(calls)["视觉摘要"]["text"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        questions = ["图表 A", "图表 B"]
        assert list(pool.map(run, questions)) == questions


def test_recent_screen_question_does_not_invent_history_or_read_memory():
    from yuki.cognition.desktop_intent import current_screen_only, requests_screen

    question = "屏幕和刚才有什么变化？"
    assert current_screen_only(question)
    assert requests_screen("屏幕上保存按钮在哪？")
    assert not requests_screen("不要看屏幕和刚才有什么变化")
    assert not requests_screen("刚才发生了什么")
    registry = FunctionRegistry()

    @registry.tool("memory.query", description="test")
    def memory(_):
        pytest.fail("must not substitute memories for a previous frame")

    @registry.tool("text.extract", description="test")
    def screen(_):
        return {"text": "a current window with text but no previous scene"}

    calls = []
    answer = workflow.run_desktop_workflow(
        question, client=_model(calls), registry=registry, timeout_s=5, live_only=True,
    )
    assert "前后画面" in answer
    assert not calls


@pytest.mark.parametrize("available", [True, False])
@pytest.mark.parametrize("question", ["图表里哪天最高？", "哪一天的工单量最多？"])
def test_semantic_question_only_runs_deferred_ocr_if_vision_failed(available, question):
    from yuki.functions.screen import active_observation

    registry = FunctionRegistry()
    reads = []

    class Screen:
        def current_text(self):
            observation = active_observation.get()
            reads.append(observation.defer_ocr)
            if observation.defer_ocr:
                return {"text": "", "ocr_deferred": True}
            return {"text": "周一 20 周二 30"}

        def understand_screen_deep(self, **kwargs):
            if available:
                return {"can_answer": True, "summary": "周二"}
            return {"degraded": True, "reason": "vlm_warming_up"}

    register_perception_tools(registry, Screen())
    calls = []
    workflow.run_desktop_workflow(
        question, client=_model(calls), registry=registry, timeout_s=5, live_only=True,
    )
    assert reads == ([True] if available else [True, False])
    assert _sources(calls)["屏幕文字"]["text"] == ("" if available else "周一 20 周二 30")


def test_rank_questions_keep_labeled_rows_but_check_detached_axis_values():
    state = {
        "utterance": "哪天工单最多？",
        "screen": {"status": "可用", "text": "周一 35\n周二 80\n周三 45"},
    }
    assert not workflow._needs_vision(state)
    state["screen"]["text"] = "100\n80\n75\n65\n周一\n周二\n周三"
    assert workflow._needs_vision(state)
    state["utterance"] = "页面标题是什么？"
    assert not workflow._needs_vision(state)
