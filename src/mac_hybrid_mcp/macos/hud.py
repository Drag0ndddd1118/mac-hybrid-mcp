from __future__ import annotations

import atexit
import contextlib
import json
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from ..session_mux import normalize_session_token, resolve_effective_session_id
from .hud_geometry import (
    HudVisualState,
    SEMANTIC_AURA_COLORS,
    _UGLY_ICON_AND_EMOJI_RE,
    _normalize_single_locked_window,
    build_hud_payload,
    classify_window_bounds_delta,
    compute_aura_tier_targets,
    compute_capsule_dodge_alpha,
    compute_embedded_window_dock_rect,
    compute_notch_safe_capsule_y,
    compute_optimal_hud_tick_interval_sec,
    compute_window_control_bar_rect,
    convert_quartz_point_to_cocoa,
    convert_quartz_rect_to_cocoa,
    dock_breath,
    dock_exit_frame,
    reconcile_space_locked_window_bounds,
    resolve_aura_semantic_rgb,
    sanitize_hud_copy,
    select_screen_index_for_quartz_point,
    smooth_step,
    step_critically_damped_spring,
)

__all__ = [
    "HudController",
    "HudVisualState",
    "SEMANTIC_AURA_COLORS",
    "_UGLY_ICON_AND_EMOJI_RE",
    "_normalize_single_locked_window",
    "build_hud_payload",
    "classify_window_bounds_delta",
    "compute_aura_tier_targets",
    "compute_capsule_dodge_alpha",
    "compute_embedded_window_dock_rect",
    "compute_notch_safe_capsule_y",
    "compute_optimal_hud_tick_interval_sec",
    "compute_window_control_bar_rect",
    "convert_quartz_point_to_cocoa",
    "convert_quartz_rect_to_cocoa",
    "dock_breath",
    "dock_exit_frame",
    "reconcile_space_locked_window_bounds",
    "resolve_aura_semantic_rgb",
    "sanitize_hud_copy",
    "select_screen_index_for_quartz_point",
    "smooth_step",
    "step_critically_damped_spring",
]

