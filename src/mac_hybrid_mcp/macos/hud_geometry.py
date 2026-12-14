from __future__ import annotations

import math
import re
from enum import StrEnum
from typing import Any

class HudVisualState(StrEnum):
    HIDDEN = "hidden"
    EXCLUSIVE = "exclusive"
    BACKGROUND = "background"
    THINKING = "thinking"
    COMPLETED = "completed"
    PAUSED = "paused"
    HANDOFF = "handoff"


_UGLY_ICON_AND_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0000231A-\U00002324"
    "\U00002326-\U000023CD"
    "\U000023CF-\U000023FF"
    "\U000025A0-\U000025FF"
    "\U00002B00-\U00002BFF"
    "\U0000FE00-\U0000FE0F"
    "\U0000200D"
    "]+",
    flags=re.UNICODE,
)

SEMANTIC_AURA_COLORS: dict[str, tuple[float, float, float]] = {
    "exclusive": (0.24, 0.58, 1.00),
    "thinking": (0.34, 0.65, 1.00),
    "handoff": (0.96, 0.66, 0.16),
    "paused": (0.96, 0.66, 0.16),
    "background": (0.20, 0.81, 0.58),
    "completed": (0.20, 0.84, 0.60),
    "hidden": (0.24, 0.58, 1.00),
}


def resolve_aura_semantic_rgb(state: HudVisualState | str) -> tuple[float, float, float]:
    key = str(state or "exclusive").strip().lower()
    return SEMANTIC_AURA_COLORS.get(key, SEMANTIC_AURA_COLORS["exclusive"])


def compute_aura_tier_targets(mode: str, nudge_strength: float = 0.0) -> tuple[float, float]:
    """计算三级四周流光特效的目标双弹簧参数 `(presence_target, boost_target)`：
    - `exited`（完全退出 / 未锁定）：`(0.0, 0.0)`；
    - `takeover`（真人临时接管 / 暂停中）：`(1.0, 0.0)` —— 保持当前基准柔和四周流光强度与范围；
    - `ai_active`（AI 正在接管控制）：`(1.0, 1.0 + 0.18 * nudge)` —— 更强流光亮度 + 更广向内扩散光晕范围；
    - `thinking`（跨步思考轻提示）：`(0.55, 0.0)`。
    """
    key = str(mode or "").strip().lower()
    if key in ("", "exited", "hidden", "unlocked", "completed", "stopped", "none"):
        return (0.0, 0.0)
    if key in ("takeover", "human_takeover", "paused", "handoff"):
        return (1.0, 0.0)
    if key == "thinking":
        return (0.55, 0.0)
    nudge = max(0.0, min(1.0, float(nudge_strength)))
    return (1.0, round(min(1.18, 1.0 + 0.18 * nudge), 4))


def classify_window_bounds_delta(
    prev_bounds: tuple[float, float, float, float] | None,
    new_bounds: tuple[float, float, float, float],
    size_tol: float = 0.5,
    pos_tol: float = 0.1,
) -> str:
    """区分窗口几何变化类型：'unchanged' | 'translate_only'（纯拖拽平移，走 setFrameOrigin_ 零重绘快路径）| 'resize'。"""
    if prev_bounds is None:
        return "resize"
    px, py, pw, ph = [float(v) for v in prev_bounds]
    nx, ny, nw, nh = [float(v) for v in new_bounds]
    same_size = abs(pw - nw) <= float(size_tol) and abs(ph - nh) <= float(size_tol)
    same_pos = abs(px - nx) <= float(pos_tol) and abs(py - ny) <= float(pos_tol)
    if same_size and same_pos:
        return "unchanged"
    if same_size:
        return "translate_only"
    return "resize"


