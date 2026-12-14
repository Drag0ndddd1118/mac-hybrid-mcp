"""通用多浏览器动态发现、CLI 浏览器深度协同、跨引擎网页工作流原语与多云盘挂载点解析引擎：
1. 通用多云盘挂载自动发现与跨账号寻址（`discover_all_cloud_drive_roots`, `resolve_multi_drive_path`, `is_cloud_storage_write_allowed`）：
   - 自动扫描 `~/Library/CloudStorage` 下全部活跃云盘挂载点（Google Drive、iCloud Drive、OneDrive、Dropbox、Box、Proton Drive、pCloud、MEGA、Nextcloud、Synology Drive 等，自动过滤空的带时间戳归档残影目录），并支持 `MCP_EXTRA_BROWSE_ROOTS` 自定义挂载；
   - 自动注册 `cloud`、`drive` 及按云盘/账号归一化的 `<provider>_<account>` / `drive_<account>` 别名（如 `drive_personal`、`drive_work`），支持 `<email>/...` 前缀路由与跨账号目录自动寻址；
2. 动态全浏览器发现与在线状态智能路由（`resolve_dynamic_chromium_channel_spec`, `discover_installed_chromium_browsers`, `select_smart_browser_backend`, `discover_ego_browser_cli`）：
   - 既内置主流浏览器预设，又自动扫描 `/Applications`、`~/Applications` 的 `Info.plist` / Chromium 框架及 `~/Library/Application Support/**/Local State`，零硬编码支持 Opera、Thorium、Vivaldi、Zen、Sidekick、Wavebox 或任意自定义 `.app` 路径 / Bundle ID；
   - `auto` 模式下实时感知当前运行中的浏览器进程：当桌面仅运行 CLI 协同浏览器（如 Ego Lite）而 Chromium 浏览器未启动时自动无缝路由；
3. 多 Profile 精准锁定（`list_chromium_profiles`, `match_profile_record`, `build_ego_space_bootstrap_js`）：
   - 支持在 `browser_action` / `browser_snapshot` 传入 `profile`（按 Profile ID、序号、显示名或绑定邮箱匹配，例如 `"Profile 2"` / `"Work"` / `"work@example.com"`）；
4. 跨引擎统一工作流原语：
   - 统一语义选择器（`@ref`、`ref=N`、`text=...`、`loc=role:button[name*='...']`、`loc=href:...`、`loc=css:...`、`xpath=...`、`>> nth=N`）；
   - 统一智能等待、动态 `FileChooser` 文件上传、异步下载流捕获（`download` / `download_url`）与单进程批量流水线执行。
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

_ARCHIVE_SUFFIX_RE = re.compile(r"\s+\(\d{4}-\d{2}-\d{2}[^)]*\)$")
_SAFE_SLUG_RE = re.compile(r"[^a-z0-9]+")

# 常见 Chromium 浏览器默认元数据（作为零 I/O 快路径；未在此表中的任何 Chromium 派生浏览器均由动态探测器自动识别）
CHROMIUM_CHANNEL_SPECS: dict[str, dict[str, Any]] = {
    "chrome": {
        "app_name": "Google Chrome",
        "app_bundle": "/Applications/Google Chrome.app",
        "bundle_id": "com.google.Chrome",
        "pw_channel": "chrome",
        "rel_user_data_dirs": ["Google/Chrome", "Google/Chrome Beta", "Google/Chrome Canary"],
        "proc_tokens": ("google chrome",),
    },
    "arc": {
        "app_name": "Arc",
        "app_bundle": "/Applications/Arc.app",
        "bundle_id": "company.thebrowser.Browser",
        "pw_channel": None,
        "rel_user_data_dirs": ["Arc/User Data"],
        "proc_tokens": ("/arc.app/", "arc"),
    },
    "brave": {
        "app_name": "Brave Browser",
        "app_bundle": "/Applications/Brave Browser.app",
        "bundle_id": "com.brave.Browser",
        "pw_channel": None,
        "rel_user_data_dirs": ["BraveSoftware/Brave-Browser"],
        "proc_tokens": ("brave browser",),
    },
    "msedge": {
        "app_name": "Microsoft Edge",
        "app_bundle": "/Applications/Microsoft Edge.app",
        "bundle_id": "com.microsoft.edgemac",
        "pw_channel": "msedge",
        "rel_user_data_dirs": ["Microsoft Edge"],
        "proc_tokens": ("microsoft edge",),
    },
    "vivaldi": {
        "app_name": "Vivaldi",
        "app_bundle": "/Applications/Vivaldi.app",
        "bundle_id": "com.vivaldi.Vivaldi",
        "pw_channel": None,
        "rel_user_data_dirs": ["Vivaldi"],
        "proc_tokens": ("vivaldi",),
    },
    "opera": {
        "app_name": "Opera",
        "app_bundle": "/Applications/Opera.app",
        "bundle_id": "com.operasoftware.Opera",
        "pw_channel": None,
        "rel_user_data_dirs": ["com.operasoftware.Opera", "Opera Software/Opera Stable"],
        "proc_tokens": ("opera",),
    },
    "thorium": {
        "app_name": "Thorium",
        "app_bundle": "/Applications/Thorium.app",
        "bundle_id": "org.chromium.Thorium",
        "pw_channel": None,
        "rel_user_data_dirs": ["Thorium"],
        "proc_tokens": ("thorium",),
    },
    "dia": {
        "app_name": "Dia",
        "app_bundle": "/Applications/Dia.app",
        "bundle_id": "company.thebrowser.dia",
        "pw_channel": None,
        "rel_user_data_dirs": ["Dia/User Data"],
        "proc_tokens": ("/dia.app/",),
    },
    "chromium": {
        "app_name": "Chromium",
        "app_bundle": "/Applications/Chromium.app",
        "bundle_id": "org.chromium.Chromium",
        "pw_channel": "chromium",
        "rel_user_data_dirs": ["Chromium"],
        "proc_tokens": ("chromium",),
    },
}

_BACKEND_ALIASES: dict[str, tuple[str, str]] = {
    "": ("auto", ""),
    "auto": ("auto", ""),
    "ego": ("ego", "ego"),
    "egolite": ("ego", "ego"),
    "ego-lite": ("ego", "ego"),
    "ego_lite": ("ego", "ego"),
    "ego lite": ("ego", "ego"),
    "ego-browser": ("ego", "ego"),
    "cli": ("ego", "ego"),
    "safari": ("safari", "safari"),
    "webkit": ("safari", "safari"),
    "cdp": ("cdp", ""),
    "chrome": ("cdp", "chrome"),
    "google-chrome": ("cdp", "chrome"),
    "google_chrome": ("cdp", "chrome"),
    "google chrome": ("cdp", "chrome"),
    "arc": ("cdp", "arc"),
    "brave": ("cdp", "brave"),
    "brave-browser": ("cdp", "brave"),
    "edge": ("cdp", "msedge"),
    "msedge": ("cdp", "msedge"),
    "microsoft-edge": ("cdp", "msedge"),
    "microsoft edge": ("cdp", "msedge"),
    "vivaldi": ("cdp", "vivaldi"),
    "opera": ("cdp", "opera"),
    "thorium": ("cdp", "thorium"),
    "dia": ("cdp", "dia"),
    "chromium": ("cdp", "chromium"),
}

_KNOWN_CLOUD_PROVIDER_PREFIXES: tuple[tuple[str, str], ...] = (
    ("googledrive", "drive"),
    ("onedrive", "onedrive"),
    ("dropbox", "dropbox"),
    ("box", "box"),
    ("protondrive", "proton"),
    ("pcloud", "pcloud"),
    ("mega", "mega"),
    ("nextcloud", "nextcloud"),
    ("owncloud", "owncloud"),
    ("synology", "synology"),
    ("nutstore", "nutstore"),
)

_LOCALIZED_INNER_DRIVE_DIRS: tuple[str, ...] = (
    "我的云端硬盘",
    "My Drive",
    "個人雲端硬碟",
    "マイドライブ",
    "Meine Ablage",
    "Mon Drive",
)


_DYNAMIC_CHROMIUM_DISCOVERY_CACHE: tuple[float, dict[str, list[Path]]] = (0.0, {})


def _declares_web_url_scheme(info: dict[str, Any]) -> bool:
    url_types = info.get("CFBundleURLTypes")
    if not isinstance(url_types, list):
        return False
    for entry in url_types:
        if not isinstance(entry, dict):
            continue
        schemes = entry.get("CFBundleURLSchemes")
        if isinstance(schemes, list) and any(str(s).strip().lower() in ("http", "https") for s in schemes):
            return True
    return False


def _is_chromium_app_bundle(app_path: Path) -> tuple[bool, dict[str, Any]]:
    """通过 Info.plist 的 http/https URL Scheme 与浏览器引擎 Framework 动态识别任意 Chromium 内核浏览器（自动排除 Electron / CEF 普通桌面应用）。"""
    if "/Helpers/" in str(app_path) or " Helper" in app_path.name:
        return False, {}
    plist_p = app_path / "Contents" / "Info.plist"
    if not plist_p.is_file():
        return False, {}
    try:
        with plist_p.open("rb") as fp:
            info = plistlib.load(fp)
    except Exception:
        return False, {}
    fw_dir = app_path / "Contents" / "Frameworks"
    has_browser_fw = False
    is_desktop_shell_fw = False
    if fw_dir.is_dir():
        try:
            for item in fw_dir.iterdir():
                low = item.name.lower()
                if "electron framework" in low or "chromium embedded framework" in low or "nwjs framework" in low:
                    is_desktop_shell_fw = True
                    continue
                if any(k in low for k in ("chrome framework", "chromium framework", "arccore", "brave", "vivaldi", "edge framework", "opera framework", "thorium")):
                    has_browser_fw = True
        except OSError:
            pass
    meta = {
        "bundle_id": str(info.get("CFBundleIdentifier") or "").strip(),
        "app_name": str(info.get("CFBundleDisplayName") or info.get("CFBundleName") or app_path.stem).strip(),
        "executable": str(info.get("CFBundleExecutable") or app_path.stem).strip(),
    }
    if is_desktop_shell_fw and not has_browser_fw:
        return False, meta
    handles_http = _declares_web_url_scheme(info)
    bid = meta["bundle_id"].lower()
    if has_browser_fw and (handles_http or "browser" in bid or "chromium" in bid or "chrome" in bid):
        return True, meta
    if handles_http and any(k in bid for k in ("chromium", "chrome", "browser", "brave", "vivaldi", "opera", "thorium", "sidekick", "wavebox")):
        return True, meta
    return False, meta


def discover_dynamic_chromium_user_data_dirs(home: Path | None = None) -> dict[str, list[Path]]:
    """动态扫描 ~/Library/Application Support 下所有含 Local State 的真实浏览器目录（自动过滤 CEF/Electron 普通桌面应用缓存）。"""
    now = time.monotonic()
    ts, cached = _DYNAMIC_CHROMIUM_DISCOVERY_CACHE
    if home is None and cached and (now - ts) <= 60.0:
        return cached
    h = (home or Path.home()).expanduser()
    app_sup = h / "Library" / "Application Support"
    discovered: dict[str, list[Path]] = {}
    if not app_sup.is_dir():
        return discovered

    known_rels = {rel for spec in CHROMIUM_CHANNEL_SPECS.values() for rel in spec["rel_user_data_dirs"]}
    candidates: list[Path] = []
    try:
        for d1 in app_sup.iterdir():
            if not d1.is_dir() or d1.name.startswith("."):
                continue
            candidates.append(d1)
            try:
                for d2 in d1.iterdir():
                    if d2.is_dir() and not d2.name.startswith("."):
                        candidates.append(d2)
            except OSError:
                continue
    except OSError:
        return discovered

    installed_browser_slugs: set[str] = set()
    app_dirs = [Path("/Applications"), h / "Applications"] if sys.platform == "darwin" else []
    for ad in app_dirs:
        if not ad.is_dir():
            continue
        try:
            for entry in ad.iterdir():
                if entry.suffix.lower() == ".app":
                    ok_b, info_b = _is_chromium_app_bundle(entry)
                    if ok_b:
                        for nm in (entry.stem, str(info_b.get("app_name") or "")):
                            s = re.sub(r"[^a-z0-9]+", "_", nm.lower()).strip("_")
                            if s:
                                installed_browser_slugs.add(s)
        except OSError:
            continue

    for cand in candidates:
        if not (cand / "Local State").is_file():
            continue
        rel = cand.relative_to(app_sup).as_posix()
        if rel in known_rels:
            continue
        slug = re.sub(r"[^a-z0-9]+", "_", cand.name.lower()).strip("_")
        if not slug:
            continue
        if app_dirs and slug not in installed_browser_slugs and not any(bs in slug or slug in bs for bs in installed_browser_slugs):
            try:
                ls_data = json.loads((cand / "Local State").read_text(encoding="utf-8", errors="ignore"))
                info_cache = (ls_data.get("profile") or {}).get("info_cache")
                if not isinstance(info_cache, dict) or not info_cache:
                    continue
            except Exception:
                continue
            if not any(k in cand.name.lower() for k in ("browser", "chrom", "opera", "thorium", "sidekick", "wavebox", "canary", "helium")):
                continue
        discovered.setdefault(slug, []).append(cand)

    if home is None:
        globals()["_DYNAMIC_CHROMIUM_DISCOVERY_CACHE"] = (now, discovered)
    return discovered


def resolve_dynamic_chromium_channel_spec(channel_or_app: str, home: Path | None = None) -> dict[str, Any]:
    """根据通道别名、应用名、Bundle ID 或 `.app` 绝对路径动态解析浏览器规格（优先环境变量 MCP_BROWSER_APP 与内置表，未命中时自动反射本机 `/Applications` 与 `~/Applications`）。"""
    eff_home = (home or Path.home()).expanduser()
    raw = (channel_or_app or os.environ.get("MCP_BROWSER_APP", "") or "chrome").strip()
    low = raw.lower()
    if low in CHROMIUM_CHANNEL_SPECS:
        spec = dict(CHROMIUM_CHANNEL_SPECS[low])
        if not Path(spec["app_bundle"]).is_dir():
            user_alt = eff_home / "Applications" / Path(spec["app_bundle"]).name
            if user_alt.is_dir():
                spec["app_bundle"] = str(user_alt)
        return spec

    # Direct .app path
    cand_path = Path(raw).expanduser()
    if raw.endswith(".app") and cand_path.is_dir():
        _, meta = _is_chromium_app_bundle(cand_path)
        stem_slug = _SAFE_SLUG_RE.sub("_", cand_path.stem.lower()).strip("_") or "custom"
        dyn_udirs = discover_dynamic_chromium_user_data_dirs(home=eff_home).get(stem_slug, [])
        app_sup = eff_home / "Library" / "Application Support"
        rels = [str(p.relative_to(app_sup)) for p in dyn_udirs if app_sup in p.parents] or [cand_path.stem]
        return {
            "app_name": meta.get("app_name") or cand_path.stem,
            "app_bundle": str(cand_path),
            "bundle_id": meta.get("bundle_id") or "",
            "pw_channel": None,
            "rel_user_data_dirs": rels,
            "proc_tokens": (cand_path.stem.lower(),),
        }

    # Scan /Applications and ~/Applications by stem or CFBundleIdentifier
    for app_dir in (Path("/Applications"), eff_home / "Applications"):
        if not app_dir.is_dir():
            continue
        try:
            for entry in app_dir.iterdir():
                if entry.suffix.lower() != ".app":
                    continue
                is_chr, meta = _is_chromium_app_bundle(entry)
                if not is_chr:
                    continue
                if low in (
                    entry.stem.lower(),
                    str(meta.get("app_name") or "").lower(),
                    str(meta.get("bundle_id") or "").lower(),
                    _SAFE_SLUG_RE.sub("", entry.stem.lower()),
                ):
                    stem_slug = _SAFE_SLUG_RE.sub("_", entry.stem.lower()).strip("_")
                    dyn_udirs = discover_dynamic_chromium_user_data_dirs(home=eff_home).get(stem_slug, [])
                    app_sup = eff_home / "Library" / "Application Support"
                    rels = [str(p.relative_to(app_sup)) for p in dyn_udirs if app_sup in p.parents] or [entry.stem, f"{entry.stem}/User Data"]
                    return {
                        "app_name": meta.get("app_name") or entry.stem,
                        "app_bundle": str(entry),
                        "bundle_id": meta.get("bundle_id") or "",
                        "pw_channel": None,
                        "rel_user_data_dirs": rels,
                        "proc_tokens": (entry.stem.lower(),),
                    }
        except OSError:
            continue

    return dict(CHROMIUM_CHANNEL_SPECS["chrome"])


def discover_installed_macos_browsers(home: Path | None = None) -> list[str]:
    """动态枚举当前本机已安装或可用的全部浏览器后端标识（不局限于静态列表）。"""
    eff_home = (home or Path.home()).expanduser()
    found: list[str] = []
    if discover_ego_browser_cli(home=eff_home):
        found.append("ego")
    for ch_key, spec in CHROMIUM_CHANNEL_SPECS.items():
        user_alt = eff_home / "Applications" / Path(spec["app_bundle"]).name
        if Path(spec["app_bundle"]).is_dir() or user_alt.is_dir():
            found.append(ch_key)
    for app_dir in (Path("/Applications"), eff_home / "Applications"):
        if not app_dir.is_dir():
            continue
        try:
            for entry in sorted(app_dir.iterdir(), key=lambda x: x.name.lower()):
                if entry.suffix.lower() != ".app":
                    continue
                if entry.stem.lower() in ("ego lite", "safari"):
                    continue
                is_chr, _ = _is_chromium_app_bundle(entry)
                if is_chr:
                    slug = _SAFE_SLUG_RE.sub("_", entry.stem.lower()).strip("_")
                    if slug and slug not in found and not any(Path(s["app_bundle"]).name.lower() == entry.name.lower() for s in CHROMIUM_CHANNEL_SPECS.values()):
                        found.append(slug)
        except OSError:
            continue
    if sys.platform == "darwin" or Path("/Applications/Safari.app").is_dir() or Path("/System/Cryptexes/App/System/Applications/Safari.app").is_dir():
        if "safari" not in found:
            found.append("safari")
    return found or ["chrome", "safari"]


def parse_extra_browse_roots(raw_spec: str) -> dict[str, Path]:
    """解析环境变量自定义沙盒目录映射（支持 `alias=/path,alias2=/path2` 或 `alias:/path` 格式）。"""
    out: dict[str, Path] = {}
    for item in (raw_spec or "").split(","):
        part = item.strip()
        if not part:
            continue
        sep = "=" if "=" in part else (":" if ":" in part else "")
        if not sep:
            continue
        alias, p_str = part.split(sep, 1)
        clean_alias = _SAFE_SLUG_RE.sub("_", alias.strip().lower()).strip("_")
        if clean_alias and p_str.strip():
            out[clean_alias] = Path(p_str.strip()).expanduser().resolve()
    return out


def discover_all_cloud_drive_roots(home: Path | None = None) -> tuple[Path | None, dict[str, Path]]:
    """通用扫描 `~/Library/CloudStorage` 下所有 macOS FileProvider 云盘挂载点与 iCloud Drive，返回 `(primary_drive, extra_roots_map)`。
    零硬编码支持任意云存储服务商（`<Provider>-<Account>` 或 `<Provider>`），自动剥离空的时间戳归档残影目录。"""
    eff_home = (home or Path.home()).expanduser().resolve()
    cloud_storage = eff_home / "Library" / "CloudStorage"
    extra: dict[str, Path] = {}
    primary_drive: Path | None = None

    if cloud_storage.is_dir():
        extra["cloud"] = cloud_storage
        try:
            all_dirs = [e for e in sorted(cloud_storage.iterdir(), key=lambda x: x.name.lower()) if e.is_dir() and not e.name.startswith(".")]
        except OSError:
            all_dirs = []

        non_archived_names = {e.name for e in all_dirs if not _ARCHIVE_SUFFIX_RE.search(e.name)}
        ordered_dirs = [e for e in all_dirs if not _ARCHIVE_SUFFIX_RE.search(e.name)] + [
            e for e in all_dirs if _ARCHIVE_SUFFIX_RE.search(e.name)
        ]

        for entry in ordered_dirs:
            base_name = _ARCHIVE_SUFFIX_RE.sub("", entry.name)
            is_archived = base_name != entry.name
            if is_archived and base_name in non_archived_names:
                continue

            resolved_sub: Path = entry
            for sub_name in _LOCALIZED_INNER_DRIVE_DIRS:
                cand_sub = entry / sub_name
                if cand_sub.is_dir():
                    resolved_sub = cand_sub
                    break

            if is_archived:
                try:
                    real_children = [c for c in resolved_sub.iterdir() if c.name != ".DS_Store"]
                    if not real_children:
                        continue
                except OSError:
                    continue

            if "-" in base_name:
                prov_raw, acct_raw = base_name.split("-", 1)
            else:
                prov_raw, acct_raw = base_name, ""

            prov_low = _SAFE_SLUG_RE.sub("", prov_raw.lower())
            prov_prefix = next((alias_p for token_p, alias_p in _KNOWN_CLOUD_PROVIDER_PREFIXES if prov_low.startswith(token_p)), _SAFE_SLUG_RE.sub("_", prov_raw.lower()).strip("_") or "cloud")

            if acct_raw.strip():
                local_part = acct_raw.strip().split("@", 1)[0]
                acct_slug = _SAFE_SLUG_RE.sub("_", local_part.lower()).strip("_") or "account"
                alias = f"{prov_prefix}_{acct_slug}"
                if alias in extra and extra[alias] != resolved_sub:
                    full_slug = _SAFE_SLUG_RE.sub("_", acct_raw.lower()).strip("_")
                    alias = f"{prov_prefix}_{full_slug}"
                extra[alias] = resolved_sub
                if prov_prefix != "drive":
                    extra.setdefault(prov_prefix, resolved_sub)
            else:
                extra.setdefault(prov_prefix, resolved_sub)

            if primary_drive is None:
                primary_drive = resolved_sub

    icloud = eff_home / "Library" / "Mobile Documents" / "com~apple~CloudDocs"
    if icloud.is_dir():
        extra["icloud"] = icloud
        if primary_drive is None:
            primary_drive = icloud

    if primary_drive is not None:
        extra["drive"] = primary_drive
    return primary_drive, extra


def list_mounted_drive_accounts(roots_map: dict[str, Path]) -> dict[str, str]:
    """列出当前已挂载的全部云盘别名及物理路径（供目录浏览展示与多账号诊断）。"""
    std_local = {"workspace", "desktop", "downloads", "documents", "movies", "music", "pictures"}
    return {k: str(v) for k, v in sorted(roots_map.items()) if k not in std_local}


def resolve_multi_drive_path(
    root: str,
    rel_path: str,
    roots_map: dict[str, Path],
    *,
    for_write: bool = False,
) -> tuple[str, Path, str]:
    """智能解析多账号云盘路径，返回 `(effective_root_key, effective_root_dir, effective_rel_path)`。
    - 支持直接传 `root='drive_<account>'` / `'cloud'` / `'drive:<account>'` / `'<account>@example.com'`；
    - 当 `root='drive'` 时，支持 `rel_path='<account>@example.com/<project>/...'` 前缀路由，
      以及当默认云盘不存在目标路径而另一已挂载云盘账号存在该路径（或顶层工程目录）时自动跨账号寻址。"""
    raw_root = (root or "workspace").strip()
    clean_rel = (rel_path or "").strip().lstrip("/")

    if ":" in raw_root and not raw_root.startswith(("/", "~")):
        r_head, acct_hint = raw_root.split(":", 1)
        r_head_low = r_head.strip().lower()
        slug = _SAFE_SLUG_RE.sub("_", acct_hint.strip().split("@", 1)[0].lower()).strip("_")
        for cand_prefix in (r_head_low, "drive"):
            if f"{cand_prefix}_{slug}" in roots_map:
                raw_root = f"{cand_prefix}_{slug}"
                break
        else:
            raw_root = r_head_low if r_head_low in roots_map else "drive"
            clean_rel = f"{acct_hint.strip()}/{clean_rel}".rstrip("/")
    elif "@" in raw_root and raw_root not in roots_map:
        slug = _SAFE_SLUG_RE.sub("_", raw_root.split("@", 1)[0].lower()).strip("_")
        matched_k = next((k for k in sorted(roots_map) if k.endswith(f"_{slug}")), "")
        if matched_k:
            raw_root = matched_k

    if raw_root not in roots_map:
        raise ValueError(f"root 必须是 {list(roots_map.keys())} 之一")

    base_dir = roots_map[raw_root]
    if raw_root != "drive" or not clean_rel:
        return raw_root, base_dir, clean_rel

    std_local = {"workspace", "desktop", "downloads", "documents", "movies", "music", "pictures", "cloud"}
    drive_candidates: list[tuple[str, Path]] = [("drive", base_dir)]
    for k, v in sorted(roots_map.items()):
        if k not in std_local and k != "drive" and v != base_dir:
            drive_candidates.append((k, v))

    if len(drive_candidates) <= 1 and "cloud" not in roots_map:
        return raw_root, base_dir, clean_rel

    parts = [p for p in Path(clean_rel).parts if p not in ("", ".")]
    if parts:
        first_seg = parts[0]
        first_low = first_seg.lower()
        first_slug = _SAFE_SLUG_RE.sub("_", first_low.split("-", 1)[-1].split("@", 1)[0]).strip("_")
        for cand_key, cand_dir in [("drive", base_dir), *[(k, v) for k, v in roots_map.items() if k not in std_local and k != "drive"]]:
            parent_low = cand_dir.parent.name.lower()
            dir_low = cand_dir.name.lower()
            cand_slug = cand_key.split("_", 1)[1] if "_" in cand_key else ""
            matched_acct = (
                first_low == cand_key.lower()
                or (cand_slug and first_low == cand_slug)
                or ("@" in first_low and (first_low in parent_low or first_low in dir_low))
                or ("-" in first_low and first_low in (parent_low, dir_low))
                or (cand_slug and first_slug == cand_slug and not (base_dir / first_seg).exists())
            )
            if matched_acct:
                rem_parts = parts[1:]
                if rem_parts and rem_parts[0] in _LOCALIZED_INNER_DRIVE_DIRS:
                    rem_parts = rem_parts[1:]
                return cand_key, cand_dir, "/".join(rem_parts)

    try:
        if (base_dir / clean_rel).exists():
            return raw_root, base_dir, clean_rel
    except OSError:
        pass

    if not for_write:
        for alt_key, alt_dir in drive_candidates[1:]:
            try:
                if (alt_dir / clean_rel).exists():
                    return alt_key, alt_dir, clean_rel
            except OSError:
                continue
    else:
        if parts:
            top_seg = parts[0]
            try:
                primary_has_top = (base_dir / top_seg).exists()
            except OSError:
                primary_has_top = False
            if not primary_has_top:
                for alt_key, alt_dir in drive_candidates[1:]:
                    try:
                        if (alt_dir / clean_rel).exists() or (alt_dir / top_seg).exists():
                            return alt_key, alt_dir, clean_rel
                    except OSError:
                        continue

    return raw_root, base_dir, clean_rel


def is_cloud_storage_write_allowed(root: str, resolved_path: Path, home: Path | None = None) -> bool:
    """允许向已挂载的云盘根目录（`~/Library/CloudStorage` 与 iCloud Drive）或自定义非系统沙盒根目录安全写入，同时严密保护 `~/Library` 其余系统目录。"""
    std_local = {"workspace", "desktop", "downloads", "documents", "movies", "music", "pictures"}
    r_key = (root or "").strip().lower()
    if r_key and r_key not in std_local:
        eff_home = (home or Path.home()).expanduser().resolve()
        rp = resolved_path.resolve()
        for safe_lib_sub in (
            eff_home / "Library" / "CloudStorage",
            eff_home / "Library" / "Mobile Documents",
        ):
            try:
                sr = safe_lib_sub.resolve()
                if rp == sr or sr in rp.parents:
                    return True
            except OSError:
                continue
        lib_dir = (eff_home / "Library").resolve()
        if rp != lib_dir and lib_dir not in rp.parents:
            return True
    return False


def discover_ego_browser_cli(home: Path | None = None) -> str:
    """支持通过 `MCP_CLI_BROWSER_BIN` 自定义任意 CLI 协同浏览器二进制，或在标准 PATH / 应用包内自动探测 `ego-browser`。"""
    env_bin = os.environ.get("MCP_CLI_BROWSER_BIN", "").strip()
    if env_bin:
        ep = Path(env_bin).expanduser()
        if ep.is_file():
            return str(ep)
        w_env = shutil.which(env_bin)
        if w_env:
            return w_env

    found = shutil.which("ego-browser")
    if found and Path(found).is_file():
        return found
    eff_home = (home or Path.home()).expanduser()
    candidates = [
        eff_home / ".local" / "bin" / "ego-browser",
        Path("/opt/homebrew/bin/ego-browser"),
        Path("/usr/local/bin/ego-browser"),
        eff_home / ".ego" / "bin" / "ego-browser",
        Path("/Applications/ego lite.app/Contents/Resources/bin/ego-browser"),
        Path("/Applications/ego lite.app/Contents/MacOS/ego-browser"),
        eff_home / "Applications" / "ego lite.app" / "Contents" / "Resources" / "bin" / "ego-browser",
    ]
    for c in candidates:
        try:
            if c.is_file():
                return str(c)
        except OSError:
            continue
    return ""


def build_ego_subprocess_env() -> dict[str, str]:
    """为 CLI 浏览器子进程补齐标准 PATH 与 HOME，兼容 LaunchAgent 极简环境。"""
    env = dict(os.environ)
    home_s = str(Path.home())
    env.setdefault("HOME", home_s)
    extra_bins = [
        f"{home_s}/.local/bin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ]
    cur_path = env.get("PATH", "")
    merged = list(dict.fromkeys([*extra_bins, *[p for p in cur_path.split(":") if p]]))
    env["PATH"] = ":".join(merged)
    return env


def normalize_browser_backend_and_channel(raw_backend: str = "", default_channel: str = "chrome") -> tuple[str, str]:
    """将用户传入的 `backend`（预设名、已安装的任意 Chromium `.app` 名称、Bundle ID、`.app` 路径或 CDP URL）
    归一化为 `(engine_kind, channel_hint)`，其中 `engine_kind ∈ {'auto', 'ego', 'safari', 'cdp'}`。"""
    clean = (raw_backend or "").strip()
    low = clean.lower()
    if low in _BACKEND_ALIASES:
        kind, chan = _BACKEND_ALIASES[low]
        return kind, (chan or default_channel or "chrome")
    if low.startswith(("ws://", "wss://", "http://", "https://")):
        return "cdp", clean
    if low.endswith(".app") or "." in low:
        return "cdp", clean
    # Dynamic check for any installed Chromium-based browser name (e.g. "zen", "wavebox", "sidekick", "comet")
    dyn_spec = resolve_dynamic_chromium_channel_spec(clean)
    if dyn_spec and dyn_spec.get("app_name", "").lower() != "google chrome":
        return "cdp", clean
    return "auto", (default_channel or "chrome")


def detect_running_macos_browsers() -> dict[str, Any]:
    """零阻塞探测当前 macOS 上正在运行的浏览器进程（不唤醒已关闭的应用，支持动态识别任意 Chromium 浏览器）。"""
    running_chromium: list[str] = []
    ego_running = False
    safari_running = False

    if sys.platform == "darwin":
        try:
            import AppKit

            ws = AppKit.NSWorkspace.sharedWorkspace()
            for app in ws.runningApplications() or []:
                if app.isTerminated():
                    continue
                bid = str(app.bundleIdentifier() or "").strip()
                loc_name = str(app.localizedName() or "").strip()
                loc_low = loc_name.lower()
                if " helper" in loc_low or ".helper" in bid.lower():
                    continue
                if "ego" in bid.lower() or loc_low in ("ego lite", "egolite", "ego"):
                    ego_running = True
                elif bid == "com.apple.Safari" or loc_low == "safari":
                    safari_running = True
                else:
                    matched_known = False
                    for ch_key, spec in CHROMIUM_CHANNEL_SPECS.items():
                        if bid == spec["bundle_id"] or loc_low == spec["app_name"].lower():
                            matched_known = True
                            if ch_key not in running_chromium:
                                running_chromium.append(ch_key)
                    if not matched_known:
                        b_url = app.bundleURL()
                        b_path = Path(str(b_url.path() or "")) if b_url is not None else None
                        if b_path and b_path.suffix.lower() == ".app":
                            is_chr, _ = _is_chromium_app_bundle(b_path)
                            if is_chr and b_path.stem not in running_chromium:
                                running_chromium.append(b_path.stem)
            return {
                "chromium_channels": running_chromium,
                "ego_running": ego_running,
                "safari_running": safari_running,
            }
        except Exception:
            pass

        try:
            r = subprocess.run(["/bin/ps", "-ax", "-o", "comm="], capture_output=True, text=True, timeout=1.5, check=False)
            lines_low = [ln.strip().lower() for ln in (r.stdout or "").splitlines() if ln.strip()]
            for ln in lines_low:
                if "ego lite.app/contents/macos/" in ln or ln.endswith("/ego lite"):
                    ego_running = True
                elif "safari.app/contents/macos/safari" in ln:
                    safari_running = True
                for ch_key, spec in CHROMIUM_CHANNEL_SPECS.items():
                    app_b_low = spec["app_bundle"].lower() + "/contents/macos/"
                    if app_b_low in ln and ch_key not in running_chromium:
                        running_chromium.append(ch_key)
        except Exception:
            pass

    return {
        "chromium_channels": running_chromium,
        "ego_running": ego_running,
        "safari_running": safari_running,
    }


def select_smart_browser_backend(
    override: str = "",
    preferred: str = "auto",
    default_channel: str = "chrome",
    *,
    has_playwright: bool = True,
    has_ego: bool = False,
    running_probe_fn: Callable[[], dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """智能选择最优浏览器后端 `(backend_kind, channel_hint)`：
    1. 显式指定 `backend`（任意浏览器名、Bundle ID、`.app` 路径、`ego`、`safari`）时严格尊重；
    2. `auto` 模式下，若本机当前仅开启了 CLI 协同浏览器而 Chromium 浏览器均处于关闭状态，自动路由至 `ego`；
    3. 若有正在运行的任意 Chromium 浏览器（Chrome / Arc / Brave / Edge / Opera / 自定义浏览器），自动附着至该运行中通道。"""
    raw_choice = (override or "").strip()
    if raw_choice:
        kind, chan = normalize_browser_backend_and_channel(raw_choice, default_channel=default_channel)
        if kind == "ego":
            if has_ego:
                return "ego", "ego"
            raise RuntimeError("未检测到 CLI 协同浏览器二进制（ego-browser 或 MCP_CLI_BROWSER_BIN），请安装 CLI 或改用其他浏览器后端")
        if kind != "auto":
            return kind, chan

    pref_kind, pref_chan = normalize_browser_backend_and_channel(preferred or "auto", default_channel=default_channel)
    if pref_kind == "ego" and has_ego:
        return "ego", "ego"
    if pref_kind in ("cdp", "safari"):
        return pref_kind, pref_chan

    probe = (running_probe_fn or detect_running_macos_browsers)()
    running_chans = list(probe.get("chromium_channels") or [])
    ego_running = bool(probe.get("ego_running"))
    safari_running = bool(probe.get("safari_running"))

    norm_def = normalize_browser_backend_and_channel(default_channel, default_channel="chrome")[1]
    if has_playwright and running_chans:
        chosen_ch = norm_def if norm_def in running_chans else running_chans[0]
        return "cdp", chosen_ch
    if ego_running and has_ego:
        return "ego", "ego"
    if has_playwright:
        return "cdp", norm_def
    if has_ego:
        return "ego", "ego"
    if safari_running or sys.platform == "darwin":
        return "safari", "safari"
    return "cdp", norm_def


def list_chromium_profiles(
    channel_hint: str = "chrome",
    home: Path | None = None,
    user_data_dirs: list[Path] | None = None,
) -> list[dict[str, Any]]:
    """枚举指定 Chromium 浏览器的全部本地 Profile 列表（动态支持内置与任意第三方 Chromium 派生浏览器）。"""
    eff_home = (home or Path.home()).expanduser()
    app_sup = eff_home / "Library" / "Application Support"
    if user_data_dirs is not None:
        cands = [Path(p) for p in user_data_dirs]
    else:
        _, ch = normalize_browser_backend_and_channel(channel_hint, default_channel="chrome")
        spec = resolve_dynamic_chromium_channel_spec(ch, home=eff_home)
        cands = [app_sup / rel for rel in spec.get("rel_user_data_dirs", [])]

    profiles_out: list[dict[str, Any]] = []
    for udir in cands:
        ls_path = udir / "Local State"
        if not ls_path.is_file():
            continue
        try:
            data = json.loads(ls_path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            continue
        prof_sec = data.get("profile") if isinstance(data, dict) else None
        if not isinstance(prof_sec, dict):
            continue
        last_used = str(prof_sec.get("last_used") or "").strip()
        info_cache = prof_sec.get("info_cache") if isinstance(prof_sec.get("info_cache"), dict) else {}
        for p_id, meta in sorted(info_cache.items(), key=lambda kv: str(kv[0])):
            if not isinstance(meta, dict) or not (udir / str(p_id)).is_dir():
                continue
            profiles_out.append(
                {
                    "id": str(p_id),
                    "name": str(meta.get("name") or p_id),
                    "user_name": str(meta.get("user_name") or ""),
                    "gaia_name": str(meta.get("gaia_name") or ""),
                    "isDefault": str(p_id) == (last_used or "Default"),
                    "active_time": float(meta.get("active_time", 0.0) or 0.0),
                    "user_data_dir": str(udir),
                }
            )
        if profiles_out:
            break
    return profiles_out


def match_profile_record(profiles: list[dict[str, Any]], query: str) -> dict[str, Any] | None:
    """在浏览器 Profile 列表中按 ID（如 `'Profile 2'`）、序号（`'2'`）、显示名（如 `'Work'`）或登录邮箱精准匹配。"""
    q = str(query or "").strip()
    if not q or not profiles:
        return None
    q_low = q.lower()
    q_num_id = f"profile {q_low}" if q_low.isdigit() else ""

    for p in profiles:
        pid_low = str(p.get("id") or "").strip().lower()
        if pid_low == q_low or (q_num_id and pid_low == q_num_id):
            return p

    for p in profiles:
        name_low = str(p.get("name") or "").strip().lower()
        uname_low = str(p.get("user_name") or "").strip().lower()
        gaia_low = str(p.get("gaia_name") or "").strip().lower()
        if q_low in (name_low, uname_low, gaia_low):
            return p

    sub_hits = []
    for p in profiles:
        hay = " ".join(str(p.get(k) or "") for k in ("id", "name", "user_name", "gaia_name")).lower()
        if q_low in hay:
            sub_hits.append(p)
    if sub_hits:
        sub_hits.sort(key=lambda item: (not bool(item.get("isDefault")), len(str(item.get("name") or ""))))
        return sub_hits[0]
    return None


_NTH_SUFFIX_RE = re.compile(r"^(.*?)\s*>>\s*nth=(-?\d+)\s*$", re.DOTALL)
_LOC_ROLE_RE = re.compile(
    r"^([a-zA-Z0-9_-]+)(?:\[\s*name\s*(\*=|=)\s*(?:'([^']*)'|\"([^\"]*)\"|([^\]]+))\s*\])?$"
)


def parse_universal_selector(raw_selector: str, ref_num: str = "", ref_attr: str = "data-mcp-ref") -> dict[str, Any]:
    """统一解析跨浏览器引擎通用的语义选择器：
    支持 `@12`、`ref=12`、`text=...`、`loc=role:button[name*='...']`、`loc=href:...`、`loc=css:...`、`css=...`、`xpath=...` 及末尾 `>> nth=N`。"""
    s = str(raw_selector or "").strip()
    nth: int | None = None
    m_nth = _NTH_SUFFIX_RE.match(s)
    if m_nth:
        s = m_nth.group(1).strip()
        nth = int(m_nth.group(2))

    clean_ref = str(ref_num or "").strip().lstrip("@")
    if not s and clean_ref:
        return {"kind": "ref", "ref": clean_ref, "css": f'[{ref_attr}="{clean_ref}"]', "nth": nth}

    if re.fullmatch(r"@\d+", s):
        r_id = s[1:]
        return {"kind": "ref", "ref": r_id, "css": f'[{ref_attr}="{r_id}"]', "nth": nth}
    if s.lower().startswith("ref=") and s[4:].strip().lstrip("@").isdigit():
        r_id = s[4:].strip().lstrip("@")
        return {"kind": "ref", "ref": r_id, "css": f'[{ref_attr}="{r_id}"]', "nth": nth}

    if s.startswith("text="):
        body = s[5:].strip()
        if len(body) >= 2 and ((body[0] == '"' and body[-1] == '"') or (body[0] == "'" and body[-1] == "'")):
            return {"kind": "text", "text": body[1:-1], "exact": True, "nth": nth, "ego": s}
        return {"kind": "text", "text": body, "exact": False, "nth": nth, "ego": s}

    if s.startswith("loc=role:"):
        role_expr = s[len("loc=role:") :].strip()
        m_role = _LOC_ROLE_RE.match(role_expr)
        if m_role:
            role_name = m_role.group(1)
            op = m_role.group(2) or ""
            val = next((g for g in m_role.groups()[2:] if g is not None), "")
            return {
                "kind": "role",
                "role": role_name,
                "name": val if op else None,
                "exact": (op == "="),
                "nth": nth,
                "ego": s,
            }

    if s.startswith("loc=href:"):
        href_sub = s[len("loc=href:") :].strip().strip("'\"")
        escaped = href_sub.replace('"', '\\"')
        return {"kind": "href", "href": href_sub, "css": f'a[href*="{escaped}"]', "nth": nth, "ego": s}

    if s.startswith("loc=css:"):
        return {"kind": "css", "css": s[len("loc=css:") :].strip(), "nth": nth}
    if s.startswith("css="):
        return {"kind": "css", "css": s[4:].strip(), "nth": nth}
    if s.startswith("xpath="):
        return {"kind": "xpath", "xpath": s[6:].strip(), "nth": nth}

    return {"kind": "css", "css": s, "nth": nth}


def to_ego_selector_string(parsed: dict[str, Any]) -> str:
    """将统一解析后的选择器转为 CLI 浏览器 Page API 原生定位表达式。"""
    nth = parsed.get("nth")
    nth_suffix = f" >> nth={nth}" if nth is not None else ""
    kind = parsed.get("kind")
    if kind == "ref":
        return f'loc=css:{parsed["css"]}{nth_suffix}'
    if kind in ("text", "role", "href") and parsed.get("ego"):
        return f'{parsed["ego"]}{nth_suffix}'
    if kind == "xpath":
        return f'xpath={parsed["xpath"]}'
    css = str(parsed.get("css") or "").strip()
    if not css:
        return ""
    if ":has-text(" in css or ":text-is(" in css:
        return f"css={css}{nth_suffix}"
    return f"loc=css:{css}{nth_suffix}"


def build_playwright_locator_on_root(root_or_frame: Any, parsed: dict[str, Any]) -> Any:
    """在 Playwright Page 或 Frame 上构建语义对齐的 Locator（支持 role、text、href、xpath、:has-text 与 nth=-1）。"""
    kind = parsed.get("kind")
    if kind == "text":
        loc = root_or_frame.get_by_text(str(parsed.get("text") or ""), exact=bool(parsed.get("exact", False)))
    elif kind == "role":
        role_n = str(parsed.get("role") or "button")
        name_v = parsed.get("name")
        if name_v is not None and str(name_v) != "":
            loc = root_or_frame.get_by_role(role_n, name=str(name_v), exact=bool(parsed.get("exact", False)))
        else:
            loc = root_or_frame.get_by_role(role_n)
    elif kind == "xpath":
        loc = root_or_frame.locator(f'xpath={parsed["xpath"]}')
    else:
        loc = root_or_frame.locator(str(parsed.get("css") or "*"))

    nth = parsed.get("nth")
    if nth is None:
        return loc.first
    if int(nth) == -1:
        return loc.last
    return loc.nth(int(nth))


async def resolve_playwright_universal_locator(
    page: Any,
    raw_selector: str,
    ref_num: str = "",
    ref_attr: str = "data-mcp-ref",
) -> tuple[Any, bool, dict[str, Any]]:
    """跨主文档与全部可见子 iframe 解析统一语义选择器。"""
    parsed = parse_universal_selector(raw_selector, ref_num=ref_num, ref_attr=ref_attr)
    primary = build_playwright_locator_on_root(page, parsed)
    try:
        if await primary.count() > 0:
            return primary, True, parsed
    except Exception:
        pass
    for frame in getattr(page, "frames", []) or []:
        if frame == page.main_frame:
            continue
        try:
            floc = build_playwright_locator_on_root(frame, parsed)
            if await floc.count() > 0:
                return floc, True, parsed
        except Exception:
            continue
    return primary, False, parsed


def build_ego_space_bootstrap_js(
    space_expr: str,
    profile_query: str = "",
    fallback_space_name: str = "mcp-default",
) -> str:
    """生成 CLI 协同浏览器 ESM 空间恢复与多 Profile 精准绑定引导代码：
    - 若传入 `profile_query`（如 `'Work'` / `'Profile 2'` / `'2'`），自动查询 `await profiles()` 匹配目标 `profileId`，
      并校验已有空间是否归属该 Profile（若旧空间归属其他 Profile，则自动在目标 Profile 下建立独立空间）；
    - 自动兼容 `ownership === 'user'` (`claimTaskSpace`) 与 `ownership === 'agentDelegatedToUser'` (`takeOverTaskSpace`)。"""
    return f"""
    const __WANT_PROFILE__ = {json.dumps(str(profile_query or "").strip(), ensure_ascii=False)};
    const __INIT_SPACE__ = {space_expr};
    const __FALLBACK_NAME__ = {json.dumps(str(fallback_space_name), ensure_ascii=False)};

    async function __resolveEgoProfileId(qRaw) {{
      const q = String(qRaw || '').trim();
      if (!q) return null;
      const allProfs = await profiles();
      const qLow = q.toLowerCase();
      const qNum = /^\\d+$/.test(qLow) ? ('profile ' + qLow) : '';
      let hit = allProfs.find(p => String(p.id || '').toLowerCase() === qLow || (qNum && String(p.id || '').toLowerCase() === qNum));
      if (!hit) hit = allProfs.find(p => String(p.name || '').trim().toLowerCase() === qLow);
      if (!hit) {{
        const subs = allProfs.filter(p => (String(p.id || '') + ' ' + String(p.name || '')).toLowerCase().includes(qLow));
        if (subs.length > 0) {{
          subs.sort((a, b) => (Number(Boolean(b.isDefault)) - Number(Boolean(a.isDefault))) || (String(a.name || '').length - String(b.name || '').length));
          hit = subs[0];
        }}
      }}
      if (!hit) {{
        const avail = allProfs.map(p => `${{p.name}} (${{p.id}})`).join(', ');
        throw new Error(`未找到匹配的浏览器 Profile "${{q}}"（可用 Profile: ${{avail}}）`);
      }}
      return hit;
    }}

    async function __openManagedTaskSpace() {{
      const matchedProf = await __resolveEgoProfileId(__WANT_PROFILE__);
      const targetProfId = matchedProf ? matchedProf.id : '';
      const spacesNow = await listTaskSpaces();
      let entry = undefined;
      if (typeof __INIT_SPACE__ === 'number') {{
        entry = spacesNow.find(s => s.id === __INIT_SPACE__);
      }} else if (typeof __INIT_SPACE__ === 'string' && __INIT_SPACE__) {{
        entry = spacesNow.find(s => s.name === __INIT_SPACE__);
      }}
      if (entry && targetProfId && entry.profileId && entry.profileId !== targetProfId) {{
        entry = undefined;
      }}
      let tObj = null;
      if (entry) {{
        if (entry.ownership === 'user') tObj = await claimTaskSpace(entry.id);
        else if (entry.ownership === 'agentDelegatedToUser') tObj = await takeOverTaskSpace(entry.id);
        else tObj = await taskSpace(entry.id);
      }} else {{
        const createOpts = targetProfId ? {{ profileId: targetProfId }} : undefined;
        const desiredName = (typeof __INIT_SPACE__ === 'string' && __INIT_SPACE__ && (!targetProfId || __INIT_SPACE__.includes(targetProfId.replace(/\\s+/g, '_').toLowerCase())))
          ? __INIT_SPACE__
          : __FALLBACK_NAME__;
        try {{
          tObj = createOpts ? await taskSpace(desiredName, createOpts) : await taskSpace(desiredName);
        }} catch (err) {{
          const msg = String(err && err.message ? err.message : err);
          if (msg.includes('EGO_TASK_SPACE_NAME_IN_USE')) {{
            const conflict = (await listTaskSpaces()).find(s => s.name === desiredName && (!targetProfId || s.profileId === targetProfId));
            if (conflict) {{
              tObj = conflict.ownership === 'user' ? await claimTaskSpace(conflict.id) : await takeOverTaskSpace(conflict.id);
            }} else {{
              const freshName = desiredName + '-' + Date.now().toString(36).slice(-4);
              tObj = createOpts ? await taskSpace(freshName, createOpts) : await taskSpace(freshName);
            }}
          }} else {{
            throw err;
          }}
        }}
      }}
      return {{ task: tObj, matchedProfile: matchedProf }};
    }}
    """
