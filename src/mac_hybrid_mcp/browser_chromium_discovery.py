"""Chromium 多浏览器 Profile 同步、DevTools 活跃端口探测与页面内异步 Fetch 脚本构建模块。"""

from __future__ import annotations
import sys
from typing import Callable

import json
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .browser_v126_ext import (
    CHROMIUM_CHANNEL_SPECS,
    discover_dynamic_chromium_user_data_dirs,
)

def _truncate_fetch_payload(raw_text: str, content_type: str, max_chars: int = 16000) -> tuple[Any, bool]:
    cap = max(512, min(120000, int(max_chars or 16000)))
    txt = str(raw_text or "")
    truncated = len(txt) > cap
    looks_json = ("json" in (content_type or "").lower()) or txt.lstrip().startswith(("{", "["))
    if looks_json and not truncated:
        try:
            return json.loads(txt), False
        except Exception:
            pass
    if looks_json and truncated:
        try:
            parsed = json.loads(txt)
            compact = json.dumps(parsed, ensure_ascii=False)
            if len(compact) <= cap:
                return parsed, False
            return compact[:cap] + f"\n...[JSON truncated at {cap} chars]", True
        except Exception:
            pass
    if truncated:
        return txt[:cap] + f"\n...[truncated at {cap} chars]", True
    return txt, False


def _default_chromium_user_data_dirs(channel_hint: str = "chrome", home: Path | None = None) -> list[Path]:
    h = home or Path.home()
    app_sup = h / "Library" / "Application Support"
    mapping = {
        ch: [app_sup / rel for rel in spec["rel_user_data_dirs"]]
        for ch, spec in CHROMIUM_CHANNEL_SPECS.items()
    }
    for dyn_k, dyn_paths in discover_dynamic_chromium_user_data_dirs(home=home).items():
        mapping.setdefault(dyn_k, dyn_paths)
    key = (channel_hint or "chrome").strip().lower()
    ordered: list[Path] = []
    if key in mapping:
        ordered.extend(mapping[key])
    for k, paths in mapping.items():
        if k != key:
            ordered.extend(paths)
    return ordered


