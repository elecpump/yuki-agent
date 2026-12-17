# LiveKit 本地语音后端

LiveKit Agents 1.9.3 在 Yuki 主进程运行。无需启动 LiveKit Server、加入房间、配置 LiveKit 密钥或单独加载一份语音模型。现有云端对话模型的配置不变。

## 启用与回退

在已有 Yuki 语音环境中安装可选依赖。

```powershell
.venv\Scripts\python.exe -m pip install -e ".[livekit]"
```

在 config.yaml 中加入以下配置，重启 Yuki 后生效。也可用环境变量 YUKI_VOICE_BACKEND 临时覆盖。切回 native 后不加载 LiveKit。

```yaml
voice:
  backend: livekit
  verified_interruption: false
```

LiveKit Agents 1.9.3 要求 PyYAML >= 6.0.3，PaddleX 3.8.0 固定依赖 6.0.2。两者无法在一次严格解析中同时安装。已有 PaddleOCR 环境升级前请保留可回退环境。本机使用 PyYAML 6.0.5 测过 OCR 单图识别，仍存在依赖声明冲突。切回 native 只更换运行时后端，不会降级依赖。

## 音频路径

- 输入沿用 Topics.MIC 的 16 kHz 单声道浮点音频。SileroBuffer 转为 PCM16 并在独立事件循环进行语音分段。分段和预览事件在下一次麦克风回调中交给 AsrSession。停止、唤醒或切换声纹模式会隔离旧事件。
- stt.vad.end_silence_ms 控制停顿阈值，stt.vad.max_utterance_s 控制长句分段，stt.partial_interval_ms 控制预览。FSMN 的 vad_interval_ms 不作用于 Silero。可先试 300 ms。若经常在句中停顿时被拆句，可逐步调高到 500～700 ms。
- 声纹、SenseVoice 识别、应答策略、对话历史均由 Yuki 管理。只有被接受的识别结果会发布到 Topics.USER_UTTERANCE。
- TtsController 继续管理分句、情绪、过渡语、取消和模型预取。每个播放任务使用一个独立 AgentSession，通过 say 的 audio 参数接入 TtsClient 产出的 PCM。AudioOutput 按模型原始采样率写入本地声卡，CosyVoice3 为 24 kHz。此路径没有 HTTP 或 WAV 封装。
- 播放会话使用手动轮次管理，避免重复加载输入端检测器。流式回复的首个完整句子超过 3 个字符时立即提交合成；短感叹词和未完短句最多等 80 ms 合并后续文本。后续短句仍保留 450 ms 合并窗口。等待值不含线程调度和推理时间。固定回复不经过分句等待。
- verified_interruption 默认关闭。开启需要 stt.continuous_listening 为 true 并已录入有效声纹。只有声纹匹配且识别到非空文本后，才会请求停止对应回复的合成和播放。迟到的同一回复片段会被忽略。打断不会终止后台认知任务。没有接入声学回声消除，建议先用耳机验证。

## 验证

```powershell
.venv\Scripts\python.exe -m pytest tests/voice tests/interaction tests/cognition/test_asr_session.py
```

SDK 测试用模拟音频设备。真机测试时检查唤醒、说话中停顿、连续追问、取消和再次播放。开启声纹打断后，分别用已登记和未登记的说话人测试，并确认播放自身语音时没有误触发。
