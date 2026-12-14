from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ..presence import PresenceCoordinator
from ..security import SecurityGateway, SecurityViolationError
from .ax_discovery import (
    APP_ALIAS_GROUPS,
    SYSTEM_OVERLAY_WINDOW_OWNERS,
    _AX_ERROR_NOISE_RE,
    _EDITABLE_TEXT_ROLES,
    _HELPER_PROCESS_TOKENS,
    _INTERNAL_EXCLUDED_PIDS,
    _MNEMONIC_SUFFIX_RE,
    _WINDOW_CHROME_SUBROLES,
    _parse_env_app_alias_groups,
    clean_ax_attribute_text,
    count_meaningful_ui_elements,
    discover_installed_app_alias_groups,
    expand_app_query_aliases,
    get_internal_excluded_pids,
    is_background_helper_process,
    is_custom_drawn_bundle_path,
    is_custom_drawn_bundle_pid,
    is_ios_on_mac_pid,
    is_custom_drawn_hid_app,
    is_stage_manager_parked_bounds,
    is_window_traffic_light_or_chrome,
    match_menu_title_index,
    normalize_menu_label,
    register_internal_excluded_pid,
    score_primary_window_candidate,
    unregister_internal_excluded_pid,
    wait_for_window_geometry_settled,
)

__all__ = [
    "MacAXInspector",
    "APP_ALIAS_GROUPS",
    "SYSTEM_OVERLAY_WINDOW_OWNERS",
    "_AX_ERROR_NOISE_RE",
    "_HELPER_PROCESS_TOKENS",
    "_INTERNAL_EXCLUDED_PIDS",
    "_MNEMONIC_SUFFIX_RE",
    "_WINDOW_CHROME_SUBROLES",
    "_parse_env_app_alias_groups",
    "clean_ax_attribute_text",
    "count_meaningful_ui_elements",
    "discover_installed_app_alias_groups",
    "expand_app_query_aliases",
    "get_internal_excluded_pids",
    "is_background_helper_process",
    "is_custom_drawn_bundle_path",
    "is_custom_drawn_bundle_pid",
    "is_custom_drawn_hid_app",
    "is_stage_manager_parked_bounds",
    "is_window_traffic_light_or_chrome",
    "match_menu_title_index",
    "normalize_menu_label",
    "register_internal_excluded_pid",
    "score_primary_window_candidate",
    "unregister_internal_excluded_pid",
    "wait_for_window_geometry_settled",
]

