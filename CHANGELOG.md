English | [简体中文](CHANGELOG_ZH.md)

# Changelog

All notable changes to `mac-hybrid-mcp` will be documented in this file. See [README.md](README.md) for installation and quick start.

## v1.2.1 (2026-12-14) - Window-Scoped Privacy Guard & SwiftUI/UIKit GUI Precision

### Fail-Closed Window Capture Privacy Guard
- **No Silent Full-Screen Fallback on `window_id`**: `look_at_mac_screen(window_id=...)` now fails closed (`window_closed: true`, `mode: "blocked_fullscreen_privacy_guard"`) instead of silently falling back to a full-screen screenshot + OCR when the target window closes or crashes. Also detects and blocks region fallback (`blocked_foreign_window_privacy_guard`) if a different background application is now exposed in the closed window's former bounds (pass `allow_fullscreen_fallback=true` only when full-screen fallback is explicitly desired).

### SwiftUI / iOS-on-Mac Click Precision & Action Ergonomics
- **iOS-on-Mac Wrapper Detection & Anti-Double-Tap Guard**: Automatically detects Apple Silicon `Designed for iPhone/iPad` (`UIKitSystem` / `Wrapper/*.app`) bundles where background `AXPress` on navigation-bar items can return false success, routing directly to clean single-shot Quartz clicks. Added a two-sample progressive animation check (`55ms + 65ms`) before foreground click escalation so slow-starting sheet animations are never double-tapped into immediate dismissal, plus `background=false` / `prefer_background=false` -> `force_foreground=true` override support.
- **Viewport-Filtered `post_state.interactive_elements` & Deeper Sheet Traversal**: Filters out off-screen scrolled AX nodes (e.g., negative-`y` rows above a `ScrollView`) against `frontmost_window.bounds`, increases preview capacity to 20 visible controls, and deepens AX tree + `AXSheets` traversal (`depth=12`) for nested SwiftUI/UIKit modal `List` sheets.
- **Native `drag` / `long_press` / `mouse_down` / `mouse_up` Support**: Normalized intuitive `drag` / coordinate-`swipe` (`start_x/end_x`, `from_x/to_x`, `duration_ms`), `long_press` (`hold_ms`), and atomic `mouse_down` / `mouse_up` actions in `mac_fast_action`.
- **Idle Transport-Parent Session Folding**: `new_task=true` now links the spawned `task_space` to its underlying transport connection and folds idle empty parent shells out of `multi_agent.peer_sessions`.

## v1.2.0 (2026-12-14) - Zero-Click New-Task Continuation & Hot-Path Speed Upgrade

### Seamless Task Termination vs. Manual Pause
- **Zero-Click New-Task Continuation**: Decoupled **Stop/Cancel Current Task** (`stop_current_tasks` / `source="task_stopped"`) from manual local pause (`⌃⌥Space` / `source="local"`). Clicking **Stop Task** immediately aborts in-flight calls and drains residual parallel RPCs from the terminated turn for `1.5s`, then automatically unlocks so subsequent AI instructions execute without requiring a manual Resume click (`new_task=true` and `resume_if_paused=true` unlock in `0ms`).
- **Pre-Guard `resume_if_paused` Execution**: Fixed `@guarded` ordering in `mac_fast_action` so `resume_if_paused=true` evaluates before guard rejection while preserving local `source="local"` protection against unauthorized remote overrides.

### 5x–25x Hot-Path Latency Optimizations
- **Pure-RAM `CGWindowListCreateImage` Fast-Path**: Captures narrow (`<320px`), background, and busy-app windows directly from `WindowServer` backing textures (`~58ms` vs `3.2s–10.4s` synchronous AX/menu-bar unpark stalls, zero focus theft), with `<1ms` stale-window failover without spawning `/usr/sbin/screencapture`.
- **Pre-OCR `<=1600px` Retina Downscale & Zero-Copy Buffers**: Downscales oversized Retina buffers before neural Vision OCR, removes `22MB` `rgba.tobytes()` copy in `CGDataProvider`, lazy-subsamples `rgb[::8, ::8].std()` only when `ocr_count == 0`, and deduplicates `list_visible_windows` & TCC preflight checks.
- **1-Roundtrip `post_state.interactive_elements` Preview**: Attaches up to 16 interactive native AX controls (`role`, `title`, `x`, `y`) directly inside `mac_fast_action`'s `post_state` (`~5ms`, zero OCR wait) alongside `0ms` already-frontmost AX short-circuit and `40ms` visual settle polling.

## v1.1.0 (2026-12-14) - WeChat & Embedded WebView Smooth UX Upgrade

- **Sticky Global Exclusive Hold**: Preserves smooth foreground lease across LLM thinking gaps for custom-drawn IM/desktop apps (WeChat, WeCom, DingTalk, etc.) until `release_control=true`.
- **Smooth Pixel-Burst WebView Scrolling & Subwindow Targeting**: Upgraded `scroll` to multi-tick `kCGScrollEventUnitPixel` events and automatic content-body targeting on active subwindows (e.g., WeChat Search / Article WebViews).
- **Forgiving Key & Action Aliases**: Case/separator-insensitive paging & navigation keys (`Page Down`, `PgUp`, `Home`, `End`, arrow keys, `Forward Delete`) and action synonyms (`press_key`, `scroll_down`, `tap_text`, `hover`).
- **Uncropped Default Post-Action Captures & 2-Stage Async Render Settle**: Defaulted `diff_screenshot=false` with a `<28%` top-strip anti-sliver guard and two-stage async list render settle detection.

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
