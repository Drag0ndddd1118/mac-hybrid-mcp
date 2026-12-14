from __future__ import annotations

import math
import sys
import time
from types import SimpleNamespace
from typing import Any


def build_hud_shield_and_aura_components(*, AppKit: Any, Foundation: Any, Quartz: Any, objc: Any, CapsuleOverlayView: Any, _should_hide_from_capture: Any) -> SimpleNamespace:
    def _apple_liquid_rgb(phase: float, shift: float = 0.0) -> tuple[float, float, float]:
        stops = (
            (0.35, 0.78, 0.98),
            (0.49, 0.42, 0.99),
            (0.84, 0.48, 0.94),
            (0.98, 0.52, 0.62),
        )
        t = (float(phase) * 0.22 + float(shift)) % float(len(stops))
        i0 = int(t) % len(stops)
        i1 = (i0 + 1) % len(stops)
        f = t - math.floor(t)
        f = f * f * (3.0 - 2.0 * f)
        c0, c1 = stops[i0], stops[i1]
        return (
            c0[0] + (c1[0] - c0[0]) * f,
            c0[1] + (c1[1] - c0[1]) * f,
            c0[2] + (c1[2] - c0[2]) * f,
        )

    def _perimeter_point(u: float, w: float, h: float, inset: float = 2.0) -> tuple[float, float]:
        x0, y0 = inset, inset
        rw = max(1.0, w - inset * 2.0)
        rh = max(1.0, h - inset * 2.0)
        perim = 2.0 * (rw + rh)
        d = (float(u) % 1.0) * perim
        if d < rw:
            return (x0 + d, y0 + rh)
        d -= rw
        if d < rh:
            return (x0 + rw, y0 + rh - d)
        d -= rh
        if d < rw:
            return (x0 + rw - d, y0)
        d -= rw
        return (x0, y0 + d)

    def _draw_orbiting_prism_gleam(
        w: float,
        h: float,
        phase: float,
        alpha: float,
        speed: float = 0.095,
        orb_count: int = 2,
        base_radius: float = 44.0,
    ) -> None:
        if alpha <= 0.01 or w < 80.0 or h < 80.0:
            return
        for k in range(orb_count):
            u_head = (phase * speed + k / float(max(1, orb_count))) % 1.0
            r, g, b = _apple_liquid_rgb(phase, k * 1.9 + 0.4)
            trail_steps = 12
            for s in range(trail_steps):
                frac = 1.0 - (s / float(trail_steps))
                u = (u_head - s * 0.0085) % 1.0
                px, py = _perimeter_point(u, w, h, inset=2.0)
                rad = base_radius * (0.48 + 0.52 * frac)
                glow_a = alpha * (0.14 * (frac ** 1.9))
                if glow_a <= 0.003:
                    continue
                AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(
                    min(1.0, r * 0.72 + 0.28),
                    min(1.0, g * 0.72 + 0.28),
                    min(1.0, b * 0.72 + 0.28),
                    glow_a,
                ).setFill()
                AppKit.NSBezierPath.bezierPathWithOvalInRect_(
                    Foundation.NSMakeRect(px - rad, py - rad, rad * 2.0, rad * 2.0)
                ).fill()

    def _apply_continuous_pill_layer(view, height: float) -> None:
        if view is None:
            return
        view.setWantsLayer_(True)
        layer = view.layer()
        if layer is not None:
            layer.setCornerRadius_(float(height) * 0.5)
            layer.setMasksToBounds_(True)
            if hasattr(layer, "setCornerCurve_"):
                layer.setCornerCurve_(getattr(Quartz, "kCACornerCurveContinuous", "continuous"))

    def _query_single_quartz_window_bounds(wid: int) -> tuple[bool, tuple[float, float, float, float]] | None:
        """O(1) 极速查询单个目标窗口的实时 Quartz 坐标（供 HID 拖拽回调 ~0.03ms 直通跟随，免遍历全桌面窗口表）。"""
        if wid <= 0:
            return None
        try:
            wins = Quartz.CGWindowListCopyWindowInfo(
                Quartz.kCGWindowListOptionIncludingWindow,
                int(wid),
            )
            for w in wins or ():
                if int(w.get(Quartz.kCGWindowNumber, -1)) != int(wid):
                    continue
                alpha = float(w.get(Quartz.kCGWindowAlpha, 1.0))
                is_onscreen = bool(w.get(Quartz.kCGWindowIsOnscreen, False))
                b = w.get(Quartz.kCGWindowBounds, {}) or {}
                qx, qy = float(b.get("X", 0.0)), float(b.get("Y", 0.0))
                qw, qh = float(b.get("Width", 0.0)), float(b.get("Height", 0.0))
                if qw >= 40.0 and qh >= 30.0 and (alpha > 0.01 or not is_onscreen):
                    return (is_onscreen, (qx, qy, qw, qh))
        except Exception:
            pass
        return None

    def _query_all_live_quartz_windows(target_wids: set[int]) -> dict[int, tuple[bool, tuple[float, float, float, float]]]:
        if not target_wids:
            return {}
        if len(target_wids) <= 4:
            fast_out: dict[int, tuple[bool, tuple[float, float, float, float]]] = {}
            for q_wid in target_wids:
                hit = _query_single_quartz_window_bounds(q_wid)
                if hit is not None:
                    fast_out[int(q_wid)] = hit
            if fast_out:
                return fast_out
        out: dict[int, tuple[bool, tuple[float, float, float, float]]] = {}
        try:
            wins = Quartz.CGWindowListCopyWindowInfo(
                Quartz.kCGWindowListOptionAll | Quartz.kCGWindowListExcludeDesktopElements,
                Quartz.kCGNullWindowID,
            )
            for w in wins or []:
                wid = int(w.get(Quartz.kCGWindowNumber, -1))
                if wid not in target_wids:
                    continue
                alpha = float(w.get(Quartz.kCGWindowAlpha, 1.0))
                is_onscreen = bool(w.get(Quartz.kCGWindowIsOnscreen, False))
                b = w.get(Quartz.kCGWindowBounds, {}) or {}
                qx, qy = float(b.get("X", 0.0)), float(b.get("Y", 0.0))
                qw, qh = float(b.get("Width", 0.0)), float(b.get("Height", 0.0))
                if qw >= 40.0 and qh >= 30.0 and (alpha > 0.01 or not is_onscreen):
                    out[wid] = (is_onscreen, (qx, qy, qw, qh))
        except Exception:
            pass
        return out

    def _build_egolite_dot_pattern(tile_step: float = 11.0, dot_diameter: float = 2.1, alpha: float = 0.50) -> "AppKit.NSColor":
        sz = Foundation.NSMakeSize(tile_step, tile_step)
        tile = AppKit.NSImage.alloc().initWithSize_(sz)
        tile.lockFocus()
        AppKit.NSColor.clearColor().setFill()
        AppKit.NSBezierPath.fillRect_(Foundation.NSMakeRect(0.0, 0.0, tile_step, tile_step))
        offset = (tile_step - dot_diameter) * 0.5
        dot_rect = Foundation.NSMakeRect(offset, offset, dot_diameter, dot_diameter)
        AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.93, 0.97, 1.0, alpha).setFill()
        AppKit.NSBezierPath.bezierPathWithOvalInRect_(dot_rect).fill()
        tile.unlockFocus()
        return AppKit.NSColor.colorWithPatternImage_(tile)


    def _build_menubar_dot_image(rgb: tuple[float, float, float], active: bool) -> "AppKit.NSImage":
        sz = Foundation.NSMakeSize(18.0, 18.0)
        img = AppKit.NSImage.alloc().initWithSize_(sz)
        img.lockFocus()
        r, g, b = rgb
        outer = Foundation.NSMakeRect(3.5, 3.5, 11.0, 11.0)
        ring = AppKit.NSBezierPath.bezierPathWithOvalInRect_(outer)
        ring.setLineWidth_(1.2)
        if active:
            AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(r, g, b, 0.88).setStroke()
            ring.stroke()
            core = Foundation.NSMakeRect(6.5, 6.5, 5.0, 5.0)
            AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(r, g, b, 0.98).setFill()
            AppKit.NSBezierPath.bezierPathWithOvalInRect_(core).fill()
            img.setTemplate_(False)
        else:
            AppKit.NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.85).setStroke()
            ring.stroke()
            core = Foundation.NSMakeRect(7.0, 7.0, 4.0, 4.0)
            AppKit.NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.65).setFill()
            AppKit.NSBezierPath.bezierPathWithOvalInRect_(core).fill()
            img.setTemplate_(True)
        img.unlockFocus()
        return img

    class WindowLockShieldView(AppKit.NSView):
        def initWithFrame_(self, frame):
            self = objc.super(WindowLockShieldView, self).initWithFrame_(frame)
            if self is not None:
                self.lock_alpha = 0.0
                self.breath_pulse = 0.5
                self.nudge_pulse = 0.0
                self.human_takeover = False
                self.step_label = ""
                self.virtual_cursor_local: tuple[float, float] | None = None
                self.on_blocked_click = None
            return self

        def isOpaque(self) -> bool:
            return False

        def acceptsFirstMouse_(self, _event) -> bool:
            return True

        def _swallow_and_nudge(self) -> None:
            cb = getattr(self, "on_blocked_click", None)
            if cb is not None:
                cb()

        def mouseDown_(self, _event):
            self._swallow_and_nudge()

        def rightMouseDown_(self, _event):
            self._swallow_and_nudge()

        def otherMouseDown_(self, _event):
            self._swallow_and_nudge()

        def mouseDragged_(self, _event):
            pass

        def scrollWheel_(self, _event):
            self._swallow_and_nudge()

        def drawRect_(self, _dirty):
            a = float(getattr(self, "lock_alpha", 0.0))
            takeover = bool(getattr(self, "human_takeover", False))
            bounds = self.bounds()
            w = float(bounds.size.width)
            h = float(bounds.size.height)
            if w < 40.0 or h < 40.0:
                return

            corner = 12.0
            ctx = AppKit.NSGraphicsContext.currentContext()
            ctx.saveGraphicsState()
            clip_path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(bounds, corner, corner)
            clip_path.addClip()

            if takeover:
                border_r = Foundation.NSInsetRect(bounds, 1.0, 1.0)
                b_path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(border_r, corner - 0.6, corner - 0.6)
                b_path.setLineWidth_(1.25)
                AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.98, 0.78, 0.34, 0.55 * a).setStroke()
                b_path.stroke()
                ctx.restoreGraphicsState()
                return

            if a <= 0.01:
                ctx.restoreGraphicsState()
                return

            pulse = float(getattr(self, "breath_pulse", 0.5))
            nudge = float(getattr(self, "nudge_pulse", 0.0))
            phase = 0.0 if getattr(self, "reduce_motion", False) else time.monotonic()

            r1, g1, b1 = _apple_liquid_rgb(phase, 0.0)
            r2, g2, b2 = _apple_liquid_rgb(phase, 1.35)
            layers = 10
            step_w = 2.8
            for i in range(layers):
                inset = 0.8 + i * step_w
                falloff = ((layers - i) / float(layers)) ** 2.25
                mix = i / float(max(1, layers - 1))
                rr = r1 * (1.0 - mix) + r2 * mix
                gg = g1 * (1.0 - mix) + g2 * mix
                bb = b1 * (1.0 - mix) + b2 * mix
                ring_a = min(0.38, (0.25 + 0.06 * pulse + 0.12 * nudge) * falloff * a)
                if ring_a <= 0.004:
                    continue
                rect = Foundation.NSInsetRect(bounds, inset, inset)
                if rect.size.width <= 12.0 or rect.size.height <= 12.0:
                    break
                rad = max(3.0, corner - inset * 0.35)
                ring_p = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(rect, rad, rad)
                ring_p.setLineWidth_(step_w + 0.85)
                AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(rr, gg, bb, ring_a).setStroke()
                ring_p.stroke()

            _draw_orbiting_prism_gleam(w, h, phase, a * (0.82 + 0.18 * pulse), speed=0.11, orb_count=2, base_radius=34.0)

            rim = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                Foundation.NSInsetRect(bounds, 0.8, 0.8), corner - 0.5, corner - 0.5
            )
            rim.setLineWidth_(1.4)
            AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(
                min(1.0, r1 * 0.58 + 0.42),
                min(1.0, g1 * 0.58 + 0.42),
                min(1.0, b1 * 0.58 + 0.42),
                min(0.92, (0.70 + 0.16 * pulse + 0.18 * nudge) * a),
            ).setStroke()
            rim.stroke()
            ctx.restoreGraphicsState()

    class NonKeyOverlayPanel(AppKit.NSPanel):
        """永不抢夺 Key/Main 焦点的系统级悬浮面板。"""

        def canBecomeKeyWindow(self) -> bool:
            return False

        def canBecomeMainWindow(self) -> bool:
            return False

    _sl_bridge_cache: dict[str, Any] = {"ready": False, "ok": False}

    def _ensure_skylight_space_bridge() -> dict[str, Any]:
        if _sl_bridge_cache["ready"]:
            return _sl_bridge_cache
        _sl_bridge_cache["ready"] = True
        import ctypes as c
        try:
            sl = c.CDLL("/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight")
            cf = c.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
            cid_t, sid_t, wid_t, ptr_t = c.c_uint32, c.c_uint64, c.c_uint32, c.c_void_p

            fn_conn = sl.SLSMainConnectionID
            fn_conn.argtypes, fn_conn.restype = [], cid_t
            fn_active = sl.SLSGetActiveSpace
            fn_active.argtypes, fn_active.restype = [cid_t], sid_t
            fn_copy_sp = sl.SLSCopySpacesForWindows
            fn_copy_sp.argtypes, fn_copy_sp.restype = [cid_t, c.c_int, ptr_t], ptr_t
            fn_attach = sl.SLSSpaceAddWindowsAndRemoveFromSpaces
            fn_attach.argtypes, fn_attach.restype = [cid_t, sid_t, ptr_t, c.c_uint32], None

            fn_copy_disp = getattr(sl, "SLSCopyManagedDisplayForWindow", None)
            if fn_copy_disp is not None:
                fn_copy_disp.argtypes, fn_copy_disp.restype = [cid_t, wid_t], ptr_t
            fn_disp_anim = getattr(sl, "SLSManagedDisplayIsAnimating", None)
            if fn_disp_anim is not None:
                fn_disp_anim.argtypes, fn_disp_anim.restype = [cid_t, ptr_t], c.c_bool

            fn_add_move_grp = getattr(sl, "SLSAddWindowToWindowMovementGroup", None) or getattr(
                sl, "CGSAddWindowToWindowMovementGroup", None
            )
            if fn_add_move_grp is not None:
                fn_add_move_grp.argtypes, fn_add_move_grp.restype = [cid_t, wid_t, wid_t], c.c_int
            fn_rem_move_grp = getattr(sl, "SLSRemoveWindowFromWindowMovementGroup", None) or getattr(
                sl, "CGSRemoveWindowFromWindowMovementGroup", None
            )
            if fn_rem_move_grp is not None:
                fn_rem_move_grp.argtypes, fn_rem_move_grp.restype = [cid_t, wid_t, wid_t], c.c_int

            cf_arr_cnt = cf.CFArrayGetCount
            cf_arr_cnt.argtypes, cf_arr_cnt.restype = [ptr_t], c.c_long
            cf_arr_val = cf.CFArrayGetValueAtIndex
            cf_arr_val.argtypes, cf_arr_val.restype = [ptr_t, c.c_long], ptr_t
            cf_num_val = cf.CFNumberGetValue
            cf_num_val.argtypes, cf_num_val.restype = [ptr_t, c.c_int, ptr_t], c.c_bool
            cf_rel = cf.CFRelease
            cf_rel.argtypes, cf_rel.restype = [ptr_t], None

            _sl_bridge_cache.update({
                "ok": True,
                "ctypes": c,
                "conn": fn_conn,
                "active": fn_active,
                "copy_sp": fn_copy_sp,
                "attach": fn_attach,
                "copy_disp": fn_copy_disp,
                "disp_anim": fn_disp_anim,
                "add_move_grp": fn_add_move_grp,
                "rem_move_grp": fn_rem_move_grp,
                "cf_arr_cnt": cf_arr_cnt,
                "cf_arr_val": cf_arr_val,
                "cf_num_val": cf_num_val,
                "cf_rel": cf_rel,
            })
        except Exception:
            _sl_bridge_cache["ok"] = False
        return _sl_bridge_cache

    def _sl_sync_window_movement_group(parent_wid: int, child_wids: list[int], attach: bool = True) -> set[int]:
        """尝试将护盾/胶囊窗口加入目标窗口的 WindowServer 内核移动组（同扫描帧同步位移）；若跨进程受限则安全降级。"""
        if parent_wid <= 0 or not child_wids:
            return set()
        br = _ensure_skylight_space_bridge()
        if not br.get("ok"):
            return set()
        fn = br.get("add_move_grp") if attach else br.get("rem_move_grp")
        if fn is None:
            return set()
        succeeded: set[int] = set()
        try:
            cid = br["conn"]()
            if not cid:
                return set()
            for cw in child_wids:
                cwi = int(cw)
                if cwi <= 0 or cwi == int(parent_wid):
                    continue
                try:
                    rc = int(fn(cid, int(parent_wid), cwi))
                    if rc == 0:
                        succeeded.add(cwi)
                except Exception:
                    continue
        except Exception:
            return succeeded
        return succeeded

    def _sl_get_active_space() -> int:
        br = _ensure_skylight_space_bridge()
        if not br.get("ok"):
            return 0
        try:
            cid = br["conn"]()
            return int(br["active"](cid)) if cid else 0
        except Exception:
            return 0

    def _sl_get_window_spaces(wid: int) -> tuple[int, ...]:
        if wid <= 0:
            return ()
        br = _ensure_skylight_space_bridge()
        if not br.get("ok"):
            return ()
        c = br["ctypes"]
        arr_ptr = 0
        try:
            cid = br["conn"]()
            if not cid:
                return ()
            ns_arr = Foundation.NSArray.arrayWithObject_(int(wid))
            arr_ptr = br["copy_sp"](cid, 0x7, objc.pyobjc_id(ns_arr))
            if not arr_ptr:
                return ()
            cnt = int(br["cf_arr_cnt"](arr_ptr))
            out: list[int] = []
            val_buf = c.c_int64(0)
            for i in range(max(0, min(cnt, 8))):
                num_ptr = br["cf_arr_val"](arr_ptr, i)
                if num_ptr and br["cf_num_val"](num_ptr, 4, c.byref(val_buf)):
                    if int(val_buf.value) > 0:
                        out.append(int(val_buf.value))
            return tuple(out)
        except Exception:
            return ()
        finally:
            if arr_ptr:
                try:
                    br["cf_rel"](arr_ptr)
                except Exception:
                    pass

    def _sl_is_display_animating(wid: int) -> bool:
        if wid <= 0:
            return False
        br = _ensure_skylight_space_bridge()
        if not br.get("ok") or br.get("copy_disp") is None or br.get("disp_anim") is None:
            return False
        disp_ptr = 0
        try:
            cid = br["conn"]()
            if not cid:
                return False
            disp_ptr = br["copy_disp"](cid, int(wid))
            if not disp_ptr:
                return False
            return bool(br["disp_anim"](cid, disp_ptr))
        except Exception:
            return False
        finally:
            if disp_ptr:
                try:
                    br["cf_rel"](disp_ptr)
                except Exception:
                    pass

    def _sl_bind_windows_to_space(space_id: int, wids: list[int]) -> bool:
        if space_id <= 0:
            return False
        valid = [int(w) for w in wids if int(w) > 0]
        if not valid:
            return False
        br = _ensure_skylight_space_bridge()
        if not br.get("ok"):
            return False
        try:
            cid = br["conn"]()
            if not cid:
                return False
            ns_wins = Foundation.NSArray.arrayWithArray_(valid)
            br["attach"](cid, int(space_id), objc.pyobjc_id(ns_wins), 0x7)
            return True
        except Exception:
            return False

    capsule_space = 0

    def _pin_capsule(win):
        nonlocal capsule_space
        import ctypes as c

        try:
            sl = c.CDLL("/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight")
            cid_t, sid_t, array_t = c.c_uint32, c.c_uint64, c.c_void_p

            def bind(name, result, *args):
                fn = getattr(sl, name)
                fn.argtypes, fn.restype = args, result
                return fn

            connection = bind("SLSMainConnectionID", cid_t)
            create = bind("SLSSpaceCreate", sid_t, cid_t, c.c_int, c.c_void_p)
            level = bind("SLSSpaceSetAbsoluteLevel", c.c_int, cid_t, sid_t, c.c_int)
            show = bind("SLSShowSpaces", None, cid_t, array_t)
            attach = bind("SLSSpaceAddWindowsAndRemoveFromSpaces", None, cid_t, sid_t, array_t, c.c_uint32)
            cid, wid = connection(), int(win.windowNumber())
            if not cid or wid <= 0:
                return
            if not capsule_space:
                capsule_space = create(cid, 1, None)
                if not capsule_space:
                    return
            if level(cid, capsule_space, 0) != 0:
                return
            spaces = Foundation.NSArray.arrayWithObject_(capsule_space)
            windows = Foundation.NSArray.arrayWithObject_(wid)
            show(cid, objc.pyobjc_id(spaces))
            attach(cid, capsule_space, objc.pyobjc_id(windows), 0x7)
        except (AttributeError, OSError, TypeError, ValueError, c.ArgumentError):
            return

    class ShieldSlot:
        """单个原生受控窗口的三级 GPU 液态流光护盾 + 内嵌 57pt 半圆玻璃胶囊槽位（支持双弹簧丝滑过渡）。"""

        def __init__(self, wid: int, on_nudge_cb):
            self.wid = int(wid)
            self.alpha = 0.0
            self.alpha_vel = 0.0
            self.presence = 0.0
            self.presence_vel = 0.0
            self.boost = 0.0
            self.boost_vel = 0.0
            self.primed = False
            self.nudge_until = 0.0
            self.bounds = None
            self.moving_until = 0.0
            self.paint_key = None
            self.cur_x = -1.0
            self.cur_y = -1.0
            self.cur_vx = 0.0
            self.cur_vy = 0.0
            self._on_nudge_cb = on_nudge_cb
            self.movement_grouped_children: set[int] = set()
            self._movement_group_attempted: set[int] = set()

            panel_mask = AppKit.NSWindowStyleMaskBorderless | getattr(AppKit, "NSWindowStyleMaskNonActivatingPanel", 1 << 7)
            col_behav = AppKit.NSWindowCollectionBehaviorIgnoresCycle | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary

            init_r = Foundation.NSMakeRect(0, 0, 400, 300)
            self.shield_win = NonKeyOverlayPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                init_r, panel_mask, AppKit.NSBackingStoreBuffered, False
            )
            self.shield_win.setFloatingPanel_(False)
            self.shield_win.setBecomesKeyOnlyIfNeeded_(True)
            self.shield_win.setOpaque_(False)
            self.shield_win.setBackgroundColor_(AppKit.NSColor.clearColor())
            self.shield_win.setHasShadow_(False)
            self.shield_win.setIgnoresMouseEvents_(True)
            self.shield_win.setLevel_(AppKit.NSNormalWindowLevel)
            self.shield_win.setCollectionBehavior_(col_behav)
            if _should_hide_from_capture() and hasattr(AppKit, "NSWindowSharingNone"):
                self.shield_win.setSharingType_(AppKit.NSWindowSharingNone)

            self.shield_view = AuraFrameView.alloc().initWithFrame_(init_r)
            self.shield_view.corner_radius = 11.5
            self.shield_view.on_blocked_click = self._trigger_nudge
            self.shield_win.setContentView_(self.shield_view)

            bar_r = Foundation.NSMakeRect(0, 0, 336.0, 57.0)
            self.bar_win = NonKeyOverlayPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                bar_r, panel_mask, AppKit.NSBackingStoreBuffered, False
            )
            self.bar_win.setFloatingPanel_(False)
            self.bar_win.setHidesOnDeactivate_(False)
            self.bar_win.setWorksWhenModal_(True)
            self.bar_win.setBecomesKeyOnlyIfNeeded_(True)
            self.bar_win.setOpaque_(False)
            self.bar_win.setBackgroundColor_(AppKit.NSColor.clearColor())
            self.bar_win.setHasShadow_(True)
            self.bar_win.setAcceptsMouseMovedEvents_(True)
            self.bar_win.setIgnoresMouseEvents_(False)
            self.bar_win.setLevel_(AppKit.NSNormalWindowLevel)
            self.bar_win.setCollectionBehavior_(col_behav)
            if _should_hide_from_capture() and hasattr(AppKit, "NSWindowSharingNone"):
                self.bar_win.setSharingType_(AppKit.NSWindowSharingNone)

            dark_app = AppKit.NSAppearance.appearanceNamed_(AppKit.NSAppearanceNameVibrantDark)
            if dark_app is not None:
                self.bar_win.setAppearance_(dark_app)

            self.bar_fx = AppKit.NSVisualEffectView.alloc().initWithFrame_(bar_r)
            self.bar_fx.setMaterial_(getattr(AppKit, "NSVisualEffectMaterialHUDWindow", 13))
            self.bar_fx.setBlendingMode_(AppKit.NSVisualEffectBlendingModeBehindWindow)
            self.bar_fx.setState_(AppKit.NSVisualEffectStateActive)
            _apply_continuous_pill_layer(self.bar_fx, 57.0)

            self.drag_offset = [0.0, 0.0]
            self.width_key = None
            self.desired_bar_w = 320.0

            self.bar_view = CapsuleOverlayView.alloc().initWithFrame_(bar_r)
            self.bar_view.window_id = self.wid
            self.bar_view.setAutoresizingMask_(AppKit.NSViewWidthSizable | AppKit.NSViewHeightSizable)

            def _on_slot_drag(dx: float, dy: float) -> None:
                self.drag_offset[0] += float(dx)
                self.drag_offset[1] += float(dy)
                if self._on_nudge_cb is not None:
                    self._on_nudge_cb()

            def _on_slot_reset() -> None:
                self.drag_offset = [0.0, 0.0]
                if self._on_nudge_cb is not None:
                    self._on_nudge_cb()

            self.bar_view.on_dock_drag_delta = _on_slot_drag
            self.bar_view.on_dock_drag_reset = _on_slot_reset
            self.bar_fx.addSubview_(self.bar_view)
            self.bar_host = AppKit.NSView.alloc().initWithFrame_(bar_r)
            self.bar_fx.setAutoresizingMask_(0)
            self.bar_host.addSubview_(self.bar_fx)
            self.bar_win.setContentView_(self.bar_host)
            self.shield_win.setAnimationBehavior_(AppKit.NSWindowAnimationBehaviorNone)
            self.bar_win.setAnimationBehavior_(AppKit.NSWindowAnimationBehaviorNone)
            self.bound_space = 0
            self.exit_time = None
            self.frame = None
            self.inner_fx = (0.0, 0.0, 336.0, 57.0)
            self.entry_time = None

        def _trigger_nudge(self) -> None:
            self.nudge_until = time.monotonic() + 1.25
            if self._on_nudge_cb is not None:
                self._on_nudge_cb()

        def sync_movement_group(self) -> None:
            pending: list[int] = []
            for win_obj in (self.shield_win, self.bar_win):
                try:
                    if win_obj.isVisible():
                        wn = int(win_obj.windowNumber())
                        if wn > 0 and wn not in self._movement_group_attempted:
                            self._movement_group_attempted.add(wn)
                            pending.append(wn)
                except Exception:
                    continue
            if pending:
                added = _sl_sync_window_movement_group(self.wid, pending, attach=True)
                if added:
                    self.movement_grouped_children.update(added)

        def detach_movement_group(self) -> None:
            if self.movement_grouped_children:
                _sl_sync_window_movement_group(self.wid, list(self.movement_grouped_children), attach=False)
                self.movement_grouped_children.clear()
            self._movement_group_attempted.clear()

        def suspend_offscreen(self) -> None:
            self.detach_movement_group()
            self.bounds = self.paint_key = None
            self.bound_space = 0
            self.suspend_aura_animation()
            if self.shield_win.isVisible():
                self.shield_win.setIgnoresMouseEvents_(True)
                self.shield_win.orderOut_(None)
            if self.bar_win.isVisible():
                self.bar_win.orderOut_(None)

        def suspend_aura_animation(self) -> None:
            if hasattr(self.shield_view, "_set_gpu_animations"):
                self.shield_view._set_gpu_animations(False)

        def hide_immediately(self) -> None:
            self.suspend_aura_animation()
            self.suspend_offscreen()
            self.alpha = 0.0
            self.alpha_vel = 0.0
            self.presence = 0.0
            self.presence_vel = 0.0
            self.boost = 0.0
            self.boost_vel = 0.0
            self.primed = False

        def close(self) -> None:
            self.hide_immediately()
            self.shield_view.on_blocked_click = None

    class AuraFrameView(AppKit.NSView):
        """Apple Intelligence 三级 GPU CoreAnimation 液态玻璃流光：
        - `presence_level` (`0..1`): 控制特效整体显隐（退出态 `0.0` <-> 接管/激活态 `1.0`）；
        - `boost_level` (`0..1+`): 控制从『真人临时接管基准流光（`boost=0.0`）』到『AI 接管强流光 + 宽域向内扩散（`boost=1.0`）』的无级丝滑插值。
        """

        def initWithFrame_(self, frame):
            self = objc.super(AuraFrameView, self).initWithFrame_(frame)
            if self is not None:
                self.intensity = 0.0
                self.presence_level = None
                self.boost_level = 0.0
                self.corner_radius = 18.0
                self.on_blocked_click = None
                self.rgb = (0.82, 0.86, 0.92)
                self._gpu_built = False
                self._gpu_size = (0.0, 0.0, 18.0)
                self._gpu_animating = False
                self._dim_layer = None
                self._deep_host = None
                self._deep_mask = None
                self._conic_deep_a = None
                self._conic_deep_b = None
                self._wide_host = None
                self._wide_mask = None
                self._conic_a = None
                self._conic_b = None
                self._mid_host = None
                self._mid_mask = None
                self._conic_mid = None
                self._bezel_host = None
                self._bezel_mask = None
                self._conic_bezel = None
                self._last_bezel_lw = 2.0
                try:
                    self.setWantsLayer_(True)
                except Exception:
                    pass
            return self

        def isOpaque(self) -> bool:
            return False

        def acceptsFirstMouse_(self, _event) -> bool:
            return True

        @objc.python_method
        def _swallow_and_nudge(self) -> None:
            cb = getattr(self, "on_blocked_click", None)
            if cb is not None:
                cb()

        def mouseDown_(self, _event):
            self._swallow_and_nudge()

        def rightMouseDown_(self, _event):
            self._swallow_and_nudge()

        def otherMouseDown_(self, _event):
            self._swallow_and_nudge()

        def mouseDragged_(self, _event):
            pass

        def scrollWheel_(self, _event):
            self._swallow_and_nudge()

        @objc.python_method
        def _cg_color(self, r: float, g: float, b: float, a: float):
            import Quartz as _Q
            return _Q.CGColorCreateGenericRGB(float(r), float(g), float(b), float(a))

        @objc.python_method
        def _build_gaussian_border_mask(self, w: float, h: float, corner_pt: float, blur_pt: float, edge_pt: float, passes: int = 2):
            import Quartz as _Q
            aspect = max(0.25, min(4.0, float(h) / max(1.0, float(w))))
            mw = 384
            mh = max(64, int(round(mw * aspect)))
            sx = float(mw) / max(1.0, float(w))
            sy = float(mh) / max(1.0, float(h))
            sc = 0.5 * (sx + sy)
            cr = max(2.0, float(corner_pt) * sc)
            blur_px = max(1.5, float(blur_pt) * sc)
            edge_px = max(0.5, float(edge_pt) * sc)

            cs = _Q.CGColorSpaceCreateDeviceRGB()
            ctx = _Q.CGBitmapContextCreate(
                None, mw, mh, 8, mw * 4, cs, _Q.kCGImageAlphaPremultipliedLast
            )
            if ctx is None:
                return None

            inner_rect = _Q.CGRectMake(0.0, 0.0, float(mw), float(mh))
            clip_path = _Q.CGPathCreateWithRoundedRect(inner_rect, cr, cr, None)
            _Q.CGContextAddPath(ctx, clip_path)
            _Q.CGContextClip(ctx)

            pad = max(24.0, blur_px * 2.5)
            outer_rect = _Q.CGRectMake(-pad, -pad, float(mw) + pad * 2.0, float(mh) + pad * 2.0)
            hole_rect = _Q.CGRectMake(edge_px, edge_px, max(4.0, float(mw) - edge_px * 2.0), max(4.0, float(mh) - edge_px * 2.0))
            hole_cr = max(1.0, cr - edge_px * 0.6)
            ring_path = _Q.CGPathCreateMutable()
            _Q.CGPathAddRect(ring_path, None, outer_rect)
            hole_path = _Q.CGPathCreateWithRoundedRect(hole_rect, hole_cr, hole_cr, None)
            _Q.CGPathAddPath(ring_path, None, hole_path)

            white = self._cg_color(1.0, 1.0, 1.0, 1.0)
            _Q.CGContextSetFillColorWithColor(ctx, white)
            _Q.CGContextSetShadowWithColor(ctx, _Q.CGSizeMake(0.0, 0.0), blur_px, white)
            for _ in range(max(1, int(passes))):
                _Q.CGContextAddPath(ctx, ring_path)
                _Q.CGContextEOFillPath(ctx)

            return _Q.CGBitmapContextCreateImage(ctx)

        @objc.python_method
        def _make_conic_layer(self, diag: float, cx: float, cy: float, stops_rgba: list, locations: list, opacity: float = 1.0):
            import Quartz as _Q
            g = _Q.CAGradientLayer.layer()
            g.setType_(_Q.kCAGradientLayerConic)
            g.setBounds_(_Q.CGRectMake(0.0, 0.0, diag, diag))
            g.setPosition_(_Q.CGPointMake(cx, cy))
            g.setStartPoint_(_Q.CGPointMake(0.5, 0.5))
            g.setEndPoint_(_Q.CGPointMake(0.5, 0.0))
            g.setColors_([self._cg_color(*c) for c in stops_rgba])
            g.setLocations_(locations)
            g.setOpacity_(float(opacity))
            return g

        @objc.python_method
        def _ensure_gpu_layers(self, w: float, h: float) -> None:
            import Quartz as _Q
            root = self.layer()
            if root is None:
                self.setWantsLayer_(True)
                root = self.layer()
            if root is None or w < 40.0 or h < 40.0:
                return
            corner = max(4.0, float(getattr(self, "corner_radius", 18.0)))
            if (
                self._gpu_built
                and abs(self._gpu_size[0] - w) <= 1.0
                and abs(self._gpu_size[1] - h) <= 1.0
                and abs(self._gpu_size[2] - corner) <= 0.2
            ):
                return

            self._gpu_size = (w, h, corner)
            root.setCornerRadius_(corner)
            if hasattr(root, "setCornerCurve_"):
                root.setCornerCurve_(getattr(_Q, "kCACornerCurveContinuous", "continuous"))
            root.setMasksToBounds_(True)
            root.setSublayers_(None)

            full_rect = _Q.CGRectMake(0.0, 0.0, w, h)
            cx, cy = w * 0.5, h * 0.5
            diag = math.hypot(w, h) * 1.18

            # 0) 极克制深海景深暗化层（仅在 AI 主动控制 boost>0 时轻柔显现，用户临时接管时 0.0 完全清透）
            dim = _Q.CALayer.layer()
            dim.setFrame_(full_rect)
            dim.setBackgroundColor_(self._cg_color(0.014, 0.024, 0.052, 1.0))
            dim.setOpacity_(0.0)
            root.addSublayer_(dim)
            self._dim_layer = dim

            stops_primary = [
                (0.20, 0.48, 1.00, 1.00),
                (0.26, 0.68, 0.96, 0.92),
                (0.44, 0.70, 0.96, 0.86),
                (0.48, 0.44, 1.00, 1.00),
                (0.76, 0.46, 0.94, 0.92),
                (0.30, 0.64, 1.00, 1.00),
                (0.20, 0.48, 1.00, 1.00),
            ]
            locs_primary = [0.0, 0.16, 0.30, 0.48, 0.66, 0.84, 1.0]

            stops_secondary = [
                (0.40, 0.64, 0.94, 0.76),
                (0.24, 0.56, 1.00, 0.90),
                (0.60, 0.42, 0.98, 0.85),
                (0.28, 0.84, 0.98, 0.92),
                (0.40, 0.64, 0.94, 0.76),
            ]
            locs_secondary = [0.0, 0.25, 0.52, 0.78, 1.0]

            # 0.5) AI 控制增强态宽域大气向内流光层（54..96pt 深度高斯羽化，随 boost 0->1 丝滑向窗口内部舒展扩散）
            deep_blur = min(96.0, max(54.0, min(w, h) * 0.122))
            deep_host = _Q.CALayer.layer()
            deep_host.setFrame_(full_rect)
            deep_host.setOpacity_(0.0)
            conic_deep_a = self._make_conic_layer(diag, cx, cy, stops_primary, locs_primary, opacity=0.95)
            conic_deep_b = self._make_conic_layer(diag, cx, cy, stops_secondary, locs_secondary, opacity=0.62)
            deep_host.addSublayer_(conic_deep_a)
            deep_host.addSublayer_(conic_deep_b)
            deep_mask = _Q.CALayer.layer()
            deep_mask.setFrame_(full_rect)
            deep_img = self._build_gaussian_border_mask(w, h, corner, blur_pt=deep_blur, edge_pt=5.0, passes=3)
            if deep_img is not None:
                deep_mask.setContents_(deep_img)
            deep_host.setMask_(deep_mask)
            root.addSublayer_(deep_host)
            self._deep_host = deep_host
            self._deep_mask = deep_mask
            self._conic_deep_a = conic_deep_a
            self._conic_deep_b = conic_deep_b

            # 1) 基准四周柔和流光晕层（22..40pt，真人临时接管时即保持此基准强度与范围，AI 控制时进一步提亮）
            wide_host = _Q.CALayer.layer()
            wide_host.setFrame_(full_rect)
            wide_host.setOpacity_(0.0)
            conic_a = self._make_conic_layer(diag, cx, cy, stops_primary, locs_primary, opacity=0.92)
            conic_b = self._make_conic_layer(diag, cx, cy, stops_secondary, locs_secondary, opacity=0.52)
            wide_host.addSublayer_(conic_a)
            wide_host.addSublayer_(conic_b)
            wide_mask = _Q.CALayer.layer()
            wide_mask.setFrame_(full_rect)
            wide_blur = min(40.0, max(22.0, min(w, h) * 0.052))
            mid_blur = min(12.0, max(7.5, wide_blur * 0.30))
            wide_img = self._build_gaussian_border_mask(w, h, corner, blur_pt=wide_blur, edge_pt=2.2, passes=2)
            if wide_img is not None:
                wide_mask.setContents_(wide_img)
            wide_host.setMask_(wide_mask)
            root.addSublayer_(wide_host)
            self._wide_host = wide_host
            self._wide_mask = wide_mask
            self._conic_a = conic_a
            self._conic_b = conic_b

            # 2) 中层晶透液态边缘光带
            mid_host = _Q.CALayer.layer()
            mid_host.setFrame_(full_rect)
            mid_host.setOpacity_(0.0)
            conic_mid = self._make_conic_layer(diag, cx, cy, stops_primary, locs_primary, opacity=1.0)
            mid_host.addSublayer_(conic_mid)
            mid_mask = _Q.CALayer.layer()
            mid_mask.setFrame_(full_rect)
            mid_img = self._build_gaussian_border_mask(w, h, corner, blur_pt=mid_blur, edge_pt=1.5, passes=2)
            if mid_img is not None:
                mid_mask.setContents_(mid_img)
            mid_host.setMask_(mid_mask)
            root.addSublayer_(mid_host)
            self._mid_host = mid_host
            self._mid_mask = mid_mask
            self._conic_mid = conic_mid

            # 3) 外缘珍珠玻璃连续折射边（接管态 2.0pt 柔光 -> AI 控制态 2.85pt 高亮）
            bezel_host = _Q.CALayer.layer()
            bezel_host.setFrame_(full_rect)
            bezel_host.setOpacity_(0.0)
            stops_bezel = [
                (0.62, 0.76, 0.94, 0.74),
                (0.38, 0.70, 0.96, 0.80),
                (0.32, 0.54, 1.00, 0.72),
                (0.76, 0.60, 1.00, 0.90),
                (0.62, 0.76, 0.94, 0.74),
            ]
            conic_bezel = self._make_conic_layer(diag, cx, cy, stops_bezel, [0.0, 0.22, 0.50, 0.76, 1.0], opacity=1.0)
            bezel_host.addSublayer_(conic_bezel)
            bezel_mask = _Q.CAShapeLayer.layer()
            bezel_mask.setFrame_(full_rect)
            b_rect = _Q.CGRectMake(1.0, 1.0, max(4.0, w - 2.0), max(4.0, h - 2.0))
            b_path = _Q.CGPathCreateWithRoundedRect(b_rect, max(4.0, corner - 1.0), max(4.0, corner - 1.0), None)
            bezel_mask.setPath_(b_path)
            bezel_mask.setFillColor_(None)
            bezel_mask.setStrokeColor_(self._cg_color(1.0, 1.0, 1.0, 1.0))
            bezel_mask.setLineWidth_(2.0)
            bezel_host.setMask_(bezel_mask)
            root.addSublayer_(bezel_host)
            self._bezel_host = bezel_host
            self._bezel_mask = bezel_mask
            self._conic_bezel = conic_bezel
            self._last_bezel_lw = 2.0

            self._gpu_built = True
            self._gpu_animating = False

        @objc.python_method
        def _set_gpu_animations(self, running: bool) -> None:
            import Quartz as _Q
            if not self._gpu_built:
                return
            if running == self._gpu_animating:
                return
            self._gpu_animating = running
            pairs = (
                (self._conic_deep_a, 13.8, 2.0 * math.pi),
                (self._conic_deep_b, 19.4, -2.0 * math.pi),
                (self._conic_a, 11.2, 2.0 * math.pi),
                (self._conic_b, 17.6, -2.0 * math.pi),
                (self._conic_mid, 8.8, 2.0 * math.pi),
                (self._conic_bezel, 7.2, 2.0 * math.pi),
            )
            if not running:
                for lyr, _, _ in pairs:
                    if lyr is not None:
                        lyr.removeAnimationForKey_("auroraSpin")
                return
            for lyr, dur, angle in pairs:
                if lyr is None:
                    continue
                anim = _Q.CABasicAnimation.animationWithKeyPath_("transform.rotation.z")
                anim.setFromValue_(0.0)
                anim.setToValue_(float(angle))
                anim.setDuration_(float(dur))
                anim.setRepeatCount_(1e9)
                anim.setRemovedOnCompletion_(False)
                lyr.addAnimation_forKey_(anim, "auroraSpin")

        def drawRect_(self, _dirty):
            try:
                self._sync_gpu_aura()
            except Exception as exc:
                sys.stderr.write(f"[hud_worker] AuraFrameView draw error: {exc!r}\n")
                sys.stderr.flush()

        @objc.python_method
        def _sync_gpu_aura(self) -> None:
            import Quartz as _Q
            p_raw = getattr(self, "presence_level", None)
            if p_raw is None:
                legacy_a = max(0.0, min(1.0, float(getattr(self, "intensity", 0.0))))
                presence = min(1.0, legacy_a / 0.83) if legacy_a > 0.0 else 0.0
                boost = max(0.0, min(1.0, (legacy_a - 0.55) / 0.35))
            else:
                presence = max(0.0, min(1.0, float(p_raw)))
                boost = max(0.0, min(1.25, float(getattr(self, "boost_level", 0.0))))
                self.intensity = presence

            bounds = self.bounds()
            w = float(bounds.size.width)
            h = float(bounds.size.height)
            _Q.CATransaction.begin()
            _Q.CATransaction.setDisableActions_(True)
            try:
                if presence <= 0.003:
                    self._set_gpu_animations(False)
                    for lyr in (self._dim_layer, self._deep_host, self._wide_host, self._mid_host, self._bezel_host):
                        if lyr is not None:
                            lyr.setOpacity_(0.0)
                    return
                self._ensure_gpu_layers(w, h)
                reduced = getattr(self, "reduce_motion", False)
                self._set_gpu_animations(not reduced)
                breath = 0.90 if reduced else (0.90 + 0.10 * math.sin(time.monotonic() * 1.15))

                # Tier 1 (boost=0.0, 真人临时接管): 1:1 复现原基准柔和流光 (wide=0.45*b, mid=0.47*b, bezel=0.48 @ 2.0pt, dim=0, deep=0)
                # Tier 2 (boost=1.0, AI 主动控制): 宽域向内扩展 (deep=0.72*b @ 54..96pt) + 高亮流光 (wide=0.88*b, mid=0.91*b, bezel=0.96 @ 2.85pt)
                if self._dim_layer is not None:
                    self._dim_layer.setOpacity_(float(0.088 * presence * min(1.0, boost)))
                if self._deep_host is not None:
                    self._deep_host.setOpacity_(float(min(0.86, 0.72 * presence * boost * breath)))
                if self._wide_host is not None:
                    self._wide_host.setOpacity_(float(min(0.95, (0.45 + 0.43 * boost) * presence * breath)))
                if self._mid_host is not None:
                    self._mid_host.setOpacity_(float(min(0.97, (0.47 + 0.44 * boost) * presence * breath)))
                if self._bezel_host is not None:
                    self._bezel_host.setOpacity_(float(min(0.98, (0.48 + 0.48 * boost) * presence)))
                desired_lw = 2.0 + 0.85 * min(1.15, boost)
                if self._bezel_mask is not None and abs(desired_lw - self._last_bezel_lw) >= 0.03:
                    self._bezel_mask.setLineWidth_(float(desired_lw))
                    self._last_bezel_lw = desired_lw
            finally:
                _Q.CATransaction.commit()

    class RippleCanvasView(AppKit.NSView):
        def initWithFrame_(self, frame):
            self = objc.super(RippleCanvasView, self).initWithFrame_(frame)
            if self is not None:
                self.progress = 1.0
            return self

        def isOpaque(self) -> bool:
            return False

        def drawRect_(self, _dirty):
            t = float(getattr(self, "progress", 1.0))
            if t < 0.0 or t >= 1.0:
                return
            bounds = self.bounds()
            cx = float(bounds.size.width) * 0.5
            cy = float(bounds.size.height) * 0.5
            ease = 1.0 - ((1.0 - t) ** 3)
            r_outer = 5.0 + 20.0 * ease
            a_outer = max(0.0, (1.0 - ease) * 0.75)
            outer_rect = Foundation.NSMakeRect(cx - r_outer, cy - r_outer, r_outer * 2.0, r_outer * 2.0)
            outer_p = AppKit.NSBezierPath.bezierPathWithOvalInRect_(outer_rect)
            outer_p.setLineWidth_(1.2)
            AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, a_outer).setStroke()
            outer_p.stroke()
            r_inner = 2.5 + 10.0 * t
            a_inner = max(0.0, (1.0 - t) * 0.40)
            inner_rect = Foundation.NSMakeRect(cx - r_inner, cy - r_inner, r_inner * 2.0, r_inner * 2.0)
            inner_p = AppKit.NSBezierPath.bezierPathWithOvalInRect_(inner_rect)
            inner_p.setLineWidth_(0.85)
            AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, a_inner).setStroke()
            inner_p.stroke()

    return SimpleNamespace(AuraFrameView=AuraFrameView, NonKeyOverlayPanel=NonKeyOverlayPanel, RippleCanvasView=RippleCanvasView, ShieldSlot=ShieldSlot, _apply_continuous_pill_layer=_apply_continuous_pill_layer, _build_menubar_dot_image=_build_menubar_dot_image, _pin_capsule=_pin_capsule, _query_all_live_quartz_windows=_query_all_live_quartz_windows, _query_single_quartz_window_bounds=_query_single_quartz_window_bounds, _sl_bind_windows_to_space=_sl_bind_windows_to_space, _sl_get_active_space=_sl_get_active_space, _sl_get_window_spaces=_sl_get_window_spaces, _sl_is_display_animating=_sl_is_display_animating)
