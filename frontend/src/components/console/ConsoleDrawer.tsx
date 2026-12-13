import { useState } from "react";
import { VoiceprintPanel } from "./VoiceprintPanel";
import { Button } from "antd";
import { useAppStore } from "../../state/store";
import { HealthPanel } from "./health/HealthPanel";

export function ConsoleDrawer() {
  const [voiceprint, setVoiceprint] = useState(false);
  const open = useAppStore((state) => state.consoleOpen);
  const toggle = useAppStore((state) => state.toggleConsole);
  return (
    <aside
      id="runtime-panel"
      className={`console-drawer${open ? "" : " closed"}`}
      aria-labelledby="runtime-panel-title"
      aria-hidden={!open}
    >
      <div className="console-header">
        <strong id="runtime-panel-title">{voiceprint ? "声纹管理" : "运行状态"}</strong>
        <Button type="link" onClick={() => setVoiceprint(!voiceprint)}>
          {voiceprint ? "返回运行状态" : "声纹管理"}
        </Button>
        <Button type="text" onClick={toggle}>收起</Button>
      </div>
      <div className="console-content">{voiceprint ? open && <VoiceprintPanel /> : <HealthPanel />}</div>
    </aside>
  );
}
