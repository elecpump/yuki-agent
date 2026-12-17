"""Lazy, single-owner embedding process. Only text and vectors cross the pipe."""

from __future__ import annotations

import multiprocessing as mp
import os
import threading
from contextlib import nullcontext
from multiprocessing.connection import Connection
from typing import TYPE_CHECKING

from yuki.startup import timed_stage

if TYPE_CHECKING:
    from yuki.config import MemoryConfig


def _load_transformer(model: str, *, cache_folder: str | None, device: str):
    from pathlib import Path

    from huggingface_hub import try_to_load_from_cache
    from sentence_transformers import SentenceTransformer

    options = {"cache_folder": cache_folder, "device": device}
    if not Path(model).is_dir():
        # Missing modules.json can silently switch pooling strategies in offline mode.
        modules = try_to_load_from_cache(model, "modules.json", cache_dir=cache_folder)
        if isinstance(modules, str):
            try:
                return SentenceTransformer(model, local_files_only=True, **options)
            except OSError:
                # Partial snapshot: let the normal loader fetch missing files.
                pass
    return SentenceTransformer(model, **options)


def _serve(pipe: Connection, provider_name: str, options: dict) -> None:
    os.environ.setdefault("OMP_NUM_THREADS", "2")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    from yuki.memory.embedding import default_embedding_registry

    with pipe:
        if provider_name == "sentence-transformers":
            options["sentence_transformer_factory"] = _load_transformer
        provider = default_embedding_registry.build(provider_name, **options)
        while True:
            try:
                texts = pipe.recv()
            except EOFError:
                return
            try:
                vectors = provider.embed(texts)
            except Exception as exc:
                # Avoid sending model inputs or arbitrary third-party exceptions across IPC.
                oom = "outofmemory" in type(exc).__name__.lower() or (
                    "cuda" in str(exc).lower() and "out of memory" in str(exc).lower()
                )
                pipe.send(("CUDA out of memory" if oom else type(exc).__name__, None))
                return
            pipe.send((None, vectors))


class EmbeddingProcess:
    def __init__(self, config: MemoryConfig) -> None:
        self._name = config.embedding_provider
        self._options = {
            "dimension": config.embedding_dimension,
            "model": config.embedding_model,
            "cache_dir": config.embedding_cache_dir,
            "device": config.embedding_device,
        }
        self._lock = threading.Lock()
        self._process = None
        self._pipe: Connection | None = None

    @property
    def pid(self) -> int | None:
        process = self._process
        return process.pid if process and process.is_alive() else None

    def health(self) -> dict:
        return {"isolated": True, "pid": self.pid}

    def cancel(self) -> None:
        # Drain timeout: interrupt a stuck load without waiting on the IPC lock.
        process = self._process
        if process is not None and process.is_alive():
            process.terminate()

    def _connect(self) -> Connection:
        if self._pipe is not None and self.pid is not None:
            return self._pipe
        self._stop()
        ctx = mp.get_context("spawn")
        parent, child = ctx.Pipe()
        process = ctx.Process(
            name="yuki-embedding", target=_serve,
            args=(child, self._name, self._options), daemon=True,
        )
        try:
            process.start()
        except BaseException:
            parent.close()
            raise
        finally:
            child.close()
        self._process, self._pipe = process, parent
        return parent

    def embed(self, texts: list[str]) -> list[list[float]]:
        with self._lock:
            cold = self.pid is None
            with timed_stage("embedding.first_batch") if cold else nullcontext():
                return self._request(texts)

    def _request(self, texts: list[str]) -> list[list[float]]:
        pipe = self._connect()
        try:
            pipe.send(texts)
            # Let an in-flight cold load finish even if the caller fell back to lexical.
            # A hung child must not occupy this responder indefinitely.
            if not pipe.poll(90):
                raise TimeoutError("embedding process unresponsive")
            error, vectors = pipe.recv()
            if error:
                raise RuntimeError(f"embedding failed: {error}")
            return vectors
        except Exception:
            self._stop()
            raise
    def unload(self) -> None:
        with self._lock:
            self._stop()

    def _stop(self) -> None:
        if self._pipe is not None:
            self._pipe.close()
            self._pipe = None
        process, self._process = self._process, None
        if process is not None:
            process.join(timeout=1)
            if process.is_alive():
                process.terminate()
                process.join(timeout=2)
            if not process.is_alive():
                process.close()
