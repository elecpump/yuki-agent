# Yuki Agent

Windows 上的纯语音陪伴 agent（开发中）。面向浏览/阅读场景的感知与陪伴。

## 架构

运行时采用“单主进程 + 模型进程”双进程架构。主进程内使用内存事件/服务调用，
ZeroMQ 只保留在模型调用、健康探活和外部兼容边界：

```
supervisor                    进程生命周期管理：独立探活、退避和重启
├── yuki                      主进程（python -m yuki.app）
│   ├── LocalRuntimeBus       perception / cognition / interaction 的进程内通信
│   ├── BusHub + 兼容桥       跨进程及旧 wire 契约
│   ├── perception            屏幕、文本、音频、唤醒词
│   ├── cognition             VAD、决策、记忆、上下文、云桥
│   ├── interaction           热键、TTS 播放控制
│   └── Gateway（可选）       内嵌 HTTP/WS 服务
└── model_worker              VLM / STT / 本地脑 / TTS
    └── yuki-embedding        向量检索和索引，按需启动
                              模型生命周期、显存准入和异步管理操作
```

核心模块：
- `src/yuki/app` — 主进程装配与统一生命周期
- `src/yuki/runtime_bus.py` — 进程内事件总线和服务注册表
- `src/yuki/model_worker`、`src/yuki/model_client.py` — 模型进程及边界客户端
- `src/yuki/bus_server`、`src/yuki/bus_bridge.py` — 边界总线、兼容桥和 Gateway
- `src/yuki/perception` — 屏幕/音频/文本采集
- `src/yuki/cognition` — 语音识别、屏幕理解、决策、记忆
- `src/yuki/interaction` — 对话触发与输出
- `src/yuki/memory`、`src/yuki/recorder`、`src/yuki/supervisor`、`src/yuki/health`

### ASR 全链路

`音频采集(20ms帧)` → `唤醒词检测(openWakeWord)` → `VAD(FSMN-VAD)` →
`STT(SenseVoice-Small)` → 结果发布 `event/perception/user_utterance`。
识别会话带状态机（idle/listening/speaking/processing）：唤醒后无语音超时回落、
一轮回复后进入续听窗口、过期 STT 结果丢弃。唤醒词与桌面 Gateway 均默认关闭。

#### 常驻监听

在 `config.yaml` 的 `stt` 下设置 `continuous_listening: true`，重启后自动进入监听。示例配置默认关闭。
WebRTC VAD 对 20 毫秒音频帧做初筛，最近 5 帧中至少 3 帧有人声时，连同最近 300 毫秒的音频交给 FSMN-VAD。
通过确认的语音由本机 SenseVoice 转写。等待新对话时不显示临时转写，只有匹配称呼或请求开头的句子才发布为用户发言，例如“Yuki，今天几号？”或“帮我看看这个窗口”。

Yuki 播放语音时暂停识别并清空音频缓存。正常回复后可在 `wake_word.listen_window_s`（默认 5 秒）内直接接话。
点击聊天框的语音按钮可暂停或恢复识别，手动恢复后可在 `wake_word.listen_timeout_s`（默认 10 秒）内直接说话。
暂停期间采集设备仍打开，常驻识别不保留这段音频供下次回放。要在下次启动时保持手动模式，将 `continuous_listening` 改回 `false`。

筛选依据是转写文本，无法区分说话人或排除外放的音视频。接话期间的其他人声也可能进入聊天。进入聊天的发言沿用现有模型路由、云端和记忆配置。

#### 声纹管理

安装语音识别和合成依赖，确认 `tts.cosyvoice_model_dir` 中有 `campplus.onnx`。即使切换到其他合成引擎，声纹仍使用这个文件。
打开桌面端的「运行状态 → 声纹管理」，点击「开始录入」，在安静环境逐句朗读三段提示，等下一句出现再继续。每段有效人声至少 3 秒，建议 5–8 秒。点击「保存并启用」后才替换旧声纹。录入或测试期间不提交聊天，取消、关闭面板、TTS 打断或两分钟超时会丢弃未保存的样本。

