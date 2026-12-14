from __future__ import annotations

import os
import plistlib
import re
import sys
import time
from pathlib import Path
from typing import Any

_MNEMONIC_SUFFIX_RE = re.compile(r"\s*\(&?[A-Za-z]\)\s*$")
_AX_ERROR_NOISE_RE = re.compile(r"(AXValueIllegal|kAXError|<AXError|-252\d{2}|NoValue)", re.IGNORECASE)

# 常见中英文应用名、进程名与 Bundle ID 双向等价组（解决中文系统下英文名/进程名漏配或误绑 Helper 渲染子进程）
APP_ALIAS_GROUPS: tuple[tuple[str, ...], ...] = (
    ("wechat", "微信", "xinwechat", "com.tencent.xinwechat"),
    ("wecom", "wxwork", "enterprise wechat", "企业微信", "com.tencent.weworkmac"),
    ("wps", "wpsoffice", "wps office", "kingsoft wps", "com.kingsoft.wpsoffice.mac"),
    ("feishu", "lark", "飞书", "com.electron.lark"),
    ("dingtalk", "钉钉", "com.alibaba.dingtalkmac"),
    ("qq", "腾讯qq", "com.tencent.qq"),
    ("chrome", "google chrome", "com.google.chrome"),
    ("safari", "com.apple.safari"),
    ("arc", "company.thebrowser.browser"),
    ("edge", "microsoft edge", "com.microsoft.edgemac"),
    ("finder", "访达", "com.apple.finder"),
    ("preview", "预览", "com.apple.preview"),
    ("notes", "备忘录", "com.apple.notes"),
    ("textedit", "文本编辑", "com.apple.textedit"),
    ("pages", "com.apple.iwork.pages"),
    ("numbers", "com.apple.iwork.numbers"),
    ("keynote", "com.apple.iwork.keynote"),
    ("word", "microsoft word", "com.microsoft.word"),
    ("excel", "microsoft excel", "com.microsoft.excel"),
    ("powerpoint", "microsoft powerpoint", "com.microsoft.powerpoint"),
    ("egolite", "ego lite", "com.citrolabs.ego.lite"),
    ("jianying", "jianyingpro", "剪映", "剪映专业版", "capcut", "com.lemon.lvpro"),
)

# 台前调度（Stage Manager）与系统桌面装饰层黑名单：默认不混入业务可见窗口列表
SYSTEM_OVERLAY_WINDOW_OWNERS: frozenset[str] = frozenset(
    {
        "windowmanager",
        "window server",
        "windowserver",
        "dock",
        "control center",
        "控制中心",
        "notification center",
        "通知中心",
        "systemuiserver",
        "spotlight",
        "聚焦",
        "wallpaper",
        "墙纸",
        "screencaptureui",
        "universalcontrol",
        "loginwindow",
        "cursoruiviewservice",
        "autofill",
    }
)

_HELPER_PROCESS_TOKENS: tuple[str, ...] = (
    " helper",
    "(renderer)",
    "(gpu)",
    "(plugin)",
    "(alerts)",
    "crashpad",
    "appex",
    "xpcservice",
)

_WINDOW_CHROME_SUBROLES: frozenset[str] = frozenset(
    {
        "AXCloseButton",
        "AXMinimizeButton",
        "AXZoomButton",
        "AXFullScreenButton",
        "AXToolbarButton",
    }
)

_INTERNAL_EXCLUDED_PIDS: set[int] = set()


def register_internal_excluded_pid(pid: int | None) -> None:
    if pid and int(pid) > 0:
        _INTERNAL_EXCLUDED_PIDS.add(int(pid))


def unregister_internal_excluded_pid(pid: int | None) -> None:
    if pid and int(pid) > 0:
        _INTERNAL_EXCLUDED_PIDS.discard(int(pid))


def get_internal_excluded_pids() -> set[int]:
    out = set(_INTERNAL_EXCLUDED_PIDS)
    out.add(os.getpid())
    return out

_EDITABLE_TEXT_ROLES: frozenset[str] = frozenset(
    {"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"}
)



_DYNAMIC_APP_ALIASES_CACHE: tuple[float, list[set[str]]] = (0.0, [])


