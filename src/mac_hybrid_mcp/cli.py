"""命令行入口 `mac-hybrid-mcp`（兼容 `python -m mac_hybrid_mcp`，v1.8.0 开箱零参数自动领号版）：
1. 主打 `up`（零参数开箱自动通过本地 SHA-256 PoW 算力校验领取专属固定子域名并在本机保存，免手输邀请码，失败无缝回退 Tailscale/Quick）；
2. 新增 `build-app`（一键构建零 Dock 图标、约 40MB 内存、固定 Bundle ID 独立 TCC 权限绑定的原生菜单栏 `MacHybridMCP.app`）；
3. 新增 `tunnel-release`（主动释放已领取的托管子隧道并归还配额），兼容 `service`（开机常驻 0600 守护服务）、`doctor --fix` 与 `print-config`。
"""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import __version__, control_strings


def _is_zh() -> bool:
    return control_strings.language() == "zh"
from .fast_json import rotate_log_file_if_needed
from .config import AppConfig, filter_roots_by_allowlist, DEFAULT_PROVISIONER_URL
from .macos_app import DEFAULT_APP_BUNDLE_ID, DEFAULT_APP_NAME, build_macos_menu_app_bundle
from .network import StateDirInstanceLock, TunnelOrchestrator, diagnose_network, probe_http_health_no_proxy, release_hosted_cloudflare_tunnel

SERVICE_LABEL_SERVER = "io.github.machybridmcp.server"
TUNNEL_CHOICES = ["none", "auto", "hosted", "quick", "tailscale", "ngrok", "cloudflare"]


def _configure_stderr_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        stream=sys.stderr,
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
    )


def copy_text_to_macos_clipboard(text: str) -> bool:
    """将文本写入 macOS 系统剪贴板（非 macOS 环境安全返回 False，纯函数便于单测）。"""
    if sys.platform != "darwin" or not text:
        return False
    r = subprocess.run(["/usr/bin/pbcopy"], input=text, text=True, check=False)
    return r.returncode == 0


def _check_macos_permissions() -> dict[str, bool | None]:
    if sys.platform != "darwin":
        return {"screen_recording": None, "accessibility": None}
    screen_ok = None
    ax_ok = None
    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cg.CGPreflightScreenCaptureAccess.restype = ctypes.c_bool
        screen_ok = bool(cg.CGPreflightScreenCaptureAccess())
    except Exception:
        pass
    try:
        import ApplicationServices as AX

        ax_ok = bool(AX.AXIsProcessTrusted())
    except Exception:
        pass
    return {"screen_recording": screen_ok, "accessibility": ax_ok}


def prompt_macos_tcc_permissions(perms: dict[str, bool | None], platform_name: str | None = None) -> list[str]:
    """当 `doctor --fix` 检测到缺少 TCC 权限时，主动触发 macOS 原生系统授权弹窗并打开对应「隐私与安全性」设置面板。"""
    plat = platform_name if platform_name is not None else sys.platform
    if plat != "darwin":
        return []
    triggered: list[str] = []
    if perms.get("accessibility") is False:
        try:
            import ApplicationServices as AX

            prompt_key = getattr(AX, "kAXTrustedCheckOptionPrompt", "AXTrustedCheckOptionPrompt")
            AX.AXIsProcessTrustedWithOptions({prompt_key: True})
        except Exception:
            pass
        subprocess.run(
            ["/usr/bin/open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"],
            check=False,
            capture_output=True,
        )
        triggered.append("accessibility")

    if perms.get("screen_recording") is False:
        try:
            cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            cg.CGRequestScreenCaptureAccess.restype = ctypes.c_bool
            cg.CGRequestScreenCaptureAccess()
        except Exception:
            pass
        subprocess.run(
            ["/usr/bin/open", "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"],
            check=False,
            capture_output=True,
        )
        triggered.append("screen_recording")
    return triggered


def _update_env_file(env_file: Path, changes: dict[str, str | None]) -> None:
    """Commit related tunnel settings together. Never publish a partially updated file."""
    if any("\n" in v or "\r" in v for v in changes.values() if v is not None):
        raise ValueError("配置值不能含换行")
    lines = env_file.read_text(encoding="utf-8").splitlines() if env_file.is_file() else []
    out = [ln for ln in lines if ln.partition("=")[0] not in changes]
    out.extend(f"{key}={value}" for key, value in changes.items() if value is not None)
    env_file.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=env_file.parent, prefix=".env.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write("\n".join(out) + ("\n" if out else ""))
        os.replace(name, env_file)
    finally:
        Path(name).unlink(missing_ok=True)


def upsert_env_secret(env_file: Path, key: str, value: str) -> None:
    _update_env_file(env_file, {key: value})


def remove_env_key(env_file: Path, key: str) -> None:
    if env_file.is_file():
        _update_env_file(env_file, {key: None})


def build_launch_agent_plist_dict(
    cfg: AppConfig,
    tunnel_mode: str,
    cloudflared_config: str = "",
    ngrok_domain: str = "",
    public_url: str = "",
    human_jitter: bool = False,
    keep_display_awake: bool = False,
) -> dict:
    logs_dir = cfg.state_dir / "logs"
    caff_flag = "-di" if keep_display_awake else "-i"
    prog_args = [
        "/usr/bin/caffeinate",
        caff_flag,
        sys.executable,
        "-u",
        "-m",
        "mac_hybrid_mcp",
        "run",
        "--transport",
        "http",
        "--tunnel",
        tunnel_mode,
        "--state-dir",
        str(cfg.state_dir),
    ]
    if public_url:
        prog_args.extend(["--public-url", public_url])
    if cloudflared_config:
        prog_args.extend(["--cloudflared-config", str(Path(cloudflared_config).expanduser().resolve())])
    if ngrok_domain:
        prog_args.extend(["--ngrok-domain", ngrok_domain])
    if human_jitter:
        prog_args.append("--human-jitter")

    env_vars = {
        "PATH": f"{Path(sys.executable).parent}:{Path.home() / '.local/bin'}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "PYTHONUNBUFFERED": "1",
        "LANG": "en_US.UTF-8",
        "NO_PROXY": "localhost,127.0.0.1,::1",
        "no_proxy": "localhost,127.0.0.1,::1",
    }
    return {
        "Label": SERVICE_LABEL_SERVER,
        "ProgramArguments": prog_args,
        "WorkingDirectory": str(cfg.state_dir),
        "EnvironmentVariables": env_vars,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "StandardOutPath": str(logs_dir / "server.out.log"),
        "StandardErrorPath": str(logs_dir / "server.err.log"),
    }


