"""纯 Quartz 键鼠与后台静默输入引擎（v1.9.0）：
1. 后台零抢焦优先链：
   - 点击优先走 `AXUIElementCopyElementAtPosition` 后台直按（零移动鼠标、零跳窗口）；
   - 当必须发送物理坐标点击且窗口在屏幕未遮挡时，瞬时穿透受控窗口护盾点击并立即还原真人鼠标位置，绝不调用 `activateWithOptions_` 来回弹跳窗口；
   - 仅当目标自绘窗口被其他窗口遮挡或停泊在台前调度屏幕外时，整个批次最多单次唤出一次（彻底杜绝多步操作连续闪窗）；
2. 后台 Unicode 直投（`type_unicode_to_pid_background`）与 `CGEventPostToPid` 定向快捷键：
   - 支持直接向后台目标进程 PID 投递中英文字符与 Cmd+V / Cmd+F / Return，免抢用户焦点。
"""

from __future__ import annotations

import math
import random
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from ..presence import PresenceCoordinator
from ..security import SecurityGateway
from .action_norm import split_scroll_burst_steps

MAC_KEYCODES: dict[str, int] = {
    "a": 0x00, "s": 0x01, "d": 0x02, "f": 0x03, "h": 0x04, "g": 0x05, "z": 0x06, "x": 0x07,
    "c": 0x08, "v": 0x09, "b": 0x0B, "q": 0x0C, "w": 0x0D, "e": 0x0E, "r": 0x0F, "y": 0x10,
    "t": 0x11, "1": 0x12, "2": 0x13, "3": 0x14, "4": 0x15, "6": 0x16, "5": 0x17, "=": 0x18,
    "plus": 0x18, "9": 0x19, "7": 0x1A, "-": 0x1B, "minus": 0x1B, "8": 0x1C, "0": 0x1D, "]": 0x1E,
    "o": 0x1F, "u": 0x20, "[": 0x21, "i": 0x22, "p": 0x23, "return": 0x24, "enter": 0x24,
    "numpad_enter": 0x4C, "l": 0x25, "j": 0x26, "'": 0x27, "k": 0x28, ";": 0x29, "\\": 0x2A,
    ",": 0x2B, "/": 0x2C, "n": 0x2D, "m": 0x2E, ".": 0x2F, "tab": 0x30, "space": 0x31, "`": 0x32,
    "delete": 0x33, "backspace": 0x33, "escape": 0x35, "esc": 0x35, "capslock": 0x39, "clear": 0x47,
    "f1": 0x7A, "f2": 0x78, "f3": 0x63, "f4": 0x76, "f5": 0x60, "f6": 0x61, "f7": 0x62,
    "f8": 0x64, "f9": 0x65, "f10": 0x6D, "f11": 0x67, "f12": 0x6F,
    "f13": 0x69, "f14": 0x6B, "f15": 0x71, "f16": 0x6A, "f17": 0x40, "f18": 0x4F, "f19": 0x50, "f20": 0x5A,
    "help": 0x72, "home": 0x73, "pageup": 0x74, "pgup": 0x74, "forwarddelete": 0x75, "del": 0x75,
    "end": 0x77, "pagedown": 0x79, "pgdn": 0x79,
    "left": 0x7B, "right": 0x7C, "down": 0x7D, "up": 0x7E,
}

MODIFIER_CANONICAL_MAP: dict[str, str] = {
    "command": "command", "cmd": "command", "super": "command", "meta": "command", "win": "command", "⌘": "command",
    "shift": "shift", "⇧": "shift",
    "option": "option", "opt": "option", "alt": "option", "⌥": "option",
    "control": "control", "ctrl": "control", "ctl": "control", "⌃": "control",
    "fn": "fn", "function": "fn",
}

KEY_SYNONYM_MAP: dict[str, str] = {
    "pagedown": "pagedown", "pgdn": "pagedown", "pgdown": "pagedown", "next": "pagedown", "下一页": "pagedown",
    "pageup": "pageup", "pgup": "pageup", "prior": "pageup", "上一页": "pageup",
    "home": "home", "end": "end",
    "up": "up", "arrowup": "up", "uparrow": "up", "向上": "up",
    "down": "down", "arrowdown": "down", "downarrow": "down", "向下": "down",
    "left": "left", "arrowleft": "left", "leftarrow": "left", "向左": "left",
    "right": "right", "arrowright": "right", "rightarrow": "right", "向右": "right",
    "return": "return", "enter": "enter", "cr": "return", "回车": "return",
    "numpadenter": "numpad_enter", "kpenter": "numpad_enter",
    "space": "space", "spacebar": "space", "空格": "space",
    "tab": "tab",
    "backspace": "backspace", "delete": "delete", "bksp": "backspace", "退格": "backspace",
    "forwarddelete": "forwarddelete", "del": "del", "fwddel": "forwarddelete", "deleteforward": "forwarddelete",
    "escape": "escape", "esc": "escape",
    "capslock": "capslock", "caps": "capslock",
    "slash": "/", "backslash": "\\", "comma": ",", "period": ".", "dot": ".",
    "semicolon": ";", "quote": "'", "apostrophe": "'", "backtick": "`", "grave": "`",
    "minus": "-", "hyphen": "-", "dash": "-", "equal": "=", "equals": "=",
    "leftbracket": "[", "lbracket": "[", "openbracket": "[",
    "rightbracket": "]", "rbracket": "]", "closebracket": "]",
}