def step_critically_damped_spring(
    pos: float,
    vel: float,
    target: float,
    dt: float,
    omega: float = 22.0,
) -> tuple[float, float]:
    dt_c = max(0.0, min(0.1, float(dt)))
    if dt_c <= 1e-6:
        return float(pos), float(vel)
    w = max(1.0, float(omega))
    dx = float(pos) - float(target)
    if abs(dx) < 1e-4 and abs(vel) < 1e-3:
        return float(target), 0.0
    exp_term = math.exp(-w * dt_c)
    c1 = dx
    c2 = float(vel) + w * dx
    next_pos = float(target) + (c1 + c2 * dt_c) * exp_term
    next_vel = (float(vel) - w * c2 * dt_c) * exp_term
    if abs(next_pos - float(target)) < 1e-4 and abs(next_vel) < 1e-3:
        return float(target), 0.0
    return next_pos, next_vel


def compute_optimal_hud_tick_interval_sec(
    want_visible: bool,
    aura_alpha: float,
    capsule_alpha: float,
    spring_in_motion: bool,
    ripple_active: bool,
    shield_visible: bool = False,
    *,
    manual_paused: bool = False,
    shield_pending: bool = False,
    wake_boost_active: bool = False,
    window_dragging: bool = False,
) -> float | None:
    """Keep active window drags at 120Hz ProMotion and transitions at 60Hz, then let static controls sleep."""
    if window_dragging and (shield_visible or shield_pending or aura_alpha > 0.05):
        return 1.0 / 120.0
    if ripple_active or spring_in_motion or aura_alpha > 0.05 or shield_visible:
        return 1.0 / 60.0
    if wake_boost_active and shield_pending:
        return 1.0 / 60.0
    if aura_alpha > 0.003:
        return 1.0 / 30.0
    if manual_paused:
        return None
    if want_visible or capsule_alpha > 0.008:
        return 1.0 / 30.0
    return 0.25 if shield_pending else None


def compute_notch_safe_capsule_y(
    screen_frame_origin_y: float,
    screen_frame_height: float,
    visible_frame_origin_y: float,
    visible_frame_height: float,
    capsule_height: float = 44.0,
) -> float:
    screen_top = float(screen_frame_origin_y) + float(screen_frame_height)
    visible_top = float(visible_frame_origin_y) + float(visible_frame_height)
    menubar_inset = max(0.0, screen_top - visible_top)
    top_margin = 14.0 if menubar_inset >= 32.0 else 10.0
    return visible_top - float(capsule_height) - top_margin


def convert_quartz_point_to_cocoa(qx: float, qy: float, primary_screen_height: float) -> tuple[float, float]:
    return float(qx), float(primary_screen_height) - float(qy)


def convert_quartz_rect_to_cocoa(
    qx: float,
    qy: float,
    qw: float,
    qh: float,
    primary_screen_height: float,
) -> tuple[float, float, float, float]:
    w = max(0.0, float(qw))
    h = max(0.0, float(qh))
    cx = float(qx)
    cy = float(primary_screen_height) - (float(qy) + h)
    return (cx, cy, w, h)


def compute_window_control_bar_rect(
    cocoa_win_rect: tuple[float, float, float, float],
    visible_screen_rect: tuple[float, float, float, float],
    bar_width: float = 396.0,
    bar_height: float = 58.0,
    outer_gap: float = 10.0,
    bottom_padding: float = 18.0,
) -> tuple[float, float, float, float]:
    wx, wy, ww, wh = [float(v) for v in cocoa_win_rect]
    vx, vy, vw, vh = [float(v) for v in visible_screen_rect]
    eff_w = min(float(bar_width), max(276.0, ww - 16.0))
    eff_h = float(bar_height)
    bx = wx + (ww - eff_w) * 0.5
    bx = max(vx + 8.0, min(vx + vw - eff_w - 8.0, bx))

    below_y = wy - eff_h - float(outer_gap)
    above_y = wy + wh + float(outer_gap)
    if below_y >= (vy + 6.0):
        by = below_y
    elif (above_y + eff_h) <= (vy + vh - 6.0):
        by = above_y
    else:
        by = max(vy + 10.0, min(vy + vh - eff_h - 10.0, wy + float(bottom_padding)))
    return (round(bx, 1), round(by, 1), round(eff_w, 1), round(eff_h, 1))


