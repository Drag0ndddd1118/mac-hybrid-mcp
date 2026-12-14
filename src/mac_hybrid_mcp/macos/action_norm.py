"""桌面动作原语宽容归一化、WebView 像素级滚轮步长换算、跨轮次粘性全局独占判定与异步渲染视觉停稳状态机。"""

from __future__ import annotations

import os
import re
import time
from typing import Any, Callable

import numpy as np

from .ax_discovery import expand_app_query_aliases
from .vision import compute_frame_signature_change_ratio

SUPPORTED_MAC_ACTION_TYPES: tuple[str, ...] = (
    "activate", "activate_app", "focus", "focus_app", "bring_to_front", "launch", "open_app", "switch_app",
    "open_file",
    "click", "left_click", "tap", "mouse_click",
    "double_click", "dblclick", "doubleclick",
    "right_click", "rightclick", "context_click",
    "long_press", "press_and_hold", "hold_click",
    "drag", "mouse_drag", "drag_and_drop",
    "mouse_down", "mousedown", "mouse_up", "mouseup",
    "move", "hover", "mouse_move", "move_to",
    "click_text", "click_ocr", "tap_text", "find_and_click_text",
    "click_ui", "click_element", "tap_ui",
    "click_mark",
    "paste", "set_text", "type", "type_text", "input", "input_text", "write", "fill", "enter_text", "insert_text",
    "paste_file",
    "hotkey", "key", "keypress", "key_press", "press", "press_key", "send_key", "send_keys", "hit",
    "shortcut", "key_combo", "combo",
    "page_down", "pagedown", "pgdn", "page_up", "pageup", "pgup",
    "scroll", "wheel", "mouse_wheel", "swipe", "scroll_down", "scroll_up", "scroll_left", "scroll_right",
    "menu",
    "wait_ms", "sleep", "wait", "delay", "sleep_ms", "pause",
    "wait_for_text", "wait_for_ui", "wait_for_change", "wait_for_render", "wait_for_settle", "wait_settle",
    "assert_text", "forbid_text",
)

# 多窗口 / 内嵌 WebView / 自绘 IM 桌面应用：每一步点击、输入、翻页均要求前台激活，
# 跨轮次思考间隙默认保持全局独占以消除「独占 -> 降级 -> 再抢前台」的状态闪烁。
STICKY_GLOBAL_EXCLUSIVE_APP_TOKENS: tuple[str, ...] = (
    "wechat",
    "微信",
    "xinwechat",
    "com.tencent.xinwechat",
    "wecom",
    "wxwork",
    "enterprise wechat",
    "企业微信",
    "com.tencent.weworkmac",
    "feishu",
    "lark",
    "飞书",
    "com.electron.lark",
    "dingtalk",
    "钉钉",
    "com.alibaba.dingtalkmac",
    "qq",
    "腾讯qq",
    "com.tencent.qq",
)

_ASYNC_NAVIGATION_KEY_TOKENS: frozenset[str] = frozenset(
    {
        "return", "enter", "numpad_enter", "numpadenter", "kpenter",
        "pagedown", "pgdn", "pgdown", "next",
        "pageup", "pgup", "prior",
        "down", "arrowdown", "downarrow",
        "up", "arrowup", "uparrow",
        "home", "end", "space", "spacebar",
    }
)


def is_sticky_global_exclusive_app(app_name: str, bundle_id: str = "") -> bool:
    """判定应用是否属于需要跨轮次持续保持全局独占的多窗口/内嵌 WebView 自绘客户端（如微信、企业微信、飞书、钉钉）。"""
    probe = f"{(app_name or '').strip().lower()} {(bundle_id or '').strip().lower()}".strip()
    if not probe:
        return False
    aliases = expand_app_query_aliases(app_name) if app_name else set()
    extra_env = tuple(
        t.strip().lower()
        for t in os.environ.get("MCP_STICKY_EXCLUSIVE_APPS", "").split(",")
        if t.strip()
    )
    for tok in (*STICKY_GLOBAL_EXCLUSIVE_APP_TOKENS, *extra_env):
        if tok in probe or tok in aliases:
            return True
    return False


