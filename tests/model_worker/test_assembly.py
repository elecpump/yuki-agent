import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from yuki.config import Config
from yuki.model_worker.agent import ModelWorkerAgent
from yuki.model_worker.assembly import assemble_model_worker
from yuki.model_worker.embedding_process import _load_transformer
from yuki.model_worker.scheduler import InferenceDeadlineExceededError


class FakeBus:
    def __init__(self):
        self.services = {}

    def respond(self, service, handler, *, lane="work"):
        self.services[service] = (handler, lane)


def test_worker_assembly_registers_catalog_and_services_without_loading_models():
    config = Config(
        vlm={"enabled": False},
        stt={"enabled": False},
        local_brain={"enabled": False},
        tts={"enabled": False},
        memory={"vector_enabled": False},
        models={
            "policies": {
                "local_chat": {"warmup": False},
                "stt": {"warmup": False},
                "tts": {"warmup": False},
            }
        },
    )
    bus = FakeBus()

    runtime = assemble_model_worker(config, bus)
    try:
        assert runtime.manager.names() == ["vlm", "stt", "local_chat", "tts"]
        assert "model/vlm_understand" in bus.services
        assert "models/operations/submit" in bus.services
        assert bus.services["models/health"][1] == "control"
        assert runtime.manager.get_model_health("vlm")["runtime_state"] == "disabled"
        assert runtime.manager.get_model_health("vlm")["vram_estimate_gb"] == 9.0
        assert runtime.manager.get_model_health("tts")["vram_estimate_gb"] == 4.0
        preflight = runtime.manager.preflight("vlm")
        assert preflight["models"]["vlm"]["checks"][0]["name"] == "model_interface"
    finally:
        runtime.close()


def test_worker_health_declares_manager_gpu_and_each_model_component():
    agent = ModelWorkerAgent(Config(), bus=FakeBus())

    components = agent.health_components()

    assert {
        "manager",
        "manager_loop",
        "scheduler",
        "operations",
        "gpu_runtime",
        "model.vlm",
        "model.stt",
        "model.local_chat",
        "model.tts",
        "model.embedding",
    } <= components.keys()


def _embedding_worker():
    config = Config(
        vlm={"enabled": False},
        stt={"enabled": False},
        local_brain={"enabled": False},
        tts={"enabled": False},
        memory={"vector_enabled": True, "embedding_provider": "hashing", "embedding_dimension": 384},
        models={"gpu_max_concurrency": 1},
    )
    bus = FakeBus()
    runtime = assemble_model_worker(config, bus)
    return runtime, bus.services["model/embed"]


def test_embedding_skips_expired_requests_before_loading():
    runtime, (embed, lane) = _embedding_worker()
    try:
        assert lane == "embedding"
        with pytest.raises(InferenceDeadlineExceededError):
            embed({"texts": ["expired"], "deadline_monotonic_s": time.monotonic() - 1})
        assert runtime.manager.get_model_health("embedding")["runtime_state"] != "ready"
    finally:
        runtime.close()


@pytest.mark.e2e
def test_embedding_process_runs_while_shared_scheduler_is_blocked():
    runtime, (embed, _) = _embedding_worker()
    started = threading.Event()
    release = threading.Event()

    def busy():
        started.set()
        release.wait(12)
        return {}

    try:
        busy_future = runtime.scheduler.submit(busy, lane="interactive")
        assert started.wait(2)
        first = embed({"texts": ["test"]})
        assert len(first["vectors"][0]) == 384
        model = runtime.manager.load("embedding")
        pid = model.pid
        assert pid and pid != os.getpid()
        assert embed({"texts": ["test"]}) == first
        assert model.pid == pid
        runtime.manager.unload("embedding")
        assert model.pid is None
        assert embed({"texts": ["test"]}) == first
        assert model.pid and model.pid != pid
        assert not busy_future.done()
        assert runtime.scheduler.snapshot()["background_depth"] == 0
    finally:
        release.set()
        runtime.close()
    assert model.pid is None


@pytest.mark.parametrize(
    ("modules", "partial", "expected"),
    [(None, False, [False]), ("modules.json", False, [True]), ("modules.json", True, [True, False])],
)
def test_embedding_uses_cached_transformer_first(monkeypatch, modules, partial, expected):
    calls = []

    def load(model, *, local_files_only=False, **options):
        calls.append(local_files_only)
        if partial and local_files_only:
            raise OSError("missing weights")
        return model

    monkeypatch.setitem(
        sys.modules, "huggingface_hub",
        SimpleNamespace(try_to_load_from_cache=lambda *a, **kw: modules),
    )
    monkeypatch.setitem(
        sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=load)
    )
    assert _load_transformer("test/model", cache_folder=None, device="cpu") == "test/model"
    assert calls == expected
