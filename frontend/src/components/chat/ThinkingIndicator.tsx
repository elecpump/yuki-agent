import { Button } from "antd";

interface ThinkingIndicatorProps {
  onCancel: () => void;
  mayBeQueued: boolean;
  streaming?: boolean;
}

export function ThinkingIndicator({ onCancel, mayBeQueued, streaming = false }: ThinkingIndicatorProps) {
  const label = streaming
    ? "Yuki 正在回复"
    : mayBeQueued ? "正在等待上一请求结束，然后继续思考" : "Yuki 正在思考";
  return (
    <div className="thinking" role="status">
      <div className="thinking-dots" aria-hidden="true">
        <span />
        <span />
        <span />
      </div>
      <span>{label}</span>
      <Button size="small" danger type="text" onClick={onCancel}>
        取消
      </Button>
    </div>
  );
}
