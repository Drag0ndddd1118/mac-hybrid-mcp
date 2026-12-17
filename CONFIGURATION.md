# mac-hybrid-mcp Configuration & Dynamic Extension Guide / 开源配置与动态扩展指南

`mac-hybrid-mcp` 采用「零硬编码动态探测 + 环境变量覆盖（Zero-Hardcoding Dynamic Discovery + Env Override）」架构设计。绝大多数 macOS 浏览器、多账号云盘、第三方桌面软件与自绘 UI 框架均可开箱自动识别；如需自定义路径、私有网盘或企业内部软件，可通过 `.env` 或环境变量零改代码扩展。

`mac-hybrid-mcp` follows a **Zero-Hardcoding Dynamic Discovery + Environment Override** architecture. Installed macOS web browsers, multi-account CloudStorage volumes, desktop `.app` bundles, and custom-drawn UI frameworks are discovered automatically at runtime without editing source code, while every subsystem can be customized via `.env` or environment variables.

## 1. Dynamic Discovery Architecture / 动态能力探测机制

### Web Browsers & Multi-Profile Sessions / 浏览器引擎与多 Profile 会话
- **自动发现规则（Auto-Discovery）**：运行时自动扫描 `/Applications` 与 `~/Applications` 下注册了 `http`/`https` 协议且包含浏览器引擎框架的应用包，以及 `~/Library/Application Support/**/Local State` 中的多配置目录（自动排除 Electron / CEF 普通桌面客户端与 Helper 子进程）。
- **多浏览器与指定 Profile（Multi-Browser & Profile Targeting）**：在 `browser_snapshot` 与 `browser_action` 中可通过 `backend` 指定引擎或通道（如 `auto`、`chrome`、`ego`、`arc`、`brave`、`edge`、`vivaldi`、`safari`，或任意 Chromium 系浏览器的应用名、Bundle ID、`.app` 路径），并通过 `profile` 按显示名、目录名或邮箱前缀精准锁定独立登录空间（如 `"Work"`、`"Profile 2"`、`"studio@example.com"`）。
- **Runtime Behavior (EN)**: Scans `/Applications` and `~/Applications` for `http`/`https`-capable browser bundles and `Local State` profile catalogs while filtering out non-browser Electron/CEF desktop apps. Pass `backend` and `profile` per tool call to target any installed browser and user profile without disturbing personal windows.

### Multi-Provider Cloud Storage / 全厂商云盘自动挂载
- **自动发现规则（Auto-Discovery）**：自动解析 `~/Library/CloudStorage/<Provider>-<Account>` 下的任意 macOS FileProvider 挂载目录（支持 Google Drive、iCloud Drive、OneDrive、Dropbox、Box、Proton Drive、pCloud、MEGA、Nextcloud、ownCloud、Synology Drive、坚果云等），自动跳过无实质内容的带时间戳空归档目录，并生成 `<provider>_<account_slug>` 沙盒根别名。
- **Runtime Behavior (EN)**: Automatically indexes all active `~/Library/CloudStorage/<Provider>-<Account>` mounts and `iCloud Drive`, skipping empty timestamped archive stubs and exposing clean `<provider>_<slug>` sandbox roots in `read_or_browse_path` and `write_workspace_file`.

### Desktop Apps & Custom-Drawn UI Frameworks / 桌面软件别名与自绘框架识别
- **双向元数据索引（Info.plist Reflection）**：自动读取 `/Applications`、`~/Applications` 与 `/System/Applications` 下已安装应用的 `Info.plist`，建立应用显示名、`CFBundleName`、`CFBundleExecutable` 与 `CFBundleIdentifier` 的双向映射。
- **自绘框架检测（Custom-Drawn Framework Detection）**：自动检查 `.app/Contents/Frameworks/` 是否包含 `Electron`、`Chromium Embedded Framework (CEF)`、`QtCore/QtGui/QtWidgets`、`FlutterMacOS`、`nwjs`、`SDL2` 或 `Skia`，命中后自动启用拟人 HID 坐标交互与本地离线 Vision OCR 回退。
- **Runtime Behavior (EN)**: Reflects `Info.plist` metadata for bidirectional app-name / Bundle-ID resolution and inspects `Contents/Frameworks/` to automatically switch Electron, CEF, Qt, Flutter, NW.js, SDL2, and Skia apps to human-like HID input + offline Apple Vision OCR.

