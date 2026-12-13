import { Button } from "antd";
import { useEffect, useRef } from "react";
import type { ChatActions } from "../../state/hooks/useChat";
import { useAppStore } from "../../state/store";
import type { VoiceControl } from "../../state/hooks/useVoiceControl";
import { ChatInput } from "./ChatInput";
import { MessageBubble } from "./MessageBubble";
import { ThinkingIndicator } from "./ThinkingIndicator";

interface ChatPanelProps {
  onPet?: () => void;
  chat: ChatActions;
  voice: VoiceControl;
}

export function ChatPanel({ chat, voice, onPet }: ChatPanelProps) {
  const { sendMessage, cancel, desktopAnalysis } = chat;
  const messages = useAppStore((state) => state.messages);
  const assistantText = useAppStore((state) => state.assistantPreview?.text);
  const asrText = useAppStore((state) => state.asrPreview?.text);
  const pending = useAppStore((state) => state.pending);
  const sendLocked = useAppStore((state) => state.sendLocked);
  const chatHistoryLoading = useAppStore((state) => state.chatHistoryLoading);
  const chatWsState = useAppStore((state) => state.chatWsState);
  const requestMayBeQueued = useAppStore((state) => state.requestMayBeQueued);
  const error = useAppStore((state) => state.chatError);
  const consoleOpen = useAppStore((state) => state.consoleOpen);
  const toggleConsole = useAppStore((state) => state.toggleConsole);
  const listRef = useRef<HTMLDivElement>(null);
  let disabledReason: string | undefined;
  if (chatHistoryLoading) disabledReason = "正在加载聊天记录，输入内容会保留";
  else if (sendLocked) disabledReason = "等待当前请求结束…";
  else if (chatWsState !== "open") disabledReason = "对话通道连接中，输入内容会保留";

  useEffect(() => {
    listRef.current?.scrollTo({
      top: listRef.current.scrollHeight,
      behavior: assistantText || asrText ? "auto" : "smooth",
    });
  }, [messages, pending, assistantText, asrText, desktopAnalysis.busy, desktopAnalysis.canResume]);

  return (
    <main className="chat-panel">
      <header className="chat-header">
        <div className="brand">
          <div className="brand-mark">Y</div>
          <div>
            <div className="brand-title">Yuki</div>
            <div className="brand-subtitle">桌面陪伴助手</div>
          </div>
        </div>
        {onPet && <Button style={{ marginLeft: "auto" }} onClick={onPet}>桌宠</Button>}
        <Button
          type="text"
          onClick={toggleConsole}
          aria-expanded={consoleOpen}
          aria-controls="runtime-panel"
        >
          状态
        </Button>
      </header>
      <div className="message-list" ref={listRef}>
        <div className="message-list-inner">
          {messages.length === 0 && !asrText ? (
            <div className="empty-chat">
              <h1>晚上好。</h1>
              <p>我在这里。可以聊聊你正在看的内容，也可以只是说说今天发生了什么。</p>
            </div>
          ) : (
            messages.map((message) => <MessageBubble key={message.id} message={message} />)
          )}
          {asrText && (
            <MessageBubble message={{ id: "asr-preview", role: "user", text: asrText, createdAt: 0 }} />
          )}
          {assistantText && (
            <MessageBubble message={{
              id: "assistant-preview", role: "assistant", text: assistantText, createdAt: 0,
            }} />
          )}
          {pending && (
            <ThinkingIndicator
              onCancel={cancel} mayBeQueued={requestMayBeQueued} streaming={Boolean(assistantText)}
            />
          )}
          {(desktopAnalysis.busy || desktopAnalysis.canResume || desktopAnalysis.error) && (
            <div className="thinking" role="status">
              <span>{desktopAnalysis.error || (desktopAnalysis.busy ? "正在分析桌面…" : "桌面分析已中断")}</span>
              {desktopAnalysis.canResume && (
                <Button size="small" disabled={pending} onClick={desktopAnalysis.resume}>继续分析</Button>
              )}
            </div>
          )}
        </div>
      </div>
      {error && <div className="chat-composer-inner chat-error">{error}</div>}
      <ChatInput
        disabled={chatHistoryLoading || sendLocked || chatWsState !== "open"}
        disabledReason={disabledReason}
        desktopDisabled={pending || desktopAnalysis.busy}
        desktopDisabledReason={desktopAnalysis.busy ? "正在分析桌面，输入内容会保留" : undefined}
        onSend={sendMessage}
        voiceStatus={voice.status}
        voicePending={voice.pending}
        voiceError={voice.error}
        onToggleVoice={() => void voice.toggleVoice()}
      />
    </main>
  );
}
