# Desktop Rust integration notes

## Global voice hotkey verification

Windows verification was performed on 2026-09-02 against the dependency versions locked
in `Cargo.lock`.

1. `tauri-plugin-global-shortcut` 2.3.2 builds and runs with Tauri 2.11.5. The v2 Rust
   integration uses `Builder::new().build()` and `GlobalShortcutExt::on_shortcut`.
2. No `app.plugins` entry is required in `tauri.conf.json` for this Rust-side plugin setup.
3. The web frontend does not call the plugin. Consequently, the existing `core:default`
   capability is sufficient and no global-shortcut command permission is exposed to the
   WebView.
4. Registering `Ctrl+Shift+Space` while another process owns it returns an error without
   preventing the desktop application from starting. The error is reported to the Gateway
   and displayed by the frontend.
5. When another Windows process owns the combination, Windows delivers it to that owner and
   the foreground WebView does not receive a `keydown`. Therefore the same combination cannot
   serve as a window-local fallback in the real conflict case. The product fallback remains
   unresolved pending a choice of an alternate shortcut or button-only operation.

The successful-registration smoke test verified that pressing the combination while Yuki was
unfocused starts listening, pressing it again cancels listening, and foreground use produces
only one toggle. The conflict smoke test used a separate Win32 `RegisterHotKey` owner and
verified the failed-registration status described above.

Run the Rust delivery gate from the repository root with:

```powershell
cargo test --manifest-path frontend/src-tauri/Cargo.toml
cargo check --manifest-path frontend/src-tauri/Cargo.toml
```

## History bootstrap ordering

The chat WebSocket connects before the initial history request so live voice turns remain
observable while history is loading. Only text sending is temporarily gated, with an editable
draft and a loading hint. The gate is released when history settles or after
`CHAT_HISTORY_LOAD_TIMEOUT_MS` (5 seconds); aborted or late responses cannot hydrate the store.
This prevents initial history from overlapping a newly submitted text request, including
requests that fail after the user turn is persisted.

Successful text replies additionally carry persisted user/agent turn IDs through cognition and
the Gateway so message merging uses stable IDs instead of text matching. The frontend has no
toggle/hotkey REST wrappers: those endpoints are consumed directly by the Rust desktop shell.

## Windows 桌宠模式

在仓库根目录启动后端（`python -m yuki.supervisor`），然后在另一个终端进入
`frontend`，执行 `npm ci` 和 `npm run tauri dev`。开发版默认不启动后端。

点击聊天页右上角的「桌宠」，Yuki 会出现在当前屏幕右下角。按住雪狐拖动，
点击下方状态按钮展开对话，按 Enter 发送。点击「收起」保留草稿，点击 ↗
返回完整聊天记录。浏览器开发模式只预览角色和聊天，窗口拖动与置顶需要 Tauri。

### 一键启动和退出

在项目根目录双击「启动桌宠.cmd」直接进入桌宠模式。首次使用或前端源码更新后会自动构建正式版，需要 Node.js、Rust 和 Tauri 的 Windows 编译环境。日常启动直接运行已有的正式版。请先配置好 Python 环境和 config.yaml。

点击雪狐下方的 × 或双击「关闭桌宠.cmd」退出。桌宠会关闭自己拉起的后端，保留已在运行的外部网关。启动日志位于 logs/desktop.log。