SHIFTED_KEY_ALIASES: dict[str, str] = {
    "+": "=", "_": "-", "?": "/", ":": ";", '"': "'", "<": ",", ">": ".",
    "{": "[", "}": "]", "|": "\\", "~": "`", "!": "1", "@": "2", "#": "3",
    "$": "4", "%": "5", "^": "6", "&": "7", "*": "8", "(": "9", ")": "0",
}

_HEAVY_DERIVED_PASTEBOARD_TYPES: frozenset[str] = frozenset(
    {
        "public.tiff",
        "NeXT TIFF v4.0 pasteboard type",
        "com.apple.flat-rtfd",
        "NeXT Rich Text Format v1.0 pasteboard type",
    }
)


def filter_pasteboard_item_types(
    raw_entry: dict[str, bytes],
    max_derived_blob_bytes: int = 2 * 1024 * 1024,
) -> dict[str, bytes]:
    if len(raw_entry) <= 1:
        return dict(raw_entry)
    has_compact_primary = any(
        (t not in _HEAVY_DERIVED_PASTEBOARD_TYPES) and (len(blob) <= max_derived_blob_bytes * 4)
        for t, blob in raw_entry.items()
    )
    if not has_compact_primary:
        return dict(raw_entry)
    return {
        t: blob
        for t, blob in raw_entry.items()
        if not (t in _HEAVY_DERIVED_PASTEBOARD_TYPES and len(blob) > max_derived_blob_bytes)
    }


def normalize_key_token(raw: str) -> str:
    """将大小写、空格、下划线或连字符分隔的按键别名（如 'Page Down' / 'page_down' / 'ArrowDown' / 'opt'）统一为标准键名。"""
    s_raw = str(raw)
    if s_raw == " ":
        return "space"
    s = s_raw.strip().lower()
    if not s:
        return ""
    if s in MODIFIER_CANONICAL_MAP:
        return MODIFIER_CANONICAL_MAP[s]
    if len(s) == 1:
        return s
    compact = re.sub(r"[\s_\-]+", "", s)
    if compact in MODIFIER_CANONICAL_MAP:
        return MODIFIER_CANONICAL_MAP[compact]
    if compact in KEY_SYNONYM_MAP:
        return KEY_SYNONYM_MAP[compact]
    if compact in MAC_KEYCODES:
        return compact
    return s


def canonicalize_hotkey_tokens(keys: Iterable[str]) -> list[str]:
    out: list[str] = []
    for raw in keys:
        s = str(raw)
        parts = [p for p in s.split("+") if p.strip()] if ("+" in s and len(s.strip()) > 1) else [s]
        for part in parts:
            tok = normalize_key_token(part)
            if tok:
                out.append(tok)
    return out


def resolve_hotkey_codes_and_shift(keys: list[str]) -> tuple[list[int], bool]:
    codes: list[int] = []
    implied_shift = False
    mod_values = set(MODIFIER_CANONICAL_MAP.values())
    for raw in keys:
        parts = [p for p in str(raw).split("+") if p.strip()] if ("+" in str(raw) and len(str(raw).strip()) > 1) else [str(raw)]
        for part in parts:
            k = normalize_key_token(part)
            if not k:
                continue
            if k in mod_values:
                if k == "shift":
                    implied_shift = True
                continue
            if k in SHIFTED_KEY_ALIASES:
                base_k = SHIFTED_KEY_ALIASES[k]
                codes.append(MAC_KEYCODES[base_k])
                implied_shift = True
            elif k in MAC_KEYCODES:
                codes.append(MAC_KEYCODES[k])
            else:
                raise ValueError(
                    f"不支持的键名：{raw!r}（支持 a-z, 0-9, F1-F20, Return/Enter, Tab, Space, Escape, Backspace, "
                    "ForwardDelete, PageUp/PageDown, Home/End, Up/Down/Left/Right 及 Command/Option/Control/Shift）"
                )
    return codes, implied_shift


