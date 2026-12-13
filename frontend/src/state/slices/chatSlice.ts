import type { StateCreator } from "zustand";
import type { AsrPartialMessage, AssistantChunkMessage } from "../../api/ws/types";
import type { DesktopAnalysisResult, HistoryTurn } from "../../types/api";

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  text: string;
  createdAt: number;
  status?: string;
  reason?: string;
  emotion?: string | null;
  gesture?: "nod";
  turnId?: number;
  replyToTurnId?: number | null;
}

export interface ChatSlice {
  messages: ChatMessage[];
  pending: boolean;
  pendingUserId: string | null;
  assistantPreview: { taskId: string; text: string } | null;
  asrPreview: AsrPartialMessage["data"] | null;
  sendLocked: boolean;
  requestGeneration: number;
  ignoreGeneration: number | null;
  nextRequestMayQueue: boolean;
  requestMayBeQueued: boolean;
  chatError: string | null;
  chatHistoryLoading: boolean;
  setChatHistoryLoading: (loading: boolean) => void;
  beginRequest: (text: string) => number;
  receiveAssistant: (message: AssistantChunkMessage) => void;
  receiveAsrPartial: (partial: AsrPartialMessage["data"]) => void;
  clearAsrPartial: () => void;
  appendDesktopAnalysis: (
    taskId: string,
    result: DesktopAnalysisResult,
    question?: { text: string; createdAt: number },
  ) => void;
  cancelLocal: () => number | null;
  finishLocalCancel: () => void;
  failPendingOnDisconnect: () => void;
  appendVoiceUserTurn: (turnId: number, text: string, ts: number, gesture?: "nod") => void;
  appendVoiceReplyTurn: (
    turnId: number,
    replyToTurnId: number | null,
    text: string,
    ts: number,
    emotion?: string,
  ) => void;
  hydrateHistory: (turns: HistoryTurn[]) => void;
}

