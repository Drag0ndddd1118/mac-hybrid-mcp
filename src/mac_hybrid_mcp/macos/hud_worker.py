"""纯 PyObjC 原生 macOS Apple Intelligence 三级液态玻璃流光护盾与灵动胶囊渲染器（v1.2.3）：
1. 三级液态玻璃四周流光特效（完全退出 / 真人临时接管 / AI 正在控制）+ ~0.28s 60FPS 丝滑状态过渡：
   - 完全退出（`presence=0.0, boost=0.0`）：流光平滑收束淡出至 0% 后卸载窗口；
   - 真人临时接管（`presence=1.0, boost=0.0`）：1:1 保持柔和基准四周流光（22..40pt 内晕 + 2.0pt 珍珠折射边 + 0% 中心暗化），鼠标键盘 100% 零延迟直通，与完全退出清晰区分；
   - AI 正在控制（`presence=1.0, boost=1.0`）：叠加 54..96pt 宽域双逆向流光晕层（`_deep_host`），四周流光强度更高、向内扩散范围更广（+ 2.85pt 高亮折射边）；
2. 台前调度（Stage Manager）同 Space 切出零残留 + 应用激活 0.6s 60Hz 唤醒加速与即时 Z-Order 置顶（零消失闪烁）；
3. 纯视觉 GPU 流光层穿透（`event_tap_active` 时 `shield_win` 全程 `ignoresMouseEvents=True`），100% 释放左上角红绿灯悬停全屏菜单与顶部标题栏原生拖拽。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from typing import Any
from urllib.parse import urlparse


def _should_hide_from_capture() -> bool:
    """默认 False（允许 macOS 屏幕共享与远程桌面客户端正常看到 HUD）；设置 MCP_HUD_HIDE_FROM_CAPTURE=1 可启用硬件级 NSWindowSharingNone 隐身。"""
    return os.environ.get("MCP_HUD_HIDE_FROM_CAPTURE", "0").strip().lower() in ("1", "true", "yes", "on")


from .. import control_strings as strings
from .hud_worker_capsule import build_capsule_overlay_view_class
from .hud_worker_views import build_hud_shield_and_aura_components
from .hud import (
    SEMANTIC_AURA_COLORS,
    classify_window_bounds_delta,
    compute_aura_tier_targets,
    compute_embedded_window_dock_rect,
    compute_notch_safe_capsule_y,
    compute_optimal_hud_tick_interval_sec,
    convert_quartz_point_to_cocoa,
    convert_quartz_rect_to_cocoa,
    dock_breath,
    dock_exit_frame,
    reconcile_space_locked_window_bounds,
    select_screen_index_for_quartz_point,
    smooth_step,
    step_critically_damped_spring,
)


def run_macos_hud_worker() -> int:
    if sys.platform != "darwin":
        return 0

    import AppKit
    import Foundation
    import Quartz
    import objc

    lang = strings.language()

    def tr(text):
        return strings.label(text, lang)

    DOT_COLORS: dict[str, tuple[float, float, float]] = {
        **SEMANTIC_AURA_COLORS,
        "hidden": (0.55, 0.58, 0.64),
    }

    def _emit_event(name: str, window_id: int | None = None, extra: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"event": name}
        if window_id is not None and int(window_id) > 0:
            payload["window_id"] = int(window_id)
        if extra:
            payload.update(extra)
        sys.stdout.write(json.dumps(payload) + "\n")
        sys.stdout.flush()

    CapsuleOverlayView = build_capsule_overlay_view_class(AppKit=AppKit, Foundation=Foundation, Quartz=Quartz, objc=objc, lang=lang, DOT_COLORS=DOT_COLORS, _emit_event=_emit_event)
    _views = build_hud_shield_and_aura_components(AppKit=AppKit, Foundation=Foundation, Quartz=Quartz, objc=objc, CapsuleOverlayView=CapsuleOverlayView, _should_hide_from_capture=_should_hide_from_capture)
    AuraFrameView = _views.AuraFrameView
    NonKeyOverlayPanel = _views.NonKeyOverlayPanel
    RippleCanvasView = _views.RippleCanvasView
    ShieldSlot = _views.ShieldSlot
    _apply_continuous_pill_layer = _views._apply_continuous_pill_layer
    _build_menubar_dot_image = _views._build_menubar_dot_image
    _pin_capsule = _views._pin_capsule
    _query_all_live_quartz_windows = _views._query_all_live_quartz_windows
    _query_single_quartz_window_bounds = _views._query_single_quartz_window_bounds
    _sl_bind_windows_to_space = _views._sl_bind_windows_to_space
    _sl_get_active_space = _views._sl_get_active_space
    _sl_get_window_spaces = _views._sl_get_window_spaces
    _sl_is_display_animating = _views._sl_is_display_animating

    class HudCoordinator(Foundation.NSObject):
        def init(self):
            self = objc.super(HudCoordinator, self).init()
            if self is not None:
                self._lock = threading.Lock()
                self._target_payload: dict = {
                    "state": "hidden",
                    "visible": False,
                    "aura": False,
                    "aura_mode": "exited",
                    "aura_scale": 1.0,
                    "aura_rgb": [0.85, 0.88, 0.94],
                    "interactive": False,
                    "title": "",
                    "subtitle": "",
                    "actions": [],
                    "progress": 0.0,
                    "target_point": None,
                    "public_url": "",
                    "manual_paused": False,
                    "has_bearer_config": False,
                    "parallel_tasks": 1,
                    "managed_ai_tabs": 0,
                    "tunnel_provider": "",
                    "locked_window": None,
                    "locked_windows": [],
                    "event_tap_active": False,
                }
                self._shield_slots: dict[int, ShieldSlot] = {}
                self._synthetic_passthrough = False
                self._ripple_start_mono = 0.0
                self._ripple_quartz_xy: tuple[float, float] | None = None
                self._aura_alpha = 0.0
                self._aura_vel = 0.0
                self._aura_presence = 0.0
                self._aura_presence_vel = 0.0
                self._aura_boost = 0.0
                self._aura_boost_vel = 0.0
                self._aura_rgb = [0.85, 0.88, 0.94]
                self._capsule_alpha = 0.0
                self._capsule_width = 210.0
                self._last_tick_mono = time.monotonic()
                self._timer = None
                self._current_timer_dt: float | None = None
                self._local_mute_overlay = False
                self._last_menubar_state = ""
                self._public_url = ""
                self._has_bearer_cfg = False
                self._last_emitted_dock_rect: tuple[int, int, int, int] | None = None
                self._dock_drag_offset: list[float] = [0.0, 0.0]
                self._dock_visible = False
                self._dock_exit = None
                self._dock_entry = None
                self._dock_width_key = None
                self._dock_geometry = None
                self._dock_anchor = None
                self._inner_geometry = None
                self._reduce_motion = False
                self._pulse_origin = time.monotonic()
                self._pending_click_until = 0.0
                self._last_heartbeat = 0.0
                self._visible_windows = []
                self._visible_window_control_rects: dict[str, list[float]] = {}
                self._live_hud_controls: list[dict[str, Any]] = []
                self._pending_nudge_wids: set[int] = set()
                self._last_active_space: int = 0
                self._space_anim_until: float = 0.0
                self._wake_boost_until: float = 0.0
                self._drag_boost_until: float = 0.0
                self._last_hid_drag_sync_mono: float = 0.0
                self._setup_windows()
                self._setup_menubar_and_hotkey()
            return self

        def _setup_menubar_and_hotkey(self) -> None:
            bar = AppKit.NSStatusBar.systemStatusBar()
            self.status_item = bar.statusItemWithLength_(AppKit.NSVariableStatusItemLength)
            if self.status_item.button() is not None:
                self.status_item.button().setImage_(_build_menubar_dot_image(DOT_COLORS["hidden"], active=False))

            menu = AppKit.NSMenu.alloc().initWithTitle_("MCP")
            menu.setAutoenablesItems_(False)

            self.mi_status = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("状态 · 就绪", None, "")
            self.mi_status.setEnabled_(False)
            menu.addItem_(self.mi_status)

            self.mi_tunnel = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("隧道 · 本地模式", None, "")
            self.mi_tunnel.setEnabled_(False)
            menu.addItem_(self.mi_tunnel)
            menu.addItem_(AppKit.NSMenuItem.separatorItem())

            self.mi_toggle = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("接管 / 暂停 AI 控制", "onTogglePause:", " ")
            self.mi_toggle.setKeyEquivalentModifierMask_(AppKit.NSEventModifierFlagControl | AppKit.NSEventModifierFlagOption)
            self.mi_toggle.setTarget_(self)
            menu.addItem_(self.mi_toggle)
            self.mi_stop = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("终止任务", "onStop:", "")
            self.mi_stop.setTarget_(self)
            self.mi_stop.setEnabled_(False)
            menu.addItem_(self.mi_stop)

            self.mi_clean_tabs = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("清理 AI 后台标签页", "onCleanupAiTabs:", "")
            self.mi_clean_tabs.setTarget_(self)
            menu.addItem_(self.mi_clean_tabs)

            self.mi_reconnect = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("重连公网隧道", "onReconnectTunnel:", "")
            self.mi_reconnect.setTarget_(self)
            self.mi_reconnect.setEnabled_(False)
            menu.addItem_(self.mi_reconnect)
            menu.addItem_(AppKit.NSMenuItem.separatorItem())

            self.mi_copy = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("复制远程 /mcp 地址", "onCopyUrl:", "")
            self.mi_copy.setTarget_(self)
            self.mi_copy.setEnabled_(False)
            menu.addItem_(self.mi_copy)

            self.mi_copy_bearer = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("复制国内 Bearer 配置", "onCopyBearerConfig:", "")
            self.mi_copy_bearer.setTarget_(self)
            self.mi_copy_bearer.setEnabled_(False)
            menu.addItem_(self.mi_copy_bearer)

            self.mi_mute = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("静音悬浮护盾", "onToggleMuteOverlay:", "")
            self.mi_mute.setTarget_(self)
            menu.addItem_(self.mi_mute)

            menu.addItem_(AppKit.NSMenuItem.separatorItem())
            self.mi_language = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("", None, "")
            submenu = AppKit.NSMenu.alloc().initWithTitle_("Language")
            self.language_items = {}
            for code, name in (("auto", "跟随系统"), ("zh", "简体中文"), ("en", "English")):
                item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(name, "onLanguage:", "")
                item.setTarget_(self)
                item.setRepresentedObject_(code)
                submenu.addItem_(item)
                self.language_items[code] = item
            self.mi_language.setSubmenu_(submenu)
            menu.addItem_(self.mi_language)
            self._localize_menu()
            self.status_item.setMenu_(menu)

            def _global_key_handler(ev):
                try:
                    if int(ev.keyCode()) == 0x31 and not ev.isARepeat():
                        flags = int(ev.modifierFlags())
                        ctrl = bool(flags & AppKit.NSEventModifierFlagControl)
                        opt = bool(flags & AppKit.NSEventModifierFlagOption)
                        cmd = bool(flags & AppKit.NSEventModifierFlagCommand)
                        shift = bool(flags & AppKit.NSEventModifierFlagShift)
                        if ctrl and opt and (not cmd) and (not shift):
                            _emit_event("toggle_pause")
                except Exception:
                    pass

            AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(AppKit.NSEventMaskKeyDown, _global_key_handler)
            ws_nc = AppKit.NSWorkspace.sharedWorkspace().notificationCenter()
            ws_nc.addObserver_selector_name_object_(
                self, "wakeTimer:", AppKit.NSWorkspaceAccessibilityDisplayOptionsDidChangeNotification, None
            )
            Foundation.NSNotificationCenter.defaultCenter().addObserver_selector_name_object_(
                self, "wakeTimer:", AppKit.NSApplicationDidChangeScreenParametersNotification, None
            )
            ws_nc.addObserver_selector_name_object_(
                self,
                "onAppActivated:",
                AppKit.NSWorkspaceDidActivateApplicationNotification,
                None,
            )
            ws_nc.addObserver_selector_name_object_(
                self,
                "onActiveSpaceChanged:",
                AppKit.NSWorkspaceActiveSpaceDidChangeNotification,
                None,
            )
            drag_mask = getattr(AppKit, "NSEventMaskLeftMouseDragged", 1 << 6) | getattr(
                AppKit, "NSEventMaskLeftMouseUp", 1 << 2
            )

            def _global_drag_handler(_ev):
                if not self._shield_slots:
                    return
                now_d = time.monotonic()
                if (now_d - self._last_hid_drag_sync_mono) < 0.004:
                    return
                self._last_hid_drag_sync_mono = now_d
                self.performSelectorOnMainThread_withObject_waitUntilDone_("onGlobalMouseDrag:", None, False)

            AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(drag_mask, _global_drag_handler)

            AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
                AppKit.NSEventMaskFlagsChanged,
                lambda _ev: self.performSelectorOnMainThread_withObject_waitUntilDone_("wakeTimer:", None, False),
            )

        def onGlobalMouseDrag_(self, _obj) -> None:
            """HID 鼠标拖拽直通快路径：绕过 NSTimer 轮询周期与全桌面窗口扫描，在拖拽事件到达瞬间直接平移原生护盾与胶囊。"""
            if not self._shield_slots:
                return
            now = time.monotonic()
            if now < self._space_anim_until:
                return
            screens = list(AppKit.NSScreen.screens() or [])
            if not screens:
                return
            prim_h = float(screens[0].frame().size.height)
            need_full_tick = False
            for wid, slot in list(self._shield_slots.items()):
                if slot.exit_time is not None or slot.bounds is None or not slot.shield_win.isVisible():
                    continue
                single = _query_single_quartz_window_bounds(wid)
                if single is None or not single[0]:
                    continue
                qx, qy, qw, qh = single[1]
                new_bounds = convert_quartz_rect_to_cocoa(qx, qy, qw, qh, prim_h)
                delta_kind = classify_window_bounds_delta(slot.bounds, new_bounds)
                if delta_kind == "unchanged":
                    continue
                if delta_kind == "resize":
                    need_full_tick = True
                    break
                cx, cy, cw, ch = new_bounds
                slot.bounds = new_bounds
                slot.moving_until = now + 0.18
                self._drag_boost_until = max(self._drag_boost_until, now + 0.20)
                slot.shield_win.setFrameOrigin_(Foundation.NSMakePoint(cx, cy))
                win_screen = self._resolve_target_screen((qx + qw * 0.5, qy + qh * 0.5))
                if win_screen is not None and slot.bar_win.isVisible():
                    vf = win_screen.visibleFrame()
                    bx, by, bw, bh = compute_embedded_window_dock_rect(
                        new_bounds,
                        (float(vf.origin.x), float(vf.origin.y), float(vf.size.width), float(vf.size.height)),
                        bar_width=slot.desired_bar_w,
                        bar_height=57.0,
                        bottom_inset=20.0,
                        drag_offset=(slot.drag_offset[0], slot.drag_offset[1]),
                    )
                    if slot.frame is not None and classify_window_bounds_delta(slot.frame, (bx, by, bw, bh)) == "translate_only":
                        slot.bar_win.setFrameOrigin_(Foundation.NSMakePoint(bx, by))
                        slot.frame = (bx, by, bw, bh)
                    else:
                        need_full_tick = True
            if need_full_tick:
                self.tick_(None)
            elif now < self._drag_boost_until and (self._current_timer_dt is None or self._current_timer_dt > (1.0 / 90.0)):
                self._set_timer_interval(1.0 / 120.0)

        @objc.python_method
        def _localize_menu(self):
            self.mi_language.setTitle_(tr("语言"))
            pref = strings.preference()
            for code, item in self.language_items.items():
                item.setState_(1 if code == pref else 0)
            self.language_items["auto"].setTitle_(tr("跟随系统"))
            self.mi_stop.setTitle_(tr("终止任务"))
            self.mi_reconnect.setTitle_(tr("重连公网隧道"))
            self.mi_copy.setTitle_(tr("复制远程 /mcp 地址"))
            self.mi_copy_bearer.setTitle_(tr("复制国内 Bearer 配置"))
            self.mi_mute.setTitle_(tr("开启悬浮护盾" if self._local_mute_overlay else "静音悬浮护盾"))
            self._last_menubar_state = ""
            self._sync_menubar_state(self._target_payload)

        def onLanguage_(self, sender):
            nonlocal lang
            strings.set_preference(str(sender.representedObject()))
            lang = strings.language()
            self._localize_menu()
            self._dock_width_key = None
            self.wakeTimer_(None)

        def onTogglePause_(self, _sender) -> None:
            with self._lock:
                st = str(self._target_payload.get("state", "hidden"))
                mp = bool(self._target_payload.get("manual_paused", False))
            if st in ("paused", "handoff") and not mp:
                _emit_event("resume")
            else:
                _emit_event("toggle_pause")

        def onStop_(self, _sender):
            _emit_event("cancel")

        def onCleanupAiTabs_(self, _sender) -> None:
            _emit_event("cleanup_ai_tabs")

        def onReconnectTunnel_(self, _sender) -> None:
            _emit_event("reconnect_tunnel")

        def onCopyUrl_(self, _sender) -> None:
            if not self._public_url:
                return
            pb = AppKit.NSPasteboard.generalPasteboard()
            pb.clearContents()
            pb.setString_forType_(self._public_url.rstrip("/") + "/mcp", AppKit.NSPasteboardTypeString)

        def onCopyBearerConfig_(self, _sender) -> None:
            _emit_event("copy_bearer_config")

        def onToggleMuteOverlay_(self, _sender) -> None:
            if self._target_payload.get("full_lock"):
                return
            self._local_mute_overlay = not self._local_mute_overlay
            self.mi_mute.setTitle_(tr("开启悬浮护盾" if self._local_mute_overlay else "静音悬浮护盾"))
            self.wakeTimer_(None)

        def _setup_windows(self) -> None:
            screen = AppKit.NSScreen.mainScreen()
            s_frame = screen.frame() if screen else Foundation.NSMakeRect(0, 0, 1440, 900)
            v_frame = screen.visibleFrame() if screen else s_frame

            behavior = (
                AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
                | AppKit.NSWindowCollectionBehaviorStationary
                | AppKit.NSWindowCollectionBehaviorIgnoresCycle
                | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
            )
            panel_mask = AppKit.NSWindowStyleMaskBorderless | getattr(AppKit, "NSWindowStyleMaskNonActivatingPanel", 1 << 7)

            self.aura_win = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
                s_frame, AppKit.NSWindowStyleMaskBorderless, AppKit.NSBackingStoreBuffered, False
            )
            self.aura_win.setOpaque_(False)
            self.aura_win.setBackgroundColor_(AppKit.NSColor.clearColor())
            self.aura_win.setHasShadow_(False)
            self.aura_win.setHidesOnDeactivate_(False)
            self.aura_win.setCanHide_(False)
            self.aura_win.setIgnoresMouseEvents_(True)
            self.aura_win.setLevel_(AppKit.NSStatusWindowLevel)
            self.aura_win.setCollectionBehavior_(behavior)
            if _should_hide_from_capture() and hasattr(AppKit, "NSWindowSharingNone"):
                self.aura_win.setSharingType_(AppKit.NSWindowSharingNone)
            self.aura_view = AuraFrameView.alloc().initWithFrame_(Foundation.NSMakeRect(0, 0, s_frame.size.width, s_frame.size.height))
            self.aura_win.setContentView_(self.aura_view)

            init_w, init_h = 250.0, 44.0
            cx = float(v_frame.origin.x) + (float(v_frame.size.width) - init_w) * 0.5
            cy = compute_notch_safe_capsule_y(
                float(s_frame.origin.y), float(s_frame.size.height),
                float(v_frame.origin.y), float(v_frame.size.height), init_h,
            )
            c_rect = Foundation.NSMakeRect(cx, cy, init_w, init_h)
            self.cap_win = NonKeyOverlayPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                c_rect, panel_mask, AppKit.NSBackingStoreBuffered, False
            )
            assistive_lvl = 1500
            try:
                import Quartz as _Q
                assistive_lvl = max(1500, int(_Q.CGWindowLevelForKey(_Q.kCGAssistiveTechHighWindowLevelKey)))
            except Exception:
                assistive_lvl = 1500
            cap_behavior = (
                AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
                | AppKit.NSWindowCollectionBehaviorStationary
                | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
                | AppKit.NSWindowCollectionBehaviorIgnoresCycle
            )
            self.cap_win.setFloatingPanel_(True)
            self.cap_win.setHidesOnDeactivate_(False)
            self.cap_win.setCanHide_(False)
            self.cap_win.setWorksWhenModal_(True)
            self.cap_win.setBecomesKeyOnlyIfNeeded_(True)
            self.cap_win.setOpaque_(False)
            self.cap_win.setBackgroundColor_(AppKit.NSColor.clearColor())
            self.cap_win.setHasShadow_(True)
            self.cap_win.setAcceptsMouseMovedEvents_(True)
            self.cap_win.setIgnoresMouseEvents_(True)
            self.cap_win.setLevel_(assistive_lvl)
            self.cap_win.setCollectionBehavior_(cap_behavior)
            self.cap_win.setAnimationBehavior_(AppKit.NSWindowAnimationBehaviorNone)
            if _should_hide_from_capture() and hasattr(AppKit, "NSWindowSharingNone"):
                self.cap_win.setSharingType_(AppKit.NSWindowSharingNone)

            local_rect = Foundation.NSMakeRect(0, 0, init_w, init_h)
            self.fx_view = AppKit.NSVisualEffectView.alloc().initWithFrame_(local_rect)
            self.fx_view.setMaterial_(getattr(AppKit, "NSVisualEffectMaterialHUDWindow", 13))
            self.fx_view.setBlendingMode_(AppKit.NSVisualEffectBlendingModeBehindWindow)
            self.fx_view.setState_(AppKit.NSVisualEffectStateActive)
            _apply_continuous_pill_layer(self.fx_view, init_h)
            dark_app = AppKit.NSAppearance.appearanceNamed_(AppKit.NSAppearanceNameVibrantDark)
            if dark_app is not None:
                self.cap_win.setAppearance_(dark_app)

            self.overlay = CapsuleOverlayView.alloc().initWithFrame_(local_rect)
            self.overlay.setAutoresizingMask_(AppKit.NSViewWidthSizable | AppKit.NSViewHeightSizable)

            def _on_drag_delta(dx: float, dy: float) -> None:
                self._dock_drag_offset[0] += float(dx)
                self._dock_drag_offset[1] += float(dy)
                self.wakeTimer_(None)

            def _on_drag_reset() -> None:
                self._dock_drag_offset = [0.0, 0.0]
                self.wakeTimer_(None)

            def _on_instant_action(_ev_name: str) -> None:
                self._pending_click_until = time.monotonic() + 0.22
                self.cap_win.setIgnoresMouseEvents_(True)
                AppKit.NSCursor.arrowCursor().set()
                self.overlay._hover_btn = ""
                self._clear_dock_rect()
                self._set_timer_interval(1.0 / 60.0)

            self.overlay.on_dock_drag_delta = _on_drag_delta
            self.overlay.on_dock_drag_reset = _on_drag_reset
            self.overlay.on_instant_action = _on_instant_action
            self.fx_view.addSubview_(self.overlay)
            self.cap_host = AppKit.NSView.alloc().initWithFrame_(local_rect)
            self.fx_view.setAutoresizingMask_(0)
            self.cap_host.addSubview_(self.fx_view)
            self.cap_win.setContentView_(self.cap_host)
            self.cap_win.setAlphaValue_(0.0)

            r_rect = Foundation.NSMakeRect(0, 0, 72.0, 72.0)
            self.ripple_win = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
                r_rect, AppKit.NSWindowStyleMaskBorderless, AppKit.NSBackingStoreBuffered, False
            )
            self.ripple_win.setOpaque_(False)
            self.ripple_win.setBackgroundColor_(AppKit.NSColor.clearColor())
            self.ripple_win.setHasShadow_(False)
            self.ripple_win.setHidesOnDeactivate_(False)
            self.ripple_win.setCanHide_(False)
            self.ripple_win.setIgnoresMouseEvents_(True)
            self.ripple_win.setLevel_(AppKit.NSStatusWindowLevel + 2)
            self.ripple_win.setCollectionBehavior_(behavior)
            if _should_hide_from_capture() and hasattr(AppKit, "NSWindowSharingNone"):
                self.ripple_win.setSharingType_(AppKit.NSWindowSharingNone)
            self.ripple_view = RippleCanvasView.alloc().initWithFrame_(r_rect)
            self.ripple_win.setContentView_(self.ripple_view)

        @objc.python_method
        def _set_timer_interval(self, dt_sec: float | None) -> None:
            if dt_sec == self._current_timer_dt:
                return
            if self._timer is not None:
                self._timer.invalidate()
                self._timer = None
            self._current_timer_dt = dt_sec
            if dt_sec is not None:
                self._last_tick_mono = time.monotonic()
                self._timer = Foundation.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                    float(dt_sec), self, "tick:", None, True
                )

        def onAppActivated_(self, _notif) -> None:
            # 台前调度切回受控窗口的滑入动画约 180~350ms，唤醒窗口期内保持 60Hz 采样确保 0 延迟即时挂载置顶
            self._wake_boost_until = max(self._wake_boost_until, time.monotonic() + 0.60)
            self.wakeTimer_(None)

        def onActiveSpaceChanged_(self, _notif) -> None:
            now = time.monotonic()
            self._space_anim_until = max(self._space_anim_until, now + 0.45)
            self._wake_boost_until = max(self._wake_boost_until, now + 0.60)
            self.wakeTimer_(None)

        def wakeTimer_(self, _obj) -> None:
            ws = AppKit.NSWorkspace.sharedWorkspace()
            self._reduce_motion = bool(ws.accessibilityDisplayShouldReduceMotion())
            self._opaque = bool(ws.accessibilityDisplayShouldReduceTransparency())
            self.overlay.reduce_transparency = self._opaque
            self.overlay.reduce_motion = self._reduce_motion
            self.tick_(None)

        @objc.python_method
        def _resolve_target_screen(self, target_pt):
            screens = list(AppKit.NSScreen.screens() or [])
            if not screens:
                return AppKit.NSScreen.mainScreen()
            if not target_pt or len(target_pt) < 2:
                return AppKit.NSScreen.mainScreen() or screens[0]
            frames = [
                (float(s.frame().origin.x), float(s.frame().origin.y), float(s.frame().size.width), float(s.frame().size.height))
                for s in screens
            ]
            idx = select_screen_index_for_quartz_point(float(target_pt[0]), float(target_pt[1]), frames)
            return screens[idx]

        @objc.python_method
        def push_message(self, data: dict) -> None:
            cmd = str(data.get("cmd", "state"))
            with self._lock:
                if cmd == "ripple":
                    self._ripple_quartz_xy = (float(data.get("x", 0.0)), float(data.get("y", 0.0)))
                    self._ripple_start_mono = time.monotonic()
                elif cmd == "passthrough":
                    self._synthetic_passthrough = bool(data.get("enabled", False))
                elif cmd == "shield_bump":
                    self._pending_nudge_wids.add(int(data.get("window_id") or 0))
                else:
                    self._target_payload = dict(data)
            self.performSelectorOnMainThread_withObject_waitUntilDone_("wakeTimer:", None, False)

        @objc.python_method
        def _measure_desired_capsule_width(self, title: str, subtitle: str, actions: list[str], parallel_n: int, state_name: str = "") -> float:
            if state_name == "exclusive":
                font_top = AppKit.NSFont.systemFontOfSize_weight_(14.6, AppKit.NSFontWeightSemibold)
                font_sub = AppKit.NSFont.systemFontOfSize_weight_(12.0, AppKit.NSFontWeightMedium)
                font_btn = AppKit.NSFont.systemFontOfSize_weight_(13.0, AppKit.NSFontWeightMedium)
                tw = float(Foundation.NSString.stringWithString_(title or "MacHybridMCP").sizeWithAttributes_({AppKit.NSFontAttributeName: font_top}).width)
                sw = float(Foundation.NSString.stringWithString_(subtitle or strings.label("Agent 正在控制", lang)).sizeWithAttributes_({AppKit.NSFontAttributeName: font_sub}).width)
                text_w = max(tw, sw)
                pri_lbl = actions[0] if len(actions) >= 1 else strings.label("接管", lang)
                sec_lbl = actions[1] if len(actions) >= 2 else strings.label("终止任务", lang)
                pw = max(56.0, float(Foundation.NSString.stringWithString_(pri_lbl).sizeWithAttributes_({AppKit.NSFontAttributeName: font_btn}).width) + (20.0 if lang == "en" else 26.0))
                bw = max(76.0, float(Foundation.NSString.stringWithString_(sec_lbl).sizeWithAttributes_({AppKit.NSFontAttributeName: font_btn}).width) + (20.0 if lang == "en" else 24.0))
                total = 54.5 + text_w + 22.0 + pw + 8.0 + bw + 12.0
                return max(272.0 if lang == "zh" else 296.0, min(680.0, round(total)))
            font_main = AppKit.NSFont.systemFontOfSize_weight_(12.4, AppKit.NSFontWeightSemibold)
            font_sub = AppKit.NSFont.systemFontOfSize_weight_(11.0, AppKit.NSFontWeightMedium)
            w = 42.0 if parallel_n >= 2 else 40.0
            if title:
                s = Foundation.NSString.stringWithString_(title).sizeWithAttributes_({AppKit.NSFontAttributeName: font_main})
                w += float(s.width) + 8.0
            if subtitle:
                s = Foundation.NSString.stringWithString_(subtitle).sizeWithAttributes_({AppKit.NSFontAttributeName: font_sub})
                w += float(s.width) + 14.0
            if actions:
                bold = AppKit.NSFont.systemFontOfSize_weight_(11.5, AppKit.NSFontWeightSemibold)
                w += 32.0 + Foundation.NSString.stringWithString_(actions[0]).sizeWithAttributes_({AppKit.NSFontAttributeName: bold}).width
                if len(actions) >= 2:
                    w += 18.0 + Foundation.NSString.stringWithString_(actions[1]).sizeWithAttributes_({AppKit.NSFontAttributeName: font_sub}).width
            return max(130.0, min(450.0, round(w + 8.0)))

        @objc.python_method
        def _sync_menubar_state(self, p: dict) -> None:
            st = str(p.get("state", "hidden"))
            mp = bool(p.get("manual_paused", False))
            lws = p.get("locked_windows") or []
            tk = any(bool(x.get("human_takeover", False)) for x in lws if isinstance(x, dict))
            pub = str(p.get("public_url", ""))
            has_b = bool(p.get("has_bearer_config", False))
            tabs_n = int(p.get("managed_ai_tabs", 0) or 0)
            prov = str(p.get("tunnel_provider", ""))

            if pub != self._public_url or has_b != self._has_bearer_cfg:
                if pub:
                    self._public_url = pub
                self._has_bearer_cfg = has_b
                is_remote = bool(self._public_url and "127.0.0.1" not in self._public_url and "localhost" not in self._public_url)
                self.mi_copy.setEnabled_(bool(self._public_url))
                self.mi_copy_bearer.setEnabled_(bool(self._public_url and self._has_bearer_cfg))
                self.mi_reconnect.setEnabled_(is_remote)

            key = (lang, p.get("stopped"), p.get("full_lock"), st, mp, tk, len(lws), p.get("title"), pub, tabs_n, prov)
            if key == self._last_menubar_state:
                return
            self._last_menubar_state = key
            title = tr(str(p.get("title") or ""))
            tunnel = "Tunnel" if lang == "en" else "隧道"
            host_short = urlparse(self._public_url).hostname or ""
            if host_short and host_short not in ("127.0.0.1", "localhost"):
                self.mi_tunnel.setTitle_(f"{tunnel} · {host_short[:26]}")
            elif prov and prov != "none":
                self.mi_tunnel.setTitle_(f"{tunnel} · {prov}")
            else:
                self.mi_tunnel.setTitle_(tr("隧道 · 本地直连"))

            self.mi_clean_tabs.setTitle_(tr("清理 AI 后台标签页") + (f" ({tabs_n})" if tabs_n else ""))
            self.mi_mute.setEnabled_(not p.get("full_lock", False))
            self.mi_stop.setEnabled_(not p.get("stopped") and (bool(lws) or st in ("exclusive", "paused", "handoff")))
            if self.status_item.button():
                self.status_item.button().setAccessibilityLabel_("MacHybridMCP, " + (tr("已终止") if p.get("stopped") else title or tr("就绪")))

            if p.get("stopped"):
                self.mi_status.setTitle_(tr("状态 · 已终止，AI 已暂停"))
                self.mi_toggle.setTitle_(tr("允许 AI 执行新任务"))
                if self.status_item.button():
                    self.status_item.button().setImage_(_build_menubar_dot_image(DOT_COLORS["paused"], active=True))
            elif mp or tk or st in ("paused", "handoff"):
                self.mi_status.setTitle_(tr("状态 · ") + (tr("你已接管窗口") if tk else title or tr("已暂停")))
                self.mi_toggle.setTitle_(tr("交还控制给 AI" if tk else "继续 AI 工作"))
                if self.status_item.button():
                    self.status_item.button().setImage_(_build_menubar_dot_image(DOT_COLORS["paused"], active=True))
            elif st in ("exclusive", "thinking", "background", "completed") or lws:
                lbl = title or tr("后台运行")
                if lws:
                    lbl = f"Protected windows · {len(lws)}" if lang == "en" else f"锁定保护 {len(lws)} 窗"
                self.mi_status.setTitle_(tr("状态 · ") + lbl)
                self.mi_toggle.setTitle_(tr("接管 / 暂停 AI 控制"))
                dot_key = st if st in DOT_COLORS else "exclusive"
                if self.status_item.button():
                    self.status_item.button().setImage_(_build_menubar_dot_image(DOT_COLORS[dot_key], active=True))
            else:
                self.mi_status.setTitle_(tr("状态 · 就绪"))
                self.mi_toggle.setTitle_(tr("接管 / 暂停 AI 控制"))
                if self.status_item.button():
                    self.status_item.button().setImage_(_build_menubar_dot_image(DOT_COLORS["hidden"], active=False))

        @objc.python_method
        def _build_quartz_control_entry(
            self,
            kind: str,
            window_id: int | None,
            win_frame_cocoa: tuple[float, float, float, float],
            fx_frame_local: tuple[float, float, float, float],
            view,
            prim_h: float,
        ) -> dict[str, Any] | None:
            wx, wy, _ww, _wh = [float(v) for v in win_frame_cocoa]
            fx_x, fx_y, fx_w, fx_h = [float(v) for v in fx_frame_local]
            if fx_w <= 20.0 or fx_h <= 16.0:
                return None
            view.layout_button_rects(fx_w, fx_h)
            bar_cx = wx + fx_x
            bar_cy = wy + fx_y
            bar_qrect = [
                round(bar_cx, 1),
                round(prim_h - (bar_cy + fx_h), 1),
                round(fx_w, 1),
                round(fx_h, 1),
            ]
            buttons: list[dict[str, Any]] = []
            events = list(view.action_events or [])
            rects = (view._primary_rect, view._secondary_rect)
            for idx, ev_name in enumerate(events[:2]):
                if not ev_name:
                    continue
                br = rects[idx]
                bw_l = float(br.size.width)
                bh_l = float(br.size.height)
                if bw_l <= 2.0 or bh_l <= 2.0:
                    continue
                bcx = bar_cx + float(br.origin.x)
                bcy = bar_cy + float(br.origin.y)
                buttons.append(
                    {
                        "event": str(ev_name),
                        "rect": [
                            round(bcx, 1),
                            round(prim_h - (bcy + bh_l), 1),
                            round(bw_l, 1),
                            round(bh_l, 1),
                        ],
                    }
                )
            return {
                "kind": str(kind),
                "window_id": int(window_id) if (window_id is not None and int(window_id) > 0) else None,
                "rect": bar_qrect,
                "buttons": buttons,
            }

        @objc.python_method
        def _update_multi_window_shields(self, p: dict, now: float, dt: float, breath: float, passthrough: bool) -> tuple[bool, bool]:
            # v1.2.3: 仅当全屏全局独占 (state == 'exclusive') 生效时收起单窗护盾（由全屏 aura_win 接力）；
            # 当真人临时接管单窗或按 ⌃⌥Space 暂停时，保留受控窗口上的柔和基准四周流光与原地『交还给 AI』胶囊并丝滑过渡！
            if p.get("state") == "exclusive":
                if self._shield_slots:
                    for _slot in list(self._shield_slots.values()):
                        try:
                            _slot.close()
                        except Exception:
                            pass
                    self._shield_slots.clear()
                return False, False

            raw_locks = [] if self._local_mute_overlay else list(p.get("locked_windows") or [])
            if not raw_locks and not self._local_mute_overlay and isinstance(p.get("locked_window"), dict):
                raw_locks = [p["locked_window"]]

            desired_map: dict[int, dict[str, Any]] = {
                int(item["window_id"]): item
                for item in raw_locks
                if isinstance(item, dict)
                and item.get("window_id")
                and int(item["window_id"]) > 0
                and not bool(item.get("in_page_shield", False))
            }

            for wid in desired_map:
                if wid not in self._shield_slots:
                    self._shield_slots[wid] = ShieldSlot(wid, lambda: self.wakeTimer_(None))

            if not self._shield_slots:
                return False, False

            query_wids: set[int] = set(self._shield_slots.keys())
            for _s in self._shield_slots.values():
                try:
                    _sh_n = int(_s.shield_win.windowNumber())
                    if _sh_n > 0:
                        query_wids.add(_sh_n)
                except Exception:
                    pass
            live_map = _query_all_live_quartz_windows(query_wids)
            screens = list(AppKit.NSScreen.screens() or [])
            prim_h = float(screens[0].frame().size.height) if screens else 900.0
            quartz_display_rects = [
                (
                    float(s.frame().origin.x),
                    prim_h - (float(s.frame().origin.y) + float(s.frame().size.height)),
                    float(s.frame().size.width),
                    float(s.frame().size.height),
                )
                for s in screens
            ]

            active_sp = _sl_get_active_space()
            if active_sp > 0 and self._last_active_space > 0 and active_sp != self._last_active_space:
                self._space_anim_until = max(self._space_anim_until, now + 0.45)
            if active_sp > 0:
                self._last_active_space = active_sp

            hw_tap_active = bool(p.get("event_tap_active", False))
            global_manual_paused = bool(p.get("manual_paused", False))
            global_handoff_or_paused = global_manual_paused or (p.get("state") in ("paused", "handoff"))

            any_visible = False
            any_motion = False

            for wid, slot in list(self._shield_slots.items()):
                spec = desired_map.get(wid)
                if spec is None:
                    # 状态转换 -> 完全退出态 (Exited): 立即解绑移动组与鼠标穿透，同时执行 ~0.26s 丝滑双弹簧收束消隐动画
                    slot.detach_movement_group()
                    slot.shield_win.setIgnoresMouseEvents_(True)
                    slot.bar_win.setIgnoresMouseEvents_(True)
                    if slot.exit_time is None:
                        slot.exit_time = now
                        slot.bar_view.action_events = []
                    exit_dur = 0.13 if self._reduce_motion else 0.26
                    t = smooth_step((now - slot.exit_time) / exit_dur)
                    slot.presence, slot.presence_vel = step_critically_damped_spring(
                        slot.presence, slot.presence_vel, 0.0, dt, omega=20.0
                    )
                    slot.boost, slot.boost_vel = step_critically_damped_spring(
                        slot.boost, slot.boost_vel, 0.0, dt, omega=22.0
                    )
                    slot.alpha = slot.presence
                    if (
                        (t >= 1.0 and slot.presence <= 0.015)
                        or (not slot.bar_win.isVisible() and not slot.shield_win.isVisible())
                        or slot.frame is None
                    ):
                        slot.close()
                        self._shield_slots.pop(wid, None)
                    else:
                        slot.shield_view.presence_level = slot.presence * (1.0 - 0.35 * t)
                        slot.shield_view.boost_level = slot.boost * (1.0 - t)
                        if slot.shield_view._gpu_built:
                            slot.shield_view._sync_gpu_aura()
                        slot.shield_win.setAlphaValue_(max(0.0, min(1.0, 1.0 - t)))
                        slot.bar_win.setAlphaValue_(max(0.0, min(1.0, 1.0 - t)))
                        if not self._reduce_motion:
                            bw, bh = slot.frame[-2:]
                            slot.bar_fx.setFrame_(Foundation.NSMakeRect(0.05 * bw * t, -4.0 * t, bw * (1.0 - 0.10 * t), bh))
                        any_visible = any_motion = True
                    continue

                if slot.exit_time is not None:
                    slot.exit_time = slot.frame = slot.paint_key = None
                    slot.bar_win.setIgnoresMouseEvents_(False)
                if not screens:
                    slot.suspend_offscreen()
                    continue

                live = live_map.get(wid)
                live_onscreen = bool(live[0]) if live else False
                sh_num_pre = int(slot.shield_win.windowNumber()) if slot.shield_win.isVisible() else 0
                sh_live = live_map.get(sh_num_pre) if sh_num_pre > 0 else None
                win_spaces = _sl_get_window_spaces(wid)
                disp_anim = _sl_is_display_animating(wid)
                if disp_anim:
                    self._space_anim_until = max(self._space_anim_until, now + 0.22)

                rec = reconcile_space_locked_window_bounds(
                    target_exists=(live is not None),
                    target_is_onscreen=live_onscreen,
                    target_quartz_bounds=live[1] if live else None,
                    target_spaces=win_spaces,
                    active_space=active_sp,
                    display_animating=disp_anim,
                    space_switch_cooldown_active=(now < self._space_anim_until),
                    prev_cocoa_bounds=slot.bounds,
                    shield_quartz_bounds=sh_live[1] if sh_live else None,
                    shield_bound_space=slot.bound_space,
                    primary_screen_height=prim_h,
                    display_rects=quartz_display_rects,
                )
                if rec["should_suspend"] or rec["cocoa_bounds"] is None:
                    slot.suspend_offscreen()
                    continue

                target_sp = int(rec["target_space"] or 0)
                on_active_space = bool(rec["on_active_space"])
                is_space_transitioning = bool(rec["is_space_transitioning"])
                freeze_frame = bool(rec["freeze_frame"])
                cx, cy, cw, ch = rec["cocoa_bounds"]

                local_qx = cx
                local_qy = prim_h - (cy + ch)
                win_screen = self._resolve_target_screen((local_qx + cw * 0.5, local_qy + ch * 0.5))
                if win_screen is None:
                    slot.suspend_offscreen()
                    continue

                sf = win_screen.frame()
                if on_active_space and (not is_space_transitioning):
                    ix1 = max(cx, float(sf.origin.x))
                    iy1 = max(cy, float(sf.origin.y))
                    ix2 = min(cx + cw, float(sf.origin.x + sf.size.width))
                    iy2 = min(cy + ch, float(sf.origin.y + sf.size.height))
                    if (ix2 - ix1) < 220.0 or (iy2 - iy1) < 180.0:
                        slot.suspend_offscreen()
                        continue

                if is_space_transitioning and on_active_space:
                    any_motion = True

                takeover = bool(spec.get("human_takeover", False)) or global_handoff_or_paused
                nudge_rem = max(0.0, slot.nudge_until - now)
                if nudge_rem > 0.01:
                    any_motion = True

                tgt_presence, tgt_boost = compute_aura_tier_targets(
                    "takeover" if takeover else "ai_active",
                    nudge_strength=min(1.0, nudge_rem),
                )
                if self._reduce_motion:
                    slot.presence, slot.presence_vel = tgt_presence, 0.0
                    slot.boost, slot.boost_vel = tgt_boost, 0.0
                else:
                    # omega=18.5 临界阻尼弹簧：~0.28s 丝滑过渡且完全零超调震荡
                    slot.presence, slot.presence_vel = step_critically_damped_spring(
                        slot.presence, slot.presence_vel, tgt_presence, dt, omega=18.5
                    )
                    slot.boost, slot.boost_vel = step_critically_damped_spring(
                        slot.boost, slot.boost_vel, tgt_boost, dt, omega=18.5
                    )
                    if abs(slot.presence - tgt_presence) > 0.005 or abs(slot.boost - tgt_boost) > 0.005:
                        any_motion = True

                slot.alpha = slot.presence
                slot.primed = slot.presence >= 0.96

                step_lbl = tr(str(spec.get("step_label") or "Agent 正在控制"))
                bounds = (cx, cy, cw, ch)
                is_fullscreen_tile = (
                    abs(cw - float(sf.size.width)) <= 4.0
                    and abs(ch - float(sf.size.height)) <= 42.0
                    and target_sp > 1
                )
                desired_corner = 0.0 if is_fullscreen_tile else 11.5
                if abs(float(getattr(slot.shield_view, "corner_radius", 11.5)) - desired_corner) > 0.2:
                    slot.shield_view.corner_radius = desired_corner

                delta_kind = "unchanged"
                if (not freeze_frame) and slot.bounds != bounds:
                    delta_kind = classify_window_bounds_delta(slot.bounds, bounds)
                    slot.bounds = bounds
                    slot.moving_until = now + 0.18
                    if delta_kind == "translate_only":
                        self._drag_boost_until = max(self._drag_boost_until, now + 0.20)
                        slot.shield_win.setFrameOrigin_(Foundation.NSMakePoint(cx, cy))
                    else:
                        slot.shield_win.setFrame_display_(Foundation.NSMakeRect(*bounds), False)
                        slot.shield_view.setFrame_(Foundation.NSMakeRect(0, 0, cw, ch))
                if now < slot.moving_until:
                    any_motion = True

                need_space_bind = (target_sp > 0 and slot.bound_space != target_sp)
                silent_cross_space_mount = bool(need_space_bind and not on_active_space)

                # v1.2.3: 当硬件级 CGEventTap 已激活时，shield_win 全程作为纯视觉 GPU 流光层（ignoresMouseEvents=True），
                # 彻底释放左上角红绿灯悬停全屏/分屏菜单与顶部标题栏原生拖拽；若未授权 CGEventTap，则退化为顶部 42pt 动态穿透。
                in_top_chrome_fallback = False
                if not hw_tap_active:
                    try:
                        mpt = AppKit.NSEvent.mouseLocation()
                        mx_c, my_c = float(mpt.x), float(mpt.y)
                        if cx <= mx_c <= (cx + cw) and (cy + ch - 42.0) <= my_c <= (cy + ch + 4.0):
                            in_top_chrome_fallback = True
                    except Exception:
                        in_top_chrome_fallback = False

                block_mouse_via_appkit = (
                    (not hw_tap_active)
                    and (not takeover)
                    and (not passthrough)
                    and (not in_top_chrome_fallback)
                    and slot.presence > 0.25
                    and on_active_space
                )
                slot.shield_win.setIgnoresMouseEvents_(not block_mouse_via_appkit)

                slot.shield_view.reduce_motion = self._reduce_motion
                slot.shield_view.presence_level = slot.presence
                slot.shield_view.boost_level = slot.boost
                slot.shield_win.setAlphaValue_(0.0 if silent_cross_space_mount else 1.0)
                need_shield_z = (
                    need_space_bind
                    or (not slot.shield_win.isVisible())
                    or (now < self._wake_boost_until)
                    or (delta_kind != "translate_only")
                )
                if need_shield_z and (need_space_bind or (on_active_space and live_onscreen) or (not slot.shield_win.isVisible())):
                    slot.shield_win.orderWindow_relativeTo_(AppKit.NSWindowAbove, wid)
                if slot.shield_view._gpu_built:
                    slot.shield_view._sync_gpu_aura()
                else:
                    slot.shield_view.setNeedsDisplay_(True)

                view = slot.bar_view
                view.window_id = None if global_manual_paused else slot.wid
                view.state_name = "exclusive"
                view.paused = takeover
                view.pulse = breath
                view.reduce_transparency = self._opaque
                view.reduce_motion = self._reduce_motion
                view.title_text = tr("你在控制") if takeover else str(spec.get("app") or tr("Agent 任务"))
                view.subtitle_text = (
                    tr("AI 已暂停")
                    if takeover
                    else (tr("点「接管」手动操作") if nudge_rem > 0.1 else step_lbl)
                )
                view.actions = [tr("交还给 AI" if takeover else "接管"), tr("终止任务")]
                view.action_events = [
                    "resume" if global_manual_paused else ("release_takeover" if takeover else "takeover_window"),
                    "cancel",
                ]

                w_key = (view.title_text, view.subtitle_text, tuple(view.actions), lang)
                if w_key != slot.width_key:
                    slot.desired_bar_w = self._measure_desired_capsule_width(
                        view.title_text,
                        view.subtitle_text,
                        view.actions,
                        int(p.get("parallel_tasks") or 1),
                        state_name="exclusive",
                    )
                    slot.width_key = w_key

                vf = win_screen.visibleFrame()
                bx, by, bw, bh = compute_embedded_window_dock_rect(
                    (cx, cy, cw, ch),
                    (float(vf.origin.x), float(vf.origin.y), float(vf.size.width), float(vf.size.height)),
                    bar_width=slot.desired_bar_w,
                    bar_height=57.0,
                    bottom_inset=20.0,
                    drag_offset=(slot.drag_offset[0], slot.drag_offset[1]),
                )
                frame = (bx, by, bw, bh)
                if slot.entry_time is None:
                    slot.entry_time = now
                t = 1.0 if self._reduce_motion else smooth_step((now - slot.entry_time) / 0.24)
                if t < 1.0:
                    any_motion = True
                inner_fx = (0.025 * bw * (1.0 - t), -5.0 * (1.0 - t), bw * (0.95 + 0.05 * t), bh)
                slot.inner_fx = inner_fx
                bar_delta = classify_window_bounds_delta(slot.frame, frame)
                if (not freeze_frame or slot.frame is None) and (slot.frame != frame or t < 1.0 or getattr(slot, "entering", False)):
                    if bar_delta == "translate_only" and t >= 1.0 and not getattr(slot, "entering", False):
                        slot.bar_win.setFrameOrigin_(Foundation.NSMakePoint(bx, by))
                        slot.frame = frame
                    else:
                        if slot.frame != frame:
                            slot.bar_win.setFrame_display_(Foundation.NSMakeRect(*frame), True)
                        slot.frame = frame
                        slot.entering = t < 1.0
                        slot.bar_fx.setFrame_(Foundation.NSMakeRect(*inner_fx))
                        _apply_continuous_pill_layer(slot.bar_fx, bh)
                elif slot.frame is not None:
                    bx, by, bw, bh = slot.frame
                    frame = slot.frame

                slot.bar_win.setIgnoresMouseEvents_(not on_active_space)
                target_bar_alpha = max(0.0, min(1.0, slot.presence))
                slot.bar_win.setAlphaValue_(0.0 if silent_cross_space_mount else target_bar_alpha)
                sh_num = int(slot.shield_win.windowNumber()) if slot.shield_win.isVisible() else 0
                need_bar_z = (
                    need_space_bind
                    or (not slot.bar_win.isVisible())
                    or (now < self._wake_boost_until)
                    or (bar_delta != "translate_only")
                )
                if need_bar_z and (need_space_bind or (on_active_space and live_onscreen) or (not slot.bar_win.isVisible())):
                    slot.bar_win.orderWindow_relativeTo_(AppKit.NSWindowAbove, sh_num if sh_num > 0 else wid)

                if on_active_space and live_onscreen and slot.shield_win.isVisible() and slot.bar_win.isVisible():
                    slot.sync_movement_group()

                if need_space_bind:
                    bind_ids = [int(slot.bar_win.windowNumber())]
                    if int(slot.shield_win.windowNumber()) > 0:
                        bind_ids.insert(0, int(slot.shield_win.windowNumber()))
                    if _sl_bind_windows_to_space(target_sp, bind_ids):
                        slot.bound_space = target_sp
                    if silent_cross_space_mount:
                        slot.shield_win.setAlphaValue_(1.0)
                        slot.bar_win.setAlphaValue_(target_bar_alpha)

                size_sig = (round(cw, 1), round(ch, 1), round(bw, 1), round(bh, 1))
                paint_key = (
                    size_sig,
                    takeover,
                    view.title_text,
                    view.subtitle_text,
                    tuple(view.actions),
                    lang,
                    self._reduce_motion,
                    self._opaque,
                    round(slot.presence, 3),
                    round(slot.boost, 3),
                    round(t, 3),
                )
                if (not takeover and not self._reduce_motion and on_active_space) or nudge_rem or slot.paint_key != paint_key:
                    slot.bar_view.setNeedsDisplay_(True)
                    slot.paint_key = paint_key

                if slot.presence > 0.25 and slot.bar_win.isVisible() and rec["interactive_on_active_space"]:
                    self._visible_windows.append(wid)
                    ctrl_entry = self._build_quartz_control_entry("window", view.window_id, frame, inner_fx, view, prim_h)
                    if ctrl_entry is not None:
                        self._visible_window_control_rects[str(wid)] = list(ctrl_entry["rect"])
                        # 为 Z-Order 遮挡校验保留物理受控窗口 ID
                        ctrl_with_wid = dict(ctrl_entry)
                        if ctrl_with_wid.get("window_id") is None:
                            ctrl_with_wid["target_window_id"] = wid
                        self._live_hud_controls.append(ctrl_with_wid)
                    else:
                        self._visible_window_control_rects[str(wid)] = [
                            round(float(bx), 1),
                            round(float(prim_h - by - bh), 1),
                            round(float(bw), 1),
                            round(float(bh), 1),
                        ]
                if on_active_space:
                    any_visible = True

            return any_visible, any_motion

        @objc.python_method
        def _clear_dock_rect(self):
            if self._last_emitted_dock_rect is not None:
                self._last_emitted_dock_rect = None
                _emit_event("dock_rect", extra={"rect": None})

        @objc.python_method
        def _update_capsule(self, p, now, screen, visible, dock, manual, pulse, all_win_taken=False):
            overlay = self.overlay
            moving = False
            if not visible:
                self._clear_dock_rect()
                if not self.cap_win.isVisible():
                    self._dock_exit = self._dock_entry = None
                    self._capsule_alpha = 0.0
                    return False
                self.cap_win.setIgnoresMouseEvents_(True)
                overlay._dragging_dock = False
                overlay._pressed_btn = overlay._hover_btn = ""
                overlay.action_events = []
                if self._dock_exit is None:
                    self._dock_exit = now
                    self._exit_alpha = self._capsule_alpha
                    self._exit_rect = self._inner_geometry
                    self._show_receipt = self._dock_visible and (
                        p.get("stopped") or p.get("state") == "completed" or
                        (not manual and not overlay.paused and p.get("state") == "hidden")
                    )
                    overlay.receipt = tr("已终止任务" if p.get("stopped") else "已交还控制")
                if p.get("stopped"):
                    self._show_receipt = self._dock_visible
                    overlay.receipt = tr("已终止任务")
                age = now - self._dock_exit
                x, y, w, h = self._exit_rect
                if self._show_receipt:
                    shrink, overlay.content_alpha, overlay.receipt_alpha, fade = dock_exit_frame(age, self._reduce_motion)
                    scale = 1.0 if self._reduce_motion else 1.0 - 0.04 * fade
                    fw = (w + (150.0 - w) * shrink) * scale
                    fh = (h + (40.0 - h) * shrink) * scale
                    fy = y + (h - fh) * 0.5 - (0.0 if self._reduce_motion else 6.0 * fade)
                    inner = (x + (w - fw) * 0.5, fy, fw, fh)
                else:
                    fade = smooth_step(age / 0.14)
                    inner = self._exit_rect
                self._capsule_alpha = self._exit_alpha * (1.0 - fade)
                if fade >= 1.0:
                    self.cap_win.setAlphaValue_(0.0)
                    self.cap_win.orderOut_(None)
                    self._dock_visible = False
                    self._dock_exit = self._dock_entry = None
                    self._dock_width_key = None
                    return False
                moving = True
            else:
                entering = self._dock_entry is None or self._dock_exit is not None
                if entering or dock != self._dock_visible:
                    self._dock_entry = now
                    self._entry_alpha = self._capsule_alpha if self.cap_win.isVisible() else 0.0
                    self._entry_rect = self._inner_geometry if self._dock_exit is not None else None
                    self._dock_exit = None
                    overlay._pressed_btn = overlay._hover_btn = ""
                self._dock_visible = dock
                overlay.receipt = ""
                overlay.receipt_alpha = 0.0
                overlay.paused = manual
                overlay.state_name = "exclusive" if dock else "handoff"
                overlay.title_text = tr("你在控制" if manual else str(p.get("title", "")))
                overlay.subtitle_text = tr("AI 已暂停" if manual else str(p.get("subtitle", "")))
                overlay.parallel_tasks = int(p.get("parallel_tasks") or 1)
                overlay.progress = float(p.get("progress", 0.0))
                overlay.actions = [tr("交还给 AI"), tr("终止任务")] if manual else [tr(x) for x in p.get("actions") or []]
                overlay.action_events = (
                    ["resume", "cancel"]
                    if (all_win_taken and not bool(p.get("manual_paused")))
                    else (["toggle_pause", "cancel"] if dock else ["resume", "cancel"])
                )
                key = (overlay.state_name, overlay.title_text, overlay.subtitle_text, tuple(overlay.actions), overlay.parallel_tasks)
                if key != self._dock_width_key:
                    self._capsule_width = self._measure_desired_capsule_width(
                        overlay.title_text, overlay.subtitle_text, overlay.actions,
                        overlay.parallel_tasks, state_name=overlay.state_name,
                    )
                    self._dock_width_key = key
                w = self._capsule_width
                h = 57.0 if dock else 36.0
                sf = screen.frame() if screen else Foundation.NSMakeRect(0, 0, 1440, 900)
                if dock and not entering and self._dock_anchor and self._dock_anchor[0] == sf:
                    vf = self._dock_anchor[1]
                else:
                    vf = screen.visibleFrame() if screen else sf
                    self._dock_anchor = (sf, vf) if dock else None
                nx = vf.origin.x + (vf.size.width - w) * 0.5
                if dock:
                    nx = max(vf.origin.x + 12, min(vf.origin.x + vf.size.width - w - 12, nx + self._dock_drag_offset[0]))
                    ny = max(vf.origin.y + 12, min(vf.origin.y + vf.size.height - h - 12, vf.origin.y + 20 + self._dock_drag_offset[1]))
                else:
                    ny = compute_notch_safe_capsule_y(sf.origin.y, sf.size.height, vf.origin.y, vf.size.height, h)
                frame = (nx, ny, w, h)
                if self._dock_geometry != frame:
                    self._dock_geometry = frame
                    self.cap_win.setFrame_display_(Foundation.NSMakeRect(*frame), True)
                pending = now < self._pending_click_until
                has_cap_actions = bool(overlay.actions and overlay.action_events)
                self.cap_win.setIgnoresMouseEvents_(bool(pending or not (p.get("interactive") or manual or has_cap_actions)))
                if dock and not manual and not pending:
                    screens = AppKit.NSScreen.screens()
                    prim_h = screens[0].frame().size.height if screens else sf.size.height
                    rect = tuple(round(n) for n in (nx, prim_h - ny - h, w, h))
                    if self._last_emitted_dock_rect != rect:
                        self._last_emitted_dock_rect = rect
                        _emit_event("dock_rect", extra={"rect": list(rect)})
                else:
                    self._clear_dock_rect()
                t = min(1.0, (now - self._dock_entry) / (0.11 if self._reduce_motion else 0.285))
                moving = t < 1.0 or pending
                self._capsule_alpha = self._entry_alpha + (1.0 - self._entry_alpha) * smooth_step(t / 0.72)
                rest = (0.0, 0.0, w, h)
                start = self._entry_rect or (0.055 * w, -7.0, 0.89 * w, h * 0.94)
                k = 1.0 if self._reduce_motion else 1.0 - (1.0 - t) ** 3
                inner = tuple(a + (b - a) * k for a, b in zip(start, rest, strict=False)) if t < 1.0 else rest
                overlay.content_alpha = 1.0 if self._reduce_motion else smooth_step((t - (0.32 if self._entry_rect else 0.06)) / 0.58)
            if self._inner_geometry != inner:
                self._inner_geometry = inner
                self.fx_view.setFrame_(Foundation.NSMakeRect(*inner))
                _apply_continuous_pill_layer(self.fx_view, inner[3])
            overlay.pulse = pulse
            if self.cap_win.alphaValue() != self._capsule_alpha:
                self.cap_win.setAlphaValue_(self._capsule_alpha)
            if visible and not self.cap_win.isVisible():
                self.cap_win.orderFrontRegardless()
                _pin_capsule(self.cap_win)
            if (
                visible
                and self._capsule_alpha > 0.20
                and self.cap_win.isVisible()
                and not self.cap_win.ignoresMouseEvents()
                and overlay.actions
                and overlay.action_events
            ):
                screens_now = AppKit.NSScreen.screens()
                prim_h_now = float(screens_now[0].frame().size.height) if screens_now else float(frame[3])
                dock_ctrl = self._build_quartz_control_entry("dock", None, frame, inner, overlay, prim_h_now)
                if dock_ctrl is not None:
                    self._live_hud_controls.insert(0, dock_ctrl)
            overlay.setNeedsDisplay_(True)
            return moving

        def tick_(self, _timer) -> None:
            now = time.monotonic()
            dt = min(0.06, max(0.004, now - self._last_tick_mono))
            self._last_tick_mono = now

            with self._lock:
                p = dict(self._target_payload)
                rip_xy = self._ripple_quartz_xy
                rip_t0 = self._ripple_start_mono
                passthrough = self._synthetic_passthrough
                bump_wids = set(self._pending_nudge_wids)
                self._pending_nudge_wids.clear()

            if bump_wids:
                for b_wid, b_slot in self._shield_slots.items():
                    if 0 in bump_wids or b_wid in bump_wids:
                        b_slot.nudge_until = now + 1.35

            self._sync_menubar_state(p)
            dock_pulse = 0.5 if self._reduce_motion else dock_breath(now - self._pulse_origin)
            self._visible_windows = []
            self._visible_window_control_rects = {}
            self._live_hud_controls = []
            shield_vis, shield_motion = self._update_multi_window_shields(p, now, dt, dock_pulse, passthrough)

            target_screen = self._resolve_target_screen(p.get("target_point"))
            cur_state = str(p.get("state", "hidden"))
            lws_all = [x for x in (p.get("locked_windows") or []) if isinstance(x, dict)]
            all_win_taken = bool(lws_all) and all(bool(x.get("human_takeover", False)) for x in lws_all)
            is_ex_state = cur_state == "exclusive"
            manual = (cur_state == "paused" and bool(p.get("manual_paused")) and (not shield_vis)) or (
                all_win_taken and (not shield_vis) and cur_state != "handoff"
            )
            is_dock = is_ex_state or manual
            muted = self._local_mute_overlay and not p.get("full_lock")
            want_visible = bool(p.get("visible")) and (is_dock or cur_state == "handoff") and (
                not muted or manual or cur_state == "handoff"
            )
            want_aura = bool(p.get("aura", False)) and (want_visible or (cur_state == "thinking" and not muted))
            aura_scale = float(p.get("aura_scale", 1.0))

            target_rgb = [0.85, 0.88, 0.94] if cur_state in ("exclusive", "thinking") else (p.get("aura_rgb") or [0.85, 0.88, 0.94])
            if is_ex_state and want_aura and self._aura_presence < 0.05:
                self._aura_rgb = [float(target_rgb[0]), float(target_rgb[1]), float(target_rgb[2])]
            else:
                for c_i in range(3):
                    self._aura_rgb[c_i] += (float(target_rgb[c_i]) - self._aura_rgb[c_i]) * min(1.0, dt * 14.0)

            aura_mode = str(
                p.get("aura_mode")
                or (
                    "ai_active"
                    if is_ex_state
                    else ("takeover" if cur_state in ("paused", "handoff") else ("thinking" if cur_state == "thinking" else "exited"))
                )
            )
            if not want_aura:
                tgt_aura_presence, tgt_aura_boost = (0.0, 0.0)
            else:
                base_ap, base_ab = compute_aura_tier_targets(aura_mode)
                scale_k = aura_scale if aura_mode in ("ai_active", "thinking") else 1.0
                tgt_aura_presence = base_ap * max(0.35 if aura_mode == "thinking" else 0.0, scale_k)
                tgt_aura_boost = base_ab * scale_k

            if self._reduce_motion:
                self._aura_presence, self._aura_presence_vel = tgt_aura_presence, 0.0
                self._aura_boost, self._aura_boost_vel = tgt_aura_boost, 0.0
            else:
                self._aura_presence, self._aura_presence_vel = step_critically_damped_spring(
                    self._aura_presence, self._aura_presence_vel, tgt_aura_presence, dt, omega=19.0
                )
                self._aura_boost, self._aura_boost_vel = step_critically_damped_spring(
                    self._aura_boost, self._aura_boost_vel, tgt_aura_boost, dt, omega=19.0
                )
            self._aura_alpha = self._aura_presence

            if self._aura_presence > 0.003:
                if target_screen is not None:
                    sf = target_screen.frame()
                    cur_af = self.aura_win.frame()
                    if (
                        abs(cur_af.origin.x - sf.origin.x) > 1.0
                        or abs(cur_af.origin.y - sf.origin.y) > 1.0
                        or abs(cur_af.size.width - sf.size.width) > 1.0
                    ):
                        self.aura_win.setFrame_display_(sf, False)
                        self.aura_view.setFrame_(Foundation.NSMakeRect(0, 0, sf.size.width, sf.size.height))
                self.aura_view.reduce_motion = self._reduce_motion
                self.aura_view.presence_level = self._aura_presence
                self.aura_view.boost_level = self._aura_boost
                self.aura_view.rgb = tuple(self._aura_rgb)
                if not self.aura_win.isVisible():
                    self.aura_win.orderFrontRegardless()
                if self.aura_view._gpu_built:
                    self.aura_view._sync_gpu_aura()
                else:
                    self.aura_view.setNeedsDisplay_(True)
            elif self.aura_win.isVisible():
                self.aura_view._set_gpu_animations(False)
                self.aura_win.orderOut_(None)

            width_in_motion = self._update_capsule(p, now, target_screen, want_visible, is_dock, manual, dock_pulse, all_win_taken=all_win_taken)
            ready = bool(p.get("full_lock") and self._capsule_alpha > 0.25 and self._last_emitted_dock_rect)
            visible_ids = tuple(self._visible_windows)
            win_rects_sig = tuple(sorted((k, tuple(v)) for k, v in self._visible_window_control_rects.items()))
            hud_controls_sig = tuple(
                (
                    c.get("kind"),
                    c.get("window_id"),
                    c.get("target_window_id"),
                    tuple(c.get("rect") or ()),
                    tuple((b.get("event"), tuple(b.get("rect") or ())) for b in (c.get("buttons") or ())),
                )
                for c in self._live_hud_controls
            )
            if (
                now - self._last_heartbeat >= 0.35
                or ready != getattr(self, "_ready", False)
                or visible_ids != getattr(self, "_last_visible_ids", ())
                or win_rects_sig != getattr(self, "_last_win_rects_sig", ())
                or hud_controls_sig != getattr(self, "_last_hud_controls_sig", ())
            ):
                self._last_visible_ids = visible_ids
                self._last_win_rects_sig = win_rects_sig
                self._last_hud_controls_sig = hud_controls_sig
                self._ready = ready
                self._last_heartbeat = now
                visible_rect = self._last_emitted_dock_rect if (
                    ready and self.cap_win.isVisible() and
                    not self.cap_win.ignoresMouseEvents() and p.get("full_lock")
                ) else None
                _emit_event(
                    "hud_visible",
                    extra={
                        "rect": visible_rect,
                        "windows": self._visible_windows,
                        "window_rects": self._visible_window_control_rects,
                        "hud_controls": self._live_hud_controls,
                    },
                )
            target_cap_alpha = 1.0 if want_visible else 0.0

            ripple_active = False
            if rip_xy is not None and rip_t0 > 0.0 and not self._local_mute_overlay and not self._reduce_motion:
                r_dt = now - rip_t0
                if 0.0 <= r_dt < 0.26:
                    ripple_active = True
                    screens = AppKit.NSScreen.screens()
                    prim_h = float(screens[0].frame().size.height) if screens else 900.0
                    cx, cy = convert_quartz_point_to_cocoa(rip_xy[0], rip_xy[1], prim_h)
                    self.ripple_win.setFrameOrigin_(Foundation.NSMakePoint(cx - 36.0, cy - 36.0))
                    self.ripple_view.progress = r_dt / 0.26
                    if not self.ripple_win.isVisible():
                        self.ripple_win.orderFrontRegardless()
                    self.ripple_view.setNeedsDisplay_(True)
                elif self.ripple_win.isVisible():
                    self.ripple_win.orderOut_(None)

            aura_in_motion = (
                abs(self._aura_presence - tgt_aura_presence) > 0.006
                or abs(self._aura_boost - tgt_aura_boost) > 0.006
            )
            alpha_in_motion = abs(self._capsule_alpha - target_cap_alpha) > 0.012 or aura_in_motion
            next_dt = compute_optimal_hud_tick_interval_sec(
                want_visible=want_visible,
                aura_alpha=self._aura_presence,
                capsule_alpha=self._capsule_alpha,
                spring_in_motion=(width_in_motion or alpha_in_motion or shield_motion),
                ripple_active=ripple_active,
                shield_visible=shield_vis,
                manual_paused=manual and not p.get("full_lock") and (self._aura_presence <= 0.005),
                shield_pending=bool(self._shield_slots),
                wake_boost_active=(now < self._wake_boost_until),
                window_dragging=(now < self._drag_boost_until),
            )
            self._set_timer_interval(next_dt)

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
    coord = HudCoordinator.alloc().init()

    def _stdin_loop() -> None:
        try:
            for raw in sys.stdin:
                s = raw.strip()
                if not s:
                    continue
                try:
                    data = json.loads(s)
                    if isinstance(data, dict):
                        coord.push_message(data)
                except Exception:
                    continue
        except Exception:
            pass
        finally:
            AppKit.NSApp.terminate_(None)

    threading.Thread(target=_stdin_loop, name="hud-stdin-reader", daemon=True).start()
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(run_macos_hud_worker())