def should_hold_sticky_global_exclusive(
    app_name: str,
    *,
    keep_exclusive: bool | None = None,
    hold_exclusive_sec: float | None = None,
    default_sticky_sec: float = 35.0,
) -> tuple[bool, float]:
    """计算当前批次结束时是否应在 LLM 思考间隙继续保持全局独占及保持秒数。"""
    if hold_exclusive_sec is not None:
        dur = max(0.0, min(300.0, float(hold_exclusive_sec)))
        return (dur > 0.0, dur)
    if keep_exclusive is not None:
        if not keep_exclusive:
            return (False, 0.0)
        eff = max(8.0, min(300.0, float(default_sticky_sec or 35.0)))
        return (True, eff)
    base_sec = max(0.0, min(300.0, float(default_sticky_sec)))
    if base_sec > 0.0 and is_sticky_global_exclusive_app(app_name):
        return (True, base_sec)
    return (False, 0.0)


def _extract_xy_from_aliases(a: dict[str, Any]) -> None:
    if "x" in a and "y" in a:
        return
    for key in ("point", "pos", "position", "coordinate", "coordinates", "xy"):
        val = a.get(key)
        if isinstance(val, (list, tuple)) and len(val) >= 2:
            a.setdefault("x", val[0])
            a.setdefault("y", val[1])
            return
        if isinstance(val, dict) and "x" in val and "y" in val:
            a.setdefault("x", val["x"])
            a.setdefault("y", val["y"])
            return


def _extract_drag_endpoints(a: dict[str, Any]) -> bool:
    """提取拖拽起止点 (from_x/start_x/x1 -> x,y; to_x/end_x/x2/to/end -> drag_to=[tx,ty])。返回是否识别出明确终点。"""
    for sx_k, sy_k in (("from_x", "from_y"), ("start_x", "start_y"), ("x1", "y1")):
        if a.get(sx_k) is not None and a.get(sy_k) is not None:
            a.setdefault("x", a[sx_k])
            a.setdefault("y", a[sy_k])
            break
    for sp_k in ("from", "start", "from_point", "start_point"):
        sp = a.get(sp_k)
        if isinstance(sp, (list, tuple)) and len(sp) >= 2:
            a.setdefault("x", sp[0])
            a.setdefault("y", sp[1])
            break
        if isinstance(sp, dict) and "x" in sp and "y" in sp:
            a.setdefault("x", sp["x"])
            a.setdefault("y", sp["y"])
            break
    _extract_xy_from_aliases(a)

    if isinstance(a.get("drag_to"), (list, tuple)) and len(a["drag_to"]) >= 2:
        a["drag_to"] = [float(a["drag_to"][0]), float(a["drag_to"][1])]
        return True
    for ex_k, ey_k in (("to_x", "to_y"), ("end_x", "end_y"), ("x2", "y2"), ("target_x", "target_y")):
        if a.get(ex_k) is not None and a.get(ey_k) is not None:
            a["drag_to"] = [float(a[ex_k]), float(a[ey_k])]
            return True
    for ep_k in ("to", "end", "to_point", "end_point"):
        ep = a.get(ep_k)
        if isinstance(ep, (list, tuple)) and len(ep) >= 2:
            a["drag_to"] = [float(ep[0]), float(ep[1])]
            return True
        if isinstance(ep, dict) and "x" in ep and "y" in ep:
            a["drag_to"] = [float(ep["x"]), float(ep["y"])]
            return True
    return False


