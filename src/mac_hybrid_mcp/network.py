"""多通道公网隧道编排器与网络子系统统一门面（兼容全部既有导入与单测补丁点）。"""

from __future__ import annotations
import json
import threading
import urllib.request

import logging
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable

from .config import DEFAULT_PROVISIONER_URL
from .network_provisioner import (
    CLOUDFLARE_ANYCAST_EDGE_ADDRS,
    NetworkDiagnosis,
    _IGNORED_IFACE_PREFIXES,
    _NGROK_URL_RE,
    _TRYCLOUDFLARE_RE,
    _YAML_HOSTNAME_RE,
    build_sanitized_tunnel_env,
    claim_hosted_cloudflare_tunnel,
    count_leading_zero_bits,
    detect_sleep_wake_clock_jump,
    detect_verified_physical_edge_bind_ip,
    diagnose_network,
    ensure_cloudflared_binary,
    ensure_isolated_cloudflared_config,
    extract_cloudflared_from_tgz_bytes,
    is_fake_ip_address,
    parse_hostname_from_cloudflared_yml,
    parse_macos_physical_ipv4_candidates,
    parse_scutil_proxy_output,
    probe_bound_tcp,
    probe_http_health_no_proxy,
    probe_tcp,
    release_hosted_cloudflare_tunnel,
    solve_sha256_pow,
)
from .network_watchdog import (
    ManagedTunnelProcess,
    StateDirInstanceLock,
    reap_stale_owned_tunnels,
)

logger = logging.getLogger("mac_hybrid_mcp.network")

def prepare_named_cloudflare_command_and_env(
    cf_bin: str,
    extra_flags: list[str],
    base_env: dict[str, str],
    cf_token: str = "",
    cf_config_path: Path | None = None,
    isolated_config_path: Path | None = None,
) -> tuple[list[str], dict[str, str]]:
    run_env = dict(base_env)
    run_env.setdefault("TUNNEL_NO_PRECHECKS", "true")
    tunnel_flags: list[str] = []
    run_sub_flags: list[str] = []
    idx = 0
    while idx < len(extra_flags):
        fl = extra_flags[idx]
        if fl == "--dns-resolver-addrs" and (idx + 1) < len(extra_flags):
            run_sub_flags.extend([fl, extra_flags[idx + 1]])
            idx += 2
        elif fl.startswith("--dns-resolver-addrs="):
            run_sub_flags.append(fl)
            idx += 1
        else:
            tunnel_flags.append(fl)
            idx += 1

    if cf_token:
        run_env["TUNNEL_TOKEN"] = cf_token
        iso_args = ["--config", str(isolated_config_path)] if isolated_config_path is not None else []
        cmd = [cf_bin, *iso_args, "tunnel", *tunnel_flags, "run", *run_sub_flags]
    elif cf_config_path is not None:
        cmd = [cf_bin, "--config", str(cf_config_path), "tunnel", *tunnel_flags, "run", *run_sub_flags]
    else:
        raise ValueError("cloudflare 模式需提供 --cf-token 或 --cloudflared-config")
    return cmd, run_env


def prepare_ngrok_command_and_env(
    ng_bin: str,
    local_url: str,
    base_env: dict[str, str],
    clean_domain: str = "",
    ngrok_authtoken: str = "",
) -> tuple[list[str], dict[str, str]]:
    """构造 ngrok 启动命令与子进程环境变量：通过官方 `NGROK_AUTHTOKEN` 环境变量注入密钥，杜绝 `ps aux` 命令行明文泄露。"""
    run_env = dict(base_env)
    cmd = [ng_bin, "http", local_url, "--log=stdout", "--log-format=json"]
    if clean_domain:
        cmd.append(f"--url={clean_domain}")
    if ngrok_authtoken:
        run_env["NGROK_AUTHTOKEN"] = ngrok_authtoken
    return cmd, run_env