def compute_embedded_window_dock_rect(
    cocoa_win_rect: tuple[float, float, float, float],
    visible_screen_rect: tuple[float, float, float, float],
    bar_width: float = 336.0,
    bar_height: float = 57.0,
    bottom_inset: float = 20.0,
    side_margin: float = 12.0,
    drag_offset: tuple[float, float] = (0.0, 0.0),
) -> tuple[float, float, float, float]:
    """计算受控窗口内嵌底部居中控制胶囊坐标（与全局独占 1:1 同款 57pt 半圆胶囊）。"""
    wx, wy, ww, wh = [float(v) for v in cocoa_win_rect]
    vx, vy, vw, vh = [float(v) for v in visible_screen_rect]
    margin_x = max(6.0, float(side_margin))
    eff_w = min(float(bar_width), max(220.0, ww - margin_x * 2.0))
    eff_w = min(eff_w, max(160.0, ww - 8.0))
    eff_h = float(bar_height)

    raw_x = wx + (ww - eff_w) * 0.5 + float(drag_offset[0])
    raw_y = wy + float(bottom_inset) + float(drag_offset[1])

    min_x = max(wx + margin_x, vx + 8.0)
    max_x = min(wx + ww - eff_w - margin_x, vx + vw - eff_w - 8.0)
    if min_x <= max_x:
        bx = max(min_x, min(max_x, raw_x))
    else:
        win_min_x = wx + 4.0
        win_max_x = max(win_min_x, wx + ww - eff_w - 4.0)
        bx = max(win_min_x, min(win_max_x, raw_x))

    min_y = max(wy + 12.0, vy + 10.0)
    max_y = min(wy + wh - eff_h - 16.0, vy + vh - eff_h - 10.0)
    if min_y <= max_y:
        by = max(min_y, min(max_y, raw_y))
    else:
        win_min_y = wy + 8.0
        win_max_y = max(win_min_y, wy + wh - eff_h - 8.0)
        by = max(win_min_y, min(win_max_y, raw_y))

    return (round(bx, 1), round(by, 1), round(eff_w, 1), round(eff_h, 1))


