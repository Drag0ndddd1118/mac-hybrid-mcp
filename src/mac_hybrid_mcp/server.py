"""MCPServer 核心装配模块（v1.2.3 多 Agent 协同防打架、三级流光丝滑过渡、台前调度秒贴合与原生标题栏穿透版）：
1. 持久不断连链路：
   - `/sse` 15 秒轻量级 `: keepalive` 心跳帧防 Cloudflare / Nginx 100s 空闲掐流 + OAuth 7 天长效令牌 & 90 天活跃无感滑动续期；
   - 任务执行期引用计数 `prevent_idle_sleep_scope` 防中途休眠 + 菜单栏实时控制中心（一键重连公网隧道、一键清理 AI 后台标签页）+ 动态域名实时同步；
2. 多对话并发会话自动分槽、会话级窗口/焦点/文件租约防打架（`MultiAgentCoordinator` + `SessionNamespaceASGI` + `task_space`）：
   - 会话 A 执行 `release_control=True` 或 `cleanup_ai_tabs` 仅释放自身持有的窗口引用与标签，绝不误拆并行会话 B 正在操控的窗口护盾或独占焦点；
   - 文件读写自动登记 SHA-256 指纹与活跃租约，拦截跨会话读旧写新（Lost Update）覆盖冲突；
3. 清爽浏览器「AI 专属后台工作窗」+ 真实 Chrome Profile 登录态复用 + 托管标签白名单自动 GC；
4. 物理桌面 FIFO 滑动焦点租约（`DesktopFocusLeaseManager`）+ `snapshot_id` 16 槽环形坐标矩阵 + 60FPS 三级液态玻璃流光 + 一等公民 `fetch_json`。
"""

from __future__ import annotations

import contextlib
import inspect
import json
import logging
import os
import sys
import threading
from typing import Any
from urllib.parse import urlparse

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from pydantic import AnyHttpUrl

try:
    from mcp.server.mcpserver import Image, MCPServer
except ImportError:  # pragma: no cover
    from mcp.server.fastmcp import FastMCP as MCPServer, Image  # type: ignore[no-redef]

try:
    from mcp.server.transport_security import TransportSecuritySettings
except ImportError:  # pragma: no cover
    TransportSecuritySettings = None  # type: ignore[assignment,misc]

try:
    from mcp.types import ToolAnnotations
except ImportError:  # pragma: no cover
    ToolAnnotations = None  # type: ignore[assignment,misc]

from . import __version__
from .app_bridge import ProAppBridge
from .auth import LoginRateLimiter, MultiClientOAuthProvider, render_login_page, resolve_login_language
from .browser import BrowserManager
from .cli import copy_text_to_macos_clipboard, generate_domestic_remote_mcp_config
from .config import AppConfig, DEFAULT_ALLOWED_WEB_ORIGINS
from .fast_json import AuditLogger, fast_dumps
from .files import SandboxedFileManager
from .macos import (
    FAIL_CLOSED_GROUNDING_CONTRACT,
    HudController,
    MacGUIEngine,
    build_ocr_text_digest,
)
from .pipeline import HybridPipelineRunner, format_pipeline_output
from .presence import ExecutionMode, HumanYieldInterrupt, PresenceCoordinator
from .security import SecurityGateway, SecurityViolationError
from .session_mux import (
    MultiAgentCoordinator,
    SessionNamespaceASGI,
    bind_session_id,
    resolve_effective_session_id,
)
from .terminal import SandboxedTerminalRunner

from .server_http import (
    BearerBruteForceGuardASGI,
    LOGIN_SECURITY_HEADERS,
    SelectiveGZipASGI,
    _browser_return_page,
    extract_trusted_client_ip,
    is_valid_login_post_origin,
    register_http_routes,
)
from .server_tools import register_mcp_tools

logger = logging.getLogger("mac_hybrid_mcp")


def _use_native_browser_overlay_panel() -> bool:
    """浏览器窗口默认直接使用窗口内嵌 GPU 流光与胶囊（0.0ms 物理零拖拽延迟）；仅显式设置 MCP_BROWSER_NATIVE_OVERLAY=1 时改用外部 NSPanel 覆盖窗。"""
    return os.environ.get("MCP_BROWSER_NATIVE_OVERLAY", "0").strip().lower() in ("1", "true", "yes", "on")



