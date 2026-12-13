import { useEffect, useRef, useState } from "react";
import { Button, Popconfirm, Progress, Segmented, Space, Tag } from "antd";
import { voiceprint } from "../../api/rest";
import type { VoiceprintAction, VoiceprintLevel, VoiceprintStatus } from "../../api/rest";

const readings = [
  "今天早上出门的时候，阳光照在路边的树叶上，风吹过来很舒服。",
  "等我把手头的事情做完，我们一起听一首喜欢的歌，再聊聊今天的计划。",
  "如果周末天气好，我想去附近的公园散步，顺便带上相机拍几张照片。",
];

export function VoiceprintPanel() {
  const [state, setState] = useState<VoiceprintStatus>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const generation = useRef(0);
  const recording = useRef(false);
  const [retry, setRetry] = useState(0);

  async function run(action: VoiceprintAction, level?: VoiceprintLevel) {
    const id = ++generation.current;
    if (action !== "status") setBusy(true);
    if (action === "enroll" || action === "test") recording.current = true;
    try {
      const next = await voiceprint(action, level);
      if (id !== generation.current) return;
      recording.current = next.mode !== "idle";
      setRetry(0);
      setState(next);
      setError("");
    } catch (e) {
      if (id !== generation.current) return;
      if (action === "status") setRetry((count) => count + 1);
      setError(e instanceof Error && e.message !== "Failed to fetch"
        ? e.message : "暂时无法连接 Yuki 后端，请确认服务已启动。");
    } finally {
      if (id === generation.current) setBusy(false);
    }
  }

  useEffect(() => {
    void run("status");
    return () => {
      generation.current = -1;
      if (recording.current) void voiceprint("cancel").catch(() => {});
    };
  }, []);

  useEffect(() => {
    if (busy || (!retry && (!state || state.mode === "idle"))) return;
    // Only status reads are safe to repeat during supervisor startup.
    const timer = window.setTimeout(() => void run("status"), retry ? 1500 : 700);
    return () => window.clearTimeout(timer);
  }, [state, busy, retry]);

  const enrolling = state?.mode === "enroll";
  const testing = state?.mode === "test";
  return (
    <section className="voiceprint">
      {error && <div role="alert">{error} <Button size="small" onClick={() => void run("status")}>重试</Button></div>}
      {!state && !error && <p>正在读取本机声纹…</p>}
      {state && <>
        <div className="health-card-title">
          <strong>我的声纹</strong>
          <Tag color={state.broken ? "red" : state.enrolled ? "green" : "default"}>
            {state.broken ? "文件异常" : state.enrolled ? "已启用" : "未录入"}
          </Tag>
        </div>
        {state.mode === "idle" && <>
          <p>录入后，Yuki 会先核对说话人，再转写整句。验证期间不显示临时字幕。</p>
          {state.broken && <p role="alert">当前已阻止自动转写，请重新录入或删除损坏的声纹。</p>}
          {state.enrolled && <>
            <strong>匹配要求</strong>
            <Segmented<VoiceprintLevel> block disabled={busy} value={state.level}
              onChange={(value) => void run("level", value)}
              options={[{ label: "宽松", value: "relaxed" }, { label: "标准", value: "standard" }, { label: "严格", value: "strict" }]} />
            <p>越严格越容易拒绝其他人，也可能漏掉你的声音。当前阈值 {state.threshold.toFixed(2)}。</p>
          </>}
          <Space wrap>
            <Button disabled={busy} type="primary" onClick={() => void run("enroll")}>
              {state.enrolled ? "重新录入" : "开始录入"}
            </Button>
            {state.enrolled && <Button disabled={busy} onClick={() => void run("test")}>测试匹配</Button>}
            {(state.enrolled || state.broken) && <Popconfirm title="删除本机声纹？" description="删除后不再筛选说话人。"
              okText="删除" cancelText="取消" onConfirm={() => run("delete")}>
              <Button disabled={busy} type="text" danger>删除</Button>
            </Popconfirm>}
          </Space>
        </>}
        {enrolling && <>
          <strong>已采集 {state.count} / {state.required} 段</strong>
          <Progress percent={100 * state.count / state.required} showInfo={false} />
          {state.count < state.required ? <>
            <p>请在安静处朗读下方句子，持续 3 至 9 秒。读完停顿，等下一句出现。</p>
            <blockquote>{readings[state.count]}</blockquote>
          </> : <p>三段已采集。保存后启用新声纹，取消会保留原有设置。</p>}
        </>}
        {testing && <>
          <p>请说一句完整的话，停顿后查看匹配结果。可以连续测试。</p>
          <strong>相似度 {state.score?.toFixed(3) ?? "—"} · 阈值 {state.threshold.toFixed(2)}</strong>
          <Progress showInfo={false} percent={Math.max(0, (state.score ?? 0) * 100)}
            strokeColor={(state.score ?? 0) >= state.threshold ? "#43d9a3" : "#eeb868"} />
        </>}
        {state.message && <div role="status">{state.message}</div>}
        {(testing || enrolling) && <>
          <Space>
            {enrolling && <Button type="primary" disabled={busy || state.count !== state.required}
              onClick={() => void run("save")}>保存并启用</Button>}
            <Button disabled={busy} onClick={() => void run("cancel")}>{testing ? "结束测试" : "取消录入"}</Button>
          </Space>
          <p>此时语音不会进入聊天。离开页面或超过两分钟会取消操作。</p>
        </>}
        <p className="voiceprint-note">仅在本机保存声纹特征，不保存录音。声纹可能误判，无法防止录音回放。暂停监听后，按 Ctrl+Shift+Space 恢复可在 10 秒内跳过一次验证。</p>
      </>}
    </section>
  );
}
