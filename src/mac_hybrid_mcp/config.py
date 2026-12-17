"""全局配置、内置泛域名自动发号器配置、多账号云盘自动发现、长效 OAuth 滑动续期、多对话焦点租约与双模鉴权管理（v1.7.1 / v1.2.6）。"""

from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from dotenv import load_dotenv

from .browser_v126_ext import discover_all_cloud_drive_roots, parse_extra_browse_roots

logger = logging.getLogger("mac_hybrid_mcp.config")

MIN_BEARER_TOKEN_LEN = 24
DEFAULT_PROVISIONER_URL = "https://mcp-claim.drag0ndddd.com"

DEFAULT_TRUSTED_REDIRECT_HOSTS: tuple[str, ...] = (
    "google.com",
    "googleusercontent.com",
    "chatgpt.com",
    "openai.com",
    "perplexity.ai",
    "mistral.ai",
    "grok.com",
    "x.ai",
    "claude.ai",
    "anthropic.com",
    "copilot.microsoft.com",
    "microsoft.com",
    "cursor.com",
    "cursor.sh",
    "vscode.dev",
)

DEFAULT_TRUSTED_CUSTOM_SCHEMES: tuple[str, ...] = (
    "cursor",
    "vscode",
    "vscode-insiders",
    "claude",
    "perplexity",
    "mistral",
    "grok",
)

DEFAULT_ALLOWED_WEB_ORIGINS: tuple[str, ...] = (
    "https://gemini.google.com",
    "https://aistudio.google.com",
    "https://chatgpt.com",
    "https://www.perplexity.ai",
    "https://perplexity.ai",
    "https://enterprise.perplexity.ai",
    "https://chat.mistral.ai",
    "https://grok.com",
    "https://claude.ai",
    "https://copilotstudio.microsoft.com",
    "https://www.cursor.com",
    "https://vscode.dev",
    "http://127.0.0.1:*",
    "http://localhost:*",
)


def resolve_default_state_dir(
    explicit_state_dir: Path | None = None,
    cwd: Path | None = None,
    home: Path | None = None,
) -> Path:
    if explicit_state_dir is not None:
        target = explicit_state_dir.expanduser().resolve()
        target.mkdir(parents=True, exist_ok=True)
        return target

    env_dir = os.environ.get("MCP_STATE_DIR", "").strip()
    if env_dir:
        target = Path(env_dir).expanduser().resolve()
        target.mkdir(parents=True, exist_ok=True)
        return target

    eff_cwd = (cwd or Path.cwd()).resolve()
    if (eff_cwd / ".env").is_file():
        return eff_cwd

    eff_home = (home or Path.home()).expanduser().resolve()
    default_home_dir = eff_home / ".mac-hybrid-mcp"
    default_home_dir.mkdir(parents=True, exist_ok=True)
    try:
        default_home_dir.chmod(0o700)
    except OSError:
        pass
    return default_home_dir


def _discover_cloud_drive_root(home: Path | None = None) -> Path | None:
    primary, _ = discover_all_cloud_drive_roots(home=home)
    return primary



def parse_root_allowlist(raw_spec: str, default: set[str] | None = None) -> set[str]:
    """Parse comma-separated root allowlist (e.g. 'workspace,drive*,movies' or '*')."""
    base = set(default) if default is not None else {"workspace"}
    clean = (raw_spec or "").strip()
    if not clean:
        return base
    tokens = {tok.strip().lower() for tok in clean.split(",") if tok.strip()}
    tokens.add("workspace")
    return tokens