function messageId(): string {
  return globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random()}`;
}

function compareCreatedAt(left: ChatMessage, right: ChatMessage): number {
  return left.createdAt - right.createdAt;
}

export const createChatSlice: StateCreator<ChatSlice, [], [], ChatSlice> = (set, get) => ({
  messages: [],
  pending: false,
  pendingUserId: null,
  assistantPreview: null,
  asrPreview: null,
  sendLocked: false,
  requestGeneration: 0,
  ignoreGeneration: null,
  nextRequestMayQueue: false,
  requestMayBeQueued: false,
  chatError: null,
  chatHistoryLoading: false,
  setChatHistoryLoading: (loading) => set({ chatHistoryLoading: loading }),

  beginRequest: (text) => {
    const generation = get().requestGeneration + 1;
    const userId = messageId();
    set((state) => ({
      messages: [
        ...state.messages,
        { id: userId, role: "user", text, createdAt: Date.now() },
      ],
      pending: true,
      pendingUserId: userId,
      assistantPreview: null,
      sendLocked: true,
      requestGeneration: generation,
      ignoreGeneration: null,
      requestMayBeQueued: state.nextRequestMayQueue,
      nextRequestMayQueue: false,
      chatError: null,
    }));
    return generation;
  },

  receiveAssistant: (message) => {
    const state = get();
    if (!state.pending || state.ignoreGeneration !== null) return;
    const preview = state.assistantPreview;
    if (preview && message.task_id && preview.taskId !== message.task_id) return;
    if (message.done === false) {
      const previous = message.reset ? "" : preview?.text ?? "";
      set({ assistantPreview: { taskId: message.task_id, text: previous + message.text } });
      return;
    }
    const text = message.text.trim();
    set((state) => {
      let messages = state.messages;
      const submitted = messages.find((item) => item.id === state.pendingUserId);
      if (message.user_turn_id != null) {
        messages = messages.map((item) => item === submitted
          ? { ...item, turnId: message.user_turn_id ?? undefined }
          : item);
      }
      if (text || message.status === "failed") {
        const reply: ChatMessage = {
          id: message.turn_id != null ? `turn-${message.turn_id}` : messageId(),
          turnId: message.turn_id ?? undefined,
          replyToTurnId: message.user_turn_id ?? undefined,
          role: "assistant",
          text: text || message.error || "回复失败",
          createdAt: Math.max(message.ts ? message.ts * 1000 : Date.now(), submitted?.createdAt ?? 0),
          status: message.status,
          reason: message.reason,
          emotion: message.emotion,
        };
        messages = [...messages, reply].sort(compareCreatedAt);
      }
      return {
        messages,
        pending: false,
        pendingUserId: null,
        assistantPreview: null,
        sendLocked: false,
        requestMayBeQueued: false,
        chatError: message.status === "failed" ? message.error || "回复失败" : null,
      };
    });
  },

  receiveAsrPartial: (partial) => {
    if (typeof partial?.text !== "string" || !Number.isFinite(partial.ts)) return;
    set(({ asrPreview }) => {
      if (asrPreview && (partial.ts < asrPreview.ts || (
        partial.ts === asrPreview.ts && !asrPreview.text && partial.text
      ))) return {};
      return { asrPreview: partial };
    });
  },

  clearAsrPartial: () => set({ asrPreview: null }),

  appendDesktopAnalysis: (taskId, result, question) => set((state) => {
    const userTurnId = result.user_turn_id;
    const replyTurnId = result.agent_turn_id;
    const userId = userTurnId != null ? `turn-${userTurnId}` : `desktop-user-${taskId}`;
    const replyId = replyTurnId != null ? `turn-${replyTurnId}` : `desktop-reply-${taskId}`;
    const messages = [...state.messages];

    if (question && !messages.some((item) => item.id === userId || (
      userTurnId != null && item.turnId === userTurnId
    ))) {
      messages.push({
        id: userId,
        role: "user",
        text: question.text,
        createdAt: question.createdAt,
        turnId: userTurnId ?? undefined,
      });
    }
    if (result.text.trim() && !messages.some((item) => item.id === replyId || (
      replyTurnId != null && item.turnId === replyTurnId
    ))) {
      messages.push({
        id: replyId,
        role: "assistant",
        text: result.text.trim(),
        createdAt: result.ts != null ? result.ts * 1000 : Date.now(),
        turnId: replyTurnId ?? undefined,
        replyToTurnId: userTurnId ?? undefined,
        reason: result.reason,
        emotion: result.emotion,
      });
    }
    return { messages: messages.sort(compareCreatedAt) };
  }),

  cancelLocal: () => {
    const state = get();
    if (!state.pending) return null;
    set({
      pending: false,
      pendingUserId: null,
      assistantPreview: null,
      sendLocked: true,
      ignoreGeneration: state.requestGeneration,
      nextRequestMayQueue: true,
      requestMayBeQueued: false,
      chatError: null,
    });
    return state.requestGeneration;
  },

  finishLocalCancel: () => set({ sendLocked: false, ignoreGeneration: null }),

  failPendingOnDisconnect: () => {
    if (!get().pending) return;
    set({
      pending: false,
      pendingUserId: null,
      assistantPreview: null,
      sendLocked: true,
      requestMayBeQueued: false,
      chatError: "连接中断，回复可能已执行但结果无法恢复。连接恢复后可手动重试。",
    });
  },

  appendVoiceUserTurn: (turnId, text, ts, gesture) => set((state) => ({
    asrPreview: state.asrPreview && state.asrPreview.ts > ts
      ? state.asrPreview
      : { text: "", session_id: null, ts },
    messages: state.messages.some((message) => message.turnId === turnId)
      ? state.messages
      : [
          ...state.messages,
          { id: `turn-${turnId}`, turnId, role: "user", text, gesture, createdAt: ts * 1000 },
        ],
  })),

  appendVoiceReplyTurn: (turnId, replyToTurnId, text, ts, emotion) => {
    set((state) => ({
      messages: state.messages.some((message) => message.turnId === turnId)
        ? state.messages
        : [
            ...state.messages,
            {
              id: `turn-${turnId}`,
              turnId,
              replyToTurnId,
              emotion,
              role: "assistant",
              text,
              createdAt: ts * 1000,
            },
          ],
    }));
  },

  hydrateHistory: (turns) => set((state) => {
    if (state.pending) return {};
    const historyMessages: ChatMessage[] = [...turns].reverse().map((turn) => ({
      id: `turn-${turn.id}`,
      turnId: turn.id,
      role: turn.role === "agent" ? "assistant" : "user",
      text: turn.content,
      createdAt: turn.ts * 1000,
    }));
    const historyIds = new Set(historyMessages.map((message) => message.turnId));
    const liveOnly = state.messages.filter((message) => !historyIds.has(message.turnId));
    return {
      messages: [...historyMessages, ...liveOnly].sort(compareCreatedAt),
    };
  }),
});
