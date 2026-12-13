import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LocalModelControlCard } from "../src/components/console/health/LocalModelControlCard";
import { useAppStore } from "../src/state/store";

describe("LocalModelControlCard", () => {
  beforeEach(() => {
    useAppStore.setState({
      localModelStatus: null,
      localModelLoading: false,
      localModelOperationId: null,
      localModelError: null,
    });
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("explains and disables control when local chat is not configured", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            available: false,
            enabled: false,
            target_enabled: false,
            state: "unavailable",
            runtime_state: "disabled",
            loaded: false,
            active_calls: 0,
            operation: null,
            last_error: "",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      ),
    );

    render(<LocalModelControlCard />);

    expect(await screen.findByText("不可用")).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: "本地对话模型" })).toBeDisabled();
    expect(screen.queryByText("仅本次运行")).not.toBeInTheDocument();
  });

  it("announces an unreadable status without showing the technical error", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("local model socket disconnected")));

    render(<LocalModelControlCard />);

    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("无法获取状态"));
    expect(screen.getByRole("switch", { name: "本地对话模型" })).toBeDisabled();
    expect(screen.queryByText("local model socket disconnected")).not.toBeInTheDocument();
  });

  it("locks an enabled switch as soon as a disable operation is submitted", async () => {
    let acceptOperation!: (response: Response) => void;
    const pendingOperation = new Promise<Response>((resolve) => {
      acceptOperation = resolve;
    });
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            available: true,
            enabled: true,
            target_enabled: true,
            state: "enabled",
            runtime_state: "ready",
            loaded: true,
            active_calls: 0,
            operation: null,
            last_error: "",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockReturnValueOnce(pendingOperation);
    vi.stubGlobal("fetch", fetchMock);
    vi.stubGlobal("crypto", { randomUUID: () => "disable-request" });

    render(<LocalModelControlCard />);
    const control = await screen.findByRole("switch", { name: "本地对话模型" });
    await waitFor(() => expect(control).toBeChecked());
    expect(screen.getByText("仅本次运行")).toBeInTheDocument();
    expect(screen.queryByText(/模型驻留|活跃调用/)).not.toBeInTheDocument();

    fireEvent.click(control);
    await waitFor(() => expect(control).toBeDisabled());
    expect(screen.getByRole("status")).toHaveTextContent("处理中");
    expect(fetchMock.mock.calls[1]?.[1]).toMatchObject({
      method: "PUT",
      body: JSON.stringify({ enabled: false, idempotency_key: "disable-request" }),
    });

    acceptOperation(
      new Response(
        JSON.stringify({ operation_id: "op-disable", accepted: true, target_enabled: false }),
        { status: 202, headers: { "Content-Type": "application/json" } },
      ),
    );
  });
});