### Parameterized Safe Action Macros / 通用参数化安全快宏
- **`app_safe_search_draft`**：通用 `Cmd+F` 搜索目标 + `wait_for_text` 跳转感知 + `assert_text` / `forbid_text` 双重广播群防误发断言 + 粘贴草稿（不自动回车发送）。
- **`app_quick_jump_draft`**：通用 `Cmd+K` 快速跳转填草稿快宏，适配 Slack、Discord、Notion、Teams、Lark / Feishu 等支持 `Cmd+K` 导航的协作软件。
- **`web_api_get`**：复用受控浏览器当前登录会话执行同源按节奏 JSON 请求（含短时缓存与 `429` 退避保护）。

## 2. Environment Variable Reference / 环境变量完整参考

配置文件默认读取 `~/.mac-hybrid-mcp/.env`（权限 `0600`），也可在项目当前目录放置 `.env` 或通过 `--state-dir` / `MCP_STATE_DIR` 指定目录。将仓库根目录的 `.env.example` 复制为 `.env` 后按需取消注释即可。

Configuration is loaded from `~/.mac-hybrid-mcp/.env` (`0600` permissions) by default, or from `./.env` / `MCP_STATE_DIR`. Copy `.env.example` to `.env` and uncomment only the settings you want to override.

### Core Server, Transport & Tunnel / 服务传输与公网隧道

| Variable / 变量名 | Default / 默认值 | Description / 说明 (ZH & EN) |
| :--- | :--- | :--- |
| `MCP_STATE_DIR` | `~/.mac-hybrid-mcp` | 状态目录（存放 `.env`、OAuth 状态、自定义宏与审计日志） / State directory for `.env`, OAuth tokens, macros, and audit logs |
| `MCP_TRANSPORT` | `stdio` | 传输协议：`stdio`（本地客户端）或 `http`（远程 Streamable HTTP + SSE） / `stdio` or `http` |
| `MCP_HOST` | `127.0.0.1` | 本地 HTTP 监听地址 / Local bind address for HTTP transport |
| `MCP_PORT` | `8765` | 本地 HTTP 监听端口 / Local TCP port for HTTP transport |
| `MCP_TUNNEL` | `none` | 隧道提供商：`none`、`hosted`、`cloudflare`、`quick`、`tailscale`、`ngrok` / Public tunnel mode |
| `MCP_PUBLIC_URL` | `http://127.0.0.1:8765` | 自有域名公网访问地址（如 `https://mcp.example.com`） / External base URL for OAuth metadata |
| `MCP_PROVISIONER_URL` | 内置发号网关 / Built-in | 自托管 Cloudflare Worker 子域名发号网关地址 / Custom hosted-tunnel provisioner endpoint |
| `MCP_CF_TUNNEL_TOKEN` | 空 / Empty | 自有 Cloudflare Named Tunnel 令牌 / Token for `MCP_TUNNEL=cloudflare` |
| `MCP_NGROK_AUTHTOKEN` | 空 / Empty | ngrok 认证令牌（配合 `MCP_NGROK_DOMAIN`） / Auth token for `MCP_TUNNEL=ngrok` |
| `MCP_ENABLE_LEGACY_SSE` | `true` | 同时开启 `/sse` 兼容端点供旧版连接器接入 / Keep legacy `/sse` endpoint enabled alongside `/mcp` |

### Authentication & Security / 鉴权与安全策略

| Variable / 变量名 | Default / 默认值 | Description / 说明 (ZH & EN) |
| :--- | :--- | :--- |
| `MCP_PASSCODE` | 首次 HTTP 自动生成 | OAuth 网页授权口令（留空自动生成并持久化至 `.env`） / OAuth web authorization passcode |
| `MCP_BEARER_TOKEN` | 首次 HTTP 自动生成 | 至少 24 位静态 Bearer 密钥（供仅支持 Header 鉴权的客户端使用） / Static Bearer token (`>= 24` chars) |
| `MCP_OAUTH_ACCESS_TTL_SEC` | `604800` | OAuth Access Token 有效期（秒，默认 7 天） / OAuth access token TTL in seconds |
| `MCP_OAUTH_REFRESH_TTL_SEC` | `7776000` | OAuth Refresh Token 滑动续期有效期（秒，默认 90 天） / OAuth refresh token sliding TTL |
| `MCP_EXTRA_REDIRECT_HOSTS` | 空 / Empty | 额外允许的 OAuth 回调域名后缀（逗号分隔） / Comma-separated extra trusted OAuth redirect hosts |
| `MCP_SECURITY_PROFILE` | `standard` | 权限档位：`readonly`（只读观察）、`standard`（标准沙盒防护）、`unrestricted` / Security profile tier |
| `MCP_TOUCH_ID_APPROVAL` | `false` | 高风险动作触发本机 Touch ID / Apple Watch 生物识别确认 / Require local Touch ID approval on sensitive actions |
| `MCP_PRIVACY_REDACT` | `true` | 截图与文本自动打码常见密钥、口令与隐私窗口 / Redact secrets and sensitive windows in captures |

