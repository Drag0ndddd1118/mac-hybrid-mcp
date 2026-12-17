"""受控最小权限终端命令执行器（terminal.py）：
1. 默认仅允许在 `workspace`（或 `MCP_TERMINAL_ROOTS` 显式授权的目录）内运行非交互式命令；
2. 禁止越界访问 `~` / `$HOME` / `.ssh` / `.env` / 钥匙串与系统管理命令（`sudo` / `security` / `osascript` / `launchctl` 等）；
3. 自动剥离服务端令牌与常见云端 API 密钥环境变量，并在返回前脱敏输出，支持进程组级超时清理。
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

from .browser_v126_ext import resolve_multi_drive_path
from .config import AppConfig, filter_roots_by_allowlist
from .files import safe_resolve
from .security import SecurityGateway, SecurityViolationError
from .session_mux import normalize_session_token, resolve_effective_session_id

_STRIPPED_ENV_EXACT: frozenset[str] = frozenset({
    "PYTHONPATH",
    "PYTHONHOME",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "HF_TOKEN",
    "HUGGINGFACE_HUB_TOKEN",
    "NPM_TOKEN",
    "PYPI_TOKEN",
    "DOCKER_PASSWORD",
    "CLOUDFLARE_API_TOKEN",
    "NGROK_AUTHTOKEN",
})

_STRIPPED_ENV_PREFIXES: tuple[str, ...] = (
    "MCP_",
    "AWS_",
    "AZURE_",
    "GCP_",
    "GOOGLE_APPLICATION_",
    "DIGITALOCEAN_",
)


def _truncate_text(text: str, limit: int) -> tuple[str, bool]:
    if limit <= 0 or len(text) <= limit:
        return text, False
    head = max(0, limit - 48)
    return text[:head] + f"\n...[truncated {len(text) - head} chars]", True


class SandboxedTerminalRunner:
    """Least-privilege subprocess terminal runner scoped to `MCP_TERMINAL_ROOTS` (default: `workspace`)."""

    def __init__(self, config: AppConfig, security: SecurityGateway):
        self.config = config
        self.security = security

    def _effective_browse_roots(self) -> dict[str, Path]:
        roots = dict(self.config.browse_roots)
        roots.setdefault("workspace", self.config.workspace_dir)
        return roots

    def allowed_terminal_roots(self) -> dict[str, Path]:
        all_r = self._effective_browse_roots()
        pats = getattr(self.config, "terminal_roots", {"workspace"}) or {"workspace"}
        return filter_roots_by_allowlist(all_r, pats, self.security.profile)

    def resolve_cwd(self, root: str = "workspace", rel_cwd: str = "", task_space: str = "") -> tuple[str, Path]:
        clean_root = (root or "workspace").strip().lower()
        all_roots = self._effective_browse_roots()
        allowed = self.allowed_terminal_roots()

        if self.security.profile != "unrestricted" and clean_root not in allowed:
            raise SecurityViolationError(
                f"安全沙盒拦截：终端目录 root={clean_root!r} 未获授权（当前允许：{sorted(allowed.keys())}；如需扩展可配置 MCP_TERMINAL_ROOTS）"
            )

        target_map = all_roots if self.security.profile == "unrestricted" else allowed
        eff_root, base_dir, eff_rel = resolve_multi_drive_path(clean_root, rel_cwd or "", target_map, for_write=False)
        if eff_root == "workspace":
            base_dir.mkdir(parents=True, exist_ok=True)

        clean_rel = (eff_rel or "").strip().lstrip("/")
        resolved = safe_resolve(base_dir, clean_rel)

        # If caller gave a relative path that exists only under their task_space dir, resolve there automatically.
        if eff_root == "workspace" and not resolved.exists():
            eff_sid = resolve_effective_session_id(task_space)
            norm_space = normalize_session_token(str(task_space or eff_sid or "").strip(), fallback="")
            if norm_space and norm_space not in ("local", "default"):
                ts_root = safe_resolve(base_dir, norm_space)
                if ts_root.is_dir():
                    ts_cand = safe_resolve(ts_root, clean_rel)
                    if ts_cand.exists():
                        resolved = ts_cand

        if not resolved.is_dir():
            raise FileNotFoundError(f"终端工作目录不存在：{resolved}")
        return eff_root, resolved

    def _build_sanitized_env(self) -> dict[str, str]:
        env: dict[str, str] = {}
        for k, v in os.environ.items():
            ku = k.upper()
            if ku in _STRIPPED_ENV_EXACT or any(ku.startswith(pfx) for pfx in _STRIPPED_ENV_PREFIXES):
                continue
            env[k] = v

        home = Path.home()
        extra_bins = [
            str(home / ".elan" / "bin"),
            str(home / ".cargo" / "bin"),
            str(home / ".local" / "bin"),
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        ]
        existing_parts = [p for p in env.get("PATH", "").split(":") if p and ".mac-hybrid-mcp" not in p]
        merged: list[str] = []
        seen: set[str] = set()
        for item in [*extra_bins, *existing_parts]:
            if item not in seen:
                seen.add(item)
                merged.append(item)
        env["PATH"] = ":".join(merged)
        env.setdefault("LANG", "en_US.UTF-8")
        env.setdefault("TERM", "xterm-256color")
        return env

    def run_command(
        self,
        command: str,
        *,
        root: str = "workspace",
        rel_cwd: str = "",
        timeout_sec: int = 60,
        max_output_chars: int = 20000,
        task_space: str = "",
    ) -> dict[str, Any]:
        if not getattr(self.config, "allow_terminal", True) and self.security.profile != "unrestricted":
            raise SecurityViolationError("安全策略已禁用终端命令执行（MCP_ALLOW_TERMINAL=false）")

        self.security.check_mutation_allowed("run_terminal_command")
        eff_root, cwd_path = self.resolve_cwd(root=root, rel_cwd=rel_cwd, task_space=task_space)
        allowed_roots = self._effective_browse_roots() if self.security.profile == "unrestricted" else self.allowed_terminal_roots()
        safe_cwd = self.security.check_terminal_command_allowed(
            command=command,
            cwd=cwd_path,
            allowed_roots=allowed_roots,
            allowed_commands=getattr(self.config, "terminal_allowed_commands", ()),
        )

        max_to = max(5, min(600, int(getattr(self.config, "terminal_max_timeout_sec", 300))))
        eff_timeout = max(1, min(max_to, int(timeout_sec)))
        eff_limit = max(1000, min(60000, int(max_output_chars)))

        shell_bin = "/bin/zsh" if Path("/bin/zsh").is_file() else "/bin/sh"
        proc = subprocess.Popen(
            [shell_bin, "-c", command],
            cwd=str(safe_cwd),
            env=self._build_sanitized_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )

        started = time.perf_counter()
        timed_out = False
        try:
            raw_out, raw_err = proc.communicate(timeout=eff_timeout)
            rc = int(proc.returncode)
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                rem_out, rem_err = proc.communicate(timeout=2)
            except Exception:
                rem_out, rem_err = "", ""
            raw_out = (exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")) + (rem_out or "")
            raw_err = (exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")) + (rem_err or "")
            rc = -9

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        extra_secrets = (
            getattr(self.config, "passcode", ""),
            getattr(self.config, "bearer_token", ""),
            getattr(self.config, "cf_tunnel_token", ""),
            getattr(self.config, "ngrok_authtoken", ""),
        )
        red_out = self.security.redact_terminal_output(raw_out, extra_secrets=extra_secrets)
        red_err = self.security.redact_terminal_output(raw_err, extra_secrets=extra_secrets)
        stdout_text, out_trunc = _truncate_text(red_out, eff_limit)
        stderr_text, err_trunc = _truncate_text(red_err, eff_limit)

        return {
            "ok": (not timed_out) and rc == 0,
            "exit_code": rc,
            "timed_out": timed_out,
            "elapsed_ms": elapsed_ms,
            "root": eff_root,
            "cwd": str(safe_cwd),
            "stdout": stdout_text,
            "stderr": stderr_text,
            "truncated": bool(out_trunc or err_trunc),
        }
