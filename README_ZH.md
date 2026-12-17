[English](README.md) | 简体中文

# mac-hybrid-mcp

![Version](https://img.shields.io/badge/version-1.2.1-0ea5e9) ![Platform](https://img.shields.io/badge/platform-macOS%2014%2B-111827) ![Python](https://img.shields.io/badge/python-3.11%2B-3776ab) ![License](https://img.shields.io/badge/license-MIT-10b981) ![Languages](https://img.shields.io/badge/i18n-English%20%7C%20%E7%AE%80%E4%BD%93%E4%B8%AD%E6%96%87-6366f1)

从支持远程 MCP 的客户端操作自己的 Mac。支持自动申请托管子域名、浏览器后台任务、桌面键鼠和截图、文件读写、应用脚本、宏、原生 GPU 流光 HUD、中英双语界面与人工接管。升级前请读 [变更日志](CHANGELOG_ZH.md)。

## 一键开箱体验（免注册 Cloudflare · 自动领号）

无需手动安装 Homebrew 或注册域名，在 macOS 终端粘贴以下任一命令，即可**自动补齐运行组件、通过本地 SHA-256 PoW 算力校验免费领取专属固定 HTTPS 子域名**，并将 `/mcp` 连接地址自动复制到剪贴板：

```bash
# 方式一：一行命令全自动安装 + 生成菜单栏 MacHybridMCP.app + 自动领号启动（推荐新设备）
curl -fsSL https://raw.githubusercontent.com/Drag0ndddd1118/mac-hybrid-mcp/main/install.sh | zsh

# 方式二：克隆仓库后直接运行或双击 Start.command（自动补齐 uv 与 cloudflared）
git clone https://github.com/Drag0ndddd1118/mac-hybrid-mcp.git && cd mac-hybrid-mcp && ./Start.command
```

### 详细步骤

1. 运行上述命令或双击 `Start.command`（如本机尚未安装 `uv` 或 `cloudflared`，程序会自动下载官方二进制至 `~/.local/bin` 与 `~/.mac-hybrid-mcp/bin`）。
2. 确认愿意通过公网开放远程控制后，双击 `Start.command`。首次运行会用 uv 准备 Python 3.12 和依赖，自动尝试托管隧道，并复制以 `/mcp` 结尾的地址。macOS 如限制打开脚本，可在解压后的项目目录运行以下等价命令。按需授予辅助功能、屏幕录制或自动化权限。
3. 在客户端添加远程 MCP，填入复制的地址。优先使用 OAuth，在授权页输入终端显示的口令。只支持自定义请求头的客户端可使用 `Authorization: Bearer <密钥>`。请勿将口令、密钥、终端截图或配置粘贴到聊天中。
4. 先让 Agent 调用 `get_runtime_and_presence_status` 验证连接。点击受控窗口的「接管」或按 `⌃⌥Space` 可随时暂停并收回控制权。终端按 `Ctrl+C` 停止本次运行，已另行安装的常驻服务需单独停止。

```bash
uv run --locked --python 3.12 --extra all mac-hybrid-mcp up --copy-url
```

**数据范围**　默认 `standard` 模式支持改变电脑状态。桌面、文稿、下载、工作区和探测到的云盘可能可读。默认工作区优先选择云盘中的 `MCP_Workspace`，否则使用家目录下的 `MCP_Workspace`。可用 `MCP_WORKSPACE_DIR` 指定本地输出目录。截图、OCR、网页和读取的文件内容会交给远端客户端。只授权给可信的客户端和账号。建议先用独立的 macOS 用户、浏览器配置和测试资料试用。

**配置位置**　优先使用显式 `--state-dir`、`MCP_STATE_DIR` 或当前目录已有的 `.env`，否则使用 `~/.mac-hybrid-mcp`。配置文件为本机 `0600` 权限的明文。发布代码时请用干净源包，勿打包运行目录。通过 `uv run --extra all mac-hybrid-mcp doctor` 检查环境。只使用本地 stdio 时可运行 `uv run --extra all mac-hybrid-mcp run --transport stdio --tunnel none`。

## 客户端与地址

- 使用 Gemini 时，先核对 [Google 自定义应用说明](https://support.google.com/gemini/answer/17209137?hl=en)。ChatGPT、Mistral Vibe、Perplexity、Grok、Claude 等客户端也需要对应账号和版本提供远程 MCP 入口。使用网页客户端无需本地启动 Antigravity，额度与确认方式取决于平台。
- 飞书、豆包办公、千问办公、百度搭子、WorkBuddy、阿里云百炼、纳米 AI、TRAE、DeepSeek Harness、Cherry Studio、LobeChat 等可按实际连接器支持选择 Streamable HTTP `/mcp` 或兼容模式 `/sse`。菜单栏可复制配置，也可用 `uv run --extra all mac-hybrid-mcp print-config --client domestic-http --public-url https://你的域名`。该输出可能含密钥。
- 以上为接入示例，未逐个平台或套餐验证。多个对话共用账号时，建议把下段作为任务开头。

> 先调用 get_runtime_and_presence_status(new_task=true)，后续所有支持 task_space 的调用都复用返回值。如果 needs_tab 为真，创建新标签或让我指定已有页面。优先走后台网页和文件工具。遇到登录、验证码、提交或发送时暂停，让我接手。恢复后先核对结果，避免重复操作。

## 隧道和启动方式

以下参数加在 `uv run --extra all mac-hybrid-mcp up` 后面。

| 参数 | 用法 |
| --- | --- |
| `--copy-url` | 默认 auto 优先复用已保存的隧道。首次有 cloudflared 且未指定其他提供商时，向 `https://mcp-claim.drag0ndddd.com` 申请托管子域名，完成本地 PoW 校验后保存凭据。托管可用性和域名有效期取决于网关。申请失败时可回退到其他通道，请核对实际地址。 |
| `--tunnel hosted` | 指定托管发号。可通过 `--provisioner-url` 使用自己的 [Worker](deploy/cloudflare-provisioner-worker.js)。仅需归还已领域名时使用单独的 `tunnel-release` 命令。 |
| `--tunnel tailscale` | 使用已登录并配置好的 Tailscale。 |
| `--tunnel quick` | 使用临时 Cloudflare 地址。更换地址后重新启动并按终端的新地址配对。 |
| `--tunnel cloudflare` | 使用自有域名和事先配置的 `MCP_CF_TUNNEL_TOKEN` 与 `MCP_PUBLIC_URL`。 |
| `--tunnel ngrok` | 使用本机 ngrok 与相应配置。 |
| `--human-jitter` | 可选的鼠标曲线与动作停顿。接口节奏控制独立开启。 |

```bash
# 生成菜单栏启动器，需保留项目及虚拟环境
uv run --extra all mac-hybrid-mcp build-app --open

# 或安装登录时启动的服务，避免与前台实例同时运行
uv run --extra all mac-hybrid-mcp service install
```

## 实现要点

- 支持托管子域名、隧道看护与重连、OAuth 刷新与撤销、SSE 心跳、菜单栏管理、中英双语界面与原生 GPU 流光 HUD（支持可见控制条闭环校验与幂等终止）。
- 物理键鼠经焦点队列调度。不同任务可使用各自的浏览器槽位、DOM 引用、截图与工作目录。共享浏览器配置时仍可共享登录态，同一个真实桌面同一时刻只适合一个前台操作者。
- 支持 Chrome/CDP、Safari 批量 JXA、增量 DOM、同源 JSON、短时 GET 缓存及 429 退避。后台窗口可能受浏览器自身的激活行为影响。
- 支持 JPEG、Vision OCR、Retina 局部放大、敏感窗口打码、截图坐标绑定和文字断言。打码可能遗漏，桌面自动化及应用脚本具有较高权限。
- 内置 `im_safe_send`、`feishu_safe_jump`、`web_api_get` 等宏。发送、提交和删除前请核对目标与内容。

## 14 个微内核工具与 `skill://` 原生资源一览

| 工具名 | 只读工具 | 功能说明 |
| :--- | :--- | :--- |
| `browser_snapshot` | 是 | 按对话会话自动分槽列出标签页（`open_tabs`），用 `checkVisibility` + 会话专属 `data-mcp-ref-<sid>` 提取语义树（支持 `incremental=True` 与 `shared:` 共享槽位） |
| `browser_action` | 否 | 专属后台 AI 浏览窗静默操作：一等公民 `fetch_json` 同源按节奏请求 JSON、用户原标签白名单保护 + 自动 LRU/TTL 回收、`cleanup_ai_tabs` 清场、Safari 单事务 JXA |
| `pro_app_bridge` | 否 | 按需加载 6 套内置 + 用户自定义 `app_skills/*.md`、动态反射任意软件 `sdef` 字典、执行经过词法检查的 JXA/AppleScript |
| `trigger_app_menu` | 否 | 后台枚举或直接触发任意软件顶栏多级菜单（不抢鼠标焦点，兼容中英文省略号） |
| `run_hybrid_pipeline` | 否 | 单轮跨“浏览器（含 `fetch_json`）↔ 专业软件脚本 ↔ 桌面动作 ↔ 文件读写”多会话隔离接力流水线（执行期自动防空闲睡眠） |
| `manage_action_macros` | 否 | 热路径动作宏管理与重放（内置 `im_safe_send`、`feishu_safe_jump`、`web_api_get` 参数化安全快宏） |
| `list_mac_windows_and_ui` | 是 | 按 Z-Order 列出窗口与无障碍控件；遇重度自绘软件自动回退本地 Vision OCR |
| `look_at_mac_screen` | 是 | 默认全兼容 JPEG + 紧凑离线 OCR + 16 槽环形 `snapshot_id` 会话坐标绑定（跨任务或过期截图需重拍），支持 `focus_point` Retina 放大镜 |
| `mac_fast_action` | 否 | 带多对话 FIFO 滑动焦点租约的双模式批量原生动作（支持 `snapshot_id` 精确点击、`wait_for_text`、`assert_text` / `forbid_text` 防误发锁与零剪贴板直写） |
| `read_or_browse_path` | 是 | 在配置的读取目录中读取：传目录列文件，传文档提取文本，传图片返回 `[元数据+OCR摘要JSON, JPEG图像]` 双块结构（对称拦截敏感凭据） |
| `write_workspace_file` | 否 | 默认仅向 `MCP_Workspace` 工作区写入文本、`.xlsx` / `.docx` 或复制目录（支持 `task_space` 隔离与 `expected_sha256` 乐观锁；其他目录默认只读，需通过 `MCP_WRITABLE_ROOTS` / `MCP_MOVABLE_ROOTS` 显式授权） |
| `run_terminal_command` | 否 | 在受控工作目录沙盒（默认仅 `workspace`，可用 `MCP_TERMINAL_ROOTS` 调整）内后台执行终端命令；拦截 `~`/`.ssh`/`.env`/提权/钥匙串与系统命令，自动剥离并脱敏密钥 |
| `request_user_handoff` | 否 | 非模态极简灵动胶囊接力：开启隐私护盾与暖香槟金流光呼吸提醒，离线监听密码框完成、URL 跳转或松手后返回 ready，只有明确点击继续才返回 approved |
| `get_runtime_and_presence_status` | 否 | 查看或动态切换人机共存模式、公网隧道状态、物理焦点租约队列、托管浏览器标签统计、视觉 HUD 与拟人微抖动开关 |

## 合规使用与免责声明（Acceptable Use & Disclaimer）

1. **合法用途限定**：本项目遵循 Model Context Protocol (MCP) 开放标准设计，仅面向个人生产力办公辅助、无障碍交互及用户拥有合法授权的本地应用与工作流自动化。
2. **禁止反向滥用与违规爬取**：请通过各 AI 厂商提供的官方自定义 MCP / Connectors 入口挂载本服务；严禁利用本项目的自动化能力反向模拟操控第三方 AI 网页端充当未授权 API 中转，或用于违规爬虫与绕过验证码机制。
3. **风险自担**：本软件按 MIT 许可证“原样（AS IS）”提供，用户需对在自身设备上配置的权限级别、公网隧道暴露及 AI 代理触发的一切操作独立承担全部法律与安全责任。

## 许可证

MIT License

## 参与贡献与开源协议

欢迎提交 Issue 与 Pull Request，请参阅 [中文贡献指南](CONTRIBUTING_ZH.md)（[English Contributing Guide](CONTRIBUTING.md)）。本项目基于 [MIT License](LICENSE) 开源。