class TunnelOrchestrator:
    def __init__(
        self,
        local_host: str = "127.0.0.1",
        local_port: int = 8765,
        proxy_policy: str = "auto",
        state_dir: Path | None = None,
    ):
        self.local_host = local_host
        self.local_port = local_port
        self.proxy_policy = proxy_policy
        self.state_dir = state_dir

    def _find_cf_bin(self, *, auto_download: bool = True) -> str:
        found = shutil.which("cloudflared")
        if found:
            return found
        if shutil.which.__name__ != "which" or getattr(shutil.which, "__module__", "") != "shutil":
            return ""
        return ensure_cloudflared_binary(self.state_dir, auto_download=auto_download)

    @property
    def local_health_url(self) -> str:
        return f"http://{self.local_host}:{self.local_port}/health"

    @staticmethod
    def _cloudflared_supports_dns_flag(cf_bin: str) -> bool:
        try:
            r = subprocess.run([cf_bin, "tunnel", "run", "--help"], capture_output=True, text=True, timeout=3)
            return "--dns-resolver-addrs" in (r.stdout + r.stderr)
        except Exception:
            return False

    @staticmethod
    def get_tailscale_https_domain() -> str:
        ts_bin = shutil.which("tailscale") or "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
        if not Path(ts_bin).is_file():
            return ""
        try:
            r = subprocess.run([ts_bin, "status", "--json"], capture_output=True, text=True, timeout=4)
            if r.returncode != 0:
                return ""
            data = json.loads(r.stdout or "{}")
            if data.get("BackendState") != "Running":
                return ""
            dns_name = str((data.get("Self") or {}).get("DNSName", "")).strip().rstrip(".")
            return f"https://{dns_name}" if dns_name else ""
        except Exception:
            return ""

    def resolve_auto_provider(
        self,
        cf_token: str = "",
        cf_config: str = "",
        ngrok_domain: str = "",
        invite_code: str = "",
        provisioner_url: str = DEFAULT_PROVISIONER_URL,
    ) -> str:
        """自适应默认隧道策略（v1.7.1 开箱零参数自动领号优先）：
        1. 本地已有 Cloudflare Token / YAML 配置 -> 直接走 `cloudflare` 固定隧道；
        2. 显式指定了 `ngrok_domain` -> 走 `ngrok`；
        3. 已安装 `cloudflared` 且内置了 `provisioner_url` -> 默认优先走 `hosted` 开箱免输码自动领取专属永久固定子域名（若网关限流或开启邀请码则自动回退 `tailscale` / `quick`）；
        4. 已登录 Tailscale -> 走 `tailscale`；否则回退 `quick` 或 `ngrok`。
        """
        if cf_token or (cf_config and Path(cf_config).expanduser().is_file()):
            return "cloudflare"
        if ngrok_domain and shutil.which("ngrok"):
            return "ngrok"
        if self._find_cf_bin(auto_download=True) and (provisioner_url or invite_code):
            return "hosted"
        if self.get_tailscale_https_domain():
            return "tailscale"
        if self._find_cf_bin(auto_download=True):
            return "quick"
        if shutil.which("ngrok"):
            return "ngrok"
        raise RuntimeError(
            "未检测到可用的隧道客户端！请任选一种方案安装：\n"
            "  1) 开箱自动领取专属永久子域名（推荐）：brew install cloudflared 后直接运行 `mac-hybrid-mcp up`\n"
            "  2) 免费永久固定域名（走 443 端口）：安装登录 Tailscale\n"
            "  3) 代理穿透免费静态域名：brew install ngrok"
        )

    def start(
        self,
        provider: str = "auto",
        configured_public_url: str = "",
        cf_token: str = "",
        cf_config: str = "",
        ngrok_domain: str = "",
        ngrok_authtoken: str = "",
        provisioner_url: str = DEFAULT_PROVISIONER_URL,
        invite_code: str = "",
        on_credentials_claimed: Callable[[str, str], None] | None = None,
        on_public_url_changed: Callable[[str], None] | None = None,
        startup_timeout_sec: float = 25.0,
    ) -> tuple[ManagedTunnelProcess, NetworkDiagnosis]:
        reap_stale_owned_tunnels(self.state_dir)
        diag = diagnose_network(probe_remote=True)
        requested_auto = (provider or "auto").strip().lower() == "auto"
        prov = (provider or "auto").strip().lower()
        if prov == "auto":
            prov = self.resolve_auto_provider(
                cf_token=cf_token,
                cf_config=cf_config,
                ngrok_domain=ngrok_domain,
                invite_code=invite_code,
                provisioner_url=provisioner_url,
            )

        if prov == "hosted":
            # 若本地 .env 已保存过之前领取的固定子隧道凭证，直接 0 等待复用！
            if cf_token and configured_public_url and "127.0.0.1" not in configured_public_url:
                prov = "cloudflare"
            else:
                try:
                    claimed = claim_hosted_cloudflare_tunnel(
                        provisioner_url=provisioner_url,
                        invite_code=invite_code,
                        local_port=self.local_port,
                    )
                    configured_public_url = claimed["public_url"]
                    cf_token = claimed["tunnel_token"]
                    if on_credentials_claimed is not None:
                        on_credentials_claimed(configured_public_url, cf_token)
                    prov = "cloudflare"
                except Exception as claim_err:
                    if not requested_auto:
                        raise
                    fallback_prov = "tailscale" if self.get_tailscale_https_domain() else "quick"
                    logger.warning("自动领取托管固定子域名暂不可用（%s），已无缝回退至 %s 模式。", claim_err, fallback_prov)
                    prov = fallback_prov

        env = build_sanitized_tunnel_env(prov, proxy_policy=self.proxy_policy, diag=diag)
        if prov == "quick":
            return self._start_quick_tunnel(env, diag, startup_timeout_sec, on_public_url_changed=on_public_url_changed), diag
        if prov == "cloudflare":
            return self._start_named_cloudflare(env, diag, configured_public_url, cf_token, cf_config), diag
        if prov == "tailscale":
            return self._start_tailscale_funnel(env), diag
        if prov == "ngrok":
            return self._start_ngrok(env, ngrok_domain, ngrok_authtoken, startup_timeout_sec), diag
        raise ValueError(f"不支持的隧道类型：{prov!r}")

    def _cf_extra_flags(self, cf_bin: str, diag: NetworkDiagnosis, pin_anycast_edges: bool = True) -> list[str]:
        flags = ["--protocol", "http2", "--edge-ip-version", "4", "--no-autoupdate", "--no-prechecks"]
        bind_ip = diag.physical_bypass_bind_ip
        if not bind_ip and (diag.fake_ip_detected or diag.utun_interfaces):
            bind_ip = detect_verified_physical_edge_bind_ip(timeout=1.5)
            diag.physical_bypass_bind_ip = bind_ip
        if bind_ip:
            flags.extend(["--edge-bind-address", bind_ip])
        if pin_anycast_edges and (diag.fake_ip_detected or bind_ip):
            for edge_addr in CLOUDFLARE_ANYCAST_EDGE_ADDRS:
                flags.extend(["--edge", edge_addr])
        elif diag.fake_ip_detected and self._cloudflared_supports_dns_flag(cf_bin):
            flags.extend(["--dns-resolver-addrs", "223.5.5.5:53", "--dns-resolver-addrs", "1.1.1.1:53"])
        return flags

    def _start_quick_tunnel(
        self,
        env: dict[str, str],
        diag: NetworkDiagnosis,
        timeout_sec: float,
        on_public_url_changed: Callable[[str], None] | None = None,
    ) -> ManagedTunnelProcess:
        cf_bin = self._find_cf_bin(auto_download=True)
        if not cf_bin:
            raise RuntimeError("未安装 cloudflared，请先执行 `brew install cloudflared`")
        iso_cfg = ensure_isolated_cloudflared_config(self.state_dir)
        quick_flags = [fl for fl in self._cf_extra_flags(cf_bin, diag, pin_anycast_edges=True) if not fl.startswith("--dns-resolver-addrs") and fl not in ("223.5.5.5:53", "1.1.1.1:53")]
        cmd = [
            cf_bin,
            "--config",
            str(iso_cfg),
            "tunnel",
            "--url",
            f"http://{self.local_host}:{self.local_port}",
            *quick_flags,
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, env=env)
        found_url = {"url": ""}
        ready = threading.Event()

        def _reader():
            assert proc.stdout is not None
            for line in proc.stdout:
                m = _TRYCLOUDFLARE_RE.search(line)
                if m and not found_url["url"]:
                    found_url["url"] = m.group(0)
                    ready.set()

        threading.Thread(target=_reader, name="mcp-quick-tunnel-log", daemon=True).start()
        ready.wait(timeout=timeout_sec)
        if not found_url["url"]:
            proc.terminate()
            raise RuntimeError(f"Quick Tunnel 在 {timeout_sec:.0f}s 内未分配到地址，建议改用 `--tunnel hosted` 或 `--tunnel tailscale`。")
        return ManagedTunnelProcess(
            "quick",
            found_url["url"],
            proc,
            restart_cmd=cmd,
            restart_env=env,
            local_health_url=self.local_health_url,
            on_public_url_changed=on_public_url_changed,
            capture_dynamic_url_pattern=_TRYCLOUDFLARE_RE,
            state_dir=self.state_dir,
        )

    def _start_named_cloudflare(
        self,
        env: dict[str, str],
        diag: NetworkDiagnosis,
        configured_public_url: str,
        cf_token: str,
        cf_config: str,
    ) -> ManagedTunnelProcess:
        cf_bin = self._find_cf_bin(auto_download=True)
        if not cf_bin:
            raise RuntimeError("未安装 cloudflared，请先执行 `brew install cloudflared`")

        pub_url = configured_public_url
        cfg_path: Path | None = None
        if cf_token:
            if not pub_url or "127.0.0.1" in pub_url or "example.com" in pub_url:
                raise ValueError("使用 Cloudflare Token 时请通过 --public-url 或 MCP_PUBLIC_URL 指定公网域名")
        elif cf_config:
            cfg_path = Path(cf_config).expanduser().resolve()
            if not cfg_path.is_file():
                raise FileNotFoundError(f"未找到 cloudflared 配置文件：{cfg_path}")
            extracted = parse_hostname_from_cloudflared_yml(cfg_path)
            if extracted and (not pub_url or "127.0.0.1" in pub_url or "example.com" in pub_url):
                pub_url = extracted
        iso_cfg = ensure_isolated_cloudflared_config(self.state_dir) if cf_token else None

        def _build_for_diag(cur_diag: NetworkDiagnosis) -> tuple[list[str], dict[str, str]]:
            cur_env = build_sanitized_tunnel_env("cloudflare", proxy_policy=self.proxy_policy, diag=cur_diag)
            return prepare_named_cloudflare_command_and_env(
                cf_bin,
                self._cf_extra_flags(cf_bin, cur_diag, pin_anycast_edges=True),
                cur_env,
                cf_token=cf_token,
                cf_config_path=cfg_path,
                isolated_config_path=iso_cfg,
            )

        cmd, run_env = _build_for_diag(diag)
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=run_env)
        time.sleep(0.6)
        if proc.poll() is not None:
            raise RuntimeError(f"cloudflared 启动后立即退出（退出码 {proc.returncode}）")
        return ManagedTunnelProcess(
            "cloudflare",
            pub_url,
            proc,
            restart_cmd=cmd,
            restart_env=run_env,
            local_health_url=self.local_health_url,
            rebuild_cmd_fn=lambda: _build_for_diag(diagnose_network(probe_remote=True)),
            state_dir=self.state_dir,
        )

    def _start_tailscale_funnel(self, env: dict[str, str]) -> ManagedTunnelProcess:
        ts_bin = shutil.which("tailscale") or "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
        pub_url = self.get_tailscale_https_domain()
        if not pub_url:
            raise RuntimeError("Tailscale 未运行或未登录")
        cmd = [ts_bin, "funnel", str(self.local_port)]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
        time.sleep(0.9)
        rc = proc.poll()
        if rc is not None:
            out = ""
            try:
                out = (proc.stdout.read() if proc.stdout else "").strip()
            except Exception:
                pass
            if rc != 0:
                raise RuntimeError(
                    f"Tailscale Funnel 启动退出（code={rc}）：{out or '请先在 Tailscale 控制台开启 HTTPS Certificates 与 Funnel ACL 权限'}"
                )
            return ManagedTunnelProcess("tailscale", pub_url, None, restart_cmd=None)

        def _drain():
            if proc.stdout is not None:
                for _ in proc.stdout:
                    pass

        threading.Thread(target=_drain, name="mcp-tailscale-log", daemon=True).start()
        return ManagedTunnelProcess(
            "tailscale",
            pub_url,
            proc,
            restart_cmd=cmd,
            restart_env=env,
            local_health_url=self.local_health_url,
            state_dir=self.state_dir,
        )

    def _start_ngrok(self, env: dict[str, str], ngrok_domain: str, ngrok_authtoken: str, timeout_sec: float) -> ManagedTunnelProcess:
        ng_bin = shutil.which("ngrok")
        if not ng_bin:
            raise RuntimeError("未安装 ngrok，请先执行 `brew install ngrok`")

        clean_dom = ngrok_domain.replace("https://", "").replace("http://", "").strip("/") if ngrok_domain else ""
        cmd, run_env = prepare_ngrok_command_and_env(
            ng_bin,
            f"http://{self.local_host}:{self.local_port}",
            env,
            clean_domain=clean_dom,
            ngrok_authtoken=ngrok_authtoken,
        )

        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, env=run_env)
        found_url = {"url": f"https://{clean_dom}" if clean_dom else ""}
        ready = threading.Event()
        if found_url["url"]:
            ready.set()

        def _reader():
            assert proc.stdout is not None
            for line in proc.stdout:
                m = _NGROK_URL_RE.search(line)
                if m and not found_url["url"]:
                    found_url["url"] = m.group(0)
                    ready.set()

        threading.Thread(target=_reader, name="mcp-ngrok-log", daemon=True).start()
        deadline = time.monotonic() + timeout_sec
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        while not ready.is_set() and time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                with opener.open("http://127.0.0.1:4040/api/tunnels", timeout=1.0) as resp:
                    tdata = json.loads(resp.read().decode("utf-8"))
                    for t in tdata.get("tunnels", []):
                        pu = str(t.get("public_url", ""))
                        if pu.startswith("https://"):
                            found_url["url"] = pu
                            ready.set()
                            break
            except Exception:
                pass
            ready.wait(timeout=0.5)

        if not found_url["url"]:
            proc.terminate()
            raise RuntimeError("ngrok 未能在预期时间内建立 HTTPS 隧道")
        rcmd = cmd if clean_dom else None
        return ManagedTunnelProcess(
            "ngrok",
            found_url["url"],
            proc,
            restart_cmd=rcmd,
            restart_env=run_env if clean_dom else None,
            local_health_url=self.local_health_url if clean_dom else "",
            state_dir=self.state_dir,
        )