def filter_roots_by_allowlist(
    all_roots: dict[str, Path],
    patterns: set[str] | list[str] | tuple[str, ...],
    security_profile: str = "standard",
) -> dict[str, Path]:
    """Return subset of `all_roots` permitted for writing or source-moving under `security_profile`."""
    prof = (security_profile or "standard").strip().lower()
    if prof == "readonly":
        return {}
    if prof == "unrestricted":
        return dict(all_roots)
    norm_pats = {str(p).strip().lower() for p in (patterns or {"workspace"}) if str(p).strip()}
    norm_pats.add("workspace")
    if "*" in norm_pats or "all" in norm_pats:
        return dict(all_roots)
    allowed: dict[str, Path] = {}
    for k, v in all_roots.items():
        kl = k.lower()
        if kl in norm_pats:
            allowed[k] = v
            continue
        for pat in norm_pats:
            if pat.endswith("*") and kl.startswith(pat[:-1]):
                allowed[k] = v
                break
    return allowed


@dataclass
class AppConfig:
    state_dir: Path
    env_file: Path
    oauth_state_file: Path
    macros_file: Path
    audit_log_file: Path

    transport: str = "stdio"
    host: str = "127.0.0.1"
    port: int = 8765
    public_url: str = "http://127.0.0.1:8765"
    passcode: str = ""
    bearer_token: str = ""
    oauth_access_ttl_sec: int = 7 * 24 * 3600
    oauth_refresh_ttl_sec: int = 90 * 24 * 3600
    enable_legacy_sse: bool = True
    sse_keepalive_sec: float = 15.0
    require_screen_pairing_code: bool = False
    extra_redirect_hosts: list[str] = field(default_factory=list)

    tunnel_provider: str = "none"
    tunnel_proxy_policy: str = "auto"
    provisioner_url: str = DEFAULT_PROVISIONER_URL
    invite_code: str = ""
    cf_tunnel_token: str = ""
    cf_config_path: str = ""
    ngrok_domain: str = ""
    ngrok_authtoken: str = ""

    idle_threshold_sec: float = 12.0
    auto_resume_idle_sec: float = 3.0
    micro_slice_idle_sec: float = 4.5
    micro_slice_wait_timeout_sec: float = 18.0
    focus_lease_sec: float = 1.8
    sticky_exclusive_sec: float = 35.0

    allow_remote_controls: bool = False
    allow_remote_resume: bool = False
    hud_enabled: bool = True
    hud_hide_from_capture: bool = False
    vision_max_dimension: int = 1568
    image_format: str = "jpeg"
    human_jitter: bool = False

    browser_backend: str = "auto"
    cdp_endpoint: str = "chrome"
    dedicated_ai_window: bool = True
    max_ai_tabs: int = 6
    ai_tab_ttl_sec: float = 600.0

    security_profile: str = "standard"
    touch_id_approval: bool = False
    privacy_redact: bool = True
    allow_terminal: bool = True
    allow_terminal_app: bool = False
    terminal_roots: set[str] = field(default_factory=lambda: {"workspace"})
    terminal_allowed_commands: list[str] = field(default_factory=list)
    terminal_max_timeout_sec: int = 300

    workspace_dir: Path = field(default_factory=lambda: Path.home() / "MCP_Workspace")
    browse_roots: dict[str, Path] = field(default_factory=dict)
    writable_roots: set[str] = field(default_factory=lambda: {"workspace"})
    movable_roots: set[str] = field(default_factory=lambda: {"workspace"})

    @classmethod
    def load(cls, state_dir: Path | None = None) -> "AppConfig":
        base = resolve_default_state_dir(explicit_state_dir=state_dir)
        env_file = base / ".env"
        if env_file.exists():
            try:
                env_file.chmod(0o600)
            except OSError:
                pass
            load_dotenv(env_file, override=False)

        transport = os.environ.get("MCP_TRANSPORT", "stdio").strip().lower()
        tunnel_provider = os.environ.get("MCP_TUNNEL", "none").strip().lower()
        if tunnel_provider not in ("", "none"):
            transport = "http"

        host = os.environ.get("MCP_HOST", "127.0.0.1").strip()
        port = int(os.environ.get("MCP_PORT", "8765"))
        public_url = os.environ.get("MCP_PUBLIC_URL", f"http://{host}:{port}").strip().rstrip("/")

        is_http = transport == "http"
        passcode = cls._get_or_create_passcode(env_file, create_if_missing=is_http)
        bearer_token = cls._get_or_create_bearer_token(env_file, create_if_missing=is_http)
        access_ttl = max(300, int(os.environ.get("MCP_OAUTH_ACCESS_TTL_SEC", str(7 * 24 * 3600))))
        refresh_ttl = max(3600, int(os.environ.get("MCP_OAUTH_REFRESH_TTL_SEC", str(90 * 24 * 3600))))
        enable_legacy_sse = os.environ.get("MCP_ENABLE_LEGACY_SSE", "true").lower() not in ("0", "false", "no")
        sse_keepalive = max(0.0, float(os.environ.get("MCP_SSE_KEEPALIVE_SEC", "15.0")))

        require_pairing = os.environ.get("MCP_REQUIRE_SCREEN_PAIRING_CODE", "false").lower() in ("1", "true", "yes")
        extra_hosts = [
            h.strip().lower().lstrip(".")
            for h in os.environ.get("MCP_EXTRA_REDIRECT_HOSTS", "").split(",")
            if h.strip()
        ]

        tunnel_proxy_policy = os.environ.get("MCP_TUNNEL_PROXY", "auto").strip()
        provisioner_url = (
            os.environ.get("MCP_PROVISIONER_URL", "").strip()
            or cls._read_env_key_from_file(env_file, "MCP_PROVISIONER_URL")
            or DEFAULT_PROVISIONER_URL
        ).rstrip("/")
        invite_code = (
            os.environ.get("MCP_INVITE_CODE", "").strip()
            or cls._read_env_key_from_file(env_file, "MCP_INVITE_CODE")
        )
        cf_tunnel_token = os.environ.get("MCP_CF_TUNNEL_TOKEN", "").strip() or cls._read_env_key_from_file(env_file, "MCP_CF_TUNNEL_TOKEN")
        cf_config_path = os.environ.get("MCP_CF_CONFIG", "").strip()
        ngrok_domain = os.environ.get("MCP_NGROK_DOMAIN", "").strip()
        ngrok_authtoken = os.environ.get("MCP_NGROK_AUTHTOKEN", "").strip()

        idle_sec = max(2.0, float(os.environ.get("MCP_IDLE_THRESHOLD_SEC", "12")))
        resume_sec = max(0.3, float(os.environ.get("MCP_AUTO_RESUME_IDLE_SEC", "3.0")))
        slice_sec = max(1.0, float(os.environ.get("MCP_MICRO_SLICE_IDLE_SEC", "4.5")))
        lease_sec = max(0.0, min(30.0, float(os.environ.get("MCP_FOCUS_LEASE_SEC", "1.8"))))
        hud_enabled = os.environ.get("MCP_HUD", "true").lower() not in ("0", "false", "no", "off")
        hud_hide_from_capture = os.environ.get("MCP_HUD_HIDE_FROM_CAPTURE", "false").lower() in ("1", "true", "yes", "on")
        vision_max_dim = max(0, int(os.environ.get("MCP_VISION_MAX_DIM", "1568")))
        raw_img_fmt = os.environ.get("MCP_IMAGE_FORMAT", "jpeg").strip().lower()
        img_fmt = "webp" if raw_img_fmt == "webp" else "jpeg"
        human_jitter = os.environ.get("MCP_HUMAN_JITTER", "false").lower() in ("1", "true", "yes")

        browser_backend = os.environ.get("MCP_BROWSER_BACKEND", "auto").strip().lower()
        cdp_endpoint = os.environ.get("MCP_CDP_ENDPOINT", "chrome").strip()
        dedicated_ai_win = os.environ.get("MCP_DEDICATED_AI_WINDOW", "true").lower() not in ("0", "false", "no", "off")
        max_ai_tabs = max(1, min(30, int(os.environ.get("MCP_MAX_AI_TABS", "6"))))
        ai_tab_ttl = max(30.0, float(os.environ.get("MCP_AI_TAB_TTL_SEC", "600")))

        sec_profile = os.environ.get("MCP_SECURITY_PROFILE", "standard").strip().lower()
        if sec_profile not in ("readonly", "standard", "unrestricted"):
            sec_profile = "standard"
        touch_id = os.environ.get("MCP_TOUCH_ID_APPROVAL", "false").lower() in ("1", "true", "yes")
        privacy_redact = os.environ.get("MCP_PRIVACY_REDACT", "true").lower() not in ("0", "false", "no")
        allow_terminal = os.environ.get("MCP_ALLOW_TERMINAL", "true").lower() not in ("0", "false", "no", "off")
        allow_terminal_app = os.environ.get("MCP_ALLOW_TERMINAL_APP", "false").lower() in ("1", "true", "yes", "on")
        terminal_roots = parse_root_allowlist(os.environ.get("MCP_TERMINAL_ROOTS", ""), default={"workspace"})
        terminal_allowed_commands = [
            c.strip().lower()
            for c in os.environ.get("MCP_TERMINAL_ALLOWED_COMMANDS", "").split(",")
            if c.strip()
        ]
        terminal_max_timeout_sec = max(5, min(600, int(os.environ.get("MCP_TERMINAL_MAX_TIMEOUT_SEC", "300"))))

        drive_root, extra_cloud_roots = discover_all_cloud_drive_roots()
        ws_env = os.environ.get("MCP_WORKSPACE_DIR", "").strip()
        if ws_env:
            workspace_dir = Path(ws_env).expanduser().resolve()
        elif drive_root is not None:
            workspace_dir = drive_root / "MCP_Workspace"
        else:
            workspace_dir = Path.home() / "MCP_Workspace"

        roots: dict[str, Path] = {
            "workspace": workspace_dir,
            "desktop": Path.home() / "Desktop",
            "downloads": Path.home() / "Downloads",
            "documents": Path.home() / "Documents",
            "movies": Path.home() / "Movies",
            "music": Path.home() / "Music",
            "pictures": Path.home() / "Pictures",
        }
        roots.update(extra_cloud_roots)
        if drive_root is not None:
            roots["drive"] = drive_root

        for env_k in ("MCP_EXTRA_BROWSE_ROOTS", "MCP_EXTRA_READ_ROOTS"):
            roots.update(parse_extra_browse_roots(os.environ.get(env_k, "")))
        extra_roots_raw = ""
        if extra_roots_raw:
            for item in extra_roots_raw.split(","):
                if ":" in item:
                    alias, p_str = item.split(":", 1)
                    roots[alias.strip()] = Path(p_str.strip()).expanduser().resolve()

        return cls(
            state_dir=base,
            env_file=env_file,
            oauth_state_file=base / ".oauth_state.json",
            macros_file=base / ".macros.json",
            audit_log_file=base / "audit.jsonl",
            transport=transport,
            host=host,
            port=port,
            public_url=public_url,
            passcode=passcode,
            bearer_token=bearer_token,
            oauth_access_ttl_sec=access_ttl,
            oauth_refresh_ttl_sec=refresh_ttl,
            enable_legacy_sse=enable_legacy_sse,
            sse_keepalive_sec=sse_keepalive,
            require_screen_pairing_code=require_pairing,
            extra_redirect_hosts=extra_hosts,
            tunnel_provider=tunnel_provider,
            tunnel_proxy_policy=tunnel_proxy_policy,
            provisioner_url=provisioner_url,
            invite_code=invite_code,
            cf_tunnel_token=cf_tunnel_token,
            cf_config_path=cf_config_path,
            ngrok_domain=ngrok_domain,
            ngrok_authtoken=ngrok_authtoken,
            idle_threshold_sec=idle_sec,
            auto_resume_idle_sec=resume_sec,
            micro_slice_idle_sec=slice_sec,
            focus_lease_sec=lease_sec,
            sticky_exclusive_sec=max(0.0, min(300.0, float(os.environ.get("MCP_STICKY_EXCLUSIVE_SEC", "35.0")))),
            hud_enabled=hud_enabled,
            hud_hide_from_capture=hud_hide_from_capture,
            allow_remote_controls=os.environ.get("MCP_ALLOW_REMOTE_CONTROLS", "false").lower() in ("1", "true", "yes"),
            allow_remote_resume=os.environ.get("MCP_ALLOW_REMOTE_RESUME", "false").lower() in ("1", "true", "yes"),
            vision_max_dimension=vision_max_dim,
            image_format=img_fmt,
            human_jitter=human_jitter,
            browser_backend=browser_backend,
            cdp_endpoint=cdp_endpoint,
            dedicated_ai_window=dedicated_ai_win,
            max_ai_tabs=max_ai_tabs,
            ai_tab_ttl_sec=ai_tab_ttl,
            security_profile=sec_profile,
            touch_id_approval=touch_id,
            privacy_redact=privacy_redact,
            allow_terminal=allow_terminal,
            allow_terminal_app=allow_terminal_app,
            terminal_roots=terminal_roots,
            terminal_allowed_commands=terminal_allowed_commands,
            terminal_max_timeout_sec=terminal_max_timeout_sec,
            workspace_dir=workspace_dir,
            browse_roots=roots,
            writable_roots=parse_root_allowlist(os.environ.get("MCP_WRITABLE_ROOTS", ""), default={"workspace"}),
            movable_roots=parse_root_allowlist(
                os.environ.get("MCP_MOVABLE_ROOTS", ""),
                default={"workspace"},
            ),
        )

    @staticmethod
    def _read_env_key_from_file(env_file: Path, key: str) -> str:
        if not env_file.exists():
            return ""
        prefix = f"{key}="
        for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith(prefix):
                return line.split("=", 1)[1].strip()
        return ""

    @staticmethod
    def _append_env_key_to_file(env_file: Path, key: str, val: str) -> None:
        fd = os.open(env_file, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(f"\n{key}={val}\n")
        try:
            env_file.chmod(0o600)
        except OSError:
            pass

    @classmethod
    def _get_or_create_passcode(cls, env_file: Path, create_if_missing: bool) -> str:
        p = os.environ.get("MCP_PASSCODE", "").strip() or cls._read_env_key_from_file(env_file, "MCP_PASSCODE")
        if p:
            os.environ["MCP_PASSCODE"] = p
            return p
        if not create_if_missing:
            return ""
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
        p = "".join(secrets.choice(alphabet) for _ in range(16))
        cls._append_env_key_to_file(env_file, "MCP_PASSCODE", p)
        os.environ["MCP_PASSCODE"] = p
        return p

    @classmethod
    def _get_or_create_bearer_token(cls, env_file: Path, create_if_missing: bool) -> str:
        raw = os.environ.get("MCP_BEARER_TOKEN", "").strip() or cls._read_env_key_from_file(env_file, "MCP_BEARER_TOKEN")
        if raw.lower() in ("disabled", "off", "false", "none"):
            return ""
        if raw:
            if len(raw) < MIN_BEARER_TOKEN_LEN:
                logger.warning(
                    "MCP_BEARER_TOKEN 长度不足 %d 位高熵安全下限，已忽略该弱 Token（请清空以自动生成 256-bit 密钥）",
                    MIN_BEARER_TOKEN_LEN,
                )
                return ""
            os.environ["MCP_BEARER_TOKEN"] = raw
            return raw
        if not create_if_missing:
            return ""
        tok = f"mcp_sk_{secrets.token_urlsafe(32)}"
        cls._append_env_key_to_file(env_file, "MCP_BEARER_TOKEN", tok)
        os.environ["MCP_BEARER_TOKEN"] = tok
        return tok