def _make_annotations(**hints: Any) -> Any:
    if ToolAnnotations is None:
        return None
    try:
        return ToolAnnotations(**hints)
    except TypeError:
        camel_map = {
            "read_only_hint": "readOnlyHint",
            "destructive_hint": "destructiveHint",
            "idempotent_hint": "idempotentHint",
            "open_world_hint": "openWorldHint",
        }
        return ToolAnnotations(**{camel_map.get(k, k): v for k, v in hints.items()})



_RO_LOCAL = _make_annotations(read_only_hint=True, open_world_hint=False)
_RO_BROWSER = _make_annotations(read_only_hint=True, open_world_hint=True)
_ACT_LOCAL = _make_annotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)
_ACT_HYBRID = _make_annotations(read_only_hint=False, destructive_hint=True, open_world_hint=True)


def _tool_kw(title: str, annotations: Any) -> dict[str, Any]:
    sig_params = inspect.signature(MCPServer.tool).parameters if hasattr(MCPServer, "tool") else {}
    kw: dict[str, Any] = {}
    if not sig_params or "annotations" in sig_params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
    ):
        if annotations is not None:
            kw["annotations"] = annotations
    if not sig_params or "title" in sig_params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
    ):
        kw["title"] = title
    return kw


class RuntimeContainer:
    """持有单实例运行时引擎、多 Agent 协调器与完整微内核 MCPServer。"""

    def __init__(self, config: AppConfig):
        self.config = config
        self._managed_tunnel: Any = None
        self.audit = AuditLogger(config.audit_log_file)
        self.security = SecurityGateway(
            profile=config.security_profile,
            touch_id_approval=config.touch_id_approval,
            privacy_redact=config.privacy_redact,
            allow_terminal_app=config.allow_terminal_app,
        )
        self.terminal = SandboxedTerminalRunner(config, self.security)
        self.multi_agent = MultiAgentCoordinator()
        self.presence = PresenceCoordinator(
            idle_threshold_sec=config.idle_threshold_sec,
            micro_slice_idle_sec=config.micro_slice_idle_sec,
            micro_slice_wait_timeout_sec=config.micro_slice_wait_timeout_sec,
            auto_resume_idle_sec=config.auto_resume_idle_sec,
        )
        self.files = SandboxedFileManager(config, self.security, coordinator=self.multi_agent)
        self.browser = BrowserManager(
            preferred=config.browser_backend,
            cdp_endpoint=config.cdp_endpoint,
            state_dir=config.state_dir,
            security=self.security,
            upload_resolver=self.files.resolve_upload_spec,
            download_resolver=self.files.resolve_download_spec,
            dedicated_ai_window=config.dedicated_ai_window,
            max_ai_tabs=config.max_ai_tabs,
            ai_tab_ttl_sec=config.ai_tab_ttl_sec,
        )
        self.browser.check_available = self.presence.require_available
        self._handoff_lock = threading.Lock()
        self.hud = HudController(
            enabled=config.hud_enabled,
            public_url=config.public_url,
            has_bearer_config=bool(config.bearer_token),
            tunnel_provider=config.tunnel_provider,
            managed_tabs_count_fn=lambda: int(self.browser.tab_registry.summary().get("managed_count", 0)),
        )

        def _handle_takeover_or_pause() -> None:
            paused_or_taken = self.presence.toggle_manual_pause(hud=self.hud)
            if hasattr(self.browser, "set_cdp_takeover_state"):
                self.browser.set_cdp_takeover_state(bool(paused_or_taken))
            elif hasattr(self.browser, "_cdp") and hasattr(self.browser._cdp, "set_takeover_state"):
                self.browser._cdp.set_takeover_state(bool(paused_or_taken))

        def _handle_cancel_task() -> None:
            self.presence.stop_current_tasks()
            self.hud.show_stopped()
            if hasattr(self.browser, "dismiss_cdp_shields"):
                self.browser.dismiss_cdp_shields(stopped=True)
            else:
                self.browser._cdp.dismiss_shields(stopped=True)

        def _on_window_takeover_changed(tk: bool, wid: int | None) -> None:
            self.presence.set_window_takeover(tk, window_id=wid, hud=None)
            if hasattr(self.browser, "set_cdp_takeover_state"):
                self.browser.set_cdp_takeover_state(bool(tk), window_id=wid)
            elif hasattr(self.browser, "_cdp") and hasattr(self.browser._cdp, "set_takeover_state"):
                self.browser._cdp.set_takeover_state(bool(tk), window_id=wid)

        self.hud.is_full_lock_active_fn = self.presence.is_full_input_lock_active
        self.hud.is_event_tap_active_fn = lambda: bool(self.presence._tap_available and self.presence._tap_filtering)
        self.hud.on_toggle_pause = _handle_takeover_or_pause
        self.hud.on_cancel_task = _handle_cancel_task
        self.presence.require_visible_controls()
        self.hud.on_controls_visible = self.presence.report_visible_controls
        self.hud.on_dock_rect_changed = self.presence.set_dock_quartz_rect
        self.presence.bind_hud_action_callback(self.hud.handle_worker_event)
        self.hud.on_window_takeover_changed = _on_window_takeover_changed
        self.hud.on_window_lease_expired = lambda wid: self.presence.unregister_controlled_window(wid)
        self.hud.on_copy_bearer_config = self.copy_domestic_bearer_config_to_clipboard
        self.hud.on_cleanup_ai_tabs = self.cleanup_all_ai_browser_tabs
        self.hud.on_reconnect_tunnel = self.reconnect_managed_tunnel
        if hasattr(self.browser, "_cdp"):
            self.browser._cdp.on_shield_event = lambda ev, wid=None: self.hud.handle_worker_event(ev, window_id=wid)
            self.browser._cdp.use_native_window_shield = bool(
                self.hud.enabled and sys.platform == "darwin" and _use_native_browser_overlay_panel()
            )

            def _on_cdp_approval(waiting: bool) -> None:
                if waiting:
                    self.hud.show_handoff("请在 Chrome 点击「Allow / 允许」", "首次授权后即可复用你的真实登录态")
                else:
                    self.hud.update("thinking", custom_title="浏览器", custom_subtitle="已连接真实登录态")

            self.browser._cdp.on_cdp_approval_needed = _on_cdp_approval
        self.presence.bind_blocked_window_input_callback(self.hud.pulse_window_shield)
        self.presence.bind_toggle_hotkey_callback(self.hud.on_toggle_pause)
        self.presence.bind_esc_armed_callback(
            lambda: self.hud.update(
                "exclusive",
                custom_title=str(self.hud.last_payload.get("title") or "MacHybridMCP"),
                custom_subtitle="再按一次 Esc 立即解锁",
                aura_scale=1.0,
                cancel_timers=False,
            )
        )
        self.gui = MacGUIEngine(
            self.presence,
            self.security,
            human_jitter=config.human_jitter,
            file_resolver=self.files.resolve_sandbox_path,
            hud=self.hud,
            vision_max_dimension=config.vision_max_dimension,
            image_format=config.image_format,
            focus_lease_sec=config.focus_lease_sec,
        )
        self.app_bridge = ProAppBridge(state_dir=config.state_dir, security=self.security)
        self.pipeline = HybridPipelineRunner(
            gui=self.gui,
            browser=self.browser,
            files=self.files,
            macros_file=config.macros_file,
            app_bridge=self.app_bridge,
        )

        self.oauth_provider: MultiClientOAuthProvider | None = None
        self.login_limiter = LoginRateLimiter(max_failures=5, window_sec=300)
        self.bearer_limiter = LoginRateLimiter(max_failures=8, window_sec=300)

        init_params = inspect.signature(MCPServer.__init__).parameters
        accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in init_params.values())

        mcp_kwargs: dict[str, Any] = {"name": "mac-hybrid-mcp"}
        for opt_k, opt_v in (
            ("title", "macOS + Pro Apps + Clean Multi-Session Browser Human-Cooperative Hybrid MCP"),
            (
                "description",
                "Persistent human-cooperative multi-session macOS microkernel MCP: Hosted Domain Auto-Tunnel + "
                "Sliding Focus Lease Quartz/AX/Vision OCR + Dedicated AI Browser Window & Multi-Agent Anti-Collision.",
            ),
            ("version", __version__),
        ):
            if accepts_kwargs or opt_k in init_params:
                mcp_kwargs[opt_k] = opt_v

        if "instructions" in init_params:
            mcp_kwargs["instructions"] = (
                "For concurrent jobs call get_runtime_and_presence_status(new_task=True) once per job. "
                "Reuse the returned task_space for every tool that accepts it. Choose a tab explicitly "
                "or open a new one. A ready handoff does not authorize sending or overwriting. "
                "Foreground GUI actions (including activate) auto-takeover the computer until complete; "
                "pass release_control=True on the final mac_fast_action or get_runtime_and_presence_status(release_control=True) to release immediately."
            )

        if config.transport == "http":
            self.oauth_provider = MultiClientOAuthProvider(config)
            mcp_kwargs["auth_server_provider"] = self.oauth_provider
            auth_params = inspect.signature(AuthSettings.__init__).parameters
            auth_kw: dict[str, Any] = {
                "issuer_url": AnyHttpUrl(config.public_url),
                "resource_server_url": AnyHttpUrl(config.public_url + "/mcp"),
                "client_registration_options": ClientRegistrationOptions(enabled=True),
                "revocation_options": RevocationOptions(enabled=True),
            }
            if "validate_token_resource" in auth_params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in auth_params.values()
            ):
                auth_kw["validate_token_resource"] = True
            mcp_kwargs["auth"] = AuthSettings(**auth_kw)

        self.presence.bind_visual_exclusive_end_callback(self._on_visual_exclusive_ended)
        self.mcp = MCPServer(**mcp_kwargs)
        self._register_resources()
        self._register_tools()
        if config.transport == "http":
            self._register_http_routes()

        threading.Thread(target=self.gui.warmup_frameworks, name="mcp-warmup", daemon=True).start()

    def _on_visual_exclusive_ended(self, saved_user_pid: int | None, app_name: str) -> None:
        expired_sid = str(getattr(self.presence, "_last_expired_exclusive_sid", "") or "")
        if expired_sid:
            self.presence._last_expired_exclusive_sid = ""
            with contextlib.suppress(Exception):
                self.hud.unlock_session_windows(expired_sid)
                self.presence.unregister_session_windows(expired_sid)
        try:
            if self.hud.enabled:
                self.hud.show_completed(target=app_name or "视觉任务", released=True)
        except Exception:
            pass
        if saved_user_pid:
            try:
                self.gui.ax.restore_frontmost_app_pid(int(saved_user_pid))
            except Exception:
                pass

    def bind_managed_tunnel(self, managed_tunnel: Any) -> None:
        self._managed_tunnel = managed_tunnel
        if managed_tunnel is not None and getattr(managed_tunnel, "provider", ""):
            self.config.tunnel_provider = self.hud.tunnel_provider = str(managed_tunnel.provider)

    def bind_instance_lock(self, instance_lock: Any) -> None:
        self._instance_lock = instance_lock

    def shutdown(self) -> None:
        if getattr(self, "_shutdown_done", False):
            return
        self._shutdown_done = True
        with contextlib.suppress(Exception):
            if hasattr(self.browser, "shutdown"):
                self.browser.shutdown()
        with contextlib.suppress(Exception):
            if hasattr(self.presence, "_cleanup_wake_proc"):
                self.presence._cleanup_wake_proc()
        with contextlib.suppress(Exception):
            self.hud.shutdown()
        if self._managed_tunnel is not None:
            with contextlib.suppress(Exception):
                self._managed_tunnel.stop()
        inst_lock = getattr(self, "_instance_lock", None)
        if inst_lock is not None:
            with contextlib.suppress(Exception):
                inst_lock.close()

    def update_live_public_url(self, new_url: str) -> None:
        cleaned = (new_url or "").strip().rstrip("/")
        if not cleaned:
            return
        self.config.public_url = cleaned
        self.hud.set_public_url(cleaned)
        self.audit.record("tunnel_public_url_updated", "network", True, {"public_url": cleaned})

    def _unlock_browser_controlled_windows(self, session_id: str | None = None) -> list[int]:
        browser_tokens = ("google chrome", "chromium", "chrome", "safari", "ego", "arc", "brave", "edge", "浏览器")
        unlocked: list[int] = []
        for lw in list(self.hud.locked_windows):
            wid = int(lw.get("window_id") or 0)
            app_low = str(lw.get("app") or "").strip().lower()
            if wid > 0 and (not app_low or any(tok in app_low for tok in browser_tokens)):
                if session_id is not None:
                    rem = self.hud.unlock_session_windows(session_id, window_id=wid)
                    self.presence.unregister_session_windows(session_id, window_id=wid)
                    self.multi_agent.release_session_windows(session_id, window_id=wid)
                    unlocked.extend(rem)
                else:
                    self.hud.unlock_window(wid)
                    self.presence.unregister_controlled_window(wid)
                    unlocked.append(wid)
        return unlocked

    def _release_session_control(self, session_id: str, *, should_restore: bool = True) -> list[int]:
        """会话级释放控制权：仅释放当前对话持有的独占焦点与窗口锁，绝不干扰其他并行对话正在操控的窗口或浏览器标签。"""
        self.presence.end_visual_exclusive_takeover(
            reason="explicit_release",
            invoke_callback=True,
            restore_previous_app=should_restore,
            session_id=session_id,
        )
        self.gui.focus_lease.release_session_lease(session_id)
        unlocked_wids = self.hud.unlock_session_windows(session_id)
        self.presence.unregister_session_windows(session_id)
        self.multi_agent.release_session_windows(session_id)
        if hasattr(self.browser, "evict_snapshot_cache"):
            self.browser.evict_snapshot_cache(session_id=session_id)
        if int(self.browser.tab_registry.summary().get("managed_count", 0)) == 0:
            if hasattr(self.browser, "dismiss_cdp_shields"):
                self.browser.dismiss_cdp_shields()
            else:
                self.browser._cdp.dismiss_shields()
        return unlocked_wids

    def cleanup_all_ai_browser_tabs(self) -> dict[str, Any]:
        try:
            backends_to_clean = ["cdp"]
            if getattr(self.browser._safari, "_bound_tabs", None):
                backends_to_clean.append("safari")
            if self.browser._ego is not None and getattr(self.browser._ego, "_slot_bindings", None):
                backends_to_clean.append("ego")
            all_res: list[dict[str, Any]] = []
            for b_name in backends_to_clean:
                all_res.extend(
                    self.browser.execute_actions(
                        [{"type": "cleanup_ai_tabs", "scope": "all"}],
                        backend=b_name,
                    )
                )
            if hasattr(self.browser, "evict_snapshot_cache"):
                self.browser.evict_snapshot_cache(clear_all=True)
            if hasattr(self.browser, "dismiss_cdp_shields"):
                self.browser.dismiss_cdp_shields()
            else:
                self.browser._cdp.dismiss_shields()
            unlocked_wids = self._unlock_browser_controlled_windows(session_id=None)
            if (
                not self.hud.has_locked_window()
                and self.hud._active_depth == 0
                and not self.presence.is_manual_paused()
                and not self.presence.is_full_input_lock_active()
            ):
                self.hud.hide()
            self.audit.record(
                "menubar_cleanup_ai_tabs",
                "hud_control",
                True,
                {"result": all_res, "unlocked_windows": unlocked_wids},
            )
            return {"ok": True, "actions": all_res, "unlocked_windows": unlocked_wids}
        except Exception as e:
            self.audit.record("menubar_cleanup_ai_tabs", "hud_control", False, {}, str(e))
            return {"ok": False, "error": str(e)}

    def reconnect_managed_tunnel(self) -> bool:
        mt = self._managed_tunnel
        if mt is None or not hasattr(mt, "trigger_immediate_reconnect"):
            return False
        ok = bool(mt.trigger_immediate_reconnect())
        self.audit.record("menubar_reconnect_tunnel", "hud_control", ok, {"provider": getattr(mt, "provider", "")})
        return ok

    def build_domestic_bearer_config_text(self) -> str:
        if not self.config.bearer_token or not self.config.public_url:
            return ""
        snippet = generate_domestic_remote_mcp_config(self.config.public_url, self.config.bearer_token, use_sse=False)
        return json.dumps(snippet, ensure_ascii=False, indent=2)

    def copy_domestic_bearer_config_to_clipboard(self) -> bool:
        rendered = self.build_domestic_bearer_config_text()
        if not rendered:
            return False
        return copy_text_to_macos_clipboard(rendered)

    @staticmethod
    def _extract_screenshot_grounding_summary(snap: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {
            "snapshot_id": snap.get("snapshot_id", ""),
            "format": snap.get("format", "jpeg"),
            "image_byte_length": snap.get("image_byte_length", 0),
            "image_sha256_prefix": snap.get("image_sha256_prefix", ""),
            "logical_width": snap.get("logical_width"),
            "logical_height": snap.get("logical_height"),
            "global_offset_x": snap.get("global_offset_x", 0),
            "global_offset_y": snap.get("global_offset_y", 0),
            "coordinate_scale": snap.get("coordinate_scale", 1.0),
            "ocr_coordinate_space": snap.get("ocr_coordinate_space", "global_logical"),
            "ocr_count": snap.get("ocr_count", 0),
            "ocr_text_digest": snap.get("ocr_text_digest", []),
            "ocr_layout_lines": snap.get("ocr_layout_lines", []),
            "visible_windows": snap.get("visible_windows", []),
            "grounding_guard": FAIL_CLOSED_GROUNDING_CONTRACT,
        }
        if snap.get("diagnostic_warning"):
            out["diagnostic_warning"] = snap["diagnostic_warning"]
        return out

    def _register_resources(self) -> None:
        mcp = self.mcp

        @mcp.resource("skill://app/catalog")
        def list_app_skill_resources() -> str:
            return fast_dumps(self.app_bridge.list_skills(), indent=True)

        @mcp.resource("skill://app/{name}")
        def read_app_skill_resource(name: str) -> str:
            res = self.app_bridge.get_skill(name)
            return str(res.get("content") or fast_dumps(res, indent=True))


    def _register_tools(self) -> None:
        register_mcp_tools(
            self,
            Image=Image,
            _tool_kw=_tool_kw,
            _RO_LOCAL=_RO_LOCAL,
            _RO_BROWSER=_RO_BROWSER,
            _ACT_LOCAL=_ACT_LOCAL,
            _ACT_HYBRID=_ACT_HYBRID,
            _use_native_browser_overlay_panel=_use_native_browser_overlay_panel,
        )

    def _register_http_routes(self) -> None:
        register_http_routes(self)

    def build_asgi_app(self):
        pub_netloc = urlparse(self.config.public_url).netloc
        allowed_hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*", "127.0.0.1", "localhost"]
        if pub_netloc and pub_netloc not in allowed_hosts:
            allowed_hosts.extend([pub_netloc, f"{pub_netloc}:*"])
        if self.config.tunnel_provider == "quick" and "*.trycloudflare.com" not in allowed_hosts:
            allowed_hosts.extend(["*.trycloudflare.com", "*.trycloudflare.com:*"])

        allowed_origins = list(DEFAULT_ALLOWED_WEB_ORIGINS)
        if self.config.public_url not in allowed_origins:
            allowed_origins.append(self.config.public_url)

        tsec = (
            TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=allowed_hosts,
                allowed_origins=allowed_origins,
            )
            if TransportSecuritySettings is not None
            else None
        )

        app_sig = inspect.signature(self.mcp.streamable_http_app).parameters
        kwargs: dict[str, Any] = {}
        if "streamable_http_path" in app_sig:
            kwargs["streamable_http_path"] = "/mcp"
        if "host" in app_sig:
            kwargs["host"] = self.config.host
        if tsec is not None and "transport_security" in app_sig:
            kwargs["transport_security"] = tsec
        if "stateless_http" in app_sig:
            kwargs["stateless_http"] = True

        if tsec is not None and "transport_security" not in app_sig:
            settings = getattr(self.mcp, "settings", None)
            if hasattr(settings, "transport_security"):
                settings.transport_security = tsec
        if self.config.tunnel_provider == "quick":
            if "json_response" in app_sig:
                kwargs["json_response"] = True
            elif hasattr(getattr(self.mcp, "settings", None), "json_response"):
                self.mcp.settings.json_response = True
        starlette_app = self.mcp.streamable_http_app(**kwargs)

        if self.config.enable_legacy_sse and hasattr(self.mcp, "sse_app"):
            try:
                sse_sig = inspect.signature(self.mcp.sse_app).parameters
                sse_kw: dict[str, Any] = {}
                if "sse_path" in sse_sig:
                    sse_kw["sse_path"] = "/sse"
                if "message_path" in sse_sig:
                    sse_kw["message_path"] = "/messages/"
                if "host" in sse_sig:
                    sse_kw["host"] = self.config.host
                if tsec is not None and "transport_security" in sse_sig:
                    sse_kw["transport_security"] = tsec

                sse_starlette = self.mcp.sse_app(**sse_kw)
                target_routes = getattr(getattr(starlette_app, "router", None), "routes", getattr(starlette_app, "routes", None))
                source_routes = getattr(getattr(sse_starlette, "router", None), "routes", getattr(sse_starlette, "routes", []))
                if isinstance(target_routes, list):
                    existing_paths = {getattr(r, "path", None) for r in target_routes}
                    for r in source_routes:
                        r_path = str(getattr(r, "path", ""))
                        if r_path.startswith(("/sse", "/messages")) and r_path not in existing_paths:
                            target_routes.append(r)
                            existing_paths.add(r_path)
            except Exception as e:
                logger.warning("挂载传统 /sse 兼容路由失败（仍保留 /mcp Streamable HTTP）：%s", e)

        router = getattr(starlette_app, "router", None)
        if router is not None:
            orig_lifespan = getattr(router, "lifespan_context", None)

            @contextlib.asynccontextmanager
            async def _managed_lifespan(app_obj):
                try:
                    if orig_lifespan is not None:
                        async with orig_lifespan(app_obj) as state:
                            yield state
                    else:
                        yield
                finally:
                    self.shutdown()

            router.lifespan_context = _managed_lifespan

        wrapped = SelectiveGZipASGI(
            starlette_app,
            minimum_size=1024,
            sse_keepalive_sec=self.config.sse_keepalive_sec,
        )
        return BearerBruteForceGuardASGI(
            wrapped,
            limiter=self.bearer_limiter,
            audit=self.audit,
            tunnel_provider=self.config.tunnel_provider,
        )