### Browser & Multi-Profile Extension / 浏览器与多账号会话扩展

| Variable / 变量名 | Default / 默认值 | Description / 说明 (ZH & EN) |
| :--- | :--- | :--- |
| `MCP_BROWSER_BACKEND` | `auto` | 首选引擎：`auto`（智能优先已运行浏览器）、`cdp`、`ego`、`safari` / Preferred browser backend |
| `MCP_CDP_ENDPOINT` | `chrome` | 默认 Chromium 通道名或远程调试 `http://127.0.0.1:9222` 地址 / Default Chromium channel or CDP URL |
| `MCP_BROWSER_APP` | 空 / Empty | 自定义 Chromium 浏览器名称、Bundle ID 或 `.app` 绝对路径 / Custom Chromium `.app` path or Bundle ID |
| `MCP_CHROME_PROFILE` | 自动探测最近活跃 | 默认复用的 Chromium Profile 名称或目录（如 `Default`、`Work`） / Default Chromium profile name or directory |
| `MCP_CLI_BROWSER_BIN` | 自动探测 PATH | 外部 CLI 浏览器可执行文件路径（向下兼容 `EGO_BROWSER_BIN`） / Path to external CLI browser binary |
| `MCP_DEDICATED_AI_WINDOW` | `true` | 新开标签页时使用独立后台 AI 工作窗，零污染用户当前浏览窗口 / Isolate AI tabs in a dedicated window |
| `MCP_MAX_AI_TABS` | `6` | AI 托管标签页并发上限（超出按 LRU 自动回收，不碰用户原标签） / Max concurrent AI-managed tabs |
| `MCP_AI_TAB_TTL_SEC` | `600` | AI 临时标签页空闲自动回收秒数 / Idle TTL in seconds for AI-managed tabs |
| `MCP_BROWSER_NATIVE_OVERLAY` | `false` | 设为 `true` 时改用桌面原生覆盖框替代浏览器页内零延迟 Shadow DOM 流光护盾 / Force native window overlay instead of zero-lag in-window Shadow DOM aura |

### File Sandbox, Native Apps & Human-AI Coexistence / 文件沙盒、桌面应用与人机共存

