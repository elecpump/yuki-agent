import { useCallback, useEffect } from "react";
import { getHistoryTurns } from "../../api/rest";
import { connections } from "../../api/ws/channels";
import type {
  AsrPartialMessage, AssistantChunkMessage, ChatMode, VoiceTurnMessage,
} from "../../api/ws/types";
import { CHAT_HISTORY_LOAD_TIMEOUT_MS } from "../../config/runtime";
import { useAppStore } from "../store";
import { useDesktopAnalysis } from "./useDesktopAnalysis";

export interface ChatActions {
  sendMessage: (text: string, mode?: ChatMode) => boolean | Promise<boolean>;
  cancel: () => void;
  desktopAnalysis: Pick<ReturnType<typeof useDesktopAnalysis>, "busy" | "error" | "canResume" | "resume">;
}

export function useChat(): ChatActions {
  const { submit, ...desktopAnalysis } = useDesktopAnalysis();
  useEffect(() => {
    let active = true;
    let historyStarted = false;
    let historyTimer: ReturnType<typeof setTimeout> | undefined;
    const controller = new AbortController();
    useAppStore.getState().setChatHistoryLoading(true);

    const loadHistory = () => {
      if (historyStarted) return;
      historyStarted = true;
      historyTimer = setTimeout(() => {
        controller.abort();
        if (active) useAppStore.getState().setChatHistoryLoading(false);
      }, CHAT_HISTORY_LOAD_TIMEOUT_MS);
      void getHistoryTurns(50, controller.signal)
        .then(({ turns }) => {
          if (active && !controller.signal.aborted && Array.isArray(turns)) {
            useAppStore.getState().hydrateHistory(turns);
          }
        })
        .catch(() => undefined)
        .finally(() => {
          clearTimeout(historyTimer);
          if (active) useAppStore.getState().setChatHistoryLoading(false);
        });
    };

    const removeMessage = connections.onMessage(({ channel, message }) => {
      if (channel !== "chat") return;
      const state = useAppStore.getState();
      state.markChannelMessage("chat");
      if (message.type === "assistant_chunk") {
        state.receiveAssistant(message as AssistantChunkMessage);
      } else if (message.type === "asr_partial") {
        state.receiveAsrPartial((message as AsrPartialMessage).data);
      } else if (message.type === "voice_turn") {
        const turn = (message as VoiceTurnMessage).data;
        if (turn.kind === "user") {
          state.appendVoiceUserTurn(turn.turn_id, turn.text, turn.ts, turn.gesture);
        } else {
          state.appendVoiceReplyTurn(
            turn.turn_id,
            turn.reply_to_turn_id,
            turn.text,
            turn.ts,
            turn.emotion,
          );
        }
      }
    });
    const removeState = connections.onState(({ channel, state }) => {
      if (channel !== "chat") return;
      const store = useAppStore.getState();
      store.setChannelState("chat", state);
      if (state === "open") loadHistory();
      if (state === "reconnecting" || state === "closed") {
        store.failPendingOnDisconnect();
        store.clearAsrPartial();
      }
      if (state === "open" && store.ignoreGeneration !== null) store.finishLocalCancel();
      if (state === "open" && !store.pending && store.ignoreGeneration === null) {
        useAppStore.setState({ sendLocked: false });
      }
    });
    connections.connect("chat");
    return () => {
      active = false;
      clearTimeout(historyTimer);
      controller.abort();
      useAppStore.getState().failPendingOnDisconnect();
      useAppStore.getState().clearAsrPartial();
      useAppStore.getState().setChatHistoryLoading(false);
      removeMessage();
      removeState();
      connections.disconnect("chat");
    };
  }, []);

  const sendMessage = useCallback((rawText: string, mode?: ChatMode) => {
    const text = rawText.trim();
    const state = useAppStore.getState();
    if (!text) return false;
    if (mode === "desktop_analysis") return state.pending ? false : submit(text);
    if (state.chatHistoryLoading || state.sendLocked
      || connections.state("chat") !== "open") return false;
    state.beginRequest(text);
    const sent = connections.send("chat", { text, session_id: "desktop", stream: true });
    if (!sent) state.failPendingOnDisconnect();
    return sent;
  }, [submit]);

  const cancel = useCallback(() => {
    const cancelled = useAppStore.getState().cancelLocal();
    if (cancelled !== null) connections.restart("chat");
  }, []);

  return { sendMessage, cancel, desktopAnalysis };
}