def normalize_mac_action(raw: dict[str, Any]) -> dict[str, Any]:
    """将大模型常见的直觉动作与参数同义词无损归一化为内核原语。"""
    if not isinstance(raw, dict):
        return {}
    a = dict(raw)
    raw_t = str(a.get("type") or a.get("action") or a.get("op") or a.get("kind") or "").strip()
    for alias_disc in ("action", "op", "kind"):
        if alias_disc in a and "type" not in raw:
            a.pop(alias_disc, None)
    t = re.sub(r"[\s\-]+", "_", raw_t.lower()).strip("_")

    if not a.get("app") and not a.get("app_name"):
        for app_alias in ("application", "target_app"):
            if a.get(app_alias):
                a["app_name"] = str(a[app_alias]).strip()
                break

    if t not in ("activate", "activate_app", "focus", "focus_app", "bring_to_front", "launch", "open_app", "switch_app", "open_file"):
        if a.get("background") is False or a.get("prefer_background") is False or a.get("allow_background") is False:
            a.setdefault("force_foreground", True)

    if t in ("activate", "activate_app", "focus", "focus_app", "bring_to_front", "launch", "open_app", "switch_app"):
        a["type"] = "activate"
        if not a.get("app") and not a.get("app_name"):
            for k in ("target", "name"):
                if a.get(k):
                    a["app_name"] = str(a[k]).strip()
                    break
        return a

    if t in ("sleep", "wait", "delay", "sleep_ms", "pause", "wait_ms"):
        if t == "wait" and ("text" in a or "any_of" in a) and not any(k in a for k in ("ms", "duration_ms", "seconds", "sec")):
            a["type"] = "wait_for_text"
            return a
        a["type"] = "wait_ms"
        if "ms" not in a:
            if "duration_ms" in a:
                a["ms"] = a["duration_ms"]
            elif "timeout_ms" in a:
                a["ms"] = a["timeout_ms"]
            elif "seconds" in a:
                a["ms"] = float(a["seconds"]) * 1000.0
            elif "sec" in a:
                a["ms"] = float(a["sec"]) * 1000.0
            else:
                a["ms"] = 0
        return a

    if t in ("wait_for_change", "wait_for_render", "wait_for_settle", "wait_settle"):
        a["type"] = "wait_for_change"
        return a

    if t in ("page_down", "pagedown", "pgdn"):
        a["type"] = "hotkey"
        a["keys"] = ["pagedown"]
        return a

    if t in ("page_up", "pageup", "pgup"):
        a["type"] = "hotkey"
        a["keys"] = ["pageup"]
        return a

    if t in (
        "key", "keypress", "key_press", "press", "press_key",
        "send_key", "send_keys", "hit", "shortcut", "key_combo", "combo", "hotkey",
    ):
        a["type"] = "hotkey"
        raw_keys = a.get("keys")
        if raw_keys is None:
            for k_alias in ("shortcut", "combo"):
                if a.get(k_alias) is not None:
                    raw_keys = a.get(k_alias)
                    break
        norm_keys: list[str] = []
        if isinstance(raw_keys, str) and raw_keys.strip():
            s_rk = raw_keys.strip()
            norm_keys = [p.strip() for p in s_rk.split("+") if p.strip()] if ("+" in s_rk and len(s_rk) > 1) else [s_rk]
        elif isinstance(raw_keys, (list, tuple)) and raw_keys:
            for item in raw_keys:
                s = str(item).strip()
                if "+" in s and len(s) > 1:
                    norm_keys.extend(p.strip() for p in s.split("+") if p.strip())
                elif s:
                    norm_keys.append(s)
        else:
            key_field = a.get("key") if "key" in a else a.get("key_name", "")
            if str(key_field or "").strip():
                mods_raw = a.get("modifiers") if "modifiers" in a else a.get("mods", [])
                mods: list[str] = []
                if isinstance(mods_raw, str) and mods_raw.strip():
                    mods = [p.strip() for p in re.split(r"[+,\s]+", mods_raw) if p.strip()]
                elif isinstance(mods_raw, (list, tuple)):
                    for m in mods_raw:
                        ms = str(m).strip()
                        if ms:
                            mods.append(ms)
                k_str = str(key_field).strip()
                k_parts = [p.strip() for p in k_str.split("+") if p.strip()] if ("+" in k_str and len(k_str) > 1) else [k_str]
                norm_keys = [*mods, *k_parts]
        if norm_keys:
            a["keys"] = norm_keys
        return a

    if t in ("click", "left_click", "tap", "mouse_click"):
        a["type"] = "click"
        _extract_xy_from_aliases(a)
        if a.get("hold_ms") is None and a.get("duration_ms") is not None and not a.get("drag_to"):
            a["hold_ms"] = int(float(a["duration_ms"]))
        if a.get("hold_ms"):
            a.setdefault("force_foreground", True)
        return a

    if t in ("long_press", "press_and_hold", "hold_click"):
        a["type"] = "click"
        _extract_xy_from_aliases(a)
        raw_hold = a.get("hold_ms") if a.get("hold_ms") is not None else a.get("duration_ms")
        a["hold_ms"] = max(50, int(float(raw_hold))) if raw_hold is not None else 650
        a.setdefault("force_foreground", True)
        return a

    if t in ("drag", "mouse_drag", "drag_and_drop"):
        a["type"] = "click"
        has_end = _extract_drag_endpoints(a)
        if not has_end and a.get("x") is not None and a.get("y") is not None:
            a["drag_to"] = [float(a["x"]), float(a["y"])]
        if a.get("duration_ms") is not None and a.get("drag_duration_ms") is None:
            a["drag_duration_ms"] = int(float(a["duration_ms"]))
        a.setdefault("force_foreground", True)
        return a

    if t in ("mouse_down", "mousedown"):
        a["type"] = "mouse_down"
        _extract_xy_from_aliases(a)
        a.setdefault("force_foreground", True)
        return a

    if t in ("mouse_up", "mouseup"):
        a["type"] = "mouse_up"
        _extract_xy_from_aliases(a)
        a.setdefault("force_foreground", True)
        return a

    if t in ("double_click", "dblclick", "doubleclick"):
        a["type"] = "click"
        _extract_xy_from_aliases(a)
        a.setdefault("clicks", 2)
        return a

    if t in ("right_click", "rightclick", "context_click"):
        a["type"] = "click"
        _extract_xy_from_aliases(a)
        a["button"] = "right"
        return a

    if t in ("move", "hover", "mouse_move", "move_to"):
        a["type"] = "move"
        _extract_xy_from_aliases(a)
        return a

    if t in ("click_text", "click_ocr", "tap_text", "find_and_click_text"):
        a["type"] = "click_text"
        if "text" not in a:
            for k in ("label", "query", "title", "value"):
                if k in a:
                    a["text"] = str(a[k])
                    break
        return a

    if t in ("click_ui", "click_element", "tap_ui"):
        a["type"] = "click_ui"
        if "title" not in a:
            for k in ("text", "label", "name"):
                if k in a:
                    a["title"] = str(a[k])
                    break
        return a

    if t in ("paste", "set_text", "type", "type_text", "input", "input_text", "write", "fill", "enter_text", "insert_text"):
        a["type"] = "set_text" if t == "set_text" else "paste"
        if "text" not in a:
            for k in ("value", "content", "input"):
                if k in a:
                    a["text"] = str(a[k])
                    break
        return a

    if t == "swipe" and any(k in a for k in ("to_x", "end_x", "x2", "to", "end", "drag_to", "to_point", "end_point")):
        a["type"] = "click"
        _extract_drag_endpoints(a)
        if a.get("duration_ms") is not None and a.get("drag_duration_ms") is None:
            a["drag_duration_ms"] = int(float(a["duration_ms"]))
        a.setdefault("force_foreground", True)
        return a

    if t in ("scroll", "wheel", "mouse_wheel", "swipe", "scroll_down", "scroll_up", "scroll_left", "scroll_right"):
        a["type"] = "scroll"
        _extract_xy_from_aliases(a)
        if t.startswith("scroll_") and "direction" not in a:
            a["direction"] = t.split("_", 1)[1]
        return a

    if t:
        a["type"] = t
    return a


