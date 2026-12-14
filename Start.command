#!/bin/zsh
set -eu
umask 077
cd -- "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$HOME/.mac-hybrid-mcp/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
  print -u2 "[mac-hybrid-mcp] First run: installing uv package manager to ~/.local/bin ..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi
print -u2 "[mac-hybrid-mcp] Starting remote MCP server (auto-claiming free HTTPS subdomain & copying /mcp URL to clipboard)..."
print -u2 "[mac-hybrid-mcp] Keep your passcode and token private. Press Ctrl+C in this window to stop."
exec uv run --locked --python 3.12 --extra all mac-hybrid-mcp up --copy-url
