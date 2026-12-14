"""orjson 极速 JSON 序列化封装与带 10 MiB 自动滚动轮转、键名子串匹配及内联密钥正则擦除的本地 0600 脱敏审计日志（audit.jsonl）。"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

try:
    import orjson as _orjson
except ImportError:
    _orjson = None


def fast_dumps(obj: Any, indent: bool = False) -> str:
    if _orjson is not None:
        opts = _orjson.OPT_INDENT_2 if indent else 0
        try:
            return _orjson.dumps(obj, option=opts).decode("utf-8")
        except TypeError:
            pass
    return json.dumps(obj, ensure_ascii=False, indent=2 if indent else None, default=str)


def fast_loads(data: str | bytes) -> Any:
    if _orjson is not None:
        return _orjson.loads(data)
    return json.loads(data)


_SENSITIVE_KEY_SUBSTRINGS: tuple[str, ...] = (
    "passcode",
    "password",
    "passwd",
    "token",
    "secret",
    "authorization",
    "api_key",
    "apikey",
    "credential",
    "private_key",
    "cookie",
)
_EXACT_SENSITIVE_KEYS: frozenset[str] = frozenset({"pin", "key"})
_INLINE_SECRET_RE = re.compile(
    r"(?:mcp_sk_[A-Za-z0-9_\-]{8,}|Bearer\s+[A-Za-z0-9._\-~/+=]{10,})",
    flags=re.IGNORECASE,
)


def scrub_inline_secrets(text: str) -> str:
    """擦除任意字符串或异常消息中可能夹带的 `mcp_sk_...` 或 `Bearer ...` 密钥明文。"""
    if not text:
        return text
    return _INLINE_SECRET_RE.sub("***REDACTED_TOKEN***", text)


def _is_sensitive_key(key_name: str) -> bool:
    kl = (key_name or "").strip().lower()
    if not kl:
        return False
    if kl in _EXACT_SENSITIVE_KEYS:
        return True
    return any(sub in kl for sub in _SENSITIVE_KEY_SUBSTRINGS)


def _redact_payload(val: Any, key_name: str = "") -> Any:
    kl = (key_name or "").strip().lower()
    if kl == "text" and isinstance(val, str):
        return f"<len={len(val)}>"
    if _is_sensitive_key(kl) and val is not None:
        return "***REDACTED***"
    if isinstance(val, dict):
        return {k: _redact_payload(v, str(k)) for k, v in val.items()}
    if isinstance(val, list):
        return [_redact_payload(x, key_name) for x in val[:25]]
    if isinstance(val, str):
        cleaned = scrub_inline_secrets(val)
        if len(cleaned) > 300:
            return cleaned[:300] + f"...(+{len(cleaned) - 300} chars)"
        return cleaned
    return val


def rotate_log_file_if_needed(
    log_path: Path,
    max_bytes: int = 10 * 1024 * 1024,
    max_backups: int = 3,
) -> bool:
    """对本地日志执行多代体积轮转（.1 .. .N），全程保持 0600 权限防止长期无人值守磁盘膨胀。"""
    if not log_path.is_file():
        return False
    try:
        limit = max(256, int(max_bytes))
        keep = max(1, int(max_backups))
        if log_path.stat().st_size < limit:
            return False
        for idx in range(keep - 1, 0, -1):
            older = log_path.with_name(f"{log_path.name}.{idx}")
            newer = log_path.with_name(f"{log_path.name}.{idx + 1}")
            if older.is_file():
                os.replace(older, newer)
                newer.chmod(0o600)
        first_bak = log_path.with_name(f"{log_path.name}.1")
        os.replace(log_path, first_bak)
        first_bak.chmod(0o600)
        return True
    except OSError:
        return False


class AuditLogger:
    """带多代体积上限自动滚动（默认 10 MiB x 3 份）的本地 0600 脱敏审计日志。"""

    DEFAULT_MAX_BYTES = 10 * 1024 * 1024  # 10 MiB

    def __init__(self, log_path: Path, max_bytes: int = DEFAULT_MAX_BYTES, max_backups: int = 3):
        self.log_path = log_path
        self.max_bytes = max(256, int(max_bytes))
        self.max_backups = max(1, int(max_backups))
        self._lock = threading.Lock()

    def _rotate_if_needed_locked(self) -> None:
        rotate_log_file_if_needed(self.log_path, max_bytes=self.max_bytes, max_backups=self.max_backups)

    def record(self, tool: str, mode: str, ok: bool, params: dict[str, Any] | None = None, detail: str = "") -> None:
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "tool": tool,
            "mode": mode,
            "ok": ok,
            "params": _redact_payload(params or {}),
        }
        if detail:
            entry["detail"] = scrub_inline_secrets(str(detail))[:300]
        line = fast_dumps(entry, indent=False) + "\n"
        with self._lock:
            try:
                self._rotate_if_needed_locked()
                is_new = not self.log_path.exists()
                with self.log_path.open("a", encoding="utf-8") as f:
                    f.write(line)
                if is_new:
                    self.log_path.chmod(0o600)
            except OSError:
                pass