def truncated_gauss_delay(mean_sec: float, sigma_sec: float, low_sec: float, high_sec: float) -> float:
    return max(low_sec, min(high_sec, random.gauss(mean_sec, sigma_sec)))


def apply_target_micro_jitter(x: float, y: float, sigma_px: float = 1.1, max_offset_px: float = 2.8) -> tuple[float, float]:
    fx, fy = float(x), float(y)
    if fx == 0.0 and fy == 0.0:
        return 0.0, 0.0
    jx = max(-max_offset_px, min(max_offset_px, random.gauss(0.0, sigma_px)))
    jy = max(-max_offset_px, min(max_offset_px, random.gauss(0.0, sigma_px)))
    nx = round(fx + jx, 2)
    ny = round(fy + jy, 2)
    if fx > 0 and nx <= 0.5:
        nx = max(1.0, fx)
    if fy > 0 and ny <= 0.5:
        ny = max(1.0, fy)
    if nx == 0.0 and ny == 0.0:
        nx = 1.0 if fx >= 0 else -1.0
    return nx, ny


def generate_bezier_trajectory(
    start: tuple[float, float],
    end: tuple[float, float],
    rng: random.Random | None = None,
) -> list[tuple[float, float, float]]:
    r = rng or random
    sx, sy = float(start[0]), float(start[1])
    ex, ey = float(end[0]), float(end[1])
    dx, dy = ex - sx, ey - sy
    dist = math.hypot(dx, dy)
    if dist < 3.0:
        return [(ex, ey, 0.004)]

    steps = max(6, min(18, int(dist / 55.0) + 6))
    nx, ny = -dy / dist, dx / dist
    arc_sign = 1.0 if r.random() < 0.5 else -1.0
    arc_mag = min(75.0, dist * r.uniform(0.06, 0.14)) * arc_sign

    t1, t2 = r.uniform(0.24, 0.36), r.uniform(0.64, 0.78)
    c1x = sx + dx * t1 + nx * arc_mag * r.uniform(0.7, 1.15)
    c1y = sy + dy * t1 + ny * arc_mag * r.uniform(0.7, 1.15)
    c2x = sx + dx * t2 + nx * arc_mag * r.uniform(0.4, 0.95)
    c2y = sy + dy * t2 + ny * arc_mag * r.uniform(0.4, 0.95)

    total_duration = min(0.145, max(0.032, 0.025 + dist * 0.00009)) * r.uniform(0.88, 1.14)
    raw_coords: list[tuple[float, float]] = []
    weights: list[float] = []

    for i in range(1, steps + 1):
        u = i / steps
        s = u * u * (3.0 - 2.0 * u)
        inv = 1.0 - s
        px = (inv**3) * sx + 3 * (inv**2) * s * c1x + 3 * inv * (s**2) * c2x + (s**3) * ex
        py = (inv**3) * sy + 3 * (inv**2) * s * c1y + 3 * inv * (s**2) * c2y + (s**3) * ey
        if i < steps:
            px += r.gauss(0.0, 0.35)
            py += r.gauss(0.0, 0.35)
        else:
            px, py = ex, ey
        raw_coords.append((round(px, 2), round(py, 2)))
        weights.append(0.65 + 0.9 * (u**1.6))

    w_sum = sum(weights) or 1.0
    return [(px, py, max(0.002, total_duration * (w / w_sum))) for (px, py), w in zip(raw_coords, weights, strict=False)]


