"""MacGUIEngine 统一门面编排器（v1.9.0 EgoLite 窗口专属点阵锁、后台静默零跳窗执行与自绘应用智能 OCR 回退版）。"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..presence import ExecutionMode, HumanYieldInterrupt, PresenceCoordinator
from ..security import SecurityGateway, SecurityViolationError
from ..session_mux import DesktopFocusLeaseManager, bind_session_id, resolve_effective_session_id
from .action_norm import (
    SUPPORTED_MAC_ACTION_TYPES as SUPPORTED_MAC_ACTION_TYPES,
    action_triggers_async_render,
    normalize_mac_action,
    resolve_scroll_pixel_deltas,
    wait_for_window_visual_settle,
)
from .ax import MacAXInspector, count_meaningful_ui_elements, is_custom_drawn_hid_app
from .handoff import request_user_handoff_dialog_macos, run_user_handoff_sentinel
from .hud import HudController
from .input import MacInputController, canonicalize_hotkey_tokens, truncated_gauss_delay
from .vision import MacVisionEngine, check_screen_recording_permission, compute_frame_signature_change_ratio




def _action_app_name(a: dict[str, Any]) -> str:
    """兼容动作字典里的 'app' 与 'app_name' 两种键名，避免调用方参数不一致导致静默未命中。"""
    return str(a.get("app") or a.get("app_name") or "").strip()

class MacGUIEngine:
    """组合统一进程解析、EgoLite 受控窗口点阵锁护盾、后台零抢焦键鼠/AX、32-bit 零拷贝离线 OCR 与滑动焦点租约的门面引擎。"""

    def __init__(
        self,
        presence: PresenceCoordinator,
        security: SecurityGateway,
        human_jitter: bool = False,
        file_resolver: Callable[[str, str], Path] | None = None,
        hud: HudController | None = None,
        vision_max_dimension: int = 1568,
        image_format: str = "jpeg",
        focus_lease_sec: float = 0.0,
    ):
        self.presence = presence
        self.security = security
        self.hud = hud if hud is not None else HudController(enabled=False)
        self.ax = MacAXInspector(presence, security)
        self.input = MacInputController(
            presence,
            security,
            human_jitter=human_jitter,
            on_click_visual=self.hud.emit_click_ripple,
        )
        self.vision = MacVisionEngine(
            presence,
            security,
            self.ax,
            default_max_dimension=vision_max_dimension,
            prefer_webp=(str(image_format or "jpeg").lower() == "webp"),
        )
        self.file_resolver = file_resolver
        self.focus_lease = DesktopFocusLeaseManager(default_lease_sec=focus_lease_sec)
        self.lock = threading.RLock()
        self._pending_visual_transition: dict[str, Any] | None = None

    def _record_pending_visual_transition(
        self,
        window_id: int | None,
        baseline_sig: Any,
        budget_ms: int,
        already_changed: bool = False,
    ) -> None:
        if not window_id or int(window_id) <= 0 or budget_ms <= 0:
            return
        self._pending_visual_transition = {
            "ts": time.monotonic(),
            "window_id": int(window_id),
            "baseline_sig": baseline_sig,
            "budget_ms": int(budget_ms),
            "already_changed": bool(already_changed),
        }

    def settle_pending_visual_transition(
        self,
        window_id: int | None = None,
        settle_ms: int | None = None,
    ) -> dict[str, Any] | None:
        """在动作结束即将截屏或读取 OCR 前，对刚触发异步渲染（点击标签/回车搜索/翻页滚动）的目标窗口执行自适应视觉停稳。"""
        pend = self._pending_visual_transition
        self._pending_visual_transition = None
        if settle_ms is not None and int(settle_ms) <= 0:
            return None
        now = time.monotonic()
        eff_wid = int(window_id) if (window_id is not None and int(window_id) > 0) else None
        base_sig = None
        already_changed = False
        budget_ms = int(settle_ms) if settle_ms is not None else 0
        if pend is not None and (now - float(pend["ts"])) < 1.45:
            p_wid = int(pend["window_id"])
            if eff_wid is None or eff_wid == p_wid:
                eff_wid = p_wid
                base_sig = pend.get("baseline_sig")
                already_changed = bool(pend.get("already_changed", False))
                if settle_ms is None:
                    elapsed_ms = int(round((now - float(pend["ts"])) * 1000.0))
                    budget_ms = max(0, int(pend["budget_ms"]) - elapsed_ms)
        if not eff_wid or budget_ms <= 0:
            return None
        return wait_for_window_visual_settle(
            lambda: self.vision.capture_window_frame_signature(eff_wid),
            baseline_sig=base_sig,
            max_wait_ms=budget_ms,
            already_changed=already_changed,
        )

    @property
    def human_jitter(self) -> bool:
        return self.input.human_jitter

    @human_jitter.setter
    def human_jitter(self, val: bool) -> None:
        self.input.human_jitter = bool(val)

    def warmup_frameworks(self) -> None:
        if sys.platform != "darwin":
            return
        try:
            import AppKit  # noqa: F401
            import ApplicationServices  # noqa: F401
            import CoreFoundation  # noqa: F401
            import Quartz  # noqa: F401

            self.presence.start_background_listener()
            self.hud.warmup()
        except Exception:
            pass

    def check_permissions_status(self) -> dict[str, Any]:
        ax_trusted = True
        if sys.platform == "darwin":
            try:
                import ApplicationServices as AX

                if hasattr(AX, "AXIsProcessTrusted"):
                    ax_trusted = bool(AX.AXIsProcessTrusted())
            except Exception:
                pass
        sr_trusted = check_screen_recording_permission()
        return {
            "accessibility_trusted": ax_trusted,
            "screen_recording_trusted": sr_trusted,
        }


    def _resolve_real_hud_app_name(self, hint: str = "") -> str:
        """优先解析真实运行中的 macOS 应用名（含本地化名如「访达」），避免显示硬编码占位名。"""
        q = str(hint or "").strip()
        if q in ("前台桌面任务", "MacHybridMCP", "目标窗口"):
            q = ""
        if q and hasattr(self.ax, "find_running_app"):
            try:
                found = self.ax.find_running_app(q)
                if found and found.get("name"):
                    return str(found["name"])
            except Exception:
                pass
        if q:
            return q
        if hasattr(self.ax, "list_visible_windows"):
            try:
                for w in self.ax.list_visible_windows(limit=4) or []:
                    app_n = str(w.get("app") or "").strip()
                    if app_n and app_n.lower() != "machybridmcp":
                        return app_n
            except Exception:
                pass
        return ""

    def _resolve_app_pid(self, app_name: str) -> int | None:
        if not app_name:
            return None
        try:
            target = self.ax.find_running_app(app_name)
            return int(target.processIdentifier()) if target is not None else None
        except Exception:
            return None

    def list_visible_windows(self, preserve_z_order: bool = True, redact_titles: bool = True) -> list[dict[str, Any]]:
        if self.presence.is_privacy_shield_active():
            raise SecurityViolationError("人机接力隐私护盾生效中：等待用户输入期间已暂停枚举窗口列表")
        wins = self.ax.list_visible_windows(preserve_z_order=preserve_z_order)
        return self.security.redact_window_list_for_output(wins) if redact_titles else wins

    def get_post_action_summary(self) -> dict[str, Any]:
        if self.presence.is_privacy_shield_active():
            return {"privacy_shield": True}
        try:
            wins = self.list_visible_windows(preserve_z_order=True, redact_titles=True)
        except Exception:
            return {"visible_window_count": 0, "frontmost_window": None}
        if not wins:
            return {"visible_window_count": 0, "frontmost_window": None}

        top = wins[0]
        front_summary: dict[str, Any] = {
            "app": top.get("app", ""),
            "title": top.get("title", ""),
            "window_id": top.get("window_id"),
            "bounds": [top.get("x", 0), top.get("y", 0), top.get("width", 0), top.get("height", 0)],
        }
        focused_el = self.ax.get_focused_element_summary(int(top.get("pid", -1)), str(top.get("app", "")))
        out: dict[str, Any] = {
            "visible_window_count": len(wins),
            "frontmost_window": front_summary,
        }
        if focused_el is not None:
            out["focused_element"] = focused_el
        front_app = str(top.get("app", "") or "").strip()
        if front_app and not self.security.is_sensitive_window(top):
            try:
                _, ax_els = self.ax.collect_ui_elements(front_app, include_ref=False, use_cache=True)
                allowed_roles = ("AXButton", "AXRadioButton", "AXTab", "AXCheckBox", "AXTextField", "AXPopUpButton", "AXMenuButton")
                wx = float(top.get("x", 0) or 0)
                wy = float(top.get("y", 0) or 0)
                ww = float(top.get("width", 0) or 0)
                wh = float(top.get("height", 0) or 0)
                has_bounds = ww > 0 and wh > 0
                all_candidates: list[dict[str, Any]] = []
                in_viewport: list[dict[str, Any]] = []
                for el in (ax_els or []):
                    if not el.get("title") or el.get("role") not in allowed_roles:
                        continue
                    cx, cy = el.get("center_x"), el.get("center_y")
                    entry = {
                        "role": el.get("role"),
                        "title": el.get("title"),
                        "x": cx,
                        "y": cy,
                    }
                    all_candidates.append(entry)
                    if not has_bounds or cx is None or cy is None:
                        in_viewport.append(entry)
                    elif (wx - 12.0) <= float(cx) <= (wx + ww + 12.0) and (wy - 12.0) <= float(cy) <= (wy + wh + 12.0):
                        in_viewport.append(entry)
                interactive = (in_viewport if in_viewport else all_candidates)[:20]
                if interactive:
                    out["interactive_elements"] = interactive
            except Exception:
                pass
        return out

    def _collect_guard_texts_for_window(
        self,
        app_name: str = "",
        window_id: int | None = None,
        fallback_pid: int | None = None,
        always_include_ocr: bool = False,
        use_ocr_cache: bool = True,
    ) -> tuple[int | None, list[str]]:
        eff_wid = int(window_id) if window_id is not None else None
        eff_app = (app_name or "").strip()

        if eff_wid is not None and not eff_app:
            _, owner_app = self.ax.get_window_owner_info(eff_wid)
            eff_app = owner_app

        if eff_app:
            self.security.check_app_inspection_allowed(eff_app)

        collected: list[str] = []
        eff_pid = fallback_pid
        if eff_app and eff_pid is None:
            eff_pid = self._resolve_app_pid(eff_app)

        if eff_wid is None and eff_pid:
            win = self.ax.get_app_primary_window(eff_pid, include_offscreen=True)
            if win:
                eff_wid = int(win["window_id"]) if win.get("window_id") else None
                w_title = str(win.get("title", "")).strip()
                if w_title and not self.security.is_sensitive_window(win):
                    collected.append(w_title)

        if eff_app:
            try:
                pid_from_ax, ax_els = self.ax.collect_ui_elements(eff_app, include_ref=False, use_cache=use_ocr_cache)
                if eff_pid is None and pid_from_ax is not None:
                    eff_pid = int(pid_from_ax)
                for el in ax_els:
                    t_str = str(el.get("title", "")).strip()
                    if t_str:
                        collected.append(t_str)
            except SecurityViolationError:
                raise
            except Exception:
                pass

        if eff_wid is None and eff_pid:
            try:
                win = self.ax.get_app_primary_window(eff_pid, include_offscreen=True)
                if win:
                    eff_wid = int(win["window_id"]) if win.get("window_id") else None
                    w_title = str(win.get("title", "")).strip()
                    if w_title and not self.security.is_sensitive_window(win):
                        collected.append(w_title)
            except Exception:
                pass

        if always_include_ocr or not collected or eff_wid is not None:
            try:
                ocr_items = self.vision.get_recent_or_run_ocr(window_id=eff_wid, use_cache=use_ocr_cache)
                for it in ocr_items:
                    ot = str(it.get("text", "")).strip()
                    if ot:
                        collected.append(ot)
            except SecurityViolationError:
                raise
            except Exception:
                pass

        dedup: list[str] = []
        seen: set[str] = set()
        for s in collected:
            if s not in seen:
                seen.add(s)
                dedup.append(s)
        return eff_wid, dedup

    def collect_ui_with_ocr_fallback(self, app_name: str, auto_ocr_fallback: bool = True, min_meaningful_ax: int = 3) -> dict[str, Any]:
        """读取目标应用无障碍树；当有效带文本业务控件少于阈值（默认 < 3，彻底消除微信 4.x / WPS 自绘窗口红绿灯假阳性）时自动触发后台离线 Vision OCR（支持台前调度离屏窗口直截）。"""
        pid, els = self.ax.collect_ui_elements(app_name, include_ref=False)
        meaningful_n = count_meaningful_ui_elements(els)
        out: dict[str, Any] = {
            "app": app_name,
            "pid": pid,
            "source": "accessibility",
            "element_count": len(els),
            "meaningful_ax_count": meaningful_n,
            "elements": els,
        }
        if auto_ocr_fallback and pid is not None and meaningful_n < int(min_meaningful_ax) and sys.platform == "darwin":
            cands = self.ax.get_app_window_candidates(pid, include_offscreen=True, app_hint=app_name) if hasattr(self.ax, "get_app_window_candidates") else []
            if not cands:
                w_single = self.ax.get_app_primary_window(pid, include_offscreen=True)
                cands = [w_single] if w_single else []
            for win in cands[:3]:
                if not win or not win.get("window_id"):
                    continue
                wid = int(win["window_id"])
                out["window_id"] = wid
                out["window_title"] = str(win.get("title") or "")
                out["window_bounds"] = [win["x"], win["y"], win["width"], win["height"]]
                if win.get("stage_manager_parked"):
                    out["stage_manager_parked"] = True
                try:
                    self.settle_pending_visual_transition(window_id=wid)
                    ocr_items = self.vision.get_recent_or_run_ocr(window_id=wid, use_cache=False)
                    # 若当前窗口无标题且 OCR 为 0 条，自动继续尝试下一个带标题候选主窗（跳过微信 700x640 空白辅助层）
                    if not ocr_items and not str(win.get("title") or "").strip() and len(cands) > 1:
                        continue
                    ocr_els = [
                        {
                            "role": "OCRText",
                            "title": it["text"],
                            "center_x": it["center_x"],
                            "center_y": it["center_y"],
                            "confidence": it["confidence"],
                        }
                        for it in ocr_items
                    ]
                    combined = list(els) + ocr_els
                    out["source"] = "vision_ocr_fallback" if not els else "hybrid_ax_and_vision_ocr"
                    out["element_count"] = len(combined)
                    out["ocr_count"] = len(ocr_els)
                    out["elements"] = combined
                    if not ocr_els and not check_screen_recording_permission():
                        out["diagnostic_warning"] = (
                            "当前进程尚未激活 macOS「屏幕录制」权限；若刚在系统设置勾选，请重启本地 MacHybridMCP 服务使离线 OCR 生效。"
                        )
                    break
                except Exception as e:
                    out["ocr_fallback_note"] = str(e)
        return out

    def inspect_or_trigger_menu(self, app_name: str, menu_path: list[str] | None = None) -> dict[str, Any]:
        if menu_path:
            self.vision.invalidate_ocr_cache()
        return self.ax.inspect_or_trigger_menu(app_name=app_name, menu_path=menu_path)

    def capture_for_llm(self, **kwargs) -> dict[str, Any]:
        return self.vision.capture_for_llm(**kwargs)

    def smart_input_text(
        self,
        text: str,
        app_name: str = "",
        target_title: str = "",
        target_pid: int | None = None,
        humanize: bool | None = None,
        force_hid_clipboard: bool | None = None,
    ) -> str:
        self.security.check_mutation_allowed("input/paste text")
        eff_pid_probe = target_pid if target_pid is not None else self._resolve_app_pid(app_name)
        use_custom_hid = is_custom_drawn_hid_app(app_name, pid=eff_pid_probe) if force_hid_clipboard is None else bool(force_hid_clipboard)
        if (not use_custom_hid) and app_name and target_title:
            el = self.ax.find_ui_element(app_name, target_title)
            if el and self.ax.try_set_value_background(el.get("_ax_ref"), text):
                self.vision.invalidate_ocr_cache()
                return "ax_value_background_silent"
        eff_pid = target_pid if target_pid is not None else self._resolve_app_pid(app_name)
        eff_human = self.human_jitter if humanize is None else bool(humanize)
        if (not use_custom_hid) and (not eff_human) and eff_pid and self.ax.try_set_focused_text_value(eff_pid, app_name, text):
            self.vision.invalidate_ocr_cache()
            return "ax_focused_direct_fast"
        res = self.input.paste_text_with_restore(
            text,
            target_pid=eff_pid,
            humanize=humanize,
            force_hid_clipboard=use_custom_hid,
        )
        self.vision.invalidate_ocr_cache()
        return res

    def _verify_text_present_via_window_ocr(self, text: str, window_id: int | None, app_pid: int | None, app_name: str) -> tuple[bool, bool]:
        """针对微信 4.x / 企业微信等自绘客户端，在粘贴后执行快速 Retina OCR 闭环核验，返回 (did_run_ocr, found_text)。"""
        clean = "".join(str(text or "").split())
        if not clean or sys.platform != "darwin":
            return (False, True)
        wid = window_id
        if not wid and app_pid:
            w = self.ax.get_app_primary_window(int(app_pid), include_offscreen=False, app_hint=app_name)
            wid = int(w["window_id"]) if (w and w.get("window_id")) else None
        if not wid:
            return (False, True)
        try:
            items = self.vision.ocr_screen_text(window_id=int(wid))
        except Exception:
            return (False, True)
        if not items:
            return (True, False)
        joined_low = "".join(str(it.get("text", "")) for it in items).lower()
        joined_low_nospace = "".join(joined_low.split())
        probe_full = clean.lower()
        if probe_full in joined_low_nospace:
            return (True, True)
        if len(probe_full) >= 3 and probe_full[:3] in joined_low_nospace:
            return (True, True)
        if len(probe_full) >= 2 and probe_full[:2] in joined_low_nospace:
            return (True, True)
        return (True, False)

    def _discover_initial_target_window(self, actions: list[dict[str, Any]]) -> dict[str, Any] | None:
        actions = [normalize_mac_action(a) for a in (actions or [])]
        """在执行批量动作前静默探测目标窗口（不跳窗），以便第一时间挂载 EgoLite 受控窗口点阵护盾。"""
        for a in actions:
            if a.get("window_id") is not None:
                wid = int(a["window_id"])
                pid, owner = self.ax.get_window_owner_info(wid)
                if wid > 0:
                    return {"window_id": wid, "pid": pid, "app": owner, "bounds": None}
            app_q = _action_app_name(a)
            if app_q and str(a.get("type", "")) != "open_file":
                try:
                    det = self.ax.locate_app_window_detail(app_q, force_foreground=False)
                    if det.get("window_id"):
                        return det
                except Exception:
                    pass
        return None

    def _batch_needs_visual_exclusive(
        self,
        actions: list[dict[str, Any]],
        init_app: str = "",
        init_pid: int | None = None,
    ) -> tuple[bool, str]:
        """判断本批 GUI 动作是否需要前台接管整机控制权（含单独 activate 与所有键鼠交互，直到显式释放或 60s 兜底超时）。"""
        actions = [normalize_mac_action(a) for a in (actions or [])]
        interactive_types = {
            "click", "click_text", "click_ui", "click_mark", "double_click", "right_click",
            "long_press", "drag", "mouse_down", "mouse_up", "move", "paste", "set_text", "paste_file",
            "type", "press", "key", "hotkey", "scroll",
        }
        cur_app = str(init_app or "")
        for a in actions:
            t = str(a.get("type", "")).strip().lower()
            if _action_app_name(a):
                cur_app = _action_app_name(a)
            if t in interactive_types:
                return True, (cur_app or "前台桌面任务")
            if t == "activate" and (a.get("force_foreground") is not False) and (not bool(a.get("background", False))):
                return True, (cur_app or "前台桌面任务")
        return False, ""

    def restore_pending_borrowed_focus(self) -> bool:
        """在整批动作（及附带窗口截图）完成后，一次性交还短暂借用的用户原前台窗口焦点。"""
        if self.presence.is_visual_exclusive_active():
            return False
        pid_to_restore = getattr(self, "_pending_restore_front_pid", None)
        self._pending_restore_front_pid = None
        if not pid_to_restore:
            return False
        return self.ax.restore_frontmost_app_pid(pid_to_restore)

    def execute_actions(
        self,
        actions: list[dict[str, Any]],
        max_pause_sec: float = 90.0,
        session_id: str = "",
        hold_lease_sec: float | None = None,
        restore_focus_on_exit: bool = True,
    ) -> list[dict[str, Any]]:
        actions = [normalize_mac_action(a) for a in (actions or [])]
        eff_sid = resolve_effective_session_id(session_id)
        results: list[dict[str, Any]] = []
        last_win: tuple[int, int, int, int] | None = None
        last_wid: int | None = None
        last_app: str = ""
        last_pid: int | None = None
        raised_pids: set[int] = set()
        self._pending_restore_front_pid = None
        was_visual_excl = self.presence.is_visual_exclusive_active()
        saved_user_front_pid = (
            self.ax.get_frontmost_app_pid()
            if (self.presence.is_user_active() and not was_visual_excl)
            else None
        )

        # v2.3.4 零延迟接管：先判定并立即开启全机锁控 + 点亮 exclusive 光晕与底部控制舱，再做目标窗口探测与激活，避免窗口弹出后慢半拍才接管
        first_action_app = next((_action_app_name(a) for a in actions if _action_app_name(a)), "")
        needs_v_excl, v_excl_app = self._batch_needs_visual_exclusive(actions, init_app=first_action_app)
        if needs_v_excl and self.presence.is_visual_exclusive_auto_enabled():
            if self.presence.begin_or_extend_visual_exclusive(
                app_name=v_excl_app,
                lease_sec=60.0,
                saved_user_front_pid=saved_user_front_pid,
            ) and self.hud.enabled:
                self.hud.show_exclusive(target=v_excl_app)

        init_target = self._discover_initial_target_window(actions)
        init_wid = int(init_target["window_id"]) if (init_target and init_target.get("window_id")) else None
        init_pid = int(init_target["pid"]) if (init_target and init_target.get("pid")) else None
        init_app = str(init_target.get("app") or "") if init_target else ""
        init_bounds = init_target.get("bounds") if init_target else None

        if needs_v_excl and init_app and (not v_excl_app or v_excl_app == "前台桌面任务"):
            v_excl_app = init_app
            if self.presence.is_visual_exclusive_active():
                self.presence.extend_visual_exclusive_if_active(app_name=init_app)
        elif was_visual_excl:
            self.presence.extend_visual_exclusive_if_active(app_name=init_app)

        if init_wid:
            last_wid = init_wid
        if init_pid:
            last_pid = init_pid
        if init_app:
            last_app = init_app
        if init_bounds:
            last_win = tuple(init_bounds)

        with self.focus_lease.acquire(session_id=eff_sid, hold_after_sec=hold_lease_sec) as lease_waited_ms:
            seq_start = time.monotonic()
            with self.lock, bind_session_id(eff_sid), self.hud.window_lock_scope(
                window_id=init_wid,
                pid=init_pid,
                app=init_app,
                bounds=init_bounds,
                step_label="Agent 正在控制",
                presence=self.presence,
            ):
                for i, a in enumerate(actions):
                    t = str(a.get("type", ""))
                    act_humanize: bool | None = a.get("humanize") if "humanize" in a else None
                    eff_human = self.human_jitter if act_humanize is None else bool(act_humanize)
                    force_fg = bool(a.get("force_foreground", False))
                    step_app_hint = _action_app_name(a) or last_app or ""
                    try:
                        if self.hud.has_locked_window():
                            resumed_after_pause = self.presence.wait_if_window_taken_over(
                                hud=self.hud,
                                target_label=step_app_hint,
                                window_id=int(a.get("window_id") or last_wid or 0) or None,
                                max_pause_sec=max_pause_sec,
                            )
                            if resumed_after_pause:
                                seq_start = time.monotonic()
                        else:
                            seq_start, resumed_after_pause = self.presence.yield_until_human_returns(
                                seq_start,
                                hud=self.hud,
                                target_label=step_app_hint,
                                max_pause_sec=max_pause_sec,
                            )

                        if self.hud.enabled:
                            real_app = self._resolve_real_hud_app_name(step_app_hint or v_excl_app)
                            verb_map = {
                                "activate": f"正在切换到 {real_app or '目标窗口'}",
                                "click": f"正在点击 {real_app} 界面" if real_app else "正在定位并点击坐标",
                                "click_text": f"点击文本 · {str(a.get('text', ''))[:14]}",
                                "click_ui": f"点击控件 · {str(a.get('title', ''))[:14]}",
                                "paste": f"正在向 {real_app} 输入文本" if real_app else "正在输入文本",
                                "set_text": f"正在向 {real_app} 填入文本" if real_app else "正在填入文本",
                                "hotkey": f"快捷键 · {'+'.join(str(k) for k in (a.get('keys') or []))}",
                                "menu": f"菜单 · {'→'.join(str(k) for k in (a.get('path') or a.get('menu_path') or []))[:18]}",
                                "wait_for_text": f"等待出现 · {str(a.get('text', ''))[:14]}",
                                "scroll": f"正在滚动浏览 {real_app}" if real_app else "正在滚动浏览内容",
                                "wait_ms": f"正在操控 {real_app}" if real_app else "等待界面响应",
                            }
                            step_desc = verb_map.get(t, f"正在执行 {t}")
                            self.hud.update_window_step(step_label=step_desc)
                            if self.presence.current_mode() == ExecutionMode.EXCLUSIVE_FOREGROUND and (force_fg or self.presence.is_visual_exclusive_active()):
                                self.hud.show_exclusive(target=real_app or step_app_hint, subtitle=step_desc)
                            else:
                                self.hud.show_background(target=real_app or step_app_hint)

                        if (
                            i > 0
                            and not resumed_after_pause
                            and eff_human
                            and force_fg
                            and t not in ("wait_ms", "wait_for_ui", "wait_for_text", "menu", "assert_text", "forbid_text")
                        ):
                            time.sleep(truncated_gauss_delay(0.115, 0.035, 0.045, 0.240))

                        self.presence.require_available()

                        if t == "activate":
                            req_app = _action_app_name(a)
                            if req_app:
                                self.security.check_app_allowed(req_app)
                            eff_act_fg = bool(
                                force_fg
                                or (self.presence.is_visual_exclusive_active() and a.get("force_foreground") is not False and not bool(a.get("background", False)))
                            )
                            launched_cold = False
                            launch_err = ""
                            if "activate_or_locate_app" in getattr(self.ax, "__dict__", {}):
                                _b, _m = self.ax.activate_or_locate_app(req_app, force_foreground=eff_act_fg)
                                det = {"ok": _b is not None, "mode": _m, "pid": self._resolve_app_pid(req_app), "window_id": None, "bounds": _b, "app": req_app}
                            else:
                                det = self.ax.locate_app_window_detail(req_app, force_foreground=eff_act_fg)
                            if det.get("mode") == "not_running" and req_app and bool(a.get("launch_if_needed", True)) and hasattr(self.ax, "launch_app"):
                                if self.hud.enabled:
                                    self.hud.update_window_step(step_label=f"正在启动 {req_app}…")
                                det = self.ax.launch_app(
                                    req_app,
                                    force_foreground=eff_act_fg,
                                    wait_window_ms=int(a.get("launch_timeout_ms", 10000)),
                                )
                                launched_cold = bool(det.get("launched", False))
                                launch_err = str(det.get("error") or "")
                            if det.get("mode") == "not_running":
                                last_win = None
                                last_pid = None
                                last_wid = None
                                act_mode = "not_running"
                            else:
                                last_app = str(det.get("app") or req_app)
                                last_pid = det.get("pid")
                                last_wid = det.get("window_id")
                                last_win = det.get("bounds")
                                act_mode = str(det.get("mode") or "located_background_silent")
                                if self.hud.enabled and last_app and self.presence.is_visual_exclusive_active():
                                    self.hud.show_exclusive(target=last_app, subtitle=f"正在操控 {last_app}")
                                if eff_act_fg and last_pid:
                                    raised_pids.add(int(last_pid))
                                if last_wid:
                                    self.presence.set_locked_window_target(last_wid, last_pid, last_app)
                                    self.hud.lock_window(
                                        window_id=last_wid,
                                        pid=last_pid,
                                        app=last_app,
                                        bounds=last_win,
                                        step_label=f"定位 {last_app}",
                                    )
                            self.vision.invalidate_ocr_cache()
                            if last_win:
                                self.hud.set_target_point((last_win[0] + last_win[2] * 0.5, last_win[1] + last_win[3] * 0.5))
                            rec: dict[str, Any] = {
                                "index": i,
                                "type": t,
                                "ok": bool(last_win is not None or (launched_cold and last_pid)),
                                "execution_mode": act_mode,
                                "app": last_app or req_app,
                                "pid": last_pid,
                                "window_id": last_wid,
                                "window": list(last_win) if last_win else None,
                            }
                            if launched_cold:
                                rec["launched"] = True
                            if launch_err:
                                rec["error"] = launch_err

                        elif t == "open_file":
                            if self.file_resolver is None:
                                raise RuntimeError("未绑定沙盒文件路径解析器")
                            fpath = self.file_resolver(str(a.get("root", "workspace")), str(a.get("rel_path", "")))
                            if not fpath.exists():
                                raise FileNotFoundError(f"待打开的沙盒文件不存在：{fpath}")
                            bg_open = bool(a.get("background", not force_fg))
                            open_res = self.ax.open_path_with_app_silent(
                                fpath,
                                app_name=_action_app_name(a),
                                background=bg_open,
                            )
                            if not open_res.get("ok"):
                                raise RuntimeError(str(open_res.get("error", "打开文件失败")))
                            rec = {"index": i, "type": t, **open_res}

                        elif t == "wait_for_text":
                            app = _action_app_name(a) or last_app or ""
                            wid = int(a["window_id"]) if a.get("window_id") is not None else last_wid
                            candidates = [str(x).strip() for x in (a.get("any_of") or []) if str(x).strip()]
                            single_txt = str(a.get("text", "")).strip()
                            if single_txt:
                                candidates.insert(0, single_txt)
                            if not candidates:
                                raise ValueError("wait_for_text 需传入非空 text 或 any_of 列表")

                            timeout_s = max(0.08, min(20.0, float(a.get("timeout_ms", 1800)) / 1000.0))
                            poll_s = max(0.02, min(0.5, float(a.get("poll_ms", 40)) / 1000.0))
                            eff_pid = self._resolve_app_pid(app) if (app and app != last_app) else last_pid
                            t_poll_start = time.perf_counter()
                            deadline = time.monotonic() + timeout_s
                            matched_target = ""
                            matched_line = ""
                            eff_wid = wid
                            polls = 0

                            while True:
                                polls += 1
                                eff_wid, seen_texts = self._collect_guard_texts_for_window(
                                    app_name=app,
                                    window_id=wid,
                                    fallback_pid=eff_pid,
                                    always_include_ocr=True,
                                    use_ocr_cache=False,
                                )
                                lower_corpus = [s.lower() for s in seen_texts]
                                for cand in candidates:
                                    cl = cand.lower()
                                    hit_idx = next((idx for idx, line in enumerate(lower_corpus) if cl in line), None)
                                    if hit_idx is not None:
                                        matched_target = cand
                                        matched_line = seen_texts[hit_idx]
                                        break
                                if matched_target or time.monotonic() >= deadline:
                                    break
                                time.sleep(poll_s)

                            waited_ms = round((time.perf_counter() - t_poll_start) * 1000.0, 1)
                            if not matched_target:
                                if a.get("if_exists"):
                                    rec = {"index": i, "type": t, "ok": True, "skipped": True, "waited_ms": waited_ms, "polls": polls}
                                else:
                                    raise TimeoutError(f"等待窗口文本 {candidates!r} 超时（{waited_ms}ms）")
                            else:
                                rec = {
                                    "index": i,
                                    "type": t,
                                    "ok": True,
                                    "matched_target": matched_target,
                                    "matched_text": matched_line,
                                    "waited_ms": waited_ms,
                                    "polls": polls,
                                    "window_id": eff_wid,
                                }

                        elif t == "assert_text":
                            app = _action_app_name(a) or last_app or ""
                            wid = int(a["window_id"]) if a.get("window_id") is not None else last_wid
                            candidates = [str(x).strip() for x in (a.get("any_of") or []) if str(x).strip()]
                            single_txt = str(a.get("text", "")).strip()
                            if single_txt:
                                candidates.insert(0, single_txt)
                            if not candidates:
                                raise ValueError("assert_text 需传入非空 text 或 any_of 列表")

                            eff_pid = self._resolve_app_pid(app) if (app and app != last_app) else last_pid
                            eff_wid, seen_texts = self._collect_guard_texts_for_window(
                                app_name=app,
                                window_id=wid,
                                fallback_pid=eff_pid,
                                always_include_ocr=True,
                                use_ocr_cache=bool(a.get("use_cache", True)),
                            )
                            lower_corpus = [s.lower() for s in seen_texts]
                            matched_target = ""
                            matched_line = ""
                            for cand in candidates:
                                cl = cand.lower()
                                hit_idx = next((idx for idx, line in enumerate(lower_corpus) if cl in line), None)
                                if hit_idx is not None:
                                    matched_target = cand
                                    matched_line = seen_texts[hit_idx]
                                    break
                            if not matched_target:
                                raise ValueError(
                                    f"前置屏幕断言未通过（已自动熔断中止后续步骤以防误发）：窗口未出现预期文本 {candidates!r}，请重新核对当前会话"
                                )
                            rec = {
                                "index": i,
                                "type": t,
                                "ok": True,
                                "matched_target": matched_target,
                                "matched_text": matched_line,
                                "window_id": eff_wid,
                            }

                        elif t == "forbid_text":
                            app = _action_app_name(a) or last_app or ""
                            wid = int(a["window_id"]) if a.get("window_id") is not None else last_wid
                            forbidden = [str(x).strip() for x in (a.get("any_of") or []) if str(x).strip()]
                            single_f = str(a.get("text", "")).strip()
                            if single_f:
                                forbidden.insert(0, single_f)
                            if not forbidden:
                                raise ValueError("forbid_text 需传入非空 text 或 any_of 列表")

                            eff_pid = self._resolve_app_pid(app) if (app and app != last_app) else last_pid
                            eff_wid, seen_texts = self._collect_guard_texts_for_window(
                                app_name=app,
                                window_id=wid,
                                fallback_pid=eff_pid,
                                always_include_ocr=True,
                                use_ocr_cache=bool(a.get("use_cache", True)),
                            )
                            lower_corpus = [s.lower() for s in seen_texts]
                            for fb in forbidden:
                                fbl = fb.lower()
                                hit_idx = next((idx for idx, line in enumerate(lower_corpus) if fbl in line), None)
                                if hit_idx is not None:
                                    raise ValueError(
                                        f"防误发禁词断言熔断：在当前窗口检测到禁发群聊/敏感标识（命中禁词 {fb!r}），已物理中止后续输入！"
                                    )
                            rec = {"index": i, "type": t, "ok": True, "checked_forbidden": forbidden, "window_id": eff_wid}

                        elif t == "menu":
                            app = _action_app_name(a) or last_app or ""
                            if not app:
                                raise ValueError("menu 动作需指定 app 或先执行 activate")
                            m_res = self.ax.inspect_or_trigger_menu(app, list(a.get("path") or a.get("menu_path") or []))
                            self.vision.invalidate_ocr_cache()
                            if not m_res.get("ok") and not a.get("if_exists"):
                                raise RuntimeError(m_res.get("error", "触发菜单失败"))
                            rec = {"index": i, "type": t, **m_res}

                        elif t == "click":
                            snap_ref_id = str(a.get("snapshot_id", ""))
                            if "img_x" in a or "img_y" in a or a.get("from_screenshot"):
                                raw_ix = float(a.get("img_x", a.get("x", 0)))
                                raw_iy = float(a.get("img_y", a.get("y", 0)))
                                x, y = self.vision.map_screenshot_pixel_to_logical(
                                    raw_ix,
                                    raw_iy,
                                    snapshot_id=snap_ref_id,
                                    session_id=eff_sid,
                                )
                            elif "rel_x" in a or "rel_y" in a:
                                if not last_win:
                                    raise ValueError("使用 rel_x/rel_y 需先执行 activate 定位应用窗口")
                                x = last_win[0] + float(a.get("rel_x", 0))
                                y = last_win[1] + float(a.get("rel_y", 0))
                            else:
                                x, y = float(a.get("x", 0)), float(a.get("y", 0))
                            eff_click_wid = int(a["window_id"]) if a.get("window_id") is not None else last_wid
                            ref_origin = None
                            if hasattr(self.vision, "get_last_snapshot_meta"):
                                smeta = self.vision.get_last_snapshot_meta(snapshot_id=snap_ref_id, session_id=eff_sid)
                                if smeta and smeta.get("window_id") and eff_click_wid and int(smeta["window_id"]) == int(eff_click_wid):
                                    ref_origin = smeta.get("capture_origin")
                                elif smeta and smeta.get("window_id") and not eff_click_wid:
                                    eff_click_wid = int(smeta["window_id"])
                                    w_p, w_a = self.ax.get_window_owner_info(eff_click_wid)
                                    last_pid = w_p or last_pid
                                    last_app = w_a or last_app
                                    ref_origin = smeta.get("capture_origin")
                            self.hud.set_target_point((x, y))
                            self.hud.update_window_step(step_label=f"点击 ({int(round(x))}, {int(round(y))})", cursor_xy=(x, y), window_id=eff_click_wid)
                            click_kw: dict[str, Any] = {
                                "button": str(a.get("button", "left")),
                                "clicks": int(a.get("clicks", 1)),
                                "drag_to": a.get("drag_to"),
                                "humanize": act_humanize,
                                "target_pid": last_pid,
                                "target_window_id": eff_click_wid,
                                "target_app_name": last_app,
                                "ax_inspector": self.ax,
                                "hud": self.hud,
                                "raised_pids": raised_pids,
                                "force_foreground": force_fg,
                            }
                            import inspect as _insp
                            _click_params = _insp.signature(self.input.click).parameters
                            if "reference_window_origin" in _click_params:
                                click_kw["reference_window_origin"] = ref_origin
                            if a.get("hold_ms") is not None and "hold_ms" in _click_params:
                                click_kw["hold_ms"] = int(a["hold_ms"])
                            if a.get("drag_duration_ms") is not None and "drag_duration_ms" in _click_params:
                                click_kw["drag_duration_ms"] = int(a["drag_duration_ms"])
                            verify_vis = (a.get("verify_visual") is not False) and not a.get("drag_to") and not a.get("hold_ms")
                            sig_before_c = (self.vision.capture_window_frame_signature(eff_click_wid) if (eff_click_wid and verify_vis) else None)
                            mode_used = self.input.click(x, y, **click_kw)
                            auto_escalated_c = False
                            frame_ratio_c = -1.0
                            if verify_vis and sig_before_c is not None and eff_click_wid:
                                time.sleep(0.055)
                                sig_after_c = self.vision.capture_window_frame_signature(eff_click_wid)
                                frame_ratio_c = compute_frame_signature_change_ratio(sig_before_c, sig_after_c)
                                if 0.0 <= frame_ratio_c < 0.0005 and (
                                    mode_used.startswith("ax_") or mode_used == "unoccluded_silent_cursor_restored"
                                ):
                                    # 二次确认防弹窗慢启动误判（避免动画刚起步就在同一坐标补点误关新滑出的右上角按钮）
                                    time.sleep(0.065)
                                    sig_after_late = self.vision.capture_window_frame_signature(eff_click_wid)
                                    frame_ratio_c = compute_frame_signature_change_ratio(sig_before_c, sig_after_late)
                                if 0.0 <= frame_ratio_c < 0.0005 and (
                                    mode_used.startswith("ax_") or mode_used == "unoccluded_silent_cursor_restored"
                                ):
                                    self.hud.update_window_step(step_label="点击零变化 → 自动切换前台真实点击重试", window_id=eff_click_wid)
                                    if last_pid:
                                        post_w = self.ax.ensure_window_ready_for_physical_click(last_pid, eff_click_wid, last_app)
                                        raised_pids.add(int(last_pid))
                                        if post_w and ref_origin:
                                            x = round(x + float(post_w["x"]) - float(ref_origin[0]), 2)
                                            y = round(y + float(post_w["y"]) - float(ref_origin[1]), 2)
                                            ref_origin = (int(post_w["x"]), int(post_w["y"]))
                                    retry_kw = dict(click_kw, force_foreground=True)
                                    if "reference_window_origin" in retry_kw:
                                        retry_kw["reference_window_origin"] = ref_origin
                                    mode_used = self.input.click(x, y, **retry_kw)
                                    auto_escalated_c = True
                                    time.sleep(0.065)
                                    sig_after_c2 = self.vision.capture_window_frame_signature(eff_click_wid)
                                    frame_ratio_c = compute_frame_signature_change_ratio(sig_before_c, sig_after_c2)
                            self.ax.invalidate_cache(last_app)
                            self.vision.invalidate_ocr_cache()
                            self._record_pending_visual_transition(eff_click_wid, sig_before_c, 1100, already_changed=(frame_ratio_c >= 0.008))
                            rec = {"index": i, "type": t, "ok": True, "x": x, "y": y, "mode": mode_used}
                            if frame_ratio_c >= 0.0:
                                rec["frame_change_ratio"] = round(frame_ratio_c, 4)
                            if auto_escalated_c:
                                rec["auto_escalated_foreground"] = True

                        elif t == "click_ui":
                            app = _action_app_name(a) or last_app or ""
                            if not app:
                                raise ValueError("click_ui 需指定 app 或先执行 activate")
                            self.security.check_app_allowed(app)
                            app_pid = self._resolve_app_pid(app) if app != last_app else last_pid
                            title_q = str(a.get("title", ""))
                            el = self.ax.find_ui_element(app, title_q, str(a.get("role", "")))
                            if el is not None:
                                if (not force_fg) and self.ax.try_press_background(el.get("_ax_ref")):
                                    mode_used = "ax_press_background_silent"
                                    if el.get("center_x") is not None and el.get("center_y") is not None:
                                        self.hud.set_target_point((el["center_x"], el["center_y"]))
                                elif el.get("center_x") is not None:
                                    win_info = self.ax.get_app_primary_window(app_pid, include_offscreen=True) if app_pid else None
                                    eff_wid = int(win_info["window_id"]) if (win_info and win_info.get("window_id")) else last_wid
                                    mode_used = self.input.click(
                                        el["center_x"],
                                        el["center_y"],
                                        button=str(a.get("button", "left")),
                                        clicks=int(a.get("clicks", 1)),
                                        humanize=act_humanize,
                                        target_pid=app_pid,
                                        target_window_id=eff_wid,
                                        target_app_name=app,
                                        ax_inspector=self.ax,
                                        hud=self.hud,
                                        raised_pids=raised_pids,
                                        force_foreground=force_fg,
                                    )
                                else:
                                    raise ValueError(f"控件 {title_q!r} 不支持 AXPress 且无可用坐标")
                                self.ax.invalidate_cache(app)
                                self.vision.invalidate_ocr_cache()
                                rec = {"index": i, "type": t, "ok": True, "title": el["title"], "x": el.get("center_x"), "y": el.get("center_y"), "mode": mode_used}
                            else:
                                win = self.ax.get_app_primary_window(app_pid, include_offscreen=True) if app_pid else None
                                hit = None
                                eff_wid = int(win["window_id"]) if (win and win.get("window_id")) else last_wid
                                if eff_wid:
                                    if win and win.get("stage_manager_parked"):
                                        win = self.ax.ensure_window_ready_for_physical_click(app_pid, eff_wid, app) or win
                                        if app_pid:
                                            raised_pids.add(int(app_pid))
                                    ocr_items = self.vision.get_recent_or_run_ocr(window_id=eff_wid, use_cache=False)
                                    tl = title_q.lower()
                                    hit = next((it for it in ocr_items if it["text"].strip().lower() == tl), None) or next(
                                        (it for it in ocr_items if tl and tl in it["text"].lower()), None
                                    )
                                if hit is not None:
                                    mode_used = self.input.click(
                                        hit["center_x"],
                                        hit["center_y"],
                                        button=str(a.get("button", "left")),
                                        humanize=act_humanize,
                                        target_pid=app_pid,
                                        target_window_id=eff_wid,
                                        target_app_name=app,
                                        ax_inspector=self.ax,
                                        hud=self.hud,
                                        raised_pids=raised_pids,
                                        force_foreground=force_fg,
                                    )
                                    self.vision.invalidate_ocr_cache()
                                    rec = {"index": i, "type": t, "ok": True, "title": hit["text"], "x": hit["center_x"], "y": hit["center_y"], "mode": f"ocr_fallback_{mode_used}"}
                                elif a.get("if_exists"):
                                    rec = {"index": i, "type": t, "ok": True, "skipped": True, "title": title_q}
                                else:
                                    raise ValueError(f"未在 {app} 的无障碍树或窗口画面中找到 {title_q!r}")

                        elif t == "click_mark":
                            mid = int(a.get("mark", -1))
                            snap_ref_id = str(a.get("snapshot_id", ""))
                            info = self.vision.get_mark(mid, snapshot_id=snap_ref_id, session_id=eff_sid)
                            if not info:
                                raise ValueError(f"未找到 SoM 标记 #{mid}（请先调用 look_at_mac_screen 开启 annotate_ui=True）")
                            mark_app = str(info.get("app", ""))
                            self.security.check_app_allowed(mark_app)
                            mark_pid = self._resolve_app_pid(mark_app)
                            mode_used = self.input.click(
                                info["x"],
                                info["y"],
                                button=str(a.get("button", "left")),
                                humanize=act_humanize,
                                target_pid=mark_pid,
                                target_window_id=last_wid,
                                target_app_name=mark_app,
                                ax_inspector=self.ax,
                                hud=self.hud,
                                raised_pids=raised_pids,
                                force_foreground=force_fg,
                            )
                            self.vision.invalidate_ocr_cache()
                            rec = {"index": i, "type": t, "ok": True, "mark": mid, "x": info["x"], "y": info["y"], "mode": mode_used}

                        elif t == "click_text":
                            target_txt = str(a.get("text", "")).strip()
                            if not target_txt:
                                raise ValueError("click_text 需传入非空 text")
                            wid = int(a["window_id"]) if a.get("window_id") is not None else last_wid
                            eff_pid = last_pid
                            eff_app = _action_app_name(a) or last_app or ""
                            if wid is not None:
                                wid_pid, wid_app = self.ax.get_window_owner_info(wid)
                                if wid_app:
                                    self.security.check_app_allowed(wid_app)
                                    eff_app = eff_app or wid_app
                                if wid_pid is not None:
                                    eff_pid = wid_pid
                            elif eff_app:
                                self.security.check_app_allowed(eff_app)
                                eff_pid = self._resolve_app_pid(eff_app) or last_pid
                                if wid is None and eff_pid:
                                    w_found = self.ax.get_app_primary_window(eff_pid, include_offscreen=True)
                                    if w_found and w_found.get("window_id"):
                                        wid = int(w_found["window_id"])
                                        if w_found.get("stage_manager_parked"):
                                            self.ax.ensure_window_ready_for_physical_click(eff_pid, wid, eff_app)
                                            raised_pids.add(int(eff_pid))

                            ocr_items = self.vision.get_recent_or_run_ocr(window_id=wid, use_cache=bool(a.get("use_cache", True)))
                            tl = target_txt.lower()
                            hit = next((it for it in ocr_items if it["text"].strip().lower() == tl), None) or next(
                                (it for it in ocr_items if tl in it["text"].lower()), None
                            )
                            if hit is None:
                                if a.get("if_exists"):
                                    results.append({"index": i, "type": t, "ok": True, "skipped": True, "text": target_txt})
                                    continue
                                raise ValueError(f"Vision OCR 未在画面中找到文本 {target_txt!r}")
                            mode_used = self.input.click(
                                hit["center_x"],
                                hit["center_y"],
                                button=str(a.get("button", "left")),
                                humanize=act_humanize,
                                target_pid=eff_pid,
                                target_window_id=wid,
                                target_app_name=eff_app,
                                ax_inspector=self.ax,
                                hud=self.hud,
                                raised_pids=raised_pids,
                                force_foreground=force_fg,
                            )
                            self.vision.invalidate_ocr_cache()
                            self._record_pending_visual_transition(wid, None, 1350)
                            rec = {
                                "index": i,
                                "type": t,
                                "ok": True,
                                "matched_text": hit["text"],
                                "x": hit["center_x"],
                                "y": hit["center_y"],
                                "target_pid": eff_pid,
                                "mode": mode_used,
                            }

                        elif t in ("paste", "set_text"):
                            app = _action_app_name(a) or last_app or ""
                            if app:
                                self.security.check_app_allowed(app)
                            txt_val = str(a.get("text", ""))
                            app_pid = self._resolve_app_pid(app) if (app and app != last_app) else last_pid
                            eff_wid_p = int(a["window_id"]) if a.get("window_id") is not None else last_wid
                            custom_hid = is_custom_drawn_hid_app(app, pid=app_pid)
                            if custom_hid and app_pid and int(app_pid) not in raised_pids:
                                unp = self.ax.ensure_window_ready_for_physical_click(app_pid, eff_wid_p, app)
                                if unp and unp.get("window_id"):
                                    eff_wid_p = int(unp["window_id"])
                                    last_wid = eff_wid_p
                                raised_pids.add(int(app_pid))
                            elif custom_hid and app_pid:
                                self.input._ensure_pid_frontmost(app_pid)
                            self.hud.update_window_step(
                                step_label="正在粘贴" if custom_hid else "正在输入文本",
                                window_id=eff_wid_p,
                            )
                            sig_before_p = self.vision.capture_window_frame_signature(eff_wid_p) if (not custom_hid and eff_wid_p and txt_val.strip()) else None
                            mode_used = self.smart_input_text(
                                txt_val,
                                app_name=app,
                                target_title=str(a.get("target_title", "")),
                                target_pid=app_pid,
                                humanize=act_humanize,
                                force_hid_clipboard=True if custom_hid else None,
                            )
                            auto_escalated_p = False
                            frame_ratio_p = -1.0
                            if sig_before_p is not None and eff_wid_p:
                                time.sleep(0.055)
                                sig_after_p = self.vision.capture_window_frame_signature(eff_wid_p)
                                frame_ratio_p = compute_frame_signature_change_ratio(sig_before_p, sig_after_p)
                                if 0.0 <= frame_ratio_p < 0.0005 and mode_used in (
                                    "unicode_pid_background_silent",
                                    "clipboard_paste_pid_background_restored",
                                    "ax_value_background_silent",
                                    "ax_focused_direct_fast",
                                ):
                                    self.hud.update_window_step(step_label="后台输入零变化 → 自动切换前台剪贴板重试", window_id=eff_wid_p)
                                    if app_pid:
                                        self.ax.ensure_window_ready_for_physical_click(app_pid, eff_wid_p, app)
                                        raised_pids.add(int(app_pid))
                                    mode_used = self.input.paste_text_with_restore(
                                        txt_val,
                                        target_pid=app_pid,
                                        humanize=act_humanize,
                                        force_hid_clipboard=True,
                                    )
                                    auto_escalated_p = True
                                    custom_hid = True
                            ocr_verified: bool | None = None
                            if custom_hid and app_pid and mode_used == "custom_drawn_hid_clipboard_paste_restored" and bool(a.get("verify_ocr", True)) and txt_val.strip():
                                time.sleep(0.065)
                                did_ocr, found_txt = self._verify_text_present_via_window_ocr(txt_val, eff_wid_p, app_pid, app)
                                if did_ocr and (not found_txt):
                                    self.hud.update_window_step(step_label="未检出文本 → 重试剪贴板粘贴", window_id=eff_wid_p)
                                    time.sleep(0.055)
                                    mode_used = self.input.paste_text_with_restore(
                                        txt_val,
                                        target_pid=app_pid,
                                        humanize=act_humanize,
                                        force_hid_clipboard=True,
                                    )
                                    time.sleep(0.085)
                                    did_ocr, found_txt = self._verify_text_present_via_window_ocr(txt_val, eff_wid_p, app_pid, app)
                                if did_ocr:
                                    ocr_verified = found_txt
                                    if not found_txt:
                                        self.hud.update_window_step(step_label="粘贴未命中输入框（需先点击聚焦）", window_id=eff_wid_p)
                                        raise RuntimeError(
                                            f"自绘客户端 ({app}) 剪贴板粘贴后经本地 Retina OCR 核验未见 {txt_val!r} 写入（输入框尚未获得焦点，已拦截假成功；请先点击搜索框/输入框坐标或 click_text 点中『搜索』后再粘贴）"
                                        )
                                    self.hud.update_window_step(step_label="OCR 核验通过", window_id=eff_wid_p)
                            if bool(a.get("submit") or a.get("press_enter")):
                                sig_pre_sub = self.vision.capture_window_frame_signature(eff_wid_p) if eff_wid_p else None
                                self.input.hotkey(["return"], pid=(None if custom_hid else app_pid), humanize=act_humanize)
                                self._record_pending_visual_transition(eff_wid_p, sig_pre_sub, 1350)
                            rec = {"index": i, "type": t, "ok": True, "mode": mode_used, "target_pid": app_pid}
                            if ocr_verified is not None:
                                rec["verified_by_ocr"] = ocr_verified
                            if frame_ratio_p >= 0.0:
                                rec["frame_change_ratio"] = round(frame_ratio_p, 4)
                            if auto_escalated_p:
                                rec["auto_escalated_foreground"] = True

                        elif t == "paste_file":
                            if self.file_resolver is None:
                                raise RuntimeError("未绑定沙盒文件路径解析器")
                            app = _action_app_name(a) or last_app or ""
                            if app:
                                self.security.check_app_allowed(app)
                            app_pid = self._resolve_app_pid(app) if (app and app != last_app) else last_pid
                            fpath = self.file_resolver(str(a.get("root", "workspace")), str(a.get("rel_path", "")))
                            if not fpath.is_file():
                                raise FileNotFoundError(f"沙盒文件不存在：{fpath}")
                            mode_used = self.input.paste_file_with_restore(fpath, target_pid=app_pid)
                            self.vision.invalidate_ocr_cache()
                            rec = {"index": i, "type": t, "ok": True, "path": str(fpath), "mode": mode_used, "target_pid": app_pid}

                        elif t == "hotkey":
                            app_q = _action_app_name(a) or last_app or ""
                            eff_pid = self._resolve_app_pid(app_q) if _action_app_name(a) else last_pid
                            keys_list = list(a.get("keys", []))
                            canon_hk = canonicalize_hotkey_tokens(keys_list)
                            is_nav_key = any(k in ("pagedown", "pageup", "home", "end", "up", "down") for k in canon_hk)
                            custom_hid = is_custom_drawn_hid_app(app_q, pid=eff_pid)
                            sig_pre_hk = self.vision.capture_window_frame_signature(last_wid) if last_wid else None
                            if (custom_hid or (is_nav_key and self.presence.is_visual_exclusive_active())) and eff_pid:
                                if int(eff_pid) not in raised_pids:
                                    unp = self.ax.ensure_window_ready_for_physical_click(eff_pid, last_wid, app_q)
                                    if unp and unp.get("window_id"):
                                        last_wid = int(unp["window_id"])
                                    raised_pids.add(int(eff_pid))
                                else:
                                    self.input._ensure_pid_frontmost(eff_pid)
                                time.sleep(0.025)
                                directed_pid = None
                            else:
                                directed_pid = eff_pid if (eff_pid and not force_fg) else None
                            self.input.hotkey(keys_list, pid=directed_pid, humanize=act_humanize)
                            if custom_hid and any(k in ("f", "k") for k in canon_hk):
                                time.sleep(0.090)
                            async_budget = action_triggers_async_render({"type": "hotkey", "keys": canon_hk})
                            if async_budget > 0:
                                self._record_pending_visual_transition(last_wid, sig_pre_hk, async_budget)
                            self.vision.invalidate_ocr_cache()
                            rec = {
                                "index": i,
                                "type": t,
                                "ok": True,
                                "keys": canon_hk or keys_list,
                                "directed_pid": directed_pid,
                                "mode": "custom_drawn_foreground_hid" if custom_hid else ("pid_background_directed" if directed_pid else "foreground_hid"),
                            }

                        elif t == "move":
                            snap_ref_id = str(a.get("snapshot_id", ""))
                            if "img_x" in a or "img_y" in a or a.get("from_screenshot"):
                                mx, my = self.vision.map_screenshot_pixel_to_logical(
                                    float(a.get("img_x", a.get("x", 0))),
                                    float(a.get("img_y", a.get("y", 0))),
                                    snapshot_id=snap_ref_id,
                                    session_id=eff_sid,
                                )
                            elif "rel_x" in a or "rel_y" in a:
                                if not last_win:
                                    raise ValueError("使用 rel_x/rel_y 需先执行 activate 定位应用窗口")
                                mx = last_win[0] + float(a.get("rel_x", 0))
                                my = last_win[1] + float(a.get("rel_y", 0))
                            else:
                                mx, my = float(a.get("x", 0)), float(a.get("y", 0))
                            self.input.move(mx, my, hud=self.hud)
                            rec = {"index": i, "type": t, "ok": True, "x": mx, "y": my}

                        elif t == "scroll":
                            app_s = _action_app_name(a) or last_app or ""
                            if app_s:
                                self.security.check_app_allowed(app_s)
                            pid_s = self._resolve_app_pid(app_s) if (app_s and app_s != last_app) else last_pid
                            wid_s = int(a["window_id"]) if a.get("window_id") is not None else None
                            win_bounds_s = None
                            if wid_s is not None and hasattr(self.ax, "get_single_window_bounds"):
                                wb = self.ax.get_single_window_bounds(wid_s)
                                if wb:
                                    win_bounds_s = (int(wb["x"]), int(wb["y"]), int(wb["width"]), int(wb["height"]))
                            if win_bounds_s is None and pid_s:
                                # 优先命中目标进程当前处于最前层的可见子窗（如微信独立弹出的『搜一搜』窗口）
                                try:
                                    for vw in self.ax.list_visible_windows(preserve_z_order=True) or []:
                                        if int(vw.get("pid", -1)) == int(pid_s) and int(vw.get("width", 0)) >= 240 and int(vw.get("height", 0)) >= 200:
                                            wid_s = int(vw["window_id"]) if vw.get("window_id") else wid_s
                                            win_bounds_s = (int(vw["x"]), int(vw["y"]), int(vw["width"]), int(vw["height"]))
                                            break
                                except Exception:
                                    pass
                            if wid_s is None:
                                wid_s = last_wid
                            if win_bounds_s is None:
                                win_bounds_s = last_win

                            snap_ref_id = str(a.get("snapshot_id", ""))
                            at_xy = None
                            if "img_x" in a or "img_y" in a or a.get("from_screenshot"):
                                at_xy = self.vision.map_screenshot_pixel_to_logical(
                                    float(a.get("img_x", a.get("x", 0))),
                                    float(a.get("img_y", a.get("y", 0))),
                                    snapshot_id=snap_ref_id,
                                    session_id=eff_sid,
                                )
                            elif "x" in a and "y" in a:
                                at_xy = (float(a["x"]), float(a["y"]))
                            elif ("rel_x" in a or "rel_y" in a) and win_bounds_s:
                                at_xy = (win_bounds_s[0] + float(a.get("rel_x", 0)), win_bounds_s[1] + float(a.get("rel_y", 0)))
                            elif win_bounds_s:
                                # 悬停在窗口正文区（水平 52%、垂直 56%），避开顶部固定搜索栏与左侧边栏
                                at_xy = (
                                    round(win_bounds_s[0] + win_bounds_s[2] * 0.52, 1),
                                    round(win_bounds_s[1] + win_bounds_s[3] * 0.56, 1),
                                )

                            custom_hid_s = is_custom_drawn_hid_app(app_s, pid=pid_s)
                            if custom_hid_s and pid_s and int(pid_s) not in raised_pids:
                                unp_s = self.ax.ensure_window_ready_for_physical_click(pid_s, wid_s, app_s)
                                if unp_s and unp_s.get("window_id"):
                                    wid_s = int(unp_s["window_id"])
                                    win_bounds_s = (int(unp_s["x"]), int(unp_s["y"]), int(unp_s["width"]), int(unp_s["height"]))
                                    if "x" not in a and "img_x" not in a and "rel_x" not in a:
                                        at_xy = (
                                            round(win_bounds_s[0] + win_bounds_s[2] * 0.52, 1),
                                            round(win_bounds_s[1] + win_bounds_s[3] * 0.56, 1),
                                        )
                                raised_pids.add(int(pid_s))

                            dy_px, dx_px = resolve_scroll_pixel_deltas(a)
                            sig_pre_s = self.vision.capture_window_frame_signature(wid_s) if wid_s else None
                            sc_meta = self.input.scroll(
                                int(a.get("amount", 0)),
                                at_xy=at_xy,
                                hud=self.hud,
                                dy_px=dy_px,
                                dx_px=dx_px,
                                target_pid=pid_s,
                                force_foreground=bool(force_fg or custom_hid_s),
                            )
                            sc_ratio = -1.0
                            if sig_pre_s is not None and wid_s:
                                time.sleep(0.045)
                                sig_post_s = self.vision.capture_window_frame_signature(wid_s)
                                sc_ratio = compute_frame_signature_change_ratio(sig_pre_s, sig_post_s)
                            self._record_pending_visual_transition(wid_s, sig_pre_s, 420, already_changed=(sc_ratio >= 0.015))
                            self.vision.invalidate_ocr_cache()
                            rec = {
                                "index": i,
                                "type": t,
                                "ok": True,
                                "dy_px": dy_px,
                                "dx_px": dx_px,
                                "ticks": sc_meta.get("ticks", 0) if isinstance(sc_meta, dict) else 0,
                                **({"x": at_xy[0], "y": at_xy[1]} if at_xy else {}),
                                **({"window_id": wid_s} if wid_s else {}),
                                **({"frame_change_ratio": round(sc_ratio, 4)} if sc_ratio >= 0.0 else {}),
                            }

                        elif t == "wait_for_change":
                            wid_w = int(a["window_id"]) if a.get("window_id") is not None else last_wid
                            timeout_ms_w = int(max(60, min(8000, float(a.get("timeout_ms", a.get("ms", 1400))))))
                            st_res = wait_for_window_visual_settle(
                                lambda _w=wid_w: self.vision.capture_window_frame_signature(_w),
                                baseline_sig=None,
                                max_wait_ms=timeout_ms_w,
                            )
                            self._pending_visual_transition = None
                            self.vision.invalidate_ocr_cache()
                            rec = {"index": i, "type": t, "ok": True, **st_res}

                        elif t == "wait_for_ui":
                            app = _action_app_name(a) or last_app or ""
                            title = str(a.get("title", ""))
                            timeout_s = max(0.1, float(a.get("timeout_ms", 5000)) / 1000.0)
                            deadline = time.monotonic() + timeout_s
                            found = None
                            while time.monotonic() < deadline:
                                found = self.ax.find_ui_element(app, title)
                                if found is not None:
                                    break
                                time.sleep(0.035)
                            if found is None:
                                raise TimeoutError(f"等待控件 {title!r} 超时（>{timeout_s:.1f}s）")
                            rec = {"index": i, "type": t, "ok": True, "title": found["title"], "x": found.get("center_x"), "y": found.get("center_y")}

                        elif t in ("mouse_down", "mouse_up"):
                            if "x" in a and "y" in a:
                                mx, my = float(a["x"]), float(a["y"])
                            else:
                                raise ValueError(f"{t} 需提供 x, y 坐标")
                            m_mode = self.input.mouse_button(
                                mx,
                                my,
                                down=(t == "mouse_down"),
                                button=str(a.get("button", "left")),
                                hud=self.hud,
                                target_pid=last_pid,
                            )
                            rec = {"index": i, "type": t, "ok": True, "x": mx, "y": my, "mode": m_mode}

                        elif t == "wait_ms":
                            time.sleep(max(0.0, min(30.0, float(a.get("ms", 0)) / 1000.0)))
                            rec = {"index": i, "type": t, "ok": True}

                        else:
                            rec = {"index": i, "type": t, "ok": False, "error": f"未知动作类型 {t!r}"}

                        if i == 0 and lease_waited_ms >= 1.0:
                            rec["focus_lease_waited_ms"] = lease_waited_ms
                        if resumed_after_pause:
                            rec["resumed_after_human_pause"] = True
                        results.append(rec)
                    except HumanYieldInterrupt as ye:
                        results.append(
                            {
                                "index": i,
                                "type": t,
                                "ok": False,
                                "yielded_to_human": True,
                                "remaining_steps": len(actions) - i,
                                "error": str(ye),
                            }
                        )
                        break
                    except Exception as e:
                        should_stop = isinstance(e, SecurityViolationError) or bool(a.get("stop_on_error", True))
                        err_entry: dict[str, Any] = {"index": i, "type": t, "ok": False, "error": str(e)}
                        if should_stop:
                            err_entry["aborted_remaining_steps"] = len(actions) - i - 1
                        results.append(err_entry)
                        if should_stop:
                            break
                if isinstance(last_wid, int) and last_wid > 0:
                    self.hud.lock_window(
                        window_id=last_wid,
                        pid=last_pid if isinstance(last_pid, int) else None,
                        app=str(last_app or first_action_app or ""),
                        bounds=last_win if isinstance(last_win, (list, tuple)) else None,
                        step_label="AI 正在控制 · 窗口保护中",
                        presence=self.presence,
                    )
                if (
                    saved_user_front_pid
                    and raised_pids
                    and int(saved_user_front_pid) not in raised_pids
                    and not any(a.get("force_foreground") for a in actions)
                    and not self.presence.is_visual_exclusive_active()
                ):
                    self._pending_restore_front_pid = int(saved_user_front_pid)
                    if restore_focus_on_exit:
                        self.restore_pending_borrowed_focus()
        return results

    def coordinate_user_handoff(
        self,
        message: str,
        timeout_sec: int = 65,
        resume_when_url_not_contains: str = "",
        auto_resume_after_input: bool = True,
        url_probe_fn: Callable[[], str] | None = None,
        secure_input_fn: Callable[[], bool] | None = None,
        poll_interval_sec: float = 0.06,
    ) -> dict[str, Any]:
        return run_user_handoff_sentinel(
            self.presence,
            self.hud,
            message,
            timeout_sec=timeout_sec,
            resume_when_url_not_contains=resume_when_url_not_contains,
            auto_resume_after_input=auto_resume_after_input,
            url_probe_fn=url_probe_fn,
            secure_input_fn=secure_input_fn,
            poll_interval_sec=poll_interval_sec,
            dialog_fn=lambda msg, t_sec: self.request_user_handoff_dialog(msg, timeout_sec=t_sec),
        )

    @staticmethod
    def request_user_handoff_dialog(message: str, timeout_sec: int = 75) -> dict[str, Any]:
        return request_user_handoff_dialog_macos(message, timeout_sec=timeout_sec, run_fn=subprocess.run)
