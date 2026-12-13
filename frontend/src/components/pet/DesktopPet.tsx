import { useEffect, useRef, useState } from "react";
import { isTauri } from "@tauri-apps/api/core";
import { getCurrentWindow } from "@tauri-apps/api/window";
import type { ChatActions } from "../../state/hooks/useChat";
import { useAppStore } from "../../state/store";
import { dragPet, type Mode } from "./window";
import { SnowFox } from "./SnowFox";
import "./pet.css";

interface Props {
  chat: ChatActions;
  expanded: boolean;
  switchMode: (mode: Mode) => void;
}

export function DesktopPet({ chat, expanded, switchMode }: Props) {
  const [draft, setDraft] = useState("");
  const output = useRef<HTMLDivElement>(null);
  const online = useAppStore(s => s.chatWsState === "open");
  const locked = useAppStore(s => s.chatHistoryLoading || s.sendLocked);
  const pending = useAppStore(s => s.pending);
  const error = useAppStore(s => s.chatError);
  const preview = useAppStore(s => s.assistantPreview?.text || s.asrPreview?.text);
  const last = useAppStore(s => s.messages.at(-1));
  const listening = useAppStore(s => Boolean(s.asrPreview?.text));
  const loading = useAppStore(s => s.chatHistoryLoading);
  const seen = useRef(last?.id);
  const [gesture, setGesture] = useState("");
  useEffect(() => {
    const fresh = last && seen.current !== last.id;
    seen.current = last?.id;
    setGesture("");
    if (!online || loading || pending || listening || !fresh) return;
    if (last.gesture === "nod") setGesture("nod");
    else if (last.role === "assistant" && last.emotion === "joy") setGesture("celebrate");
    else if (last.role === "assistant" && /[?？]$/.test(last.text)) setGesture("curious");
    const timer = window.setTimeout(() => setGesture(""), 1100);
    return () => window.clearTimeout(timer);
  }, [last, online, loading, pending, listening]);

  const status = !online ? "连接中" : pending ? "思考中" : "聊一聊";
  const text = error || preview || (pending ? "让我想想…" :
    last?.role === "assistant" ? last.text : "我在呢，今天想聊点什么？");

  useEffect(() => {
    if (output.current) output.current.scrollTop = output.current.scrollHeight;
  }, [text, expanded]);

  return (
    <main className="pet" onKeyDown={e => {
      if (e.key === "Escape" && !e.nativeEvent.isComposing) switchMode(expanded ? "pet" : "full");
    }}>
      {expanded && (
        <section className="pet-card">
          <div role="log" ref={output}>{text}</div>
          <form onSubmit={async e => {
            e.preventDefault();
            const sent = draft.trim();
            if (sent && online && !locked && !pending && await chat.sendMessage(sent)) {
              setDraft(value => value === draft ? "" : value);
            }
          }}>
            <input autoFocus aria-label="给 Yuki 发消息" value={draft}
              placeholder={online ? "和 Yuki 说点什么…" : "等待连接…"}
              onChange={e => setDraft(e.target.value)} />
            {pending ? <button type="button" onClick={chat.cancel}>停止</button> :
              <button disabled={!online || locked || !draft.trim()}>发送</button>}
          </form>
        </section>
      )}
      <div className="pet-body">
        <div className="pet-art" data-gesture={online && listening ? "listening" : gesture} title="按住拖动 Yuki" onMouseDown={e => {
          if (e.button === 0) { e.preventDefault(); dragPet(); }
        }}>
          <SnowFox busy={pending} />
        </div>
        <nav>
          <button onClick={() => switchMode(expanded ? "pet" : "chat")} aria-expanded={expanded}>
            <i className={online ? "online" : ""} />{expanded ? "收起" : status}
          </button>
          <button aria-label="返回主窗口" title="返回主窗口" onClick={() => switchMode("full")}>↗</button>
          {isTauri() && <button aria-label="退出 Yuki" title="退出 Yuki"
            onClick={() => getCurrentWindow().close()}>×</button>}
        </nav>
      </div>
    </main>
  );
}
