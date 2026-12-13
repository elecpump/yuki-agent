import { isTauri } from "@tauri-apps/api/core";
import {
  currentMonitor, getCurrentWindow, LogicalSize, PhysicalPosition, PhysicalSize,
} from "@tauri-apps/api/window";

export type Mode = "full" | "pet" | "chat";

let saved: { size: PhysicalSize; position: PhysicalPosition; maximized: boolean } | undefined;

async function restore() {
  if (!saved) return;
  const win = getCurrentWindow();
  await win.setAlwaysOnTop(false);
  await win.setResizable(true);
  await win.setDecorations(true);
  await win.setShadow(true);
  await win.setMinSize(new LogicalSize(800, 600));
  await win.setSize(saved.size);
  await win.setPosition(saved.position);
  if (saved.maximized) await win.maximize();
  saved = undefined;
}

export async function changeWindow(mode: Mode) {
  if (!isTauri()) return;
  if (mode === "full") return restore();
  const win = getCurrentWindow();
  const area = (await currentMonitor())?.workArea;
  const scale = await win.scaleFactor();
  const pixels = (mode === "chat" ? new LogicalSize(320, 360) : new LogicalSize(178, 192))
    .toPhysical(scale);
  const size = new PhysicalSize(Math.round(pixels.width), Math.round(pixels.height));
  let right: number;
  let bottom: number;
  if (!saved) {
    const maximized = await win.isMaximized();
    if (maximized) await win.unmaximize();
    saved = { size: await win.innerSize(), position: await win.outerPosition(), maximized };
    right = area ? area.position.x + area.size.width - 32 * scale : saved.position.x + saved.size.width;
    bottom = area ? area.position.y + area.size.height - 32 * scale : saved.position.y + saved.size.height;
    await win.setMinSize(null);
    await win.setResizable(false);
    await win.setDecorations(false);
    await win.setShadow(false);
    await win.setAlwaysOnTop(true);
  } else {
    const pos = await win.outerPosition();
    const old = await win.outerSize();
    right = pos.x + old.width;
    bottom = pos.y + old.height;
  }
  if (area) {
    const { x, y } = area.position;
    right = Math.max(x + size.width, Math.min(x + area.size.width, right));
    bottom = Math.max(y + size.height, Math.min(y + area.size.height, bottom));
  }
  await win.setSize(size);
  await win.setPosition(new PhysicalPosition(Math.round(right - size.width), Math.round(bottom - size.height)));
}

export function dragPet() {
  if (isTauri()) void getCurrentWindow().startDragging();
}