def resolve_scroll_pixel_deltas(action: dict[str, Any], default_notch_px: int = 84) -> tuple[int, int]:
    """将各种滚轮参数（amount / dy / delta_y / pixels / lines / direction）统一换算为 Quartz 像素级 (dy_px, dx_px)。
    Quartz 约定：dy_px < 0 为向下滚动（浏览下方更多内容），dy_px > 0 为向上滚动；dx_px < 0 向右，dx_px > 0 向左。
    """
    direction = str(action.get("direction") or "").strip().lower()

    explicit_py = None
    for pk in ("pixel_y", "pixels_y", "pixels"):
        if action.get(pk) is not None:
            explicit_py = float(action[pk])
            break

    explicit_px = None
    for pkx in ("pixel_x", "pixels_x"):
        if action.get(pkx) is not None:
            explicit_px = float(action[pkx])
            break

    raw_y: float | None = None
    for yk in ("dy", "delta_y", "scroll_y", "amount", "lines", "notches", "clicks", "steps", "distance"):
        if action.get(yk) is not None:
            raw_y = float(action[yk])
            break

    raw_x: float | None = None
    for xk in ("dx", "delta_x", "scroll_x"):
        if action.get(xk) is not None:
            raw_x = float(action[xk])
            break

    def _to_px(val: float | None, is_explicit_px: float | None) -> int:
        if is_explicit_px is not None:
            return int(round(is_explicit_px))
        if val is None or val == 0.0:
            return 0
        if abs(val) <= 35.0:
            scaled = int(round(val * float(default_notch_px)))
            if abs(val) >= 2.0 and abs(scaled) < 160:
                scaled = 160 if scaled > 0 else -160
            return scaled
        return int(round(val))

    dy_px = _to_px(raw_y, explicit_py)
    dx_px = _to_px(raw_x, explicit_px)

    default_step_px = 520
    if direction in ("down", "bottom", "next", "向下", "下"):
        mag = abs(dy_px) if dy_px != 0 else (abs(dx_px) if (explicit_py is not None and dx_px != 0) else default_step_px)
        dy_px = -mag
    elif direction in ("up", "top", "prev", "previous", "向上", "上"):
        mag = abs(dy_px) if dy_px != 0 else default_step_px
        dy_px = mag
    elif direction in ("right", "向右", "右"):
        mag = abs(dx_px) if dx_px != 0 else (abs(dy_px) if dy_px != 0 else default_step_px)
        dx_px = -mag
        if raw_y is None and explicit_py is None:
            dy_px = 0
    elif direction in ("left", "向左", "左"):
        mag = abs(dx_px) if dx_px != 0 else (abs(dy_px) if dy_px != 0 else default_step_px)
        dx_px = mag
        if raw_y is None and explicit_py is None:
            dy_px = 0
    elif dy_px == 0 and dx_px == 0:
        # 未指定任何方向或数值时，默认向下滚动约半屏（520px）以贴合「向下翻看列表」直觉
        dy_px = -default_step_px

    dy_px = max(-4800, min(4800, int(dy_px)))
    dx_px = max(-4800, min(4800, int(dx_px)))
    return dy_px, dx_px


