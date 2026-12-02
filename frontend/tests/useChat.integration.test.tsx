import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useChat } from "../src/state/hooks/useChat";
import {
  CHAT_HISTORY_LOAD_TIMEOUT_MS,
  DESKTOP_ANALYSIS_POLL_MS,
  DESKTOP_ANALYSIS_RETRY_MS,
} from "../src/config/runtime";
import { useAppStore } from "../src/state/store";
import { FakeWebSocket } from "./FakeWebSocket";

describe("useChat integration", () => {
  const sockets: FakeWebSocket[] = [];
  const desktopTaskKey = "yuki.desktopAnalysis.taskId";

  const jsonResponse = (value: unknown, status = 200) => new Response(JSON.stringify(value), {
    status, headers: { "Content-Type": "application/json" },
  });

  beforeEach(() => {
    vi.useFakeTimers();
    sockets.length = 0;
    localStorage.removeItem(desktopTaskKey);
    vi.stubGlobal(
      "WebSocket",
      class extends FakeWebSocket {
        constructor(url: string) {
          super(url);
          sockets.push(this);
        }
      },
    );
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(
      JSON.stringify({ turns: [] }),
      { status: 200, headers: { "Content-Type": "application/json" } },
    )));
    useAppStore.setState({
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
      chatWsState: "idle",
      chatLastMessageAt: null,
    });
  });

  afterEach(() => {
    cleanup();
    localStorage.removeItem(desktopTaskKey);
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("marks a pending request failed on disconnect without resending it", async () => {
    const { result } = renderHook(() => useChat());
    act(() => sockets[0]?.open());
    await act(async () => undefined);
    act(() => expect(result.current.sendMessage("你好")).toBe(true));
    expect(sockets[0]?.sent.map((payload) => JSON.parse(payload))).toEqual([
      { text: "你好", session_id: "desktop", stream: true },
    ]);

    act(() => sockets[0]?.close());
    await act(async () => vi.advanceTimersByTimeAsync(500));

    expect(sockets.flatMap((socket) => socket.sent)).toHaveLength(1);
    expect(useAppStore.getState().pending).toBe(false);
    expect(useAppStore.getState().chatError).toContain("结果无法恢复");
  });

  it("shows only a transient assistant preview until the authoritative final arrives", async () => {
    const { result } = renderHook(() => useChat());
    const websocket = sockets[0]!;
    act(() => websocket.open());
    await act(async () => undefined);
    act(() => expect(result.current.sendMessage("你好")).toBe(true));

    const delta = { type: "assistant_chunk", task_id: "stream", done: false };
    act(() => {
      websocket.message({ ...delta, text: "临时内容" });
      websocket.message({ ...delta, task_id: "wrong", text: "不相关" });
    });
    expect(useAppStore.getState()).toMatchObject({
      assistantPreview: { taskId: "stream", text: "临时内容" }, pending: true,
    });
    expect(useAppStore.getState().messages.map(({ text }) => text)).toEqual(["你好"]);

    act(() => {
      websocket.message({ ...delta, text: "", reset: true });
      websocket.message({ ...delta, text: "正在" });
      websocket.message({ ...delta, text: "回复" });
    });
    expect(useAppStore.getState().assistantPreview?.text).toBe("正在回复");

    act(() => {
      websocket.message({
        ...delta, done: true, status: "completed", text: "最终回复", user_turn_id: 1, turn_id: 2,
      });
      websocket.message({ ...delta, text: "迟到" });
    });
    expect(useAppStore.getState()).toMatchObject({ assistantPreview: null, pending: false });
    expect(useAppStore.getState().messages.map(({ text }) => text)).toEqual(["你好", "最终回复"]);
  });

  it("keeps ASR partials out of chat history and ignores a late partial after the final", () => {
    renderHook(() => useChat());
    const websocket = sockets[0]!;
    act(() => websocket.open());
    const partial = (text: string, ts: number) => ({
      type: "asr_partial", data: { session_id: 1, ts, text },
    });
    act(() => websocket.message(partial("还没说完", 5)));
    expect(useAppStore.getState().asrPreview?.text).toBe("还没说完");
    expect(useAppStore.getState().messages).toEqual([]);

    act(() => {
      websocket.message({
        type: "voice_turn",
        data: { kind: "user", turn_id: 1, reply_to_turn_id: null, text: "语音终稿", ts: 7 },
      });
      websocket.message(partial("晚到的部分", 6));
    });
    expect(useAppStore.getState().asrPreview?.text).toBe("");
    expect(useAppStore.getState().messages.map(({ text }) => text)).toEqual(["语音终稿"]);
    act(() => {
      websocket.message(partial("下一条", 8));
      websocket.message(partial("", 9));
    });
    expect(useAppStore.getState().asrPreview?.text).toBe("");
  });

  it("submits desktop analysis by REST and tracks it while the WebSocket is unavailable", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse({
        task_id: "desk-1", status: "pending", result: null, error: "",
      }, 202))
      .mockResolvedValueOnce(jsonResponse({
        task_id: "desk-1", status: "completed", error: "",
        result: { text: "按提示检查文件路径", user_turn_id: 11, agent_turn_id: 12 },
      }));
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(() => useChat());
    await act(async () => {
      expect(await result.current.sendMessage("看看这个报错", "desktop_analysis")).toBe(true);
    });
    expect(fetchMock).toHaveBeenNthCalledWith(
      1,
      expect.stringMatching(/\/api\/chat\/desktop-tasks$/),
      expect.objectContaining({ method: "POST", body: '{"text":"看看这个报错"}' }),
    );
    expect(sockets[0]?.sent).toEqual([]);
    expect(result.current.desktopAnalysis.busy).toBe(true);
    expect(localStorage.getItem(desktopTaskKey)).toBe("desk-1");

    await act(async () => vi.advanceTimersByTimeAsync(DESKTOP_ANALYSIS_POLL_MS));
    expect(result.current.desktopAnalysis.busy).toBe(false);
    expect(localStorage.getItem(desktopTaskKey)).toBeNull();
    expect(useAppStore.getState().messages.map(({ turnId, text }) => [turnId, text])).toEqual([
      [11, "看看这个报错"], [12, "按提示检查文件路径"],
    ]);
  });

  it("allows text during desktop analysis and merges replies in turn order", async () => {
    const now = Date.now();
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse({ turns: [] }))
      .mockResolvedValueOnce(jsonResponse({
        task_id: "desk-1", status: "pending", result: null, error: "",
      }, 202))
      .mockResolvedValueOnce(jsonResponse({
        task_id: "desk-1", status: "completed", error: "",
        result: {
          text: "桌面回复", ts: (now + 300) / 1000, user_turn_id: 10, agent_turn_id: 13,
        },
      }));
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(() => useChat());
    act(() => sockets[0]?.open());
    await act(async () => undefined);

    await act(async () => {
      expect(await result.current.sendMessage("看看屏幕", "desktop_analysis")).toBe(true);
      expect(await result.current.sendMessage("另一个桌面问题", "desktop_analysis")).toBe(false);
      await vi.advanceTimersByTimeAsync(100);
      expect(result.current.sendMessage("普通对话")).toBe(true);
    });
    expect(result.current.desktopAnalysis.busy).toBe(true);
    expect(sockets[0]?.sent.map((payload) => JSON.parse(payload))).toEqual([
      { text: "普通对话", session_id: "desktop", stream: true },
    ]);

    await act(async () => vi.advanceTimersByTimeAsync(DESKTOP_ANALYSIS_POLL_MS));
    expect(useAppStore.getState().pending).toBe(true);
    act(() => sockets[0]?.message({
      type: "assistant_chunk",
      task_id: "chat-1",
      text: "普通回复",
      ts: (now + 200) / 1000,
      user_turn_id: 11,
      turn_id: 12,
      done: true,
      status: "completed",
    }));

    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(result.current.desktopAnalysis.busy).toBe(false);
    expect(useAppStore.getState().messages.map(({ turnId, text }) => [turnId, text])).toEqual([
      [10, "看看屏幕"], [11, "普通对话"], [12, "普通回复"], [13, "桌面回复"],
    ]);
  });

  it("restores a completed desktop question during a pending text turn", async () => {
    localStorage.setItem(desktopTaskKey, "restored-task");
    const now = Date.now();
    let reads = 0;
    let historyLoads = 0;
    vi.stubGlobal("fetch", vi.fn().mockImplementation((url: string) => {
      if (url.includes("/api/history/turns")) {
        historyLoads += 1;
        return Promise.resolve(jsonResponse({ turns: historyLoads === 1 ? [] : [
          { id: 10, role: "user", source: "user_input", content: "恢复的问题", ts: (now - 10) / 1000 },
        ] }));
      }
      reads += 1;
      return Promise.resolve(jsonResponse(reads === 1 ? {
        task_id: "restored-task", status: "running", error: "", result: null,
      } : {
        task_id: "restored-task", status: "completed", error: "",
        result: { text: "恢复的回复", ts: (now + 500) / 1000, user_turn_id: 10, agent_turn_id: 12 },
      }));
    }));
    const { result } = renderHook(() => useChat());
    act(() => sockets[0]?.open());
    await act(async () => undefined);
    act(() => expect(result.current.sendMessage("普通对话")).toBe(true));
    await act(async () => vi.advanceTimersByTimeAsync(DESKTOP_ANALYSIS_POLL_MS));
    expect(useAppStore.getState().pending).toBe(true);
    expect(useAppStore.getState().messages.map(({ turnId, text }) => [turnId, text])).toEqual([
      [10, "恢复的问题"], [undefined, "普通对话"], [12, "恢复的回复"],
    ]);
  });

  it("offers to continue a saved interrupted task and merges the result with history", async () => {
    localStorage.setItem(desktopTaskKey, "kept-task");
    const fetchMock = vi.fn().mockImplementation((url: string, options?: RequestInit) => {
      if (url.endsWith("/resume")) {
        return Promise.resolve(jsonResponse({
          task_id: "kept-task", status: "pending", result: null, error: "",
        }, 202));
      }
      if (url.includes("/api/history/turns")) {
        return Promise.resolve(jsonResponse({ turns: [
          { id: 22, role: "agent", source: "agent_reply", content: "已存结果", ts: 22 },
          { id: 21, role: "user", source: "user_input", content: "旧问题", ts: 21 },
        ] }));
      }
      const resumed = fetchMock.mock.calls.some(([path]) => String(path).endsWith("/resume"));
      return Promise.resolve(jsonResponse(resumed ? {
        task_id: "kept-task", status: "completed", error: "",
        result: { text: "已存结果", ts: 22, user_turn_id: 21, agent_turn_id: 22 },
      } : {
        task_id: "kept-task", status: "interrupted", result: null, error: "任务中断",
      }, options?.method === "POST" ? 202 : 200));
    });
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(() => useChat());
    act(() => sockets[0]?.open());
    await act(async () => undefined);
    expect(result.current.desktopAnalysis.canResume).toBe(true);

    await act(async () => result.current.desktopAnalysis.resume());
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringMatching(/\/api\/chat\/desktop-tasks\/kept-task\/resume$/),
      expect.objectContaining({ method: "POST" }),
    );
    await act(async () => vi.advanceTimersByTimeAsync(DESKTOP_ANALYSIS_POLL_MS));
    expect(result.current.desktopAnalysis.canResume).toBe(false);
    expect(useAppStore.getState().messages.map(({ turnId, text }) => [turnId, text])).toEqual([
      [21, "旧问题"], [22, "已存结果"],
    ]);
  });

  it("keeps tracking a task through a Gateway outage and shows it as resumable on reconnect", async () => {
    localStorage.setItem(desktopTaskKey, "startup-task");
    const fetchMock = vi.fn()
      .mockRejectedValueOnce(new Error("Gateway stopped"))
      .mockResolvedValueOnce(jsonResponse({
        task_id: "startup-task", status: "interrupted", result: null, error: "任务中断",
      }));
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(() => useChat());
    await act(async () => undefined);
    expect(result.current.desktopAnalysis).toMatchObject({ busy: true, canResume: false });
    expect(result.current.desktopAnalysis.error).toContain("等待 Gateway");
    expect(localStorage.getItem(desktopTaskKey)).toBe("startup-task");

    await act(async () => vi.advanceTimersByTimeAsync(DESKTOP_ANALYSIS_RETRY_MS));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(result.current.desktopAnalysis).toMatchObject({ busy: false, canResume: true });
    expect(localStorage.getItem(desktopTaskKey)).toBe("startup-task");
  });

  it("restores the question of a completed task over REST without waiting for WebSocket history", async () => {
    localStorage.setItem(desktopTaskKey, "completed-task");
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse({
        task_id: "completed-task", status: "completed", error: "",
        result: { text: "上次分析", ts: 9, user_turn_id: 7, agent_turn_id: 8 },
      }))
      .mockResolvedValueOnce(jsonResponse({ turns: [
        { id: 8, role: "agent", source: "agent_reply", content: "上次分析", ts: 9 },
        { id: 7, role: "user", source: "user_input", content: "上次问题", ts: 8 },
      ] }));
    vi.stubGlobal("fetch", fetchMock);
    renderHook(() => useChat());
    await act(async () => undefined);

    expect(fetchMock).toHaveBeenNthCalledWith(
      2, expect.stringContaining("/api/history/turns"), expect.anything(),
    );
    expect(useAppStore.getState().messages.map((item) => item.text)).toEqual(["上次问题", "上次分析"]);
    expect(localStorage.getItem(desktopTaskKey)).toBeNull();
  });

  it("preserves the desktop draft on an older Gateway without falling back to WebSocket", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse({ detail: "Not Found" }, 404)));
    const { result } = renderHook(() => useChat());
    await act(async () => {
      expect(await result.current.sendMessage("需要桌面分析", "desktop_analysis")).toBe(false);
    });
    expect(result.current.desktopAnalysis.error).toContain("请更新后端");
    expect(sockets[0]?.sent).toEqual([]);
    expect(localStorage.getItem(desktopTaskKey)).toBeNull();
  });

  it("rebuilds the socket on cancel and isolates a late old reply", async () => {
    const { result } = renderHook(() => useChat());
    const oldSocket = sockets[0]!;
    act(() => oldSocket.open());
    await act(async () => undefined);
    act(() => result.current.sendMessage("慢请求"));
    act(() => oldSocket.message({
      type: "assistant_chunk", task_id: "late", text: "加载中", done: false,
    }));
    expect(useAppStore.getState().assistantPreview?.text).toBe("加载中");
    act(() => result.current.cancel());
    const newSocket = sockets[1]!;

    act(() => {
      oldSocket.message({
        type: "assistant_chunk",
        task_id: "late",
        text: "迟到回复",
        done: true,
        status: "completed",
      });
      newSocket.open();
    });

    expect(useAppStore.getState().messages.map((message) => message.text)).toEqual(["慢请求"]);
    expect(useAppStore.getState().assistantPreview).toBeNull();
    expect(useAppStore.getState().sendLocked).toBe(false);
    expect(sockets.flatMap((socket) => socket.sent)).toHaveLength(1);
  });

  it("appends live voice turns without entering the text request state", () => {
    renderHook(() => useChat());
    act(() => sockets[0]?.open());
    act(() => sockets[0]?.message({
      type: "voice_turn",
      data: {
        kind: "user",
        turn_id: 4,
        reply_to_turn_id: null,
        text: "语音输入",
        ts: 4,
      },
    }));

    expect(useAppStore.getState().messages[0]).toMatchObject({
      turnId: 4,
      role: "user",
      text: "语音输入",
    });
    expect(useAppStore.getState()).toMatchObject({ pending: false, sendLocked: false });
  });

  it("blocks text during history loading while receiving and deduplicating voice turns", async () => {
    let resolveHistory: (response: Response) => void = () => undefined;
    vi.stubGlobal("fetch", vi.fn().mockReturnValue(new Promise<Response>((resolve) => {
      resolveHistory = resolve;
    })));
    const { result } = renderHook(() => useChat());
    expect(sockets).toHaveLength(1);
    act(() => sockets[0]?.open());
    act(() => expect(result.current.sendMessage("正在输入")).toBe(false));
    expect(useAppStore.getState().pending).toBe(false);
    act(() => sockets[0]?.message({
      type: "voice_turn",
      data: { kind: "user", turn_id: 2, reply_to_turn_id: null, text: "实时语音", ts: 2 },
    }));

    await act(async () => {
      resolveHistory(new Response(JSON.stringify({
        turns: [
          { id: 2, role: "user", source: "user_input", content: "实时语音", ts: 2 },
          { id: 1, role: "user", source: "user_input", content: "历史消息", ts: 1 },
        ],
      }), { status: 200, headers: { "Content-Type": "application/json" } }));
      await Promise.resolve();
    });
    expect(useAppStore.getState().messages.map((message) => message.text)).toEqual([
      "历史消息", "实时语音",
    ]);
    act(() => expect(result.current.sendMessage("正在输入")).toBe(true));

    await act(async () => {
      sockets[0]?.message({
        type: "assistant_chunk",
        task_id: "current",
        text: "",
        error: "回复失败",
        done: true,
        status: "failed",
      });
      await Promise.resolve();
    });

    expect(useAppStore.getState().messages.map((message) => message.text)).toEqual([
      "历史消息",
      "实时语音",
      "正在输入",
      "回复失败",
    ]);
  });

  it("allows text chat when history loading fails", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("history unavailable")));
    const { result } = renderHook(() => useChat());
    act(() => sockets[0]?.open());
    await act(async () => undefined);

    act(() => expect(result.current.sendMessage("继续聊天")).toBe(true));
  });

  it("unlocks after a history timeout and ignores a late history response", async () => {
    let resolveHistory: (response: Response) => void = () => undefined;
    vi.stubGlobal("fetch", vi.fn().mockReturnValue(new Promise<Response>((resolve) => {
      resolveHistory = resolve;
    })));
    const { result } = renderHook(() => useChat());
    act(() => sockets[0]?.open());
    await act(async () => vi.advanceTimersByTimeAsync(CHAT_HISTORY_LOAD_TIMEOUT_MS));
    act(() => expect(result.current.sendMessage("新请求")).toBe(true));

    await act(async () => {
      resolveHistory(new Response(JSON.stringify({
        turns: [{ id: 1, role: "user", source: "user_input", content: "新请求", ts: 1 }],
      }), { status: 200, headers: { "Content-Type": "application/json" } }));
    });
    expect(useAppStore.getState().messages.map((message) => message.text)).toEqual(["新请求"]);
    expect(useAppStore.getState().chatHistoryLoading).toBe(false);
  });

  it("ignores a history response after unmount", async () => {
    let resolveHistory: (response: Response) => void = () => undefined;
    const fetchMock = vi.fn().mockReturnValue(new Promise<Response>((resolve) => {
      resolveHistory = resolve;
    }));
    vi.stubGlobal("fetch", fetchMock);
    const { unmount } = renderHook(() => useChat());
    act(() => sockets[0]?.open());
    unmount();

    expect(fetchMock.mock.calls[0]?.[1]?.signal.aborted).toBe(true);
    await act(async () => {
      resolveHistory(new Response(JSON.stringify({
        turns: [{ id: 1, role: "user", source: "user_input", content: "迟到历史", ts: 1 }],
      }), { status: 200, headers: { "Content-Type": "application/json" } }));
      vi.advanceTimersByTime(CHAT_HISTORY_LOAD_TIMEOUT_MS);
    });
    expect(useAppStore.getState().messages).toEqual([]);
    expect(sockets).toHaveLength(1);
  });
});
