#!/bin/zsh
# mac-hybrid-mcp — One-Line Out-of-the-Box Installer & Auto-Subdomain Launcher for macOS
set -eu
umask 077

REPO_URL="${MCP_REPO_URL:-https://github.com/Drag0ndddd1118/mac-hybrid-mcp.git}"
INSTALL_DIR="${MCP_INSTALL_DIR:-$HOME/Library/Application Support/MacHybridMCP/current/mac-hybrid-mcp}"
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$HOME/.mac-hybrid-mcp/bin:$PATH"

print -u2 "==> [1/4] Checking uv runtime..."
if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi

print -u2 "==> [2/4] Downloading mac-hybrid-mcp..."
mkdir -p "$(dirname "$INSTALL_DIR")"
if [ -d "$INSTALL_DIR/.git" ]; then
  git -C "$INSTALL_DIR" pull --ff-only
else
  rm -rf "$INSTALL_DIR"
  git clone --depth 1 "$REPO_URL" "$INSTALL_DIR"
fi

print -u2 "==> [3/4] Syncing Python 3.12 environment & building menu-bar MacHybridMCP.app..."
cd "$INSTALL_DIR"
uv sync --locked --python 3.12 --extra all
uv run --python 3.12 --extra all mac-hybrid-mcp build-app --output-dir "$HOME/Applications" || true

print -u2 "==> [4/4] Claiming dedicated HTTPS subdomain (SHA-256 PoW) & starting MCP server..."
exec uv run --locked --python 3.12 --extra all mac-hybrid-mcp up --copy-url
