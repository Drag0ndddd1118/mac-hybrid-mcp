"""多窗口协同防打架锁定、局部窗口接管与全局独占租约状态协调器。"""

from __future__ import annotations
import contextvars

import atexit
import contextlib
import os
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from .presence_events import (
    CG_EVENT_TAP_DISABLED_BY_TIMEOUT,
    CG_EVENT_TAP_DISABLED_BY_USER_INPUT,
    CG_FLAG_MASK_ALTERNATE,
    CG_FLAG_MASK_COMMAND,
    CG_FLAG_MASK_CONTROL,
    CG_FLAG_MASK_SHIFT,
    DoubleEscapeTracker,
    ESCAPE_VIRTUAL_KEYCODE,
    ExecutionMode,
    HumanYieldInterrupt,
    LockScopeMode,
    MCP_EVENT_MAGIC_TAG,
    SPACE_VIRTUAL_KEYCODE,
    SYSTEM_OVERLAY_OWNERS_LOW,
    _extract_cg_or_dict_window_fields,
    handle_cg_event_tap_event,
    hit_test_live_hud_controls,
    hit_test_topmost_window_entry,
    hit_test_topmost_window_id,
    is_emergency_unlock_hotkey_event,
    is_point_in_native_window_menu_popup,
    is_point_in_window_chrome_passthrough_zone,
    is_toggle_pause_hotkey_event,
    resolve_frontmost_window_id_for_pid,
    should_block_human_input_during_full_lock,
    should_block_human_key_for_locked_window,
    should_block_human_pointer_for_locked_windows,
)
from .presence_hid import PresenceHidMixin
from .session_mux import normalize_session_token, resolve_effective_session_id

_GLOBAL_DEFAULT_IDLE_PROVIDER: Callable[[], float] | None = None


