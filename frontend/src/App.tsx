import { useEffect, useRef, useState } from "react";
import { invoke, isTauri } from "@tauri-apps/api/core";
import { message } from "antd";
import { ChatPanel } from "./components/chat/ChatPanel";
import { ConsoleDrawer } from "./components/console/ConsoleDrawer";
import { DesktopPet } from "./components/pet/DesktopPet";
import { changeWindow, type Mode } from "./components/pet/window";
import { useChat } from "./state/hooks/useChat";
import { useHealthStream } from "./state/hooks/useHealthStream";
import { useVoiceControl } from "./state/hooks/useVoiceControl";

export default function App() {
  useHealthStream();
  const chat = useChat();
  const voice = useVoiceControl();
  const [mode, setMode] = useState<Mode>("full");
  const changing = useRef(false);
  const pet = mode !== "full";

  useEffect(() => {
    document.documentElement.classList.toggle("pet-mode", pet);
    return () => document.documentElement.classList.remove("pet-mode");
  }, [pet]);

  useEffect(() => {
    if (!isTauri()) return;
    let active = true;
    void invoke<boolean>("start_in_pet_mode").then(start => {
      if (active && start) void switchMode("pet");
    });
    return () => { active = false; };
  }, []);

  async function switchMode(next: Mode) {
    if (changing.current) return;
    changing.current = true;
    try {
      await changeWindow(next);
      setMode(next);
    } catch (error) {
      console.error(error);
      void message.error("窗口切换失败，请重试");
      await changeWindow("full");
      setMode("full");
    } finally {
      changing.current = false;
    }
  }

  return (
    <>
      <div className="app-shell" style={pet ? { display: "none" } : undefined}>
        <ChatPanel chat={chat} voice={voice} onPet={() => switchMode("pet")} />
        <ConsoleDrawer />
      </div>
      {pet && <DesktopPet chat={chat} expanded={mode === "chat"} switchMode={switchMode} />}
    </>
  );
}