def _parse_env_app_alias_groups() -> list[set[str]]:
    """支持通过环境变量 `MCP_APP_ALIASES='alias1|App Name|com.vendor.app;alias2|Other App'` 零改代码扩展别名组。"""
    raw = os.environ.get("MCP_APP_ALIASES", "").strip()
    groups: list[set[str]] = []
    for chunk in raw.split(";"):
        toks = {t.strip().lower() for t in chunk.split("|") if t.strip()}
        if len(toks) >= 2:
            groups.append(toks)
    return groups


def discover_installed_app_alias_groups(ttl_sec: float = 120.0) -> list[set[str]]:
    """动态读取 `/Applications`、`~/Applications` 与 `/System/Applications` 下已安装应用的 `Info.plist`，
    自动建立应用显示名、Bundle Name、可执行文件名与 `CFBundleIdentifier` 的双向等价关系，无需硬编码每个第三方软件。"""
    global _DYNAMIC_APP_ALIASES_CACHE
    now = time.monotonic()
    ts, cached = _DYNAMIC_APP_ALIASES_CACHE
    if cached and (now - ts) <= ttl_sec:
        return cached
    groups: list[set[str]] = _parse_env_app_alias_groups()
    if sys.platform == "darwin":
        for d in (Path("/Applications"), Path.home() / "Applications", Path("/System/Applications")):
            if not d.is_dir():
                continue
            try:
                for entry in d.iterdir():
                    if entry.suffix.lower() != ".app":
                        continue
                    plist_p = entry / "Contents" / "Info.plist"
                    if not plist_p.is_file():
                        continue
                    try:
                        with plist_p.open("rb") as fp:
                            info = plistlib.load(fp)
                    except Exception:
                        continue
                    toks = {
                        entry.stem.strip().lower(),
                        str(info.get("CFBundleName") or "").strip().lower(),
                        str(info.get("CFBundleDisplayName") or "").strip().lower(),
                        str(info.get("CFBundleExecutable") or "").strip().lower(),
                        str(info.get("CFBundleIdentifier") or "").strip().lower(),
                    }
                    toks.discard("")
                    if len(toks) >= 2:
                        groups.append(toks)
            except OSError:
                continue
    _DYNAMIC_APP_ALIASES_CACHE = (now, groups)
    return groups


def expand_app_query_aliases(query: str) -> set[str]:
    """扩展应用查询词的双向中英文别名、可执行名与 Bundle ID（纯 Python 可单测）。"""
    q = (query or "").strip().lower()
    if not q:
        return set()
    aliases = {q}
    if q.endswith(".app"):
        aliases.add(q[:-4].strip())
    for grp in APP_ALIAS_GROUPS:
        low_grp = {g.lower() for g in grp}
        if aliases & low_grp:
            aliases.update(low_grp)
    for dyn_grp in discover_installed_app_alias_groups():
        if aliases & dyn_grp:
            aliases.update(dyn_grp)
    return aliases


def is_background_helper_process(
    localized_name: str,
    bundle_id: str = "",
    executable_name: str = "",
    activation_policy: int | None = None,
) -> bool:
    """判断进程是否为浏览器/微信/Electron 后台渲染子进程或非前台辅助守护进程（纯 Python 可单测）。"""
    joined = f"{localized_name or ''} {executable_name or ''} {bundle_id or ''}".lower()
    if any(tok in joined for tok in _HELPER_PROCESS_TOKENS):
        return True
    # NSApplicationActivationPolicyRegular == 0；若明确传入非 0（如 Accessory=1 / Prohibited=2），且非 Finder，则视为后台辅助进程
    if activation_policy is not None and int(activation_policy) != 0:
        if (bundle_id or "").strip().lower() != "com.apple.finder":
            return True
    return False