| Variable / 变量名 | Default / 默认值 | Description / 说明 (ZH & EN) |
| :--- | :--- | :--- |
| `MCP_WORKSPACE_DIR` | 自动探测 `MCP_Workspace` | 默认创作输出目录（未指定时优先云盘 `MCP_Workspace`，否则 `~/MCP_Workspace`） / Primary writable workspace path |
| `MCP_WRITABLE_ROOTS` | `workspace` | `standard` 档位下允许写入的根目录白名单（逗号分隔，如 `workspace,drive,downloads`） / Allowed writable sandbox roots |
| `MCP_MOVABLE_ROOTS` | `workspace` | 允许 `move_source=True` 删除源文件的根目录白名单（独立于写入权限单独授权） / Roots permitted as move/delete sources |
| `MCP_ALLOW_TERMINAL` | `true` | 启用受控沙盒终端命令工具 `run_terminal_command`（`readonly` 档位自动禁用） / Enable sandboxed `run_terminal_command` tool |
| `MCP_TERMINAL_ROOTS` | `workspace` | 允许 `run_terminal_command` 执行的工作目录根白名单（默认仅 `workspace`） / Allowed working directory roots for `run_terminal_command` |
| `MCP_ALLOW_TERMINAL_APP` | `false` | 仅放行 Apple `Terminal.app` GUI 操控（其余终端与密码库仍拦截） / Allow GUI control of Apple `Terminal.app` only |
| `MCP_TERMINAL_ALLOWED_COMMANDS` | 空 / Empty | 可选终端命令白名单（逗号分隔命令名，留空则仅使用内置安全拦截策略） / Optional command basename allowlist |
| `MCP_TERMINAL_MAX_TIMEOUT_SEC` | `300` | `run_terminal_command` 单次最长超时秒数（5–600） / Maximum timeout in seconds for `run_terminal_command` |
| `MCP_ALLOW_REMOTE_RESUME` | `false` | 是否允许远端 HTTP 请求直接解除本机手动暂停或物理接管 / Allow remote HTTP `resume=True` to clear local pause |
| `MCP_EXTRA_BROWSE_ROOTS` | 空 / Empty | 额外挂载的受控目录：`alias1=/path/one,alias2=~/dir`（兼容 `MCP_EXTRA_READ_ROOTS`） / Additional named sandbox browse roots |
| `MCP_APP_ALIASES` | 空 / Empty | 自定义应用别名组（分号分隔组，竖线分隔同组别名）：`alias\|App Name\|com.example.app` / Extra app alias equivalence groups |
| `MCP_CUSTOM_DRAWN_APPS` | 空 / Empty | 额外标记为自绘 HID 模式的应用名关键词（逗号分隔） / Comma-separated app names forced into custom-drawn HID mode |
| `MCP_DEFAULT_IM_APP` | `Messages` / `WeChat` | `app_safe_search_draft` 快宏未传 `app` 时的默认通讯应用 / Default app for `app_safe_search_draft` |
| `MCP_DEFAULT_COLLAB_APP` | `Slack` | `app_quick_jump_draft` 快宏未传 `app` 时的默认协作应用 / Default app for `app_quick_jump_draft` |
| `MCP_HUD` | `true` | 启用灵动流光边框与受控窗口悬浮胶囊 HUD / Enable liquid-glass aura & floating control capsule |
| `MCP_HUD_HIDE_FROM_CAPTURE` | `false` | 设为 `true` 时在屏幕录制与远程共享画面中隐藏原生 HUD 图层 / Exclude native HUD panels from screen capture |
| `MCP_IDLE_THRESHOLD_SEC` | `12` | 判定用户空闲的键鼠静默阈值（秒） / Seconds of human input inactivity before idle state |
| `MCP_AUTO_RESUME_IDLE_SEC` | `3.0` | 用户松手后后台协同自动恢复执行的等待秒数 / Seconds after human input stops before auto-resuming |
| `MCP_FOCUS_LEASE_SEC` | `1.8` | 多 Agent 并发操作物理桌面时的 FIFO 滑动焦点租约时长（秒） / Per-session FIFO physical focus lease duration |

## 3. Common Open-Source Setup Examples / 常见开源部署配置示例

### Scenario A: Local Desktop Client Only (`stdio`) / 纯本地客户端挂载
适合 Claude Desktop、Cursor、Windsurf 等本机进程直连，零端口暴露：
For local MCP hosts running on the same Mac with zero network exposure:

```bash
uv run --locked --python 3.12 --extra all mac-hybrid-mcp run --transport stdio --tunnel none
```

### Scenario B: Self-Hosted Cloudflare Domain / 自有域名远程接入
在 `~/.mac-hybrid-mcp/.env` 中配置自有 Cloudflare Tunnel，适合长期固定域名挂载：
Configure a persistent Cloudflare Named Tunnel in `~/.mac-hybrid-mcp/.env`:

```ini
MCP_TRANSPORT=http
MCP_TUNNEL=cloudflare
MCP_PUBLIC_URL=https://mcp.example.com
MCP_CF_TUNNEL_TOKEN=eyJhIjoi...your_cloudflare_tunnel_token...
MCP_SECURITY_PROFILE=standard
```

### Scenario C: Custom Chromium Browser, NAS Mount & Internal App Aliases / 自定义浏览器、私有 NAS 与内部软件扩展

```ini
MCP_BROWSER_BACKEND=auto
MCP_BROWSER_APP=/Applications/Thorium.app
MCP_CHROME_PROFILE=Work
MCP_EXTRA_BROWSE_ROOTS=studio_nas=/Volumes/StudioNAS/Projects,shared_docs=~/SharedDocs
MCP_APP_ALIASES=internal_im|Acme Messenger|com.example.messenger;design_tool|Studio Canvas|com.example.canvas
MCP_DEFAULT_COLLAB_APP=Discord
```

## Sticky Foreground Exclusive & WebView UX (v1.1.0)

- `MCP_STICKY_EXCLUSIVE_SEC` (default `35.0`): Holds global visual exclusive mode across LLM thinking gaps for foreground-dependent multi-window apps (WeChat, WeCom, Feishu, DingTalk, QQ) or when `keep_exclusive=true` / `hold_exclusive_sec` is passed to `mac_fast_action`, avoiding repeated exclusive/background state flicker until `release_control=true`.
- `MCP_STICKY_EXCLUSIVE_APPS` (optional comma-separated list): Additional app names or bundle IDs that should automatically enable sticky global exclusive hold.
