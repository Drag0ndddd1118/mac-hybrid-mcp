from __future__ import annotations

import math
import sys
import time
from typing import Any

from .. import control_strings as strings
from .hud import smooth_step


def build_capsule_overlay_view_class(*, AppKit: Any, Foundation: Any, Quartz: Any, objc: Any, lang: str, DOT_COLORS: dict[str, tuple[float, float, float]], _emit_event: Any) -> Any:
    class DockActionElement(AppKit.NSAccessibilityElement):
        def accessibilityPerformPress(self):
            view = self.accessibilityParent()
            if view is None or not view.window() or not view.window().isVisible():
                return False
            if view.window().ignoresMouseEvents() or self.event_name not in view.action_events:
                return False
            view._send_action(self.event_name)
            return True

    class CapsuleOverlayView(AppKit.NSView):
        def initWithFrame_(self, frame):
            self = objc.super(CapsuleOverlayView, self).initWithFrame_(frame)
            if self is not None:
                self.window_id = None
                self._ax_key = None
                self._ax_buttons = []
                self.setAccessibilityElement_(True)
                self.setAccessibilityRole_(AppKit.NSAccessibilityGroupRole)
                self.state_name = "hidden"
                self.title_text = ""
                self.subtitle_text = ""
                self.actions: list[str] = []
                self.action_events: list[str] = []
                self.parallel_tasks = 1
                self.progress = 0.0
                self.pulse = 0.5
                self._primary_rect = Foundation.NSZeroRect
                self._secondary_rect = Foundation.NSZeroRect
                self._hover_btn = ""
                self._pressed_btn = ""
                self._tracking_area = None
                self._dragging_dock = False
                self._drag_start_screen_xy: tuple[float, float] | None = None
                self.on_dock_drag_delta = None
                self.on_dock_drag_reset = None
                self.on_instant_action = None
                self.receipt = ""
                self.receipt_alpha = 0.0
                self.content_alpha = 1.0
                self.paused = False
                self.reduce_transparency = False
            return self

        def isOpaque(self) -> bool:
            return False

        def acceptsFirstMouse_(self, _event) -> bool:
            return True

        def updateTrackingAreas(self):
            objc.super(CapsuleOverlayView, self).updateTrackingAreas()
            if self._tracking_area is not None:
                self.removeTrackingArea_(self._tracking_area)
            opts = (
                AppKit.NSTrackingMouseEnteredAndExited
                | AppKit.NSTrackingMouseMoved
                | AppKit.NSTrackingActiveAlways
                | AppKit.NSTrackingInVisibleRect
            )
            self._tracking_area = AppKit.NSTrackingArea.alloc().initWithRect_options_owner_userInfo_(
                self.bounds(), opts, self, None
            )
            self.addTrackingArea_(self._tracking_area)

        @objc.python_method
        def _hit_button_at(self, pt) -> str:
            if not self.actions or not self.action_events:
                return ""
            if Foundation.NSPointInRect(pt, self._primary_rect):
                return self.action_events[0]
            if len(self.action_events) >= 2 and Foundation.NSPointInRect(pt, self._secondary_rect):
                return self.action_events[1]
            return ""

        def mouseMoved_(self, event):
            pt = self.convertPoint_fromView_(event.locationInWindow(), None)
            hit = self._hit_button_at(pt)
            if hit != self._hover_btn:
                self._hover_btn = hit
                if hit:
                    AppKit.NSCursor.pointingHandCursor().set()
                else:
                    AppKit.NSCursor.arrowCursor().set()
                self.setNeedsDisplay_(True)

        def mouseExited_(self, _event):
            if self._hover_btn or self._pressed_btn:
                self._hover_btn = ""
                self._pressed_btn = ""
                AppKit.NSCursor.arrowCursor().set()
                self.setNeedsDisplay_(True)

        @objc.python_method
        def _send_action(self, event):
            _emit_event(event, window_id=self.window_id)
            if self.on_instant_action is not None:
                self.on_instant_action(event)

        @objc.python_method
        def _sync_accessibility(self):
            key = (self.title_text, self.subtitle_text, self.receipt, tuple(self.actions), tuple(self.action_events))
            if self._ax_key != key:
                self._ax_key = key
                self.setAccessibilityLabel_(self.receipt or (self.title_text + (", " if lang == "en" else "，") + self.subtitle_text))
                children = []
                for label, event in zip(self.actions, self.action_events, strict=False):
                    item = DockActionElement.alloc().init()
                    item.setAccessibilityParent_(self)
                    item.setAccessibilityRole_(AppKit.NSAccessibilityButtonRole)
                    item.setAccessibilityLabel_(label)
                    item.setAccessibilityEnabled_(True)
                    item.event_name = event
                    children.append(item)
                self._ax_buttons = children
                self.setAccessibilityChildren_(children)
            for item, rect in zip(self._ax_buttons, (self._primary_rect, self._secondary_rect), strict=False):
                item.setAccessibilityFrameInParentSpace_(rect)

        @objc.python_method
        def layout_button_rects(self, w: float, h: float) -> None:
            self._primary_rect = Foundation.NSZeroRect
            self._secondary_rect = Foundation.NSZeroRect
            if w <= 40.0 or h <= 20.0:
                return
            if self.state_name == "exclusive":
                if self.receipt and self.content_alpha <= 0:
                    return
                font_btn = AppKit.NSFont.systemFontOfSize_weight_(13.0, AppKit.NSFontWeightMedium)
                btn_h = 34.0
                btn_y = (h - btn_h) * 0.5
                right_edge = w - 12.0
                sec_label = self.actions[1] if len(self.actions) >= 2 else strings.label("终止任务", lang)
                ns_sec = Foundation.NSString.stringWithString_(sec_label)
                ssz = ns_sec.sizeWithAttributes_({AppKit.NSFontAttributeName: font_btn})
                sw = max(76.0, float(ssz.width) + (20.0 if lang == "en" else 24.0))
                srect = Foundation.NSMakeRect(right_edge - sw, btn_y, sw, btn_h)
                self._secondary_rect = srect

                pri_label = self.actions[0] if len(self.actions) >= 1 else strings.label("接管", lang)
                ns_pri = Foundation.NSString.stringWithString_(pri_label)
                psz = ns_pri.sizeWithAttributes_({AppKit.NSFontAttributeName: font_btn})
                pw = max(56.0, float(psz.width) + (20.0 if lang == "en" else 26.0))
                self._primary_rect = Foundation.NSMakeRect(srect.origin.x - 8.0 - pw, btn_y, pw, btn_h)
                return

            if self.actions and self.action_events:
                font_sub = AppKit.NSFont.systemFontOfSize_weight_(11.0, AppKit.NSFontWeightMedium)
                right_x = w - 12.0
                if len(self.actions) >= 2 and len(self.action_events) >= 2:
                    sec_lbl = Foundation.NSString.stringWithString_(self.actions[1])
                    csz = sec_lbl.sizeWithAttributes_({AppKit.NSFontAttributeName: font_sub})
                    cw = float(csz.width) + 12.0
                    crect = Foundation.NSMakeRect(right_x - cw, (h - 22.0) * 0.5, cw, 22.0)
                    self._secondary_rect = crect
                    right_x = crect.origin.x - 6.0
                res_lbl = Foundation.NSString.stringWithString_(self.actions[0])
                font_btn = AppKit.NSFont.systemFontOfSize_weight_(11.5, AppKit.NSFontWeightSemibold)
                rsz = res_lbl.sizeWithAttributes_({AppKit.NSFontAttributeName: font_btn})
                rw = float(rsz.width) + 20.0
                self._primary_rect = Foundation.NSMakeRect(right_x - rw, (h - 22.0) * 0.5, rw, 22.0)

        def mouseDown_(self, event):
            bounds = self.bounds()
            self.layout_button_rects(float(bounds.size.width), float(bounds.size.height))
            pt = self.convertPoint_fromView_(event.locationInWindow(), None)
            hit = self._hit_button_at(pt) if self.actions else ""
            if hit:
                self._pressed_btn = hit
                self._dragging_dock = False
                self.setNeedsDisplay_(True)
                self._send_action(hit)
                self._pressed_btn = ""
                return
            if self.state_name == "exclusive":
                if int(event.clickCount()) >= 2 and self.on_dock_drag_reset is not None:
                    self.on_dock_drag_reset()
                    return
                scr_pt = AppKit.NSEvent.mouseLocation()
                self._dragging_dock = True
                self._drag_start_screen_xy = (float(scr_pt.x), float(scr_pt.y))

        def mouseDragged_(self, event):
            if self._dragging_dock and self._drag_start_screen_xy is not None:
                scr_pt = AppKit.NSEvent.mouseLocation()
                dx = float(scr_pt.x) - self._drag_start_screen_xy[0]
                dy = float(scr_pt.y) - self._drag_start_screen_xy[1]
                self._drag_start_screen_xy = (float(scr_pt.x), float(scr_pt.y))
                if self.on_dock_drag_delta is not None:
                    self.on_dock_drag_delta(dx, dy)

        def mouseUp_(self, event):
            if self._dragging_dock:
                self._dragging_dock = False
                self._drag_start_screen_xy = None
                return
            if not self._pressed_btn:
                return
            was_pressed = self._pressed_btn
            self._pressed_btn = ""
            pt = self.convertPoint_fromView_(event.locationInWindow(), None)
            hit = self._hit_button_at(pt)
            self.setNeedsDisplay_(True)
            if hit and hit == was_pressed:
                self._send_action(hit)

        @objc.python_method
        def _draw_control_pointer(self, icx, icy, phase):
            spin = (phase % 2.4) * 150.0
            breath = 0.5 + 0.5 * math.sin(phase * 2.8)
            halo = AppKit.NSGradient.alloc().initWithColors_([
                AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.24, 0.68, 1.0, 0.13 + 0.07 * breath),
                AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.24, 0.68, 1.0, 0.0),
            ])
            if halo:
                center = Foundation.NSMakePoint(icx, icy)
                halo.drawFromCenter_radius_toCenter_radius_options_(center, 0.0, center, 12.5 + 2.2 * breath, 0)
            for idx in range(9):
                deg = (18.0 + idx * 40.0 - spin) % 360.0
                distance = abs((deg - 308.0 + 180.0) % 360.0 - 180.0)
                mask = smooth_step((distance - 26.0) / 18.0)
                if not mask:
                    continue
                ang = math.radians(deg)
                dx, dy = math.cos(ang), math.sin(ang)
                strength = 1.0 - idx / 8.0
                radius = 10.1 + 0.6 * strength
                spoke = AppKit.NSBezierPath.bezierPath()
                spoke.moveToPoint_(Foundation.NSMakePoint(icx + dx * 6.5, icy + dy * 6.5))
                spoke.lineToPoint_(Foundation.NSMakePoint(icx + dx * radius, icy + dy * radius))
                spoke.setLineWidth_(1.8)
                spoke.setLineCapStyle_(AppKit.NSLineCapStyleRound)
                AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, (0.33 + 0.65 * strength) * mask).setStroke()
                spoke.stroke()

            px = icx + 1.0
            py = icy - 0.7
            ptr = AppKit.NSBezierPath.bezierPath()
            ptr.moveToPoint_(Foundation.NSMakePoint(px, py))
            ptr.lineToPoint_(Foundation.NSMakePoint(px + 1.8, py - 10.1))
            ptr.lineToPoint_(Foundation.NSMakePoint(px + 4.3, py - 7.7))
            ptr.lineToPoint_(Foundation.NSMakePoint(px + 6.1, py - 10.8))
            ptr.lineToPoint_(Foundation.NSMakePoint(px + 7.6, py - 9.9))
            ptr.lineToPoint_(Foundation.NSMakePoint(px + 5.8, py - 6.9))
            ptr.lineToPoint_(Foundation.NSMakePoint(px + 9.4, py - 6.4))
            ptr.closePath()
            AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.98).setFill()
            ptr.fill()

        @objc.python_method
        def _draw_exclusive_dock_1to1(self, bounds, w: float, h: float) -> None:
            radius = h * 0.5
            phase = 0.0 if getattr(self, "reduce_motion", False) or self.paused else time.monotonic()

            ctx = AppKit.NSGraphicsContext.currentContext()
            ctx.saveGraphicsState()
            clip_pill = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(bounds, radius, radius)
            clip_pill.addClip()

            grad = AppKit.NSGradient.alloc().initWithStartingColor_endingColor_(
                AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.095, 0.103, 0.122, 1.0 if self.reduce_transparency else 0.94),
                AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.150, 0.162, 0.184, 1.0 if self.reduce_transparency else 0.90),
            )
            if grad is not None:
                grad.drawInRect_angle_(bounds, 90.0)
            else:
                AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.175, 0.184, 0.204, 0.76).setFill()
                clip_pill.fill()
            ctx.restoreGraphicsState()

            inset_rect = Foundation.NSInsetRect(bounds, 0.5, 0.5)
            rim_p = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(inset_rect, radius - 0.5, radius - 0.5)
            rim_p.setLineWidth_(0.85)
            AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.10).setStroke()
            rim_p.stroke()

            spec_inset = radius * 0.72
            if w > spec_inset * 2.0:
                top_spec = AppKit.NSBezierPath.bezierPath()
                top_spec.moveToPoint_(Foundation.NSMakePoint(spec_inset, h - 0.9))
                top_spec.lineToPoint_(Foundation.NSMakePoint(w - spec_inset, h - 0.9))
                top_spec.setLineWidth_(0.65)
                AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.14).setStroke()
                top_spec.stroke()

                span = (w - spec_inset * 2.0)
                sheen_t = (phase * 0.20) % 1.45
                if sheen_t <= 1.0 and span > 40.0:
                    sx = spec_inset + span * sheen_t
                    half_sw = min(54.0, span * 0.22)
                    s_l = max(spec_inset, sx - half_sw)
                    s_r = min(w - spec_inset, sx + half_sw)
                    if s_r > s_l + 4.0:
                        sheen_alp = 0.18 * math.sin(sheen_t * math.pi)
                        sh_grad = AppKit.NSGradient.alloc().initWithColors_([
                            AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.86, 0.94, 1.00, 0.0),
                            AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.90, 0.96, 1.00, sheen_alp),
                            AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.86, 0.94, 1.00, 0.0),
                        ])
                        if sh_grad is not None:
                            sh_grad.drawInRect_angle_(
                                Foundation.NSMakeRect(s_l, h - 1.35, s_r - s_l, 1.0), 0.0
                            )

                bot_sh = AppKit.NSBezierPath.bezierPath()
                bot_sh.moveToPoint_(Foundation.NSMakePoint(spec_inset, 0.9))
                bot_sh.lineToPoint_(Foundation.NSMakePoint(w - spec_inset, 0.9))
                bot_sh.setLineWidth_(0.6)
                AppKit.NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.24).setStroke()
                bot_sh.stroke()

            cy = h * 0.5

            if self.receipt:
                if self.receipt_alpha > 0:
                    attrs = {
                        AppKit.NSFontAttributeName: AppKit.NSFont.systemFontOfSize_weight_(14.0, AppKit.NSFontWeightMedium),
                        AppKit.NSForegroundColorAttributeName: AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, self.receipt_alpha),
                    }
                    label = Foundation.NSString.stringWithString_(self.receipt)
                    size = label.sizeWithAttributes_(attrs)
                    label.drawAtPoint_withAttributes_(Foundation.NSMakePoint((w - size.width) * 0.5, (h - size.height) * 0.5 + 0.5), attrs)
                if self.content_alpha <= 0:
                    return
            if self.content_alpha < 1:
                Quartz.CGContextSetAlpha(ctx.CGContext(), self.content_alpha)

            icx = 30.5
            icy = cy + 0.4
            self._draw_control_pointer(icx, icy, phase)

            self._primary_rect = Foundation.NSZeroRect
            self._secondary_rect = Foundation.NSZeroRect
            font_btn = AppKit.NSFont.systemFontOfSize_weight_(13.0, AppKit.NSFontWeightMedium)
            btn_h = 34.0
            btn_y = (h - btn_h) * 0.5
            btn_rad = 11.5
            right_edge = w - 12.0

            sec_label = self.actions[1] if len(self.actions) >= 2 else strings.label("终止任务", lang)
            sec_ev = self.action_events[1] if len(self.action_events) >= 2 else "cancel"
            is_s_hover = self._hover_btn == sec_ev
            is_s_press = self._pressed_btn == sec_ev
            attrs_sec = {
                AppKit.NSFontAttributeName: font_btn,
                AppKit.NSForegroundColorAttributeName: AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(
                    0.96, 0.40, 0.32, 1.0 if (is_s_hover or is_s_press) else 0.96
                ),
            }
            ns_sec = Foundation.NSString.stringWithString_(sec_label)
            ssz = ns_sec.sizeWithAttributes_(attrs_sec)
            sw = max(76.0, float(ssz.width) + (20.0 if lang == "en" else 24.0))
            srect = Foundation.NSMakeRect(right_edge - sw, btn_y, sw, btn_h)
            self._secondary_rect = srect
            draw_sr = Foundation.NSInsetRect(srect, 0.6, 0.6) if is_s_press else srect
            s_path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(draw_sr, btn_rad, btn_rad)
            if is_s_press:
                AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.96, 0.40, 0.32, 0.30).setFill()
            elif is_s_hover:
                AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.96, 0.40, 0.32, 0.21).setFill()
            else:
                AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.13).setFill()
            s_path.fill()
            s_path.setLineWidth_(0.6)
            AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.14 if is_s_hover else 0.08).setStroke()
            s_path.stroke()
            ns_sec.drawAtPoint_withAttributes_(
                Foundation.NSMakePoint(srect.origin.x + (sw - float(ssz.width)) * 0.5, btn_y + (btn_h - float(ssz.height)) * 0.5 + 0.5),
                attrs_sec,
            )

            pri_label = self.actions[0] if len(self.actions) >= 1 else strings.label("接管", lang)
            pri_ev = self.action_events[0] if len(self.action_events) >= 1 else "toggle_pause"
            is_p_hover = self._hover_btn == pri_ev
            is_p_press = self._pressed_btn == pri_ev
            attrs_pri = {
                AppKit.NSFontAttributeName: font_btn,
                AppKit.NSForegroundColorAttributeName: AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.96),
            }
            ns_pri = Foundation.NSString.stringWithString_(pri_label)
            psz = ns_pri.sizeWithAttributes_(attrs_pri)
            pw = max(56.0, float(psz.width) + (20.0 if lang == "en" else 26.0))
            prect = Foundation.NSMakeRect(srect.origin.x - 8.0 - pw, btn_y, pw, btn_h)
            self._primary_rect = prect
            draw_pr = Foundation.NSInsetRect(prect, 0.6, 0.6) if is_p_press else prect
            p_path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(draw_pr, btn_rad, btn_rad)
            AppKit.NSColor.colorWithCalibratedWhite_alpha_(
                1.0, 0.28 if is_p_press else (0.21 if is_p_hover else 0.13)
            ).setFill()
            p_path.fill()
            p_path.setLineWidth_(0.6)
            AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.16 if is_p_hover else 0.09).setStroke()
            p_path.stroke()
            ns_pri.drawAtPoint_withAttributes_(
                Foundation.NSMakePoint(prect.origin.x + (pw - float(psz.width)) * 0.5, btn_y + (btn_h - float(psz.height)) * 0.5 + 0.5),
                attrs_pri,
            )

            text_x = icx + 24.0
            max_text_w = max(1.0, prect.origin.x - text_x - 12.0)
            font_top = AppKit.NSFont.systemFontOfSize_weight_(14.6, AppKit.NSFontWeightSemibold)
            font_sub = AppKit.NSFont.systemFontOfSize_weight_(12.0, AppKit.NSFontWeightMedium)
            attrs_top = {
                AppKit.NSFontAttributeName: font_top,
                AppKit.NSForegroundColorAttributeName: AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.98),
            }
            attrs_sub = {
                AppKit.NSFontAttributeName: font_sub,
                AppKit.NSForegroundColorAttributeName: AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(
                    *((1.0, 0.81, 0.53, 1.0) if self.paused else (0.37, 0.66, 1.00, 0.98))
                ),
            }
            top_s = str(self.title_text or "MacHybridMCP")
            sub_s = str(self.subtitle_text or strings.label("Agent 正在控制", lang))
            ctx.saveGraphicsState()
            AppKit.NSBezierPath.clipRect_(Foundation.NSMakeRect(text_x, 3.0, max_text_w, h - 6.0))
            for line, attrs, y in ((top_s, attrs_top, cy + 1.6), (sub_s, attrs_sub, cy - 15.6)):
                ns = Foundation.NSString.stringWithString_(line)
                if ns.sizeWithAttributes_(attrs).width > max_text_w:
                    while line and Foundation.NSString.stringWithString_(line + "…").sizeWithAttributes_(attrs).width > max_text_w:
                        line = line[:-1]
                    ns = Foundation.NSString.stringWithString_(line + "…")
                ns.drawAtPoint_withAttributes_(Foundation.NSMakePoint(text_x, y), attrs)
            ctx.restoreGraphicsState()

        def drawRect_(self, _dirty):
            try:
                self._draw_capsule_impl(_dirty)
                self._sync_accessibility()
            except Exception as exc:
                sys.stderr.write(f"[hud_worker] CapsuleOverlayView draw error: {exc!r}\n")
                sys.stderr.flush()

        @objc.python_method
        def _siri_spectrum_rgb(self, t: float) -> tuple[float, float, float]:
            stops = (
                (0.29, 0.77, 1.00),
                (0.50, 0.42, 1.00),
                (1.00, 0.42, 0.71),
                (1.00, 0.62, 0.43),
            )
            u = (t % 1.0) * len(stops)
            i0 = int(u) % len(stops)
            i1 = (i0 + 1) % len(stops)
            f = u - math.floor(u)
            f = f * f * (3.0 - 2.0 * f)
            c0, c1 = stops[i0], stops[i1]
            return (
                c0[0] + (c1[0] - c0[0]) * f,
                c0[1] + (c1[1] - c0[1]) * f,
                c0[2] + (c1[2] - c0[2]) * f,
            )

        @objc.python_method
        def _draw_capsule_impl(self, _dirty) -> None:
            bounds = self.bounds()
            w = float(bounds.size.width)
            h = float(bounds.size.height)
            if self.state_name == "exclusive":
                AppKit.NSGraphicsContext.saveGraphicsState()
                try:
                    self._draw_exclusive_dock_1to1(bounds, w, h)
                finally:
                    AppKit.NSGraphicsContext.restoreGraphicsState()
                return
            radius = h * 0.5
            phase = 0.0 if getattr(self, "reduce_motion", False) else time.monotonic()
            pulse_v = float(getattr(self, "pulse", 0.5))

            ctx = AppKit.NSGraphicsContext.currentContext()
            if ctx is not None:
                ctx.saveGraphicsState()
            clip_p = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(bounds, radius, radius)
            clip_p.addClip()

            bg_grad = AppKit.NSGradient.alloc().initWithStartingColor_endingColor_(
                AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.075, 0.082, 0.105, 0.78),
                AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.135, 0.148, 0.188, 0.66),
            )
            if bg_grad is not None:
                bg_grad.drawInRect_angle_(bounds, 90.0)
            else:
                AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.10, 0.11, 0.14, 0.74).setFill()
                clip_p.fill()

            is_siri_flow = self.state_name in ("background", "thinking")
            if is_siri_flow:
                s_c1 = self._siri_spectrum_rgb(phase * 0.16)
                s_c2 = self._siri_spectrum_rgb(phase * 0.16 + 0.33)
                s_c3 = self._siri_spectrum_rgb(phase * 0.16 + 0.66)
                siri_grad = AppKit.NSGradient.alloc().initWithColors_([
                    AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(s_c1[0], s_c1[1], s_c1[2], 0.16 + 0.05 * pulse_v),
                    AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(s_c2[0], s_c2[1], s_c2[2], 0.14 + 0.05 * pulse_v),
                    AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(s_c3[0], s_c3[1], s_c3[2], 0.16 + 0.05 * pulse_v),
                ])
                if siri_grad is not None:
                    outer_r = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(bounds, radius, radius)
                    inner_r = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                        Foundation.NSInsetRect(bounds, 3.0, 3.0), max(2.0, radius - 3.0), max(2.0, radius - 3.0)
                    )
                    outer_r.appendBezierPath_(inner_r)
                    outer_r.setWindingRule_(AppKit.NSEvenOddWindingRule)
                    if ctx is not None:
                        ctx.saveGraphicsState()
                    outer_r.addClip()
                    siri_grad.drawInRect_angle_(bounds, (phase * 28.0) % 360.0)
                    if ctx is not None:
                        ctx.restoreGraphicsState()

            if ctx is not None:
                ctx.restoreGraphicsState()

            inset_rect = Foundation.NSInsetRect(bounds, 0.7, 0.7)
            rim_path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(inset_rect, radius - 0.7, radius - 0.7)
            if is_siri_flow:
                rc = self._siri_spectrum_rgb(phase * 0.18 + 0.12)
                rim_path.setLineWidth_(1.25)
                AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(rc[0], rc[1], rc[2], 0.62 + 0.16 * pulse_v).setStroke()
                rim_path.stroke()
            else:
                dr, dg, db = DOT_COLORS.get(self.state_name, (0.92, 0.94, 0.98))
                rim_path.setLineWidth_(1.0)
                AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(dr, dg, db, 0.36).setStroke()
                rim_path.stroke()

            spec_in = radius * 0.80
            if w > spec_in * 2.0:
                sp = AppKit.NSBezierPath.bezierPath()
                sp.moveToPoint_(Foundation.NSMakePoint(spec_in, h - 0.95))
                sp.lineToPoint_(Foundation.NSMakePoint(w - spec_in, h - 0.95))
                sp.setLineWidth_(0.65)
                AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.32).setStroke()
                sp.stroke()

            cy = h * 0.5
            self._draw_control_pointer(20.5, cy + 0.4, 0.0)
            cursor_x = 39.0

            font_main = AppKit.NSFont.systemFontOfSize_weight_(12.4, AppKit.NSFontWeightSemibold)
            font_sub = AppKit.NSFont.systemFontOfSize_weight_(11.0, AppKit.NSFontWeightMedium)
            attrs_main = {
                AppKit.NSFontAttributeName: font_main,
                AppKit.NSForegroundColorAttributeName: AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.97),
            }
            sub_col = (
                AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.60, 0.84, 1.0, 0.88)
                if self.state_name == "exclusive"
                else AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.62)
            )
            attrs_sub = {
                AppKit.NSFontAttributeName: font_sub,
                AppKit.NSForegroundColorAttributeName: sub_col,
            }
            if self.title_text:
                ns_title = Foundation.NSString.stringWithString_(self.title_text)
                sz_t = ns_title.sizeWithAttributes_(attrs_main)
                ns_title.drawAtPoint_withAttributes_(Foundation.NSMakePoint(cursor_x, (h - sz_t.height) * 0.5), attrs_main)
                cursor_x += float(sz_t.width) + 8.0
            if self.subtitle_text:
                cursor_x += 5.0
                ns_sub = Foundation.NSString.stringWithString_(self.subtitle_text)
                sz_s = ns_sub.sizeWithAttributes_(attrs_sub)
                ns_sub.drawAtPoint_withAttributes_(Foundation.NSMakePoint(cursor_x, (h - sz_s.height) * 0.5), attrs_sub)

            self._primary_rect = Foundation.NSZeroRect
            self._secondary_rect = Foundation.NSZeroRect
            if self.actions and self.action_events:
                right_x = w - 12.0
                if len(self.actions) >= 2 and len(self.action_events) >= 2:
                    sec_ev = self.action_events[1]
                    sec_lbl = Foundation.NSString.stringWithString_(self.actions[1])
                    is_c_hover = self._hover_btn == sec_ev
                    is_c_press = self._pressed_btn == sec_ev
                    c_alpha = 0.96 if is_c_press else (0.88 if is_c_hover else 0.52)
                    attrs_cancel = {
                        AppKit.NSFontAttributeName: font_sub,
                        AppKit.NSForegroundColorAttributeName: AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, c_alpha),
                    }
                    csz = sec_lbl.sizeWithAttributes_(attrs_cancel)
                    cw = float(csz.width) + 12.0
                    crect = Foundation.NSMakeRect(right_x - cw, (h - 22.0) * 0.5, cw, 22.0)
                    self._secondary_rect = crect
                    if is_c_hover or is_c_press:
                        draw_cr = Foundation.NSInsetRect(crect, 0.6, 0.6) if is_c_press else crect
                        c_bg = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(draw_cr, 11.0, 11.0)
                        AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.15 if is_c_press else 0.09).setFill()
                        c_bg.fill()
                    sec_lbl.drawAtPoint_withAttributes_(
                        Foundation.NSMakePoint(crect.origin.x + 6.0, (h - csz.height) * 0.5), attrs_cancel
                    )
                    right_x = crect.origin.x - 6.0
                pri_ev = self.action_events[0]
                res_lbl = Foundation.NSString.stringWithString_(self.actions[0])
                is_r_hover = self._hover_btn == pri_ev
                is_r_press = self._pressed_btn == pri_ev
                font_btn = AppKit.NSFont.systemFontOfSize_weight_(11.5, AppKit.NSFontWeightSemibold)
                attrs_btn = {
                    AppKit.NSFontAttributeName: font_btn,
                    AppKit.NSForegroundColorAttributeName: AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.98),
                }
                rsz = res_lbl.sizeWithAttributes_(attrs_btn)
                rw = float(rsz.width) + 20.0
                rrect = Foundation.NSMakeRect(right_x - rw, (h - 22.0) * 0.5, rw, 22.0)
                self._primary_rect = rrect
                draw_rr = Foundation.NSInsetRect(rrect, 0.8, 0.8) if is_r_press else rrect
                btn_path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(draw_rr, 11.0, 11.0)
                fill_a = 0.32 if is_r_press else (0.24 if is_r_hover else 0.16)
                AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, fill_a).setFill()
                btn_path.fill()
                btn_path.setLineWidth_(0.65)
                AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.22).setStroke()
                btn_path.stroke()
                res_lbl.drawAtPoint_withAttributes_(
                    Foundation.NSMakePoint(rrect.origin.x + 10.0, (h - rsz.height) * 0.5), attrs_btn
                )
            prog = float(getattr(self, "progress", 0.0))
            if prog > 0.01:
                track_margin = 16.0
                avail_w = max(0.0, (w - track_margin * 2.0) * min(1.0, prog))
                if avail_w > 1.0:
                    bar_rect = Foundation.NSMakeRect(track_margin, 1.5, avail_w, 1.6)
                    bar_path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(bar_rect, 0.8, 0.8)
                    AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.85).setFill()
                    bar_path.fill()

    return CapsuleOverlayView