def clean_ax_attribute_text(val: Any, max_len: int = 120) -> str:
    """清洗 PyObjC 无障碍属性值，彻底拦截 -25212 (kAXErrorNoValue) 错误对象被字符串化进控件标题（纯 Python 可单测）。"""
    if val is None or isinstance(val, (bool, int, float)):
        return ""
    cls_name = type(val).__name__
    if "AXError" in cls_name or "AXValue" in cls_name:
        return ""
    s = str(val).strip()
    if not s or _AX_ERROR_NOISE_RE.search(s):
        return ""
    # 纯负错误码如 "-25212" 或 "-25205"
    if re.fullmatch(r"-252\d{2}", s):
        return ""
    return s[:max_len]


CUSTOM_DRAWN_HID_APP_TOKENS: tuple[str, ...] = (
    "wechat",
    "微信",
    "xinwechat",
    "wecom",
    "wework",
    "企业微信",
    "wps",
    "wpsoffice",
    "kingsoft",
    "dingtalk",
    "钉钉",
    "feishu",
    "飞书",
    "lark",
    "qq",
    "electron",
    "vscode",
    "visual studio code",
    "com.microsoft.vscode",
    "cursor",
    "obsidian",
    "notion",
    "slack",
    "discord",
    "telegram",
    "figma",
    "bilibili",
    "xmind",
    "neteasemusic",
    "jianying",
    "剪映",
    "capcut",
)

_CUSTOM_DRAWN_FRAMEWORKS: tuple[str, ...] = (
    "Electron Framework.framework",
    "Chromium Embedded Framework.framework",
    "QtCore.framework",
    "QtGui.framework",
    "QtWidgets.framework",
    "FlutterMacOS.framework",
    "nwjs Framework.framework",
    "SDL2.framework",
    "Skia.framework",
)

_CUSTOM_BUNDLE_PID_CACHE: dict[int, bool] = {}
_IOS_ON_MAC_PID_CACHE: dict[int, bool] = {}


def is_ios_on_mac_bundle_path(bundle_path: Path | str | None) -> bool:
    """检测 Apple Silicon 上运行的 iOS-on-Mac (Designed for iPhone/iPad, UIKitSystem Wrapper) 应用包。"""
    if not bundle_path:
        return False
    p = Path(bundle_path)
    p_low = str(p).replace("\\", "/").lower()
    if "/wrapper/" in p_low and p_low.endswith(".app"):
        return True
    if (p / "WrappedBundle").exists() or (p / "Wrapper").is_dir():
        return True
    if p.suffix.lower() == ".app" and (p / "Info.plist").exists() and not (p / "Contents").exists():
        return True
    return False


def is_ios_on_mac_pid(pid: int | None) -> bool:
    """按 PID 检测并缓存进程是否为 iOS-on-Mac (UIKitSystem) 容器应用。"""
    if sys.platform != "darwin" or not pid or int(pid) <= 0:
        return False
    ipid = int(pid)
    if ipid in _IOS_ON_MAC_PID_CACHE:
        return _IOS_ON_MAC_PID_CACHE[ipid]
    detected = False
    try:
        import AppKit

        rapp = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(ipid)
        if rapp is not None:
            burl = rapp.bundleURL()
            bpath = str(burl.path() or "") if burl is not None else ""
            eurl = rapp.executableURL()
            epath = str(eurl.path() or "") if eurl is not None else ""
            detected = is_ios_on_mac_bundle_path(bpath) or ("/wrapper/" in epath.lower())
    except Exception:
        detected = False
    _IOS_ON_MAC_PID_CACHE[ipid] = detected
    return detected


def is_custom_drawn_bundle_path(bundle_path: Path | str | None) -> bool:
    """检查 macOS .app 包是否内嵌 Electron / CEF / Qt / Flutter 自绘框架（纯 Python 可单测）。"""
    if not bundle_path:
        return False
    fw_dir = Path(bundle_path) / "Contents" / "Frameworks"
    if not fw_dir.is_dir():
        return False
    return any((fw_dir / fw).exists() for fw in _CUSTOM_DRAWN_FRAMEWORKS)