class PresenceCoordinator(PresenceHidMixin):
    """多受控窗口控制权登记、接管/交还协调、原生红绿灯/标题栏拖拽穿透、⌃⌥Space 热键、执行期防休眠锁与前后台调度器。"""

    def __init__(
        self,
        idle_threshold_sec: float = 12.0,
        micro_slice_idle_sec: float = 4.5,
        micro_slice_wait_timeout_sec: float = 18.0,
        auto_resume_idle_sec: float = 3.0,
        window_scoped_lock: bool = True,
        idle_seconds_provider: Callable[[], float] | None = None,
    ):
        self.idle_threshold_sec = idle_threshold_sec
        self.micro_slice_idle_sec = micro_slice_idle_sec
        self.micro_slice_wait_timeout_sec = micro_slice_wait_timeout_sec
        self.auto_resume_idle_sec = max(0.3, float(auto_resume_idle_sec))
        self.window_scoped_lock = bool(window_scoped_lock)

        self._lock = threading.RLock()
        self._last_human_mono: float = 0.0
        self._last_mcp_synthetic_mono: float = 0.0
        self._last_mcp_cursor_pos: tuple[float, float] | None = None
        self._tap_started = False
        self._tap_available = False
        self._tap_filtering = False
        self._tap_reenable_count = 0
        self._event_source = None
        self._forced_mode: ExecutionMode | None = None

        self._manual_paused: bool = False
        self._manual_pause_source: str = ""
        self._task_stopped_until_mono: float = 0.0
        self.stopped_task_drain_sec: float = 1.5
        self._remote_resume_requested: bool = False
        self._idle_seconds_provider: Callable[[], float] | None = idle_seconds_provider
        self._hid_sampler_started: bool = False
        self._cached_hw_idle: tuple[float, float] = (0.0, 0.0)
        # wid -> {"window_id": wid, "pid": pid, "app": app, "human_takeover": bool, "owner_sessions": set[str]}
        self._controlled_windows: dict[int, dict[str, Any]] = {}

        self._last_toggle_mono: float = 0.0
        self._hotkey_callback: Callable[[], None] | None = None
        self._esc_armed_callback: Callable[[], None] | None = None
        self._esc_tracker = DoubleEscapeTracker(window_sec=0.70)
        self._dock_quartz_rect: tuple[float, float, float, float] | None = None
        self._dock_pointer_down: bool = False
        self._window_control_rects: dict[int, tuple[float, float, float, float]] = {}
        self._live_hud_controls: list[dict[str, Any]] = []
        self._hud_action_callback: Callable[[str, int | None], None] | None = None
        self._last_hud_btn_dispatch: dict[tuple[str, int | None], float] = {}
        self._hud_button_pointer_down: bool = False
        self._hud_bar_drag_pointer_down: bool = False
        self._window_bar_pointer_down: bool = False
        self._window_chrome_drag_active: bool = False
        self._blocked_window_pointer_down: bool = False
        self._user_pointer_drag_active: bool = False
        self._blocked_window_input_callback: Callable[[int], None] | None = None
        self._last_blocked_bump_by_wid: dict[int, float] = {}
        self._cg_win_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])
        self._downgraded_from_visual_exclusive: bool = False
        self._downgrade_shield_grace_until: float = 0.0
        self._verify_hud = False
        self._visible_dock_until = 0.0
        self._visible_windows_until = 0.0
        self._visible_window_ids: set[int] = set()
        self._stop_generation = 0
        self._task_generation = contextvars.ContextVar("control_generation", default=None)

        self._resume_lease_granted_mono: float = 0.0
        self._resume_lease_until_mono: float = 0.0
        self._privacy_shield_depth: int = 0

        self._visual_exclusive_auto_enabled: bool = True
        self._visual_exclusive_until_mono: float = 0.0
        self._visual_exclusive_app: str = ""
        self._visual_exclusive_owner_sid: str = ""
        self._visual_exclusive_saved_user_pid: int | None = None
        self._visual_exclusive_keep_frontmost: bool = False
        self._visual_exclusive_timer: threading.Timer | None = None
        self._visual_exclusive_end_callback: Callable[[int | None, str], None] | None = None
        self._paused_exclusive_snapshot: tuple[str, float, int | None] | None = None

        self._wake_proc: subprocess.Popen | None = None
        self._last_wake_mono: float = 0.0
        self._sleep_guard_depth: int = 0
        self._sleep_guard_proc: subprocess.Popen | None = None
        atexit.register(self._cleanup_wake_proc)

    def _cleanup_wake_proc(self) -> None:
        with self._lock:
            proc = self._wake_proc
            self._wake_proc = None
            sg_proc = self._sleep_guard_proc
            self._sleep_guard_proc = None
            self._sleep_guard_depth = 0
            v_timer = self._visual_exclusive_timer
            self._visual_exclusive_timer = None
        if v_timer is not None:
            try:
                v_timer.cancel()
            except Exception:
                pass
        for p in (proc, sg_proc):
            if p is not None and p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=1.0)
                except Exception:
                    pass

    @contextlib.contextmanager
    def prevent_idle_sleep_scope(self):
        with self._lock:
            self._sleep_guard_depth += 1
            if self._sleep_guard_depth == 1 and sys.platform == "darwin":
                if self._sleep_guard_proc is None or self._sleep_guard_proc.poll() is not None:
                    try:
                        self._sleep_guard_proc = subprocess.Popen(
                            ["/usr/bin/caffeinate", "-i", "-w", str(subprocess.os.getpid())],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                    except OSError:
                        self._sleep_guard_proc = None
        try:
            yield
        finally:
            proc_to_stop: subprocess.Popen | None = None
            with self._lock:
                self._sleep_guard_depth = max(0, self._sleep_guard_depth - 1)
                if self._sleep_guard_depth == 0 and self._sleep_guard_proc is not None:
                    proc_to_stop = self._sleep_guard_proc
                    self._sleep_guard_proc = None
            if proc_to_stop is not None and proc_to_stop.poll() is None:
                with contextlib.suppress(Exception):
                    proc_to_stop.terminate()
                    proc_to_stop.wait(timeout=0.5)

    def is_idle_sleep_prevented(self) -> bool:
        with self._lock:
            return self._sleep_guard_depth > 0

    def bind_toggle_hotkey_callback(self, cb: Callable[[], None] | None) -> None:
        with self._lock:
            self._hotkey_callback = cb

    def bind_esc_armed_callback(self, cb: Callable[[], None] | None) -> None:
        with self._lock:
            self._esc_armed_callback = cb

    def bind_blocked_window_input_callback(self, cb: Callable[[int], None] | None) -> None:
        with self._lock:
            self._blocked_window_input_callback = cb

    def bind_hud_action_callback(self, cb: Callable[[str, int | None], None] | None) -> None:
        with self._lock:
            self._hud_action_callback = cb

    def may_hit_live_hud_controls(self, qx: float, qy: float, pad: float = 8.0) -> tuple[bool, bool]:
        with self._lock:
            controls = list(self._live_hud_controls)
        if not controls:
            return False, False
        px, py = float(qx), float(qy)
        any_box = False
        needs_z = False
        for c in controls:
            r = c.get("rect") if isinstance(c, dict) else None
            if isinstance(r, (list, tuple)) and len(r) >= 4:
                rx, ry, rw, rh = float(r[0]), float(r[1]), float(r[2]), float(r[3])
                if (rx - pad) <= px <= (rx + rw + pad) and (ry - pad) <= py <= (ry + rh + pad):
                    any_box = True
                    if str(c.get("kind") or "") == "window" and c.get("window_id"):
                        needs_z = True
        return any_box, needs_z

    def hit_test_hud_control_at(
        self,
        qx: float,
        qy: float,
        window_entries: list[dict[str, Any]] | None = None,
        excluded_pids: set[int] | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            controls = list(self._live_hud_controls)
        return hit_test_live_hud_controls(
            qx,
            qy,
            controls,
            window_entries=window_entries,
            excluded_pids=excluded_pids,
        )

    def _dispatch_live_hud_button_click(
        self,
        event_name: str,
        window_id: int | None,
        *,
        synchronous: bool = False,
    ) -> bool:
        ev = str(event_name or "").strip().lower()
        if not ev:
            return False
        eff_wid = int(window_id) if (window_id is not None and int(window_id) > 0) else None
        now = time.monotonic()
        with self._lock:
            key = (ev, eff_wid)
            last_t = self._last_hud_btn_dispatch.get(key, -10.0)
            if (now - last_t) < 0.22:
                return False
            self._last_hud_btn_dispatch[key] = now
            cb = self._hud_action_callback
        if cb is None:
            return False
        if synchronous:
            cb(ev, eff_wid)
        else:
            threading.Thread(target=cb, args=(ev, eff_wid), name="mcp-hud-btn-tap", daemon=True).start()
        return True

    def _emit_blocked_window_bump(self, wid: int) -> None:
        now = time.monotonic()
        cb = None
        with self._lock:
            last_t = self._last_blocked_bump_by_wid.get(int(wid), 0.0)
            if (now - last_t) >= 0.35:
                self._last_blocked_bump_by_wid[int(wid)] = now
                cb = self._blocked_window_input_callback
        if cb is not None:
            with contextlib.suppress(Exception):
                cb(int(wid))

    def require_visible_controls(self) -> None:
        with self._lock:
            self._verify_hud = True

    def report_visible_controls(
        self,
        rect,
        windows,
        window_control_rects: dict[str, Any] | None = None,
        hud_controls: list[dict[str, Any]] | None = None,
    ) -> None:
        with self._lock:
            now = time.monotonic()
            vis_wids = {int(wid) for wid in (windows or []) if wid and int(wid) > 0}
            self._visible_window_ids = vis_wids
            self._visible_windows_until = (now + 1.25) if vis_wids else 0.0
            parsed_rects: dict[int, tuple[float, float, float, float]] = {}
            if isinstance(window_control_rects, dict):
                for k, rv in window_control_rects.items():
                    try:
                        kwid = int(k)
                    except (TypeError, ValueError):
                        continue
                    if kwid in vis_wids and isinstance(rv, (list, tuple)) and len(rv) >= 4:
                        parsed_rects[kwid] = (float(rv[0]), float(rv[1]), float(rv[2]), float(rv[3]))
            self._window_control_rects = parsed_rects
            if isinstance(hud_controls, list):
                clean_ctrls: list[dict[str, Any]] = []
                for c in hud_controls:
                    if isinstance(c, dict) and isinstance(c.get("rect"), (list, tuple)) and len(c["rect"]) >= 4:
                        clean_ctrls.append(c)
                self._live_hud_controls = clean_ctrls
            elif rect is None and not vis_wids:
                self._live_hud_controls = []
            if rect and self.is_full_input_lock_active():
                self.set_dock_quartz_rect(rect)
                self._visible_dock_until = now + 1.25
            else:
                self._visible_dock_until = 0.0

    def can_filter_desktop_input(self) -> bool:
        with self._lock:
            return self.is_full_input_lock_active() and (
                not self._verify_hud or (
                    self._dock_quartz_rect is not None and time.monotonic() < self._visible_dock_until
                )
            )

    @contextlib.contextmanager
    def task_scope(self):
        self.check_not_stopped()
        token = self._task_generation.set(self._stop_generation)
        try:
            yield
        finally:
            self._task_generation.reset(token)

    def stop_current_tasks(self):
        with self._lock:
            self._stop_generation += 1
            self.set_manual_pause(True, source="task_stopped")
            self._task_stopped_until_mono = time.monotonic() + max(0.0, float(self.stopped_task_drain_sec))
            self._paused_exclusive_snapshot = None
            self._downgraded_from_visual_exclusive = False
            self._downgrade_shield_grace_until = 0.0
            self._controlled_windows.clear()
            self._window_control_rects.clear()
            self._live_hud_controls = []

    def check_not_stopped(self):
        generation = self._task_generation.get()
        if generation is not None and generation != self._stop_generation:
            raise HumanYieldInterrupt("用户已终止本次任务")

    def set_dock_quartz_rect(self, rect: tuple[float, float, float, float] | list[float] | None) -> None:
        with self._lock:
            if rect and len(rect) >= 4:
                self._dock_quartz_rect = (float(rect[0]), float(rect[1]), float(rect[2]), float(rect[3]))
            else:
                self._dock_quartz_rect = None
                self._visible_dock_until = 0.0

    def is_point_in_dock_rect(self, qx: float, qy: float, pad: float = 8.0) -> bool:
        with self._lock:
            r = self._dock_quartz_rect
        if r is None:
            return False
        rx, ry, rw, rh = r
        return (rx - pad) <= float(qx) <= (rx + rw + pad) and (ry - pad) <= float(qy) <= (ry + rh + pad)

    def set_window_control_quartz_rect(
        self,
        window_id: int,
        rect: tuple[float, float, float, float] | list[float] | None,
    ) -> None:
        wid = int(window_id)
        with self._lock:
            if rect and len(rect) >= 4:
                self._window_control_rects[wid] = (float(rect[0]), float(rect[1]), float(rect[2]), float(rect[3]))
            else:
                self._window_control_rects.pop(wid, None)

    def is_point_in_window_control_rect(self, qx: float, qy: float, pad: float = 8.0) -> bool:
        now = time.monotonic()
        with self._lock:
            if self._verify_hud and now >= self._visible_windows_until:
                return False
            rects = list(self._window_control_rects.values())
        fx, fy = float(qx), float(qy)
        for rx, ry, rw, rh in rects:
            if (rx - pad) <= fx <= (rx + rw + pad) and (ry - pad) <= fy <= (ry + rh + pad):
                return True
        return False

    def is_point_in_any_control_rect(self, qx: float, qy: float, pad: float = 8.0) -> bool:
        return self.is_point_in_dock_rect(qx, qy, pad=pad) or self.is_point_in_window_control_rect(qx, qy, pad=pad)

    def is_full_input_lock_active(self) -> bool:
        now = time.monotonic()
        with self._lock:
            if self._manual_paused or self.is_window_takeover_active():
                return False
            if self._forced_mode == ExecutionMode.COOP_BACKGROUND:
                return False
            return now < self._visual_exclusive_until_mono

    def register_controlled_window(
        self,
        window_id: int | None,
        pid: int | None,
        app_name: str = "",
        session_id: str = "",
    ) -> None:
        if not window_id or int(window_id) <= 0:
            return
        wid = int(window_id)
        eff_sid = resolve_effective_session_id(session_id)
        with self._lock:
            prev = self._controlled_windows.get(wid)
            owners: set[str] = set(prev.get("owner_sessions") or set()) if prev else set()
            owners.add(eff_sid)
            self._controlled_windows[wid] = {
                "window_id": wid,
                "pid": int(pid or (prev["pid"] if prev else 0)),
                "app": str(app_name or (prev["app"] if prev else "")),
                "human_takeover": bool(prev["human_takeover"]) if prev else False,
                "owner_sessions": owners,
            }

    def set_locked_window_target(self, window_id: int | None, pid: int | None, app_name: str = "") -> None:
        self.register_controlled_window(window_id, pid, app_name)

    def unregister_session_windows(self, session_id: str = "", window_id: int | None = None) -> list[int]:
        """仅解绑当前会话在受控窗口表中的所有权引用，若其他并行对话仍持有该窗口则保持锁定不干扰。"""
        eff_sid = normalize_session_token(session_id or resolve_effective_session_id(), fallback="local")
        removed: list[int] = []
        with self._lock:
            cand_wids = [int(window_id)] if (window_id is not None and int(window_id) > 0) else list(self._controlled_windows.keys())
            for wid in cand_wids:
                entry = self._controlled_windows.get(wid)
                if entry is None:
                    continue
                owners: set[str] = set(entry.get("owner_sessions") or set())
                if not owners or eff_sid in owners:
                    owners.discard(eff_sid)
                    entry["owner_sessions"] = owners
                    if not owners:
                        self._controlled_windows.pop(wid, None)
                        self._window_control_rects.pop(wid, None)
                        self._live_hud_controls = [
                            c for c in self._live_hud_controls
                            if not (c.get("kind") == "window" and int(c.get("window_id") or 0) == wid)
                        ]
                        removed.append(wid)
            if not self._controlled_windows and self._visual_exclusive_until_mono <= 0.0:
                self._downgraded_from_visual_exclusive = False
                self._downgrade_shield_grace_until = 0.0
                self._visual_exclusive_saved_user_pid = None
                self._visual_exclusive_keep_frontmost = False
                self._visual_exclusive_app = ""
                self._visual_exclusive_owner_sid = ""
        return removed

    def unregister_controlled_window(self, window_id: int | None = None) -> None:
        with self._lock:
            if window_id is None:
                self._controlled_windows.clear()
                self._window_control_rects.clear()
                self._live_hud_controls = [c for c in self._live_hud_controls if c.get("kind") != "window"]
            else:
                self._controlled_windows.pop(int(window_id), None)
                self._window_control_rects.pop(int(window_id), None)
                self._live_hud_controls = [
                    c for c in self._live_hud_controls
                    if not (c.get("kind") == "window" and int(c.get("window_id") or 0) == int(window_id))
                ]
            if not self._controlled_windows and self._visual_exclusive_until_mono <= 0.0:
                self._downgraded_from_visual_exclusive = False
                self._downgrade_shield_grace_until = 0.0
                self._visual_exclusive_saved_user_pid = None
                self._visual_exclusive_keep_frontmost = False
                self._visual_exclusive_app = ""
                self._visual_exclusive_owner_sid = ""

    def clear_locked_window_target(self) -> None:
        self.unregister_controlled_window(None)

    def set_window_takeover(self, takeover: bool, window_id: int | None = None, hud: Any = None) -> bool:
        with self._lock:
            if window_id is not None and (self._manual_paused or int(window_id) not in self._controlled_windows):
                return False
            if window_id is not None:
                self._controlled_windows[int(window_id)]["human_takeover"] = bool(takeover)
            else:
                for entry in self._controlled_windows.values():
                    entry["human_takeover"] = bool(takeover)
            if takeover:
                self._cancel_visual_exclusive_locked(clear_saved_pid=True)
            else:
                self._manual_paused = False
        if hud is not None:
            hud.set_window_takeover(bool(takeover), window_id=window_id)
            if not takeover:
                self.grant_immediate_resume()
                if window_id is None:
                    hud.trigger_resume_signal()
        elif not takeover:
            self.grant_immediate_resume()
        return bool(takeover)

    def is_window_takeover_active(self, window_id: int | None = None) -> bool:
        with self._lock:
            if window_id is not None:
                return bool(self._controlled_windows.get(int(window_id), {}).get("human_takeover", False))
            return any(bool(v.get("human_takeover", False)) for v in self._controlled_windows.values())

    def actively_locked_window_ids(self) -> set[int]:
        with self._lock:
            if self._manual_paused or self._privacy_shield_depth:
                return set()
            return {
                int(wid)
                for wid, v in self._controlled_windows.items()
                if wid and int(wid) > 0 and not bool(v.get("human_takeover", False))
            }

    def effective_locked_window_ids(self, now_mono: float | None = None) -> set[int]:
        now = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            locked = self.actively_locked_window_ids()
            if not locked:
                return set()
            if self._verify_hud:
                if now < self._downgrade_shield_grace_until:
                    return locked
                live_ids = self._visible_window_ids if now < self._visible_windows_until else set()
                locked &= live_ids
            return locked

    def actively_locked_pids(self) -> set[int]:
        with self._lock:
            if self._manual_paused or self._privacy_shield_depth:
                return set()
            return {
                int(v["pid"])
                for v in self._controlled_windows.values()
                if v.get("pid") and int(v["pid"]) > 0 and not v.get("human_takeover")
            }

    def is_window_actively_locked_by_agent(self) -> bool:
        with self._lock:
            if self._manual_paused or self._privacy_shield_depth or not self._controlled_windows:
                return False
            return any(not bool(v.get("human_takeover", False)) for v in self._controlled_windows.values())

    def active_lock_scope(self) -> str:
        with self._lock:
            if self._manual_paused or self._privacy_shield_depth > 0:
                return LockScopeMode.PAUSED.value
            if self.is_full_input_lock_active():
                return LockScopeMode.GLOBAL_EXCLUSIVE.value
            if self.is_window_actively_locked_by_agent():
                return LockScopeMode.WINDOW_EXCLUSIVE.value
            return LockScopeMode.UNLOCKED.value

    @classmethod
    def set_default_idle_provider(cls, provider: Callable[[], float] | None) -> None:
        global _GLOBAL_DEFAULT_IDLE_PROVIDER
        _GLOBAL_DEFAULT_IDLE_PROVIDER = provider

    def set_idle_seconds_provider(self, provider: Callable[[], float] | None) -> None:
        with self._lock:
            self._idle_seconds_provider = provider

    def _auto_clear_expired_stopped_pause_locked(self) -> bool:
        if (
            self._manual_paused
            and self._manual_pause_source == "task_stopped"
            and self._task_stopped_until_mono > 0.0
            and time.monotonic() >= self._task_stopped_until_mono
        ):
            self._manual_paused = False
            self._manual_pause_source = ""
            self._task_stopped_until_mono = 0.0
            self._remote_resume_requested = False
            return True
        return False

    def auto_clear_expired_stopped_pause(self, hud: Any = None, *, force_new_task: bool = False) -> bool:
        cleared = False
        with self._lock:
            if force_new_task and self._manual_paused and self._manual_pause_source == "task_stopped":
                self._manual_paused = False
                self._manual_pause_source = ""
                self._task_stopped_until_mono = 0.0
                self._remote_resume_requested = False
                cleared = True
            else:
                cleared = self._auto_clear_expired_stopped_pause_locked()
        if cleared and hud is not None:
            with contextlib.suppress(Exception):
                hud.set_manual_paused_flag(False)
        return cleared

    def is_manual_paused(self) -> bool:
        with self._lock:
            self._auto_clear_expired_stopped_pause_locked()
            return self._manual_paused

    def manual_pause_source(self) -> str:
        with self._lock:
            self._auto_clear_expired_stopped_pause_locked()
            return self._manual_pause_source if self._manual_paused else ""

    def is_remote_resume_requested(self) -> bool:
        with self._lock:
            return self._remote_resume_requested

    def can_remote_resume(self, *, allow_override: bool = False) -> tuple[bool, str]:
        with self._lock:
            self._auto_clear_expired_stopped_pause_locked()
            local_paused = self._manual_paused and (self._manual_pause_source == "local")
            win_taken = any(bool(e.get("human_takeover")) for e in self._controlled_windows.values())
            if (local_paused or win_taken) and not allow_override:
                return (
                    False,
                    "本机用户已手动暂停或接管受控窗口，默认仅允许本机（⌃⌥Space 或灵动岛）恢复；已向本机记录恢复请求",
                )
            return True, "ok"

    def mark_remote_resume_requested(self, hud: Any = None) -> None:
        with self._lock:
            self._auto_clear_expired_stopped_pause_locked()
            self._remote_resume_requested = True
            is_paused = self._manual_paused
        if hud is not None and is_paused:
            with contextlib.suppress(Exception):
                hud.show_paused(progress=0.0, subtitle="远端请求继续 · 按 ⌃⌥Space 恢复", manual=True)

    def require_available(self) -> None:
        with self._lock:
            self.check_not_stopped()
            self._auto_clear_expired_stopped_pause_locked()
            if self._manual_paused:
                if self._manual_pause_source == "task_stopped":
                    raise HumanYieldInterrupt("用户已终止本次任务")
                raise HumanYieldInterrupt("用户已暂停，等待本机用户恢复")
            if self._privacy_shield_depth:
                raise HumanYieldInterrupt("人机接力隐私护盾生效中，等待本机用户完成操作")

    def set_manual_pause(self, paused: bool, hud: Any = None, *, source: str = "local") -> bool:
        paused_excl_snap: tuple[str, float, int | None] | None = None
        now = time.monotonic()
        raw_src = str(source).strip().lower()
        clean_src = raw_src if raw_src in ("remote", "task_stopped") else "local"
        with self._lock:
            self._manual_paused = bool(paused)
            if self._manual_paused:
                self._manual_pause_source = clean_src
                if clean_src != "task_stopped":
                    self._task_stopped_until_mono = 0.0
                self._remote_resume_requested = False
                self._resume_lease_until_mono = 0.0
                rem = self._visual_exclusive_until_mono - now
                if rem > 0.05:
                    self._paused_exclusive_snapshot = (
                        self._visual_exclusive_app,
                        rem,
                        self._visual_exclusive_saved_user_pid,
                    )
                else:
                    self._paused_exclusive_snapshot = None
                self._cancel_visual_exclusive_locked(clear_saved_pid=True)
            else:
                self._manual_pause_source = ""
                self._task_stopped_until_mono = 0.0
                self._remote_resume_requested = False
                paused_excl_snap = self._paused_exclusive_snapshot
                self._paused_exclusive_snapshot = None
                for entry in self._controlled_windows.values():
                    entry["human_takeover"] = False

        restored_excl = False
        restored_app = ""
        if (not paused) and paused_excl_snap is not None:
            restored_app, rem_sec, saved_pid = paused_excl_snap
            restore_sec = max(15.0, min(300.0, float(rem_sec)))
            try:
                restored_excl = self.begin_or_extend_visual_exclusive(
                    app_name=restored_app,
                    lease_sec=restore_sec,
                    saved_user_front_pid=saved_pid,
                )
            except HumanYieldInterrupt:
                restored_excl = False

        if hud is not None:
            hud.set_manual_paused_flag(bool(paused))
            if paused:
                hud.show_paused(progress=0.0, subtitle="⌃⌥Space 继续", manual=True)
            else:
                if restored_excl:
                    hud.show_exclusive(target=restored_app)
                elif hud.has_locked_window():
                    hud.set_window_takeover(False)
                    hud.show_background()
                else:
                    hud.hide()
                self.grant_immediate_resume()
                hud.trigger_resume_signal()
        elif not paused:
            self.grant_immediate_resume()
        return bool(paused)

    def toggle_manual_pause(self, hud: Any = None, debounce_sec: float = 0.22) -> bool:
        now = time.monotonic()
        hud_state = hud.last_payload.get("state", "") if hud is not None else ""
        with self._lock:
            if (now - self._last_toggle_mono) < debounce_sec:
                return self._manual_paused
            self._last_toggle_mono = now
            paused = self._manual_paused
            window_taken = self.is_window_takeover_active()
            window_only = bool(self._controlled_windows) and not self.is_full_input_lock_active()
        if paused:
            return self.set_manual_pause(False, hud=hud)
        if hud_state in ("paused", "handoff"):
            self.grant_immediate_resume()
            if hud is not None:
                hud.trigger_resume_signal()
            return False
        if window_taken or (window_only and hud_state != "exclusive"):
            return self.set_window_takeover(not window_taken, hud=hud)
        return self.set_manual_pause(True, hud=hud)

    def get_forced_mode(self) -> ExecutionMode | None:
        with self._lock:
            return self._forced_mode

    def set_forced_mode(self, mode: ExecutionMode | None, hud: Any = None) -> None:
        if mode is None or mode == ExecutionMode.COOP_BACKGROUND:
            with self._lock:
                win_locked = self.is_window_actively_locked_by_agent()
                can_downgrade = (
                    (not self._manual_paused)
                    and (not self.is_window_takeover_active())
                    and (time.monotonic() < self._visual_exclusive_until_mono)
                    and win_locked
                )
                already_downgraded = bool(self._downgraded_from_visual_exclusive and win_locked)
                if can_downgrade:
                    self._forced_mode = None
            if can_downgrade:
                self.downgrade_visual_exclusive_to_window_lock(hud=hud)
                with self._lock:
                    self._forced_mode = mode
                return
            if already_downgraded:
                with self._lock:
                    self._forced_mode = mode
                return
        with self._lock:
            self._forced_mode = mode
        if mode is None or mode == ExecutionMode.COOP_BACKGROUND:
            self.end_visual_exclusive_takeover(reason="mode_change", invoke_callback=True)

    def bind_visual_exclusive_end_callback(self, cb: Callable[[int | None, str], None] | None) -> None:
        with self._lock:
            self._visual_exclusive_end_callback = cb

    def set_visual_exclusive_auto(self, enabled: bool) -> bool:
        val = bool(enabled)
        with self._lock:
            self._visual_exclusive_auto_enabled = val
        if not val:
            self.end_visual_exclusive_takeover(reason="disabled", invoke_callback=True)
        return val

    def is_visual_exclusive_auto_enabled(self) -> bool:
        with self._lock:
            return self._visual_exclusive_auto_enabled

    def is_visual_exclusive_active(self) -> bool:
        now = time.monotonic()
        with self._lock:
            if self._manual_paused or self.is_window_takeover_active():
                return False
            if self._forced_mode == ExecutionMode.COOP_BACKGROUND:
                return False
            return now < self._visual_exclusive_until_mono

    def _cancel_visual_exclusive_locked(self, clear_saved_pid: bool = False) -> tuple[int | None, str]:
        t = self._visual_exclusive_timer
        self._visual_exclusive_timer = None
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass
        self._visual_exclusive_until_mono = 0.0
        self._visible_dock_until = 0.0
        self._dock_quartz_rect = None
        self._dock_pointer_down = False
        saved_pid = None if self._visual_exclusive_keep_frontmost else self._visual_exclusive_saved_user_pid
        app_name = self._visual_exclusive_app
        self._visual_exclusive_app = ""
        if clear_saved_pid:
            self._visual_exclusive_saved_user_pid = None
            self._visual_exclusive_keep_frontmost = False
            self._visual_exclusive_owner_sid = ""
        return saved_pid, app_name

    def _on_visual_exclusive_timer_fired(self) -> None:
        now = time.monotonic()
        cb = None
        saved_pid = None
        app_name = ""
        with self._lock:
            if self._visual_exclusive_until_mono <= 0.0 or now < self._visual_exclusive_until_mono:
                return
            self._last_expired_exclusive_sid = self._visual_exclusive_owner_sid
            saved_pid, app_name = self._cancel_visual_exclusive_locked(clear_saved_pid=True)
            cb = self._visual_exclusive_end_callback
        if cb is not None:
            try:
                cb(saved_pid, app_name)
            except Exception:
                pass

    def begin_or_extend_visual_exclusive(
        self,
        app_name: str = "",
        lease_sec: float = 60.0,
        saved_user_front_pid: int | None = None,
        session_id: str = "",
    ) -> bool:
        now = time.monotonic()
        dur = max(0.05, min(300.0, float(lease_sec)))
        eff_sid = resolve_effective_session_id(session_id)
        with self._lock:
            self.check_not_stopped()
            if not self._visual_exclusive_auto_enabled or self._privacy_shield_depth:
                return False
            if self._manual_paused or self.is_window_takeover_active():
                return False
            if self._forced_mode == ExecutionMode.COOP_BACKGROUND:
                return False
            was_active = now < self._visual_exclusive_until_mono
            if not was_active:
                self._visible_dock_until = 0.0
            if (not was_active) and saved_user_front_pid:
                self._visual_exclusive_saved_user_pid = int(saved_user_front_pid)
            if app_name:
                self._visual_exclusive_app = str(app_name)
            self._visual_exclusive_owner_sid = eff_sid
            self._visual_exclusive_until_mono = now + dur
            old_t = self._visual_exclusive_timer
            if old_t is not None:
                try:
                    old_t.cancel()
                except Exception:
                    pass
            timer = threading.Timer(dur + 0.05, self._on_visual_exclusive_timer_fired)
            timer.daemon = True
            self._visual_exclusive_timer = timer
            timer.start()
        return True

    def extend_visual_exclusive_if_active(self, app_name: str = "", lease_sec: float = 60.0) -> bool:
        if not self.is_visual_exclusive_active():
            return False
        return self.begin_or_extend_visual_exclusive(app_name=app_name, lease_sec=lease_sec)

    def set_keep_target_frontmost(self, keep: bool = True) -> None:
        with self._lock:
            self._visual_exclusive_keep_frontmost = bool(keep)

    def downgrade_visual_exclusive_to_window_lock(self, hud: Any = None) -> bool:
        now = time.monotonic()
        app_name = ""
        with self._lock:
            if not self.is_visual_exclusive_active():
                return False
            if self._forced_mode == ExecutionMode.EXCLUSIVE_FOREGROUND:
                return False
            if not self.is_window_actively_locked_by_agent():
                return False
            was_dock_verified = (not self._verify_hud) or (
                self._dock_quartz_rect is not None and now < self._visible_dock_until
            )
            keep_saved_pid = self._visual_exclusive_saved_user_pid
            keep_front = self._visual_exclusive_keep_frontmost
            keep_owner = self._visual_exclusive_owner_sid
            app_name = self._visual_exclusive_app
            self._cancel_visual_exclusive_locked(clear_saved_pid=False)
            self._visual_exclusive_saved_user_pid = keep_saved_pid
            self._visual_exclusive_keep_frontmost = keep_front
            self._visual_exclusive_owner_sid = keep_owner
            self._visual_exclusive_app = app_name
            self._downgraded_from_visual_exclusive = True
            self._downgrade_shield_grace_until = (now + 0.45) if was_dock_verified else 0.0
        if hud is not None and getattr(hud, "enabled", False):
            with contextlib.suppress(Exception):
                hud.update_window_step(step_label="Agent 正在控制 · 思考下一步")
                hud.show_background(target=app_name)
        return True

    def end_visual_exclusive_takeover(
        self,
        reason: str = "ended",
        invoke_callback: bool = True,
        restore_previous_app: bool = True,
        session_id: str | None = None,
    ) -> int | None:
        cb = None
        now = time.monotonic()
        with self._lock:
            if session_id is not None and reason == "explicit_release":
                req_sid = normalize_session_token(session_id, fallback="local")
                cur_owner = self._visual_exclusive_owner_sid
                if (
                    cur_owner
                    and cur_owner != req_sid
                    and ((now < self._visual_exclusive_until_mono) or self._downgraded_from_visual_exclusive)
                ):
                    # 另一并行对话当前正持有视觉独占/降级会话，跳过误释放
                    return None
            self._paused_exclusive_snapshot = None
            had_active = (
                (self._visual_exclusive_until_mono > 0.0)
                or (self._visual_exclusive_saved_user_pid is not None)
                or self._downgraded_from_visual_exclusive
            )
            self._downgraded_from_visual_exclusive = False
            self._downgrade_shield_grace_until = 0.0
            saved_pid, app_name = self._cancel_visual_exclusive_locked(clear_saved_pid=True)
            if not restore_previous_app:
                saved_pid = None
            cb = self._visual_exclusive_end_callback
        if invoke_callback and had_active and cb is not None:
            try:
                cb(saved_pid, app_name)
            except Exception:
                pass
        return saved_pid

    def notify_human_input(self, mono_ts: float | None = None) -> None:
        ts = time.monotonic() if mono_ts is None else float(mono_ts)
        with self._lock:
            self._last_human_mono = ts
            if self._resume_lease_until_mono > 0 and (ts - self._resume_lease_granted_mono) > 0.08:
                self._resume_lease_until_mono = 0.0

    def grant_immediate_resume(self, lease_sec: float = 15.0) -> None:
        now = time.monotonic()
        with self._lock:
            if self._manual_paused:
                return
            self._resume_lease_granted_mono = now
            self._resume_lease_until_mono = now + max(1.0, float(lease_sec))

    @contextlib.contextmanager
    def privacy_shield(self):
        with self._lock:
            self._privacy_shield_depth += 1
            self._cancel_visual_exclusive_locked(clear_saved_pid=True)
        try:
            yield
        finally:
            with self._lock:
                self._privacy_shield_depth = max(0, self._privacy_shield_depth - 1)

    def is_privacy_shield_active(self) -> bool:
        with self._lock:
            return self._privacy_shield_depth > 0

    def get_mcp_event_source(self):
        if sys.platform != "darwin":
            return None
        with self._lock:
            if self._event_source is None:
                try:
                    import Quartz
                    src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStatePrivate)
                    if src is not None:
                        Quartz.CGEventSourceSetUserData(src, MCP_EVENT_MAGIC_TAG)
                    self._event_source = src
                except Exception:
                    self._event_source = None
            return self._event_source

    def mark_synthetic_event(self, cursor_pos: tuple[float, float] | None = None) -> None:
        with self._lock:
            self._last_mcp_synthetic_mono = time.monotonic()
            if cursor_pos is not None:
                self._last_mcp_cursor_pos = (float(cursor_pos[0]), float(cursor_pos[1]))


    def seconds_since_human_input(self) -> float:
        now = time.monotonic()
        with self._lock:
            provider = self._idle_seconds_provider if self._idle_seconds_provider is not None else _GLOBAL_DEFAULT_IDLE_PROVIDER
            tap_ok = self._tap_available
            last_human = self._last_human_mono
            last_synth = self._last_mcp_synthetic_mono

        if provider is not None:
            prov_val = max(0.0, float(provider()))
            if last_human > 0:
                return min(max(0.0, now - last_human), prov_val)
            return prov_val

        if os.environ.get("MCP_DISABLE_QUARTZ_HID_POLL", "").strip().lower() not in ("1", "true", "yes"):
            self.start_background_listener()

        if (tap_ok or sys.platform != "darwin") and last_human > 0:
            return max(0.0, now - last_human)

        if sys.platform == "darwin":
            self._ensure_hid_idle_sampler()
            deadline = time.monotonic() + 0.22
            while time.monotonic() < deadline:
                with self._lock:
                    sample_ts, sample_val = self._cached_hw_idle
                if sample_ts > 0.0 and (time.monotonic() - sample_ts) <= 1.2:
                    if now - last_synth < 1.5 and last_human > 0:
                        return max(0.0, now - last_human)
                    return max(0.0, sample_val)
                time.sleep(0.02)
            # Fail-safe degradation: without EventTap (`tap_ok=False`) or a fresh hardware HID sample,
            # never infer idle status from an old `last_human` timestamp; yield `0.0` -> coop_background.
            return 0.0
        return 9999.0

    def current_mode(self) -> ExecutionMode:
        now = time.monotonic()
        with self._lock:
            if self._manual_paused or self.is_window_takeover_active():
                return ExecutionMode.COOP_BACKGROUND
            if self._forced_mode is not None:
                return self._forced_mode
            if now < self._visual_exclusive_until_mono:
                return ExecutionMode.EXCLUSIVE_FOREGROUND
            if self.window_scoped_lock and self._controlled_windows:
                return ExecutionMode.COOP_BACKGROUND
            if now < self._resume_lease_until_mono:
                return ExecutionMode.EXCLUSIVE_FOREGROUND
        if self.seconds_since_human_input() < self.idle_threshold_sec:
            return ExecutionMode.COOP_BACKGROUND
        return ExecutionMode.EXCLUSIVE_FOREGROUND

    def is_user_active(self) -> bool:
        return self.current_mode() == ExecutionMode.COOP_BACKGROUND

    def has_human_intervened_since(self, step_started_mono: float) -> bool:
        with self._lock:
            if self._manual_paused or self.is_window_takeover_active():
                return True
            if time.monotonic() < self._visual_exclusive_until_mono:
                return False
            if self.window_scoped_lock and self._controlled_windows:
                return False
            last_human = self._last_human_mono
            if self._resume_lease_until_mono > time.monotonic() and (last_human - self._resume_lease_granted_mono) <= 0.08:
                return False
        return last_human > step_started_mono

    def check_instant_yield(self, step_started_mono: float) -> None:
        if self.has_human_intervened_since(step_started_mono):
            raise HumanYieldInterrupt("用户点击了窗口「接管」或开启手动暂停，Agent 已立即让出控制权")

    def wait_if_window_taken_over(
        self,
        hud: Any = None,
        target_label: str = "",
        window_id: int | None = None,
        max_pause_sec: float = 120.0,
        poll_interval_sec: float = 0.04,
    ) -> bool:
        self.check_not_stopped()
        if hud is not None:
            if hud.consume_cancel_signal():
                self.unregister_controlled_window(None)
                hud.unlock_all_windows()
                hud.hide()
                raise HumanYieldInterrupt("用户点击「终止任务」停止了当前 Agent 操作")
            tk_wid = hud.consume_takeover_window_id()
            if tk_wid is not None:
                self.set_window_takeover(True, window_id=(tk_wid if tk_wid > 0 else None), hud=hud)

        if not (self.is_window_takeover_active(window_id) or self.is_manual_paused()):
            return False

        deadline = time.monotonic() + max(0.5, float(max_pause_sec))
        while time.monotonic() < deadline:
            self.check_not_stopped()
            if hud is not None:
                if hud.consume_cancel_signal():
                    self.unregister_controlled_window(None)
                    hud.unlock_all_windows()
                    hud.hide()
                    raise HumanYieldInterrupt("用户点击「终止任务」停止了当前 Agent 操作")
                rel_wid = hud.consume_release_window_id()
                if rel_wid is not None and rel_wid > 0:
                    self.set_window_takeover(False, window_id=rel_wid, hud=hud)
                elif hud.consume_resume_signal() or rel_wid == 0:
                    self.set_window_takeover(False)
                    hud.set_window_takeover(False)
            if not (self.is_window_takeover_active(window_id) or self.is_manual_paused()):
                return True
            time.sleep(max(0.015, float(poll_interval_sec)))

        raise HumanYieldInterrupt(f"用户接管目标窗口超过 {max_pause_sec:.0f}s 未交还控制权，已安全结束本轮动作序列")

    def yield_until_human_returns(
        self,
        step_started_mono: float,
        hud: Any = None,
        target_label: str = "",
        max_pause_sec: float = 55.0,
        poll_interval_sec: float = 0.035,
    ) -> tuple[float, bool]:
        if self.window_scoped_lock and self._controlled_windows:
            resumed = self.wait_if_window_taken_over(hud=hud, target_label=target_label, max_pause_sec=max_pause_sec, poll_interval_sec=poll_interval_sec)
            return (time.monotonic() if resumed else step_started_mono), resumed

        if not self.has_human_intervened_since(step_started_mono):
            return step_started_mono, False

        is_manual = self.is_manual_paused()
        if hud is not None:
            if hud.consume_cancel_signal():
                raise HumanYieldInterrupt("用户已终止当前动作序列")
            hud.show_paused(
                progress=0.0,
                subtitle="⌃⌥Space 继续" if is_manual else "松手即续",
                manual=is_manual,
            )

        deadline = time.monotonic() + max(0.2, float(max_pause_sec))
        target_idle = self.auto_resume_idle_sec

        while time.monotonic() < deadline:
            self.check_not_stopped()
            is_manual = self.is_manual_paused()
            if hud is not None:
                if hud.consume_cancel_signal():
                    hud.hide()
                    raise HumanYieldInterrupt("用户点击胶囊取消了当前动作序列")
                if hud.consume_resume_signal():
                    self.set_manual_pause(False)
                    self.grant_immediate_resume()
                    hud.set_manual_paused_flag(False)
                    hud.show_exclusive(target=target_label)
                    return time.monotonic(), True

            if not is_manual:
                idle = self.seconds_since_human_input()
                if idle >= target_idle:
                    self.grant_immediate_resume()
                    if hud is not None:
                        hud.show_exclusive(target=target_label)
                    return time.monotonic(), True

                if hud is not None:
                    prog = min(1.0, max(0.0, (idle - 0.25) / max(0.15, target_idle - 0.25))) if idle > 0.25 else 0.0
                    hud.show_paused(progress=prog, subtitle="松手即续", manual=False)

            time.sleep(max(0.01, float(poll_interval_sec)))

        if hud is not None:
            hud.show_background(target=target_label)
        raise HumanYieldInterrupt(f"真人持续接管或锁定暂停超过 {max_pause_sec:.0f}s，已安全让出当前前台序列")


    def status_snapshot(self) -> dict:
        idle_s = round(self.seconds_since_human_input(), 2)
        mode = self.current_mode()
        now = time.monotonic()
        with self._lock:
            lease_rem = max(0.0, round(self._resume_lease_until_mono - now, 2))
            shield = self._privacy_shield_depth > 0
            self._auto_clear_expired_stopped_pause_locked()
            mp = self._manual_paused
            sleep_guarded = self._sleep_guard_depth > 0
            win_list = [
                {
                    **v,
                    "owner_sessions": sorted(str(s) for s in (v.get("owner_sessions") or ()) if str(s)),
                }
                for v in self._controlled_windows.values()
            ]
            v_auto = self._visual_exclusive_auto_enabled
            v_rem = max(0.0, round(self._visual_exclusive_until_mono - now, 2))
            v_active = (not mp) and (not self.is_window_takeover_active()) and (self._forced_mode != ExecutionMode.COOP_BACKGROUND) and (now < self._visual_exclusive_until_mono)
            v_app = self._visual_exclusive_app if v_active else ""
            v_owner = self._visual_exclusive_owner_sid if v_active else ""
        return {
            "mode": str(mode),
            "active_lock_scope": self.active_lock_scope(),
            "window_scoped_lock": self.window_scoped_lock,
            "controlled_windows": win_list,
            "locked_window_ids": sorted(self.actively_locked_window_ids()),
            "effective_locked_window_ids": sorted(self.effective_locked_window_ids(now)),
            "manual_paused": mp,
            "idle_sleep_prevented": sleep_guarded,
            "seconds_since_human_input": idle_s,
            "idle_threshold_sec": self.idle_threshold_sec,
            "auto_resume_idle_sec": self.auto_resume_idle_sec,
            "immediate_resume_lease_remaining_sec": lease_rem,
            "privacy_shield_active": shield,
            "event_tap_active": self._tap_available,
            "event_tap_key_filtering": self._tap_filtering,
            "event_tap_reenable_count": self._tap_reenable_count,
            "forced_mode": str(self._forced_mode) if self._forced_mode else None,
            "visual_exclusive_takeover": {
                "auto_enabled": v_auto,
                "active": v_active,
                "full_input_lock_active": bool(self.can_filter_desktop_input() and self._tap_filtering),
                "app": v_app,
                "owner_session": v_owner,
                "remaining_sec": v_rem if v_active else 0.0,
            },
        }

__all__ = [
    "CG_EVENT_TAP_DISABLED_BY_TIMEOUT",
    "CG_EVENT_TAP_DISABLED_BY_USER_INPUT",
    "CG_FLAG_MASK_ALTERNATE",
    "CG_FLAG_MASK_COMMAND",
    "CG_FLAG_MASK_CONTROL",
    "CG_FLAG_MASK_SHIFT",
    "DoubleEscapeTracker",
    "ESCAPE_VIRTUAL_KEYCODE",
    "ExecutionMode",
    "HumanYieldInterrupt",
    "LockScopeMode",
    "MCP_EVENT_MAGIC_TAG",
    "SPACE_VIRTUAL_KEYCODE",
    "SYSTEM_OVERLAY_OWNERS_LOW",
    "_extract_cg_or_dict_window_fields",
    "handle_cg_event_tap_event",
    "hit_test_live_hud_controls",
    "hit_test_topmost_window_entry",
    "hit_test_topmost_window_id",
    "is_emergency_unlock_hotkey_event",
    "is_point_in_native_window_menu_popup",
    "is_point_in_window_chrome_passthrough_zone",
    "is_toggle_pause_hotkey_event",
    "resolve_frontmost_window_id_for_pid",
    "should_block_human_input_during_full_lock",
    "should_block_human_key_for_locked_window",
    "should_block_human_pointer_for_locked_windows",
    "PresenceHidMixin",
    "normalize_session_token",
    "resolve_effective_session_id",
    "_GLOBAL_DEFAULT_IDLE_PROVIDER",
    "PresenceCoordinator",
]
