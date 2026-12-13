import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { DesktopPet } from "../src/components/pet/DesktopPet";
import { useAppStore } from "../src/state/store";

const chat = {
  sendMessage: vi.fn(() => true),
  cancel: vi.fn(),
  desktopAnalysis: { error: null, busy: false, canResume: false, resume: vi.fn() },
};

afterEach(() => {
  cleanup();
  useAppStore.setState(useAppStore.getInitialState(), true);
  vi.clearAllMocks();
});

it("keeps a disconnected draft through collapse and sends it once connected", async () => {
  const switchMode = vi.fn();
  const pet = (expanded: boolean) =>
    <DesktopPet chat={chat} expanded={expanded} switchMode={switchMode} />;
  const view = render(pet(true));
  fireEvent.change(screen.getByRole("textbox"), { target: { value: " 你好 " } });
  expect(screen.getByText("发送")).toBeDisabled();
  fireEvent.click(screen.getByText("收起"));
  expect(switchMode).toHaveBeenCalledWith("pet");
  view.rerender(pet(false));
  act(() => useAppStore.setState({ chatWsState: "open", chatHistoryLoading: false }));
  view.rerender(pet(true));
  fireEvent.click(screen.getByText("发送"));
  expect(chat.sendMessage).toHaveBeenCalledWith("你好");
  await waitFor(() => expect(screen.getByRole("textbox")).toHaveValue(""));
});

it("shows the streamed reply and lets the user cancel or return", () => {
  useAppStore.setState({ pending: true, assistantPreview: { taskId: "1", text: "雪花" } });
  const switchMode = vi.fn();
  render(<DesktopPet chat={chat} expanded switchMode={switchMode} />);
  expect(screen.getByRole("log")).toHaveTextContent("雪花");
  fireEvent.click(screen.getByText("停止"));
  expect(chat.cancel).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByLabelText("返回主窗口"));
  expect(switchMode).toHaveBeenCalledWith("full");
});

it("nods once for a live gesture, resets on interruption and does not replay history", () => {
  const store = useAppStore;
  store.setState({ chatWsState: "open", chatHistoryLoading: false });
  const { container } = render(<DesktopPet chat={chat} expanded={false} switchMode={vi.fn()} />);
  const art = container.querySelector(".pet-art");
  act(() => store.getState().appendVoiceUserTurn(7, "我先回个消息", 1, "nod"));
  expect(art).toHaveAttribute("data-gesture", "nod");
  expect(store.getState().messages).toHaveLength(1);
  act(() => store.getState().appendVoiceReplyTurn(8, 7, "好耶", 2, "joy"));
  expect(art).toHaveAttribute("data-gesture", "celebrate");
  act(() => store.setState({ pending: true }));
  expect(art).toHaveAttribute("data-gesture", "");
  act(() => store.setState({ pending: false }));
  expect(art).toHaveAttribute("data-gesture", "");
});
