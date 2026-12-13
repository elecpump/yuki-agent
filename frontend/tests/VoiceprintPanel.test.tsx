import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { VoiceprintPanel } from "../src/components/console/VoiceprintPanel";

const idle = {
  enrolled: false, mode: "idle", required: 3, count: 0, level: "standard", threshold: 0.4,
  score: null, message: "", broken: false,
};

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("requires confirmation to save three samples and offers live verification", async () => {
  const api = vi.fn()
    .mockResolvedValueOnce(Response.json(idle))
    .mockResolvedValueOnce(Response.json({ ...idle, mode: "enroll", count: 3 }))
    .mockResolvedValueOnce(Response.json({ ...idle, enrolled: true }))
    .mockResolvedValueOnce(Response.json({ ...idle, enrolled: true, mode: "test", score: 0.78 }))
    .mockResolvedValue(Response.json({ ...idle, enrolled: true }));
  vi.stubGlobal("fetch", api);
  const panel = render(<VoiceprintPanel />);
  fireEvent.click(await screen.findByText("开始录入"));
  fireEvent.click(await screen.findByText("保存并启用"));
  fireEvent.click(await screen.findByText("测试匹配"));
  expect(await screen.findByText(/0.780/)).toBeTruthy();
  panel.unmount();
  await waitFor(() => expect(api.mock.calls.map(([, init]) => JSON.parse(init.body).action))
    .toEqual(["status", "enroll", "save", "test", "cancel"]));
});

it("keeps save disabled during enrollment", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json({ ...idle, mode: "enroll" }))
    .mockResolvedValue(Response.json(idle)));
  render(<VoiceprintPanel />);
  expect((await screen.findByText("保存并启用")).closest("button")?.disabled).toBe(true);
});

it("recovers when the gateway becomes available after the panel opens", async () => {
  vi.stubGlobal("fetch", vi.fn()
    .mockRejectedValueOnce(new TypeError("Failed to fetch"))
    .mockResolvedValue(Response.json(idle)));
  render(<VoiceprintPanel />);
  await screen.findByRole("alert");
  expect(await screen.findByText("开始录入", {}, { timeout: 3000 })).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
});