class MacAXInspector:
    """负责统一进程解析（防误绑 Helper）、窗口 Z-Order 枚举（过滤台前调度遮罩）、离屏窗口定位、后台静默点击/直写与顶栏菜单穿透。"""

    def __init__(self, presence: PresenceCoordinator, security: SecurityGateway):
        self.presence = presence
        self.security = security
        self._ax_cache: dict[str, tuple[float, int | None, list[dict[str, Any]]]] = {}
        self._ax_cache_ttl = 0.8
        self._app_cache: dict[str, tuple[float, Any]] = {}
        self._app_cache_ttl = 2.0

    def invalidate_cache(self, app_name: str = "") -> None:
        if not app_name:
            self._ax_cache.clear()
        else:
            for alias in expand_app_query_aliases(app_name):
                self._ax_cache.pop(alias, None)

    def invalidate_app_cache(self, app_name: str = "") -> None:
        if not app_name:
            self._app_cache.clear()
        else:
            for alias in expand_app_query_aliases(app_name):
                self._app_cache.pop(alias, None)

    @staticmethod
    def get_active_display_rects() -> list[tuple[float, float, float, float]]:
        if sys.platform != "darwin":
            return [(0.0, 0.0, 1440.0, 900.0)]
        try:
            import Quartz

            err, active_ids, count = Quartz.CGGetActiveDisplayList(16, None, None)
            if err == 0 and active_ids and count > 0:
                rects = []
                for did in list(active_ids)[: int(count)]:
                    b = Quartz.CGDisplayBounds(did)
                    rects.append((float(b.origin.x), float(b.origin.y), float(b.size.width), float(b.size.height)))
                if rects:
                    return rects
            mb = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
            return [(float(mb.origin.x), float(mb.origin.y), float(mb.size.width), float(mb.size.height))]
        except Exception:
            return [(0.0, 0.0, 1440.0, 900.0)]

    @classmethod
    def list_visible_windows(
        cls,
        preserve_z_order: bool = True,
        include_system_overlays: bool = False,
        include_offscreen_stage_manager: bool = False,
    ) -> list[dict[str, Any]]:
        """返回业务可见窗口列表（默认自动过滤台前调度 WindowManager 图标遮罩与系统顶栏层，标注 stage_manager_parked）。"""
        if sys.platform != "darwin":
            return []
        import Quartz

        excluded_pids = get_internal_excluded_pids()
        opts = (
            Quartz.kCGWindowListOptionAll
            if include_offscreen_stage_manager
            else (Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements)
        )
        wins = Quartz.CGWindowListCopyWindowInfo(opts, Quartz.kCGNullWindowID)
        disp_rects = cls.get_active_display_rects()
        out: list[dict[str, Any]] = []
        z_idx = 0
        for w in wins or []:
            if int(w.get(Quartz.kCGWindowLayer, 1)) != 0:
                continue
            pid = int(w.get(Quartz.kCGWindowOwnerPID, -1))
            if pid in excluded_pids:
                continue
            owner = str(w.get(Quartz.kCGWindowOwnerName, "") or "")
            owner_low = owner.strip().lower()
            if not include_system_overlays:
                if owner_low in SYSTEM_OVERLAY_WINDOW_OWNERS:
                    continue
                if any(tok in owner_low for tok in _HELPER_PROCESS_TOKENS):
                    continue
            b = w.get(Quartz.kCGWindowBounds, {}) or {}
            alpha = float(w.get(Quartz.kCGWindowAlpha, 1.0))
            ww = int(b.get("Width", 0))
            wh = int(b.get("Height", 0))
            if alpha <= 0.01 or ww < 48 or wh < 36:
                continue
            wx = int(b.get("X", 0))
            wy = int(b.get("Y", 0))
            w_title = str(w.get(Quartz.kCGWindowName, "") or "")
            onscreen = bool(w.get(Quartz.kCGWindowIsOnscreen, not include_offscreen_stage_manager))
            parked = (not onscreen) or is_stage_manager_parked_bounds((wx, wy, ww, wh), disp_rects)
            if include_offscreen_stage_manager and (not onscreen):
                if not w_title.strip() and (ww < 180 or wh < 120):
                    continue
                if ww < 72 or wh < 60:
                    continue
            entry: dict[str, Any] = {
                "z_index": z_idx,
                "app": owner,
                "title": str(w.get(Quartz.kCGWindowName, "") or ""),
                "window_id": int(w.get(Quartz.kCGWindowNumber, 0)),
                "pid": pid,
                "x": wx,
                "y": wy,
                "width": ww,
                "height": wh,
                "alpha": round(alpha, 2),
                "onscreen": onscreen,
            }
            if parked:
                entry["stage_manager_parked"] = True
            out.append(entry)
            z_idx += 1
        if not preserve_z_order:
            out.sort(key=lambda d: (d["app"], d["title"]))
        return out

    def get_focused_element_summary(self, pid: int, app_name: str) -> dict[str, Any] | None:
        if sys.platform != "darwin" or not pid or pid <= 0 or self.presence.is_privacy_shield_active():
            return None
        if is_ios_on_mac_pid(pid):
            return None
        try:
            self.security.check_app_inspection_allowed(app_name)
        except SecurityViolationError:
            return None
        try:
            import ApplicationServices as AX

            axapp = AX.AXUIElementCreateApplication(int(pid))
            if hasattr(AX, "AXUIElementSetMessagingTimeout"):
                AX.AXUIElementSetMessagingTimeout(axapp, 0.08)
            focused = self._ax_copy_attr(axapp, AX.kAXFocusedUIElementAttribute)
            if focused is None:
                return None
            role = clean_ax_attribute_text(self._ax_copy_attr(focused, AX.kAXRoleAttribute), max_len=48)
            subrole = clean_ax_attribute_text(self._ax_copy_attr(focused, "AXSubrole"), max_len=48)
            if "Secure" in role or "Secure" in subrole:
                return {"role": "AXSecureTextField", "secure": True}
            title = (
                clean_ax_attribute_text(self._ax_copy_attr(focused, AX.kAXTitleAttribute), 80)
                or clean_ax_attribute_text(self._ax_copy_attr(focused, AX.kAXDescriptionAttribute), 80)
                or clean_ax_attribute_text(self._ax_copy_attr(focused, "AXPlaceholderValue"), 80)
            )
            return {"role": role, "title": title}
        except Exception:
            return None

    def try_set_focused_text_value(self, pid: int | None, app_name: str, text: str) -> bool:
        if sys.platform != "darwin" or not pid or pid <= 0 or len(text) > 800 or self.presence.is_privacy_shield_active():
            return False
        if app_name:
            try:
                self.security.check_app_inspection_allowed(app_name)
            except SecurityViolationError:
                return False
        try:
            import ApplicationServices as AX

            axapp = AX.AXUIElementCreateApplication(int(pid))
            if hasattr(AX, "AXUIElementSetMessagingTimeout"):
                AX.AXUIElementSetMessagingTimeout(axapp, 0.06)
            focused = self._ax_copy_attr(axapp, AX.kAXFocusedUIElementAttribute)
            if focused is None:
                return False
            role = clean_ax_attribute_text(self._ax_copy_attr(focused, AX.kAXRoleAttribute), 48)
            subrole = clean_ax_attribute_text(self._ax_copy_attr(focused, "AXSubrole"), 48)
            if "Secure" in role or "Secure" in subrole:
                return False
            if role not in _EDITABLE_TEXT_ROLES:
                return False
            if hasattr(AX, "AXUIElementIsAttributeSettable"):
                err_s, settable = AX.AXUIElementIsAttributeSettable(focused, AX.kAXValueAttribute, None)
                if err_s != 0 or not settable:
                    return False
            return AX.AXUIElementSetAttributeValue(focused, AX.kAXValueAttribute, str(text)) == 0
        except Exception:
            return False

    @staticmethod
    def get_window_owner_info(window_id: int) -> tuple[int | None, str]:
        import Quartz

        wid = int(window_id)
        wins = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionIncludingWindow, wid)
        for w in wins or []:
            if int(w.get(Quartz.kCGWindowNumber, -1)) == wid:
                pid = int(w.get(Quartz.kCGWindowOwnerPID, -1))
                app = str(w.get(Quartz.kCGWindowOwnerName, "") or "")
                return (pid if pid > 0 else None), app
        return None, ""

    @classmethod
    def is_window_point_unoccluded(cls, window_id: int | None, x: float, y: float) -> bool:
        """检查屏幕逻辑点 (x, y) 是否直接落在目标窗口上且未被任何前置业务窗口遮挡。"""
        if sys.platform != "darwin" or not window_id or int(window_id) <= 0:
            return False
        import Quartz

        excluded_pids = get_internal_excluded_pids()
        px, py = float(x), float(y)
        wins = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID,
        )
        for w in wins or []:
            if int(w.get(Quartz.kCGWindowLayer, 1)) != 0:
                continue
            wpid = int(w.get(Quartz.kCGWindowOwnerPID, -1))
            if wpid in excluded_pids:
                continue
            owner_low = str(w.get(Quartz.kCGWindowOwnerName, "") or "").strip().lower()
            if owner_low in SYSTEM_OVERLAY_WINDOW_OWNERS:
                continue
            if float(w.get(Quartz.kCGWindowAlpha, 1.0)) <= 0.02:
                continue
            b = w.get(Quartz.kCGWindowBounds, {}) or {}
            bx, by = float(b.get("X", 0)), float(b.get("Y", 0))
            bw, bh = float(b.get("Width", 0)), float(b.get("Height", 0))
            if bx <= px <= (bx + bw) and by <= py <= (by + bh):
                return int(w.get(Quartz.kCGWindowNumber, -1)) == int(window_id)
        return False

    @staticmethod
    def _scan_running_app_uncached(app_name: str):
        """统一常规应用解析器：
        - 同时匹配 localizedName（如「微信」「WPS Office」）、executableURL 文件名（如「WeChat」「wpsoffice」）、bundleIdentifier 与窗口所有者名；
        - 内置中英文常见别名组双向映射；
        - 严格优先匹配 NSApplicationActivationPolicyRegular (0) 常规前台主进程，物理屏蔽 WeChatAppEx Helper (Renderer) 等后台子进程！
        """
        import AppKit
        import CoreFoundation

        query = (app_name or "").strip()
        if not query:
            return None
        aliases = expand_app_query_aliases(query)
        try:
            CoreFoundation.CFRunLoopRunInMode(CoreFoundation.kCFRunLoopDefaultMode, 0.002, False)
        except Exception:
            pass

        best_score = -1
        best_app = None

        for app in AppKit.NSWorkspace.sharedWorkspace().runningApplications() or []:
            try:
                if app is None or app.isTerminated():
                    continue
                loc = str(app.localizedName() or "").strip()
                bid = str(app.bundleIdentifier() or "").strip()
                exe_url = app.executableURL()
                exe = str(exe_url.lastPathComponent() or "").strip() if exe_url is not None else ""
                pol = int(app.activationPolicy())
            except Exception:
                continue

            is_helper = is_background_helper_process(loc, bid, exe, pol)
            if is_helper:
                continue

            fields_low = {s.lower() for s in (loc, bid, exe) if s}
            if not fields_low:
                continue

            score = -1
            if aliases & fields_low:
                # 精确命中本地化名、可执行文件名、Bundle ID 或内置中英文别名
                score = 100
            else:
                for al in aliases:
                    if len(al) >= 2 and any(al in f for f in fields_low):
                        score = max(score, 60)

            if score > 0:
                if pol == int(AppKit.NSApplicationActivationPolicyRegular):
                    score += 20
                if not app.isHidden():
                    score += 3
                if score > best_score:
                    best_score = score
                    best_app = app

        if best_app is not None:
            return best_app

        # 兜底：后台守护进程无主线程 RunLoop 时 NSWorkspace.runningApplications() 可能漏掉新启动的 WPS Office 等多进程应用；
        # 直接通过实时连接 WindowServer 的 CGWindowListCopyWindowInfo 反查真实窗口 PID 并构造 NSRunningApplication！
        try:
            import Quartz
            excluded_pids = get_internal_excluded_pids()
            cg_wins = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionAll, Quartz.kCGNullWindowID)
            cand_pids: list[tuple[int, int]] = []
            seen_p: set[int] = set()
            for w in cg_wins or []:
                wpid = int(w.get(Quartz.kCGWindowOwnerPID, -1))
                if wpid <= 0 or wpid in excluded_pids or wpid in seen_p:
                    continue
                ow = str(w.get(Quartz.kCGWindowOwnerName, "") or "").strip()
                ow_low = ow.lower()
                if not ow_low or ow_low in SYSTEM_OVERLAY_WINDOW_OWNERS:
                    continue
                if any(tok in ow_low for tok in _HELPER_PROCESS_TOKENS) or ow_low.endswith(" service"):
                    continue
                matched_sc = 0
                if ow_low in aliases:
                    matched_sc = 100
                elif any(len(al) >= 2 and (al in ow_low or ow_low in al) for al in aliases):
                    matched_sc = 70
                if matched_sc > 0:
                    b = w.get(Quartz.kCGWindowBounds, {}) or {}
                    if int(b.get("Width", 0)) >= 160 and int(b.get("Height", 0)) >= 100:
                        matched_sc += 25
                    seen_p.add(wpid)
                    cand_pids.append((matched_sc, wpid))
            cand_pids.sort(reverse=True)
            for _sc, wpid in cand_pids:
                rapp = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(int(wpid))
                if rapp is not None and not rapp.isTerminated():
                    loc = str(rapp.localizedName() or "")
                    bid = str(rapp.bundleIdentifier() or "")
                    exe_u = rapp.executableURL()
                    exe = str(exe_u.lastPathComponent() or "") if exe_u is not None else ""
                    pol = int(rapp.activationPolicy())
                    if not is_background_helper_process(loc, bid, exe, pol):
                        return rapp
            # 若连 policy 都较为特殊的独立自绘主窗进程，取最高分有标准大窗口的 rapp
            for sc, wpid in cand_pids:
                if sc >= 95:
                    rapp = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(int(wpid))
                    if rapp is not None and not rapp.isTerminated():
                        return rapp
        except Exception:
            pass

        return None

    def find_running_app(self, app_name: str):
        query = (app_name or "").strip()
        if not query:
            return None
        key = query.lower()
        now = time.monotonic()
        cached = self._app_cache.get(key)
        if cached is not None:
            ts, app_obj = cached
            if (now - ts <= self._app_cache_ttl) and app_obj is not None:
                try:
                    if not app_obj.isTerminated():
                        return app_obj
                except Exception:
                    pass
            self._app_cache.pop(key, None)

        found = self._scan_running_app_uncached(query)
        if found is not None:
            self._app_cache[key] = (now, found)
        return found

    def resolve_installed_app_display_name(self, app_name: str) -> str:
        """将传入的别名（如 'wps' / 'WeChat'）解析为本机运行中或已安装的真实应用名称（供 open -g -a 静默唤起使用）。"""
        running = self.find_running_app(app_name)
        if running is not None:
            try:
                loc = str(running.localizedName() or "").strip()
                if loc:
                    return loc
            except Exception:
                pass
        aliases = expand_app_query_aliases(app_name)
        app_dirs = [Path("/Applications"), Path.home() / "Applications", Path("/System/Applications")]
        for d in app_dirs:
            if not d.is_dir():
                continue
            try:
                for entry in d.iterdir():
                    if entry.suffix.lower() == ".app":
                        stem = entry.stem
                        if stem.lower() in aliases:
                            return stem
            except OSError:
                continue
        return (app_name or "").strip()

    def get_app_window_candidates(self, pid: int, include_offscreen: bool = True, app_hint: str = "") -> list[dict[str, Any]]:
        """返回按业务主窗口置信度从高到低排序的候选窗口列表（带标题标准主窗优先，自动过滤无标题空白辅助层）。"""
        aliases = expand_app_query_aliases(app_hint) if app_hint else set()
        seen_wids: set[int] = set()
        pool: list[dict[str, Any]] = []
        for w in self.list_visible_windows(preserve_z_order=True, include_offscreen_stage_manager=False):
            if w["pid"] == pid and w["window_id"] not in seen_wids:
                seen_wids.add(w["window_id"])
                pool.append(w)
        if include_offscreen:
            for w in self.list_visible_windows(preserve_z_order=True, include_offscreen_stage_manager=True):
                if w["pid"] == pid and w["window_id"] not in seen_wids:
                    seen_wids.add(w["window_id"])
                    pool.append(w)
        if not aliases and pool:
            aliases = expand_app_query_aliases(str(pool[0].get("app") or ""))
        pool.sort(key=lambda item: score_primary_window_candidate(item, aliases), reverse=True)
        return pool

    def get_app_primary_window(self, pid: int, include_offscreen: bool = True, app_hint: str = "") -> dict[str, Any] | None:
        """获取指定进程的主业务窗口（优先命中带主标题的标准窗口，彻底规避微信 700x640 无标题空白层抢占）。"""
        cands = self.get_app_window_candidates(pid, include_offscreen=include_offscreen, app_hint=app_hint)
        return cands[0] if cands else None

    def locate_app_window_detail(self, app_name: str, force_foreground: bool = False) -> dict[str, Any]:
        """定位应用 PID 与真实带标题主窗口；当 force_foreground=True 或窗口处于台前调度折叠/过渡态时等待动画稳定展开。"""
        import AppKit

        self.security.check_app_allowed(app_name)
        target = self.find_running_app(app_name)
        if target is None:
            return {"ok": False, "mode": "not_running", "pid": None, "window_id": None, "bounds": None, "app": app_name}

        pid = int(target.processIdentifier())
        resolved_name = str(target.localizedName() or app_name)

        if force_foreground:
            front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
            already_front = front is not None and int(front.processIdentifier()) == pid
            win = None
            if already_front:
                win0 = self.get_app_primary_window(pid, include_offscreen=True, app_hint=resolved_name)
                if win0 and win0.get("onscreen") and not win0.get("stage_manager_parked") and win0["width"] >= 240 and win0["height"] >= 240:
                    win = win0
            else:
                target.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
            if win is None:
                # 等待 Stage Manager 滑入动画彻底停稳（连续两帧坐标不再变化）
                win = wait_for_window_geometry_settled(
                    lambda: self.get_app_primary_window(pid, include_offscreen=True, app_hint=resolved_name),
                    max_polls=12,
                    poll_sec=0.035,
                )
            if win and win.get("stage_manager_parked"):
                res_m = self.inspect_or_trigger_menu(resolved_name, ["窗口", "居中"])
                if not res_m.get("ok"):
                    self.inspect_or_trigger_menu(resolved_name, ["Window", "Center"])
                win = wait_for_window_geometry_settled(
                    lambda: self.get_app_primary_window(pid, include_offscreen=True, app_hint=resolved_name),
                    max_polls=8,
                    poll_sec=0.040,
                ) or win
            bounds = (win["x"], win["y"], win["width"], win["height"]) if win else None
            return {
                "ok": win is not None,
                "mode": "activated_foreground",
                "pid": pid,
                "app": resolved_name,
                "window_id": int(win["window_id"]) if (win and win.get("window_id")) else None,
                "title": str(win.get("title") or "") if win else "",
                "bounds": bounds,
                "onscreen": bool(win.get("onscreen", True)) if win else False,
                "stage_manager_parked": bool(win.get("stage_manager_parked", False)) if win else False,
            }

        win = self.get_app_primary_window(pid, include_offscreen=True, app_hint=resolved_name)
        # 仅当窗口未被标记为台前调度侧栏停靠、却罕见出现 <320 过渡帧时稍候 60ms；已停靠侧栏窗口直接 0ms 返回！
        if win and win.get("onscreen") and (not win.get("stage_manager_parked")) and (win["width"] < 240 or win["height"] < 240):
            time.sleep(0.06)
            win = self.get_app_primary_window(pid, include_offscreen=True, app_hint=resolved_name) or win
        bounds = (win["x"], win["y"], win["width"], win["height"]) if win else None
        return {
            "ok": win is not None,
            "mode": "located_background_silent",
            "pid": pid,
            "app": resolved_name,
            "window_id": int(win["window_id"]) if (win and win.get("window_id")) else None,
            "title": str(win.get("title") or "") if win else "",
            "bounds": bounds,
            "onscreen": bool(win.get("onscreen", True)) if win else False,
            "stage_manager_parked": bool(win.get("stage_manager_parked", False)) if win else False,
        }

    def activate_or_locate_app(self, app_name: str, force_foreground: bool = False) -> tuple[tuple[int, int, int, int] | None, str]:
        detail = self.locate_app_window_detail(app_name, force_foreground=force_foreground)
        if detail["mode"] == "not_running":
            return None, "not_running"
        return detail["bounds"], str(detail["mode"])

    def get_single_window_bounds(self, window_id: int) -> dict[str, Any] | None:
        if sys.platform != "darwin" or not window_id or int(window_id) <= 0:
            return None
        try:
            import Quartz
            wid = int(window_id)
            disp_rects = self.get_active_display_rects()
            wins = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionIncludingWindow, wid)
            for w in wins or []:
                if int(w.get(Quartz.kCGWindowNumber, -1)) == wid:
                    b = w.get(Quartz.kCGWindowBounds, {}) or {}
                    wx, wy = int(b.get("X", 0)), int(b.get("Y", 0))
                    ww, wh = int(b.get("Width", 0)), int(b.get("Height", 0))
                    onscreen = bool(w.get(Quartz.kCGWindowIsOnscreen, False))
                    parked = (not onscreen) or is_stage_manager_parked_bounds((wx, wy, ww, wh), disp_rects)
                    return {
                        "window_id": wid,
                        "pid": int(w.get(Quartz.kCGWindowOwnerPID, 0)),
                        "app": str(w.get(Quartz.kCGWindowOwnerName, "") or ""),
                        "title": str(w.get(Quartz.kCGWindowName, "") or ""),
                        "x": wx,
                        "y": wy,
                        "width": ww,
                        "height": wh,
                        "onscreen": onscreen,
                        "stage_manager_parked": parked,
                    }
        except Exception:
            pass
        return None

    def ensure_window_ready_for_physical_click(self, pid: int | None, window_id: int | None = None, app_name: str = "") -> dict[str, Any] | None:
        """唤出被遮挡或被台前调度收起的窗口并等待展开动画稳定，返回唤出后的最新窗口几何尺寸（绝不对已在屏幕内的正常窗口乱调『居中』以免改变窗口坐标）。"""
        if sys.platform != "darwin" or not pid or pid <= 0:
            return None
        import AppKit
        import ApplicationServices as AX

        try:
            axapp = AX.AXUIElementCreateApplication(int(pid))
            err, wins = AX.AXUIElementCopyAttributeValue(axapp, AX.kAXWindowsAttribute, None)
            if err == 0 and wins:
                w0 = list(wins)[0]
                AX.AXUIElementSetAttributeValue(w0, "AXMinimized", False)
                AX.AXUIElementPerformAction(w0, "AXRaise")
        except Exception:
            pass

        t_app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(int(pid))
        if t_app is not None and not t_app.isTerminated():
            t_app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)

        def _probe_target_win():
            return (self.get_single_window_bounds(int(window_id)) if window_id else None) or self.get_app_primary_window(int(pid), include_offscreen=True, app_hint=app_name)

        win = wait_for_window_geometry_settled(_probe_target_win, max_polls=12, poll_sec=0.042)

        if win and win.get("stage_manager_parked") and app_name:
            res = self.inspect_or_trigger_menu(app_name, ["窗口", "居中"])
            if not res.get("ok"):
                self.inspect_or_trigger_menu(app_name, ["Window", "Center"])
            win = wait_for_window_geometry_settled(_probe_target_win, max_polls=8, poll_sec=0.042) or win
        return win

    @staticmethod
    def get_frontmost_app_pid() -> int | None:
        if sys.platform != "darwin":
            return None
        try:
            import AppKit

            front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
            if front is not None and not front.isTerminated():
                fpid = int(front.processIdentifier())
                if fpid > 0 and fpid not in get_internal_excluded_pids():
                    return fpid
        except Exception:
            pass
        return None

    @staticmethod
    def restore_frontmost_app_pid(pid: int | None) -> bool:
        if sys.platform != "darwin" or not pid or int(pid) <= 0:
            return False
        try:
            import AppKit

            cur = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
            if cur is not None and int(cur.processIdentifier()) == int(pid):
                return True
            rapp = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(int(pid))
            if rapp is not None and not rapp.isTerminated():
                return bool(rapp.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps))
        except Exception:
            pass
        return False

    def try_action_at_position_background(self, pid: int | None, x: float, y: float) -> str | None:
        """通过 AXUIElementCopyElementAtPosition 在后台直接命中 (x, y) 处的无障碍控件并静默执行 AXPress 或聚焦，零移动鼠标、零跳窗口！"""
        if sys.platform != "darwin" or not pid or pid <= 0 or self.presence.is_privacy_shield_active():
            return None
        try:
            import ApplicationServices as AX

            if not hasattr(AX, "AXUIElementCopyElementAtPosition"):
                return None
            axapp = AX.AXUIElementCreateApplication(int(pid))
            if hasattr(AX, "AXUIElementSetMessagingTimeout"):
                AX.AXUIElementSetMessagingTimeout(axapp, 0.08)
            err, hit = AX.AXUIElementCopyElementAtPosition(axapp, float(x), float(y), None)
            if err != 0 or hit is None:
                return None

            cur = hit
            pressable_roles = {
                "AXButton", "AXLink", "AXMenuItem", "AXCheckBox", "AXRadioButton",
                "AXPopUpButton", "AXMenuButton", "AXTab", "AXDisclosureTriangle",
            }
            for _ in range(4):
                if cur is None:
                    break
                role = clean_ax_attribute_text(self._ax_copy_attr(cur, AX.kAXRoleAttribute), 48)
                subrole = clean_ax_attribute_text(self._ax_copy_attr(cur, "AXSubrole"), 48)
                if subrole in _WINDOW_CHROME_SUBROLES:
                    return None
                if role in _EDITABLE_TEXT_ROLES:
                    if AX.AXUIElementSetAttributeValue(cur, AX.kAXFocusedAttribute, True) == 0:
                        return "ax_focus_at_position_background_silent"
                if role in pressable_roles:
                    if AX.AXUIElementPerformAction(cur, AX.kAXPressAction) == 0:
                        return "ax_press_at_position_background_silent"
                cur = self._ax_copy_attr(cur, AX.kAXParentAttribute)
        except Exception:
            return None
        return None

    def launch_app(
        self,
        app_name: str,
        force_foreground: bool = True,
        wait_window_ms: int = 10000,
    ) -> dict[str, Any]:
        """受安全网关门控的原生应用冷启动器：当 activate 发现目标软件未运行时自动通过 LaunchServices 拉起并等待主窗口就绪。"""
        clean_q = (app_name or "").strip()
        if not clean_q:
            return {"ok": False, "mode": "not_running", "error": "app_name 不能为空"}
        self.security.check_app_allowed(clean_q)
        if sys.platform != "darwin":
            return {"ok": False, "mode": "not_running", "error": "仅支持 macOS"}

        resolved_target = self.resolve_installed_app_display_name(clean_q)
        self.security.check_app_allowed(resolved_target)

        bundle_match: Path | None = None
        aliases = expand_app_query_aliases(clean_q)
        ql = clean_q.removesuffix(".app").lower()
        for d in (Path("/Applications"), Path.home() / "Applications", Path("/System/Applications"), Path("/System/Applications/Utilities")):
            if not d.is_dir():
                continue
            try:
                for entry in sorted(d.iterdir()):
                    if entry.suffix.lower() == ".app":
                        st = entry.stem.lower()
                        if st in aliases or ql == st:
                            bundle_match = entry
                            break
                if bundle_match is None:
                    for entry in sorted(d.iterdir()):
                        if entry.suffix.lower() == ".app" and (ql in entry.stem.lower() or any(a in entry.stem.lower() for a in aliases if len(a) >= 2)):
                            bundle_match = entry
                            break
            except OSError:
                continue
            if bundle_match is not None:
                break

        cmd = ["/usr/bin/open"]
        if not force_foreground:
            cmd.append("-g")
        cmd.extend(["-a", str(bundle_match) if bundle_match is not None else resolved_target])
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
        if r.returncode != 0:
            err_msg = (r.stderr or "").strip() or f"open 退出码 {r.returncode}"
            return {
                "ok": False,
                "mode": "not_running",
                "launched": False,
                "app": resolved_target,
                "error": f"冷启动应用 {clean_q!r} 失败：{err_msg}",
            }

        self.invalidate_app_cache(clean_q)
        timeout_s = max(0.3, min(25.0, float(wait_window_ms) / 1000.0))
        deadline = time.monotonic() + timeout_s
        last_det: dict[str, Any] = {"ok": False, "mode": "not_running", "app": resolved_target}
        while time.monotonic() < deadline:
            self.invalidate_app_cache(clean_q)
            det = self.locate_app_window_detail(clean_q, force_foreground=force_foreground)
            last_det = dict(det)
            if det.get("window_id") and det.get("bounds"):
                last_det["ok"] = True
                last_det["launched"] = True
                last_det["mode"] = "cold_launched_foreground" if force_foreground else "cold_launched_background"
                return last_det
            time.sleep(0.12)

        running = self.find_running_app(clean_q)
        if running is not None:
            pid = int(running.processIdentifier())
            loc_name = str(running.localizedName() or resolved_target)
            last_det.update({
                "ok": last_det.get("bounds") is not None or True,
                "pid": pid,
                "app": loc_name,
                "launched": True,
                "mode": "cold_launched_process_ready",
            })
        return last_det

    def open_path_with_app_silent(
        self,
        file_path: Path,
        app_name: str = "",
        background: bool = True,
    ) -> dict[str, Any]:
        """通过 macOS LaunchServices (`open -g`) 在后台静默打开文稿（如唤起 WPS Office 打开排版好的报告而不抢夺用户前台焦点）。"""
        if sys.platform != "darwin":
            return {"ok": False, "error": "仅支持 macOS"}
        cmd = ["/usr/bin/open"]
        if background:
            cmd.append("-g")
        resolved_app = ""
        if app_name and app_name.strip():
            resolved_app = self.resolve_installed_app_display_name(app_name)
            self.security.check_app_allowed(resolved_app)
            cmd.extend(["-a", resolved_app])
        cmd.append(str(file_path))
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
        if r.returncode != 0:
            return {"ok": False, "app": resolved_app or app_name, "error": (r.stderr or "").strip() or f"open 退出码 {r.returncode}"}
        self.invalidate_app_cache(app_name)
        return {
            "ok": True,
            "app": resolved_app or "default",
            "path": str(file_path),
            "background": bool(background),
            "mode": "launchservices_background_silent" if background else "launchservices_foreground",
        }

    @staticmethod
    def _ax_copy_attr(el, attr):
        import ApplicationServices as AX

        err, val = AX.AXUIElementCopyAttributeValue(el, attr, None)
        return val if err == 0 else None

    def inspect_or_trigger_menu(self, app_name: str, menu_path: list[str] | None = None) -> dict[str, Any]:
        if self.presence.is_privacy_shield_active():
            raise SecurityViolationError("人机接力隐私护盾生效中：等待用户输入期间已暂停应用菜单读取")
        self.security.check_app_inspection_allowed(app_name)
        if menu_path:
            self.security.check_app_allowed(app_name)
        import ApplicationServices as AX

        target = self.find_running_app(app_name)
        if target is None:
            return {"ok": False, "error": f"应用 {app_name!r} 当前未运行"}

        pid = int(target.processIdentifier())
        axapp = AX.AXUIElementCreateApplication(pid)
        if hasattr(AX, "AXUIElementSetMessagingTimeout"):
            AX.AXUIElementSetMessagingTimeout(axapp, 0.35)

        menubar = self._ax_copy_attr(axapp, AX.kAXMenuBarAttribute)
        if menubar is None:
            return {"ok": False, "error": f"无法读取 {app_name!r} 菜单栏（请确认已授予「辅助功能」权限）"}

        top_bar_items = list(self._ax_copy_attr(menubar, AX.kAXChildrenAttribute) or [])
        if not menu_path:
            tree = []
            for top_el in top_bar_items[1:]:
                top_title = clean_ax_attribute_text(self._ax_copy_attr(top_el, AX.kAXTitleAttribute), 64)
                if not top_title:
                    continue
                sub_menus = list(self._ax_copy_attr(top_el, AX.kAXChildrenAttribute) or [])
                children_out = []
                if sub_menus:
                    items = list(self._ax_copy_attr(sub_menus[0], AX.kAXChildrenAttribute) or [])
                    for it in items[:45]:
                        it_title = clean_ax_attribute_text(self._ax_copy_attr(it, AX.kAXTitleAttribute), 80)
                        if not it_title:
                            continue
                        enabled = self._ax_copy_attr(it, AX.kAXEnabledAttribute)
                        cmd_char = clean_ax_attribute_text(self._ax_copy_attr(it, "AXMenuItemCmdChar"), 8)
                        sub_c = list(self._ax_copy_attr(it, AX.kAXChildrenAttribute) or [])
                        entry: dict[str, Any] = {"title": it_title, "enabled": bool(enabled) if enabled is not None else True}
                        if cmd_char:
                            entry["shortcut_key"] = cmd_char
                        if sub_c:
                            entry["has_submenu"] = True
                        children_out.append(entry)
                tree.append({"menu": top_title, "items": children_out})
            return {"ok": True, "app": str(target.localizedName() or app_name), "pid": pid, "menus": tree}

        current_candidates = top_bar_items
        matched_trail: list[str] = []
        leaf_el = None

        for depth, seg in enumerate(menu_path):
            titles = [clean_ax_attribute_text(self._ax_copy_attr(c, AX.kAXTitleAttribute), 80) for c in current_candidates]
            hit_idx = match_menu_title_index(titles, seg)
            if hit_idx is None:
                return {
                    "ok": False,
                    "error": f"在第 {depth + 1} 级菜单未找到 {seg!r}",
                    "matched_so_far": matched_trail,
                    "available_at_level": [t for t in titles if t.strip()][:35],
                }
            chosen = current_candidates[hit_idx]
            matched_trail.append(titles[hit_idx])
            if depth == len(menu_path) - 1:
                leaf_el = chosen
                break
            sub_menus = list(self._ax_copy_attr(chosen, AX.kAXChildrenAttribute) or [])
            if not sub_menus:
                return {"ok": False, "error": f"菜单项 {titles[hit_idx]!r} 无子菜单", "matched_so_far": matched_trail}
            current_candidates = list(self._ax_copy_attr(sub_menus[0], AX.kAXChildrenAttribute) or [])

        assert leaf_el is not None
        if self._ax_copy_attr(leaf_el, AX.kAXEnabledAttribute) is False:
            return {
                "ok": False,
                "disabled": True,
                "matched_path": matched_trail,
                "error": f"菜单项 {' -> '.join(matched_trail)} 当前处于置灰状态（应用可能尚未打开文档窗口）",
            }
        err = AX.AXUIElementPerformAction(leaf_el, AX.kAXPressAction)
        if err != 0:
            return {"ok": False, "matched_path": matched_trail, "error": f"AXPress 触发菜单失败（错误码 {err}）"}

        self.invalidate_cache(app_name)
        return {
            "ok": True,
            "app": str(target.localizedName() or app_name),
            "pid": pid,
            "triggered_path": matched_trail,
            "mode": "ax_menubar_background_silent",
        }

    @staticmethod
    def _unpack_pt(axval) -> tuple[float, float] | None:
        if axval is None:
            return None
        try:
            import ApplicationServices as AX

            r = AX.AXValueGetValue(axval, AX.kAXValueCGPointType, None)
            if isinstance(r, (tuple, list)) and len(r) == 2:
                if isinstance(r[0], bool):
                    return float(r[1].x), float(r[1].y)
                return float(r[0]), float(r[1])
            return float(r.x), float(r.y)
        except Exception:
            return None

    @staticmethod
    def _unpack_sz(axval) -> tuple[float, float] | None:
        if axval is None:
            return None
        try:
            import ApplicationServices as AX

            r = AX.AXValueGetValue(axval, AX.kAXValueCGSizeType, None)
            if isinstance(r, (tuple, list)) and len(r) == 2:
                if isinstance(r[0], bool):
                    sz = r[1]
                    return float(getattr(sz, "width", getattr(sz, "w", 0))), float(getattr(sz, "height", getattr(sz, "h", 0)))
                return float(r[0]), float(r[1])
            return float(getattr(r, "width", getattr(r, "w", 0))), float(getattr(r, "height", getattr(r, "h", 0)))
        except Exception:
            return None

    def collect_ui_elements(self, app_name: str, include_ref: bool = False, use_cache: bool = True) -> tuple[int | None, list[dict[str, Any]]]:
        if self.presence.is_privacy_shield_active():
            raise SecurityViolationError("人机接力隐私护盾生效中：等待用户输入期间已暂停读取界面无障碍树")
        self.security.check_app_inspection_allowed(app_name)
        import ApplicationServices as AX

        cache_key = (app_name or "").strip().lower()
        now = time.monotonic()
        if use_cache and cache_key in self._ax_cache:
            ts, cached_pid, cached_items = self._ax_cache[cache_key]
            if now - ts <= self._ax_cache_ttl:
                if include_ref:
                    return cached_pid, cached_items
                return cached_pid, [{k: v for k, v in it.items() if k != "_ax_ref"} for it in cached_items]

        target = self.find_running_app(app_name)
        if target is None:
            return None, []
        pid = int(target.processIdentifier())
        try:
            axapp = AX.AXUIElementCreateApplication(pid)
            if hasattr(AX, "AXUIElementSetMessagingTimeout"):
                AX.AXUIElementSetMessagingTimeout(axapp, 0.25)
            err, wins = AX.AXUIElementCopyAttributeValue(axapp, AX.kAXWindowsAttribute, None)
        except Exception:
            return pid, []
        if err or not wins:
            return pid, []

        attrs_query = [
            AX.kAXRoleAttribute,
            "AXSubrole",
            AX.kAXTitleAttribute,
            AX.kAXDescriptionAttribute,
            AX.kAXPositionAttribute,
            AX.kAXSizeAttribute,
            AX.kAXChildrenAttribute,
        ]
        target_roles = {
            "AXButton", "AXTextField", "AXTextArea", "AXPopUpButton", "AXCheckBox",
            "AXRadioButton", "AXStaticText", "AXLink", "AXComboBox", "AXMenuButton", "AXMenuItem", "AXSearchField",
        }
        raw_items: list[dict[str, Any]] = []
        has_batch = hasattr(AX, "AXUIElementCopyMultipleAttributeValues")

        def walk(el, depth: int, win_origin: tuple[float, float] | None):
            if depth > 12 or len(raw_items) >= 260:
                return
            role = subrole = title = desc = pos = size = children = None
            if has_batch:
                try:
                    b_err, vals = AX.AXUIElementCopyMultipleAttributeValues(el, attrs_query, 0, None)
                    if b_err == 0 and vals and len(vals) == 7:
                        role, subrole, title, desc, pos, size, children = vals
                except Exception:
                    pass
            if role is None:
                try:
                    _, role = AX.AXUIElementCopyAttributeValue(el, AX.kAXRoleAttribute, None)
                    _, subrole = AX.AXUIElementCopyAttributeValue(el, "AXSubrole", None)
                    _, title = AX.AXUIElementCopyAttributeValue(el, AX.kAXTitleAttribute, None)
                    _, desc = AX.AXUIElementCopyAttributeValue(el, AX.kAXDescriptionAttribute, None)
                    _, pos = AX.AXUIElementCopyAttributeValue(el, AX.kAXPositionAttribute, None)
                    _, size = AX.AXUIElementCopyAttributeValue(el, AX.kAXSizeAttribute, None)
                    _, children = AX.AXUIElementCopyAttributeValue(el, AX.kAXChildrenAttribute, None)
                except Exception:
                    return

            role_s = clean_ax_attribute_text(role, 48)
            subrole_s = clean_ax_attribute_text(subrole, 48)
            if role_s in target_roles:
                label = clean_ax_attribute_text(title, 120) or clean_ax_attribute_text(desc, 120)
                if not label:
                    label = clean_ax_attribute_text(self._ax_copy_attr(el, "AXPlaceholderValue"), 120)
                if not label and role_s == "AXStaticText":
                    label = clean_ax_attribute_text(self._ax_copy_attr(el, AX.kAXValueAttribute), 120)

                pt, sz = self._unpack_pt(pos), self._unpack_sz(size)
                rel_x = (pt[0] - win_origin[0]) if (pt and win_origin) else None
                rel_y = (pt[1] - win_origin[1]) if (pt and win_origin) else None

                if not is_window_traffic_light_or_chrome(
                    role_s,
                    subrole_s,
                    label,
                    sz[0] if sz else None,
                    sz[1] if sz else None,
                    rel_x=rel_x,
                    rel_y=rel_y,
                ):
                    # 忽略既无文字也非可编辑框的空白静态节点
                    if label or role_s != "AXStaticText":
                        cx = round(pt[0] + sz[0] / 2.0, 1) if pt and sz else None
                        cy = round(pt[1] + sz[1] / 2.0, 1) if pt and sz else None
                        raw_items.append(
                            {
                                "role": role_s,
                                "title": label,
                                "x": round(pt[0], 1) if pt else None,
                                "y": round(pt[1], 1) if pt else None,
                                "w": round(sz[0], 1) if sz else None,
                                "h": round(sz[1], 1) if sz else None,
                                "center_x": cx,
                                "center_y": cy,
                                "_ax_ref": el,
                            }
                        )
            if children and "AXValueIllegal" not in str(type(children)) and "AXError" not in str(type(children)):
                try:
                    for c in list(children)[:60]:
                        if len(raw_items) >= 240:
                            break
                        walk(c, depth + 1, win_origin)
                except Exception:
                    pass

        for win in list(wins)[:4]:
            w_pt = self._unpack_pt(self._ax_copy_attr(win, AX.kAXPositionAttribute))
            walk(win, 0, w_pt)
            sheets = self._ax_copy_attr(win, "AXSheets")
            if sheets:
                for sh in list(sheets)[:3]:
                    sh_pt = self._unpack_pt(self._ax_copy_attr(sh, AX.kAXPositionAttribute)) or w_pt
                    walk(sh, 0, sh_pt)

        self._ax_cache[cache_key] = (now, pid, raw_items)
        if include_ref:
            return pid, raw_items
        return pid, [{k: v for k, v in it.items() if k != "_ax_ref"} for it in raw_items]

    def find_ui_element(self, app_name: str, title: str, role_filter: str = "") -> dict[str, Any] | None:
        _, elements = self.collect_ui_elements(app_name, include_ref=True, use_cache=False)
        tl = (title or "").strip().lower()
        rf = (role_filter or "").strip().lower()

        def _match(exact: bool):
            for el in elements:
                if rf and rf not in el["role"].lower():
                    continue
                et = (el["title"] or "").strip().lower()
                if (et == tl if exact else (tl and tl in et)):
                    return el
            return None

        return _match(exact=True) or _match(exact=False)

    @staticmethod
    def try_press_background(ax_ref) -> bool:
        if ax_ref is None:
            return False
        try:
            import ApplicationServices as AX

            return AX.AXUIElementPerformAction(ax_ref, AX.kAXPressAction) == 0
        except Exception:
            return False

    @staticmethod
    def try_set_value_background(ax_ref, text: str) -> bool:
        if ax_ref is None:
            return False
        try:
            import ApplicationServices as AX

            AX.AXUIElementSetAttributeValue(ax_ref, AX.kAXFocusedAttribute, True)
            return AX.AXUIElementSetAttributeValue(ax_ref, AX.kAXValueAttribute, str(text)) == 0
        except Exception:
            return False