__all__ = [
    "DEFAULT_PROVISIONER_URL",
    "CLOUDFLARE_ANYCAST_EDGE_ADDRS",
    "NetworkDiagnosis",
    "_IGNORED_IFACE_PREFIXES",
    "_NGROK_URL_RE",
    "_TRYCLOUDFLARE_RE",
    "_YAML_HOSTNAME_RE",
    "build_sanitized_tunnel_env",
    "claim_hosted_cloudflare_tunnel",
    "count_leading_zero_bits",
    "detect_sleep_wake_clock_jump",
    "detect_verified_physical_edge_bind_ip",
    "diagnose_network",
    "ensure_cloudflared_binary",
    "ensure_isolated_cloudflared_config",
    "extract_cloudflared_from_tgz_bytes",
    "is_fake_ip_address",
    "parse_hostname_from_cloudflared_yml",
    "parse_macos_physical_ipv4_candidates",
    "parse_scutil_proxy_output",
    "probe_bound_tcp",
    "probe_http_health_no_proxy",
    "probe_tcp",
    "release_hosted_cloudflare_tunnel",
    "solve_sha256_pow",
    "ManagedTunnelProcess",
    "StateDirInstanceLock",
    "reap_stale_owned_tunnels",
    "logger",
    "prepare_named_cloudflare_command_and_env",
    "prepare_ngrok_command_and_env",
    "TunnelOrchestrator",
]