class HudController:
    """管理 macOS 原生 hud_worker 渲染子进程与多受控窗口滑动租约护盾表（支持多 Agent 会话引用计数）。"""

    def __init__(
        self,
        enabled: bool = True,
        thinking_hold_sec: float = 12.0,
        window_lock_lease_sec: float = 45.0,
        completion_flash_sec: float = 0.85,
        public_url: str = "",
        has_bearer_config: bool = False,
        tunnel_provider: str = "",
        on_toggle_pause: Callable[[], None] | None = None,
        on_window_takeover_changed: Callable[[bool, int | None], None] | None = None,
        on_window_lease_expired: Callable[[int], None] | None = None,
        on_copy_bearer_config: Callable[[], None] | None = None,
        on_cleanup_ai_tabs: Callable[[], None] | None = None,
        on_reconnect_tunnel: Callable[[], None] | None = None,
        managed_tabs_count_fn: Callable[[], int] | None = None,
        on_worker_pid_changed: Callable[[int | None], None] | None = None,
        is_full_lock_active_fn: Callable[[], bool] | None = None,
        is_event_tap_active_fn: Callable[[], bool] | None = None,
        on_cancel_task: Callable[[], None] | None = None,
        on_dock_rect_changed: Callable[[list[float] | None], None] | None = None,
    ):
        self.enabled = bool(enabled)
        self.thinking_hold_sec = max(0.05, float(thinking_hold_sec))
        self.window_lock_lease_sec = max(0.2, float(window_lock_lease_sec))
        self.completion_flash_sec = max(0.05, float(completion_flash_sec))
        self.public_url = str(public_url or "")
        self.has_bearer_config = bool(has_bearer_config)
        self.tunnel_provider = str(tunnel_provider or "")
        self.on_toggle_pause = on_toggle_pause
        self.on_window_takeover_changed = on_window_takeover_changed
        self.on_window_lease_expired = on_window_lease_expired
        self.on_copy_bearer_config = on_copy_bearer_config
        self.on_cleanup_ai_tabs = on_cleanup_ai_tabs
        self.on_reconnect_tunnel = on_reconnect_tunnel
        self.managed_tabs_count_fn = managed_tabs_count_fn
        self.on_worker_pid_changed = on_worker_pid_changed
        self.is_full_lock_active_fn = is_full_lock_active_fn
        self.is_event_tap_active_fn = is_event_tap_active_fn
        self.on_cancel_task = on_cancel_task
        self.on_dock_rect_changed = on_dock_rect_changed
        self.on_controls_visible = None

        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._last_spawn_attempt_mono: float = -10.0
        self._respawn_count: int = 0
        self._target_point: tuple[float, float] | None = None
        self._manual_paused: bool = False
        self._stopped = False
        self._last_was_exclusive: bool = False
        # wid -> dict with window_id, pid, app, bounds, human_takeover, step_label, cursor_xy, active_refs, expires_mono, owner_sessions
        self._locked_windows: dict[int, dict[str, Any]] = {}
        self._last_focused_wid: int | None = None
        self._lease_reaper_timer: threading.Timer | None = None
        self._last_payload: dict[str, Any] = build_hud_payload(
            HudVisualState.HIDDEN,
            public_url=self.public_url,
            has_bearer_config=self.has_bearer_config,
            tunnel_provider=self.tunnel_provider,
        )
        self._last_ripple: dict[str, float] | None = None
        self._active_depth = 0
        self._scope_seq = 0
        self._active_scopes: dict[int, tuple[str, str, bool]] = {}
        self._lifecycle_timer: threading.Timer | None = None

        self._takeover_wid_queue: list[int] = []
        self._release_wid_queue: list[int] = []
        self._resume_event = threading.Event()
        self._cancel_event = threading.Event()
        atexit.register(self.shutdown)

    @property
    def last_payload(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._last_payload)

    @property
    def last_ripple(self) -> dict[str, float] | None:
        with self._lock:
            return dict(self._last_ripple) if self._last_ripple is not None else None

    @staticmethod
    def _export_locked_window_entry(v: dict[str, Any]) -> dict[str, Any]:
        out = dict(v)
        raw_owners = out.get("owner_sessions")
        if isinstance(raw_owners, (set, list, tuple)):
            out["owner_sessions"] = sorted(str(s) for s in raw_owners if str(s))
        else:
            out["owner_sessions"] = []
        return out

    @property
    def locked_windows(self) -> list[dict[str, Any]]:
        with self._lock:
            self._prune_expired_window_locks_locked()
            return [self._export_locked_window_entry(v) for v in self._locked_windows.values()]

    def has_locked_window(self) -> bool:
        with self._lock:
            self._prune_expired_window_locks_locked()
            return bool(self._locked_windows)

    @property
    def worker_pid(self) -> int | None:
        with self._lock:
            return int(self._proc.pid) if (self._proc is not None and self._proc.poll() is None) else None

    @property
    def worker_respawn_count(self) -> int:
        with self._lock:
            return self._respawn_count

    def active_parallel_count(self) -> int:
        with self._lock:
            return max(1, len(self._active_scopes))

    def _current_managed_tabs_count(self) -> int:
        fn = self.managed_tabs_count_fn
        if fn is None:
            return 0
        try:
            return max(0, int(fn()))
        except Exception:
            return 0

    def _prune_expired_window_locks_locked(self) -> list[int]:
        now = time.monotonic()
        expired: list[int] = []
        for wid, entry in list(self._locked_windows.items()):
            if int(entry.get("active_refs", 0)) > 0:
                continue
            if bool(entry.get("human_takeover", False)):
                continue
            if now >= float(entry.get("expires_mono", 0.0)):
                self._locked_windows.pop(wid, None)
                expired.append(wid)
        for wid in expired:
            if self._last_focused_wid == wid:
                self._last_focused_wid = next(iter(self._locked_windows), None)
            cb_exp = self.on_window_lease_expired
            if cb_exp is not None:
                with contextlib.suppress(Exception):
                    cb_exp(wid)
        return expired

    def _arm_lease_reaper_locked(self) -> None:
        if self._lease_reaper_timer is not None:
            self._lease_reaper_timer.cancel()
            self._lease_reaper_timer = None
        now = time.monotonic()
        deadlines = [
            float(v["expires_mono"]) - now
            for v in self._locked_windows.values()
            if int(v.get("active_refs", 0)) <= 0 and not bool(v.get("human_takeover", False))
        ]
        if not deadlines:
            return
        wait_s = max(0.08, min(deadlines) + 0.03)
        t = threading.Timer(wait_s, self._on_lease_reaper_fire)
        t.daemon = True
        self._lease_reaper_timer = t
        t.start()

    def _on_lease_reaper_fire(self) -> None:
        with self._lock:
            expired = self._prune_expired_window_locks_locked()
            self._arm_lease_reaper_locked()
            if expired:
                if not self._locked_windows and self._active_depth == 0 and not self._manual_paused and not self._is_full_lock_active():
                    self.update(HudVisualState.HIDDEN, cancel_timers=False)
                else:
                    self._sync_locked_windows_frame_locked()

    def _sync_locked_windows_frame_locked(self) -> None:
        cur_st = str(self._last_payload.get("state") or HudVisualState.BACKGROUND.value)
        if cur_st == HudVisualState.HIDDEN.value and self._locked_windows:
            cur_st = HudVisualState.BACKGROUND.value
        elif not self._locked_windows and cur_st == HudVisualState.BACKGROUND.value and self._active_depth == 0 and not self._manual_paused and not self._is_full_lock_active():
            cur_st = HudVisualState.HIDDEN.value
        self.update(
            cur_st,
            custom_title=self._last_payload.get("title", ""),
            custom_subtitle=self._last_payload.get("subtitle", ""),
            progress=self._last_payload.get("progress", 0.0),
            aura_scale=self._last_payload.get("aura_scale", 1.0),
            cancel_timers=False,
        )

    def _send_worker_frame_locked(self, frame: dict[str, Any]) -> None:
        if not self.enabled:
            return
        had_proc = self._proc is not None and self._proc.poll() is None
        if not self._ensure_worker_locked() or not self._proc or not self._proc.stdin:
            return
        try:
            if (not had_proc) and frame.get("cmd") in ("ripple", "passthrough", "shield_bump"):
                self._proc.stdin.write(json.dumps(self._last_payload, ensure_ascii=False) + "\n")
            self._proc.stdin.write(json.dumps(frame, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()
        except Exception:
            self._proc = None

    def lock_window(
        self,
        window_id: int | None,
        pid: int | None = None,
        app: str = "",
        bounds: tuple[int, int, int, int] | list[int] | None = None,
        step_label: str = "",
        cursor_xy: tuple[float, float] | None = None,
        human_takeover: bool | None = None,
        hold_lease_sec: float | None = None,
        presence: Any = None,
        in_page_shield: bool | None = None,
        session_id: str = "",
    ) -> dict[str, Any] | None:
        """将目标窗口加入多窗口防打架锁定表，并登记所属 Agent 会话引用计数（防止并行对话误解锁对方受控窗口）。"""
        if not window_id or int(window_id) <= 0:
            return None
        wid = int(window_id)
        eff_sid = resolve_effective_session_id(session_id)
        lease = self.window_lock_lease_sec if hold_lease_sec is None else max(0.1, float(hold_lease_sec))
        with self._lock:
            self._prune_expired_window_locks_locked()
            prev = self._locked_windows.get(wid)
            eff_takeover = (bool(prev.get("human_takeover", False)) if prev else False) if human_takeover is None else bool(human_takeover)
            owners: set[str] = set(prev.get("owner_sessions") or set()) if prev else set()
            owners.add(eff_sid)
            entry = {
                "window_id": wid,
                "pid": int(pid or (prev["pid"] if prev else 0)),
                "app": str(app or (prev["app"] if prev else "")),
                "bounds": list(bounds[:4]) if (bounds and len(bounds) >= 4) else (prev.get("bounds") if prev else None),
                "human_takeover": eff_takeover,
                "step_label": str(step_label or (prev.get("step_label") if prev else "Agent 正在控制")),
                "cursor_xy": [float(cursor_xy[0]), float(cursor_xy[1])] if cursor_xy is not None else (prev.get("cursor_xy") if prev else None),
                "in_page_shield": (bool(prev.get("in_page_shield", False)) if prev else False) if in_page_shield is None else bool(in_page_shield),
                "active_refs": int(prev.get("active_refs", 0)) if prev else 0,
                "expires_mono": max(float(prev.get("expires_mono", 0.0)) if prev else 0.0, time.monotonic() + lease),
                "owner_sessions": owners,
            }
            self._locked_windows[wid] = entry
            self._last_focused_wid = wid
            if presence is not None:
                try:
                    presence.register_controlled_window(wid, entry["pid"], entry["app"], session_id=eff_sid)
                except TypeError:
                    presence.register_controlled_window(wid, entry["pid"], entry["app"])
            self._arm_lease_reaper_locked()
            self._sync_locked_windows_frame_locked()
            return self._export_locked_window_entry(entry)

    def update_window_step(
        self,
        step_label: str = "",
        cursor_xy: tuple[float, float] | None = None,
        window_id: int | None = None,
    ) -> None:
        clean_step = sanitize_hud_copy(str(step_label or ""), max_len=40)
        with self._lock:
            wid = int(window_id) if window_id else self._last_focused_wid
            if wid and wid in self._locked_windows:
                entry = self._locked_windows[wid]
                if step_label:
                    entry["step_label"] = str(step_label)
                if cursor_xy is not None:
                    entry["cursor_xy"] = [round(float(cursor_xy[0]), 1), round(float(cursor_xy[1]), 1)]
                entry["expires_mono"] = max(float(entry.get("expires_mono", 0.0)), time.monotonic() + self.window_lock_lease_sec)
                self._arm_lease_reaper_locked()
                self._sync_locked_windows_frame_locked()
            if clean_step and (self._last_payload.get("state") == HudVisualState.EXCLUSIVE.value or self._is_full_lock_active()):
                if not self._manual_paused and not self._stopped:
                    self._last_payload = dict(self._last_payload)
                    self._last_payload["subtitle"] = clean_step
                    if self.enabled and self._ensure_worker_locked():
                        self._send_worker_frame_locked(self._last_payload)

    def set_window_takeover(self, takeover: bool, window_id: int | None = None) -> None:
        with self._lock:
            if window_id is not None and int(window_id) not in self._locked_windows:
                return
            if window_id is not None:
                self._locked_windows[int(window_id)]["human_takeover"] = bool(takeover)
                if not takeover:
                    self._locked_windows[int(window_id)]["expires_mono"] = time.monotonic() + self.window_lock_lease_sec
            else:
                for entry in self._locked_windows.values():
                    entry["human_takeover"] = bool(takeover)
                    if not takeover:
                        entry["expires_mono"] = time.monotonic() + self.window_lock_lease_sec
            self._arm_lease_reaper_locked()
            self._sync_locked_windows_frame_locked()

    def unlock_session_windows(self, session_id: str = "", window_id: int | None = None) -> list[int]:
        """仅释放指定会话持有的窗口锁引用；若另一并行会话仍持有同一窗口，则保留该窗口护盾不打架。"""
        eff_sid = normalize_session_token(session_id or resolve_effective_session_id(), fallback="local")
        unlocked: list[int] = []
        with self._lock:
            cand_wids = [int(window_id)] if (window_id is not None and int(window_id) > 0) else list(self._locked_windows.keys())
            for wid in cand_wids:
                entry = self._locked_windows.get(wid)
                if entry is None:
                    continue
                owners: set[str] = set(entry.get("owner_sessions") or set())
                if not owners or eff_sid in owners:
                    owners.discard(eff_sid)
                    entry["owner_sessions"] = owners
                    if not owners:
                        self._locked_windows.pop(wid, None)
                        unlocked.append(wid)
                        if self._last_focused_wid == wid:
                            self._last_focused_wid = next(iter(self._locked_windows), None)
            if unlocked:
                self._arm_lease_reaper_locked()
                self._sync_locked_windows_frame_locked()
        return unlocked

    def unlock_window(self, window_id: int | None = None) -> None:
        with self._lock:
            if window_id is None:
                self._locked_windows.clear()
                self._last_focused_wid = None
            else:
                self._locked_windows.pop(int(window_id), None)
                if self._last_focused_wid == int(window_id):
                    self._last_focused_wid = next(iter(self._locked_windows), None)
            self._arm_lease_reaper_locked()
            self._sync_locked_windows_frame_locked()

    def unlock_all_windows(self) -> None:
        self.unlock_window(None)

    @contextlib.contextmanager
    def window_lock_scope(
        self,
        window_id: int | None,
        pid: int | None = None,
        app: str = "",
        bounds: tuple[int, int, int, int] | list[int] | None = None,
        step_label: str = "",
        presence: Any = None,
        hold_after_sec: float | None = None,
        session_id: str = "",
    ):
        wid = int(window_id) if (window_id and int(window_id) > 0) else None
        eff_sid = resolve_effective_session_id(session_id)
        lease_after = self.window_lock_lease_sec if hold_after_sec is None else max(0.0, float(hold_after_sec))
        if wid:
            with self._lock:
                self.lock_window(
                    window_id=wid,
                    pid=pid,
                    app=app,
                    bounds=bounds,
                    step_label=step_label,
                    hold_lease_sec=max(lease_after, 30.0),
                    presence=presence,
                    session_id=eff_sid,
                )
                if wid in self._locked_windows:
                    self._locked_windows[wid]["active_refs"] = int(self._locked_windows[wid].get("active_refs", 0)) + 1
        try:
            yield
        finally:
            if wid:
                with self._lock:
                    entry = self._locked_windows.get(wid)
                    if entry is not None:
                        entry["active_refs"] = max(0, int(entry.get("active_refs", 1)) - 1)
                        if lease_after <= 0.05 and entry["active_refs"] == 0 and not entry.get("human_takeover"):
                            removed = self.unlock_session_windows(eff_sid, window_id=wid)
                            if removed and presence is not None:
                                try:
                                    presence.unregister_session_windows(eff_sid, window_id=wid)
                                except AttributeError:
                                    presence.unregister_controlled_window(wid)
                        else:
                            entry["expires_mono"] = max(float(entry.get("expires_mono", 0.0)), time.monotonic() + lease_after)
                            entry["step_label"] = "Agent 正在控制 · 思考下一步"
                    self._arm_lease_reaper_locked()
                    self._sync_locked_windows_frame_locked()

    @contextlib.contextmanager
    def synthetic_passthrough_scope(self):
        with self._lock:
            active_lock = bool(
                self.enabled
                and any(not v.get("human_takeover") for v in self._locked_windows.values())
            )
            if active_lock:
                self._send_worker_frame_locked({"cmd": "passthrough", "enabled": True})
        if active_lock:
            time.sleep(0.008)
        try:
            yield
        finally:
            if active_lock:
                with self._lock:
                    self._send_worker_frame_locked({"cmd": "passthrough", "enabled": False})

    def set_target_point(self, pt: tuple[float, float] | None) -> None:
        with self._lock:
            self._target_point = (float(pt[0]), float(pt[1])) if pt is not None else None
            tp_list = [round(self._target_point[0], 1), round(self._target_point[1], 1)] if self._target_point is not None else None
            self._last_payload["target_point"] = tp_list
            if self._last_focused_wid and self._last_focused_wid in self._locked_windows and tp_list is not None:
                self._locked_windows[self._last_focused_wid]["cursor_xy"] = tp_list
            if self._last_payload.get("visible") or self._locked_windows:
                self._sync_locked_windows_frame_locked()

    def pulse_window_shield(self, window_id: int | None = None) -> dict[str, Any]:
        frame = {
            "cmd": "shield_bump",
            "window_id": int(window_id or 0),
            "ts": round(time.monotonic(), 4),
        }
        with self._lock:
            if not self.enabled:
                return frame
            self._send_worker_frame_locked(frame)
        return frame

    def emit_click_ripple(self, x: float, y: float) -> dict[str, Any]:
        frame = {
            "cmd": "ripple",
            "x": round(float(x), 1),
            "y": round(float(y), 1),
            "ts": round(time.monotonic(), 4),
        }
        with self._lock:
            self._target_point = (float(x), float(y))
            self._last_payload["target_point"] = [frame["x"], frame["y"]]
            if self._last_focused_wid and self._last_focused_wid in self._locked_windows:
                self._locked_windows[self._last_focused_wid]["cursor_xy"] = [frame["x"], frame["y"]]
            if not self.enabled:
                return frame
            self._last_ripple = {"x": frame["x"], "y": frame["y"], "ts": frame["ts"]}
            self._send_worker_frame_locked(frame)
        return frame

    def set_public_url(self, url: str) -> None:
        with self._lock:
            self.public_url = str(url or "")
            self._last_payload["public_url"] = self.public_url
            self._send_worker_frame_locked(self._last_payload)

    def set_manual_paused_flag(self, paused: bool) -> None:
        with self._lock:
            self._manual_paused = bool(paused)
            if paused:
                self._resume_event.clear()
                self._release_wid_queue.clear()
            else:
                if self._stopped:
                    self.clear_action_signals()
                self._stopped = False

    def show_stopped(self) -> None:
        with self._lock:
            self._manual_paused = self._stopped = True
            self._last_was_exclusive = False
            self._locked_windows.clear()
            self._last_focused_wid = None
            self._arm_lease_reaper_locked()
            self.update(HudVisualState.HIDDEN)

    def clear_action_signals(self) -> None:
        with self._lock:
            self._takeover_wid_queue.clear()
            self._release_wid_queue.clear()
        self._resume_event.clear()
        self._cancel_event.clear()

    def trigger_resume_signal(self) -> None:
        with self._lock:
            self._takeover_wid_queue.clear()
        self._resume_event.set()

    def trigger_cancel_signal(self) -> None:
        self._cancel_event.set()

    def handle_worker_event(self, event_name: str, window_id: int | None = None) -> None:
        ev = (event_name or "").strip().lower()
        eff_wid = int(window_id) if (window_id and int(window_id) > 0) else None
        if self._manual_paused and eff_wid is not None and ev in ("takeover_window", "release_takeover", "resume"):
            return
        if self._manual_paused and eff_wid is None and ev in ("resume", "release_takeover"):
            cb = self.on_toggle_pause
            if cb is not None:
                cb()
                return
        if eff_wid is not None and ev in ("takeover_window", "release_takeover"):
            with self._lock:
                if eff_wid not in self._locked_windows:
                    return
        if ev == "takeover_window":
            self.set_window_takeover(True, window_id=eff_wid)
            if self.on_window_takeover_changed is None:
                with self._lock:
                    self._takeover_wid_queue.append(eff_wid or 0)
            cb_tk = self.on_window_takeover_changed
            if cb_tk is not None:
                cb_tk(True, eff_wid)
        elif ev == "release_takeover":
            self._manual_paused = False
            self.set_window_takeover(False, window_id=eff_wid)
            if self.on_window_takeover_changed is None:
                with self._lock:
                    self._release_wid_queue.append(eff_wid or 0)
            if eff_wid is None:
                self._resume_event.set()
            cb_tk = self.on_window_takeover_changed
            if cb_tk is not None:
                cb_tk(False, eff_wid)
        elif ev == "resume":
            self._manual_paused = False
            self.set_window_takeover(False, window_id=None)
            self._resume_event.set()
            cb_tk = self.on_window_takeover_changed
            if cb_tk is not None:
                cb_tk(False, None)
        elif ev == "cancel":
            self._cancel_event.set()
            cb_cancel = self.on_cancel_task
            if cb_cancel is not None:
                cb_cancel()
        elif ev == "toggle_pause":
            cb = self.on_toggle_pause
            if cb is not None:
                cb()
        elif ev == "copy_bearer_config":
            cb_copy = self.on_copy_bearer_config
            if cb_copy is not None:
                cb_copy()
        elif ev == "cleanup_ai_tabs":
            cb_clean = self.on_cleanup_ai_tabs
            if cb_clean is not None:
                cb_clean()
        elif ev == "reconnect_tunnel":
            cb_rec = self.on_reconnect_tunnel
            if cb_rec is not None:
                cb_rec()

    def consume_takeover_window_id(self) -> int | None:
        with self._lock:
            return self._takeover_wid_queue.pop(0) if self._takeover_wid_queue else None

    def consume_release_window_id(self) -> int | None:
        with self._lock:
            return self._release_wid_queue.pop(0) if self._release_wid_queue else None

    def consume_resume_signal(self) -> bool:
        if self._resume_event.is_set():
            self._resume_event.clear()
            return True
        return False

    def consume_cancel_signal(self) -> bool:
        if self._cancel_event.is_set():
            self._cancel_event.clear()
            return True
        return False

    def _ensure_worker_locked(self, platform_override: str | None = None) -> bool:
        plat = platform_override if platform_override is not None else sys.platform
        if not self.enabled or plat != "darwin":
            return False
        if self._proc is not None and self._proc.poll() is None:
            return True
        now = time.monotonic()
        if (now - self._last_spawn_attempt_mono) < 1.0:
            return False
        was_restarting = self._proc is not None
        self._last_spawn_attempt_mono = now
        try:
            proc = subprocess.Popen(
                [sys.executable, "-m", "mac_hybrid_mcp.macos.hud_worker"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
            self._proc = proc
            from .ax import register_internal_excluded_pid
            register_internal_excluded_pid(proc.pid)
            if self.on_worker_pid_changed is not None:
                with contextlib.suppress(Exception):
                    self.on_worker_pid_changed(int(proc.pid))
            if was_restarting:
                self._respawn_count += 1
            t = threading.Thread(target=self._stdout_reader_loop, args=(proc,), name="mcp-hud-events", daemon=True)
            t.start()
            return True
        except Exception:
            self._proc = None
            return False

    def _stdout_reader_loop(self, proc: subprocess.Popen) -> None:
        out = proc.stdout
        if out is None:
            return
        try:
            for raw_line in out:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                if proc is not self._proc:
                    break
                ev_name = str(msg.get("event", ""))
                if ev_name == "hud_visible":
                    if self.on_controls_visible and self.enabled:
                        try:
                            self.on_controls_visible(
                                msg.get("rect"),
                                msg.get("windows") or [],
                                msg.get("window_rects"),
                                msg.get("hud_controls"),
                            )
                        except TypeError:
                            try:
                                self.on_controls_visible(
                                    msg.get("rect"),
                                    msg.get("windows") or [],
                                    msg.get("window_rects"),
                                )
                            except TypeError:
                                self.on_controls_visible(msg.get("rect"), msg.get("windows") or [])
                    continue
                if ev_name == "dock_rect":
                    cb_dr = self.on_dock_rect_changed
                    if cb_dr is not None:
                        cb_dr(msg.get("rect"))
                    continue
                wid = msg.get("window_id")
                self.handle_worker_event(ev_name, window_id=(int(wid) if wid else None))
        except Exception:
            pass
        finally:
            if proc is self._proc and self.on_controls_visible:
                self.on_controls_visible(None, [])

    def _cancel_lifecycle_timer_locked(self) -> None:
        if self._lifecycle_timer is not None:
            self._lifecycle_timer.cancel()
            self._lifecycle_timer = None

    def _is_event_tap_active(self) -> bool:
        fn = self.is_event_tap_active_fn
        if fn is None:
            return False
        try:
            return bool(fn())
        except Exception:
            return False

    def update(
        self,
        state: HudVisualState | str,
        target: str = "",
        custom_title: str = "",
        custom_subtitle: str = "",
        progress: float = 0.0,
        target_point: tuple[float, float] | None = None,
        aura_scale: float = 1.0,
        cancel_timers: bool = True,
        parallel_tasks: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._prune_expired_window_locks_locked()
            if self._stopped:
                state = HudVisualState.HIDDEN
            elif self._manual_paused and state != HudVisualState.PAUSED:
                state, custom_title, custom_subtitle = HudVisualState.PAUSED, "", ""
            elif self._is_full_lock_active() and state not in (HudVisualState.EXCLUSIVE, HudVisualState.HANDOFF):
                state = HudVisualState.EXCLUSIVE
                target = str(self._last_payload.get("title") or target)
                custom_title = custom_subtitle = ""
                aura_scale = 1.0
            if target_point is not None:
                self._target_point = (float(target_point[0]), float(target_point[1]))
            if cancel_timers and str(state) != HudVisualState.HIDDEN.value:
                self._cancel_lifecycle_timer_locked()
            eff_parallel = max(1, len(self._active_scopes)) if parallel_tasks is None else max(1, int(parallel_tasks))
            tabs_cnt = self._current_managed_tabs_count()
            eff_locks = [] if str(state) == HudVisualState.HIDDEN.value else [self._export_locked_window_entry(v) for v in self._locked_windows.values()]
            takeover_aura = bool(
                self._manual_paused
                and (not self._stopped)
                and self._last_was_exclusive
                and (len(eff_locks) == 0)
            )
            payload = build_hud_payload(
                state=state,
                target=target,
                custom_title=custom_title,
                custom_subtitle=custom_subtitle,
                progress=progress,
                target_point=self._target_point,
                public_url=self.public_url,
                manual_paused=self._manual_paused,
                aura_scale=aura_scale,
                has_bearer_config=self.has_bearer_config,
                parallel_tasks=eff_parallel,
                managed_ai_tabs=tabs_cnt,
                tunnel_provider=self.tunnel_provider,
                locked_windows=eff_locks,
                takeover_aura=takeover_aura,
                event_tap_active=self._is_event_tap_active(),
            )
            if not self.enabled:
                hidden = build_hud_payload(
                    HudVisualState.HIDDEN,
                    public_url=self.public_url,
                    has_bearer_config=self.has_bearer_config,
                    tunnel_provider=self.tunnel_provider,
                )
                self._last_payload = hidden
                return hidden
            payload["stopped"] = self._stopped
            payload["full_lock"] = self._is_full_lock_active()
            self._last_payload = payload
            self._send_worker_frame_locked(payload)
            return payload

    def _is_full_lock_active(self) -> bool:
        fn = self.is_full_lock_active_fn
        if fn is None:
            return False
        try:
            return bool(fn())
        except Exception:
            return False

    def show_exclusive(self, target: str = "", target_point: tuple[float, float] | None = None, subtitle: str = "") -> dict[str, Any]:
        with self._lock:
            self._last_was_exclusive = True
        return self.update(HudVisualState.EXCLUSIVE, target=target, custom_subtitle=subtitle, target_point=target_point, aura_scale=1.0)

    def show_background(self, target: str = "", target_point: tuple[float, float] | None = None) -> dict[str, Any]:
        if self._is_full_lock_active():
            return self.show_exclusive(target=target or str(self._last_payload.get("title") or ""), target_point=target_point)
        with self._lock:
            self._last_was_exclusive = False
        return self.update(HudVisualState.BACKGROUND, target=target, target_point=target_point, aura_scale=0.0)

    def show_thinking(self, keep_dim_aura: bool | None = None) -> dict[str, Any]:
        if self._is_full_lock_active():
            return self.last_payload
        with self._lock:
            use_aura = self._last_was_exclusive if keep_dim_aura is None else bool(keep_dim_aura)
        return self.update(HudVisualState.THINKING, aura_scale=(0.38 if use_aura else 0.0), cancel_timers=False)

    def show_completed(self, target: str = "", *, released: bool = False) -> dict[str, Any]:
        with self._lock:
            self._cancel_lifecycle_timer_locked()
            self._last_was_exclusive = False
            res = self.update(
                HudVisualState.COMPLETED,
                target=target,
                custom_title="已交还控制" if released else ("已完成" if not target else f"已完成 · {sanitize_hud_copy(target, max_len=10)}"),
                aura_scale=0.0,
                cancel_timers=False,
            )
            t_done = threading.Timer(self.completion_flash_sec, self._on_completed_flash_elapsed)
            t_done.daemon = True
            self._lifecycle_timer = t_done
            t_done.start()
            return res

    def show_paused(self, progress: float = 0.0, subtitle: str = "", manual: bool | None = None) -> dict[str, Any]:
        with self._lock:
            if manual is not None and not self._stopped:
                self._manual_paused = bool(manual)
        return self.update(HudVisualState.PAUSED, custom_subtitle=subtitle, progress=progress, aura_scale=0.0)

    def show_handoff(self, prompt: str = "请完成验证", subtitle: str = "暂停截屏", progress: float = 0.0) -> dict[str, Any]:
        with self._lock:
            for entry in self._locked_windows.values():
                entry["human_takeover"] = True
        return self.update(HudVisualState.HANDOFF, custom_title=prompt, custom_subtitle=subtitle, progress=progress, aura_scale=0.55)

    def warmup(self) -> bool:
        with self._lock:
            if not self.enabled:
                return False
            ok = self._ensure_worker_locked()
            if ok:
                self._send_worker_frame_locked(self._last_payload)
            return ok

    def hide(self) -> dict[str, Any]:
        with self._lock:
            self._cancel_lifecycle_timer_locked()
            self._locked_windows.clear()
            self._last_focused_wid = None
            if self._is_full_lock_active():
                return self.show_exclusive(target=self._last_payload.get("title", ""))
            if self._manual_paused:
                return self.show_paused(progress=0.0, manual=True)
            self._last_was_exclusive = False
        return self.update(HudVisualState.HIDDEN, cancel_timers=False)

    def _on_thinking_window_elapsed(self) -> None:
        with self._lock:
            self._prune_expired_window_locks_locked()
            if not self.enabled or self._active_depth > 0 or self._manual_paused or self._is_full_lock_active():
                return
            if self._locked_windows:
                return
            if self._last_payload.get("state") != HudVisualState.THINKING.value:
                return
            self.show_completed()

    def _on_completed_flash_elapsed(self) -> None:
        with self._lock:
            if self._active_depth > 0 or self._manual_paused or self._locked_windows or self._is_full_lock_active():
                return
            if self._last_payload.get("state") == HudVisualState.COMPLETED.value:
                self.update(HudVisualState.HIDDEN, cancel_timers=False)

    def set_enabled(self, flag: bool) -> None:
        with self._lock:
            self.enabled = bool(flag)
            if not self.enabled:
                self._cancel_lifecycle_timer_locked()
                if self.on_controls_visible:
                    self.on_controls_visible(None, [])
                if self.on_window_lease_expired:
                    for wid in list(self._locked_windows):
                        self.on_window_lease_expired(wid)
                self._locked_windows.clear()
                self._last_focused_wid = None
                self._arm_lease_reaper_locked()
                if self._proc and self._proc.stdin:
                    with contextlib.suppress(Exception):
                        self._proc.stdin.write(json.dumps(build_hud_payload(HudVisualState.HIDDEN)) + "\n")
                        self._proc.stdin.flush()
                self._last_payload = build_hud_payload(HudVisualState.HIDDEN)

    def _refresh_aggregated_active_hud_locked(self) -> None:
        if not self.enabled or self._manual_paused or not self._active_scopes:
            return
        ex_targets = [tgt for (_sid, tgt, is_ex) in self._active_scopes.values() if is_ex]
        if ex_targets:
            self.show_exclusive(target=ex_targets[-1])
        else:
            bg_targets = [tgt for (_sid, tgt, _is_ex) in self._active_scopes.values()]
            self.show_background(target=bg_targets[-1] if bg_targets else "")

    @contextlib.contextmanager
    def activity_scope(self, target: str, is_exclusive_fn: Callable[[], bool], session_id: str = "local"):
        is_ex = (bool(is_exclusive_fn()) or self._is_full_lock_active()) if self.enabled else False
        with self._lock:
            self._cancel_lifecycle_timer_locked()
            self._active_depth += 1
            self._scope_seq += 1
            scope_id = self._scope_seq
            self._active_scopes[scope_id] = (str(session_id or "local"), str(target or ""), is_ex)
            self._refresh_aggregated_active_hud_locked()
        try:
            yield
        finally:
            with self._lock:
                self._active_scopes.pop(scope_id, None)
                self._active_depth = max(0, self._active_depth - 1)
                if self._active_depth > 0 and self._active_scopes:
                    self._refresh_aggregated_active_hud_locked()
                elif self._active_depth == 0 and self.enabled and not self._manual_paused:
                    cur_st = self._last_payload.get("state")
                    if not self._is_full_lock_active() and cur_st in (HudVisualState.EXCLUSIVE.value, HudVisualState.BACKGROUND.value):
                        self._cancel_lifecycle_timer_locked()
                        self.show_thinking()
                        timer = threading.Timer(self.thinking_hold_sec, self._on_thinking_window_elapsed)
                        timer.daemon = True
                        self._lifecycle_timer = timer
                        timer.start()

    def shutdown(self) -> None:
        with self._lock:
            self._cancel_lifecycle_timer_locked()
            if self._lease_reaper_timer is not None:
                self._lease_reaper_timer.cancel()
                self._lease_reaper_timer = None
            proc = self._proc
            self._proc = None
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(Exception):
                if proc.stdin:
                    proc.stdin.close()
                proc.terminate()
                proc.wait(timeout=1.0)