__all__ = [
    "__version__",
    "ProAppBridge",
    "LoginRateLimiter",
    "MultiClientOAuthProvider",
    "render_login_page",
    "resolve_login_language",
    "BrowserManager",
    "copy_text_to_macos_clipboard",
    "generate_domestic_remote_mcp_config",
    "AppConfig",
    "DEFAULT_ALLOWED_WEB_ORIGINS",
    "AuditLogger",
    "fast_dumps",
    "SandboxedFileManager",
    "FAIL_CLOSED_GROUNDING_CONTRACT",
    "HudController",
    "MacGUIEngine",
    "build_ocr_text_digest",
    "HybridPipelineRunner",
    "format_pipeline_output",
    "ExecutionMode",
    "HumanYieldInterrupt",
    "PresenceCoordinator",
    "SecurityGateway",
    "SecurityViolationError",
    "MultiAgentCoordinator",
    "SessionNamespaceASGI",
    "bind_session_id",
    "resolve_effective_session_id",
    "BearerBruteForceGuardASGI",
    "LOGIN_SECURITY_HEADERS",
    "SelectiveGZipASGI",
    "_browser_return_page",
    "extract_trusted_client_ip",
    "is_valid_login_post_origin",
    "register_http_routes",
    "register_mcp_tools",
    "logger",
    "_use_native_browser_overlay_panel",
    "_make_annotations",
    "_RO_LOCAL",
    "_RO_BROWSER",
    "_ACT_LOCAL",
    "_ACT_HYBRID",
    "_tool_kw",
    "RuntimeContainer",
]