def is_custom_drawn_bundle_pid(pid: int | None) -> bool:
    """按进程 PID 检测并缓存该应用是否基于 Electron / Qt / Flutter / CEF 自绘引擎。"""
    if sys.platform != "darwin" or not pid or int(pid) <= 0:
        return False
    ipid = int(pid)
    if ipid in _CUSTOM_BUNDLE_PID_CACHE:
        return _CUSTOM_BUNDLE_PID_CACHE[ipid]
    detected = False
    try:
        import AppKit

        rapp = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(ipid)
        if rapp is not None:
            bid = str(rapp.bundleIdentifier() or "").strip().lower()
            loc = str(rapp.localizedName() or "").strip().lower()
            if any(tok in f"{loc} {bid}" for tok in CUSTOM_DRAWN_HID_APP_TOKENS):
                detected = True
            else:
                burl = rapp.bundleURL()
                bpath = str(burl.path() or "") if burl is not None else ""
                detected = is_custom_drawn_bundle_path(bpath)
    except Exception:
        detected = False
    _CUSTOM_BUNDLE_PID_CACHE[ipid] = detected
    return detected


def is_custom_drawn_hid_app(app_name: str, bundle_id: str = "", pid: int | None = None) -> bool:
    """判断应用是否属于自绘/跨平台 UI 客户端（微信 4.x / 企业微信 / WPS / Electron / Qt / Flutter），自动降级为短暂前台租约 + 剪贴板粘贴。"""
    probe = f"{(app_name or '').strip().lower()} {(bundle_id or '').strip().lower()}"
    if probe.strip():
        aliases = expand_app_query_aliases(app_name) if app_name else set()
        env_custom = tuple(t.strip().lower() for t in os.environ.get("MCP_CUSTOM_DRAWN_APPS", "").split(",") if t.strip())
        for tok in (*CUSTOM_DRAWN_HID_APP_TOKENS, *env_custom):
            if tok in probe or tok in aliases:
                return True
    if pid and is_custom_drawn_bundle_pid(pid):
        return True
    return False


def wait_for_window_geometry_settled(
    fetch_win_fn,
    max_polls: int = 12,
    poll_sec: float = 0.042,
    tolerance_pt: float = 1.0,
    sleep_fn=time.sleep,
) -> dict[str, Any] | None:
    """轮询窗口几何位置直至脱离台前调度停靠态且连续两次采样坐标尺寸不再变化（等待 250-350ms 滑入动画彻底停稳）。"""
    prev_win: dict[str, Any] | None = None
    last_win: dict[str, Any] | None = None
    for idx in range(max(2, int(max_polls))):
        if idx > 0 and poll_sec > 0:
            sleep_fn(poll_sec)
        cur = fetch_win_fn()
        if not cur:
            prev_win = None
            continue
        last_win = cur
        if cur.get("stage_manager_parked"):
            prev_win = None
            continue
        if prev_win is not None:
            dx = abs(float(cur.get("x", 0)) - float(prev_win.get("x", 0)))
            dy = abs(float(cur.get("y", 0)) - float(prev_win.get("y", 0)))
            dw = abs(float(cur.get("width", 0)) - float(prev_win.get("width", 0)))
            dh = abs(float(cur.get("height", 0)) - float(prev_win.get("height", 0)))
            if dx <= tolerance_pt and dy <= tolerance_pt and dw <= tolerance_pt and dh <= tolerance_pt:
                return cur
        prev_win = cur
    return last_win


def score_primary_window_candidate(
    win: dict[str, Any],
    app_aliases: set[str] | None = None,
) -> float:
    """为同一进程的候选窗口打分，优先命中带主标题的标准业务窗口，跳过微信 4.x 700x640 无标题空白辅助层与顶栏窄条。"""
    w = int(win.get("width", 0) or 0)
    h = int(win.get("height", 0) or 0)
    if w < 64 or h < 52:
        return -1e12
    title = str(win.get("title", "") or "").strip()
    title_low = title.lower()
    onscreen = bool(win.get("onscreen", True))
    parked = bool(win.get("stage_manager_parked", False))
    area = float(min(w, 2600) * min(h, 1800))
    score = area

    aliases_low = {str(a).strip().lower() for a in (app_aliases or set()) if str(a).strip()}
    owner_low = str(win.get("app", "") or "").strip().lower()
    if owner_low:
        aliases_low.add(owner_low)

    if title:
        score += 25_000_000.0
        if title_low in aliases_low or any((al and (al in title_low or title_low in al)) for al in aliases_low):
            score += 25_000_000.0
    else:
        # 无标题且处于离屏态，极大概率是微信 4.x 预分配的 700x640 WebView 空白容器层
        if not onscreen:
            score -= 40_000_000.0
        else:
            score -= 6_000_000.0

    if onscreen and not parked:
        score += 12_000_000.0
    elif onscreen and parked:
        score += 4_000_000.0

    # 排除 1470x33 这类菜单/状态横条
    if h <= 48 or w <= 90:
        score -= 80_000_000.0
    return score