CAM++ 在 CPU 上提取 192 维特征。单个本机用户的平均特征和匹配档位保存在 `data/voiceprint/profile.json`，该文件未加密，请勿分享。声纹功能不保存原始录音。删除后恢复普通语音监听。
「测试匹配」按句显示余弦相似度。宽松、标准、严格的初始阈值分别为 0.30、0.40、0.50，分值不代表概率。可按本人和其他人的测试结果调整档位。

启用声纹后关闭临时字幕。整句验证通过才会转写，短于 0.6 秒或提取失败的语音会被过滤。
默认仍判断称呼和请求。设置 `stt.respond_to_verified_speech: true` 后，每次声纹匹配的发言（包括闲聊）都可直接进入对话，可能写入记忆或发给云端。删除声纹后恢复默认筛选。
`/api/voice` 的 `last_result` 返回最近一次识别结果的原因和时间，不含录音和转写内容。
若本人被误拒，先暂停监听，再按全局快捷键 `Ctrl+Shift+Space` 恢复，10 秒内下一句可跳过声纹检查。声纹仅用于减少误触发，不能防止录音回放或声音克隆，不应用于授权敏感操作。

#### 屏幕采集

切换外部窗口或滚动后，Yuki 等待内容稳定（`perception.dwell_s` 默认 2 秒，最短 300 毫秒），截取一张图后结束 Windows 采集会话。连续滚动或快速切窗会重新计时。后台文字识别和视觉分析复用该图，主动请求屏幕信息时可获取新图。滚轮通过异步 Windows 消息检测，翻页键以 50 毫秒间隔采样。

### 认知决策与路由

用户发言由本地路由模型统一判断：1.7B 门卫一次推理同时输出 `route` / `crisis` /
`emotion` / `polarity` 四个信号，判断不依赖预设关键词：

- `crisis`：自伤/自杀等危机表达 → 强制走云端关怀路径，云端不可用时回退静态兜底话术
- 显式偏好、工具调用、多步推理 → 云端 L2 Agent 循环
- 简单闲聊/情感回应 → 本地模型直接回复
- `emotion` 驱动 TTS 语气；`polarity` 调节主动发言冷却（负向反馈自动降低发言频率）

模型输出缺失或非法时按中性值降级，路由失败统一回退云端。

## 安装

```bash
pip install -e ".[dev,windows]"   # 标准开发环境
pip install -e ".[ml]"            # 追加 VLM/STT 模型推理依赖
pip install -e ".[ocr,omniparser]" # 追加 CPU OCR 和 OmniParser 控件检测
pip install -e ".[asr]"           # 追加唤醒词检测（openWakeWord）
pip install -e ".[tts]"           # 追加默认语音合成（CosyVoice 3）
pip install -e ".[desktop]"       # 追加 HTTP/WS Gateway（FastAPI/uvicorn）
pip install -e ".[langgraph]"     # 追加云端文本对话的 LangGraph 试点后端
```

桌面前端还需要 Node.js 20+；构建 Tauri 安装包需要 Rust stable 和 Windows WebView2
开发环境。纯浏览器开发不依赖 Rust。React 19 通过
`@ant-design/v5-patch-for-react-19` 兼容 Ant Design v5。

### 桌面读屏

Yuki 优先通过浏览器 DOM 和 Windows UI Automation 读取文字。设置 `text.ocr_enabled: true`
后，CPU 版 PaddleOCR 可从截图提取文字。首次 OCR 可能需要下载和初始化模型。

