[English](CONTRIBUTING.md) | 简体中文

# 参与贡献 mac-hybrid-mcp

欢迎提交 Issue 与 Pull Request！为了保持微内核轻量、高速与安全，请遵循以下约定：

## 1. 零代码应用技能（推荐）

如果你熟悉某款 macOS 应用的 JXA / AppleScript 对象模型或菜单路径（例如 Capture One、OmniGraffle、Logic Pro、Stata、Blender、WPS）：

1. 复制 `src/mac_hybrid_mcp/app_skills/_TEMPLATE.md` 为 `src/mac_hybrid_mcp/app_skills/<app_id>.md`。
2. 在 YAML frontmatter 中填写 `skill`、`app`、`keywords` 和一行 `summary`。
3. **安全红线**：示例 JXA / AppleScript 片段**严禁**调用 `doShellScript`、`do shell script`、`NSTask` 或任意 Shell 命令（会被沙盒直接拦截）。

## 2. 核心引擎开发规范

- **避免工具膨胀**：不要为单一应用的窄场景新增顶层 `@mcp.tool()`，保持核心工具面精简；只读工具须声明 `ToolAnnotations(read_only_hint=True)`。
- **模块边界**：
  - `src/mac_hybrid_mcp/macos/ax.py`：窗口枚举、Z-Order、辅助功能树与菜单栏遍历。
  - `src/mac_hybrid_mcp/macos/input.py`：Quartz 虚拟键码、贝塞尔鼠标轨迹与剪贴板原子备份/恢复。
  - `src/mac_hybrid_mcp/macos/vision.py`：纯内存截屏、Z-Order 隐私遮罩、帧差分裁剪、SoM 与 Vision OCR。
  - `src/mac_hybrid_mcp/control_strings.py`：HUD、菜单栏、网页控制条、授权页与 CLI 共享的中英双语本地化表。
  - `src/mac_hybrid_mcp/security.py`：所有新增的状态变更入口均须经过 `SecurityGateway`。
- **提交前自检**：
  ```bash
  uv sync --extra all --extra dev
  uv run pytest -v
  ```
