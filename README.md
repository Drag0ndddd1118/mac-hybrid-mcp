English | [简体中文](README_ZH.md)

# mac-hybrid-mcp

![Version](https://img.shields.io/badge/version-1.2.1-0ea5e9) ![Platform](https://img.shields.io/badge/platform-macOS%2014%2B-111827) ![Python](https://img.shields.io/badge/python-3.11%2B-3776ab) ![License](https://img.shields.io/badge/license-MIT-10b981) ![Languages](https://img.shields.io/badge/i18n-English%20%7C%20%E7%AE%80%E4%BD%93%E4%B8%AD%E6%96%87-6366f1)

Control your Mac from any remote MCP-compatible AI client. Includes zero-config hosted subdomain provisioning, background browser automation, native macOS GUI/OCR control, sandboxed file I/O, AppleScript/JXA app bridges, reusable macros, a native GPU liquid-glass HUD, bilingual (EN/ZH) controls, and instant human takeover. See [CHANGELOG.md](CHANGELOG.md) for release notes and upgrade details.

## One-Command Quick Start (Zero-Config Auto Subdomain)

No Cloudflare account, invite code, or Homebrew setup required. Run one command in Terminal on macOS to bootstrap `uv` + `cloudflared`, solve a local SHA-256 Proof-of-Work to claim a dedicated HTTPS subdomain, build the menu-bar `MacHybridMCP.app`, and copy your `/mcp` URL to the clipboard:

```bash
# Option 1: One-line installer + menu-bar app + automatic HTTPS subdomain
curl -fsSL https://raw.githubusercontent.com/Drag0ndddd1118/mac-hybrid-mcp/main/install.sh | zsh

# Option 2: Clone and run Start.command
git clone https://github.com/Drag0ndddd1118/mac-hybrid-mcp.git && cd mac-hybrid-mcp && ./Start.command
```
## Quick Start

1. Unzip on your Mac. If you use Homebrew, install prerequisites with `brew install uv cloudflared` (skip if already installed).
2. Once you are comfortable exposing remote MCP control over HTTPS, double-click `Start.command`. On first launch, `uv` prepares Python 3.12 and dependencies, claims a hosted tunnel automatically, and copies the `/mcp` endpoint URL to your clipboard. If macOS Gatekeeper blocks the script, run the equivalent command below from the unzipped project directory. Grant **Accessibility**, **Screen Recording**, and **Automation** permissions as prompted.
3. Add a remote MCP server in your AI client using the copied URL. **OAuth** is recommended: enter the local passcode printed in your terminal on the `/login` page. Clients that only support custom headers can use `Authorization: Bearer <token>`. Never paste passcodes, tokens, terminal screenshots, or raw configs into chat.
4. Ask your agent to call `get_runtime_and_presence_status` first to verify connectivity. Click **Take over** on the HUD (or press `⌃⌥Space`) at any time to pause AI control and reclaim your Mac. Press `Ctrl+C` in the terminal to stop a foreground session; stop background services separately if installed.

```bash
uv run --locked --python 3.12 --extra all mac-hybrid-mcp up --copy-url
```

**Data Scope** — The default `standard` policy allows modifying Mac state. Desktop, Documents, Downloads, the workspace directory, and detected cloud-drive folders may be readable. The default writable workspace prefers `MCP_Workspace` inside a detected cloud drive, or falls back to `~/MCP_Workspace` (override via `MCP_WORKSPACE_DIR`). Screenshots, OCR text, web snapshots, and read files are returned to the remote client. Only authorize trusted clients and accounts; consider testing with a dedicated macOS user, browser profile, and sample files first.

**Configuration & Local Mode** — State files resolve in order: explicit `--state-dir`, `MCP_STATE_DIR`, an existing `.env` in the current directory, or `~/.mac-hybrid-mcp` (stored with `0600` permissions). Always package clean source files without your runtime state directory. Run `uv run --extra all mac-hybrid-mcp doctor` to diagnose permissions and dependencies. For local-only `stdio` mode without any tunnel, run `uv run --extra all mac-hybrid-mcp run --transport stdio --tunnel none`.

## Clients & Endpoints

- **Global MCP Clients**: For Gemini, review the [Google Custom Apps documentation](https://support.google.com/gemini/answer/17209137?hl=en). ChatGPT, Claude, Perplexity, Grok, and Mistral Vibe also require plans/versions that support remote MCP servers.
- **Streamable HTTP & SSE Clients**: Clients such as Cherry Studio, LobeChat, TRAE, Feishu, Bailian, and other custom connectors can connect via Streamable HTTP (`/mcp`) or legacy SSE (`/sse`). Copy client configs from the menu bar or run `uv run --extra all mac-hybrid-mcp print-config --client domestic-http --public-url https://your-domain` (note: output may contain your Bearer token).
- **Multi-Chat Task Prompt**: When sharing one Mac across multiple concurrent chats, start each task with:

> Call `get_runtime_and_presence_status(new_task=true)` first, and reuse the returned `task_space` on every subsequent call that supports it. If `needs_tab` is true, open a new tab or ask which existing tab to use. Prefer background browser and file tools. Pause and hand off whenever login, CAPTCHA, form submission, or message sending is required; verify state after resuming to avoid duplicate actions.

## Tunnels & Launch Modes

Pass any of the following flags to `uv run --extra all mac-hybrid-mcp up`:

| Flag | Description |
| --- | --- |
| `--copy-url` | Default `auto` mode reuses a saved tunnel. On first run with `cloudflared` installed, claims a managed subdomain from `https://mcp-claim.drag0ndddd.com` using local SHA-256 PoW and saves credentials locally, falling back to other providers if unavailable. |
| `--tunnel hosted` | Explicitly use the managed subdomain provisioner. Point `--provisioner-url` at your own [Cloudflare Worker](deploy/cloudflare-provisioner-worker.js). Release a claimed subdomain with `mac-hybrid-mcp tunnel-release`. |
| `--tunnel tailscale` | Use an authenticated local Tailscale Funnel/Serve setup. |
| `--tunnel quick` | Use a temporary Cloudflare Quick Tunnel URL (re-pair if the URL changes on restart). |
| `--tunnel cloudflare` | Use your own domain with `MCP_CF_TUNNEL_TOKEN` and `MCP_PUBLIC_URL`. |
| `--tunnel ngrok` | Use local `ngrok` with your configured token/domain. |
| `--human-jitter` | Optional curved mouse motion and natural pauses (API pacing is controlled separately). |

```bash
# Build a lightweight native menu-bar app (keep the project & .venv in place)
uv run --extra all mac-hybrid-mcp build-app --open

# Or install as a login LaunchAgent (avoid running alongside a foreground instance)
uv run --extra all mac-hybrid-mcp service install
```

## Architecture Highlights

- **Resilient Remote Connectivity**: Managed subdomains, end-to-end tunnel watchdog with sleep/wake recovery, sliding 90-day OAuth refresh/revocation, 15s SSE keepalive heartbeats, and a native menu-bar control center.
- **Native GPU HUD & Safe Human Takeover**: CoreAnimation liquid-glass aura, fail-closed visible control verification, idempotent task stop, privacy-shield input release, bilingual EN/ZH UI (auto-detected from macOS locale or switchable in the menu bar), and 0Hz idle sleep.
- **Multi-Session Isolation**: FIFO physical focus lease queue, per-session browser tab slots and DOM refs (`data-mcp-ref-<sid>`), ring-buffered `snapshot_id` coordinate binding, and isolated `task_space` output folders.
- **Multi-Browser & Multi-Drive Pipeline**: Isolated per-`(channel, profile)` CDP pools (Chrome, Edge, Arc, Brave, custom CDP URLs), Ego Lite multi-profile spaces, Safari single-transaction JXA, and multi-account CloudStorage discovery, incremental DOM diffs, same-origin rate-limited `fetch_json`, JPEG screenshots with 50ms Vision offline OCR, Retina `focus_point` zoom, Z-Order sensitive window masking, and pre-action `assert_text` safety locks.
- **Built-in Macros**: Includes parameterized macros such as `im_safe_send`, `feishu_safe_jump`, and `web_api_get`. Always verify recipients and payloads before sending, submitting, or deleting.

## 14 Micro-Kernel Tools & `skill://` Resources

| Tool | Read-Only | Purpose |
| :--- | :--- | :--- |
| `browser_snapshot` | Yes | Lists session-scoped tabs (`open_tabs`) and extracts compact DOM trees via `checkVisibility` + `data-mcp-ref-<sid>` (supports `incremental=True` and `shared:` slots). |
| `browser_action` | No | Operates in a dedicated background AI browser window: same-origin `fetch_json`, user-tab whitelist protection, automatic LRU/TTL tab GC, `cleanup_ai_tabs`, and single-transaction Safari JXA. |
| `pro_app_bridge` | No | Loads built-in/custom `app_skills/*.md`, reflects native app `sdef` scripting dictionaries, and runs sandbox-checked JXA/AppleScript. |
| `trigger_app_menu` | No | Enumerates or invokes multi-level native menu-bar items in the background without stealing focus. |
| `run_hybrid_pipeline` | No | Executes multi-step cross-engine workflows (browser + app scripts + desktop actions + file I/O) in one turn while preventing idle sleep. |
| `manage_action_macros` | No | Manages and replays hot-path parameterized macros (`im_safe_send`, `feishu_safe_jump`, `web_api_get`). |
| `list_mac_windows_and_ui` | Yes | Lists windows in Z-Order and inspects accessibility trees, automatically falling back to local Vision OCR for custom-drawn apps. |
| `look_at_mac_screen` | Yes | Captures high-compatibility JPEG + compact Vision OCR with 16-slot `snapshot_id` coordinate binding and optional Retina `focus_point` magnification. |
| `mac_fast_action` | No | Runs batched native GUI actions under a FIFO sliding focus lease, supporting `snapshot_id` clicks, `wait_for_text`, `assert_text` / `forbid_text` guards, and direct focus typing. |
| `read_or_browse_path` | Yes | Lists allowed directories, extracts document text, or returns `[metadata + OCR JSON, JPEG image]` for images while blocking credential leaks. |
| `write_workspace_file` | No | Writes text, `.xlsx`/`.docx`, or atomically copies/moves directories inside `MCP_Workspace` by default (supports `task_space` isolation and `expected_sha256` optimistic locking; extra write/move roots require explicit `MCP_WRITABLE_ROOTS` / independent `MCP_MOVABLE_ROOTS` opt-in). |
| `run_terminal_command` | No | Executes non-interactive commands inside sandboxed `MCP_TERMINAL_ROOTS` (`workspace` only by default), blocking privilege escalation, Keychain/GUI escapes, `~`/`.ssh`/`.env` access, and stripping/redacting secrets. |
| `request_user_handoff` | No | Opens a non-modal liquid-glass handoff capsule with privacy shield and warm-gold aura for logins/CAPTCHAs; returns `approved` only after explicit user confirmation. |
| `get_runtime_and_presence_status` | No | Inspects or updates coexistence mode, tunnel health, focus lease queue, managed tabs, HUD state, and human-jitter settings. |

## Acceptable Use & Disclaimer

1. **Intended Use**: Built on the open Model Context Protocol (MCP) standard for personal productivity, accessibility, and authorized local application and workflow automation.
2. **Prohibited Abuse**: Connect only through official custom MCP / Connector interfaces provided by AI vendors. Do not use this project to reverse-proxy unauthorized third-party AI web interfaces, scrape restricted data, or bypass CAPTCHA/security controls.
3. **Use at Your Own Risk**: Provided "AS IS" under the MIT License. You are solely responsible for permission levels, public tunnel exposure, and all actions executed by connected AI agents on your device.

## License

MIT License

## Contributing & License

Contributions are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md) ([中文贡献指南](CONTRIBUTING_ZH.md)). Released under the [MIT License](LICENSE).
