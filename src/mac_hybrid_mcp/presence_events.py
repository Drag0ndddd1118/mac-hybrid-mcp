"""原生窗口红绿灯与标题栏拖拽穿透几何判定、全局热键识别与 CGEventTap 事件纯函数模块。"""

from __future__ import annotations
import time

from enum import StrEnum
from typing import Any, Callable

MCP_EVENT_MAGIC_TAG = 0x4D4350  # "MCP" ASCII magic marker
CG_EVENT_TAP_DISABLED_BY_TIMEOUT = 0xFFFFFFFE
CG_EVENT_TAP_DISABLED_BY_USER_INPUT = 0xFFFFFFFF

SPACE_VIRTUAL_KEYCODE = 0x31
ESCAPE_VIRTUAL_KEYCODE = 0x35
CG_FLAG_MASK_SHIFT = 0x00020000
CG_FLAG_MASK_CONTROL = 0x00040000
CG_FLAG_MASK_ALTERNATE = 0x00080000
CG_FLAG_MASK_COMMAND = 0x00100000


class ExecutionMode(StrEnum):
    COOP_BACKGROUND = "coop_background"
    EXCLUSIVE_FOREGROUND = "exclusive_foreground"


class LockScopeMode(StrEnum):
    UNLOCKED = "unlocked"
    WINDOW_EXCLUSIVE = "window_exclusive"
    GLOBAL_EXCLUSIVE = "global_exclusive"
    PAUSED = "paused"