def _probe_local_port(host: str, port: int, timeout: float = 0.22) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def detect_latest_chromium_profile(
    channel_hint: str = "chrome",
    home: Path | None = None,
    user_data_dirs: list[Path] | None = None,
    preferred_profile: str | None = None,
) -> dict[str, Any] | None:
    """读取 Chrome/Chromium 本地 Local State，自动识别用户最近使用的真实 Profile（避免回退成空白配置）。"""
    candidates = list(user_data_dirs) if user_data_dirs is not None else _default_chromium_user_data_dirs(channel_hint, home=home)
    for udir in candidates:
        udir_p = Path(udir)
        ls_path = udir_p / "Local State"
        if not ls_path.is_file():
            continue
        try:
            data = json.loads(ls_path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            continue
        prof_section = data.get("profile") if isinstance(data, dict) else None
        if not isinstance(prof_section, dict):
            continue
        info_cache = prof_section.get("info_cache") if isinstance(prof_section.get("info_cache"), dict) else {}

        chosen: str | None = None
        pref_q = (
            str(preferred_profile).strip()
            if preferred_profile is not None
            else os.environ.get("MCP_CHROME_PROFILE", "").strip()
        ).lower()
        if pref_q and info_cache:
            for k, meta in info_cache.items():
                if not isinstance(meta, dict) or not (udir_p / str(k)).is_dir():
                    continue
                hay = " ".join(
                    str(v or "")
                    for v in (k, meta.get("name"), meta.get("gaia_name"), meta.get("user_name"))
                ).lower()
                if pref_q == str(k).lower() or pref_q == str(meta.get("name") or "").lower() or pref_q in hay:
                    chosen = str(k)
                    break
        last_used = str(prof_section.get("last_used") or "").strip()
        if not chosen and last_used and (udir_p / last_used).is_dir():
            chosen = last_used
        if not chosen:
            last_active = prof_section.get("last_active_profiles")
            if isinstance(last_active, list):
                for name in last_active:
                    cand_n = str(name or "").strip()
                    if cand_n and (udir_p / cand_n).is_dir():
                        chosen = cand_n
                        break
        if not chosen and info_cache:
            ranked = sorted(
                (
                    (float((meta or {}).get("active_time", 0.0) or 0.0), str(k))
                    for k, meta in info_cache.items()
                    if isinstance(meta, dict) and (udir_p / str(k)).is_dir()
                ),
                reverse=True,
            )
            if ranked:
                chosen = ranked[0][1]
        if not chosen and (udir_p / "Default").is_dir():
            chosen = "Default"
        if not chosen:
            continue

        meta = info_cache.get(chosen) if isinstance(info_cache.get(chosen), dict) else {}
        return {
            "user_data_dir": udir_p,
            "profile_dir_name": chosen,
            "profile_path": udir_p / chosen,
            "display_name": str(meta.get("name") or chosen),
            "user_name": str(meta.get("user_name") or ""),
            "active_time": float(meta.get("active_time", 0.0) or 0.0),
        }
    return None


def sync_latest_chromium_profile(
    target_user_data_dir: Path,
    channel_hint: str = "chrome",
    home: Path | None = None,
    user_data_dirs: list[Path] | None = None,
    preferred_profile: str | None = None,
) -> dict[str, Any] | None:
    """只读轻量镜像用户指定或最近使用的 Chromium Profile（含 SQLite WAL 登录态检测与双向防反向覆盖保护，耗时 <100ms）。"""

    info = detect_latest_chromium_profile(
        channel_hint=channel_hint,
        home=home,
        user_data_dirs=user_data_dirs,
        preferred_profile=preferred_profile,
    )
    if not info:
        return None

    src_udir: Path = Path(info["user_data_dir"])
    prof_name: str = str(info["profile_dir_name"])
    src_prof: Path = Path(info["profile_path"])
    dst_udir = Path(target_user_data_dir)
    dst_prof = dst_udir / prof_name

    try:
        if dst_udir.resolve() == src_udir.resolve():
            return {**info, "changed": False, "cookies_updated": False, "synced": False}
    except Exception:
        pass

    def _safe_mtime(p: Path) -> float:
        try:
            return float(p.stat().st_mtime) if p.exists() else 0.0
        except Exception:
            return 0.0

    def _cookie_tree_mtime(prof_p: Path) -> float:
        return max(
            _safe_mtime(prof_p / "Cookies"),
            _safe_mtime(prof_p / "Cookies-wal"),
            _safe_mtime(prof_p / "Network" / "Cookies"),
            _safe_mtime(prof_p / "Network" / "Cookies-wal"),
            _safe_mtime(prof_p / "Extension Cookies"),
            _safe_mtime(prof_p / "Extension Cookies-wal"),
        )

    src_cookies_mt = _cookie_tree_mtime(src_prof)
    dst_cookies_mt = _cookie_tree_mtime(dst_prof)
    src_prefs_mt = _safe_mtime(src_prof / "Preferences")
    stamp_path = dst_udir / ".mcp_synced_profile.json"
    prev_stamp: dict[str, Any] = {}
    if stamp_path.is_file():
        try:
            prev_stamp = json.loads(stamp_path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            prev_stamp = {}

    same_profile = (
        prev_stamp.get("profile_dir_name") == prof_name
        and prev_stamp.get("source_user_data_dir") == str(src_udir)
        and dst_prof.is_dir()
    )
    prev_cookies_mt = float(prev_stamp.get("cookies_mtime", -1.0) or -1.0)
    prev_prefs_mt = float(prev_stamp.get("prefs_mtime", -1.0) or -1.0)
    prev_synced_at = float(prev_stamp.get("synced_at", 0.0) or 0.0)

    cookies_advanced = src_cookies_mt > 0.0 and (
        prev_cookies_mt < 0.0 or (src_cookies_mt - prev_cookies_mt) >= 0.5
    )

    # 防反向覆盖：仅当主 Chrome 自上次同步以来未发生新登录/Cookie 推进（not cookies_advanced），且用户在 AI 影子窗内新登了账号时才保留影子窗 Cookie
    if (
        same_profile
        and not cookies_advanced
        and dst_cookies_mt > 0.0
        and dst_cookies_mt > max(src_cookies_mt, prev_synced_at) + 0.5
    ):
        return {
            **info,
            "changed": False,
            "cookies_updated": False,
            "preserved_ai_login": True,
            "synced": False,
        }
    source_unchanged = (
        abs(prev_cookies_mt - src_cookies_mt) < 0.5
        and abs(prev_prefs_mt - src_prefs_mt) < 0.5
    )
    if same_profile and source_unchanged:
        return {**info, "changed": False, "cookies_updated": False, "synced": False}

    dst_udir.mkdir(parents=True, exist_ok=True)
    dst_prof.mkdir(parents=True, exist_ok=True)

    src_ls = src_udir / "Local State"
    if src_ls.is_file():
        try:
            ls_data = json.loads(src_ls.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(ls_data, dict):
                p_sec = ls_data.setdefault("profile", {})
                if isinstance(p_sec, dict):
                    p_sec["last_used"] = prof_name
                    p_sec["last_active_profiles"] = [prof_name]
                (dst_udir / "Local State").write_text(json.dumps(ls_data, ensure_ascii=False), encoding="utf-8")
        except Exception:
            try:
                shutil.copy2(src_ls, dst_udir / "Local State")
            except Exception:
                pass

    sync_files = (
        "Cookies",
        "Cookies-journal",
        "Cookies-wal",
        "Cookies-shm",
        "Preferences",
        "Secure Preferences",
        "Bookmarks",
        "Web Data",
        "Login Data",
        "History",
        "Extension Cookies",
        "Extension Cookies-journal",
        "Extension Cookies-wal",
        "Favicons",
    )
    for stale_rel in (
        "Cookies-wal", "Cookies-shm", "Cookies-journal",
        "Extension Cookies-wal", "Extension Cookies-shm", "Extension Cookies-journal",
        "Network/Cookies-wal", "Network/Cookies-shm", "Network/Cookies-journal",
    ):
        stale_p = dst_prof / stale_rel
        if stale_p.exists():
            try:
                stale_p.unlink()
            except OSError:
                pass

    for fname in sync_files:
        sp = src_prof / fname
        if sp.is_file():
            try:
                shutil.copy2(sp, dst_prof / fname)
            except Exception:
                pass

    def _ignore_locks(_dir: str, names: list[str]) -> list[str]:
        return [
            n for n in names
            if n in ("LOCK", "SingletonLock", "SingletonCookie", "SingletonSocket")
            or n.endswith(".lock")
            or n in ("Cache", "Code Cache", "GPUCache", "GrShaderCache", "DawnCache")
        ]

    sync_dirs = ("Network", "Local Storage", "Session Storage", "IndexedDB")
    for dname in sync_dirs:
        sd = src_prof / dname
        if sd.is_dir():
            try:
                shutil.copytree(sd, dst_prof / dname, dirs_exist_ok=True, ignore=_ignore_locks)
            except Exception:
                pass

    try:
        stamp_path.write_text(
            json.dumps(
                {
                    "profile_dir_name": prof_name,
                    "display_name": info["display_name"],
                    "source_user_data_dir": str(src_udir),
                    "cookies_mtime": src_cookies_mt,
                    "prefs_mtime": src_prefs_mt,
                    "synced_at": time.time(),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except Exception:
        pass

    return {
        **info,
        "changed": (not same_profile),
        "cookies_updated": bool(same_profile and cookies_advanced),
        "synced": True,
    }


def is_real_chromium_remote_debugging_enabled(
    channel_hint: str = "chrome",
    home: Path | None = None,
    user_data_dirs: list[Path] | None = None,
) -> bool:
    candidates = list(user_data_dirs) if user_data_dirs is not None else _default_chromium_user_data_dirs(channel_hint, home=home)
    for udir in candidates:
        ls_path = Path(udir) / "Local State"
        if not ls_path.is_file():
            continue
        try:
            data = json.loads(ls_path.read_text(encoding="utf-8", errors="ignore"))
            dt = data.get("devtools") if isinstance(data, dict) else None
            rd = dt.get("remote_debugging") if isinstance(dt, dict) else None
            if isinstance(rd, dict) and bool(rd.get("user-enabled")):
                return True
        except Exception:
            continue
    return False


def _parse_chromium_singleton_lock_pid(udir: Path) -> int | None:
    """从 Chromium user-data-dir 下的 SingletonLock 软链接（格式 '<hostname>-<pid>'）解析宿主进程 PID。"""
    lock_path = Path(udir) / "SingletonLock"
    try:
        if not os.path.islink(lock_path):
            return None
        raw_target = os.readlink(lock_path)
    except OSError:
        return None
    _, sep, pid_str = str(raw_target or "").strip().rpartition("-")
    if sep and pid_str.isdigit():
        pid = int(pid_str)
        return pid if pid > 0 else None
    return None


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_port_owned_by_chromium_channel(
    port: int,
    channel_hint: str = "chrome",
    expected_pid: int | None = None,
    lsof_runner: Callable[[list[str]], tuple[int, str]] | None = None,
) -> bool:
    """在 macOS 上通过 lsof 校验本地端口确实由目标 Chromium 浏览器进程（而非 ego lite / Electron 等其他应用）监听。"""
    if lsof_runner is None and (sys.platform != "darwin" or not Path("/usr/sbin/lsof").is_file()):
        return True
    cmd = ["/usr/sbin/lsof", "-nP", f"-iTCP:{int(port)}", "-sTCP:LISTEN", "-Fpc"]
    if expected_pid is not None and expected_pid > 0:
        cmd = ["/usr/sbin/lsof", "-nP", "-a", "-p", str(int(expected_pid)), f"-iTCP:{int(port)}", "-sTCP:LISTEN", "-Fpc"]
    try:
        if lsof_runner is not None:
            rc, out = lsof_runner(cmd)
        else:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=0.65, check=False)
            rc, out = r.returncode, (r.stdout or "")
    except Exception:
        return True
    clean_out = (out or "").strip()
    if rc != 0 or not clean_out:
        return False
    if expected_pid is not None and expected_pid > 0:
        return f"p{int(expected_pid)}" in clean_out.splitlines()

    ch = (channel_hint or "chrome").strip().lower()
    expected_tokens_map = {
        "chrome": ("google chrome", "google", "chrome", "chromium"),
        "arc": ("arc",),
        "brave": ("brave",),
        "msedge": ("microsoft edge", "microsoft", "msedge"),
    }
    allowed_tokens = expected_tokens_map.get(ch, ("google chrome", "google", "chrome", "chromium", "arc", "brave", "microsoft edge"))
    cmds = [
        ln[1:].replace("\\x20", " ").strip().lower()
        for ln in clean_out.splitlines()
        if ln.startswith("c") and ln[1:].strip()
    ]
    if not cmds:
        return False
    for c_name in cmds:
        if "ego" in c_name:
            continue
        if any(tok in c_name for tok in allowed_tokens):
            return True
    return False


def _is_devtools_port_valid_for_udir(
    udir: Path,
    port: int,
    channel_hint: str = "chrome",
    *,
    pid_alive_fn: Callable[[int], bool] = _is_pid_alive,
    lsof_runner: Callable[[list[str]], tuple[int, str]] | None = None,
) -> bool:
    """验证 DevToolsActivePort 并非历史残留，且其端口确实归属该 user-data-dir 的活动浏览器进程（而非被 ego lite 等占用）。"""
    owner_pid = _parse_chromium_singleton_lock_pid(Path(udir))
    if owner_pid is not None:
        if not pid_alive_fn(owner_pid):
            return False
        return _is_port_owned_by_chromium_channel(
            port,
            channel_hint=channel_hint,
            expected_pid=owner_pid,
            lsof_runner=lsof_runner,
        )
    if sys.platform == "darwin" and lsof_runner is None:
        # macOS 上活动 Chrome user-data-dir 必然持有 SingletonLock；无锁说明该配置目录未在运行，DevToolsActivePort 属残留文件
        return False
    return _is_port_owned_by_chromium_channel(
        port,
        channel_hint=channel_hint,
        lsof_runner=lsof_runner,
    )


def discover_local_chromium_cdp_ws(
    channel_hint: str = "chrome",
    user_data_dirs: list[Path] | None = None,
    port_probe_fn: Callable[[str, int], bool] | None = None,
    ownership_check_fn: Callable[[Path, int, str], bool] | None = None,
) -> str:
    probe = port_probe_fn or _probe_local_port
    check_owner = ownership_check_fn or (
        _is_devtools_port_valid_for_udir if port_probe_fn is None else (lambda _u, _p, _c: True)
    )
    candidates = list(user_data_dirs) if user_data_dirs is not None else _default_chromium_user_data_dirs(channel_hint)

    for udir in candidates:
        udir_p = Path(udir)
        port_file = udir_p / "DevToolsActivePort"
        if not port_file.is_file():
            continue
        try:
            lines = [ln.strip() for ln in port_file.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        except OSError:
            continue
        if not lines or not lines[0].isdigit():
            continue
        port = int(lines[0])
        if not (1024 <= port <= 65535):
            continue
        ws_path = lines[1] if (len(lines) >= 2 and lines[1].startswith("/devtools/")) else ""
        if probe("127.0.0.1", port) and check_owner(udir_p, port, channel_hint):
            return f"ws://127.0.0.1:{port}{ws_path}" if ws_path else f"http://127.0.0.1:{port}"

    if user_data_dirs is None and probe("127.0.0.1", 9222):
        if port_probe_fn is not None or _is_port_owned_by_chromium_channel(9222, channel_hint=channel_hint):
            return "http://127.0.0.1:9222"
    return ""


def _normalize_ref(ref: str) -> str:
    return str(ref or "").strip().lstrip("@")


def match_tab_by_query(tabs: list[dict[str, Any]], query: str) -> int | None:
    q = (query or "").strip()
    if not q:
        return None
    if q.isdigit():
        idx = int(q)
        return idx if 0 <= idx < len(tabs) else None
    ql = q.lower()
    for i, t in enumerate(tabs):
        if ql == str(t.get("title", "")).strip().lower():
            return i
    for i, t in enumerate(tabs):
        if ql in str(t.get("title", "")).lower() or ql in str(t.get("url", "")).lower():
            return i
    return None


def _build_inpage_async_fetch_js(
    resolved_url: str,
    method: str,
    headers: dict[str, str],
    body_str: str | None,
    timeout_ms: int,
) -> str:
    payload = {
        "url": resolved_url,
        "method": method.upper(),
        "headers": headers,
        "body": body_str,
        "timeoutMs": max(500, min(60000, int(timeout_ms))),
    }
    return f"""
    (async () => {{
      const cfg = {json.dumps(payload, ensure_ascii=False)};
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), cfg.timeoutMs);
      try {{
        const init = {{
          method: cfg.method,
          credentials: 'same-origin',
          headers: Object.assign({{ 'Accept': 'application/json, text/plain, */*' }}, cfg.headers || {{}}),
          signal: ctrl.signal,
        }};
        if (cfg.body !== null && cfg.method !== 'GET' && cfg.method !== 'HEAD') {{
          init.body = cfg.body;
        }}
        const resp = await fetch(cfg.url, init);
        const text = await resp.text();
        return {{
          ok: resp.ok,
          status: resp.status,
          contentType: resp.headers.get('content-type') || '',
          retryAfter: resp.headers.get('retry-after') || '',
          bodyText: text,
        }};
      }} finally {{
        clearTimeout(timer);
      }}
    }})()
    """


def _build_safari_sync_xhr_js(
    resolved_url: str,
    method: str,
    headers: dict[str, str],
    body_str: str | None,
) -> str:
    payload = {
        "url": resolved_url,
        "method": method.upper(),
        "headers": headers,
        "body": body_str,
    }
    return f"""
    (() => {{
      const cfg = {json.dumps(payload, ensure_ascii=False)};
      const xhr = new XMLHttpRequest();
      xhr.open(cfg.method, cfg.url, false);
      xhr.withCredentials = true;
      xhr.setRequestHeader('Accept', 'application/json, text/plain, */*');
      const hdrs = cfg.headers || {{}};
      for (const k of Object.keys(hdrs)) {{
        xhr.setRequestHeader(k, hdrs[k]);
      }}
      if (cfg.body !== null && cfg.method !== 'GET' && cfg.method !== 'HEAD') {{
        xhr.send(cfg.body);
      }} else {{
        xhr.send(null);
      }}
      return {{
        ok: xhr.status >= 200 && xhr.status < 300,
        status: xhr.status,
        contentType: xhr.getResponseHeader('content-type') || '',
        retryAfter: xhr.getResponseHeader('retry-after') || '',
        bodyText: xhr.responseText || '',
      }};
    }})()
    """


def _prepare_fetch_body_and_headers(action: dict[str, Any]) -> tuple[str, dict[str, str], str | None, str]:
    method = str(action.get("method", "GET")).strip().upper() or "GET"
    raw_hdrs = action.get("headers") or {}
    headers: dict[str, str] = {str(k): str(v) for k, v in raw_hdrs.items()} if isinstance(raw_hdrs, dict) else {}
    body_raw = action.get("body", action.get("json"))
    body_str: str | None = None
    if body_raw is not None and method not in ("GET", "HEAD"):
        if isinstance(body_raw, (dict, list)):
            body_str = json.dumps(body_raw, ensure_ascii=False)
            if not any(k.lower() == "content-type" for k in headers):
                headers["Content-Type"] = "application/json"
        else:
            body_str = str(body_raw)
    headers_sig = json.dumps(sorted((k.lower(), v) for k, v in headers.items()), ensure_ascii=False)
    return method, headers, body_str, headers_sig



def _is_same_cdp_endpoint_url(candidate: str, pinned_endpoint: str) -> bool:
    """判断传入的 CDP URL 是否与已固定的 CDP 端点指向同一实例（兼容尾斜杠、localhost/127.0.0.1 及 http/ws 协议映射）。"""
    c_raw = (candidate or "").strip()
    p_raw = (pinned_endpoint or "").strip()
    if not c_raw or not p_raw:
        return False
    if c_raw.rstrip("/").lower() == p_raw.rstrip("/").lower():
        return True
    if not c_raw.lower().startswith(("http://", "https://", "ws://", "wss://")) or not p_raw.lower().startswith(
        ("http://", "https://", "ws://", "wss://")
    ):
        return False
    pc = urlparse(c_raw)
    pp = urlparse(p_raw)
    loopbacks = {"localhost", "127.0.0.1", "::1"}
    hc = "127.0.0.1" if (pc.hostname or "").lower() in loopbacks else (pc.hostname or "").lower()
    hp = "127.0.0.1" if (pp.hostname or "").lower() in loopbacks else (pp.hostname or "").lower()
    if not hc or hc != hp:
        return False
    sc_tls = pc.scheme.lower() in ("https", "wss")
    sp_tls = pp.scheme.lower() in ("https", "wss")
    if sc_tls != sp_tls:
        return False
    port_c = pc.port or (443 if sc_tls else 80)
    port_p = pp.port or (443 if sp_tls else 80)
    if port_c != port_p:
        return False
    path_c = (pc.path or "").rstrip("/")
    path_p = (pp.path or "").rstrip("/")
    return (not path_c) or (not path_p) or (path_c == path_p)
