import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { HealthPanel } from "../src/components/console/health/HealthPanel";
import { useAppStore } from "../src/state/store";

describe("HealthPanel", () => {
  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(Response.json({
      available: true,
      enabled: true,
      target_enabled: true,
      state: "enabled",
      runtime_state: "ready",
      loaded: true,
      active_calls: 2,
      operation: null,
      last_error: "",
    }))));
    useAppStore.setState({
      processes: {},
      localModelStatus: null,
      localModelError: null,
      gateway: { healthy: true, process: "gateway", started: true, ts: 1 },
      restReachable: true,
      chatWsState: "open",
      statusWsState: "open",
      statusLastMessageAt: null,
      hub: {
        healthy: true,
        process: "bus_server",
        pid: 42,
        components: {
          proxy: { ok: true, last_forwarded_s: 1, nested: { lane: "control" } },
        },
      },
    });
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("renders hub components with hierarchical detail rows", () => {
    const { container } = render(<HealthPanel />);
    fireEvent.click(screen.getByRole("button", { name: /运行详情/ }));
    fireEvent.click(screen.getByText("1 个 Hub 组件"));

    const text = container.textContent || "";
    expect(text).toContain("proxy");
    expect(text).toContain("last_forwarded_s");
    expect(text).toContain("nested"); // 嵌套对象渲染为分组标题
    expect(text).toContain("lane");
    expect(text).toContain("control");
    expect(text).not.toContain('{"lane":"control"}'); // 不再整体 JSON 序列化
    expect(text).toContain("PID 42");
  });

  it("keeps diagnostics folded while surfacing basic controls and an issue indicator", async () => {
    useAppStore.setState({
      processes: {
        yuki: {
          process: "yuki",
          healthy: true,
          fresh: false,
          last_seen_age_s: 0,
          components: {},
        },
      },
    });

    render(<HealthPanel />);

    expect(screen.getByText("已连接")).toBeInTheDocument();
    expect(await screen.findByText("已开启")).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: "本地对话模型" })).toBeInTheDocument();
    expect(screen.getByText("有异常")).toBeInTheDocument();
    expect(screen.queryByText("Gateway")).not.toBeInTheDocument();
    expect(screen.queryByText("Bus Hub")).not.toBeInTheDocument();
    expect(screen.queryByText("心跳过期")).not.toBeInTheDocument();
    expect(screen.queryByText(/活跃调用/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByText("运行详情"));
    expect(screen.getByText("Gateway")).toBeInTheDocument();
    expect(screen.getByText("心跳过期")).toBeInTheDocument();
    expect(screen.getByText(/活跃调用：2/)).toBeInTheDocument();
  });
});
