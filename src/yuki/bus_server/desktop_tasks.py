from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Literal

from typing_extensions import TypedDict

from yuki.logger import get_logger

DesktopTaskStatus = Literal["pending", "running", "interrupted", "completed", "failed"]
logger = get_logger("yuki.gateway.desktop_tasks")


class DesktopTask(TypedDict):
    task_id: str
    status: DesktopTaskStatus
    result: dict | None
    error: str


class DesktopTasks:
    """Persist desktop requests independently of their LangGraph state."""

    def __init__(self, path: str | Path, execute: Callable[[str, str], dict]) -> None:
        self._path = Path(path)
        self._execute = execute
        self._lock = threading.Lock()
        self._initialized = False
        self._executor: ThreadPoolExecutor | None = None

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self._path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            yield conn

    def _initialize(self) -> None:
        if self._initialized:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS desktop_tasks (
                    task_id TEXT PRIMARY KEY,
                    text TEXT NOT NULL,
                    status TEXT NOT NULL
                        CHECK (status IN ('pending', 'running', 'interrupted', 'completed', 'failed')),
                    attempt INTEGER NOT NULL DEFAULT 1,
                    result TEXT,
                    error TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                UPDATE desktop_tasks SET status = 'interrupted', error = ?
                WHERE status IN ('pending', 'running')
                """,
                ("桌面分析已中断，可继续执行。",),
            )
        self._initialized = True

    def start(self) -> None:
        with self._lock:
            if self._path.is_file():
                self._initialize()

    def close(self) -> None:
        with self._lock:
            if self._executor is not None:
                self._executor.shutdown(wait=False, cancel_futures=True)
                self._executor = None
            self._initialized = False

    @staticmethod
    def _get_task(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM desktop_tasks WHERE task_id = ?", (task_id,)
        ).fetchone()

    @staticmethod
    def _snapshot(row: sqlite3.Row) -> DesktopTask:
        return {
            "task_id": row["task_id"],
            "status": row["status"],
            "result": json.loads(row["result"]) if row["result"] is not None else None,
            "error": row["error"],
        }

    def _submit(self, task_id: str, attempt: int, text: str) -> None:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="desktop-task")
        self._executor.submit(self._run, task_id, attempt, text)

    def create(self, text: str) -> DesktopTask:
        task_id = uuid.uuid4().hex
        with self._lock:
            self._initialize()
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO desktop_tasks(task_id, text, status) VALUES (?, ?, 'pending')",
                    (task_id, text),
                )
            self._submit(task_id, 1, text)
        return {"task_id": task_id, "status": "pending", "result": None, "error": ""}

    def get(self, task_id: str) -> DesktopTask | None:
        with self._lock:
            if not self._path.is_file():
                return None
            self._initialize()
            with self._connect() as conn:
                row = self._get_task(conn, task_id)
        return self._snapshot(row) if row is not None else None

    def resume(self, task_id: str) -> DesktopTask | None:
        with self._lock:
            if not self._path.is_file():
                return None
            self._initialize()
            with self._connect() as conn:
                queued = conn.execute(
                    """
                    UPDATE desktop_tasks
                    SET status = 'pending', attempt = attempt + 1, error = ''
                    WHERE task_id = ? AND status IN ('interrupted', 'failed')
                    """,
                    (task_id,),
                ).rowcount
                row = self._get_task(conn, task_id)
            if row is None:
                return None
            if queued:
                self._submit(task_id, row["attempt"], row["text"])
        return self._snapshot(row)

    def _run(self, task_id: str, attempt: int, text: str) -> None:
        with self._connect() as conn:
            claimed = conn.execute(
                """
                UPDATE desktop_tasks SET status = 'running'
                WHERE task_id = ? AND attempt = ? AND status = 'pending'
                """,
                (task_id, attempt),
            ).rowcount
        if not claimed:
            return
        result: str | None = None
        error = ""
        status = "failed"
        try:
            reply = self._execute(task_id, text)
            if reply.get("reason") in {"desktop_analysis_unavailable", "desktop_analysis_failed"}:
                error = reply["text"]
            else:
                result = json.dumps(reply, ensure_ascii=False)
                status = "completed"
        except Exception as exc:
            logger.exception("desktop task execution failed", task_id=task_id)
            error = str(exc) or "桌面分析执行失败，可继续执行。"
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE desktop_tasks SET status = ?, result = ?, error = ?
                WHERE task_id = ? AND attempt = ? AND status = 'running'
                """,
                (status, result, error, task_id, attempt),
            )