def split_scroll_burst_steps(dy_px: int, dx_px: int = 0) -> list[tuple[int, int]]:
    """将总像素滚动量拆分为 4~10 帧平滑连续滚轮脉冲，确保 WKWebView / Chromium / 微信内嵌网页可靠响应且总和精确恒等。"""
    max_mag = max(abs(int(dy_px)), abs(int(dx_px)))
    if max_mag == 0:
        return []
    steps = max(4, min(10, (max_mag + 69) // 70))
    out: list[tuple[int, int]] = []
    rem_y = int(dy_px)
    rem_x = int(dx_px)
    for idx in range(steps):
        left = steps - idx
        sy = int(round(rem_y / left)) if left > 1 else rem_y
        sx = int(round(rem_x / left)) if left > 1 else rem_x
        rem_y -= sy
        rem_x -= sx
        if sy != 0 or sx != 0:
            out.append((sy, sx))
    return out


def action_triggers_async_render(action: dict[str, Any]) -> int:
    """返回该动作建议的异步视觉停稳预算毫秒数（0 代表无需额外异步等待）。"""
    t = str(action.get("type") or "").strip().lower()
    if t in ("click", "click_text", "click_ui", "click_mark"):
        return 1350
    if t == "scroll":
        return 420
    if t == "hotkey":
        keys = [re.sub(r"[\s_\-]+", "", str(k).strip().lower()) for k in (action.get("keys") or [])]
        if any(k in ("return", "enter", "numpadenter", "kpenter") for k in keys):
            return 1350
        if any(k in _ASYNC_NAVIGATION_KEY_TOKENS for k in keys):
            return 420
    if t in ("paste", "set_text") and (action.get("submit") or action.get("press_enter")):
        return 1350
    return 0


def wait_for_window_visual_settle(
    poll_signature_fn: Callable[[], np.ndarray | None],
    baseline_sig: np.ndarray | None = None,
    *,
    max_wait_ms: int = 1350,
    poll_ms: int = 40,
    min_change_ratio: float = 0.012,
    stable_delta_ratio: float = 0.003,
    already_changed: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """两阶段异步渲染视觉停稳检测（纯函数可单测）：
    1. Stage A：等待窗口相对点击/回车前基线出现 >= 1.2% 的实质内容区刷新（过滤掉仅按钮高亮/光标闪烁而列表尚未刷出的假停稳）；
    2. Stage B：检测到实质刷新后，继续采样直至相邻两帧差异 <= 0.3%，确保异步列表完整渲染落地。
    若环境不支持采样（如单测 mock 返回 None），立即 0ms 退出。
    """
    budget_s = max(0.0, min(8.0, float(max_wait_ms) / 1000.0))
    step_s = max(0.01, min(0.25, float(poll_ms) / 1000.0))
    if budget_s <= 0.0:
        return {"waited_ms": 0.0, "polls": 0, "changed": already_changed, "settled": True}

    t0 = clock_fn()
    deadline = t0 + budget_s
    base = baseline_sig
    if base is None:
        base = poll_signature_fn()
        if base is None:
            return {"waited_ms": 0.0, "polls": 1, "changed": False, "settled": True}

    saw_change = bool(already_changed)
    prev_sig = base
    polls = 0

    while clock_fn() < deadline:
        sleep_fn(step_s)
        polls += 1
        cur_sig = poll_signature_fn()
        if cur_sig is None:
            return {
                "waited_ms": round((clock_fn() - t0) * 1000.0, 1),
                "polls": polls,
                "changed": saw_change,
                "settled": True,
            }
        vs_base = compute_frame_signature_change_ratio(base, cur_sig)
        step_delta = compute_frame_signature_change_ratio(prev_sig, cur_sig)
        if not saw_change and vs_base >= min_change_ratio:
            saw_change = True
            prev_sig = cur_sig
            # 刚看到第一帧异步跳变，至少再观察一帧确认停稳
            continue
        if saw_change and 0.0 <= step_delta <= stable_delta_ratio:
            return {
                "waited_ms": round((clock_fn() - t0) * 1000.0, 1),
                "polls": polls,
                "changed": True,
                "settled": True,
                "change_ratio": round(max(0.0, vs_base), 4),
            }
        prev_sig = cur_sig

    return {
        "waited_ms": round((clock_fn() - t0) * 1000.0, 1),
        "polls": polls,
        "changed": saw_change,
        "settled": False,
    }
