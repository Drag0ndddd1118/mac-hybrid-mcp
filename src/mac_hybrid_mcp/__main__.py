"""模块直接执行入口：支持 `python -m mac_hybrid_mcp` 与 `uv run python -m mac_hybrid_mcp`。"""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
