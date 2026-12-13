import type {
  DesktopAnalysisTask,
  HealthSnapshot,
  HistoryTurn,
  LocalModelAcceptedOperation,
  LocalModelOperation,
  LocalModelStatus,
  VoiceStatus,
} from "../types/api";
import { requestJson } from "./client";

export function getHealth(signal?: AbortSignal): Promise<HealthSnapshot> {
  return requestJson<HealthSnapshot>("/api/health", { signal });
}

export function getLocalModelStatus(signal?: AbortSignal): Promise<LocalModelStatus> {
  return requestJson<LocalModelStatus>("/api/local-model", { signal });
}

export function setLocalModelEnabled(
  enabled: boolean,
  idempotencyKey: string,
  signal?: AbortSignal,
): Promise<LocalModelAcceptedOperation> {
  return requestJson<LocalModelAcceptedOperation>("/api/local-model", {
    method: "PUT",
    body: JSON.stringify({ enabled, idempotency_key: idempotencyKey }),
    signal,
  });
}

export function getLocalModelOperation(
  operationId: string,
  signal?: AbortSignal,
): Promise<LocalModelOperation> {
  return requestJson<LocalModelOperation>(
    `/api/local-model/operations/${encodeURIComponent(operationId)}`,
    { signal },
  );
}

export function getVoiceStatus(signal?: AbortSignal): Promise<VoiceStatus> {
  return requestJson<VoiceStatus>("/api/voice", { signal });
}

export function startVoiceListening(signal?: AbortSignal): Promise<VoiceStatus> {
  return requestJson<VoiceStatus>("/api/voice/listen", { method: "POST", signal });
}

export function cancelVoiceListening(signal?: AbortSignal): Promise<VoiceStatus> {
  return requestJson<VoiceStatus>("/api/voice/listen", { method: "DELETE", signal });
}

export function getHistoryTurns(
  limit = 50,
  signal?: AbortSignal,
): Promise<{ turns: HistoryTurn[] }> {
  return requestJson<{ turns: HistoryTurn[] }>(`/api/history/turns?limit=${limit}`, { signal });
}

const desktopTasksPath = "/api/chat/desktop-tasks";

export function startDesktopAnalysis(
  text: string,
  signal?: AbortSignal,
): Promise<DesktopAnalysisTask> {
  return requestJson<DesktopAnalysisTask>(desktopTasksPath, {
    method: "POST",
    body: JSON.stringify({ text }),
    signal,
  });
}

export function getDesktopAnalysis(taskId: string, signal?: AbortSignal): Promise<DesktopAnalysisTask> {
  return requestJson<DesktopAnalysisTask>(`${desktopTasksPath}/${encodeURIComponent(taskId)}`, { signal });
}

export function resumeDesktopAnalysis(taskId: string, signal?: AbortSignal): Promise<DesktopAnalysisTask> {
  return requestJson<DesktopAnalysisTask>(
    `${desktopTasksPath}/${encodeURIComponent(taskId)}/resume`,
    { method: "POST", signal },
  );
}

export type VoiceprintLevel = "relaxed" | "standard" | "strict";
export type VoiceprintAction = "status" | "enroll" | "test" | "save" | "cancel" | "level" | "delete";
export interface VoiceprintStatus {
  enrolled: boolean;
  broken: boolean;
  mode: "idle" | "enroll" | "test";
  count: number;
  required: number;
  level: VoiceprintLevel;
  score: number | null;
  threshold: number;
  message: string;
}

export function voiceprint(action: VoiceprintAction, level?: VoiceprintLevel) {
  return requestJson<VoiceprintStatus>("/api/voice/voiceprint", {
    method: "POST",
    body: JSON.stringify({ action, level }),
  });
}