def reconcile_space_locked_window_bounds(
    *,
    target_exists: bool,
    target_is_onscreen: bool,
    target_quartz_bounds: tuple[float, float, float, float] | None,
    target_spaces: tuple[int, ...],
    active_space: int,
    display_animating: bool,
    space_switch_cooldown_active: bool,
    prev_cocoa_bounds: tuple[float, float, float, float] | None,
    shield_quartz_bounds: tuple[float, float, float, float] | None,
    shield_bound_space: int,
    primary_screen_height: float,
    display_rects: list[tuple[float, float, float, float]] | None = None,
) -> dict[str, Any]:
    """Keep window-lock overlay co-resident on the target window's Space with zero separation during Space swipes,
    while immediately suspending when Stage Manager parks/swaps out or Cmd+H hides the window on the active Space."""
    if not target_exists or target_quartz_bounds is None:
        return {
            "should_suspend": True,
            "target_space": 0,
            "on_active_space": False,
            "is_space_transitioning": False,
            "freeze_frame": False,
            "cocoa_bounds": None,
            "interactive_on_active_space": False,
        }

    qx, qy, qw, qh = [float(v) for v in target_quartz_bounds]
    clean_spaces = tuple(int(s) for s in target_spaces if int(s) > 0)
    target_space = clean_spaces[0] if clean_spaces else 0

    if not clean_spaces and not target_is_onscreen:
        return {
            "should_suspend": True,
            "target_space": 0,
            "on_active_space": False,
            "is_space_transitioning": False,
            "freeze_frame": False,
            "cocoa_bounds": None,
            "interactive_on_active_space": False,
        }

    on_active_space = (
        True
        if (target_space == 0 or int(active_space) <= 0)
        else (int(active_space) in clean_spaces)
    )

    plane_dx = 0.0
    plane_dy = 0.0
    is_plane_sliding = False
    if (
        prev_cocoa_bounds is not None
        and shield_quartz_bounds is not None
        and (target_space == 0 or int(shield_bound_space) == target_space)
    ):
        prev_cx, prev_cy, _prev_cw, prev_ch = [float(v) for v in prev_cocoa_bounds]
        expected_sh_qx = prev_cx
        expected_sh_qy = float(primary_screen_height) - (prev_cy + prev_ch)
        actual_sh_qx, actual_sh_qy = float(shield_quartz_bounds[0]), float(shield_quartz_bounds[1])
        plane_dx = actual_sh_qx - expected_sh_qx
        plane_dy = actual_sh_qy - expected_sh_qy
        if abs(plane_dx) > 1.5 or abs(plane_dy) > 1.5:
            is_plane_sliding = True

    # v1.2.3: 台前调度（Stage Manager）同 Space 切走或 Cmd+H 隐藏时，SLSCopySpacesForWindows 仍返回 (1,) (on_active_space=True)，
    # 但 kCGWindowIsOnscreen 已变为 False 或窗口已退入左侧缩略栏；此时立即挂起护盾，彻底根治原位置特效残留！
    if on_active_space and (not display_animating) and (not is_plane_sliding):
        from .ax import is_stage_manager_parked_bounds

        is_parked = is_stage_manager_parked_bounds(
            (qx, qy, qw, qh),
            list(display_rects) if display_rects is not None else [],
        )
        if (not target_is_onscreen) or is_parked:
            return {
                "should_suspend": True,
                "target_space": target_space,
                "on_active_space": True,
                "is_space_transitioning": False,
                "freeze_frame": False,
                "cocoa_bounds": None,
                "interactive_on_active_space": False,
            }

    # 当目标窗口已在当前活跃 Space 且稳定在屏（非平面滑动、非屏幕动画）时，不受冷却锁阻断，立即贴合交互与层级重排
    is_space_transitioning = bool(
        display_animating
        or is_plane_sliding
        or (not on_active_space)
        or (space_switch_cooldown_active and not target_is_onscreen)
    )

    local_qx = qx - plane_dx if is_plane_sliding else qx
    local_qy = qy - plane_dy if is_plane_sliding else qy
    computed_cocoa = convert_quartz_rect_to_cocoa(
        local_qx, local_qy, qw, qh, float(primary_screen_height)
    )

    if is_space_transitioning and prev_cocoa_bounds is not None:
        if abs(qw - float(prev_cocoa_bounds[2])) <= 2.0 and abs(qh - float(prev_cocoa_bounds[3])) <= 2.0:
            return {
                "should_suspend": False,
                "target_space": target_space,
                "on_active_space": on_active_space,
                "is_space_transitioning": True,
                "freeze_frame": True,
                "cocoa_bounds": prev_cocoa_bounds,
                "interactive_on_active_space": False,
            }

    if (display_animating or space_switch_cooldown_active) and prev_cocoa_bounds is None and not on_active_space:
        return {
            "should_suspend": True,
            "target_space": target_space,
            "on_active_space": False,
            "is_space_transitioning": True,
            "freeze_frame": True,
            "cocoa_bounds": None,
            "interactive_on_active_space": False,
        }

    return {
        "should_suspend": False,
        "target_space": target_space,
        "on_active_space": on_active_space,
        "is_space_transitioning": is_space_transitioning,
        "freeze_frame": False,
        "cocoa_bounds": computed_cocoa,
        "interactive_on_active_space": bool(on_active_space and not is_space_transitioning),
    }


