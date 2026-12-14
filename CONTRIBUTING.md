English | [简体中文](CONTRIBUTING_ZH.md)

# Contributing to mac-hybrid-mcp

Issues and Pull Requests are welcome! To keep the micro-kernel lightweight, fast, and secure, please follow these conventions:

## 1. Zero-Code App Skills (Recommended)

If you know the JXA / AppleScript object model or menu paths for a macOS app (e.g., Capture One, OmniGraffle, Logic Pro, Stata, Blender, WPS):

1. Copy `src/mac_hybrid_mcp/app_skills/_TEMPLATE.md` to `src/mac_hybrid_mcp/app_skills/<app_id>.md`.
2. Fill in `skill`, `app`, `keywords`, and a one-line `summary` in the YAML frontmatter.
3. **Security Rule**: Example JXA / AppleScript snippets must **never** call `doShellScript`, `do shell script`, `NSTask`, or arbitrary shell commands (blocked by the sandbox).

## 2. Core Engine Guidelines

- **Avoid Tool Bloat**: Do not add top-level `@mcp.tool()` endpoints for narrow single-app actions; keep the core tool surface compact. Read-only tools must declare `ToolAnnotations(read_only_hint=True)`.
- **Module Boundaries**:
  - `src/mac_hybrid_mcp/macos/ax.py`: Window discovery, Z-Order, accessibility trees, and menu-bar traversal.
  - `src/mac_hybrid_mcp/macos/input.py`: Quartz virtual keycodes, Bezier cursor trajectories, and clipboard backup/restore.
  - `src/mac_hybrid_mcp/macos/vision.py`: In-memory capture, Z-Order privacy masking, frame-diff cropping, SoM, and Vision OCR.
  - `src/mac_hybrid_mcp/control_strings.py`: Shared EN/ZH localization for HUD, menu bar, and in-page controls.
  - `src/mac_hybrid_mcp/security.py`: All new state-mutating entry points must pass through `SecurityGateway`.
- **Pre-Commit Verification**:
  ```bash
  uv sync --extra all --extra dev
  uv run pytest -v
  ```
