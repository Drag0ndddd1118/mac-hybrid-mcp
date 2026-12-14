English | [简体中文](CHANGELOG_ZH.md)

# Changelog

All notable changes to `mac-hybrid-mcp` will be documented in this file. See [README.md](README.md) for installation and quick start.

## v1.0.0 (2026-12-13) - Initial Open-Source Release

### Core Architecture & 13-Tool Micro-Kernel
- **Hybrid macOS + Browser Control**: Unified 13-tool MCP micro-kernel spanning native macOS GUI (Quartz/Accessibility), Retina Vision OCR, multi-browser automation (Chrome CDP, Safari JXA, Ego Lite), sandboxed file I/O (including native `.docx` / `.xlsx` / `.pdf` parsing and generation), AppleScript/JXA app bridges, and reusable multi-step pipelines.
- **Built-In App Skills & Fast Macros**: Includes zero-code Markdown skill playbooks for Photoshop, Keynote, Microsoft Excel, Finder/Shortcuts, creative pro apps, and daily macOS office/IM workflows, plus built-in safe macros (`im_safe_send`, `feishu_safe_jump`, `web_api_get`).

### Human-Cooperative Control & Native HUD
- **Apple Intelligence Liquid-Glass HUD**: Pure PyObjC GPU CoreAnimation edge glow (`CAGradientLayer`) and translucent smoked-glass control pills with 0Hz idle/pause sleep, 30Hz steady-state window shields, and macOS Reduced Motion / Increase Contrast support.
- **Instant Human Takeover & Multi-Window Shields**: Press `⌃⌥Space` or click **Take over** at any time to pause AI control and reclaim your Mac; supports per-window shields, sliding focus leases, explicit `release_control=true` instant handoff, and fail-closed control visibility verification.

### Bilingual (English & Simplified Chinese) Support
- **Automatic Locale Detection & Live Switching**: Full EN/ZH support across the native HUD, window shields, menu-bar app, in-page browser control bar, OAuth `/login` page, macOS pairing notifications, CLI output, and documentation (`README.md` / `README_ZH.md`, `CONTRIBUTING.md` / `CONTRIBUTING_ZH.md`, `CHANGELOG.md` / `CHANGELOG_ZH.md`).

### Remote Connectivity & Security
- **Zero-Config Tunnels & 2s Wake Self-Healing**: Built-in PoW hosted subdomain provisioning, plus Cloudflare Tunnel, Tailscale Funnel, and ngrok support with end-to-end health watchdog and 2-second sleep/wake recovery.
- **Dual-Mode Auth & Privacy Guardrails**: OAuth 2.1 (7-day access token + 90-day sliding refresh) with optional 6-digit macOS screen pairing PIN, Streamable HTTP `/mcp` + legacy `/sse` (15s heartbeat), Bearer token mode, Z-Order privacy masking, and `SecurityGateway` policy enforcement (`readonly` / `standard` / `unrestricted`).