def sanitize_hud_copy(text: str, max_len: int = 16, fallback: str = "") -> str:
    cleaned = _UGLY_ICON_AND_EMOJI_RE.sub("", str(text or ""))
    cleaned = re.sub(r"[\r\n\t]+", " ", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" \t-:：·•|!！。.")
    if not cleaned:
        return fallback
    if len(cleaned) > max_len:
        return cleaned[: max(1, max_len - 1)].rstrip() + "…"
    return cleaned


def select_screen_index_for_quartz_point(
    qx: float,
    qy: float,
    cocoa_screen_frames: list[tuple[float, float, float, float]],
) -> int:
    if not cocoa_screen_frames:
        return 0
    primary_h = float(cocoa_screen_frames[0][3])
    cx, cy = convert_quartz_point_to_cocoa(qx, qy, primary_h)
    for idx, (sx, sy, sw, sh) in enumerate(cocoa_screen_frames):
        if sx <= cx <= (sx + sw) and sy <= cy <= (sy + sh):
            return idx
    best_idx = 0
    best_dist2 = float("inf")
    for idx, (sx, sy, sw, sh) in enumerate(cocoa_screen_frames):
        clamped_x = min(max(cx, sx), sx + sw)
        clamped_y = min(max(cy, sy), sy + sh)
        d2 = (cx - clamped_x) ** 2 + (cy - clamped_y) ** 2
        if d2 < best_dist2:
            best_dist2 = d2
            best_idx = idx
    return best_idx


def compute_capsule_dodge_alpha(
    cursor_cocoa_xy: tuple[float, float],
    capsule_cocoa_rect: tuple[float, float, float, float],
    interactive: bool,
    feather_pt: float = 24.0,
    min_alpha: float = 0.18,
    option_pressed: bool = False,
) -> float:
    if interactive or option_pressed:
        return 1.0
    mx, my = float(cursor_cocoa_xy[0]), float(cursor_cocoa_xy[1])
    rx, ry, rw, rh = [float(v) for v in capsule_cocoa_rect]
    if rw <= 0 or rh <= 0:
        return 1.0
    dx = 0.0 if (rx <= mx <= rx + rw) else (rx - mx if mx < rx else mx - (rx + rw))
    dy = 0.0 if (ry <= my <= ry + rh) else (ry - my if my < ry else my - (ry + rh))
    dist = math.hypot(dx, dy)
    if dist <= 0.0:
        return float(min_alpha)
    if feather_pt <= 0.0 or dist >= feather_pt:
        return 1.0
    u = dist / feather_pt
    smooth = 0.5 - 0.5 * math.cos(math.pi * u)
    return round(float(min_alpha) + (1.0 - float(min_alpha)) * smooth, 4)