SYSTEM_OVERLAY_OWNERS_LOW: frozenset[str] = frozenset(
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


class HumanYieldInterrupt(RuntimeError):
    """用户主动点击「终止任务」或持续接管超出等待窗口时抛出的让位信号。"""


def is_toggle_pause_hotkey_event(keycode: int, flags: int) -> bool:
    if int(keycode) != SPACE_VIRTUAL_KEYCODE:
        return False
    f = int(flags)
    ctrl = bool(f & CG_FLAG_MASK_CONTROL)
    opt = bool(f & CG_FLAG_MASK_ALTERNATE)
    cmd = bool(f & CG_FLAG_MASK_COMMAND)
    shift = bool(f & CG_FLAG_MASK_SHIFT)
    return ctrl and opt and (not cmd) and (not shift)


def is_emergency_unlock_hotkey_event(keycode: int, flags: int) -> bool:
    """单次紧急解锁热键：⌃⌥Space、⌘⌥Esc 或 ⌃⌥Esc。"""
    if is_toggle_pause_hotkey_event(keycode, flags):
        return True
    if int(keycode) != ESCAPE_VIRTUAL_KEYCODE:
        return False
    f = int(flags)
    opt = bool(f & CG_FLAG_MASK_ALTERNATE)
    cmd = bool(f & CG_FLAG_MASK_COMMAND)
    ctrl = bool(f & CG_FLAG_MASK_CONTROL)
    return opt and (cmd or ctrl)


def should_block_human_input_during_full_lock(
    event_tag: int,
    full_lock_active: bool,
    is_unlock_escape: bool = False,
) -> bool:
    """纯函数：全机锁控生效期间，拦截一切非 MCP 合成的人类键鼠事件（逃生解锁热键除外）。"""
    if not full_lock_active or is_unlock_escape:
        return False
    if int(event_tag) == MCP_EVENT_MAGIC_TAG:
        return False
    return True


class DoubleEscapeTracker:
    """全机锁控逃生门：0.70s 内连按两下 Esc 立即解锁，避免单次误触打断。"""

    def __init__(self, window_sec: float = 0.70):
        self.window_sec = max(0.25, float(window_sec))
        self._last_esc_mono: float = 0.0

    def press(self, now_mono: float | None = None) -> str:
        now = time.monotonic() if now_mono is None else float(now_mono)
        if self._last_esc_mono > 0.0 and 0.0 < (now - self._last_esc_mono) <= self.window_sec:
            self._last_esc_mono = 0.0
            return "unlock"
        self._last_esc_mono = now
        return "armed"

    def reset(self) -> None:
        self._last_esc_mono = 0.0


def _extract_cg_or_dict_window_fields(
    w: dict[str, Any],
) -> tuple[int, int, int, str, float, float, float, float, float]:
    """统一解析 Quartz CGWindowList 字典或测试字典为 (wid, pid, layer, owner_low, alpha, bx, by, bw, bh)。"""
    wid = int(w.get("kCGWindowNumber", w.get("window_id", -1)) or -1)
    pid = int(w.get("kCGWindowOwnerPID", w.get("pid", -1)) or -1)
    layer = int(w.get("kCGWindowLayer", w.get("layer", 0)) or 0)
    owner = str(w.get("kCGWindowOwnerName", w.get("app", w.get("owner", ""))) or "").strip().lower()
    alpha = float(w.get("kCGWindowAlpha", w.get("alpha", 1.0)))
    b = w.get("kCGWindowBounds")
    if isinstance(b, dict):
        bx = float(b.get("X", 0.0))
        by = float(b.get("Y", 0.0))
        bw = float(b.get("Width", 0.0))
        bh = float(b.get("Height", 0.0))
    elif isinstance(w.get("bounds"), (list, tuple)) and len(w["bounds"]) >= 4:
        bx, by, bw, bh = [float(v) for v in w["bounds"][:4]]
    else:
        bx = float(w.get("x", 0.0))
        by = float(w.get("y", 0.0))
        bw = float(w.get("width", 0.0))
        bh = float(w.get("height", 0.0))
    return wid, pid, layer, owner, alpha, bx, by, bw, bh


def is_point_in_window_chrome_passthrough_zone(
    qx: float,
    qy: float,
    win_bounds: tuple[float, float, float, float],
    *,
    traffic_light_w: float = 98.0,
    traffic_light_h: float = 42.0,
    titlebar_drag_h: float = 36.0,
) -> bool:
    """纯函数：判断坐标 (qx, qy) 是否位于窗口左上角红黄绿缩放/全屏系统按钮区（98x42pt）或顶部原生标题栏拖拽带（36pt）。"""
    wx, wy, ww, wh = [float(v) for v in win_bounds[:4]]
    if ww <= 0.0 or wh <= 0.0:
        return False
    dx = float(qx) - wx
    dy = float(qy) - wy
    if dx < 0.0 or dy < 0.0 or dx > ww or dy > wh:
        return False
    if dx <= float(traffic_light_w) and dy <= float(traffic_light_h):
        return True
    if dy <= float(titlebar_drag_h):
        return True
    return False


def is_point_in_native_window_menu_popup(
    qx: float,
    qy: float,
    window_entries: list[dict[str, Any]],
    excluded_pids: set[int] | None = None,
) -> bool:
    """检测坐标是否落在左上角绿灯悬停弹出的系统原生全屏/分屏浮层菜单（layer > 0 紧凑弹出层）上。"""
    px, py = float(qx), float(qy)
    excl = excluded_pids or set()
    for w in window_entries or ():
        if not isinstance(w, dict):
            continue
        wid, pid, layer, _owner_low, alpha, bx, by, bw, bh = _extract_cg_or_dict_window_fields(w)
        if wid <= 0 or pid in excl:
            continue
        if layer == 0:
            if alpha > 0.02 and bw >= 40.0 and bh >= 30.0 and bx <= px <= (bx + bw) and by <= py <= (by + bh):
                return False
            continue
        if 1 <= layer <= 300 and alpha > 0.05 and 48.0 <= bw <= 480.0 and 28.0 <= bh <= 460.0:
            if bx <= px <= (bx + bw) and by <= py <= (by + bh):
                return True
    return False


def hit_test_topmost_window_entry(
    qx: float,
    qy: float,
    window_entries: list[dict[str, Any]],
    excluded_pids: set[int] | None = None,
) -> tuple[int, tuple[float, float, float, float]] | None:
    """按从前到后 Z-Order 返回屏幕逻辑点 (qx, qy) 命中的最顶层业务窗口 (window_id, (bx, by, bw, bh))。"""
    px, py = float(qx), float(qy)
    excl = excluded_pids or set()
    for w in window_entries or ():
        if not isinstance(w, dict):
            continue
        wid, pid, layer, owner_low, alpha, bx, by, bw, bh = _extract_cg_or_dict_window_fields(w)
        if wid <= 0 or layer != 0:
            continue
        if pid in excl or owner_low in SYSTEM_OVERLAY_OWNERS_LOW:
            continue
        if alpha <= 0.02 or bw < 40.0 or bh < 30.0:
            continue
        if bx <= px <= (bx + bw) and by <= py <= (by + bh):
            return wid, (bx, by, bw, bh)
    return None


def hit_test_topmost_window_id(
    qx: float,
    qy: float,
    window_entries: list[dict[str, Any]],
    excluded_pids: set[int] | None = None,
) -> int | None:
    """按从前到后 Z-Order 返回屏幕逻辑点 (qx, qy) 命中的最顶层业务窗口 window_id（忽略 HUD/系统浮层）。"""
    hit = hit_test_topmost_window_entry(qx, qy, window_entries, excluded_pids=excluded_pids)
    return hit[0] if hit is not None else None


def resolve_frontmost_window_id_for_pid(
    frontmost_pid: int | None,
    window_entries: list[dict[str, Any]],
    excluded_pids: set[int] | None = None,
) -> int | None:
    """按 Z-Order 返回前台进程当前获得焦点的顶层业务窗口 window_id（解决同 PID 多窗口 Chrome 误伤）。"""
    if not frontmost_pid or int(frontmost_pid) <= 0:
        return None
    target_pid = int(frontmost_pid)
    excl = excluded_pids or set()
    if target_pid in excl:
        return None
    for w in window_entries or ():
        if not isinstance(w, dict):
            continue
        wid, pid, layer, owner_low, alpha, _bx, _by, bw, bh = _extract_cg_or_dict_window_fields(w)
        if wid <= 0 or pid != target_pid or layer != 0:
            continue
        if owner_low in SYSTEM_OVERLAY_OWNERS_LOW:
            continue
        if alpha <= 0.02 or bw < 120.0 or bh < 80.0:
            continue
        return wid
    return None


def hit_test_live_hud_controls(
    qx: float,
    qy: float,
    hud_controls: list[dict[str, Any]] | None,
    window_entries: list[dict[str, Any]] | None = None,
    excluded_pids: set[int] | None = None,
    button_pad: float = 3.0,
    bar_pad: float = 6.0,
) -> dict[str, Any] | None:
    """纯函数：对实时可见的 HUD 胶囊（全局悬浮舱 dock 与窗口内嵌舱 window）进行物理点击命中测试。"""
    if not hud_controls:
        return None
    px, py = float(qx), float(qy)
    top_wid_computed = False
    top_wid: int | None = None

    for ctrl in hud_controls:
        if not isinstance(ctrl, dict):
            continue
        kind = str(ctrl.get("kind") or "dock")
        raw_wid = ctrl.get("window_id")
        c_wid = int(raw_wid) if (raw_wid is not None and int(raw_wid) > 0) else None
        crect = ctrl.get("rect")
        if not (isinstance(crect, (list, tuple)) and len(crect) >= 4):
            continue
        rx, ry, rw, rh = float(crect[0]), float(crect[1]), float(crect[2]), float(crect[3])
        if not ((rx - bar_pad) <= px <= (rx + rw + bar_pad) and (ry - bar_pad) <= py <= (ry + rh + bar_pad)):
            continue

        raw_twid = ctrl.get("target_window_id")
        z_wid = int(raw_twid) if (raw_twid is not None and int(raw_twid) > 0) else c_wid
        if kind == "window" and z_wid is not None and window_entries is not None:
            if not top_wid_computed:
                top_wid = hit_test_topmost_window_id(px, py, window_entries, excluded_pids=excluded_pids)
                top_wid_computed = True
            if top_wid is not None and int(top_wid) != z_wid:
                continue

        for btn in ctrl.get("buttons") or ():
            if not isinstance(btn, dict):
                continue
            brect = btn.get("rect")
            ev_name = str(btn.get("event") or "").strip()
            if not ev_name or not (isinstance(brect, (list, tuple)) and len(brect) >= 4):
                continue
            bx, by, bw, bh = float(brect[0]), float(brect[1]), float(brect[2]), float(brect[3])
            if (bx - button_pad) <= px <= (bx + bw + button_pad) and (by - button_pad) <= py <= (by + bh + button_pad):
                return {
                    "hit": "button",
                    "event": ev_name,
                    "window_id": c_wid,
                    "kind": kind,
                }

        return {
            "hit": "bar",
            "event": "",
            "window_id": c_wid,
            "kind": kind,
        }
    return None


def should_block_human_pointer_for_locked_windows(
    event_tag: int,
    qx: float,
    qy: float,
    locked_window_ids: set[int] | None,
    window_entries: list[dict[str, Any]],
    excluded_pids: set[int] | None = None,
    in_control_bar: bool = False,
    *,
    allow_window_chrome: bool = False,
) -> int | None:
    """纯函数：窗口独占模式下，判断真人点击/拖拽/滚轮是否落在受锁窗口上（未被上层用户窗口遮挡且不在接管控制舱内）。
    当 allow_window_chrome=True（左键点击/拖拽）时自动豁免左上角红黄绿系统按钮区、全屏悬停菜单与顶部 36pt 原生标题栏拖拽带。"""
    if in_control_bar or not locked_window_ids:
        return None
    if int(event_tag) == MCP_EVENT_MAGIC_TAG:
        return None
    if allow_window_chrome and is_point_in_native_window_menu_popup(qx, qy, window_entries, excluded_pids=excluded_pids):
        return None
    hit = hit_test_topmost_window_entry(qx, qy, window_entries, excluded_pids=excluded_pids)
    if hit is None:
        return None
    top_wid, top_bounds = hit
    if int(top_wid) not in locked_window_ids:
        return None
    if allow_window_chrome and is_point_in_window_chrome_passthrough_zone(qx, qy, top_bounds):
        return None
    return int(top_wid)


def should_block_human_key_for_locked_window(
    event_tag: int,
    frontmost_pid: int | None,
    locked_pids: set[int] | int | None,
    window_locked_by_agent: bool,
    is_hotkey_toggle: bool = False,
    *,
    frontmost_window_id: int | None = None,
    locked_window_ids: set[int] | None = None,
) -> bool:
    """纯函数：判断是否应拦截误敲入已被 Agent 锁定的受控窗口的物理按键。"""
    if not window_locked_by_agent or is_hotkey_toggle:
        return False
    if int(event_tag) == MCP_EVENT_MAGIC_TAG:
        return False
    if locked_window_ids is not None:
        clean_wids = {int(w) for w in locked_window_ids if w and int(w) > 0}
        if not clean_wids or not frontmost_window_id or int(frontmost_window_id) <= 0:
            return False
        return int(frontmost_window_id) in clean_wids
    if not frontmost_pid or int(frontmost_pid) <= 0 or not locked_pids:
        return False
    if isinstance(locked_pids, int):
        return int(frontmost_pid) == int(locked_pids)
    return int(frontmost_pid) in {int(p) for p in locked_pids if p and int(p) > 0}


def handle_cg_event_tap_event(
    etype: int,
    event: Any,
    tap_obj: Any,
    enable_tap_fn: Callable[[Any, bool], Any],
    get_tag_fn: Callable[[Any], int],
    on_human_input_fn: Callable[[], None],
) -> bool:
    if etype in (CG_EVENT_TAP_DISABLED_BY_TIMEOUT, CG_EVENT_TAP_DISABLED_BY_USER_INPUT, -2, -1):
        if tap_obj is not None:
            enable_tap_fn(tap_obj, True)
        return False

    if event is not None and get_tag_fn(event) != MCP_EVENT_MAGIC_TAG:
        on_human_input_fn()
        return True
    return False
