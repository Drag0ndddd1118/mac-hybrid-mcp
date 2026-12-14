[English](CHANGELOG.md) | 简体中文

# 更新日志

本文件记录 `mac-hybrid-mcp` 的重要版本变更。安装与快速上手请参阅 [README_ZH.md](README_ZH.md)。

## v1.0.0 (2026-12-13) - 首个开源正式版

### 核心架构与 13 工具微内核
- **macOS 原生 + 多浏览器混合控制**：统一的 13 工具 MCP 微内核，覆盖原生桌面键鼠与辅助功能（Quartz / AX）、Retina 离线 Vision OCR、多浏览器后台引擎（Chrome CDP / Safari JXA / Ego Lite）、沙盒文件读写（含原生 `.docx` / `.xlsx` / `.pdf` 解析与生成）、AppleScript/JXA 应用桥接与跨引擎混合流水线。
- **内置应用技能与安全快宏**：内置 Photoshop、Keynote、Microsoft Excel、Finder/快捷指令、专业创作软件及日常办公/IM 的零代码技能指南，并提供内置参数化快宏（`im_safe_send`、`feishu_safe_jump`、`web_api_get`）。

### 人机协同控制与原生流光 HUD
- **Apple Intelligence 级 GPU 液态玻璃 HUD**：纯 PyObjC 原生 CoreAnimation 边缘流光与暗色微透玻璃控制舱，空闲与暂停态自动进入 0Hz 零耗电休眠，稳态窗口护盾 30Hz 省电运行，并兼容 macOS 减弱动态效果与增强对比度无障碍选项。
- **毫秒级人工接管与多窗护盾**：随时按 `⌃⌥Space` 或点击「接管」暂停 AI 并收回控制权；支持多受控窗口独立护盾、跨轮次滑动焦点租约、`release_control=true` 完工即刻释放与 fail-closed 控权校验。

### 完整中英双语开源体验
- **自动跟随系统语言与随时热切换**：原生 HUD、多窗护盾、菜单栏应用、网页内嵌控制条、OAuth `/login` 授权页、macOS 配对码系统通知、CLI 终端输出及全套文档（`README`、`CONTRIBUTING`、`CHANGELOG`）全面支持英文与简体中文。

### 远程持久连接与安全护栏
- **开箱即用隧道与休眠 2 秒自愈**：内置 PoW 自动领号托管子域名，同时支持自有 Cloudflare Tunnel、Tailscale Funnel 与 ngrok，搭配端到端公网探活看门狗与开盖唤醒 2 秒自愈。
- **双模鉴权与隐私遮挡**：支持 OAuth 2.1（7 天令牌 + 90 天滑动续期）与可选 6 位屏幕动态配对码、Streamable HTTP `/mcp` 与 15 秒心跳 `/sse` 兼容端点、Bearer Token 模式、像素级隐私窗口遮挡及三档安全策略（`readonly` / `standard` / `unrestricted`）。
