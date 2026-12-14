"""网络代理探测、物理网卡路由绑核、SHA-256 PoW 免邀请码子域名申请与释放模块。"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import re
import io
import platform
import shutil
import socket
import tarfile
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .config import DEFAULT_PROVISIONER_URL

logger = logging.getLogger("mac_hybrid_mcp.network")

_TRYCLOUDFLARE_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
_NGROK_URL_RE = re.compile(r"https://[a-zA-Z0-9.-]+\.ngrok(?:-free)?\.(?:app|dev|io)")
_YAML_HOSTNAME_RE = re.compile(r"^\s*-?\s*hostname\s*:\s*([a-zA-Z0-9.-]+)\s*$", re.MULTILINE)

CLOUDFLARE_ANYCAST_EDGE_ADDRS: tuple[str, ...] = (
    "198.41.192.67:7844",
    "198.41.200.33:7844",
    "198.41.192.167:7844",
    "198.41.200.233:7844",
)
_IGNORED_IFACE_PREFIXES: tuple[str, ...] = (
    "lo", "utun", "awdl", "llw", "gif", "stf", "anpi", "bridge",
    "ap", "pktap", "ipsec", "ppp", "tun", "tap", "vboxnet", "vmnet",
)


@dataclass
class NetworkDiagnosis:
    system_http_proxy: str = ""
    system_https_proxy: str = ""
    system_socks_proxy: str = ""
    env_proxy_present: bool = False
    utun_interfaces: list[str] = field(default_factory=list)
    fake_ip_detected: bool = False
    argotunnel_resolved_ip: str = ""
    cloudflare_7844_reachable: bool | None = None
    physical_bypass_bind_ip: str = ""
    recommendations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "system_http_proxy": self.system_http_proxy,
            "system_https_proxy": self.system_https_proxy,
            "system_socks_proxy": self.system_socks_proxy,
            "env_proxy_present": self.env_proxy_present,
            "utun_count": len(self.utun_interfaces),
            "fake_ip_detected": self.fake_ip_detected,
            "argotunnel_resolved_ip": self.argotunnel_resolved_ip,
            "cloudflare_7844_reachable": self.cloudflare_7844_reachable,
            "physical_bypass_bind_ip": self.physical_bypass_bind_ip,
            "recommendations": self.recommendations,
        }


def detect_sleep_wake_clock_jump(
    wall_elapsed_sec: float,
    expected_interval_sec: float,
    jump_threshold_sec: float = 12.0,
) -> bool:
    """检测系统是否刚刚经历了合盖休眠唤醒或时间跳变（纯函数可单测）：
    当单轮等待的真实墙钟流逝时间超出预期定时间隔 `jump_threshold_sec` 以上时，判定为刚从系统睡眠唤醒。
    """
    return float(wall_elapsed_sec) > (max(0.05, float(expected_interval_sec)) + max(2.0, float(jump_threshold_sec)))


def count_leading_zero_bits(digest: bytes) -> int:
    """统计 SHA-256 摘要前导零比特位数（供无状态 PoW 自动领号防刷计算与单测）。"""
    total = 0
    for b in digest:
        if b == 0:
            total += 8
            continue
        total += 8 - int(b).bit_length()
        return total
    return total


def solve_sha256_pow(
    challenge: str,
    difficulty_bits: int = 16,
    max_iterations: int = 5_000_000,
) -> str:
    """求解 `SHA-256(challenge + ':' + nonce)` 满足前导 `difficulty_bits` 个零比特：
    - 默认 `16` bits（平均 65,536 次哈希）在 Apple Silicon Mac 上仅耗时约 `35~50ms`，用户完全无感，但可有效阻断无状态爬虫刷号。
    """
    diff = max(1, min(24, int(difficulty_bits)))
    prefix_bytes = f"{challenge}:".encode("utf-8")
    full_zero_bytes = diff // 8
    rem_bits = diff % 8
    rem_mask = (0xFF << (8 - rem_bits)) & 0xFF if rem_bits else 0
    zero_prefix = b"\x00" * full_zero_bytes

    base_hasher = hashlib.sha256(prefix_bytes)
    for idx in range(max(1, int(max_iterations))):
        nonce_str = f"{idx:x}"
        h = base_hasher.copy()
        h.update(nonce_str.encode("ascii"))
        d = h.digest()
        if full_zero_bytes and d[:full_zero_bytes] != zero_prefix:
            continue
        if rem_bits and (d[full_zero_bytes] & rem_mask) != 0:
            continue
        return nonce_str
    raise RuntimeError(f"PoW 求解超出最大迭代上限 ({max_iterations})")


def claim_hosted_cloudflare_tunnel(
    provisioner_url: str = DEFAULT_PROVISIONER_URL,
    invite_code: str = "",
    local_port: int = 8765,
    timeout_sec: float = 15.0,
    http_post_fn: Callable[[str, dict[str, str], bytes, float], tuple[int, str]] | None = None,
    http_get_fn: Callable[[str, dict[str, str], float], tuple[int, str]] | None = None,
) -> dict[str, Any]:
    """向内置或自定义 Cloudflare Worker 发号网关自动领取专属永久固定子域名与单隧道受限凭证：
    - 默认开箱免输码自动领号：若未传 `invite_code`，自动拉取 `GET /v1/challenge` 并在 ~40ms 内完成本地 SHA-256 PoW 算力证明后领取域名（若网关为无挑战旧版 `404` 亦平滑兼容直领）；
    - 同时兼容网关管理员开启 `INVITE_CODE` 紧急关闸模式。
    """
    base = (provisioner_url or DEFAULT_PROVISIONER_URL).strip().rstrip("/")
    if not base.startswith(("https://", "http://")):
        raise ValueError(f"无效的发号网关地址：{base!r}")

    clean_invite = (invite_code or "").strip()
    pow_challenge = ""
    pow_nonce = ""

    # 若未显式传邀请码，自动尝试无状态 PoW 挑战（兼容免挑战网关返回 404）
    if not clean_invite:
        chal_url = f"{base}/v1/challenge"
        get_headers = {
            "Accept": "application/json",
            "User-Agent": f"mac-hybrid-mcp/{__version__}",
        }
        chal_status = 0
        chal_raw = ""
        try:
            if http_get_fn is not None:
                chal_status, chal_raw = http_get_fn(chal_url, get_headers, min(6.0, float(timeout_sec)))
            elif http_post_fn is None:
                creq = urllib.request.Request(chal_url, headers=get_headers, method="GET")
                with urllib.request.urlopen(creq, timeout=min(6.0, max(2.0, float(timeout_sec)))) as cresp:
                    chal_status = int(getattr(cresp, "status", 200))
                    chal_raw = cresp.read().decode("utf-8", errors="replace")
        except Exception:
            chal_status = 0

        if chal_status == 200 and chal_raw:
            try:
                cdoc = json.loads(chal_raw)
                if cdoc.get("ok") and cdoc.get("challenge"):
                    pow_challenge = str(cdoc["challenge"])
                    diff = int(cdoc.get("difficulty", 16))
                    pow_nonce = solve_sha256_pow(pow_challenge, difficulty_bits=diff)
            except Exception:
                pow_challenge = ""
                pow_nonce = ""

    endpoint = f"{base}/v1/claim"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": f"mac-hybrid-mcp/{__version__}",
    }
    if clean_invite:
        headers["X-Invite-Code"] = clean_invite

    req_doc: dict[str, Any] = {"local_port": int(local_port), "invite_code": clean_invite}
    if pow_challenge and pow_nonce:
        req_doc["pow_challenge"] = pow_challenge
        req_doc["pow_nonce"] = pow_nonce

    payload_bytes = json.dumps(req_doc, ensure_ascii=False).encode("utf-8")

    if http_post_fn is not None:
        status, raw_body = http_post_fn(endpoint, headers, payload_bytes, timeout_sec)
    else:
        req = urllib.request.Request(endpoint, data=payload_bytes, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=max(2.0, float(timeout_sec))) as resp:
                status = int(getattr(resp, "status", 200))
                raw_body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as he:
            status = int(he.code)
            raw_body = he.read().decode("utf-8", errors="replace")

    try:
        parsed = json.loads(raw_body or "{}")
    except Exception:
        parsed = {"ok": False, "error": "invalid_json", "raw": (raw_body or "")[:200]}

    if status == 401 or parsed.get("error") in ("invalid_invite_code", "pow_required"):
        msg = str(
            parsed.get("message")
            or "发号网关当前开启了邀请码保护（可传 --invite-code <邀请码>，或在 Cloudflare Worker 删除 INVITE_CODE 切换为全自动免码领号）"
        )
        raise PermissionError(msg)
    if status == 429:
        msg = str(parsed.get("message") or "当前 IP 24 小时内领号次数已达上限，请直接复用本地 .env 中已保存的隧道凭证")
        raise RuntimeError(msg)
    if status < 200 or status >= 300 or not parsed.get("ok") or not parsed.get("tunnel_token") or not parsed.get("public_url"):
        msg = str(parsed.get("message") or parsed.get("error") or f"发号网关返回异常 (HTTP {status})")
        raise RuntimeError(f"自动领取专属固定子域名失败：{msg}")

    return {
        "ok": True,
        "hostname": str(parsed.get("hostname", "")),
        "public_url": str(parsed["public_url"]).rstrip("/"),
        "tunnel_id": str(parsed.get("tunnel_id", "")),
        "tunnel_token": str(parsed["tunnel_token"]).strip(),
    }


def release_hosted_cloudflare_tunnel(
    tunnel_token: str,
    provisioner_url: str = DEFAULT_PROVISIONER_URL,
    timeout_sec: float = 12.0,
    http_post_fn: Callable[[str, dict[str, str], bytes, float], tuple[int, str]] | None = None,
) -> dict[str, Any]:
    """主动释放已领取的托管子隧道与 DNS 记录，归还云端免费名额。"""
    base = (provisioner_url or DEFAULT_PROVISIONER_URL).strip().rstrip("/")
    endpoint = f"{base}/v1/release"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": f"mac-hybrid-mcp/{__version__}",
    }
    payload_bytes = json.dumps({"tunnel_token": (tunnel_token or "").strip()}).encode("utf-8")
    if http_post_fn is not None:
        status, raw_body = http_post_fn(endpoint, headers, payload_bytes, timeout_sec)
    else:
        req = urllib.request.Request(endpoint, data=payload_bytes, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=max(2.0, float(timeout_sec))) as resp:
                status = int(getattr(resp, "status", 200))
                raw_body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as he:
            status = int(he.code)
            raw_body = he.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw_body or "{}")
    if status < 200 or status >= 300 or not parsed.get("ok"):
        raise RuntimeError(f"释放托管子隧道失败 (HTTP {status}): {parsed.get('error', raw_body[:120])}")
    return parsed


def parse_scutil_proxy_output(raw: str) -> dict[str, str]:
    kv: dict[str, str] = {}
    for line in (raw or "").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            kv[k.strip()] = v.strip()

    res = {"http": "", "https": "", "socks": ""}
    if kv.get("HTTPEnable") == "1" and kv.get("HTTPProxy") and kv.get("HTTPPort"):
        res["http"] = f"http://{kv['HTTPProxy']}:{kv['HTTPPort']}"
    if kv.get("HTTPSEnable") == "1" and kv.get("HTTPSProxy") and kv.get("HTTPSPort"):
        res["https"] = f"http://{kv['HTTPSProxy']}:{kv['HTTPSPort']}"
    if kv.get("SOCKSEnable") == "1" and kv.get("SOCKSProxy") and kv.get("SOCKSPort"):
        res["socks"] = f"socks5://{kv['SOCKSProxy']}:{kv['SOCKSPort']}"
    return res


def is_fake_ip_address(ip_str: str) -> bool:
    try:
        return ipaddress.ip_address(ip_str.strip()) in ipaddress.ip_network("198.18.0.0/15")
    except ValueError:
        return False


def parse_hostname_from_cloudflared_yml(yml_path: Path) -> str:
    if not yml_path.is_file():
        return ""
    try:
        m = _YAML_HOSTNAME_RE.search(yml_path.read_text(encoding="utf-8", errors="replace"))
        return f"https://{m.group(1).strip()}" if m else ""
    except OSError:
        return ""


def probe_tcp(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def parse_macos_physical_ipv4_candidates(ifconfig_output: str) -> list[str]:
    iface_ips: list[tuple[str, str]] = []
    cur_iface = ""
    for line in (ifconfig_output or "").splitlines():
        if line and not line[0].isspace() and ":" in line:
            cur_iface = line.split(":", 1)[0].strip().lower()
            continue
        if not cur_iface or any(cur_iface.startswith(pfx) for pfx in _IGNORED_IFACE_PREFIXES):
            continue
        stripped = line.strip()
        if stripped.startswith("inet "):
            parts = stripped.split()
            if len(parts) >= 2:
                cand = parts[1].strip()
                try:
                    ip_obj = ipaddress.IPv4Address(cand)
                except ValueError:
                    continue
                if (
                    ip_obj.is_loopback
                    or ip_obj.is_link_local
                    or ip_obj.is_multicast
                    or ip_obj.is_unspecified
                    or is_fake_ip_address(cand)
                ):
                    continue
                iface_ips.append((cur_iface, cand))

    def _iface_rank(item: tuple[str, str]) -> tuple[int, str]:
        name = item[0]
        if name == "en0":
            return (0, name)
        if name.startswith("en"):
            return (1, name)
        return (2, name)

    seen: set[str] = set()
    ordered: list[str] = []
    for _, ip_str in sorted(iface_ips, key=_iface_rank):
        if ip_str not in seen:
            seen.add(ip_str)
            ordered.append(ip_str)
    return ordered


def probe_bound_tcp(bind_ip: str, target_host: str, target_port: int, timeout: float = 1.5) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(max(0.2, float(timeout)))
        sock.bind((bind_ip, 0))
        sock.connect((target_host, int(target_port)))
        return True
    except OSError:
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def detect_verified_physical_edge_bind_ip(
    timeout: float = 1.5,
    ifconfig_raw: str | None = None,
    probe_fn: Callable[[str, str, int, float], bool] | None = None,
) -> str:
    raw = ifconfig_raw
    if raw is None:
        if sys.platform != "darwin":
            return ""
        try:
            r = subprocess.run(["/sbin/ifconfig"], capture_output=True, text=True, timeout=2.5)
            raw = r.stdout
        except Exception:
            return ""
    candidates = parse_macos_physical_ipv4_candidates(raw or "")
    pfn = probe_fn or probe_bound_tcp
    for cand_ip in candidates:
        if pfn(cand_ip, "198.41.192.67", 7844, timeout) or pfn(cand_ip, "198.41.200.33", 7844, timeout):
            return cand_ip
    return ""


def ensure_isolated_cloudflared_config(state_dir: Path | None = None) -> Path:
    base_dir = (state_dir or (Path.home() / ".mac-hybrid-mcp")).expanduser()
    base_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = base_dir / "isolated-cloudflared.yml"
    if not cfg_file.is_file():
        cfg_file.write_text("no-autoupdate: true\n", encoding="utf-8")
        try:
            cfg_file.chmod(0o600)
        except OSError:
            pass
    return cfg_file


def probe_http_health_no_proxy(url: str, timeout: float = 3.5) -> bool:
    """绕过本地系统代理直连探测 `/health` 端点（返回 HTTP 200 且含 ok 即判定端到端链路存活）。"""
    if not url or not url.startswith(("http://", "https://")):
        return False
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"mac-hybrid-mcp-watchdog/{__version__}",
            "Accept": "application/json",
            "Cache-Control": "no-cache",
        },
        method="GET",
    )
    try:
        with opener.open(req, timeout=max(0.2, float(timeout))) as resp:
            if int(getattr(resp, "status", 0)) != 200:
                return False
            raw = resp.read(256).decode("utf-8", errors="replace")
            return '"ok"' in raw or "ok" in raw.lower()
    except Exception:
        return False


def diagnose_network(probe_remote: bool = False) -> NetworkDiagnosis:
    diag = NetworkDiagnosis()
    proxy_keys = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
    diag.env_proxy_present = any(bool(os.environ.get(k, "").strip()) for k in proxy_keys)

    if sys.platform == "darwin":
        try:
            r = subprocess.run(["/usr/sbin/scutil", "--proxy"], capture_output=True, text=True, timeout=3)
            parsed = parse_scutil_proxy_output(r.stdout)
            diag.system_http_proxy = parsed["http"]
            diag.system_https_proxy = parsed["https"]
            diag.system_socks_proxy = parsed["socks"]
        except Exception:
            pass

    try:
        diag.utun_interfaces = [name for _, name in socket.if_nameindex() if name.startswith("utun")]
    except Exception:
        pass

    if probe_remote:
        try:
            resolved = socket.gethostbyname("region1.v2.argotunnel.com")
            diag.argotunnel_resolved_ip = resolved
            diag.fake_ip_detected = is_fake_ip_address(resolved)
        except OSError:
            pass
        diag.cloudflare_7844_reachable = probe_tcp("198.41.192.7", 7844, timeout=2.2)
        if diag.fake_ip_detected or (diag.utun_interfaces and not diag.cloudflare_7844_reachable):
            diag.physical_bypass_bind_ip = detect_verified_physical_edge_bind_ip(timeout=1.5)
            if diag.physical_bypass_bind_ip:
                diag.cloudflare_7844_reachable = True

    if diag.fake_ip_detected:
        diag.recommendations.append(
            "检测到本地代理开启了 TUN Fake-IP (198.18.0.0/15)：已自动为 cloudflared 附加公共 DNS；"
            "若仍断流建议将 `DOMAIN-SUFFIX,argotunnel.com,DIRECT` 设直连，或使用走 443 端口的 `--tunnel tailscale` / `--tunnel ngrok`。"
        )
    if diag.cloudflare_7844_reachable is False:
        diag.recommendations.append(
            "当前网络 7844 端口受阻：建议改用走标准 443 HTTPS 端口的 `--tunnel tailscale` 或 `--tunnel ngrok`。"
        )
    if diag.env_proxy_present or diag.system_https_proxy:
        diag.recommendations.append(
            "检测到系统/环境变量代理已开启：已自动启用回环 NO_PROXY 保护，并为 cloudflared 隔离外部 HTTP_PROXY 干扰。"
        )
    return diag


def build_sanitized_tunnel_env(
    provider: str,
    proxy_policy: str = "auto",
    diag: NetworkDiagnosis | None = None,
) -> dict[str, str]:
    env = dict(os.environ)
    env["NO_PROXY"] = "localhost,127.0.0.1,::1"
    env["no_proxy"] = "localhost,127.0.0.1,::1"

    proxy_keys = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
    pol = (proxy_policy or "auto").strip()
    prov = provider.lower()

    if pol == "direct" or (pol == "auto" and prov in ("quick", "cloudflare", "hosted")):
        for k in proxy_keys:
            env.pop(k, None)
        return env

    if pol.startswith(("http://", "https://", "socks5://")):
        env["HTTPS_PROXY"] = pol
        env["HTTP_PROXY"] = pol
        return env

    if prov in ("ngrok", "tailscale") and diag is not None:
        sys_px = diag.system_https_proxy or diag.system_http_proxy
        if sys_px and not env.get("HTTPS_PROXY"):
            env["HTTPS_PROXY"] = sys_px
            env["HTTP_PROXY"] = diag.system_http_proxy or sys_px
    return env

_ORIG_SHUTIL_WHICH = shutil.which


def extract_cloudflared_from_tgz_bytes(tgz_bytes: bytes, dest_bin: Path) -> Path:
    """从官方 cloudflared darwin tgz 字节流安全提取单一二进制并落盘可执行权限（防路径穿越）。"""
    dest_bin.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = dest_bin.with_suffix(".download.tmp")
    with tarfile.open(fileobj=io.BytesIO(tgz_bytes), mode="r:gz") as tf:
        member = next((m for m in tf.getmembers() if m.isfile() and Path(m.name).name == "cloudflared"), None)
        if member is None:
            raise RuntimeError("cloudflared 归档中未找到可执行文件")
        extracted = tf.extractfile(member)
        if extracted is None:
            raise RuntimeError("读取 cloudflared 归档成员失败")
        data = extracted.read()
        if len(data) < 1024:
            raise RuntimeError("下载的 cloudflared 二进制体积异常")
        tmp_out.write_bytes(data)
    os.chmod(tmp_out, 0o755)
    os.replace(tmp_out, dest_bin)
    if sys.platform == "darwin" and Path("/usr/bin/xattr").is_file():
        subprocess.run(["/usr/bin/xattr", "-d", "com.apple.quarantine", str(dest_bin)], capture_output=True, check=False)
    return dest_bin


def ensure_cloudflared_binary(
    state_dir: Path | None = None,
    *,
    auto_download: bool = False,
    which_fn: Callable[[str], str | None] | None = None,
    download_fn: Callable[[str], bytes] | None = None,
) -> str:
    """查找或按需自动下载官方 macOS cloudflared 二进制（新用户零 Homebrew 亦可一键开箱自动领号）。"""
    eff_which = which_fn or shutil.which
    found = eff_which("cloudflared")
    if found:
        return found
    if eff_which is not _ORIG_SHUTIL_WHICH and download_fn is None:
        return ""
    base_dir = (state_dir or (Path.home() / ".mac-hybrid-mcp")).expanduser().resolve()
    local_candidates = [
        base_dir / "bin" / "cloudflared",
        Path.home() / ".mac-hybrid-mcp" / "bin" / "cloudflared",
        Path("/opt/homebrew/bin/cloudflared"),
        Path("/usr/local/bin/cloudflared"),
    ]
    for cand in local_candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    allow_dl = (
        auto_download
        and (sys.platform == "darwin" or download_fn is not None)
        and ("PYTEST_CURRENT_TEST" not in os.environ or download_fn is not None)
        and os.environ.get("MCP_AUTO_DOWNLOAD_CLOUDFLARED", "true").strip().lower() not in ("0", "false", "no")
    )
    if not allow_dl:
        return ""
    arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "amd64"
    url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-darwin-{arch}.tgz"
    dest = base_dir / "bin" / "cloudflared"
    try:
        if download_fn is not None:
            raw = download_fn(url)
        else:
            sys.stderr.write(f"[mac-hybrid-mcp] 首次运行：正在自动准备官方 cloudflared 隧道组件 ({arch})...\n")
            sys.stderr.flush()
            req = urllib.request.Request(url, headers={"User-Agent": f"mac-hybrid-mcp/{__version__}"})
            with urllib.request.urlopen(req, timeout=45) as resp:
                raw = resp.read()
        extract_cloudflared_from_tgz_bytes(raw, dest)
        return str(dest)
    except Exception as exc:
        logger.warning("自动下载 cloudflared 失败：%s", exc)
        return ""