def _normalize_single_locked_window(item: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(item, dict) or not item.get("window_id"):
        return None
    wid = int(item["window_id"])
    if wid <= 0:
        return None
    cxy = item.get("cursor_xy")
    clean_cxy = (
        [round(float(cxy[0]), 1), round(float(cxy[1]), 1)]
        if isinstance(cxy, (list, tuple)) and len(cxy) >= 2
        else None
    )
    raw_bounds = item.get("bounds")
    clean_bounds = (
        [int(raw_bounds[0]), int(raw_bounds[1]), int(raw_bounds[2]), int(raw_bounds[3])]
        if isinstance(raw_bounds, (list, tuple)) and len(raw_bounds) >= 4
        else None
    )
    raw_owners = item.get("owner_sessions")
    clean_owners = sorted(str(s) for s in raw_owners if str(s)) if isinstance(raw_owners, (set, list, tuple)) else []
    return {
        "window_id": wid,
        "pid": int(item.get("pid") or 0),
        "app": sanitize_hud_copy(str(item.get("app") or ""), max_len=14),
        "bounds": clean_bounds,
        "human_takeover": bool(item.get("human_takeover", False)),
        "step_label": sanitize_hud_copy(str(item.get("step_label") or ""), max_len=26),
        "cursor_xy": clean_cxy,
        "in_page_shield": bool(item.get("in_page_shield", False)),
        "owner_sessions": clean_owners,
    }


def build_hud_payload(
    state: HudVisualState | str,
    target: str = "",
    custom_title: str = "",
    custom_subtitle: str = "",
    progress: float = 0.0,
    target_point: tuple[float, float] | None = None,
    public_url: str = "",
    manual_paused: bool = False,
    aura_scale: float = 1.0,
    has_bearer_config: bool = False,
    parallel_tasks: int = 1,
    managed_ai_tabs: int = 0,
    tunnel_provider: str = "",
    locked_window: dict[str, Any] | None = None,
    locked_windows: list[dict[str, Any]] | None = None,
    *,
    takeover_aura: bool = False,
    event_tap_active: bool = False,
) -> dict[str, Any]:
    st = HudVisualState(str(state))
    short_target = sanitize_hud_copy(target, max_len=10)
    clamped_prog = round(max(0.0, min(1.0, float(progress))), 3)
    tp_list = [round(float(target_point[0]), 1), round(float(target_point[1]), 1)] if target_point is not None else None
    p_count = max(1, int(parallel_tasks or 1))
    aura_rgb = [round(c, 3) for c in resolve_aura_semantic_rgb(st)]

    clean_locks: list[dict[str, Any]] = []
    seen_wids: set[int] = set()
    for raw_lw in (locked_windows or []):
        norm = _normalize_single_locked_window(raw_lw)
        if norm and norm["window_id"] not in seen_wids:
            seen_wids.add(norm["window_id"])
            clean_locks.append(norm)
    single_norm = _normalize_single_locked_window(locked_window)
    if single_norm and single_norm["window_id"] not in seen_wids:
        seen_wids.add(single_norm["window_id"])
        clean_locks.append(single_norm)

    primary_lock = clean_locks[-1] if clean_locks else None

    base_meta = {
        "cmd": "state",
        "target_point": tp_list,
        "public_url": str(public_url or ""),
        "manual_paused": bool(manual_paused),
        "aura_scale": round(max(0.0, min(1.0, float(aura_scale))), 3),
        "aura_rgb": aura_rgb,
        "has_bearer_config": bool(has_bearer_config),
        "parallel_tasks": p_count,
        "managed_ai_tabs": max(0, int(managed_ai_tabs or 0)),
        "tunnel_provider": str(tunnel_provider or ""),
        "locked_window": primary_lock,
        "locked_windows": clean_locks,
        "event_tap_active": bool(event_tap_active),
    }

    if st == HudVisualState.HIDDEN:
        return {
            "state": st.value,
            "visible": False,
            "aura": False,
            "aura_mode": "exited",
            "interactive": False,
            "title": "",
            "subtitle": "",
            "actions": [],
            "progress": 0.0,
            **base_meta,
        }

    if st == HudVisualState.EXCLUSIVE:
        title = (
            sanitize_hud_copy(custom_title, max_len=36)
            or sanitize_hud_copy(target, max_len=36)
            or "MacHybridMCP"
        )
        default_sub = f"Agent 正在控制 · {p_count} 路" if p_count >= 2 else "Agent 正在控制"
        subtitle = sanitize_hud_copy(custom_subtitle, max_len=40, fallback=default_sub)
        return {
            "state": st.value,
            "visible": True,
            "aura": True,
            "aura_mode": "ai_active",
            "interactive": True,
            "title": title,
            "subtitle": subtitle,
            "actions": ["接管", "终止任务"],
            "progress": 0.0,
            **base_meta,
        }

    if st == HudVisualState.BACKGROUND:
        if custom_title:
            title = sanitize_hud_copy(custom_title, max_len=16)
        elif len(clean_locks) >= 2:
            title = f"后台 · 已锁定 {len(clean_locks)} 窗"
        elif p_count >= 2:
            title = f"后台 · {p_count} 路并行"
        else:
            title = f"后台 · {short_target}" if short_target else "后台静默运行"
        return {
            "state": st.value,
            "visible": True,
            "aura": False,
            "aura_mode": "exited",
            "interactive": False,
            "title": title,
            "subtitle": sanitize_hud_copy(custom_subtitle, max_len=12),
            "actions": [],
            "progress": 0.0,
            **base_meta,
        }

    if st == HudVisualState.THINKING:
        keep_dim_aura = (float(aura_scale) > 0.05) and (len(clean_locks) == 0)
        return {
            "state": st.value,
            "visible": True,
            "aura": keep_dim_aura,
            "aura_mode": "thinking" if keep_dim_aura else "exited",
            "interactive": False,
            "title": sanitize_hud_copy(custom_title, max_len=12, fallback="思考中"),
            "subtitle": "",
            "actions": [],
            "progress": 0.0,
            **base_meta,
        }

    if st == HudVisualState.COMPLETED:
        return {
            "state": st.value,
            "visible": True,
            "aura": False,
            "aura_mode": "exited",
            "interactive": False,
            "title": sanitize_hud_copy(custom_title, max_len=12, fallback="已完成"),
            "subtitle": "",
            "actions": [],
            "progress": 0.0,
            **base_meta,
        }

    if st == HudVisualState.PAUSED:
        default_title = "已暂停" if manual_paused else ("已接管" if clean_locks else "已让位")
        default_sub = "⌃⌥Space 继续" if manual_paused else "点击继续恢复"
        title = sanitize_hud_copy(custom_title, max_len=14, fallback=default_title)
        subtitle = sanitize_hud_copy(custom_subtitle, max_len=14, fallback=default_sub)
        show_takeover_aura = bool(takeover_aura) and (len(clean_locks) == 0)
        return {
            "state": st.value,
            "visible": True,
            "aura": show_takeover_aura,
            "aura_mode": "takeover" if show_takeover_aura else "exited",
            "interactive": True,
            "title": title,
            "subtitle": subtitle,
            "actions": ["继续", "取消"],
            "progress": clamped_prog,
            **base_meta,
        }

    title = sanitize_hud_copy(custom_title, max_len=14, fallback="请完成验证")
    subtitle = sanitize_hud_copy(custom_subtitle, max_len=12, fallback="暂停截屏")
    handoff_meta = dict(base_meta)
    handoff_meta["aura_scale"] = 0.55 if (float(aura_scale) <= 0.0 or float(aura_scale) >= 0.999) else round(min(1.0, float(aura_scale)), 3)
    handoff_aura = len(clean_locks) == 0
    return {
        "state": st.value,
        "visible": True,
        "aura": handoff_aura,
        "aura_mode": "takeover" if handoff_aura else "exited",
        "interactive": True,
        "title": title,
        "subtitle": subtitle,
        "actions": ["继续", "取消"],
        "progress": clamped_prog,
        **handoff_meta,
    }


def dock_breath(seconds: float) -> float:
    """Window shield and handoff pulse. Short inhale, long exhale."""
    phase = (seconds % 3.2) / 3.2
    u = phase / 0.4 if phase < 0.4 else (1.0 - phase) / 0.6
    return 0.5 - 0.5 * math.cos(math.pi * u)


def smooth_step(u: float) -> float:
    u = max(0.0, min(1.0, u))
    return u * u * (3.0 - 2.0 * u)


def dock_exit_frame(elapsed: float, reduced: bool = False) -> tuple[float, float, float, float]:
    """Return progress of contraction, old text alpha, receipt alpha and final fade."""
    if reduced:
        return 0.0, 1 - smooth_step(elapsed / .08), smooth_step((elapsed - .08) / .10), smooth_step((elapsed - .65) / .12)
    return (
        smooth_step((elapsed - .085) / .225),
        1 - smooth_step(elapsed / .085),
        smooth_step((elapsed - .18) / .13),
        smooth_step((elapsed - .56) / .20),
    )
