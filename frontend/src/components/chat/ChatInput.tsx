import { Button, Tooltip } from "antd";
import { useRef, useState, type KeyboardEvent } from "react";
import type { ChatMode } from "../../api/ws/types";
import type { VoiceStatus } from "../../types/api";

interface ChatInputProps {
  disabled: boolean;
  disabledReason?: string;
  desktopDisabled?: boolean;
  desktopDisabledReason?: string;
  onSend: (text: string, mode?: ChatMode) => boolean | Promise<boolean>;
  voiceStatus: VoiceStatus | null;
  voicePending: boolean;
  voiceError: string | null;
  onToggleVoice: () => void;
}

function voiceHint(status: VoiceStatus | null): string | undefined {
  if (!status) return "正在连接语音服务…";
  if (!status.available) return "语音功能不可用";
  return {
    idle: undefined,
    listening: "正在聆听…",
    speaking: "正在聆听你的声音…",
    processing: "正在识别…",
    tts: "Yuki 正在说话…",
  }[status.state];
}

function voiceTooltip(status: VoiceStatus | null, error: string | null): string {
  if (!status?.available) {
    return error || (status ? "语音功能不可用" : "正在连接语音服务");
  }
  if (status.state === "tts") return "Yuki 正在说话";
  if (status.active) return "取消语音（Ctrl+Shift+Space）";
  return "开始语音（Ctrl+Shift+Space）";
}

function hotkeyHint(status: VoiceStatus | null): string | undefined {
  if (status?.hotkey?.registered === true) {
    return "全局热键已启用（Ctrl+Shift+Space）";
  }
  if (status?.hotkey?.registered === false) {
    return "全局热键不可用（被占用），请点击语音按钮";
  }
  return undefined;
}

export function ChatInput({
  disabled,
  disabledReason,
  desktopDisabled = disabled,
  desktopDisabledReason,
  onSend,
  voiceStatus,
  voicePending,
  voiceError,
  onToggleVoice,
}: ChatInputProps) {
  const [value, setValue] = useState("");
  const [desktopAnalysis, setDesktopAnalysis] = useState(false);
  const draftRevision = useRef(0);
  const sendDisabled = desktopAnalysis ? desktopDisabled : disabled;
  const voiceActive = Boolean(voiceStatus?.active);
  const voiceDisabled =
    voicePending || !voiceStatus?.available || voiceStatus.state === "tts";
  const voiceLabel = voiceActive ? "取消语音" : "开始语音";
  const voiceTooltipText = voiceTooltip(voiceStatus, voiceError);

  const send = () => {
    if (sendDisabled || !value.trim()) return;
    const submitted = value;
    const revision = draftRevision.current;
    const finish = (accepted: boolean) => {
      if (accepted && draftRevision.current === revision) {
        setValue("");
        setDesktopAnalysis(false);
      }
    };
    const sent = desktopAnalysis ? onSend(submitted, "desktop_analysis") : onSend(submitted);
    if (typeof sent === "boolean") finish(sent);
    else void sent.then(finish);
  };

  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      send();
    }
  };

  return (
    <div className="chat-composer">
      <div className="chat-composer-inner">
        <div className="composer-box">
          <textarea
            aria-label="给 Yuki 发消息"
            placeholder={desktopAnalysis ? "询问当前屏幕上的内容…" : "和 Yuki 说点什么…"}
            value={value}
            rows={1}
            onChange={(event) => {
              draftRevision.current += 1;
              setValue(event.target.value);
            }}
            onKeyDown={onKeyDown}
          />
          <Button
            type="text"
            className="desktop-analysis-button"
            aria-pressed={desktopAnalysis}
            title="结合当前屏幕和公开记忆进行云端分析"
            onClick={() => {
              draftRevision.current += 1;
              setDesktopAnalysis((selected) => !selected);
            }}
          >
            桌面分析
          </Button>
          <Tooltip title={voiceTooltipText}>
            <span>
              <Button
                type="text"
                className={`voice-button${voiceActive ? " active" : ""}`}
                aria-label={voiceLabel}
                aria-pressed={voiceActive}
                title={voiceTooltipText}
                disabled={voiceDisabled}
                loading={voicePending}
                onClick={onToggleVoice}
              >
                <span aria-hidden="true">🎙</span>
              </Button>
            </span>
          </Tooltip>
          <Button type="primary" disabled={sendDisabled || !value.trim()} onClick={send}>
            发送
          </Button>
        </div>
        <div className="composer-hint">
          {(desktopAnalysis ? desktopDisabledReason : disabledReason)
            || voiceError
            || (desktopAnalysis && "本条消息将结合当前屏幕和公开记忆进行云端分析")
            || voiceHint(voiceStatus)
            || hotkeyHint(voiceStatus)
            || "Enter 发送 · Shift + Enter 换行 · Ctrl + Shift + Space 语音"}
        </div>
      </div>
    </div>
  );
}