def generate_client_mcp_config(project_dir: Path, uv_bin: str = "") -> dict:
    resolved_uv = uv_bin or shutil.which("uv") or "uv"
    proj = str(project_dir.resolve())
    return {
        "mcpServers": {
            "mac-hybrid": {
                "command": resolved_uv,
                "args": [
                    "--directory",
                    proj,
                    "run",
                    "mac-hybrid-mcp",
                    "run",
                    "--transport",
                    "stdio",
                    "--tunnel",
                    "none",
                ],
            }
        }
    }


def generate_domestic_remote_mcp_config(public_url: str, bearer_token: str, use_sse: bool = False) -> dict:
    """生成供国内平台（豆包办公 / 千问办公 / 飞书工作流 / 百炼 / TRAE / Cherry Studio）一键粘贴的标准远程 Bearer JSON 配置。"""
    base = public_url.rstrip("/")
    return {
        "mcpServers": {
            "mac-hybrid": {
                "type": "sse" if use_sse else "streamablehttp",
                "url": f"{base}/sse" if use_sse else f"{base}/mcp",
                "headers": {
                    "Authorization": f"Bearer {bearer_token}",
                },
            }
        }
    }


def cmd_print_config(args: argparse.Namespace) -> int:
    client = args.client.lower()
    if client in ("domestic-http", "domestic-sse"):
        os.environ["MCP_TRANSPORT"] = "http"
        cfg = AppConfig.load(Path(args.state_dir) if args.state_dir else None)
        pub = args.public_url.strip() or cfg.public_url
        snippet = generate_domestic_remote_mcp_config(pub, cfg.bearer_token, use_sse=(client == "domestic-sse"))
        rendered = json.dumps(snippet, ensure_ascii=False, indent=2)
        if getattr(args, "copy", False):
            copy_text_to_macos_clipboard(rendered)
        print(rendered)
        return 0

    proj_dir = Path(args.project_dir).expanduser().resolve() if args.project_dir else Path(__file__).resolve().parents[2]
    snippet = generate_client_mcp_config(proj_dir)

    target_paths = {
        "claude": Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json",
        "cursor": Path.home() / ".cursor" / "mcp.json",
    }

    if args.write and client in target_paths:
        cfg_path = target_paths[client]
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        existing: dict = {}
        raw_orig: bytes | None = None
        if cfg_path.exists():
            try:
                if not cfg_path.is_file():
                    raise ValueError(f"目标路径不是普通文件: {cfg_path}")
                raw_orig = cfg_path.read_bytes()
                parsed = json.loads(raw_orig.decode("utf-8"))
            except Exception as exc:
                print(
                    f"错误：解析原配置文件失败，已终止写入并完整保留原文件 ({cfg_path})：{exc}"
                    if _is_zh()
                    else f"Error: failed to parse existing config; left {cfg_path} untouched: {exc}",
                    file=sys.stderr,
                )
                return 2
            if not isinstance(parsed, dict) or ("mcpServers" in parsed and not isinstance(parsed["mcpServers"], dict)):
                print(
                    f"错误：原配置文件顶层结构异常，已终止写入并保留原文件：{cfg_path}"
                    if _is_zh()
                    else f"Error: invalid top-level JSON object; left {cfg_path} untouched.",
                    file=sys.stderr,
                )
                return 2
            existing = parsed

        existing.setdefault("mcpServers", {})["mac-hybrid"] = snippet["mcpServers"]["mac-hybrid"]
        rendered_out = (json.dumps(existing, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        json.loads(rendered_out.decode("utf-8"))

        if raw_orig is not None:
            bak_p = cfg_path.with_name(cfg_path.name + ".bak")
            if not bak_p.exists():
                bak_p.write_bytes(raw_orig)
        fd, tmp_s = tempfile.mkstemp(dir=cfg_path.parent, prefix=".mcp-cfg-", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fp:
                fp.write(rendered_out)
            os.replace(tmp_s, cfg_path)
        finally:
            Path(tmp_s).unlink(missing_ok=True)
        print(f"已自动合并写入 {client} 配置文件：{cfg_path}" if _is_zh() else f"Merged config into {client}: {cfg_path}")
        return 0

    if client == "codex":
        entry = snippet["mcpServers"]["mac-hybrid"]
        args_toml = ", ".join(json.dumps(a) for a in entry["args"])
        print(f'[mcp_servers.mac-hybrid]\ncommand = {json.dumps(entry["command"])}\nargs = [{args_toml}]')
        return 0

    print(json.dumps(snippet, ensure_ascii=False, indent=2))
    return 0


def _apply_cli_overrides_to_env(args: argparse.Namespace, force_http_with_tunnel: bool = False) -> None:
    if getattr(args, "invite_code", ""):
        os.environ["MCP_INVITE_CODE"] = args.invite_code.strip()
        if not getattr(args, "tunnel", "") and not os.environ.get("MCP_TUNNEL", ""):
            os.environ["MCP_TUNNEL"] = "hosted"
    if getattr(args, "provisioner_url", ""):
        os.environ["MCP_PROVISIONER_URL"] = args.provisioner_url.strip()

    if force_http_with_tunnel:
        os.environ["MCP_TRANSPORT"] = "http"
        os.environ["MCP_TUNNEL"] = getattr(args, "tunnel", "") or os.environ.get("MCP_TUNNEL", "") or "auto"
    else:
        if getattr(args, "transport", ""):
            os.environ["MCP_TRANSPORT"] = args.transport
            if args.transport == "stdio" and not getattr(args, "tunnel", ""):
                os.environ["MCP_TUNNEL"] = "none"
        if getattr(args, "tunnel", ""):
            os.environ["MCP_TUNNEL"] = args.tunnel
            if args.tunnel != "none":
                os.environ["MCP_TRANSPORT"] = "http"

    if getattr(args, "host", ""):
        os.environ["MCP_HOST"] = args.host
    if getattr(args, "port", 0):
        os.environ["MCP_PORT"] = str(args.port)
    if getattr(args, "public_url", ""):
        os.environ["MCP_PUBLIC_URL"] = args.public_url
    if getattr(args, "tunnel_proxy", ""):
        os.environ["MCP_TUNNEL_PROXY"] = args.tunnel_proxy
    if getattr(args, "cf_token", ""):
        os.environ["MCP_CF_TUNNEL_TOKEN"] = args.cf_token
    if getattr(args, "cloudflared_config", ""):
        os.environ["MCP_CF_CONFIG"] = args.cloudflared_config
    if getattr(args, "ngrok_domain", ""):
        os.environ["MCP_NGROK_DOMAIN"] = args.ngrok_domain
    if getattr(args, "browser", ""):
        os.environ["MCP_BROWSER_BACKEND"] = args.browser
    if getattr(args, "cdp_endpoint", ""):
        os.environ["MCP_CDP_ENDPOINT"] = args.cdp_endpoint
    if getattr(args, "security", ""):
        os.environ["MCP_SECURITY_PROFILE"] = args.security
    if getattr(args, "human_jitter", False):
        os.environ["MCP_HUMAN_JITTER"] = "true"
    if getattr(args, "no_hud", False):
        os.environ["MCP_HUD"] = "false"


def cmd_run(args: argparse.Namespace, interactive_up: bool = False) -> int:
    _apply_cli_overrides_to_env(args, force_http_with_tunnel=interactive_up)
    _configure_stderr_logging(args.log_level)
    cfg = AppConfig.load(Path(args.state_dir) if args.state_dir else None)

    os.environ["NO_PROXY"] = "localhost,127.0.0.1,::1"
    os.environ["no_proxy"] = "localhost,127.0.0.1,::1"
    for _lf in ("menubar_app.log", "server.err.log", "server.out.log"):
        rotate_log_file_if_needed(cfg.state_dir / "logs" / _lf)

    instance_lock = None
    if cfg.transport == "http":
        instance_lock = StateDirInstanceLock(cfg.state_dir)
        instance_lock.acquire()

    managed_tunnel = None
    container = None
    try:
        managed_tunnel = None
        net_diag = None
        if cfg.transport == "http" and cfg.tunnel_provider not in ("", "none"):
            def _persist_claimed_creds(claimed_pub_url: str, claimed_cf_token: str) -> None:
                _update_env_file(cfg.env_file, {
                    "MCP_TUNNEL": "hosted",
                    "MCP_PUBLIC_URL": claimed_pub_url,
                    "MCP_CF_TUNNEL_TOKEN": claimed_cf_token,
                })
                sys.stderr.write(f"[mac-hybrid-mcp] 已开箱自动领取并绑定专属子域名：{claimed_pub_url}（凭证以本机文件权限保护，保存在 {cfg.env_file}）\n" if _is_zh() else f"[mac-hybrid-mcp] Claimed managed subdomain: {claimed_pub_url} (saved with 0600 permissions in {cfg.env_file})\n")
                sys.stderr.flush()

            orch = TunnelOrchestrator(local_host=cfg.host, local_port=cfg.port, proxy_policy=cfg.tunnel_proxy_policy, state_dir=cfg.state_dir)
            sys.stderr.write(f"[mac-hybrid-mcp] 正在进行网络代理检测并启动远程隧道（模式：{cfg.tunnel_provider}）...\n" if _is_zh() else f"[mac-hybrid-mcp] Checking network proxy and starting tunnel (mode: {cfg.tunnel_provider})...\n")
            sys.stderr.flush()
            managed_tunnel, net_diag = orch.start(
                provider=cfg.tunnel_provider,
                configured_public_url=cfg.public_url,
                cf_token=cfg.cf_tunnel_token,
                cf_config=cfg.cf_config_path,
                ngrok_domain=cfg.ngrok_domain,
                ngrok_authtoken=cfg.ngrok_authtoken,
                provisioner_url=cfg.provisioner_url,
                invite_code=cfg.invite_code,
                on_credentials_claimed=_persist_claimed_creds,
            )
            if managed_tunnel.public_url:
                cfg.public_url = managed_tunnel.public_url

        from .server import RuntimeContainer

        container = RuntimeContainer(cfg)
        if instance_lock is not None:
            container.bind_instance_lock(instance_lock)
        if managed_tunnel is not None:
            container.bind_managed_tunnel(managed_tunnel)
            managed_tunnel.on_public_url_changed = container.update_live_public_url

        if getattr(args, "copy_url", False) and cfg.transport == "http":
            copy_text_to_macos_clipboard(cfg.public_url.rstrip("/") + "/mcp")

        if cfg.transport == "stdio":
            logging.getLogger("mac_hybrid_mcp").info(
                "Starting mac-hybrid-mcp v%s in local STDIO mode (security=%s, browser=%s, human_jitter=%s)",
                __version__,
                cfg.security_profile,
                cfg.browser_backend,
                cfg.human_jitter,
            )
            try:
                container.mcp.run("stdio")
            finally:
                container.hud.shutdown()
            return 0

        if cfg.hud_enabled:
            container.hud.warmup()

        loop_impl = "auto"
        try:
            import uvloop  # noqa: F401

            loop_impl = "uvloop"
        except ImportError:
            pass

        import uvicorn

        asgi_app = container.build_asgi_app()
    except BaseException:
        if container is not None:
            container.shutdown()
        else:
            if managed_tunnel is not None:
                managed_tunnel.stop()
            if instance_lock is not None:
                instance_lock.close()
        raise
    show_secrets = interactive_up and sys.stderr.isatty()
    pass_display = (
        cfg.passcode
        if show_secrets
        else "[hidden]"
    )
    bearer_display = (
        cfg.bearer_token
        if show_secrets
        else "[hidden]"
    )
    tunnel_note = f"{managed_tunnel.provider} (sleep-wake 2s self-heal + watchdog)" if managed_tunnel else "external / manual"
    mcp_url = f"{cfg.public_url}/mcp"
    sse_url = f"{cfg.public_url}/sse"

    zh = _is_zh()
    sys.stderr.write("\n" + "=" * 76 + "\n")
    if zh:
        sys.stderr.write(f"  mac-hybrid-mcp v{__version__} · 国内外全平台网页/手机端 AI 持久直连 Mac 服务已就绪\n")
    else:
        sys.stderr.write(f"  mac-hybrid-mcp v{__version__} · Remote MCP server for macOS is ready\n")
    sys.stderr.write("=" * 76 + "\n")
    if zh:
        sys.stderr.write("  [1] 海外网页与手机端 (Gemini / ChatGPT / Perplexity / Mistral / Grok / Claude)\n")
        sys.stderr.write(f"      远程 MCP 地址 : {mcp_url}\n")
        sys.stderr.write(f"      网页授权口令  : {pass_display}   (OAuth 2.1 90天滑动免重登，保存于 {cfg.env_file})\n")
        if cfg.bearer_token:
            sys.stderr.write("  [2] 国内办公与云端平台 (飞书工作流 / 豆包办公 / 千问办公 / 百炼 / TRAE / Cherry)\n")
            sys.stderr.write(f"      流式 HTTP 端点: {mcp_url}   (兼容 15s 心跳 SSE 端点: {sse_url})\n")
            sys.stderr.write(f"      鉴权请求头    : Authorization: Bearer {bearer_display}\n")
        if not show_secrets:
            sys.stderr.write("      非交互启动已隐藏密钥。可在 Mac 上查看本机配置文件。\n")
        sys.stderr.write(f"  [3] 隧道与安全状态: {tunnel_note} | profile={cfg.security_profile} | 像素级遮挡打码={cfg.privacy_redact}\n")
        if net_diag and net_diag.recommendations:
            sys.stderr.write("  网络自适应提示:\n")
            for rec in net_diag.recommendations:
                sys.stderr.write(f"    - {rec}\n")
    else:
        sys.stderr.write("  [1] Global Web & Mobile MCP Clients (Gemini / ChatGPT / Claude / Perplexity / Grok)\n")
        sys.stderr.write(f"      Remote MCP URL : {mcp_url}\n")
        sys.stderr.write(f"      OAuth Passcode : {pass_display}   (90-day sliding OAuth 2.1, saved in {cfg.env_file})\n")
        if cfg.bearer_token:
            sys.stderr.write("  [2] Streamable HTTP & SSE Clients (Cherry Studio / LobeChat / TRAE / Feishu / Bailian)\n")
            sys.stderr.write(f"      Streamable HTTP: {mcp_url}   (Legacy SSE with 15s heartbeat: {sse_url})\n")
            sys.stderr.write(f"      Auth Header    : Authorization: Bearer {bearer_display}\n")
        if not show_secrets:
            sys.stderr.write("      Secrets hidden in non-interactive mode. Inspect your local .env file on Mac.\n")
        sys.stderr.write(f"  [3] Tunnel & Policy: {tunnel_note} | profile={cfg.security_profile} | privacy_redact={cfg.privacy_redact}\n")
        if net_diag and net_diag.recommendations:
            sys.stderr.write("  Network hints:\n")
            for rec in net_diag.recommendations:
                sys.stderr.write(f"    - {rec}\n")
    sys.stderr.write("=" * 76 + "\n\n")
    sys.stderr.flush()

    try:
        uvicorn.run(
            asgi_app,
            host=cfg.host,
            port=cfg.port,
            loop=loop_impl,
            timeout_keep_alive=65,
            access_log=False,  # OAuth callbacks may contain sensitive query parameters.
            log_level=args.log_level.lower(),
        )
    finally:
        try:
            container.shutdown()
        finally:
            if instance_lock is not None:
                instance_lock.close()
    return 0


def cmd_tunnel_release(args: argparse.Namespace) -> int:
    cfg = AppConfig.load(Path(args.state_dir) if args.state_dir else None)
    token = (getattr(args, "cf_token", "") or cfg.cf_tunnel_token).strip()
    zh = _is_zh()
    if not token:
        print(
            "当前状态目录未保存已领取的托管子隧道凭证（MCP_CF_TUNNEL_TOKEN 为空），无需释放。"
            if zh
            else "No saved hosted tunnel token (MCP_CF_TUNNEL_TOKEN is empty); nothing to release."
        )
        return 0
    prov_url = (getattr(args, "provisioner_url", "") or cfg.provisioner_url or DEFAULT_PROVISIONER_URL).strip()
    res = release_hosted_cloudflare_tunnel(token, provisioner_url=prov_url)
    remove_env_key(cfg.env_file, "MCP_CF_TUNNEL_TOKEN")
    remove_env_key(cfg.env_file, "MCP_PUBLIC_URL")
    tid = res.get("released_tunnel_id") or res.get("tunnel_id", "")
    dns_cnt = res.get("removed_dns_records", 0)
    print(
        f"已成功释放云端托管子隧道（tunnel_id={tid}, 清理 DNS 记录 {dns_cnt} 条）并清空本地缓存凭证。"
        if zh
        else f"Released hosted tunnel (tunnel_id={tid}, removed {dns_cnt} DNS record(s)) and cleared local credentials."
    )
    return 0


def cmd_build_app(args: argparse.Namespace) -> int:
    cfg = AppConfig.load(Path(args.state_dir) if args.state_dir else None)
    if getattr(args, "invite_code", ""):
        upsert_env_secret(cfg.env_file, "MCP_INVITE_CODE", args.invite_code.strip())
    if getattr(args, "tunnel", ""):
        eff_tunnel = args.tunnel
    elif cfg.tunnel_provider not in ("", "none"):
        eff_tunnel = cfg.tunnel_provider
    else:
        eff_tunnel = "auto"

    out_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else (Path.home() / "Applications")
    result = build_macos_menu_app_bundle(
        output_dir=out_dir,
        state_dir=cfg.state_dir,
        tunnel_mode=eff_tunnel,
        app_name=args.name or DEFAULT_APP_NAME,
        bundle_id=args.bundle_id or DEFAULT_APP_BUNDLE_ID,
        ad_hoc_sign=not getattr(args, "no_sign", False),
    )
    zh = _is_zh()
    if zh:
        print(f"已生成极薄原生菜单栏应用：{result['app_path']}")
        print(f"  Bundle ID : {result['bundle_id']} (LSUIElement=True 零 Dock 图标，请在系统设置中核对 TCC 权限)")
        print(f"  状态目录  : {cfg.state_dir} | 默认隧道模式: {eff_tunnel} (开箱自动分配固定子域名) | 自签名: {result['sign_note']}")
    else:
        print(f"Built native menu-bar app: {result['app_path']}")
        print(f"  Bundle ID : {result['bundle_id']} (LSUIElement=True, no Dock icon; check macOS Privacy & Security permissions)")
        print(f"  State dir : {cfg.state_dir} | Tunnel mode: {eff_tunnel} | Signing: {result['sign_note']}")
    if getattr(args, "open_app", False) and sys.platform == "darwin":
        subprocess.run(["/usr/bin/open", result["app_path"]], check=False)
        print("已启动菜单栏应用（请查看屏幕右上角双环图标）。" if zh else "Launched menu-bar app (check the status icon in the top-right menu bar).")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = AppConfig.load(Path(args.state_dir) if args.state_dir else None)
    perms = _check_macos_permissions()
    diag = diagnose_network(probe_remote=bool(args.probe_network))

    import importlib.util

    has_uvloop = importlib.util.find_spec("uvloop") is not None
    has_orjson = importlib.util.find_spec("orjson") is not None
    has_playwright = importlib.util.find_spec("playwright") is not None
    has_docs = all(importlib.util.find_spec(m) is not None for m in ("pypdf", "docx", "openpyxl"))

    cf_bin = shutil.which("cloudflared")
    ng_bin = shutil.which("ngrok")
    ts_url = TunnelOrchestrator.get_tailscale_https_domain()
    zh = _is_zh()

    if zh:
        print(f"=== mac-hybrid-mcp v{__version__} 全栈环境与网络自检 (Doctor) ===")
        print(f"操作系统平台      : {sys.platform} (Python {sys.version.split()[0]} @ {sys.executable})")
        print(f"状态与配置目录    : {cfg.state_dir}")
        print(f"内置专属域名网关  : {cfg.provisioner_url} ({'已绑定固定子隧道' if cfg.cf_tunnel_token else '开箱免邀请码 PoW 自动领号'})")
        _wr_map = filter_roots_by_allowlist({**cfg.browse_roots, "workspace": cfg.workspace_dir}, cfg.writable_roots, cfg.security_profile)
        _mv_map = filter_roots_by_allowlist({**cfg.browse_roots, "workspace": cfg.workspace_dir}, cfg.movable_roots, cfg.security_profile)
        _ro_map = {k: v for k, v in cfg.browse_roots.items() if k not in _wr_map}
        print(f"可写目录 (Write)  : {', '.join(f'{k}={v}' for k, v in _wr_map.items()) or '无 (readonly)'}")
        print(f"可移动源 (Move)   : {', '.join(f'{k}={v}' for k, v in _mv_map.items()) or '无 (readonly)'}")
        print(f"只读浏览根目录    : {', '.join(f'{k}={v}' for k, v in _ro_map.items()) or '无'}")
        print(f"极速与可选组件    : orjson={'已启用' if has_orjson else '未装'} | uvloop={'已启用' if has_uvloop else '未装'} | Office/PDF解析={'已装' if has_docs else '未装(--extra docs)'}")
        print(f"浏览器驱动状态    : Playwright(CDP)={'已安装' if has_playwright else '未装(--extra browser)'} | Safari JXA={'可用' if sys.platform == 'darwin' else '不可用'}")
        print(f"可用一键隧道工具  : cloudflared={'已安装' if cf_bin else '未装'} | Tailscale Funnel={ts_url or '未登录/未装'} | ngrok={'已安装' if ng_bin else '未装'}")
        print(f"本地代理与网卡    : 系统HTTPS代理={diag.system_https_proxy or '无'} | 环境变量代理={'有' if diag.env_proxy_present else '无'} | TUN虚拟网卡={len(diag.utun_interfaces)}个")
        if args.probe_network:
            print(
                f"公网隧道连通性    : ArgoTunnel解析={diag.argotunnel_resolved_ip or '失败'} (Fake-IP={'是' if diag.fake_ip_detected else '否'}) | "
                f"7844端口直连={'通畅' if diag.cloudflare_7844_reachable else '受阻(推荐用 tailscale/ngrok 443 通道)'}"
            )
        if diag.recommendations:
            print("网络自适应建议    :")
            for rec in diag.recommendations:
                print(f"  * {rec}")
        if sys.platform == "darwin":
            print(f"TCC 屏幕录制权限  : {'已授权' if perms['screen_recording'] else '未授权（系统设置 -> 隐私与安全性 -> 屏幕录制，可加 --fix 一键唤起）'}")
            print(f"TCC 辅助功能权限  : {'已授权' if perms['accessibility'] else '未授权（系统设置 -> 隐私与安全性 -> 辅助功能，可加 --fix 一键唤起）'}")
            if getattr(args, "fix", False):
                prompted = prompt_macos_tcc_permissions(perms)
                if prompted:
                    print(f"已自动唤起 macOS 系统隐私授权面板：{', '.join(prompted)}")
    else:
        print(f"=== mac-hybrid-mcp v{__version__} Environment & Network Doctor ===")
        print(f"Platform          : {sys.platform} (Python {sys.version.split()[0]} @ {sys.executable})")
        print(f"State Directory   : {cfg.state_dir}")
        print(f"Subdomain Gateway : {cfg.provisioner_url} ({'bound tunnel saved' if cfg.cf_tunnel_token else 'auto PoW claim ready'})")
        _wr_map = filter_roots_by_allowlist({**cfg.browse_roots, "workspace": cfg.workspace_dir}, cfg.writable_roots, cfg.security_profile)
        _mv_map = filter_roots_by_allowlist({**cfg.browse_roots, "workspace": cfg.workspace_dir}, cfg.movable_roots, cfg.security_profile)
        _ro_map = {k: v for k, v in cfg.browse_roots.items() if k not in _wr_map}
        print(f"Writable Roots    : {', '.join(f'{k}={v}' for k, v in _wr_map.items()) or 'none (readonly)'}")
        print(f"Movable Sources   : {', '.join(f'{k}={v}' for k, v in _mv_map.items()) or 'none (readonly)'}")
        print(f"Read-Only Roots   : {', '.join(f'{k}={v}' for k, v in _ro_map.items()) or 'none'}")
        print(f"Fast Components   : orjson={'enabled' if has_orjson else 'missing'} | uvloop={'enabled' if has_uvloop else 'missing'} | Docs/PDF={'installed' if has_docs else 'missing (--extra docs)'}")
        print(f"Browser Backends  : Playwright(CDP)={'installed' if has_playwright else 'missing (--extra browser)'} | Safari JXA={'available' if sys.platform == 'darwin' else 'unavailable'}")
        print(f"Tunnel Providers  : cloudflared={'installed' if cf_bin else 'missing'} | Tailscale Funnel={ts_url or 'not configured'} | ngrok={'installed' if ng_bin else 'missing'}")
        print(f"Proxy & Interfaces: macOS HTTPS Proxy={diag.system_https_proxy or 'none'} | Env Proxy={'yes' if diag.env_proxy_present else 'no'} | TUN={len(diag.utun_interfaces)}")
        if args.probe_network:
            print(
                f"Tunnel Probe      : ArgoTunnel DNS={diag.argotunnel_resolved_ip or 'failed'} (Fake-IP={'yes' if diag.fake_ip_detected else 'no'}) | "
                f"Port 7844={'reachable' if diag.cloudflare_7844_reachable else 'blocked (use tailscale/ngrok 443)'}"
            )
        if diag.recommendations:
            print("Recommendations   :")
            for rec in diag.recommendations:
                print(f"  * {rec}")
        if sys.platform == "darwin":
            print(f"Screen Recording  : {'granted' if perms['screen_recording'] else 'not granted (System Settings -> Privacy & Security -> Screen Recording; run with --fix)'}")
            print(f"Accessibility     : {'granted' if perms['accessibility'] else 'not granted (System Settings -> Privacy & Security -> Accessibility; run with --fix)'}")
            if getattr(args, "fix", False):
                prompted = prompt_macos_tcc_permissions(perms)
                if prompted:
                    print(f"Opened macOS Privacy & Security panes for: {', '.join(prompted)}")
    return 0


def cmd_service(args: argparse.Namespace) -> int:
    zh = _is_zh()
    if sys.platform != "darwin":
        print("错误：LaunchAgents 守护服务仅支持 macOS。" if zh else "Error: LaunchAgents background service is only supported on macOS.", file=sys.stderr)
        return 1

    launch_dir = Path.home() / "Library" / "LaunchAgents"
    launch_dir.mkdir(parents=True, exist_ok=True)
    server_plist_path = launch_dir / f"{SERVICE_LABEL_SERVER}.plist"
    uid = str(os.getuid())

    action = args.service_action
    if action == "uninstall":
        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{SERVICE_LABEL_SERVER}"], capture_output=True)
        subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(server_plist_path)], capture_output=True)
        if server_plist_path.exists():
            server_plist_path.unlink()
            print(f"已卸载并移除：{server_plist_path}" if zh else f"Uninstalled and removed: {server_plist_path}")
        return 0

    cfg = AppConfig.load(Path(args.state_dir) if args.state_dir else None)
    if action == "status":
        r = subprocess.run(["launchctl", "print", f"gui/{uid}/{SERVICE_LABEL_SERVER}"], capture_output=True, text=True)
        state_line = next((ln.strip() for ln in r.stdout.splitlines() if "state =" in ln), "未加载" if zh else "not loaded")
        print(f"{SERVICE_LABEL_SERVER}: {state_line}")
        err_log = cfg.state_dir / "logs" / "server.err.log"
        if err_log.is_file():
            tail = err_log.read_text(encoding="utf-8", errors="replace").splitlines()[-30:]
            url_line = next((ln.strip() for ln in reversed(tail) if ("Remote MCP URL" in ln or "远程 MCP 地址" in ln)), "")
            if url_line:
                print(f"最近生效隧道  : {url_line}" if zh else f"Last tunnel URL: {url_line}")
        return 0

    logs_dir = cfg.state_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    if args.cf_token:
        upsert_env_secret(cfg.env_file, "MCP_CF_TUNNEL_TOKEN", args.cf_token.strip())
    if args.public_url:
        upsert_env_secret(cfg.env_file, "MCP_PUBLIC_URL", args.public_url.strip())
    if getattr(args, "invite_code", ""):
        upsert_env_secret(cfg.env_file, "MCP_INVITE_CODE", args.invite_code.strip())
    if getattr(args, "provisioner_url", ""):
        upsert_env_secret(cfg.env_file, "MCP_PROVISIONER_URL", args.provisioner_url.strip())

    tunnel_mode = args.tunnel or cfg.tunnel_provider or "auto"
    server_plist = build_launch_agent_plist_dict(
        cfg=cfg,
        tunnel_mode=tunnel_mode,
        cloudflared_config=args.cloudflared_config,
        ngrok_domain=args.ngrok_domain,
        public_url=args.public_url,
        human_jitter=bool(args.human_jitter),
        keep_display_awake=bool(args.keep_display_awake),
    )
    with server_plist_path.open("wb") as fp:
        plistlib.dump(server_plist, fp)
    server_plist_path.chmod(0o600)

    subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(server_plist_path)], capture_output=True)
    r_boot = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(server_plist_path)], capture_output=True, text=True)
    if r_boot.returncode != 0:
        err_msg = (r_boot.stderr or r_boot.stdout or f"exit={r_boot.returncode}").strip()
        print(
            f"LaunchAgent 配置已写入 ({server_plist_path})，但 bootstrap 加载失败：{err_msg}"
            if zh
            else f"Plist written ({server_plist_path}), but launchctl bootstrap failed: {err_msg}",
            file=sys.stderr,
        )
        return 1
    r_kick = subprocess.run(["launchctl", "kickstart", "-k", f"gui/{uid}/{SERVICE_LABEL_SERVER}"], capture_output=True, text=True)
    if r_kick.returncode != 0:
        err_msg = (r_kick.stderr or r_kick.stdout or f"exit={r_kick.returncode}").strip()
        print(
            f"LaunchAgent 已加载，但 kickstart 启动失败：{err_msg}"
            if zh
            else f"LaunchAgent loaded, but launchctl kickstart failed: {err_msg}",
            file=sys.stderr,
        )
        return 1

    r_print = subprocess.run(
        ["launchctl", "print", f"gui/{uid}/{SERVICE_LABEL_SERVER}"],
        capture_output=True,
        text=True,
    )
    print_out = (r_print.stdout or "").strip()
    if r_print.returncode != 0:
        process_running = False
    elif not print_out:
        process_running = True
    elif "state = running" in print_out:
        process_running = True
    elif "state =" in print_out:
        process_running = False
    else:
        process_running = True

    local_ready = False
    for _ in range(8):
        if probe_http_health_no_proxy(f"http://{cfg.host}:{cfg.port}/login", 0.5) or probe_http_health_no_proxy(f"http://{cfg.host}:{cfg.port}/health", 0.5):
            local_ready = True
            if not process_running:
                process_running = True
            break
        time.sleep(0.35)

    tunnel_status = "未启用 (tunnel=none)" if tunnel_mode == "none" else f"模式={tunnel_mode}（详见 logs/server.err.log）"
    proc_label_zh = "运行中" if process_running else "未运行/已退出"
    proc_label_en = "running" if process_running else "not_running"
    http_label_zh = "可用" if local_ready else "未就绪（探活失败）"
    http_label_en = "ready" if local_ready else "unavailable"
    if zh:
        print(f"[1/3] 配置安装成功（0600 权限）：{server_plist_path}")
        print(f"[2/3] 服务进程状态：{proc_label_zh} ({SERVICE_LABEL_SERVER})")
        print(f"[3/3] 本机服务可用性：{http_label_zh} (http://{cfg.host}:{cfg.port}/health) | 隧道：{tunnel_status}")
    else:
        print(f"[1/3] Plist installed (0600): {server_plist_path}")
        print(f"[2/3] Process status ({SERVICE_LABEL_SERVER}): {proc_label_en}")
        print(f"[3/3] Service availability: {http_label_en} (http://{cfg.host}:{cfg.port}/health) | tunnel: {tunnel_status}")

    if not process_running:
        print(
            "LaunchAgent 已写入，但守护进程未处于运行状态，请检查 logs/server.err.log"
            if zh
            else "Plist installed, but service process is not running; inspect logs/server.err.log",
            file=sys.stderr,
        )
        return 1
    if not local_ready:
        print(
            "LaunchAgent 进程已拉起，但本机 HTTP 健康检查全部失败，服务尚未可用"
            if zh
            else "Service process started, but all local HTTP health checks failed",
            file=sys.stderr,
        )
        return 2
    return 0


