import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError } from "../../api/client";
import {
  getDesktopAnalysis,
  getHistoryTurns,
  resumeDesktopAnalysis,
  startDesktopAnalysis,
} from "../../api/rest";
import {
  DESKTOP_ANALYSIS_POLL_MS,
  DESKTOP_ANALYSIS_REQUEST_TIMEOUT_MS,
  DESKTOP_ANALYSIS_RETRY_MS,
} from "../../config/runtime";
import type { DesktopAnalysisTask } from "../../types/api";
import { useAppStore } from "../store";

const taskStorageKey = "yuki.desktopAnalysis.taskId";
const taskStatuses = new Set(["pending", "running", "interrupted", "completed", "failed"]);

type LoadTask = (signal: AbortSignal) => Promise<DesktopAnalysisTask>;
type Operation = "create" | "resume" | "observe";
type Tracking = { controller: AbortController; timer?: ReturnType<typeof setTimeout> };
type Question = { taskId: string; text: string; createdAt: number };

function readTaskId(): string | null {
  try {
    return localStorage.getItem(taskStorageKey);
  } catch {
    return null;
  }
}

function saveTaskId(taskId: string | null) {
  try {
    if (taskId) localStorage.setItem(taskStorageKey, taskId);
    else localStorage.removeItem(taskStorageKey);
  } catch {
    // The current window can still track the task when browser storage is unavailable.
  }
}

function messageForError(error: unknown): string {
  return error instanceof Error ? error.message : "无法连接桌面分析服务";
}

export function useDesktopAnalysis() {
  const active = useRef<Tracking | null>(null);
  const taskId = useRef<string | null>(null);
  const question = useRef<Question | undefined>(undefined);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState<DesktopAnalysisTask["status"] | null>(null);
  const [error, setError] = useState<string | null>(null);

  const track = useCallback(async (load: LoadTask, operation: Operation, text?: string) => {
    if (active.current) return false;
    const tracking: Tracking = { controller: new AbortController() };
    active.current = tracking;
    setBusy(true);
    setError(null);
    const createdAt = Date.now();

    const stop = () => {
      active.current = null;
      setBusy(false);
    };

    const schedule = (id: string, delay: number) => {
      tracking.timer = setTimeout(
        () => void read((signal) => getDesktopAnalysis(id, signal), "observe"),
        delay,
      );
    };

    const read = async (step: LoadTask, kind: Operation): Promise<boolean> => {
      const request = new AbortController();
      const abortRequest = () => request.abort();
      const timeout = setTimeout(abortRequest, DESKTOP_ANALYSIS_REQUEST_TIMEOUT_MS);
      tracking.controller.signal.addEventListener("abort", abortRequest, { once: true });
      try {
        const task = await step(request.signal);
        if (active.current !== tracking) return false;
        if (!task.task_id || !taskStatuses.has(task.status)
          || (kind !== "create" && task.task_id !== taskId.current)) {
          throw new Error("桌面分析服务返回了无效任务");
        }
        if (kind === "create" && text !== undefined) {
          question.current = { taskId: task.task_id, text, createdAt };
        }
        taskId.current = task.task_id;
        saveTaskId(task.task_id);
        setStatus(task.status);
        setError(task.error || null);

        if (task.status === "pending" || task.status === "running") {
          schedule(task.task_id, DESKTOP_ANALYSIS_POLL_MS);
        } else {
          if (task.status === "completed") {
            let submitted = question.current?.taskId === task.task_id ? question.current : undefined;
            if (task.result) {
              const userTurnId = task.result.user_turn_id;
              if (!submitted && userTurnId != null && !useAppStore.getState().messages.some(
                (message) => message.turnId === userTurnId,
              )) {
                const history = await getHistoryTurns(50, request.signal).catch(() => null);
                if (active.current !== tracking) return false;
                if (Array.isArray(history?.turns)) {
                  useAppStore.getState().hydrateHistory(history.turns);
                  const turn = history.turns.find((item) => item.id === userTurnId);
                  if (turn) {
                    submitted = {
                      taskId: task.task_id, text: turn.content, createdAt: turn.ts * 1000,
                    };
                  }
                }
              }
              useAppStore.getState().appendDesktopAnalysis(task.task_id, task.result, submitted);
            }
            taskId.current = null;
            question.current = undefined;
            saveTaskId(null);
          }
          stop();
        }
        return true;
      } catch (failure) {
        if (active.current !== tracking) return false;
        const httpStatus = failure instanceof ApiError ? failure.status : undefined;
        if (httpStatus === 404 && kind !== "create") {
          taskId.current = null;
          question.current = undefined;
          saveTaskId(null);
          setStatus(null);
          setError("找不到上次的桌面分析任务。");
        } else if (kind === "create" && [404, 405, 501].includes(httpStatus ?? 0)) {
          setError("当前 Gateway 不支持可恢复的桌面分析，请更新后端。");
        } else if (taskId.current && kind !== "create" && (
          httpStatus === undefined || httpStatus >= 500
        )) {
          setError("等待 Gateway 恢复连接…");
          schedule(taskId.current, DESKTOP_ANALYSIS_RETRY_MS);
          return false;
        } else {
          setError(messageForError(failure));
        }
        stop();
        return false;
      } finally {
        clearTimeout(timeout);
        tracking.controller.signal.removeEventListener("abort", abortRequest);
      }
    };

    return read(load, operation);
  }, []);

  useEffect(() => {
    const saved = readTaskId();
    if (saved) {
      taskId.current = saved;
      void track((signal) => getDesktopAnalysis(saved, signal), "observe");
    }
    return () => {
      const tracking = active.current;
      if (!tracking) return;
      active.current = null;
      tracking.controller.abort();
      clearTimeout(tracking.timer);
    };
  }, [track]);

  const submit = useCallback((text: string) => track(
    (signal) => startDesktopAnalysis(text, signal), "create", text,
  ), [track]);

  const canResume = !busy && (status === "interrupted" || status === "failed");
  const resume = useCallback(() => {
    const id = taskId.current;
    if (id && canResume && !useAppStore.getState().pending) {
      void track((signal) => resumeDesktopAnalysis(id, signal), "resume");
    }
  }, [canResume, track]);

  return { busy, error, canResume, submit, resume };
}