OmniParser 用微软的 `icon_detect_v3` 检测可交互区域。为它安装上述依赖，并将
[官方 TorchScript 权重](https://huggingface.co/microsoft/OmniParser-v2.0/resolve/f55d0750e5b94db2125ef0b45b0fa4a85ddc59b4/icon_detect_v3/model.pt)
保存到 `checkpoints/omniparser/icon_detect_v3/model.pt`。设置 `omniparser.enabled: true`
后，桌面分析会在布局类问题或缺少文字时读取检测框，`screen.elements` 工具也可返回原始坐标、
置信度和帧信息。

使用 NVIDIA GPU 时，设置 `omniparser.device: cuda` 和 `omniparser.warmup: true`。
这需要带 CUDA 支持的 PyTorch 和匹配的 torchvision。预热在后台运行，期间控件检测会返回暂不可用。

VLM 默认关闭。图片或图表等语义问题可启用 `vlm.enabled`，并通过 `vlm.model` 选择模型。后台深度理解由
`vlm.background_enabled` 控制，启动加载由 `models.policies.vlm.warmup` 控制。

## 运行

Windows 下，在仓库目录运行以下命令后台启动或关闭 Yuki Agent：

```powershell
.\yuki.cmd start
.\yuki.cmd stop
```

启动脚本优先使用仓库的 `.venv`，后台日志写入 `logs/yuki.log`。`stop` 会等待由该脚本
启动的 supervisor 关闭主进程和模型进程。需要在终端里看实时日志时，运行
`python -m yuki.supervisor`，按 `Ctrl+C` 退出。

```bash
cp config.example.yaml config.yaml   # 按需调整，环境变量 YUKI_<SECTION>_<FIELD> 可覆盖

python -m yuki.supervisor            # 推荐：启动 yuki + model_worker 并负责探活/重启
python -m yuki.app                   # 仅启动主进程（需要另行启动 model_worker）
python -m yuki.model_worker          # 仅启动模型进程
python -m yuki.memory list           # 记忆管理 CLI
python -m yuki.soul_cli list         # Soul 可恢复版本
```

启用唤醒词：`config.yaml` 中 `wake_word.enabled: true` 并配置 `model_path`（自训的
"yuki" onnx 模型）；启用桌面 Gateway：`gateway.enabled: true`（REST `:8765`）。

### 桌面前端

浏览器开发模式：

```bash
# 终端 A：config.yaml 中启用 gateway 后启动后端
python -m yuki.supervisor

# 终端 B
cd frontend
npm install
npm run dev
```

Tauri 开发模式默认只连接外部 supervisor，不自动启动后端：

```bash
cd frontend
npm run tauri dev
```

release 构建默认尝试自启动 supervisor。直接打开本仓库构建出的
`frontend/src-tauri/target/release/yuki-desktop.exe` 时，桌面端会使用构建时的仓库目录和
`.venv/Scripts/python.exe`。移动 exe 后需设置 `YUKI_WORKDIR` 指向包含 `config.yaml` 的绝对目录。
显式设置的 `YUKI_WORKDIR` 和 `YUKI_PYTHON` 优先。桌面端不打包 Python。

```powershell
$env:YUKI_WORKDIR = "D:\code\yuki-agent"
$env:YUKI_PYTHON = "D:\code\yuki-agent\.venv\Scripts\python.exe"
cd frontend
npm run tauri build
```

`YUKI_DESKTOP_LAUNCH_BACKEND=true|false` 可覆盖 dev（默认 false）和 release（默认
true）的自启动策略。若 8765 已有健康 Yuki Gateway，桌面端进入 external 模式，退出
时不会关闭它。旧 `config.yaml` 若显式设置 `gateway.cors_origins`，Windows release 需
包含 `http://tauri.localhost`。

Windows 自有后端退出会先尝试向 supervisor 进程组投递 `CTRL_BREAK`。实测表明
`AttachConsole`/`GenerateConsoleCtrlEvent` 返回成功并不保证目标已处理信号，因此桌面端
只等待 2 秒；未退出时使用 `taskkill /T /F` 清理自有进程树，再以根进程 kill 作为最终
兜底。外部 supervisor 不受该逻辑影响。

## 配置

复制 `config.example.yaml` 为 `config.yaml`。主要分区：`bus`、`runtime_bus`、`models`、`supervisor`、
`memory`、`vlm`、`cloud`、`wake_word`、`gateway`、`persona` 等。密钥走环境变量，
如 `YUKI_CLOUD_API_KEY`；不要提交本地 `data/`、`logs/`。

安装 LangGraph extra 并配置云端模型后，把 `config.yaml` 中 `agent_loop` 下的
`text_backend` 设为 `langgraph`，即可为经现有路由进入云端的文本对话启用试点。
也可把环境变量 `YUKI_AGENT_LOOP_TEXT_BACKEND` 设为 `langgraph`。
将后端设为 `native` 可切回默认实现。

普通语音和文字对话里，明确要求查看当前桌面或屏幕时，Yuki 会直接读取当前窗口证据，
无需切换到桌面分析模式。当前画面的问题不查询历史记忆。识别到的文字和布局可能发给云端分析。
如果只能获取窗口标题，Yuki 会说明这一限制。未开启视觉模型时，图像细节可能无法识别。

桌面端的普通文字对话会逐步显示回复。直接使用 `/ws/chat` 时可发送 `{"text": "你好", "stream": true}`，
累积 `done: false` 的 `assistant_chunk`，遇到 `reset: true` 清空草稿，并用 `done: true` 的消息作为终稿。
手动监听或接话期间显示临时转写，Thread 中只保存最终转写。`stt.partial_interval_ms` 控制字幕更新频率，设为 `0` 可关闭字幕。

桌面聊天里的「桌面分析」作用于下一条消息。切到要分析的应用窗口后回到 Yuki，
选择「桌面分析」并提问。它并行提取窗口文字并检索可发往云端的公开记忆，文字证据不足时补做视觉分析。
该模式需要启用云端模型和安装 `.[langgraph]`，可与 `text_backend: native` 一同使用。

可恢复的桌面任务将任务状态和有限长度的文字证据保存在 `agent_loop.desktop_checkpoint_path`
指定的 SQLite 文件中，默认位置为 `data/desktop_workflows.db`。任务中断后，桌面聊天会显示
「继续分析」。恢复会复用已完成的图步骤，并沿用原任务的对话轮次。

- `POST /api/chat/desktop-tasks` 提交 `{"text": "分析这个页面"}`，返回 `202` 和任务 ID。
- `GET /api/chat/desktop-tasks/{task_id}` 查询任务状态和结果。
- `POST /api/chat/desktop-tasks/{task_id}/resume` 继续已中断或失败的任务。

已有的同步入口 `POST /api/chat` 和 `/ws/chat` 也接受 `"mode": "desktop_analysis"`。

### Soul 手动恢复

恢复前先停止 `yuki`/supervisor，避免运行进程与 CLI 同时写 `soul.json`。建议先备份
`data/soul.json` 和 `data/soul_snapshots/`，然后执行：

```bash
python -m yuki.soul_cli show          # 查看当前 Soul 和 revision
python -m yuki.soul_cli list          # 列出已提交且可恢复的 revision
python -m yuki.soul_cli restore 3     # 将 r3 内容恢复为一个新的 revision
python -m yuki.soul_cli show          # 核对结果后再重启 Yuki
```

自定义配置使用 `--config path/to/config.yaml`；也可用 `--path`、`--snapshots-dir`
覆盖存储位置。`restore` 默认要求输入 `yes` 确认，自动化恢复可显式添加 `--yes`。
恢复不会让 revision 倒退，因此恢复操作本身仍可审计和再次回滚。

快照文件名为 `soul_snapshot_rNNNNNN.json`，内容是
`{"saved_at": <Unix 时间>, "soul": <完整 Soul 对象>}`；整个快照文件不能直接替换
`soul.json`。CLI 无法启动时的紧急文件级恢复步骤如下：

1. 保持 Yuki 停止，并备份主文件与整个快照目录。
2. 从目标快照中只取 `soul` 对象，把其 `revision` 改为当前主文件 revision + 1，
   同时更新 `updated_at`。
3. 先将该对象包装为上述快照格式，写入对应的新 revision 快照文件；再把未包装的
   Soul 对象写入同目录临时文件，并用原子重命名替换 `soul.json`。
4. 运行 `python -m yuki.soul_cli show` 核验后再启动。手工恢复不会自动写审计事件，
   因此只作为 CLI 不可用时的应急方式。

启用 `memory.vector_enabled` 后，首次向量请求会启动独立的 Embedding 子进程。
检索和索引共用该进程的专用队列，不占用其他模型的推理队列。查询等待上限为
1.5 秒，超时后使用关键词检索。已开始的模型加载会继续，排队中过期的请求会跳过。
`embedding_device: auto` 仍可使用 GPU，显存和算力与其他模型共享。
卸载 Embedding 或退出模型服务时，子进程随之关闭。

`models.policies` 由 `model_worker` 统一托管本地模型（VLM / STT / 本地脑 / TTS / embedding）：
模型 ID、device、enabled 等来自 `vlm`/`stt`/`tts`/`local_brain`/`memory` 分区，运行策略
（优先级、warmup、可驱逐、固定常驻、空闲卸载、显存估算）来自 `models.policies`。

### Tavily 联网搜索

为启动 Yuki 的进程设置环境变量 `YUKI_TAVILY_API_KEY`，重启后，支持工具调用的云端对话
即可使用 `web.search`。例如，输入“联网查一下 Python asyncio 官方文档，附上来源链接”。
不需要 Node.js 或 Hermes。缺少密钥时不会注册该工具。可在 `config.yaml` 中设置
`web_search.enabled: false` 关闭，或用 `web_search.api_key_env` 指定其他环境变量名。

搜索会将模型生成的关键词和筛选条件发送给 Tavily，消耗 API 配额。结果摘要和链接会回传
云端模型。请避免在搜索请求中包含隐私信息。支持普通搜索、新闻和时间范围筛选，
默认返回 3 条，最多 5 条。网络超时默认 5 秒，每分钟最多调用 10 次。

云端对话仅在用户明确请求新闻时允许新闻模式。模型可用 `focus` 指定必须出现的实体。
搜索按关键词和可识别的日期排除明显错配，无法从无日期的摘要保证时效性。临时网络故障
或结果不匹配且可调整筛选条件时最多重试一次。联网回合默认时限为 30 秒
（`web_search.max_duration_s`），最后一轮留给回答。3 分钟内的相关追问优先走云端，
上次成功搜索的关键词仅在当前对话进程中用于追问。工具日志记录模式、耗时、结果数量
和错误类别，不记录关键词正文、网页内容或密钥。

#### 阅读网页与交叉验证

- “读取这个公开链接，概括正文并说明读到了哪里。” `web.read` 将 URL 发送给 Tavily Extract。
  每次最多读取 1,400 个字符。用同一 URL 和返回的 `next_offset` 续读，直到其值为
  `null`。进程内最多缓存 8 页，5 分钟内可复用。长文可能需要多轮对话。登录页、付费墙和
  动态页面可能无法提取，正文以服务返回内容为准。不要提交含凭据或私人信息的链接。
- “深度研究并交叉验证 Python asyncio 是否使用 async/await，列出来源及分歧。”
  `web.research` 需要云端模型。模型给出问题和补充检索词，工具并行搜索，按可注册域名
  去重，选择最多 4 站，批量提取相关段落。云端模型在禁用工具的独立请求中核验一个核心
  命题。程序检查引文是否出现在对应正文中，合并完全相同的同向引文，并标明多站支持、
  多站反驳、证据冲突或证据不足。不同域名可能转载同一消息，模型也可能误判引文含义。

研究每分钟最多 3 次，每次最多 2 路搜索（每路可重试一次）、1 次批量提取和 1 次额外模型调用。
正文读取每分钟最多 20 次。研究回合默认总时限为 40 秒（`web_search.research_duration_s`，
至少保留原对话时限），单次 Tavily 网络操作仍使用 `web_search.timeout_s`。

## 测试

```bash
pytest                        # 单元测试（800+）
pytest -m e2e                 # 端到端集成测试（spawn 真实进程）

cd frontend
npm test                      # Vitest
npm run typecheck
npm run lint
npm run build                 # 纯 Web 生产构建
```

### 上下文预算基线

运行 `python scripts/benchmark_context_budget.py --runs 100`。脚本使用固定的合成输入和本地模拟模型，统计完整请求的提示词估算、输出预留和近期记录保留情况。

| 合成场景 | 改动前提示词估算 | 改动后提示词估算 | 行为检查 |
| --- | ---: | ---: | --- |
| 长文本路由 | 1,882 | 1,140 | 裁剪后的路由 JSON 可解析 |
| 本地长历史 | 5,739 | 5,734 | 最新四条记录从 0 条提升到 4 条 |
| 云端长历史 | 5,498 | 2,792 | 保留当前问题和最新四条记录 |
| 云端多轮工具压缩峰值 | 6,964 | 4,296 | 保留当前问题，工具结果 JSON 可解析 |

表里的估算包含消息和工具定义，输出预留单独记录。这些数字用于回归比较，实际 token 和延迟取决于模型与运行环境。

## 文档

- 整体设计：`docs/superpowers/specs/2026-08-10-yuki-agent-design.md`
- ASR 全链路：`docs/superpowers/specs/2026-08-23-asr-fullchain-design.md`
- 桌面 Gateway：`docs/superpowers/specs/2026-08-23-desktop-gateway-design.md`
- 桌面前端：`docs/superpowers/specs/2026-08-30-yuki-desktop-frontend-design.md`
- 双进程架构：`docs/superpowers/specs/2026-08-27-single-main-model-worker-design.md`

### 本地语音合成

启用 TTS 时默认使用 Fun-CosyVoice3-0.5B-2512。在仓库根目录执行以下命令，使用与本机 CUDA 匹配的 torch 和 torchaudio。

```powershell
pip install -e ".[tts]"
git clone https://github.com/QwenAudio/CosyVoice.git checkpoints/CosyVoice
git -C checkpoints/CosyVoice checkout 06becc8476ae40d1cb9afe8143e7311e650a301c
git -C checkpoints/CosyVoice submodule update --init --recursive
python -c "from modelscope import snapshot_download; snapshot_download('FunAudioLLM/Fun-CosyVoice3-0.5B-2512', local_dir='checkpoints/Fun-CosyVoice3-0.5B', ignore_patterns=['*rl.pt','*estimator*','*.zip','*.plan','*.batch.onnx'])"
```

在 `config.yaml` 中设置 `tts.enabled: true`，将 `tts.reference_audio_path` 指向清晰的单人 WAV（建议 3–15 秒）。
日常语音对话按句流式播放。本地或云端模型生成第一句后即可开始合成，后续文字与音频并行处理。
整轮只保存一条完整回复。工具调用撤回草稿、生成中断或新一轮输入时，取消未播放的相关片段。
同时启用本地对话和 TTS 时，语音合成单独使用一个串行工作线程，可以与共享推理队列同时占用 GPU。
普通文字聊天仍只显示文字。

CosyVoice 使用语气指令和参考音频，无需参考文本。语言由输入文本决定。模型按段输出音频，播放前统一转换为 22050 Hz 单声道 PCM。
如需切回 IndexTTS 2.5，安装 `pip install -e ".[indextts]"` 并设置 `tts.backend: indextts`，沿用原有的 `cfg_path`、`model_dir` 和 `use_bf16`。