def _add_shared_runtime_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--host", default="", help="HTTP bind host (default: 127.0.0.1)")
    p.add_argument("--port", type=int, default=0, help="HTTP bind port (default: 8766)")
    p.add_argument("--public-url", default="", help="Explicit public HTTPS base URL")
    p.add_argument("--tunnel", choices=TUNNEL_CHOICES, default="", help="Tunnel mode: auto (default), hosted, tailscale, quick, cloudflare, ngrok, or none")
    p.add_argument("--invite-code", default="", help="Optional invite code if your provisioner requires one")
    p.add_argument("--provisioner-url", default="", help=f"Hosted subdomain provisioner URL (default: {DEFAULT_PROVISIONER_URL})")
    p.add_argument("--tunnel-proxy", default="", help="Outbound tunnel proxy policy: auto | direct | system | http://...")
    p.add_argument("--cf-token", default="", help="Cloudflare Tunnel token")
    p.add_argument("--cloudflared-config", default="", help="Path to cloudflared.yml")
    p.add_argument("--ngrok-domain", default="", help="Static ngrok domain")
    p.add_argument("--browser", choices=["auto", "cdp", "safari", "ego"], default="", help="Preferred browser backend")
    p.add_argument("--cdp-endpoint", default="", help="CDP channel (e.g. chrome/msedge) or http://127.0.0.1:9222")
    p.add_argument("--security", choices=["readonly", "standard", "unrestricted"], default="", help="Security policy profile")
    p.add_argument("--human-jitter", action="store_true", help="Enable curved Bezier cursor motion and natural pauses")
    p.add_argument("--no-hud", action="store_true", help="Disable native liquid-glass HUD and window shields")
    p.add_argument("--copy-url", action="store_true", help="Copy the remote /mcp URL to the macOS clipboard on startup")
    p.add_argument("--state-dir", default="", help="Directory for .env and runtime state")
    p.add_argument("--log-level", default="INFO", help="Logging level")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="mac-hybrid-mcp",
        description="Remote MCP server for macOS with browser automation, native GUI/OCR control, liquid-glass HUD, and instant human takeover.",
    )
    p.add_argument("-V", "--version", action="version", version=f"mac-hybrid-mcp {__version__}")
    sub = p.add_subparsers(dest="command")

    up_p = sub.add_parser("up", help="Start remote MCP server with automatic tunnel provisioning (recommended)")
    _add_shared_runtime_flags(up_p)

    app_p = sub.add_parser("build-app", help="Build a lightweight dockless macOS menu-bar app (MacHybridMCP.app)")
    app_p.add_argument("--output-dir", default="", help="Output directory (default: ~/Applications)")
    app_p.add_argument("--state-dir", default="", help="Directory for .env and runtime state")
    app_p.add_argument("--tunnel", choices=TUNNEL_CHOICES, default="", help="Default tunnel mode for the menu-bar app")
    app_p.add_argument("--invite-code", default="", help="Optional invite code to save into state dir")
    app_p.add_argument("--name", default=DEFAULT_APP_NAME, help=f"App bundle name (default: {DEFAULT_APP_NAME})")
    app_p.add_argument("--bundle-id", default=DEFAULT_APP_BUNDLE_ID, help=f"Fixed macOS bundle ID (default: {DEFAULT_APP_BUNDLE_ID})")
    app_p.add_argument("--no-sign", action="store_true", help="Skip local ad-hoc codesign")
    app_p.add_argument("--open", dest="open_app", action="store_true", help="Launch the app immediately after building")

    rel_p = sub.add_parser("tunnel-release", help="Release a previously claimed hosted Cloudflare subdomain and DNS record")
    rel_p.add_argument("--state-dir", default="", help="Directory for .env and runtime state")
    rel_p.add_argument("--cf-token", default="", help="Explicit hosted tunnel token to release")
    rel_p.add_argument("--provisioner-url", default="", help="Hosted provisioner base URL")

    svc_p = sub.add_parser("service", help="Install, inspect, or uninstall the macOS LaunchAgent background service")
    svc_p.add_argument("service_action", choices=["install", "uninstall", "status"])
    svc_p.add_argument("--state-dir", default="")
    svc_p.add_argument("--tunnel", choices=TUNNEL_CHOICES, default="")
    svc_p.add_argument("--invite-code", default="")
    svc_p.add_argument("--provisioner-url", default="")
    svc_p.add_argument("--public-url", default="")
    svc_p.add_argument("--cf-token", default="")
    svc_p.add_argument("--cloudflared-config", default="")
    svc_p.add_argument("--ngrok-domain", default="")
    svc_p.add_argument("--human-jitter", action="store_true")
    svc_p.add_argument("--keep-display-awake", action="store_true")

    doc_p = sub.add_parser("doctor", help="Inspect macOS permissions, dependencies, browsers, and tunnel health")
    doc_p.add_argument("--state-dir", default="")
    doc_p.add_argument("--probe-network", action="store_true", help="Actively probe Cloudflare DNS and port 7844 reachability")
    doc_p.add_argument("--fix", action="store_true", help="Open macOS Privacy & Security panes for missing permissions")

    run_p = sub.add_parser("run", help="Low-level transport entrypoint (local stdio or custom reverse-proxy HTTP)")
    run_p.add_argument("--transport", choices=["stdio", "http"], default="")
    _add_shared_runtime_flags(run_p)

    pc_p = sub.add_parser("print-config", help="Print ready-to-paste MCP client JSON configs (HTTP/SSE/stdio)")
    pc_p.add_argument("--client", choices=["domestic-http", "domestic-sse", "claude", "cursor", "codex"], default="domestic-http")
    pc_p.add_argument("--public-url", default="", help="Explicit public HTTPS base URL for remote configs")
    pc_p.add_argument("--state-dir", default="", help="State directory containing .env")
    pc_p.add_argument("--project-dir", default="", help="Explicit local repository path")
    pc_p.add_argument("--write", action="store_true", help="Merge directly into Claude Desktop or Cursor config file")
    pc_p.add_argument("--copy", action="store_true", help="Copy printed JSON config to the macOS clipboard")

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if not raw_args:
        raw_args = ["run"]
    elif raw_args[0].startswith("-") and raw_args[0] not in ("-h", "--help", "-V", "--version"):
        raw_args = ["run", *raw_args]
    args = parser.parse_args(raw_args)
    if args.command == "doctor":
        return cmd_doctor(args)
    if args.command == "service":
        return cmd_service(args)
    if args.command == "print-config":
        return cmd_print_config(args)
    if args.command == "build-app":
        return cmd_build_app(args)
    if args.command == "tunnel-release":
        return cmd_tunnel_release(args)
    if args.command == "up":
        return cmd_run(args, interactive_up=True)
    return cmd_run(args, interactive_up=False)


if __name__ == "__main__":
    raise SystemExit(main())
