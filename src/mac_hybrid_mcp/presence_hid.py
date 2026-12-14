"""macOS Quartz CGEventTap 硬件监听线程、后台非阻塞 HID 空闲采样器与微时间片焦点借用混入层。"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import threading
import time
from typing import Any

from .presence_events import (
    CG_EVENT_TAP_DISABLED_BY_TIMEOUT,
    CG_EVENT_TAP_DISABLED_BY_USER_INPUT,
    ESCAPE_VIRTUAL_KEYCODE,
    HumanYieldInterrupt,
    MCP_EVENT_MAGIC_TAG,
    handle_cg_event_tap_event,
    hit_test_topmost_window_entry,
    is_emergency_unlock_hotkey_event,
    is_point_in_native_window_menu_popup,
    is_point_in_window_chrome_passthrough_zone,
    resolve_frontmost_window_id_for_pid,
    should_block_human_input_during_full_lock,
    should_block_human_key_for_locked_window,
    should_block_human_pointer_for_locked_windows,
)


class PresenceHidMixin:
    """封装 Quartz/AppKit 底层硬件事件监听与微时间片窗口借用逻辑，与核心状态机解耦。"""

    def start_background_listener(self) -> None:
        if sys.platform != "darwin":
            return
        with self._lock:
            if self._tap_started:
                return
            self._tap_started = True

        def _tap_loop() -> None:
            try:
                import AppKit
                import CoreFoundation as CF
                import Quartz

                mask = (
                    Quartz.CGEventMaskBit(Quartz.kCGEventMouseMoved)
                    | Quartz.CGEventMaskBit(Quartz.kCGEventLeftMouseDown)
                    | Quartz.CGEventMaskBit(Quartz.kCGEventLeftMouseUp)
                    | Quartz.CGEventMaskBit(Quartz.kCGEventRightMouseDown)
                    | Quartz.CGEventMaskBit(Quartz.kCGEventRightMouseUp)
                    | Quartz.CGEventMaskBit(Quartz.kCGEventLeftMouseDragged)
                    | Quartz.CGEventMaskBit(Quartz.kCGEventRightMouseDragged)
                    | Quartz.CGEventMaskBit(Quartz.kCGEventOtherMouseDown)
                    | Quartz.CGEventMaskBit(Quartz.kCGEventOtherMouseUp)
                    | Quartz.CGEventMaskBit(Quartz.kCGEventOtherMouseDragged)
                    | Quartz.CGEventMaskBit(Quartz.kCGEventScrollWheel)
                    | Quartz.CGEventMaskBit(Quartz.kCGEventKeyDown)
                    | Quartz.CGEventMaskBit(Quartz.kCGEventKeyUp)
                    | Quartz.CGEventMaskBit(Quartz.kCGEventFlagsChanged)
                    | (1 << 14)
                    | (1 << 29)
                    | (1 << 30)
                    | (1 << 31)
                    | (1 << 32)
                )
                tap_holder: dict[str, Any] = {"tap": None, "active_filter": False}

                def _enable_tap(t_obj, flag: bool) -> None:
                    Quartz.CGEventTapEnable(t_obj, flag)
                    with self._lock:
                        self._tap_reenable_count += 1

                def _get_tag(ev) -> int:
                    return int(Quartz.CGEventGetIntegerValueField(ev, Quartz.kCGEventSourceUserData))

                def _on_human() -> None:
                    self.notify_human_input()

                def _callback(_proxy, _etype, event, _refcon):
                    try:
                        etype_i = int(_etype)
                        is_key_ev = etype_i in (int(Quartz.kCGEventKeyDown), int(Quartz.kCGEventKeyUp))
                        ev_tag = _get_tag(event) if event is not None else 0
                        is_hotkey = False
                        if etype_i in (CG_EVENT_TAP_DISABLED_BY_TIMEOUT, CG_EVENT_TAP_DISABLED_BY_USER_INPUT, -2, -1):
                            if tap_holder["tap"] is not None:
                                _enable_tap(tap_holder["tap"], True)
                            return event

                        full_locked = self.is_full_input_lock_active()
                        if (
                            etype_i == int(Quartz.kCGEventKeyDown)
                            and event is not None
                            and ev_tag != MCP_EVENT_MAGIC_TAG
                        ):
                            kc = int(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventKeycode))
                            fl = int(Quartz.CGEventGetFlags(event))
                            hotkey = is_emergency_unlock_hotkey_event(kc, fl)
                            esc = full_locked and kc == ESCAPE_VIRTUAL_KEYCODE and self.can_filter_desktop_input()
                            if (hotkey or esc) and Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventAutorepeat):
                                return None if tap_holder["active_filter"] else event
                            if hotkey:
                                is_hotkey = True
                                self._esc_tracker.reset()
                                if full_locked:
                                    self.end_visual_exclusive_takeover(reason="emergency_unlock", invoke_callback=False)
                                cb = self._hotkey_callback
                                if cb is not None:
                                    cb()
                                if tap_holder["active_filter"]:
                                    return None
                                return event
                            if esc:
                                esc_res = self._esc_tracker.press()
                                if esc_res == "unlock":
                                    self.end_visual_exclusive_takeover(reason="emergency_unlock", invoke_callback=False)
                                    cb = self._hotkey_callback
                                    if cb is not None:
                                        cb()
                                else:
                                    arm_cb = self._esc_armed_callback
                                    if arm_cb is not None:
                                        arm_cb()
                                if tap_holder["active_filter"]:
                                    return None
                                return event

                        def _fast_onscreen_windows() -> tuple[list[dict[str, Any]], set[int]]:
                            now_q = time.monotonic()
                            cached_ts, cached_w = self._cg_win_cache
                            if (now_q - cached_ts) > 0.022 or not cached_w:
                                raw_w = Quartz.CGWindowListCopyWindowInfo(
                                    Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
                                    Quartz.kCGNullWindowID,
                                )
                                cached_w = list(raw_w or [])
                                self._cg_win_cache = (now_q, cached_w)
                            from .macos.ax import get_internal_excluded_pids
                            return cached_w, get_internal_excluded_pids()

                        # v1.2.1: 硬件级 HUD 胶囊直通点击分发
                        if tap_holder["active_filter"] and event is not None and ev_tag != MCP_EVENT_MAGIC_TAG:
                            if etype_i == int(Quartz.kCGEventLeftMouseDown):
                                self._hud_button_pointer_down = False
                                self._hud_bar_drag_pointer_down = False
                                loc_h = Quartz.CGEventGetLocation(event)
                                hx, hy = float(loc_h.x), float(loc_h.y)
                                may_hit, needs_z = self.may_hit_live_hud_controls(hx, hy)
                                if may_hit:
                                    w_entries, ex_pids = _fast_onscreen_windows() if needs_z else (None, None)
                                    hud_hit = self.hit_test_hud_control_at(
                                        hx, hy, window_entries=w_entries, excluded_pids=ex_pids
                                    )
                                    if hud_hit is not None:
                                        if hud_hit["hit"] == "button":
                                            self._hud_button_pointer_down = True
                                            self._dispatch_live_hud_button_click(
                                                hud_hit["event"], hud_hit["window_id"]
                                            )
                                            return None
                                        self._hud_bar_drag_pointer_down = True
                                        return event
                            elif etype_i == int(Quartz.kCGEventLeftMouseDragged):
                                if self._hud_button_pointer_down:
                                    return None
                                if self._hud_bar_drag_pointer_down:
                                    return event
                            elif etype_i == int(Quartz.kCGEventLeftMouseUp):
                                if self._hud_button_pointer_down:
                                    self._hud_button_pointer_down = False
                                    return None
                                if self._hud_bar_drag_pointer_down:
                                    self._hud_bar_drag_pointer_down = False
                                    return event

                        # 全机锁控生效期间
                        if full_locked and self.can_filter_desktop_input() and tap_holder["active_filter"] and event is not None and ev_tag != MCP_EVENT_MAGIC_TAG:
                            is_mouse_move = etype_i == int(Quartz.kCGEventMouseMoved)
                            is_left_down = etype_i == int(Quartz.kCGEventLeftMouseDown)
                            is_left_drag = etype_i == int(Quartz.kCGEventLeftMouseDragged)
                            is_left_up = etype_i == int(Quartz.kCGEventLeftMouseUp)
                            is_other_click = etype_i in (
                                int(Quartz.kCGEventRightMouseDown),
                                int(Quartz.kCGEventRightMouseUp),
                                int(Quartz.kCGEventOtherMouseDown),
                                int(Quartz.kCGEventOtherMouseUp),
                            )
                            if is_mouse_move:
                                return event
                            if is_left_down:
                                loc = Quartz.CGEventGetLocation(event)
                                if self.is_point_in_dock_rect(float(loc.x), float(loc.y)):
                                    self._dock_pointer_down = True
                                    return event
                                self._dock_pointer_down = False
                            elif is_left_drag:
                                if self._dock_pointer_down:
                                    return event
                            elif is_left_up:
                                if self._dock_pointer_down:
                                    self._dock_pointer_down = False
                                    return event
                                loc = Quartz.CGEventGetLocation(event)
                                if self.is_point_in_dock_rect(float(loc.x), float(loc.y)):
                                    return event
                            elif is_other_click:
                                loc = Quartz.CGEventGetLocation(event)
                                if self.is_point_in_dock_rect(float(loc.x), float(loc.y)):
                                    return event
                            if should_block_human_input_during_full_lock(
                                ev_tag, full_locked, is_unlock_escape=is_hotkey
                            ):
                                return None

                        # v1.2.3 窗口独占模式 (window_exclusive)：精准拦截对受锁窗口正文区的误操作，同时放行左上角红绿灯缩放/全屏菜单与顶部标题栏原生拖拽！
                        if (not full_locked) and tap_holder["active_filter"] and event is not None and ev_tag != MCP_EVENT_MAGIC_TAG:
                            is_left_down_w = etype_i == int(Quartz.kCGEventLeftMouseDown)
                            is_any_mouse_down = etype_i in (
                                int(Quartz.kCGEventLeftMouseDown),
                                int(Quartz.kCGEventRightMouseDown),
                                int(Quartz.kCGEventOtherMouseDown),
                            )
                            is_any_mouse_drag = etype_i in (
                                int(Quartz.kCGEventLeftMouseDragged),
                                int(Quartz.kCGEventRightMouseDragged),
                                int(Quartz.kCGEventOtherMouseDragged),
                            )
                            is_any_mouse_up = etype_i in (
                                int(Quartz.kCGEventLeftMouseUp),
                                int(Quartz.kCGEventRightMouseUp),
                                int(Quartz.kCGEventOtherMouseUp),
                            )
                            is_scroll_ev = etype_i == int(Quartz.kCGEventScrollWheel)

                            if is_any_mouse_down:
                                self._blocked_window_pointer_down = False
                                self._window_bar_pointer_down = False
                                self._window_chrome_drag_active = False
                                self._user_pointer_drag_active = False
                                locked_wids = self.effective_locked_window_ids()
                                if locked_wids:
                                    loc = Quartz.CGEventGetLocation(event)
                                    lx, ly = float(loc.x), float(loc.y)
                                    if self.is_point_in_any_control_rect(lx, ly):
                                        self._window_bar_pointer_down = True
                                        return event
                                    wins_now, excl_pids = _fast_onscreen_windows()
                                    if is_left_down_w and is_point_in_native_window_menu_popup(lx, ly, wins_now, excluded_pids=excl_pids):
                                        self._window_chrome_drag_active = True
                                        return event
                                    top_hit = hit_test_topmost_window_entry(lx, ly, wins_now, excluded_pids=excl_pids)
                                    if top_hit is not None and int(top_hit[0]) in locked_wids:
                                        if is_left_down_w and is_point_in_window_chrome_passthrough_zone(lx, ly, top_hit[1]):
                                            self._window_chrome_drag_active = True
                                            return event
                                        self._blocked_window_pointer_down = True
                                        self._emit_blocked_window_bump(int(top_hit[0]))
                                        return None
                                self._user_pointer_drag_active = True
                            elif is_any_mouse_drag:
                                if self._window_chrome_drag_active:
                                    return event
                                if self._window_bar_pointer_down:
                                    return event
                                if self._blocked_window_pointer_down:
                                    return None
                            elif is_any_mouse_up:
                                if self._window_chrome_drag_active:
                                    self._window_chrome_drag_active = False
                                    return event
                                if self._window_bar_pointer_down:
                                    self._window_bar_pointer_down = False
                                    return event
                                if self._blocked_window_pointer_down:
                                    self._blocked_window_pointer_down = False
                                    return None
                                self._user_pointer_drag_active = False
                            elif is_scroll_ev and not self._user_pointer_drag_active and not self._window_chrome_drag_active:
                                locked_wids = self.effective_locked_window_ids()
                                if locked_wids:
                                    loc = Quartz.CGEventGetLocation(event)
                                    lx, ly = float(loc.x), float(loc.y)
                                    if not self.is_point_in_any_control_rect(lx, ly):
                                        wins_now, excl_pids = _fast_onscreen_windows()
                                        blocked_wid = should_block_human_pointer_for_locked_windows(
                                            ev_tag, lx, ly, locked_wids, wins_now, excluded_pids=excl_pids, in_control_bar=False
                                        )
                                        if blocked_wid is not None:
                                            self._emit_blocked_window_bump(blocked_wid)
                                            return None

                            if is_key_ev:
                                locked_wids = self.effective_locked_window_ids()
                                locked_pids = self.actively_locked_pids()
                                if locked_wids and locked_pids:
                                    front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
                                    f_pid = int(front.processIdentifier()) if front is not None else None
                                    if f_pid and f_pid in locked_pids:
                                        wins_now, excl_pids = _fast_onscreen_windows()
                                        f_wid = resolve_frontmost_window_id_for_pid(f_pid, wins_now, excluded_pids=excl_pids)
                                        if should_block_human_key_for_locked_window(
                                            ev_tag,
                                            f_pid,
                                            locked_pids,
                                            True,
                                            is_hotkey_toggle=is_hotkey,
                                            frontmost_window_id=f_wid,
                                            locked_window_ids=locked_wids,
                                        ):
                                            if etype_i == int(Quartz.kCGEventKeyDown):
                                                kc_w = int(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventKeycode))
                                                if kc_w == ESCAPE_VIRTUAL_KEYCODE and not Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventAutorepeat):
                                                    if self._esc_tracker.press() == "unlock":
                                                        cb_hk = self._hotkey_callback
                                                        if cb_hk is not None:
                                                            cb_hk()
                                                        return None
                                                if f_wid:
                                                    self._emit_blocked_window_bump(int(f_wid))
                                            return None

                        handle_cg_event_tap_event(
                            etype_i,
                            event,
                            tap_holder["tap"],
                            _enable_tap,
                            _get_tag,
                            _on_human,
                        )
                    except Exception:
                        pass
                    return event

                tap = Quartz.CGEventTapCreate(
                    Quartz.kCGHIDEventTap,
                    Quartz.kCGHeadInsertEventTap,
                    Quartz.kCGEventTapOptionDefault,
                    mask,
                    _callback,
                    None,
                )
                active_filter = tap is not None
                if tap is None:
                    tap = Quartz.CGEventTapCreate(
                        Quartz.kCGHIDEventTap,
                        Quartz.kCGHeadInsertEventTap,
                        Quartz.kCGEventTapOptionListenOnly,
                        mask,
                        _callback,
                        None,
                    )
                if tap is None:
                    return
                tap_holder["tap"] = tap
                tap_holder["active_filter"] = active_filter
                src = CF.CFMachPortCreateRunLoopSource(None, tap, 0)
                loop = CF.CFRunLoopGetCurrent()
                CF.CFRunLoopAddSource(loop, src, CF.kCFRunLoopCommonModes)
                Quartz.CGEventTapEnable(tap, True)
                with self._lock:
                    self._tap_available = True
                    self._tap_filtering = active_filter
                    hw_idle = float(
                        Quartz.CGEventSourceSecondsSinceLastEventType(
                            Quartz.kCGEventSourceStateHIDSystemState,
                            Quartz.kCGAnyInputEventType,
                        )
                    )
                    self._last_human_mono = max(0.0, time.monotonic() - hw_idle)
                CF.CFRunLoopRun()
            except Exception:
                with self._lock:
                    self._tap_available = False

        t = threading.Thread(target=_tap_loop, name="mcp-human-presence-tap", daemon=True)
        t.start()

    def _ensure_hid_idle_sampler(self) -> None:
        if sys.platform != "darwin":
            return
        if os.environ.get("MCP_DISABLE_QUARTZ_HID_POLL", "").strip().lower() in ("1", "true", "yes"):
            return
        with self._lock:
            if self._hid_sampler_started:
                return
            self._hid_sampler_started = True

        def _sample_loop() -> None:
            while True:
                try:
                    import Quartz
                    with self._lock:
                        last_pos = self._last_mcp_cursor_pos
                    cur_ev = Quartz.CGEventCreate(None)
                    moved = False
                    if cur_ev is not None and last_pos is not None:
                        pt = Quartz.CGEventGetLocation(cur_ev)
                        if abs(pt.x - last_pos[0]) > 6.0 or abs(pt.y - last_pos[1]) > 6.0:
                            moved = True
                            now_m = time.monotonic()
                            self.notify_human_input(now_m)
                            with self._lock:
                                self._last_mcp_cursor_pos = (float(pt.x), float(pt.y))
                                self._cached_hw_idle = (now_m, 0.0)
                    if not moved:
                        hw_val = float(
                            Quartz.CGEventSourceSecondsSinceLastEventType(
                                Quartz.kCGEventSourceStateHIDSystemState,
                                Quartz.kCGAnyInputEventType,
                            )
                        )
                        with self._lock:
                            self._cached_hw_idle = (time.monotonic(), max(0.0, hw_val))
                except Exception:
                    pass
                time.sleep(0.15)

        threading.Thread(target=_sample_loop, name="mcp-hid-idle-sampler", daemon=True).start()

    def pulse_display_wake(self, seconds: int = 5) -> None:
        if sys.platform != "darwin":
            return
        now = time.monotonic()
        with self._lock:
            if self._wake_proc is not None:
                if self._wake_proc.poll() is None and (now - self._last_wake_mono) < max(1.0, seconds - 1.5):
                    return
            self._last_wake_mono = now
            try:
                self._wake_proc = subprocess.Popen(
                    ["/usr/bin/caffeinate", "-u", "-t", str(max(2, int(seconds)))],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError:
                self._wake_proc = None

    @contextlib.contextmanager
    def opportunistic_micro_slice(self, target_pid: int | None = None, activate_app: bool = False):
        if sys.platform != "darwin":
            yield
            return

        if self.is_manual_paused() or self.is_window_takeover_active():
            deadline = time.monotonic() + self.micro_slice_wait_timeout_sec
            while self.is_manual_paused() or self.is_window_takeover_active():
                self.check_not_stopped()
                if time.monotonic() >= deadline:
                    raise HumanYieldInterrupt(
                        f"用户接管窗口或锁定暂停超过 {self.micro_slice_wait_timeout_sec:.0f}s，已暂缓当前动作"
                    )
                time.sleep(0.05)

        self.require_available()
        orig_pos: tuple[float, float] | None = None
        try:
            import AppKit
            import Quartz

            ev = Quartz.CGEventCreate(None) if hasattr(Quartz, "CGEventCreate") else None
            if ev is not None and hasattr(Quartz, "CGEventGetLocation"):
                pt = Quartz.CGEventGetLocation(ev)
                orig_pos = (float(pt.x), float(pt.y))

            if activate_app and target_pid and target_pid > 0:
                prev_app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
                prev_pid = int(prev_app.processIdentifier()) if prev_app is not None else -1
                if prev_pid != int(target_pid):
                    t_app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(int(target_pid))
                    if t_app is not None and not t_app.isTerminated():
                        t_app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
                        time.sleep(0.022)
            yield
        finally:
            try:
                import Quartz
                if orig_pos is not None and hasattr(Quartz, "CGWarpMouseCursorPosition"):
                    self.mark_synthetic_event(orig_pos)
                    Quartz.CGWarpMouseCursorPosition(orig_pos)
            except Exception:
                pass