class MacInputController:
    """后台静默优先的 Quartz 键鼠与零污染剪贴板控制器。"""

    def __init__(
        self,
        presence: PresenceCoordinator,
        security: SecurityGateway,
        human_jitter: bool = False,
        on_click_visual: Callable[[float, float], object] | None = None,
    ):
        self.presence = presence
        self.security = security
        self.human_jitter = human_jitter
        self.on_click_visual = on_click_visual

    @staticmethod
    def _failsafe(x: float, y: float) -> None:
        if float(x) == 0.0 and float(y) == 0.0:
            raise RuntimeError("紧急熔断：目标坐标 (0,0) 为左上角安全区，已取消操作")

    @staticmethod
    def _current_cursor_xy(fallback: tuple[float, float]) -> tuple[float, float]:
        try:
            import Quartz

            ev = Quartz.CGEventCreate(None)
            if ev is not None:
                pt = Quartz.CGEventGetLocation(ev)
                return float(pt.x), float(pt.y)
        except Exception:
            pass
        return fallback

    @staticmethod
    def _ensure_pid_frontmost(target_pid: int | None) -> None:
        if not target_pid or target_pid <= 0:
            return
        try:
            import AppKit

            front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
            if front is not None and int(front.processIdentifier()) == int(target_pid):
                return
            t_app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(int(target_pid))
            if t_app is not None and not t_app.isTerminated():
                t_app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
                time.sleep(0.025)
        except Exception:
            pass

    def type_unicode_to_pid_background(self, pid: int, text: str) -> bool:
        """向指定后台进程 PID 直接投递 UTF-16 Unicode 键盘事件（支持中文，完全免剪贴板、零跳窗抢焦点）。"""
        if sys.platform != "darwin" or not pid or pid <= 0 or not text:
            return False
        try:
            import Quartz

            if not (hasattr(Quartz, "CGEventPostToPid") and hasattr(Quartz, "CGEventKeyboardSetUnicodeString")):
                return False
            src = self.presence.get_mcp_event_source()
            # 每次最多投递 16 个字符，保证 Cocoa NSTextInputClient 稳定接收
            s = str(text)
            for offset in range(0, len(s), 16):
                chunk = s[offset : offset + 16]
                self.presence.require_available()
                self.presence.mark_synthetic_event()
                down = Quartz.CGEventCreateKeyboardEvent(src, 0, True)
                up = Quartz.CGEventCreateKeyboardEvent(src, 0, False)
                Quartz.CGEventKeyboardSetUnicodeString(down, len(chunk), chunk)
                Quartz.CGEventKeyboardSetUnicodeString(up, len(chunk), chunk)
                Quartz.CGEventPostToPid(int(pid), down)
                time.sleep(0.004)
                Quartz.CGEventPostToPid(int(pid), up)
                time.sleep(0.004)
            return True
        except Exception:
            return False

    def click(
        self,
        x: float,
        y: float,
        button: str = "left",
        clicks: int = 1,
        drag_to: tuple | list | None = None,
        humanize: bool | None = None,
        target_pid: int | None = None,
        target_window_id: int | None = None,
        target_app_name: str = "",
        ax_inspector: Any = None,
        hud: Any = None,
        raised_pids: set[int] | None = None,
        force_foreground: bool = False,
        reference_window_origin: tuple[int, int] | None = None,
        hold_ms: int | None = None,
        drag_duration_ms: int | None = None,
    ) -> str:
        import contextlib
        import Quartz

        self.security.check_mutation_allowed(f"mouse click ({x}, {y})")
        x, y = float(x), float(y)
        self._failsafe(x, y)

        from .ax import is_custom_drawn_hid_app
        custom_hid_target = is_custom_drawn_hid_app(target_app_name, pid=target_pid)

        # Tier 1: 原生标准 App 优先尝试后台无障碍坐标命中直按（零移鼠标、零跳窗口）；自绘/Electron 客户端跳过后台直按
        if (
            (not force_foreground)
            and (not custom_hid_target)
            and ax_inspector is not None
            and target_pid
            and button == "left"
            and int(clicks) == 1
            and not drag_to
            and not (hold_ms and int(hold_ms) > 0)
        ):
            bg_hit = ax_inspector.try_action_at_position_background(target_pid, x, y)
            if bg_hit:
                if self.on_click_visual is not None:
                    with contextlib.suppress(Exception):
                        self.on_click_visual(x, y)
                return bg_hit

        in_coop_mode = self.presence.is_user_active() and (not force_foreground)
        use_human = (self.human_jitter if humanize is None else bool(humanize)) and (not in_coop_mode)
        if use_human:
            x, y = apply_target_micro_jitter(x, y)
            self._failsafe(x, y)

        def _do():
            self.presence.require_available()
            if self.on_click_visual is not None:
                with contextlib.suppress(Exception):
                    self.on_click_visual(x, y)
            src = self.presence.get_mcp_event_source()
            pos = (x, y)
            if button == "right":
                down, up, drag_t, btn = (
                    Quartz.kCGEventRightMouseDown,
                    Quartz.kCGEventRightMouseUp,
                    Quartz.kCGEventRightMouseDragged,
                    Quartz.kCGMouseButtonRight,
                )
            else:
                down, up, drag_t, btn = (
                    Quartz.kCGEventLeftMouseDown,
                    Quartz.kCGEventLeftMouseUp,
                    Quartz.kCGEventLeftMouseDragged,
                    Quartz.kCGMouseButtonLeft,
                )

            if use_human:
                cur_xy = self._current_cursor_xy(pos)
                for px, py, dt in generate_bezier_trajectory(cur_xy, pos):
                    self.presence.mark_synthetic_event((px, py))
                    mv = Quartz.CGEventCreateMouseEvent(src, Quartz.kCGEventMouseMoved, (px, py), btn)
                    Quartz.CGEventPost(Quartz.kCGHIDEventTap, mv)
                    time.sleep(dt)
                time.sleep(truncated_gauss_delay(0.018, 0.006, 0.008, 0.038))
            else:
                self.presence.mark_synthetic_event(pos)
                mv = Quartz.CGEventCreateMouseEvent(src, Quartz.kCGEventMouseMoved, pos, btn)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, mv)
                time.sleep(0.004)

            if drag_to:
                dx, dy = float(drag_to[0]), float(drag_to[1])
                if use_human and math.hypot(dx - x, dy - y) >= 2.0:
                    dx, dy = apply_target_micro_jitter(dx, dy)
                self._failsafe(dx, dy)
                ev = Quartz.CGEventCreateMouseEvent(src, down, pos, btn)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
                if math.hypot(dx - x, dy - y) < 1.5:
                    step_hold = max(0.008, min(10.0, float(drag_duration_ms or 35) / 1000.0))
                    time.sleep(step_hold)
                else:
                    time.sleep(truncated_gauss_delay(0.035, 0.01, 0.015, 0.065) if use_human else 0.008)
                    step_dt = (
                        max(0.003, min(0.25, float(drag_duration_ms) / 1000.0 / 12.0))
                        if (drag_duration_ms is not None and float(drag_duration_ms) > 0)
                        else 0.005
                    )
                    pts = (
                        generate_bezier_trajectory(pos, (dx, dy))
                        if (use_human and drag_duration_ms is None)
                        else [(x + (dx - x) * s / 12.0, y + (dy - y) * s / 12.0, step_dt) for s in range(1, 13)]
                    )
                    for ix, iy, dt in pts:
                        self.presence.mark_synthetic_event((ix, iy))
                        de = Quartz.CGEventCreateMouseEvent(src, drag_t, (ix, iy), btn)
                        Quartz.CGEventPost(Quartz.kCGHIDEventTap, de)
                        time.sleep(dt)
                self.presence.mark_synthetic_event((dx, dy))
                ev_up = Quartz.CGEventCreateMouseEvent(src, up, (dx, dy), btn)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)
                return

            explicit_hold_s = (
                max(0.01, min(10.0, float(hold_ms) / 1000.0))
                if (hold_ms is not None and float(hold_ms) > 0)
                else None
            )
            n = max(1, int(clicks))
            for idx in range(1, n + 1):
                hold_s = explicit_hold_s if explicit_hold_s is not None else (truncated_gauss_delay(0.052, 0.014, 0.028, 0.095) if use_human else 0.005)
                ev_d = Quartz.CGEventCreateMouseEvent(src, down, pos, btn)
                Quartz.CGEventSetIntegerValueField(ev_d, Quartz.kCGMouseEventClickState, idx)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_d)
                time.sleep(hold_s)
                ev_u = Quartz.CGEventCreateMouseEvent(src, up, pos, btn)
                Quartz.CGEventSetIntegerValueField(ev_u, Quartz.kCGMouseEventClickState, idx)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_u)
                if n > 1 and idx < n:
                    time.sleep(truncated_gauss_delay(0.092, 0.018, 0.055, 0.145) if use_human else 0.032)

        passthrough_cm = hud.synthetic_passthrough_scope() if hud is not None else contextlib.nullcontext()

        pre_win = (
            ax_inspector.get_single_window_bounds(int(target_window_id))
            if (ax_inspector is not None and target_window_id and hasattr(ax_inspector, "get_single_window_bounds"))
            else None
        )
        base_origin = reference_window_origin
        if base_origin is None and pre_win is not None and not pre_win.get("stage_manager_parked"):
            base_origin = (int(pre_win["x"]), int(pre_win["y"]))

        def _compensate_window_shift(new_win: dict[str, Any] | None) -> None:
            nonlocal x, y
            if new_win is not None and base_origin is not None and not new_win.get("stage_manager_parked"):
                dx = float(new_win["x"]) - float(base_origin[0])
                dy = float(new_win["y"]) - float(base_origin[1])
                if abs(dx) >= 1.0 or abs(dy) >= 1.0:
                    x = round(x + dx, 2)
                    y = round(y + dy, 2)
                    self._failsafe(x, y)

        if pre_win is not None and reference_window_origin is not None and not pre_win.get("stage_manager_parked"):
            _compensate_window_shift(pre_win)
            base_origin = (int(pre_win["x"]), int(pre_win["y"]))

        # Tier 2: 若目标点在屏幕上直接露出未被其他窗口遮挡，直接穿透护盾瞬时点击并还原真人鼠标，零调用 activateWithOptions_！
        unoccluded = bool(
            ax_inspector is not None
            and target_window_id
            and ax_inspector.is_window_point_unoccluded(target_window_id, x, y)
        )
        if in_coop_mode:
            need_single_raise = bool(
                ((not unoccluded) or custom_hid_target or (pre_win is not None and pre_win.get("stage_manager_parked")))
                and target_pid
                and (raised_pids is None or int(target_pid) not in raised_pids)
            )
            if need_single_raise:
                if ax_inspector is not None:
                    post_win = ax_inspector.ensure_window_ready_for_physical_click(target_pid, target_window_id, target_app_name)
                    _compensate_window_shift(post_win)
                else:
                    self._ensure_pid_frontmost(target_pid)
                if raised_pids is not None and target_pid:
                    raised_pids.add(int(target_pid))
            with passthrough_cm, self.presence.opportunistic_micro_slice(target_pid=None, activate_app=False):
                _do()
            return "unoccluded_silent_cursor_restored" if unoccluded else "single_raise_cursor_restored"

        if ax_inspector is not None and target_pid and pre_win is not None and pre_win.get("stage_manager_parked"):
            post_win = ax_inspector.ensure_window_ready_for_physical_click(target_pid, target_window_id, target_app_name)
            _compensate_window_shift(post_win)
        else:
            self._ensure_pid_frontmost(target_pid)
        with passthrough_cm:
            _do()
        return "foreground_humanized_bezier" if use_human else "foreground_direct"

    def mouse_button(
        self,
        x: float,
        y: float,
        *,
        down: bool,
        button: str = "left",
        hud: Any = None,
        target_pid: int | None = None,
    ) -> str:
        import contextlib
        import Quartz

        self.presence.require_available()
        op_name = "mouse_down" if down else "mouse_up"
        self.security.check_mutation_allowed(f"{op_name} ({x}, {y})")
        fx, fy = float(x), float(y)
        self._failsafe(fx, fy)
        if target_pid:
            self._ensure_pid_frontmost(target_pid)
        src = self.presence.get_mcp_event_source()
        if button == "right":
            ev_type, btn = (Quartz.kCGEventRightMouseDown if down else Quartz.kCGEventRightMouseUp), Quartz.kCGMouseButtonRight
        else:
            ev_type, btn = (Quartz.kCGEventLeftMouseDown if down else Quartz.kCGEventLeftMouseUp), Quartz.kCGMouseButtonLeft
        passthrough_cm = hud.synthetic_passthrough_scope() if hud is not None else contextlib.nullcontext()
        with passthrough_cm:
            self.presence.mark_synthetic_event((fx, fy))
            if down:
                mv = Quartz.CGEventCreateMouseEvent(src, Quartz.kCGEventMouseMoved, (fx, fy), btn)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, mv)
                time.sleep(0.004)
            ev = Quartz.CGEventCreateMouseEvent(src, ev_type, (fx, fy), btn)
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGMouseEventClickState, 1)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        return "foreground_mouse_down" if down else "foreground_mouse_up"

    def move(self, x: float, y: float, hud: Any = None) -> str:
        import contextlib
        import Quartz

        self.presence.require_available()
        self.security.check_mutation_allowed(f"mouse move ({x}, {y})")
        fx, fy = float(x), float(y)
        self._failsafe(fx, fy)
        src = self.presence.get_mcp_event_source()
        passthrough_cm = hud.synthetic_passthrough_scope() if hud is not None else contextlib.nullcontext()
        with passthrough_cm:
            self.presence.mark_synthetic_event((fx, fy))
            mv = Quartz.CGEventCreateMouseEvent(src, Quartz.kCGEventMouseMoved, (fx, fy), Quartz.kCGMouseButtonLeft)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, mv)
            time.sleep(0.008)
        return "moved"

    def scroll(
        self,
        amount: int = 0,
        at_xy: tuple[float, float] | None = None,
        hud: Any = None,
        *,
        dy_px: int | None = None,
        dx_px: int = 0,
        target_pid: int | None = None,
        force_foreground: bool = False,
    ) -> dict[str, Any]:
        import contextlib
        import Quartz

        self.presence.require_available()
        if dy_px is not None:
            eff_dy_px = int(dy_px)
        elif abs(int(amount)) <= 35:
            eff_dy_px = int(amount) * 84
            if abs(int(amount)) >= 2 and 0 < abs(eff_dy_px) < 160:
                eff_dy_px = 160 if eff_dy_px > 0 else -160
        else:
            eff_dy_px = int(amount)
        eff_dx_px = int(dx_px)
        self.security.check_mutation_allowed(f"scroll dy_px={eff_dy_px} dx_px={eff_dx_px}")

        src = self.presence.get_mcp_event_source()
        unit_pixel = getattr(Quartz, "kCGScrollEventUnitPixel", getattr(Quartz, "kCGScrollEventUnitLine", 0))
        burst = split_scroll_burst_steps(eff_dy_px, eff_dx_px)
        in_coop = self.presence.is_user_active() and (not force_foreground) and (not self.presence.is_visual_exclusive_active())
        passthrough_cm = hud.synthetic_passthrough_scope() if hud is not None else contextlib.nullcontext()

        def _post_burst() -> None:
            if at_xy is not None:
                px, py = float(at_xy[0]), float(at_xy[1])
                self._failsafe(px, py)
                self.presence.mark_synthetic_event((px, py))
                mv = Quartz.CGEventCreateMouseEvent(src, Quartz.kCGEventMouseMoved, (px, py), Quartz.kCGMouseButtonLeft)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, mv)
                time.sleep(0.012)
            for idx, (sy, sx) in enumerate(burst):
                self.presence.require_available()
                if at_xy is not None:
                    self.presence.mark_synthetic_event((float(at_xy[0]), float(at_xy[1])))
                else:
                    self.presence.mark_synthetic_event()
                if sx != 0:
                    ev = Quartz.CGEventCreateScrollWheelEvent(src, unit_pixel, 2, int(sy), int(sx))
                else:
                    ev = Quartz.CGEventCreateScrollWheelEvent(src, unit_pixel, 1, int(sy))
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
                if idx + 1 < len(burst):
                    time.sleep(0.0045)
            if burst:
                time.sleep(0.016)

        with passthrough_cm:
            if not in_coop and target_pid:
                self._ensure_pid_frontmost(target_pid)
            if in_coop and at_xy is not None:
                with self.presence.opportunistic_micro_slice(target_pid=target_pid, activate_app=bool(target_pid and force_foreground)):
                    _post_burst()
            else:
                _post_burst()
        return {"dy_px": eff_dy_px, "dx_px": eff_dx_px, "ticks": len(burst)}

    def hotkey(self, keys: list[str], pid: int | None = None, humanize: bool | None = None) -> None:
        import Quartz

        self.presence.require_available()
        canon_keys = canonicalize_hotkey_tokens(keys)
        self.security.check_hotkey_allowed(canon_keys or keys)
        use_human = self.human_jitter if humanize is None else bool(humanize)
        mod_map = {
            "command": Quartz.kCGEventFlagMaskCommand,
            "shift": Quartz.kCGEventFlagMaskShift,
            "option": Quartz.kCGEventFlagMaskAlternate,
            "control": Quartz.kCGEventFlagMaskControl,
            "fn": Quartz.kCGEventFlagMaskSecondaryFn,
        }
        flags = 0
        for k in canon_keys:
            if k in mod_map:
                flags |= mod_map[k]
        main_keys, implied_shift = resolve_hotkey_codes_and_shift(canon_keys)
        if implied_shift:
            flags |= Quartz.kCGEventFlagMaskShift

        src = self.presence.get_mcp_event_source()
        for idx, kc in enumerate(main_keys):
            hold_s = truncated_gauss_delay(0.044, 0.012, 0.022, 0.082) if use_human else 0.006
            self.presence.mark_synthetic_event()
            down = Quartz.CGEventCreateKeyboardEvent(src, kc, True)
            up = Quartz.CGEventCreateKeyboardEvent(src, kc, False)
            if flags:
                Quartz.CGEventSetFlags(down, flags)
                Quartz.CGEventSetFlags(up, flags)
            if pid and pid > 0 and hasattr(Quartz, "CGEventPostToPid"):
                Quartz.CGEventPostToPid(int(pid), down)
                time.sleep(hold_s)
                Quartz.CGEventPostToPid(int(pid), up)
            else:
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
                time.sleep(hold_s)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)
            if use_human and idx + 1 < len(main_keys):
                time.sleep(truncated_gauss_delay(0.055, 0.016, 0.025, 0.110))

    @staticmethod
    def snapshot_pasteboard(max_derived_blob_bytes: int = 2 * 1024 * 1024) -> list[dict[str, bytes]]:
        try:
            import AppKit

            pb = AppKit.NSPasteboard.generalPasteboard()
            saved: list[dict[str, bytes]] = []
            for item in pb.pasteboardItems() or []:
                types_list = [str(t) for t in (item.types() or [])]
                has_light_alt = any(t not in _HEAVY_DERIVED_PASTEBOARD_TYPES for t in types_list)
                entry: dict[str, bytes] = {}
                for t in types_list:
                    data = item.dataForType_(t)
                    if data is None:
                        continue
                    if has_light_alt and t in _HEAVY_DERIVED_PASTEBOARD_TYPES and int(data.length()) > max_derived_blob_bytes:
                        continue
                    entry[t] = bytes(data)
                cleaned = filter_pasteboard_item_types(entry, max_derived_blob_bytes=max_derived_blob_bytes)
                if cleaned:
                    saved.append(cleaned)
            return saved
        except Exception:
            return []

    @staticmethod
    def restore_pasteboard(saved: list[dict[str, bytes]]) -> None:
        try:
            import AppKit

            pb = AppKit.NSPasteboard.generalPasteboard()
            pb.clearContents()
            if not saved:
                return
            items = []
            for entry in saved:
                it = AppKit.NSPasteboardItem.alloc().init()
                for t, raw in entry.items():
                    ns_data = AppKit.NSData.dataWithBytes_length_(raw, len(raw))
                    it.setData_forType_(ns_data, t)
                items.append(it)
            pb.writeObjects_(items)
        except Exception:
            pass

    def paste_text_with_restore(
        self,
        text: str,
        target_pid: int | None = None,
        humanize: bool | None = None,
        force_hid_clipboard: bool = False,
    ) -> str:
        # 自绘客户端（如微信 4.x / 企业微信 / WPS）不响应后台 CGEventPostToPid Unicode 或定向 Cmd+V，强制走真实焦点 + 系统剪贴板 HID 粘贴！
        if (
            (not force_hid_clipboard)
            and target_pid
            and target_pid > 0
            and (chr(10) not in str(text))
            and (chr(13) not in str(text))
            and len(str(text)) <= 240
        ):
            if self.type_unicode_to_pid_background(int(target_pid), str(text)):
                return "unicode_pid_background_silent"

        settle_after_v = 0.085 if force_hid_clipboard else 0.035

        def _paste(directed_pid: int | None):
            import AppKit

            pb = AppKit.NSPasteboard.generalPasteboard()
            before = pb.changeCount()
            backup = self.snapshot_pasteboard()
            self.presence.require_available()
            if pb.changeCount() != before:
                raise RuntimeError("用户已更新剪贴板，取消粘贴")
            mine = pb.clearContents()
            try:
                if not pb.setString_forType_(str(text), AppKit.NSPasteboardTypeString):
                    raise RuntimeError("写入剪贴板失败")
                mine = pb.changeCount()
                time.sleep(0.010 if force_hid_clipboard else 0.006)
                self.presence.require_available()
                if pb.changeCount() != mine:
                    raise RuntimeError("剪贴板内容已变化，取消粘贴")
                self.hotkey(["command", "v"], pid=directed_pid, humanize=humanize)
                time.sleep(settle_after_v)
            finally:
                if pb.changeCount() == mine:
                    self.restore_pasteboard(backup)

        if force_hid_clipboard:
            self._ensure_pid_frontmost(target_pid)
            time.sleep(0.025)
            _paste(None)
            return "custom_drawn_hid_clipboard_paste_restored"

        if target_pid and target_pid > 0:
            _paste(int(target_pid))
            return "clipboard_paste_pid_background_restored"

        if self.presence.is_user_active():
            with self.presence.opportunistic_micro_slice(target_pid=target_pid, activate_app=bool(target_pid)):
                _paste(None)
            return "clipboard_paste_micro_slice_restored"
        self._ensure_pid_frontmost(target_pid)
        _paste(None)
        return "clipboard_paste_foreground_restored"

    def paste_file_with_restore(self, file_path: Path, target_pid: int | None = None) -> str:
        import AppKit
        import Foundation

        self.security.check_mutation_allowed(f"paste file {file_path.name}")

        def _paste_file(directed_pid: int | None):
            pb = AppKit.NSPasteboard.generalPasteboard()
            before = pb.changeCount()
            backup = self.snapshot_pasteboard()
            self.presence.require_available()
            if pb.changeCount() != before:
                raise RuntimeError("用户已更新剪贴板，取消粘贴")
            mine = pb.clearContents()
            try:
                ns_url = Foundation.NSURL.fileURLWithPath_(str(file_path.resolve()))
                if not pb.writeObjects_([ns_url]):
                    raise RuntimeError("写入剪贴板失败")
                mine = pb.changeCount()
                time.sleep(0.010)
                self.presence.require_available()
                if pb.changeCount() != mine:
                    raise RuntimeError("剪贴板内容已变化，取消粘贴")
                self.hotkey(["command", "v"], pid=directed_pid)
                time.sleep(0.055)
            finally:
                if pb.changeCount() == mine:
                    self.restore_pasteboard(backup)

        if target_pid and target_pid > 0:
            _paste_file(int(target_pid))
            return "file_pasted_pid_background_restored"

        if self.presence.is_user_active():
            with self.presence.opportunistic_micro_slice(target_pid=target_pid, activate_app=bool(target_pid)):
                _paste_file(None)
            return "file_pasted_micro_slice_restored"
        self._ensure_pid_frontmost(target_pid)
        _paste_file(None)
        return "file_pasted_foreground_restored"
