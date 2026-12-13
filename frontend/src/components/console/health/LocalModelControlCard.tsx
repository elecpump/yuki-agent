import { Card, Switch, Tag } from "antd";
import { useLocalModelControl } from "../../../state/hooks/useLocalModelControl";
import type { LocalModelState } from "../../../types/api";

const STATE_LABELS: Record<LocalModelState, string> = {
  unavailable: "不可用",
  disabled: "已关闭",
  enabling: "开启中",
  enabled: "已开启",
  disabling: "关闭中",
  recovering: "恢复中",
  failed: "操作失败",
};

const STATE_COLORS: Partial<Record<LocalModelState, string>> = {
  enabled: "success",
  enabling: "processing",
  disabling: "processing",
  recovering: "warning",
  failed: "error",
};

export function LocalModelControlCard() {
  const { status, loading, error, setEnabled } = useLocalModelControl();
  const state = status?.state;
  const transitioning = state === "enabling" || state === "disabling" || state === "recovering";
  let label = state ? STATE_LABELS[state] : "读取中";
  let color = state ? STATE_COLORS[state] : undefined;
  if (loading && !transitioning) {
    label = status ? "处理中" : "读取中";
    color = "processing";
  }
  if (error || status?.last_error) {
    label = status ? "操作失败" : "无法获取状态";
    color = "error";
  }

  return (
    <Card size="small">
      <div className="health-card-title">
        <span>本地对话模型</span>
        <span className="local-model-actions">
          <Tag bordered={false} color={color} role="status">
            {label}
          </Tag>
          <Switch
            aria-label="本地对话模型"
            checked={status?.enabled ?? false}
            disabled={loading || transitioning || !status?.available}
            onChange={(enabled) => void setEnabled(enabled)}
          />
        </span>
      </div>
      {status?.available && <div className="component-detail">仅本次运行</div>}
    </Card>
  );
}