def is_window_traffic_light_or_chrome(
    role: str,
    subrole: str,
    label: str,
    width: float | None,
    height: float | None,
    rel_x: float | None = None,
    rel_y: float | None = None,
) -> bool:
    """剔除 macOS 标准窗口左上角 16×16 红绿灯（关闭/最小化/缩放）系统按钮，防止自绘应用（微信 4.x / WPS）误判已有业务控件（纯 Python 可单测）。"""
    sr = (subrole or "").strip()
    if sr in _WINDOW_CHROME_SUBROLES:
        return True
    if (role or "") == "AXButton" and not (label or "").strip():
        if width is not None and height is not None and 4.0 <= float(width) <= 26.0 and 4.0 <= float(height) <= 26.0:
            if rel_x is None or rel_y is None:
                return True
            if -4.0 <= float(rel_x) <= 105.0 and -4.0 <= float(rel_y) <= 44.0:
                return True
    return False


def count_meaningful_ui_elements(elements: list[dict[str, Any]]) -> int:
    """统计真正携带可读文本标签或属于可输入文本框的有效业务控件数量（纯 Python 可单测）。"""
    count = 0
    for el in elements or []:
        role = str(el.get("role") or "")
        title = clean_ax_attribute_text(el.get("title", ""))
        if title or role in _EDITABLE_TEXT_ROLES:
            count += 1
    return count


def is_stage_manager_parked_bounds(
    win_bounds: tuple[float, float, float, float],
    display_rects: list[tuple[float, float, float, float]],
) -> bool:
    """判断窗口是否被 macOS 台前调度（Stage Manager）折叠为侧边微缩图、处于收缩动画过渡态（宽或高 < 320）或推至屏幕边界外。"""
    wx, wy, ww, wh = [float(v) for v in win_bounds]
    if ww <= 0.0 or wh <= 0.0:
        return True
    if ww < 320.0 or wh < 320.0:
        return True
    if not display_rects:
        return wx + ww <= 40.0
    win_area = max(1.0, ww * wh)
    best_vis_ratio = 0.0
    for dx, dy, dw, dh in display_rects:
        ix1 = max(wx, float(dx))
        iy1 = max(wy, float(dy))
        ix2 = min(wx + ww, float(dx) + float(dw))
        iy2 = min(wy + wh, float(dy) + float(dh))
        if ix2 > ix1 and iy2 > iy1:
            vis_area = (ix2 - ix1) * (iy2 - iy1)
            best_vis_ratio = max(best_vis_ratio, vis_area / win_area)
    return best_vis_ratio < 0.25


def normalize_menu_label(label: str) -> str:
    s = (label or "").strip()
    while s.endswith(("…", "...")):
        s = s[:-1].strip() if s.endswith("…") else s[:-3].strip()
    s = _MNEMONIC_SUFFIX_RE.sub("", s)
    return s.strip().lower()


def match_menu_title_index(candidates: list[str], target: str) -> int | None:
    t_raw = (target or "").strip().lower()
    t_norm = normalize_menu_label(target)
    if not t_norm:
        return None
    for idx, c in enumerate(candidates):
        if (c or "").strip().lower() == t_raw:
            return idx
    for idx, c in enumerate(candidates):
        if normalize_menu_label(c) == t_norm:
            return idx
    for idx, c in enumerate(candidates):
        cn = normalize_menu_label(c)
        if cn and cn.startswith(t_norm):
            return idx
    for idx, c in enumerate(candidates):
        cn = normalize_menu_label(c)
        if cn and t_norm in cn:
            return idx
    return None


