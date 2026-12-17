"""14 个核心 MCP 工具声明、统一会话命名空间绑定、人机共存参数原子校验与双块视觉输出注册模块。"""

from __future__ import annotations
import contextlib
from .macos import build_ocr_text_digest

import hashlib
import inspect
import io
import secrets
import sys
import time
from functools import wraps
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image as PILImage

from . import __version__
from .fast_json import fast_dumps
from .macos import FAIL_CLOSED_GROUNDING_CONTRACT
from .macos.action_norm import should_hold_sticky_global_exclusive
from .pipeline import format_pipeline_output
from .presence import ExecutionMode, HumanYieldInterrupt
from .security import SecurityViolationError
from .session_mux import bind_session_id, resolve_effective_session_id


def register_mcp_tools(
    self: Any,
    *,
    Image: Any,
    _tool_kw: Any,
    _RO_LOCAL: Any,
    _RO_BROWSER: Any,
    _ACT_LOCAL: Any,
    _ACT_HYBRID: Any,
    _use_native_browser_overlay_panel: Any,
) -> None:
    mcp = self.mcp

    def _clear_browser_takeover_quietly() -> None:
        if hasattr(self.browser, "set_cdp_takeover_state"):
            self.browser.set_cdp_takeover_state(False)
        elif hasattr(self.browser, "_cdp") and hasattr(self.browser._cdp, "set_takeover_state"):
            self.browser._cdp.set_takeover_state(False)

    def guarded(fn):
        @wraps(fn)
        def run(*args, **kwargs):
            started = False
            try:
                if self.presence.auto_clear_expired_stopped_pause(hud=self.hud):
                    _clear_browser_takeover_quietly()
                if fn.__name__ == "mac_fast_action" and bool(kwargs.get("resume_if_paused")) and (
                    self.presence.is_manual_paused() or self.presence.is_window_takeover_active()
                ):
                    allow_remote_res = (self.config.transport == "stdio") or bool(getattr(self.config, "allow_remote_resume", False))
                    can_res, res_reason = self.presence.can_remote_resume(allow_override=allow_remote_res)
                    if not can_res:
                        self.presence.mark_remote_resume_requested(hud=self.hud)
                        return fast_dumps({
                            "ok": False,
                            "blocked": True,
                            "resume_requested": True,
                            "may_have_executed": False,
                            "error": res_reason,
                        })
                    self.presence.set_manual_pause(False, hud=self.hud, source="remote")
                    _clear_browser_takeover_quietly()
                with self.presence.task_scope():
                    self.presence.require_available()
                    started = True
                    result = fn(*args, **kwargs)
                    if fn.__name__ != "request_user_handoff":
                        self.presence.require_available()
                    return result
            except HumanYieldInterrupt as exc:
                return fast_dumps({
                    "ok": False, "error": str(exc), "blocked": True,
                    "may_have_executed": started,
                    "hint": "恢复后先核对当前状态，避免重复执行。" if started else "等待用户恢复。",
                })
        return run

    @mcp.tool(**_tool_kw("Runtime & Presence Status", _ACT_LOCAL))
    def get_runtime_and_presence_status(
        set_mode: str = "",
        set_human_jitter: bool | None = None,
        set_hud: bool | None = None,
        set_visual_exclusive: bool | None = None,
        release_control: bool = False,
        keep_target_frontmost: bool = False,
        restore_previous_app: bool = True,
        resume: bool = False,
        new_task: bool = False,
        task_space: str = "",
    ) -> str:
        """查看或动态切换人机共存模式、前台任务自动独占接管开关（set_visual_exclusive）、显式解除暂停恢复工作（resume=true，仅在用户明确要求继续时传入）或完工立即释放当前会话控制权（release_control=true）。并发时每项任务首次传 new_task=true，后续一直复用返回的 task_space。"""
        if self.presence.auto_clear_expired_stopped_pause(hud=self.hud, force_new_task=bool(new_task)):
            _clear_browser_takeover_quietly()
        base_transport_sid = resolve_effective_session_id("")
        allocated_space = ("job_" + secrets.token_hex(8)) if new_task else ""
        eff_sid = resolve_effective_session_id(allocated_space or task_space)
        self.multi_agent.touch_session(
            eff_sid,
            tool_name="get_runtime_and_presence_status",
            parent_session_id=(base_transport_sid if (new_task and base_transport_sid != eff_sid) else ""),
        )

        sm = set_mode.strip().lower() if set_mode else ""
        valid_modes = {"", "auto", "window_exclusive", "global_exclusive", ExecutionMode.COOP_BACKGROUND, ExecutionMode.EXCLUSIVE_FOREGROUND}
        if sm not in valid_modes:
            return fast_dumps({
                "ok": False,
                "error": "set_mode 仅支持 'auto' | 'window_exclusive' | 'global_exclusive' | 'coop_background' | 'exclusive_foreground'",
            })

        wants_setting_mutation = bool(
            sm
            or set_hud is not None
            or set_human_jitter is not None
            or set_visual_exclusive is not None
            or keep_target_frontmost
            or (not restore_previous_app and not release_control)
        )
        if resume or wants_setting_mutation:
            try:
                self.security.check_mutation_allowed("runtime settings")
            except SecurityViolationError as exc:
                return fast_dumps({"ok": False, "error": str(exc)})

        if wants_setting_mutation:
            if self.config.transport == "http" and not self.config.allow_remote_controls and (
                set_hud is False or sm in (ExecutionMode.EXCLUSIVE_FOREGROUND, "global_exclusive")
            ):
                return fast_dumps({"ok": False, "error": "隐藏 HUD 和强制全局独占需要本机启用 MCP_ALLOW_REMOTE_CONTROLS"})
            if set_hud is False and self.presence.is_full_input_lock_active():
                return fast_dumps({"ok": False, "error": "请先交还控制再隐藏 HUD"})

        if resume:
            allow_remote_res = (self.config.transport == "stdio") or bool(getattr(self.config, "allow_remote_resume", False))
            can_res, res_reason = self.presence.can_remote_resume(allow_override=allow_remote_res)
            if not can_res:
                self.presence.mark_remote_resume_requested(hud=self.hud)
                return fast_dumps({
                    "ok": False,
                    "blocked": True,
                    "resume_requested": True,
                    "pause_source": self.presence.manual_pause_source(),
                    "manual_paused": self.presence.is_manual_paused(),
                    "window_takeover_active": self.presence.is_window_takeover_active(),
                    "error": res_reason,
                })
            if self.presence.is_privacy_shield_active():
                return fast_dumps({
                    "ok": False,
                    "blocked": True,
                    "error": "人机接力隐私护盾生效中，等待本机用户完成操作",
                })
        elif wants_setting_mutation:
            try:
                self.presence.require_available()
            except HumanYieldInterrupt as exc:
                return fast_dumps({"ok": False, "blocked": True, "error": str(exc)})

        # All validations passed — apply state mutations atomically
        if resume:
            self.presence.set_manual_pause(False, hud=self.hud, source="remote")
            if hasattr(self.browser, "set_cdp_takeover_state"):
                self.browser.set_cdp_takeover_state(False)
            elif hasattr(self.browser, "_cdp") and hasattr(self.browser._cdp, "set_takeover_state"):
                self.browser._cdp.set_takeover_state(False)
        if sm:
            if sm == "auto":
                self.presence.set_forced_mode(None, hud=self.hud)
            elif sm in (ExecutionMode.COOP_BACKGROUND, "window_exclusive"):
                self.presence.set_forced_mode(ExecutionMode.COOP_BACKGROUND, hud=self.hud)
            elif sm in (ExecutionMode.EXCLUSIVE_FOREGROUND, "global_exclusive"):
                self.presence.set_forced_mode(ExecutionMode.EXCLUSIVE_FOREGROUND, hud=self.hud)
        if set_human_jitter is not None:
            self.gui.human_jitter = bool(set_human_jitter)
        if set_hud is not None:
            self.hud.set_enabled(bool(set_hud))
            if hasattr(self.browser, "set_cdp_use_native_window_shield"):
                self.browser.set_cdp_use_native_window_shield(
                    bool(self.hud.enabled and sys.platform == "darwin" and _use_native_browser_overlay_panel())
                )
        if set_visual_exclusive is not None:
            self.presence.set_visual_exclusive_auto(bool(set_visual_exclusive))
        if keep_target_frontmost or (not restore_previous_app and not release_control):
            self.presence.set_keep_target_frontmost(True)
        if release_control:
            should_restore = bool(restore_previous_app) and (not bool(keep_target_frontmost))
            self._release_session_control(eff_sid, should_restore=should_restore)

        return fast_dumps(
            {
                "version": __version__,
                "session_id": resolve_effective_session_id(task_space),
                "task_space": allocated_space or eff_sid,
                "public_url": self.config.public_url,
                "tunnel_provider": self.config.tunnel_provider,
                "manual_paused": self.presence.is_manual_paused(),
                "pause_source": self.presence.manual_pause_source(),
                "remote_resume_requested": self.presence.is_remote_resume_requested(),
                "idle_sleep_prevented": self.presence.is_idle_sleep_prevented(),
                "presence": self.presence.status_snapshot(),
                "focus_lease": self.gui.focus_lease.status_snapshot(),
                "multi_agent": self.multi_agent.status_snapshot(eff_sid),
                "permissions": self.gui.check_permissions_status(),
                "hud": {
                    "enabled": self.hud.enabled,
                    "state": self.hud.last_payload.get("state", "hidden"),
                    "aura_mode": self.hud.last_payload.get("aura_mode", "exited"),
                    "browser_embedded_in_window": not bool(getattr(self.browser._cdp, "use_native_window_shield", False)),
                    "locked_windows": self.hud.locked_windows,
                    "parallel_tasks": self.hud.last_payload.get("parallel_tasks", 0),
                    "worker_respawn_count": self.hud.worker_respawn_count,
                },
                "image_format": self.config.image_format,
                "human_jitter": self.gui.human_jitter,
                "security_profile": self.security.profile,
                "privacy_redact": self.security.privacy_redact,
                "terminal": {
                    "enabled": bool(getattr(self.config, "allow_terminal", True)) and self.security.profile != "readonly",
                    "roots": sorted(getattr(self.config, "terminal_roots", {"workspace"}) or {"workspace"}),
                    "gui_app_allowed": bool(getattr(self.config, "allow_terminal_app", False)),
                },
                "browser": self.browser.capabilities_status(),
                "builtin_fast_macros": [m["name"] for m in self.pipeline.list_macros() if m.get("builtin")],
                "pro_app_skills_available": [s["skill"] for s in self.app_bridge.list_skills()["skills"]],
                "available_file_roots": list(self.config.browse_roots.keys()),
            },
            indent=True,
        )

    @mcp.tool(**_tool_kw("List Mac Windows & UI Elements", _RO_LOCAL))
    @guarded
    def list_mac_windows_and_ui(app_name: str = "", auto_ocr_fallback: bool = True, task_space: str = "") -> str:
        """极速列出当前可见窗口（按从前到后 Z-Order 排序）；指定 app_name 时批量读取无障碍控件坐标，若遇到无 AX 节点的自绘软件自动回退运行本地 Vision OCR。"""
        eff_sid = resolve_effective_session_id(task_space)
        try:
            with self.multi_agent.begin_tool_call(eff_sid, "list_mac_windows_and_ui", target_app=app_name), bind_session_id(eff_sid):
                wins = self.gui.list_visible_windows(preserve_z_order=True)
                res: dict[str, Any] = {"mode": str(self.presence.current_mode()), "count": len(wins), "windows": wins}
                if self.presence.is_visual_exclusive_active():
                    self.presence.extend_visual_exclusive_if_active(
                        app_name=app_name,
                        lease_sec=max(20.0, float(getattr(self.config, "sticky_exclusive_sec", 35.0))),
                    )
                if app_name:
                    ui_data = self.gui.collect_ui_with_ocr_fallback(app_name, auto_ocr_fallback=auto_ocr_fallback)
                    res["ui"] = ui_data
                    u_pid = ui_data.get("pid")
                    if u_pid:
                        w_det = self.gui.ax.get_app_primary_window(int(u_pid), include_offscreen=False)
                        if w_det and w_det.get("window_id"):
                            wid_i = int(w_det["window_id"])
                            self.hud.lock_window(
                                window_id=wid_i,
                                pid=int(u_pid),
                                app=str(w_det.get("app") or app_name),
                                bounds=(w_det["x"], w_det["y"], w_det["width"], w_det["height"]),
                                step_label="正在读取界面元素",
                                presence=self.presence,
                                session_id=eff_sid,
                            )
                            self.multi_agent.touch_session(eff_sid, window_id=wid_i)
            self.audit.record("list_mac_windows_and_ui", str(self.presence.current_mode()), True, {"app_name": app_name, "session_id": eff_sid})
            return fast_dumps(res, indent=True)
        except Exception as e:
            self.audit.record("list_mac_windows_and_ui", str(self.presence.current_mode()), False, {"app_name": app_name}, str(e))
            return fast_dumps({"error": str(e)})

    @mcp.tool(**_tool_kw("Look at Mac Screen / OCR", _RO_LOCAL))
    @guarded
    def look_at_mac_screen(
        window_id: int | None = None,
        region: list[int] | None = None,
        focus_point: list[float] | None = None,
        zoom: float = 2.5,
        quality: int = 72,
        diff_only: bool = False,
        annotate_ui: bool = False,
        annotate_app: str = "",
        include_ocr: bool = True,
        detail_ocr: bool = False,
        all_displays: bool = False,
        max_dimension: int | None = None,
        allow_fullscreen_fallback: bool = False,
        task_space: str = "",
    ):
        """纯内存极速截图（默认高兼容 JPEG + 零 PNG 编码紧凑离线 OCR + 16 槽环形 `snapshot_id` 防多对话并发插队）。"""
        eff_sid = resolve_effective_session_id(task_space)
        audit_params = {
            "window_id": window_id,
            "focus_point": focus_point,
            "diff_only": diff_only,
            "annotate_ui": annotate_ui,
            "include_ocr": include_ocr,
            "detail_ocr": detail_ocr,
            "all_displays": all_displays,
            "session_id": eff_sid,
        }
        try:
            with self.multi_agent.begin_tool_call(eff_sid, "look_at_mac_screen", target_app=annotate_app), bind_session_id(eff_sid):
                reg_tuple = tuple(region[:4]) if (region and len(region) >= 4) else None
                fp_tuple = (float(focus_point[0]), float(focus_point[1])) if (focus_point and len(focus_point) >= 2) else None
                w_app = ""
                if window_id is not None and int(window_id) > 0:
                    w_pid, w_app = self.gui.ax.get_window_owner_info(int(window_id))
                    if w_pid or w_app:
                        if hasattr(self.gui, "vision") and hasattr(self.gui.ax, "get_single_window_bounds"):
                            w_det_b = self.gui.ax.get_single_window_bounds(int(window_id))
                            if w_det_b and w_det_b.get("width", 0) > 0 and w_det_b.get("height", 0) > 0:
                                with self.gui.vision._state_lock:
                                    self.gui.vision._known_window_meta[int(window_id)] = (
                                        (int(w_det_b["x"]), int(w_det_b["y"]), int(w_det_b["width"]), int(w_det_b["height"])),
                                        str(w_app or w_det_b.get("app") or ""),
                                    )
                        self.hud.lock_window(
                            window_id=int(window_id),
                            pid=w_pid,
                            app=w_app,
                            step_label="正在视觉分析窗口",
                            presence=self.presence,
                            session_id=eff_sid,
                        )
                        self.multi_agent.touch_session(eff_sid, target_app=w_app, window_id=int(window_id))
                if self.presence.is_visual_exclusive_active():
                    self.presence.extend_visual_exclusive_if_active(
                        app_name=w_app or annotate_app or "",
                        lease_sec=max(20.0, float(getattr(self.config, "sticky_exclusive_sec", 35.0))),
                    )
                if hasattr(self.gui, "settle_pending_visual_transition"):
                    self.gui.settle_pending_visual_transition(window_id=window_id)
                snap = self.gui.capture_for_llm(
                    window_id=window_id,
                    region=reg_tuple,
                    focus_point=fp_tuple,
                    zoom=zoom,
                    quality=quality,
                    diff_only=diff_only,
                    annotate_ui=annotate_ui,
                    annotate_app=annotate_app,
                    include_ocr=include_ocr,
                    detail_ocr=detail_ocr,
                    all_displays=all_displays,
                    max_dimension=max_dimension,
                    session_id=eff_sid,
                    allow_fullscreen_fallback=bool(allow_fullscreen_fallback),
                )
            self.audit.record("look_at_mac_screen", str(self.presence.current_mode()), True, audit_params)
            if snap.get("unchanged") or snap.get("window_closed") or "image_bytes" not in snap:
                return fast_dumps(snap, indent=True)

            meta = {k: v for k, v in snap.items() if k != "image_bytes"}
            return [fast_dumps(meta, indent=True), Image(data=snap["image_bytes"], format=snap["format"])]
        except Exception as e:
            self.audit.record("look_at_mac_screen", str(self.presence.current_mode()), False, audit_params, str(e))
            return fast_dumps({"ok": False, "error": str(e)})

    @mcp.tool(**_tool_kw("Trigger App Menu Bar", _ACT_LOCAL))
    @guarded
    def trigger_app_menu(app_name: str, menu_path: list[str] | None = None, task_space: str = "") -> str:
        """顶栏菜单树 5ms 后台语义穿透（不抢鼠标）：不传 menu_path 列出完整二级菜单树与快捷键；传入如 `["滤镜", "模糊", "高斯模糊"]` 直接后台触发功能。"""
        eff_sid = resolve_effective_session_id(task_space)
        try:
            with self.multi_agent.begin_tool_call(eff_sid, "trigger_app_menu", target_app=app_name), bind_session_id(eff_sid):
                with self.gui.focus_lease.acquire(eff_sid, hold_after_sec=0), self.gui.lock, self.hud.activity_scope(app_name, lambda: self.presence.current_mode() == ExecutionMode.EXCLUSIVE_FOREGROUND, session_id=eff_sid):
                    self.presence.require_available()
                    det_m = self.gui.ax.locate_app_window_detail(app_name, force_foreground=False)
                    if det_m.get("window_id"):
                        wid_i = int(det_m["window_id"])
                        self.hud.lock_window(
                            window_id=wid_i,
                            pid=det_m.get("pid"),
                            app=str(det_m.get("app") or app_name),
                            bounds=det_m.get("bounds"),
                            step_label="菜单操作中",
                            presence=self.presence,
                            session_id=eff_sid,
                        )
                        self.multi_agent.touch_session(eff_sid, window_id=wid_i)
                    res = self.gui.inspect_or_trigger_menu(app_name=app_name, menu_path=menu_path)
            self.audit.record("trigger_app_menu", str(self.presence.current_mode()), bool(res.get("ok")), {"app_name": app_name, "menu_path": menu_path or []})
            return fast_dumps(res, indent=True)
        except Exception as e:
            self.audit.record("trigger_app_menu", str(self.presence.current_mode()), False, {"app_name": app_name}, str(e))
            return fast_dumps({"ok": False, "error": str(e)})

    @mcp.tool(**_tool_kw("Pro App JXA & Skill Bridge", _ACT_LOCAL))
    @guarded
    def pro_app_bridge(
        operation: str = "list_skills",
        app_name: str = "",
        skill_name: str = "",
        script: str = "",
        language: str = "jxa",
        timeout_sec: int = 45,
        task_space: str = "",
    ) -> str:
        """微内核专业软件高速桥接器（operation 支持 'list_skills' | 'get_skill' | 'inspect_sdef' | 'run_script'，受词法级沙盒保护禁止 doShellScript 与拼接逃逸）。"""
        op = (operation or "").strip().lower()
        eff_sid = resolve_effective_session_id(task_space)
        try:
            with self.multi_agent.begin_tool_call(eff_sid, f"pro_app_bridge:{op}", target_app=app_name), bind_session_id(eff_sid):
                if op == "list_skills":
                    return fast_dumps(self.app_bridge.list_skills(), indent=True)
                if op == "get_skill":
                    res = self.app_bridge.get_skill(skill_name or app_name)
                    self.audit.record("pro_app_bridge:get_skill", "background_io", "error" not in res, {"query": skill_name or app_name})
                    return fast_dumps(res, indent=True)
                if op == "inspect_sdef":
                    res = self.app_bridge.inspect_app_sdef(app_name)
                    self.audit.record("pro_app_bridge:inspect_sdef", "background_io", "error" not in res, {"app_name": app_name})
                    return fast_dumps(res, indent=True)
                if op == "run_script":
                    with self.presence.prevent_idle_sleep_scope():
                        with self.gui.focus_lease.acquire(eff_sid, hold_after_sec=0), self.gui.lock, self.hud.activity_scope(app_name or "脚本", lambda: self.presence.current_mode() == ExecutionMode.EXCLUSIVE_FOREGROUND, session_id=eff_sid):
                            self.presence.require_available()
                            res = self.app_bridge.run_script(app_name=app_name, script=script, language=language, timeout_sec=timeout_sec)
                    self.audit.record("pro_app_bridge:run_script", "background_ipc", bool(res.get("ok")), {"app_name": app_name, "language": language})
                    return fast_dumps(res, indent=True)
                return fast_dumps({"error": "operation 仅支持 'list_skills' | 'get_skill' | 'inspect_sdef' | 'run_script'"})
        except Exception as e:
            self.audit.record(f"pro_app_bridge:{op}", "background_ipc", False, {"app_name": app_name}, str(e))
            return fast_dumps({"ok": False, "error": str(e)})

    @mcp.tool(**_tool_kw("Mac Fast Native Actions", _ACT_LOCAL))
    @guarded
    def mac_fast_action(
        actions: list[dict],
        return_screenshot: bool = False,
        diff_screenshot: bool = False,
        include_post_state: bool = True,
        settle_ms: int | None = None,
        keep_exclusive: bool | None = None,
        hold_exclusive_sec: float | None = None,
        task_space: str = "",
        hold_lease_sec: float | None = None,
        release_control: bool = False,
        keep_target_frontmost: bool = False,
        restore_previous_app: bool = True,
        resume_if_paused: bool = False,
    ):
        """人机共存双模式批量 Mac 原生动作（微信/企微等默认跨轮次粘性保持全局独占防闪烁，后续仍需前台独占也可传 keep_exclusive=true，完工传 release_control=true 交还控制）。"""
        eff_sid = resolve_effective_session_id(task_space)
        if resume_if_paused and (self.presence.is_manual_paused() or self.presence.is_window_takeover_active()):
            allow_remote_res = (self.config.transport == "stdio") or bool(getattr(self.config, "allow_remote_resume", False))
            can_res, res_reason = self.presence.can_remote_resume(allow_override=allow_remote_res)
            if not can_res:
                self.presence.mark_remote_resume_requested(hud=self.hud)
                return fast_dumps({
                    "ok": False,
                    "blocked": True,
                    "resume_requested": True,
                    "may_have_executed": False,
                    "error": res_reason,
                })
            self.presence.set_manual_pause(False, hud=self.hud, source="remote")
            if hasattr(self.browser, "set_cdp_takeover_state"):
                self.browser.set_cdp_takeover_state(False)
            elif hasattr(self.browser, "_cdp") and hasattr(self.browser._cdp, "set_takeover_state"):
                self.browser._cdp.set_takeover_state(False)
        first_app = next((str(a.get("app") or a.get("app_name") or "") for a in actions if (a.get("app") or a.get("app_name"))), "")
        last_exec_app = first_app
        stick_excl, stick_sec = False, 0.0
        payload_out: dict[str, Any] = {}
        snap: dict[str, Any] | None = None
        try:
            with self.multi_agent.begin_tool_call(eff_sid, "mac_fast_action", target_app=first_app), self.presence.prevent_idle_sleep_scope():
                with bind_session_id(eff_sid):
                    try:
                        pre_excl, pre_app = (
                            self.gui._batch_needs_visual_exclusive(actions, init_app=first_app)
                            if hasattr(self.gui, "_batch_needs_visual_exclusive")
                            else (False, "")
                        )
                        real_pre_app = (
                            self.gui._resolve_real_hud_app_name(pre_app or first_app)
                            if (pre_excl and hasattr(self.gui, "_resolve_real_hud_app_name"))
                            else ((pre_app or first_app) if pre_excl else "")
                        )
                        if pre_excl and self.presence.is_visual_exclusive_auto_enabled():
                            was_vx = self.presence.is_visual_exclusive_active()
                            saved_pid = (
                                self.gui.ax.get_frontmost_app_pid()
                                if (self.presence.is_user_active() and not was_vx and hasattr(self.gui, "ax"))
                                else None
                            )
                            if self.presence.begin_or_extend_visual_exclusive(
                                app_name=real_pre_app or pre_app or first_app,
                                lease_sec=(float(hold_lease_sec) if hold_lease_sec is not None else 60.0),
                                saved_user_front_pid=saved_pid,
                                session_id=eff_sid,
                            ) and self.hud.enabled:
                                self.hud.show_exclusive(
                                    target=real_pre_app or pre_app or first_app,
                                    subtitle=f"正在操控 {real_pre_app}" if real_pre_app else "正在执行桌面任务",
                                )
                        with self.hud.activity_scope(first_app or pre_app, lambda: self.presence.current_mode() == ExecutionMode.EXCLUSIVE_FOREGROUND, session_id=eff_sid):
                            res = self.gui.execute_actions(
                                actions,
                                session_id=eff_sid,
                                hold_lease_sec=hold_lease_sec,
                                restore_focus_on_exit=(not return_screenshot),
                            )
                        ok = all(r.get("ok", False) for r in res)
                        self.audit.record("mac_fast_action", str(self.presence.current_mode()), ok, {"action_count": len(actions), "session_id": eff_sid})
                        payload_out: dict[str, Any] = {"mode": str(self.presence.current_mode()), "session_id": eff_sid, "actions": res}
                        if return_screenshot and hasattr(self.gui, "settle_pending_visual_transition"):
                            settle_info = self.gui.settle_pending_visual_transition(settle_ms=settle_ms)
                            if settle_info and settle_info.get("waited_ms", 0) > 0:
                                payload_out["render_settle"] = settle_info
                        if include_post_state:
                            payload_out["post_state"] = self.gui.get_post_action_summary()
                        snap = (
                            self.gui.capture_for_llm(diff_only=diff_screenshot, include_ocr=True, session_id=eff_sid)
                            if return_screenshot
                            else None
                        )
                        last_exec_app = next(
                            (str(r.get("app") or "") for r in reversed(res) if r.get("app")),
                            "",
                        ) or (real_pre_app if pre_excl else "") or first_app
                        stick_excl, stick_sec = should_hold_sticky_global_exclusive(
                            last_exec_app,
                            keep_exclusive=keep_exclusive,
                            hold_exclusive_sec=hold_exclusive_sec,
                            default_sticky_sec=float(getattr(self.config, "sticky_exclusive_sec", 35.0)),
                        )
                    finally:
                        should_restore = bool(restore_previous_app) and (not bool(keep_target_frontmost))
                        if not should_restore:
                            self.presence.set_keep_target_frontmost(True)
                            self.gui._pending_restore_front_pid = None
                        if release_control:
                            self._release_session_control(eff_sid, should_restore=should_restore)
                        elif (
                            self.presence.is_visual_exclusive_active()
                            and self.presence.get_forced_mode() != ExecutionMode.EXCLUSIVE_FOREGROUND
                            and stick_excl
                            and stick_sec > 0.0
                        ):
                            self.presence.extend_visual_exclusive_if_active(
                                app_name=last_exec_app,
                                lease_sec=stick_sec,
                            )
                            payload_out["exclusive_hold_sec"] = round(stick_sec, 1)
                            if self.hud.enabled:
                                self.hud.show_exclusive(
                                    target=last_exec_app,
                                    subtitle="独占保持中 · 思考下一步",
                                )
                        elif (
                            self.presence.is_visual_exclusive_active()
                            and self.presence.get_forced_mode() != ExecutionMode.EXCLUSIVE_FOREGROUND
                            and self.presence.is_window_actively_locked_by_agent()
                        ):
                            self.presence.downgrade_visual_exclusive_to_window_lock(hud=self.hud)
                        elif (
                            should_restore
                            and hasattr(self.gui, "restore_pending_borrowed_focus")
                            and not self.presence.is_visual_exclusive_active()
                        ):
                            self.gui.restore_pending_borrowed_focus()
                    payload_out["lock_scope"] = self.presence.active_lock_scope()
                    if not return_screenshot or snap is None:
                        return fast_dumps(payload_out, indent=True)
            if snap.get("unchanged"):
                payload_out["screen_unchanged"] = True
                return fast_dumps(payload_out, indent=True)
            payload_out["screenshot_grounding"] = self._extract_screenshot_grounding_summary(snap)
            return [fast_dumps(payload_out, indent=True), Image(data=snap["image_bytes"], format=snap["format"])]
        except Exception as e:
            self.audit.record("mac_fast_action", str(self.presence.current_mode()), False, {"action_count": len(actions), "session_id": eff_sid}, str(e))
            return fast_dumps({"ok": False, "error": str(e)})

    @mcp.tool(**_tool_kw("Browser Semantic Snapshot & Tabs", _RO_BROWSER))
    @guarded
    def browser_snapshot(
        tab_id: str = "default",
        list_tabs: bool = True,
        switch_to_tab: str = "",
        backend: str = "",
        profile: str = "",
        scope: str = "viewport",
        incremental: bool = False,
        task_space: str = "",
    ) -> str:
        """在后台静默获取浏览器所有标签页列表（open_tabs）及当前会话槽位的语义树（多对话并发时自动隔离 `tab_id` 与 `data-mcp-ref-<sid>` 属性，显式传 `tab_id="shared:xxx"` 可共享标签）。"""
        eff_sid = resolve_effective_session_id(task_space)
        try:
            if self.presence.is_privacy_shield_active():
                raise SecurityViolationError("人机接力隐私护盾生效中：等待用户输入期间已暂停浏览器页面快照")
            if self.presence.is_visual_exclusive_active():
                self.presence.extend_visual_exclusive_if_active()
            with self.multi_agent.begin_tool_call(eff_sid, "browser_snapshot", target_app="浏览器"), bind_session_id(eff_sid):
                pre_b_win = self.browser.resolve_controlled_macos_window(tab_id=tab_id, backend=backend, session_id=eff_sid, profile=profile)
                if pre_b_win and pre_b_win.get("window_id"):
                    self.presence.wait_if_window_taken_over(
                        hud=self.hud,
                        target_label=pre_b_win.get("app", "浏览器"),
                        window_id=int(pre_b_win["window_id"]),
                        max_pause_sec=90.0,
                    )
                sig = inspect.signature(self.browser.snapshot).parameters
                call_kw: dict[str, Any] = {
                    "tab_id": tab_id,
                    "list_tabs": list_tabs,
                    "switch_to_tab": switch_to_tab,
                    "backend": backend,
                }
                if "incremental" in sig:
                    call_kw["incremental"] = incremental
                if "session_id" in sig:
                    call_kw["session_id"] = eff_sid
                if "profile" in sig:
                    call_kw["profile"] = profile
                if "scope" in sig:
                    call_kw["scope"] = scope
                data = self.browser.snapshot(**call_kw)
                b_win = self.browser.resolve_controlled_macos_window(tab_id=tab_id, backend=backend, session_id=eff_sid, profile=profile)
                if b_win and b_win.get("window_id"):
                    wid_i = int(b_win["window_id"])
                    self.hud.lock_window(
                        window_id=wid_i,
                        pid=b_win.get("pid"),
                        app=b_win.get("app", "浏览器"),
                        bounds=b_win.get("bounds"),
                        step_label="正在浏览网页",
                        hold_lease_sec=45.0,
                        presence=self.presence,
                        in_page_shield=bool(b_win.get("in_page_shield", False)),
                        session_id=eff_sid,
                    )
                    self.multi_agent.touch_session(eff_sid, target_app=b_win.get("app", "浏览器"), window_id=wid_i)
            self.audit.record("browser_snapshot", str(self.presence.current_mode()), True, {"tab_id": tab_id, "session_id": eff_sid})
            return fast_dumps(data, indent=True)
        except Exception as e:
            self.audit.record("browser_snapshot", str(self.presence.current_mode()), False, {"tab_id": tab_id, "session_id": eff_sid}, str(e))
            return fast_dumps({"error": str(e)})

    @mcp.tool(**_tool_kw("Browser Background Actions", _ACT_HYBRID))
    def browser_action(
        actions: list[dict],
        tab_id: str = "default",
        backend: str = "",
        profile: str = "",
        return_snapshot: bool = True,
        incremental_snapshot: bool = True,
        settle_ms: int = 120,
        task_space: str = "",
    ) -> str:
        """在后台标签页静默执行浏览器动作（`new_tab` 自动在独立后台 AI 工作窗开启零污染用户主窗口，白名单保护用户原标签并自动 LRU/TTL 回收临时页，支持 `cleanup_ai_tabs` 与同源拟人防限流 `fetch_json`）。"""
        eff_sid = resolve_effective_session_id(task_space)
        only_cleanup = bool(actions) and all(str(a.get("type", "")).strip().lower() == "cleanup_ai_tabs" for a in actions)
        if not only_cleanup:
            try:
                self.presence.require_available()
            except HumanYieldInterrupt as exc:
                return fast_dumps({
                    "ok": False,
                    "error": str(exc),
                    "blocked": True,
                    "may_have_executed": False,
                    "hint": "等待用户恢复。",
                })
        try:
            with contextlib.ExitStack() as stack:
                if not only_cleanup:
                    stack.enter_context(self.presence.task_scope())
                stack.enter_context(self.multi_agent.begin_tool_call(eff_sid, "browser_action", target_app="浏览器"))
                return _run_browser_action_body(
                    actions=actions,
                    tab_id=tab_id,
                    backend=backend,
                    profile=profile,
                    return_snapshot=return_snapshot,
                    incremental_snapshot=incremental_snapshot,
                    settle_ms=settle_ms,
                    eff_sid=eff_sid,
                    only_cleanup=only_cleanup,
                )
        except HumanYieldInterrupt as exc:
            return fast_dumps({
                "ok": False,
                "error": str(exc),
                "blocked": True,
                "may_have_executed": True,
                "hint": "恢复后先核对当前状态，避免重复执行。",
            })

    def _run_browser_action_body(
        actions: list[dict],
        tab_id: str,
        backend: str,
        profile: str,
        return_snapshot: bool,
        incremental_snapshot: bool,
        settle_ms: int,
        eff_sid: str,
        only_cleanup: bool,
    ) -> str:
        try:
            last_act_type = str(actions[-1].get("type", "")).lower() if actions else ""
            only_fetch_json = bool(actions) and all(str(a.get("type", "")).lower() == "fetch_json" for a in actions)
            only_ego_node_script = bool(actions) and all(
                (
                    ((not str(a.get("type", "")).strip()) and bool(a.get("script")))
                    or str(a.get("type", "")).strip().lower() == "list_profiles"
                )
                for a in actions
            )
            want_snap = bool(
                return_snapshot
                and actions
                and last_act_type not in ("close_tab", "cleanup_ai_tabs")
                and (not only_fetch_json)
                and (not only_ego_node_script)
                and (not self.presence.is_privacy_shield_active())
            )

            if self.presence.is_visual_exclusive_active():
                self.presence.extend_visual_exclusive_if_active()
            with self.presence.prevent_idle_sleep_scope():
                with bind_session_id(eff_sid):
                    act_ctx = (
                        contextlib.nullcontext()
                        if (only_cleanup or only_ego_node_script)
                        else self.hud.activity_scope("浏览器", self.presence.is_visual_exclusive_active, session_id=eff_sid)
                    )
                    with self.browser.slot_lock(tab_id, backend, eff_sid, profile), act_ctx:
                        pre_b_win = (
                            None
                            if only_ego_node_script
                            else self.browser.resolve_controlled_macos_window(tab_id=tab_id, backend=backend, session_id=eff_sid, profile=profile)
                        )
                        if last_act_type not in ("cleanup_ai_tabs", "close_tab") and not only_fetch_json and not only_ego_node_script:
                            if pre_b_win and pre_b_win.get("window_id"):
                                wid_p = int(pre_b_win["window_id"])
                                self.presence.wait_if_window_taken_over(
                                    hud=self.hud,
                                    target_label=pre_b_win.get("app", "浏览器"),
                                    window_id=wid_p,
                                    max_pause_sec=90.0,
                                )
                                self.hud.lock_window(
                                    window_id=wid_p,
                                    pid=pre_b_win.get("pid"),
                                    app=pre_b_win.get("app", "浏览器"),
                                    bounds=pre_b_win.get("bounds"),
                                    step_label="正在操作网页",
                                    hold_lease_sec=45.0,
                                    presence=self.presence,
                                    in_page_shield=bool(pre_b_win.get("in_page_shield", False)),
                                    session_id=eff_sid,
                                )
                                self.multi_agent.touch_session(eff_sid, target_app=pre_b_win.get("app", "浏览器"), window_id=wid_p)

                        if want_snap and float(settle_ms) <= 0.0:
                            arm_sig = inspect.signature(self.browser.arm_post_snapshot_prefetch).parameters
                            if "session_id" in arm_sig:
                                self.browser.arm_post_snapshot_prefetch(tab_id=tab_id, backend=backend, session_id=eff_sid)
                            else:
                                self.browser.arm_post_snapshot_prefetch(tab_id=tab_id, backend=backend)

                        exec_sig = inspect.signature(self.browser.execute_actions).parameters
                        exec_kw: dict[str, Any] = {"tab_id": tab_id, "backend": backend}
                        if "session_id" in exec_sig:
                            exec_kw["session_id"] = eff_sid
                        if "profile" in exec_sig:
                            exec_kw["profile"] = profile
                        res = self.browser.execute_actions(actions, **exec_kw)

                        b_win = (
                            None
                            if only_ego_node_script
                            else self.browser.resolve_controlled_macos_window(tab_id=tab_id, backend=backend, session_id=eff_sid, profile=profile)
                        )
                        if last_act_type in ("cleanup_ai_tabs", "close_tab"):
                            rem_managed = int(self.browser.tab_registry.summary().get("managed_count", 0))
                            cleanup_all_scope = any(
                                str(a.get("type", "")).lower() == "cleanup_ai_tabs"
                                and str(a.get("scope", "session")).strip().lower() == "all"
                                for a in actions
                            )
                            target_unlock_wid = (b_win or pre_b_win or {}).get("window_id")
                            if cleanup_all_scope or rem_managed == 0:
                                if target_unlock_wid:
                                    self.hud.unlock_session_windows(eff_sid, window_id=int(target_unlock_wid))
                                    self.presence.unregister_session_windows(eff_sid, window_id=int(target_unlock_wid))
                                    self.multi_agent.release_session_windows(eff_sid, window_id=int(target_unlock_wid))
                                if last_act_type == "cleanup_ai_tabs" and rem_managed == 0:
                                    self._unlock_browser_controlled_windows(
                                        session_id=None if cleanup_all_scope else eff_sid
                                    )
                            elif target_unlock_wid:
                                # 另一并行对话仍有存活 AI 托管标签页，仅移除当前会话所有权引用，保留对方护盾
                                self.hud.unlock_session_windows(eff_sid, window_id=int(target_unlock_wid))
                                self.presence.unregister_session_windows(eff_sid, window_id=int(target_unlock_wid))
                                self.multi_agent.release_session_windows(eff_sid, window_id=int(target_unlock_wid))
                        elif b_win and b_win.get("window_id"):
                            wid_b = int(b_win["window_id"])
                            self.hud.lock_window(
                                window_id=wid_b,
                                pid=b_win.get("pid"),
                                app=b_win.get("app", "浏览器"),
                                bounds=b_win.get("bounds"),
                                step_label="正在操作网页",
                                hold_lease_sec=45.0,
                                presence=self.presence,
                                in_page_shield=bool(b_win.get("in_page_shield", False)),
                                session_id=eff_sid,
                            )
                            self.multi_agent.touch_session(eff_sid, target_app=b_win.get("app", "浏览器"), window_id=wid_b)

                        out_payload: dict[str, Any] = {"actions": res}
                        if eff_sid not in ("", "local"):
                            out_payload["session_id"] = eff_sid

                        if want_snap and (not self.presence.is_privacy_shield_active()):
                            has_sig = inspect.signature(self.browser.has_prefetched_snapshot).parameters
                            prefetched_ready = (
                                self.browser.has_prefetched_snapshot(tab_id=tab_id, backend=backend, session_id=eff_sid)
                                if "session_id" in has_sig
                                else self.browser.has_prefetched_snapshot(tab_id=tab_id, backend=backend)
                            )
                            if not prefetched_ready:
                                wait_s = min(1.0, max(0.0, float(settle_ms) / 1000.0))
                                if wait_s > 0.0:
                                    time.sleep(wait_s)
                            try:
                                if not self.presence.is_privacy_shield_active():
                                    snap_sig = inspect.signature(self.browser.snapshot).parameters
                                    s_kw: dict[str, Any] = {"tab_id": tab_id, "list_tabs": False, "backend": backend}
                                    if "incremental" in snap_sig:
                                        s_kw["incremental"] = incremental_snapshot
                                    if "session_id" in snap_sig:
                                        s_kw["session_id"] = eff_sid
                                    if "profile" in snap_sig:
                                        s_kw["profile"] = profile
                                    out_payload["snapshot"] = self.browser.snapshot(**s_kw)
                            except Exception as snap_err:
                                out_payload["snapshot_note"] = str(snap_err)
            ok = all(r.get("ok", False) for r in res)
            self.audit.record("browser_action", str(self.presence.current_mode()), ok, {"tab_id": tab_id, "count": len(actions), "session_id": eff_sid})
            return fast_dumps(out_payload, indent=True)
        except Exception as e:
            self.audit.record("browser_action", str(self.presence.current_mode()), False, {"tab_id": tab_id, "session_id": eff_sid}, str(e))
            return fast_dumps({"ok": False, "error": str(e)})

    @mcp.tool(**_tool_kw("Run Hybrid Cross-Engine Pipeline", _ACT_HYBRID))
    @guarded
    def run_hybrid_pipeline(
        steps: list[dict],
        args: dict | None = None,
        final_screenshot: bool = False,
        diff_screenshot: bool = False,
        task_space: str = "",
        result_mode: str = "compact",
    ):
        """result_mode 可选 compact（去重）、summary（概要）、full（完整）。单次往返跨引擎极速流水线。"""
        if result_mode not in ("compact", "summary", "full"):
            return fast_dumps({"ok": False, "error": "未知 result_mode，未执行"})
        eff_sid = resolve_effective_session_id(task_space)
        try:
            with self.multi_agent.begin_tool_call(eff_sid, "run_hybrid_pipeline"), self.presence.prevent_idle_sleep_scope():
                with bind_session_id(eff_sid):
                    with self.hud.activity_scope("流水线", lambda: self.presence.current_mode() == ExecutionMode.EXCLUSIVE_FOREGROUND, session_id=eff_sid):
                        out = self.pipeline.execute_pipeline(steps, args=args, task_space=task_space)
                    self.audit.record("run_hybrid_pipeline", out["mode"], out["ok"], {"step_count": len(steps), "elapsed_ms": out["elapsed_ms"], "session_id": eff_sid})
                    out = format_pipeline_output(out, result_mode)
                    if not final_screenshot:
                        return fast_dumps(out, indent=result_mode == "full")
                    if hasattr(self.gui, "settle_pending_visual_transition"):
                        self.gui.settle_pending_visual_transition()
                    snap = self.gui.capture_for_llm(diff_only=diff_screenshot, include_ocr=True, session_id=eff_sid)
            if snap.get("unchanged"):
                out["screen_unchanged"] = True
                return fast_dumps(out, indent=result_mode == "full")
            out["screenshot_grounding"] = self._extract_screenshot_grounding_summary(snap)
            return [fast_dumps(out, indent=result_mode == "full"), Image(data=snap["image_bytes"], format=snap["format"])]
        except Exception as e:
            self.audit.record("run_hybrid_pipeline", str(self.presence.current_mode()), False, {"step_count": len(steps), "session_id": eff_sid}, str(e))
            return fast_dumps({"ok": False, "error": str(e)})

    @mcp.tool(**_tool_kw("Manage Action Macros", _ACT_HYBRID))
    @guarded
    def manage_action_macros(
        operation: str = "list",
        name: str = "",
        description: str = "",
        parameters: list[str] | None = None,
        steps: list[dict] | None = None,
        args: dict | None = None,
        task_space: str = "",
        result_mode: str = "compact",
    ) -> str:
        """result_mode 可选 compact、summary、full。热路径动作宏管理与 0.2s 极速重放。"""
        op = operation.strip().lower()
        if result_mode not in ("compact", "summary", "full"):
            return fast_dumps({"ok": False, "error": "未知 result_mode，未执行"})
        eff_sid = resolve_effective_session_id(task_space)
        try:
            with self.multi_agent.begin_tool_call(eff_sid, f"manage_action_macros:{op}"):
                if op == "list":
                    return fast_dumps({"macros": self.pipeline.list_macros()}, indent=True)
                if op == "save":
                    res = self.pipeline.save_macro(name=name, description=description, steps=steps or [], parameters=parameters)
                    self.audit.record("manage_action_macros:save", str(self.presence.current_mode()), True, {"name": name})
                    return fast_dumps(res, indent=True)
                if op == "run":
                    with self.presence.prevent_idle_sleep_scope():
                        with bind_session_id(eff_sid):
                            with self.hud.activity_scope(name or "快宏", lambda: self.presence.current_mode() == ExecutionMode.EXCLUSIVE_FOREGROUND, session_id=eff_sid):
                                res = self.pipeline.run_macro(name=name, args=args, task_space=task_space)
                    self.audit.record("manage_action_macros:run", res["mode"], res["ok"], {"name": name, "elapsed_ms": res["elapsed_ms"], "session_id": eff_sid})
                    return fast_dumps(format_pipeline_output(res, result_mode), indent=result_mode == "full")
                return fast_dumps({"error": "operation 必须是 'list' | 'save' | 'run'"})
        except Exception as e:
            self.audit.record(f"manage_action_macros:{op}", str(self.presence.current_mode()), False, {"name": name}, str(e))
            return fast_dumps({"ok": False, "error": str(e)})

    @mcp.tool(**_tool_kw("Read or Browse Sandboxed Path", _RO_LOCAL))
    @guarded
    def read_or_browse_path(
        root: str = "workspace",
        rel_path: str = "",
        max_chars: int = 40000,
        task_space: str = "",
        scope: str = "auto",
    ):
        """智能读取或浏览受控沙盒路径（root 支持 workspace / drive / desktop / downloads / documents / movies / music / pictures；scope 支持 'auto' | 'task' | 'shared'）：
        传入目录返回文件列表 JSON；传入图像文件返回 `[纯文本校验与OCR元数据JSON, 高兼容JPEG图像块]` 双块结构。"""
        eff_sid = resolve_effective_session_id(task_space)
        try:
            with self.multi_agent.begin_tool_call(eff_sid, "read_or_browse_path"), bind_session_id(eff_sid):
                kind, raw_img, text_or_fmt = self.files.read_or_browse(
                    root=root, rel_path=rel_path, max_chars=max_chars, session_id=eff_sid, scope=scope
                )
            self.audit.record("read_or_browse_path", "background_io", kind != "error", {"root": root, "rel_path": rel_path, "resolved_kind": kind, "session_id": eff_sid})
            if kind == "image" and raw_img is not None:
                ocr_digest: list[str] = []
                w, h = 0, 0
                try:
                    with PILImage.open(io.BytesIO(raw_img)) as pim:
                        w, h = pim.width, pim.height
                        ocr_items = self.gui.vision.ocr_from_rgb(np.array(pim.convert("RGB")))
                        ocr_digest = build_ocr_text_digest(ocr_items)
                except Exception:
                    pass
                img_meta = {
                    "type": "image_file",
                    "root": root,
                    "rel_path": rel_path,
                    "format": text_or_fmt,
                    "width": w,
                    "height": h,
                    "image_byte_length": len(raw_img),
                    "image_sha256_prefix": hashlib.sha256(raw_img).hexdigest()[:12],
                    "ocr_text_digest": ocr_digest,
                    "grounding_guard": FAIL_CLOSED_GROUNDING_CONTRACT,
                }
                return [fast_dumps(img_meta, indent=True), Image(data=raw_img, format=text_or_fmt)]
            if kind == "error":
                return fast_dumps({"error": text_or_fmt})
            return text_or_fmt
        except Exception as e:
            self.audit.record("read_or_browse_path", "background_io", False, {"root": root, "rel_path": rel_path}, str(e))
            return fast_dumps({"error": str(e)})

    @mcp.tool(**_tool_kw("Write Workspace File", _ACT_LOCAL))
    @guarded
    def write_workspace_file(
        rel_path: str,
        content: str = "",
        base64_content: str = "",
        xlsx_sheets: dict | None = None,
        rich_doc: dict | None = None,
        overwrite: bool = False,
        task_space: str = "",
        open_with_app: str = "",
        open_in_background: bool = True,
        root: str = "workspace",
        copy_from_root: str = "",
        copy_from_rel_path: str = "",
        move_source: bool = False,
        backup_existing: bool = True,
        expected_sha256: str = "",
        force_overwrite_conflict: bool = False,
    ) -> str:
        """向受控创作目录写入文本、Base64 二进制素材、原生 `.docx` / `.xlsx`，或跨目录复制/移动文件（支持 `expected_sha256` 乐观并发校验与多 Agent 读旧写新冲突拦截）。"""
        eff_sid = resolve_effective_session_id(task_space)
        short_name = Path(rel_path).name[:14] if rel_path else "素材"
        try:
            with self.multi_agent.begin_tool_call(eff_sid, "write_workspace_file"), bind_session_id(eff_sid):
                with self.hud.activity_scope(f"装配 {short_name}", lambda: self.presence.is_visual_exclusive_active(), session_id=eff_sid):
                    res = self.files.write_workspace_file(
                        rel_path=rel_path,
                        content=content,
                        base64_content=base64_content,
                        xlsx_sheets=xlsx_sheets,
                        rich_doc=rich_doc,
                        overwrite=overwrite,
                        task_space=task_space,
                        open_with_app=open_with_app,
                        open_in_background=open_in_background,
                        root=root,
                        copy_from_root=copy_from_root,
                        copy_from_rel_path=copy_from_rel_path,
                        move_source=move_source,
                        backup_existing=backup_existing,
                        expected_sha256=expected_sha256,
                        force_overwrite_conflict=force_overwrite_conflict,
                    )
            self.audit.record("write_workspace_file", "background_io", True, {"root": root, "rel_path": rel_path, "session_id": eff_sid})
            return fast_dumps(res, indent=True)
        except Exception as e:
            self.audit.record("write_workspace_file", "background_io", False, {"root": root, "rel_path": rel_path, "session_id": eff_sid}, str(e))
            return fast_dumps({"error": str(e)})

    @mcp.tool(**_tool_kw("Request Human Handoff", _ACT_LOCAL))
    @guarded
    def request_user_handoff(
        message: str = "请完成验证",
        timeout_sec: int = 65,
        resume_when_url_not_contains: str = "",
        auto_resume_after_input: bool = True,
        task_space: str = "",
        tab_id: str = "default",
        backend: str = "",
        profile: str = "",
    ) -> str:
        """极简非模态人机协同接力（带本地隐私护盾 + 暖香槟金语义呼吸提醒 + 离线哨兵自动续跑）。"""
        eff_sid = resolve_effective_session_id(task_space)
        if not self._handoff_lock.acquire(blocking=False):
            return fast_dumps({"ok": False, "error": "已有任务等待用户接管"})
        try:
            with self.multi_agent.begin_tool_call(eff_sid, "request_user_handoff"), bind_session_id(eff_sid):
                if hasattr(self.browser, "dismiss_cdp_shields"):
                    self.browser.dismiss_cdp_shields()
                else:
                    self.browser._cdp.dismiss_shields()
                res = self.gui.coordinate_user_handoff(
                    message=message,
                    timeout_sec=timeout_sec,
                    resume_when_url_not_contains=resume_when_url_not_contains,
                    auto_resume_after_input=auto_resume_after_input,
                    url_probe_fn=lambda: self.browser.peek_active_url(tab_id, session_id=eff_sid, backend=backend, profile=profile),
                )
        finally:
            self._handoff_lock.release()
        self.audit.record(
            "request_user_handoff",
            str(self.presence.current_mode()),
            bool(res.get("ready") or res.get("approved")),
            {"timeout_sec": timeout_sec, "resumed_by": res.get("resumed_by", ""), "session_id": eff_sid},
        )
        return fast_dumps(res, indent=True)

    @mcp.tool(**_tool_kw("Run Sandboxed Terminal Command", _ACT_LOCAL))
    @guarded
    def run_terminal_command(
        command: str,
        root: str = "workspace",
        rel_cwd: str = "",
        timeout_sec: int = 60,
        max_output_chars: int = 20000,
        task_space: str = "",
    ) -> str:
        """在受限沙盒工作目录（默认仅 `workspace`）内后台执行终端命令（禁止越界访问 `~` / `.ssh` / `.env` / 系统提权或钥匙串操作，自动剥离与脱敏密钥），无需激活 GUI Terminal。"""
        eff_sid = resolve_effective_session_id(task_space)
        try:
            with self.multi_agent.begin_tool_call(eff_sid, "run_terminal_command", target_app="终端"), self.presence.prevent_idle_sleep_scope():
                with bind_session_id(eff_sid):
                    with self.hud.activity_scope("终端命令", lambda: self.presence.is_visual_exclusive_active(), session_id=eff_sid):
                        res = self.terminal.run_command(
                            command=command,
                            root=root,
                            rel_cwd=rel_cwd,
                            timeout_sec=timeout_sec,
                            max_output_chars=max_output_chars,
                            task_space=task_space,
                        )
            self.audit.record(
                "run_terminal_command",
                "background_shell",
                bool(res.get("ok")),
                {
                    "root": root,
                    "rel_cwd": rel_cwd,
                    "command": str(command or "")[:200],
                    "exit_code": res.get("exit_code"),
                    "session_id": eff_sid,
                },
            )
            return fast_dumps(res, indent=True)
        except Exception as e:
            self.audit.record(
                "run_terminal_command",
                "background_shell",
                False,
                {"root": root, "rel_cwd": rel_cwd, "command": str(command or "")[:200], "session_id": eff_sid},
                str(e),
            )
            return fast_dumps({"ok": False, "error": str(e)})
