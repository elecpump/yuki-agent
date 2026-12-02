import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ChatInput } from "../src/components/chat/ChatInput";

afterEach(cleanup);

describe("ChatInput", () => {
  it("keeps draft text editable while the chat channel is unavailable", () => {
    const onSend = vi.fn(() => true);
    render(
      <ChatInput
        disabled
        disabledReason="对话通道连接中，输入内容会保留"
        onSend={onSend}
        voiceStatus={{ available: true, state: "idle", session_id: null, active: false, hotkey: null }}
        voicePending={false}
        voiceError={null}
        onToggleVoice={vi.fn()}
      />,
    );

    const input = screen.getByLabelText("给 Yuki 发消息");
    fireEvent.change(input, { target: { value: "先写下来" } });
    fireEvent.keyDown(input, { key: "Enter" });

    expect(input).toHaveValue("先写下来");
    expect(screen.getByRole("button", { name: "发 送" })).toBeDisabled();
    expect(screen.getByText("对话通道连接中，输入内容会保留")).toBeInTheDocument();
    expect(onSend).not.toHaveBeenCalled();
  });

  it("uses desktop analysis for one successfully submitted message", () => {
    const onSend = vi.fn().mockReturnValueOnce(false).mockReturnValue(true);
    render(
      <ChatInput
        disabled={false}
        onSend={onSend}
        voiceStatus={null}
        voicePending={false}
        voiceError={null}
        onToggleVoice={vi.fn()}
      />,
    );

    const input = screen.getByLabelText("给 Yuki 发消息");
    const mode = screen.getByRole("button", { name: "桌面分析" });
    expect(mode).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(mode);
    expect(mode).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText("本条消息将结合当前屏幕和公开记忆进行云端分析")).toBeVisible();
    fireEvent.change(input, { target: { value: "这个报错之前出现过吗？" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onSend).toHaveBeenNthCalledWith(1, "这个报错之前出现过吗？", "desktop_analysis");
    expect(input).toHaveValue("这个报错之前出现过吗？");
    expect(mode).toHaveAttribute("aria-pressed", "true");

    fireEvent.click(screen.getByRole("button", { name: "发 送" }));
    expect(onSend).toHaveBeenNthCalledWith(2, "这个报错之前出现过吗？", "desktop_analysis");
    expect(input).toHaveValue("");
    expect(mode).toHaveAttribute("aria-pressed", "false");

    fireEvent.change(input, { target: { value: "谢谢" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onSend).toHaveBeenNthCalledWith(3, "谢谢");
  });

  it("keeps the desktop question and mode if REST task creation fails", async () => {
    const onSend = vi.fn().mockResolvedValueOnce(false).mockResolvedValue(true);
    render(
      <ChatInput
        disabled
        desktopDisabled={false}
        disabledReason="对话通道连接中，输入内容会保留"
        onSend={onSend}
        voiceStatus={null}
        voicePending={false}
        voiceError={null}
        onToggleVoice={vi.fn()}
      />,
    );
    const input = screen.getByLabelText("给 Yuki 发消息");
    const toggle = screen.getByRole("button", { name: "桌面分析" });
    fireEvent.click(toggle);
    fireEvent.change(input, { target: { value: "检查页面" } });

    await act(async () => fireEvent.keyDown(input, { key: "Enter" }));
    expect(input).toHaveValue("检查页面");
    expect(toggle).toHaveAttribute("aria-pressed", "true");

    await act(async () => fireEvent.keyDown(input, { key: "Enter" }));
    expect(input).toHaveValue("");
    expect(toggle).toHaveAttribute("aria-pressed", "false");
  });

  it("keeps a new regular draft when an earlier desktop submission is accepted", async () => {
    let acceptDesktop: (accepted: boolean) => void = () => undefined;
    const onSend = vi.fn().mockReturnValueOnce(new Promise<boolean>((resolve) => {
      acceptDesktop = resolve;
    })).mockReturnValue(true);
    render(
      <ChatInput
        disabled={false}
        onSend={onSend}
        voiceStatus={null}
        voicePending={false}
        voiceError={null}
        onToggleVoice={vi.fn()}
      />,
    );
    const input = screen.getByLabelText("给 Yuki 发消息");
    const toggle = screen.getByRole("button", { name: "桌面分析" });
    fireEvent.click(toggle);
    fireEvent.change(input, { target: { value: "看看这个问题" } });
    fireEvent.keyDown(input, { key: "Enter" });

    fireEvent.click(toggle);
    await act(async () => acceptDesktop(true));
    expect(input).toHaveValue("看看这个问题");
    expect(toggle).toHaveAttribute("aria-pressed", "false");

    fireEvent.keyDown(input, { key: "Enter" });
    expect(onSend).toHaveBeenLastCalledWith("看看这个问题");
    expect(input).toHaveValue("");
  });

  it("starts voice input without depending on the chat channel", () => {
    const onToggleVoice = vi.fn();
    render(
      <ChatInput
        disabled
        disabledReason="对话通道连接中，输入内容会保留"
        onSend={vi.fn(() => false)}
        voiceStatus={{ available: true, state: "idle", session_id: null, active: false, hotkey: null }}
        voicePending={false}
        voiceError={null}
        onToggleVoice={onToggleVoice}
      />,
    );

    const voiceButton = screen.getByRole("button", { name: "开始语音" });
    expect(voiceButton).toBeEnabled();
    expect(voiceButton).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(voiceButton);
    expect(onToggleVoice).toHaveBeenCalledOnce();
  });

  it("offers cancellation while the backend voice session is active", () => {
    render(
      <ChatInput
        disabled={false}
        onSend={vi.fn(() => false)}
        voiceStatus={{ available: true, state: "speaking", session_id: 3, active: true, hotkey: null }}
        voicePending={false}
        voiceError={null}
        onToggleVoice={vi.fn()}
      />,
    );

    const voiceButton = screen.getByRole("button", { name: "取消语音" });
    expect(voiceButton).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText("正在聆听你的声音…")).toBeInTheDocument();
  });

  it("disables voice control while Yuki is speaking", () => {
    render(
      <ChatInput
        disabled={false}
        onSend={vi.fn(() => false)}
        voiceStatus={{ available: true, state: "tts", session_id: null, active: false, hotkey: null }}
        voicePending={false}
        voiceError={null}
        onToggleVoice={vi.fn()}
      />,
    );

    expect(screen.getByRole("button", { name: "开始语音" })).toBeDisabled();
    expect(screen.getByText("Yuki 正在说话…")).toBeInTheDocument();
  });

  it("explains why voice control is unavailable", () => {
    render(
      <ChatInput
        disabled={false}
        onSend={vi.fn(() => false)}
        voiceStatus={{ available: false, state: "idle", session_id: null, active: false, hotkey: null }}
        voicePending={false}
        voiceError={null}
        onToggleVoice={vi.fn()}
      />,
    );

    const voiceButton = screen.getByRole("button", { name: "开始语音" });
    expect(voiceButton).toBeDisabled();
    expect(voiceButton).toHaveAttribute("title", "语音功能不可用");
  });

  it("shows whether the global hotkey is active or using the window fallback", () => {
    const props = {
      disabled: false,
      onSend: vi.fn(() => false),
      voicePending: false,
      voiceError: null,
      onToggleVoice: vi.fn(),
    };
    const { rerender } = render(
      <ChatInput
        {...props}
        voiceStatus={{
          available: true,
          state: "idle",
          session_id: null,
          active: false,
          hotkey: { registered: true, error: "" },
        }}
      />,
    );
    expect(screen.getByText("全局热键已启用（Ctrl+Shift+Space）")).toBeInTheDocument();

    rerender(
      <ChatInput
        {...props}
        voiceStatus={{
          available: true,
          state: "idle",
          session_id: null,
          active: false,
          hotkey: { registered: false, error: "shortcut occupied" },
        }}
      />,
    );
    expect(
      screen.getByText("全局热键不可用（被占用），请点击语音按钮"),
    ).toBeInTheDocument();
  });
});
