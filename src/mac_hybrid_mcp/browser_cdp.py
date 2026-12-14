"""基于 Playwright CDP 的多通道（Chrome / Edge / Arc / Brave / 自定义端点）浏览器驱动后端。"""

from __future__ import annotations
import socket
from typing import TYPE_CHECKING
from .browser_chromium_discovery import (
    _is_port_owned_by_chromium_channel,
    _probe_local_port,
    detect_latest_chromium_profile,
    is_real_chromium_remote_debugging_enabled,
)
from .session_mux import resolve_effective_session_id

if TYPE_CHECKING:
    from .browser import ManagedTabRegistry, SameOriginApiPacer

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import control_strings
from .browser_cache import _TrackedPageDict
from .browser_chromium_discovery import (
    _build_inpage_async_fetch_js,
    _is_same_cdp_endpoint_url,
    _normalize_ref,
    _prepare_fetch_body_and_headers,
    _truncate_fetch_payload,
    discover_local_chromium_cdp_ws,
    match_tab_by_query,
    sync_latest_chromium_profile,
)
from .browser_dom_js import (
    _EGOLITE_INPAGE_SHIELD_SYNC_JS,
    _build_check_ref_exists_js,
    build_dom_snapshot_js,
    match_rehydrated_element_ref,
    validate_safe_browser_url,
    validate_same_origin_fetch_url,
)
from .browser_flow_actions import (
    EXTENDED_ACTION_TYPES,
    execute_cdp_download_click,
    execute_cdp_extended_action_async,
    execute_cdp_smart_upload,
)
from .browser_v126_ext import (
    normalize_browser_backend_and_channel,
    resolve_dynamic_chromium_channel_spec,
    resolve_playwright_universal_locator,
)
from .presence import HumanYieldInterrupt
from .security import SecurityViolationError

class CDPPlaywrightBackend:
    """常驻异步线程的 Playwright CDP / 持久化连接池（v1.6.0 支持专属后台工作窗 newWindow:true、用户原标签白名单保护、托管标签 GC 与 DOM 引用会话隔离）。"""

    def __init__(
        self,
        endpoint: str,
        profile_dir: Path,
        upload_resolver: Callable[[str | dict[str, Any]], Path] | None = None,
        download_resolver: Callable[[str | dict[str, Any]], Path] | None = None,
        api_pacer: SameOriginApiPacer | None = None,
        tab_registry: ManagedTabRegistry | None = None,
        dedicated_ai_window: bool = True,
    ):
        self.endpoint = endpoint or "chrome"
        self._base_profile_dir = profile_dir
        self.profile_dir = profile_dir
        self.preferred_profile: str = ""
        self._active_synced_profile_dir: str = ""
        self.upload_resolver = upload_resolver
        self.download_resolver = download_resolver
        self.check_available: Callable[[], None] = lambda: None
        if api_pacer is None or tab_registry is None:
            from .browser import ManagedTabRegistry as _MTR, SameOriginApiPacer as _SOAP
            api_pacer = api_pacer if api_pacer is not None else _SOAP()
            tab_registry = tab_registry if tab_registry is not None else _MTR()
        self.api_pacer = api_pacer
        self.tab_registry = tab_registry
        self.dedicated_ai_window = bool(dedicated_ai_window)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._pw = None
        self._browser = None
        self._context = None
        self._on_slot_bound: Callable[[CDPPlaywrightBackend, str], None] | None = None
        self._pages: dict[str, Any] = _TrackedPageDict(lambda slot: self._on_slot_bound(self, slot) if self._on_slot_bound else None)
        self._ai_created_page_ids: set[int] = set()
        self._connect_lock = asyncio.Lock()
        self._create_lock = asyncio.Lock()
        self._has_dedicated_cdp_window = False
        self._is_isolated_ai_profile = False
        self.active_profile_name: str = ""
        self._popup_seq = 0
        self.on_shield_event: Callable[..., None] | None = None
        self.on_cdp_approval_needed: Callable[[bool], None] | None = None
        self.use_native_window_shield: bool = False
        self._ai_browser_window_id: int | None = None
        self._ai_window_bounds_hint: tuple[int, int, int, int] | None = None
        self._ref_catalog: dict[str, dict[str, dict[str, Any]]] = {}
        self._last_used_mono: float = time.monotonic()
        self._shutdown_called: bool = False

    def touch_activity(self) -> None:
        self._last_used_mono = time.monotonic()

    def shutdown(self, timeout: float = 3.0) -> None:
        """幂等关闭当前连接池的后台事件循环与 Playwright 驱动子进程（连接真实外部 CDP 浏览器时仅断开驱动，绝不误关用户浏览器）。"""
        with self._lock:
            loop = self._loop
            thread = self._thread
            self._loop = None
            self._thread = None
            self._shutdown_called = True

        if loop is not None and loop.is_running():
            async def _close_async() -> None:
                try:
                    if getattr(self, "_is_isolated_ai_profile", False) and self._context is not None:
                        await self._context.close()
                except Exception:
                    pass
                try:
                    if self._pw is not None:
                        await self._pw.stop()
                except Exception:
                    pass

            try:
                fut = asyncio.run_coroutine_threadsafe(_close_async(), loop)
                fut.result(timeout=max(0.2, float(timeout) * 0.6))
            except Exception:
                pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass

        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.2, float(timeout) * 0.4))

        self._pages.clear()
        self._ref_catalog.clear()
        self._context = None
        self._browser = None
        self._pw = None

    def has_active_open_pages(self) -> bool:
        return any(p is not None and not p.is_closed() for p in self._pages.values())

    def configure_target(self, channel_hint: str = "", profile: str = "") -> None:
        """切换目标 Chromium 浏览器通道或 Profile；若当前单池已有活动标签无法原地切换，明确报错拒绝静默串台。"""
        if channel_hint:
            _, norm_ch = normalize_browser_backend_and_channel(channel_hint, default_channel=self.endpoint or "chrome")
            if str(self.endpoint).startswith(("ws://", "wss://", "http://", "https://")):
                if (
                    norm_ch
                    and norm_ch not in ("", "auto", "chrome", "cdp")
                    and not _is_same_cdp_endpoint_url(norm_ch, str(self.endpoint))
                    and not _is_same_cdp_endpoint_url(channel_hint, str(self.endpoint))
                ):
                    raise RuntimeError(f"当前 CDP 端点已固定为 {self.endpoint}，无法切换至浏览器 {norm_ch!r}")
            elif norm_ch and norm_ch != self.endpoint:
                if self.has_active_open_pages():
                    raise RuntimeError(
                        f"当前 CDP 连接池 ({self.endpoint}) 存在活动页面，拒绝静默回退旧浏览器，无法原地切换至 {norm_ch!r}"
                    )
                self.endpoint = norm_ch
                self.profile_dir = (
                    self._base_profile_dir
                    if norm_ch == "chrome"
                    else self._base_profile_dir.parent / f".browser_profile_{norm_ch}"
                )
                self._context = None
                self._browser = None
        clean_prof = str(profile or "").strip()
        if clean_prof and clean_prof != self.preferred_profile:
            if self.has_active_open_pages():
                raise RuntimeError(
                    f"当前 CDP 连接池 ({self.endpoint}, profile={self.preferred_profile or 'default'}) 存在活动页面，无法原地切换至 Profile {clean_prof!r}"
                )
            self.preferred_profile = clean_prof
            if getattr(self, "_is_isolated_ai_profile", False):
                self._context = None
                self._browser = None

    def _emit_shield_event(self, ev_name: str, window_id: int | None = None) -> None:
        cb = self.on_shield_event
        if cb is None:
            return
        try:
            cb(ev_name, window_id)
        except TypeError:
            cb(ev_name)

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is None:
                loop = asyncio.new_event_loop()
                t = threading.Thread(target=loop.run_forever, name="mcp-cdp-pool", daemon=True)
                t.start()
                self._loop = loop
                self._thread = t
            return self._loop

    def _run(self, coro, timeout: float = 60.0):
        pending = asyncio.run_coroutine_threadsafe(coro, self._ensure_loop())
        try:
            return pending.result(timeout=timeout)
        except TimeoutError:
            pending.cancel()
            raise

    def _whitelist_existing_pages(self, ctx) -> None:
        if getattr(self, "_is_isolated_ai_profile", False):
            return
        for p in getattr(ctx, "pages", []) or []:
            if id(p) not in self._ai_created_page_ids:
                self.tab_registry.protect_user_tab("cdp", str(id(p)))

    async def _ensure_context(self):
        async with self._connect_lock:
            return await self._connect_context()

    async def _maybe_launch_real_macos_chrome_for_cdp(self, ep: str) -> str:
        if sys.platform != "darwin":
            return ""
        if os.environ.get("MCP_ATTACH_REAL_CHROME", "true").strip().lower() in ("0", "false", "no"):
            return ""
        _, norm_ep = normalize_browser_backend_and_channel(ep, default_channel="chrome")
        app_bundle = resolve_dynamic_chromium_channel_spec(norm_ep)["app_bundle"]
        if not Path(app_bundle).is_dir():
            return ""
        if not is_real_chromium_remote_debugging_enabled(channel_hint=ep):
            return ""
        prev_front = None
        try:
            import AppKit
            prev_front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        except Exception:
            prev_front = None
        try:
            subprocess.run(
                ["/usr/bin/open", "-g", "-j", "-a", app_bundle],
                capture_output=True,
                timeout=5,
                check=False,
            )
            for _ in range(40):
                await asyncio.sleep(0.08)
                ws = discover_local_chromium_cdp_ws(channel_hint=ep)
                if ws:
                    return ws
        except Exception:
            return ""
        finally:
            if prev_front is not None:
                try:
                    import AppKit
                    cur_f = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
                    if cur_f is not None and int(cur_f.processIdentifier()) != int(prev_front.processIdentifier()):
                        if not prev_front.isTerminated():
                            prev_front.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
                except Exception:
                    pass
        return ""

    async def _connect_context(self):
        ep = self.endpoint
        is_direct_url = ep.startswith(("http://", "https://", "ws://", "wss://"))
        had_prior_isolated_ctx = bool(self._context is not None and getattr(self, "_is_isolated_ai_profile", False))

        if had_prior_isolated_ctx and not is_direct_url:
            active_open_ai = [p for p in self._pages.values() if p is not None and not p.is_closed()]
            if not active_open_ai:
                real_ws_now = discover_local_chromium_cdp_ws(channel_hint=ep)
                if real_ws_now:
                    # 仅先解除内存绑定去尝试直连真实 Chrome，待真实 CDP 握手成功后再清理旧影子进程，杜绝连接被拒时丢失影子登录态
                    self._context = None
                    self._browser = None
                else:
                    sync_enabled_live = os.environ.get("MCP_SYNC_CHROME_PROFILE", "true").strip().lower() not in ("0", "false", "no")
                    live_probe = sync_latest_chromium_profile(self.profile_dir, channel_hint=ep, preferred_profile=(self.preferred_profile or None)) if sync_enabled_live else None
                    if live_probe and (live_probe.get("changed") or live_probe.get("cookies_updated")):
                        try:
                            subprocess.run(
                                ["/usr/bin/pkill", "-f", "--", f"--user-data-dir={str(self.profile_dir)}"],
                                capture_output=True,
                                timeout=3,
                                check=False,
                            )
                            await asyncio.sleep(0.30)
                        except Exception:
                            pass
                        self._context = None
                        self._browser = None
                        self._pages.clear()
                        self._ai_created_page_ids.clear()
                        self._has_dedicated_cdp_window = False
                        self._ai_browser_window_id = None
                        self._ai_window_bounds_hint = None

        if self._context is not None:
            try:
                _ = self._context.pages
                self._whitelist_existing_pages(self._context)
                return self._context
            except Exception:
                self._context = None
                self._browser = None
                self._has_dedicated_cdp_window = False
                self._ai_browser_window_id = None
                self._ai_window_bounds_hint = None

        from playwright.async_api import async_playwright

        if self._pw is None:
            self._pw = await async_playwright().start()

        connect_candidates: list[str] = []
        if is_direct_url:
            connect_candidates.append(ep)
        else:
            discovered = discover_local_chromium_cdp_ws(channel_hint=ep)
            if not discovered:
                discovered = await self._maybe_launch_real_macos_chrome_for_cdp(ep)
            if discovered:
                connect_candidates.append(discovered)
            connect_candidates.append(ep)

        for cand in connect_candidates:
            if not cand.startswith(("http://", "https://", "ws://", "wss://")):
                continue
            prompted_approval = False
            prev_front_before_approval = None
            conn_task = asyncio.create_task(self._pw.chromium.connect_over_cdp(cand, timeout=35000))
            try:
                done_fast, _ = await asyncio.wait({conn_task}, timeout=0.60)
                if not done_fast and sys.platform == "darwin" and cand.startswith("ws://127.0.0.1:"):
                    prompted_approval = True
                    if self.on_cdp_approval_needed is not None:
                        try:
                            self.on_cdp_approval_needed(True)
                        except Exception:
                            pass
                    try:
                        import AppKit
                        ws_ak = AppKit.NSWorkspace.sharedWorkspace()
                        prev_front_before_approval = ws_ak.frontmostApplication()
                        for r_app in ws_ak.runningApplications() or []:
                            bid = str(r_app.bundleIdentifier() or "")
                            if bid in ("com.google.Chrome", "com.brave.Browser", "com.microsoft.edgemac", "company.thebrowser.Browser"):
                                r_app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
                                break
                    except Exception:
                        pass
                self._browser = await conn_task
                if prompted_approval:
                    if self.on_cdp_approval_needed is not None:
                        try:
                            self.on_cdp_approval_needed(False)
                        except Exception:
                            pass
                    if prev_front_before_approval is not None:
                        try:
                            import AppKit
                            if not prev_front_before_approval.isTerminated():
                                prev_front_before_approval.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
                        except Exception:
                            pass
                if had_prior_isolated_ctx:
                    try:
                        subprocess.run(
                            ["/usr/bin/pkill", "-f", "--", f"--user-data-dir={str(self.profile_dir)}"],
                            capture_output=True,
                            timeout=3,
                            check=False,
                        )
                    except Exception:
                        pass
                    self._pages.clear()
                    self._ai_created_page_ids.clear()
                    self._has_dedicated_cdp_window = False
                    self._ai_browser_window_id = None
                    self._ai_window_bounds_hint = None
                contexts = self._browser.contexts
                self._context = contexts[0] if contexts else await self._browser.new_context()
                self._is_isolated_ai_profile = False
                real_info = detect_latest_chromium_profile(channel_hint=ep)
                if real_info:
                    p_dir = str(real_info.get("profile_dir_name") or "")
                    p_disp = str(real_info.get("display_name") or p_dir)
                    base_lbl = f"{p_dir} ({p_disp})" if (p_disp and p_disp != p_dir) else p_dir
                    self.active_profile_name = f"{base_lbl} · 真实登录态"
                self._whitelist_existing_pages(self._context)
                return self._context
            except Exception:
                if not conn_task.done():
                    conn_task.cancel()
                if prompted_approval and self.on_cdp_approval_needed is not None:
                    try:
                        self.on_cdp_approval_needed(False)
                    except Exception:
                        pass
                continue

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._is_isolated_ai_profile = True
        _, norm_ch = normalize_browser_backend_and_channel(ep, default_channel="chrome")
        ch_spec = resolve_dynamic_chromium_channel_spec(norm_ch)
        target_app_bundle = ch_spec["app_bundle"]
        sync_enabled = os.environ.get("MCP_SYNC_CHROME_PROFILE", "true").strip().lower() not in ("0", "false", "no")
        synced_prof = (
            sync_latest_chromium_profile(
                self.profile_dir,
                channel_hint=norm_ch,
                preferred_profile=(self.preferred_profile or None),
            )
            if sync_enabled
            else None
        )
        prof_dir_name = str(synced_prof["profile_dir_name"]) if synced_prof else ""
        profile_switched = bool(
            prof_dir_name and self._active_synced_profile_dir and prof_dir_name != self._active_synced_profile_dir
        )
        if synced_prof:
            disp = str(synced_prof.get("display_name") or prof_dir_name)
            self.active_profile_name = f"{prof_dir_name} ({disp})" if disp != prof_dir_name else prof_dir_name
            self._active_synced_profile_dir = prof_dir_name
        if sys.platform == "darwin" and Path(target_app_bundle).is_dir():
            try:
                port_file = self.profile_dir / ".mcp_bg_cdp_port"
                bg_port = 0
                if port_file.is_file():
                    try:
                        cand_p = int(port_file.read_text().strip())
                        if _probe_local_port("127.0.0.1", cand_p) and _is_port_owned_by_chromium_channel(cand_p, norm_ch):
                            bg_port = cand_p
                    except Exception:
                        bg_port = 0
                active_open_ai_now = [p for p in self._pages.values() if p is not None and not p.is_closed()]
                if bg_port != 0 and (
                    (profile_switched and not active_open_ai_now)
                    or (
                        synced_prof
                        and (
                            synced_prof.get("changed")
                            or (synced_prof.get("cookies_updated") and not active_open_ai_now)
                        )
                    )
                ):
                    try:
                        subprocess.run(
                            ["/usr/bin/pkill", "-f", "--", f"--user-data-dir={str(self.profile_dir)}"],
                            capture_output=True, timeout=3, check=False,
                        )
                        await asyncio.sleep(0.35)
                    except Exception:
                        pass
                    bg_port = 0
                if bg_port == 0:
                    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s_ep:
                        s_ep.bind(("127.0.0.1", 0))
                        bg_port = int(s_ep.getsockname()[1])
                    port_file.write_text(str(bg_port), encoding="utf-8")
                    chrome_args = [
                        "/usr/bin/open", "-g", "-j", "-n", "-a", target_app_bundle, "--args",
                        f"--remote-debugging-port={bg_port}",
                        f"--user-data-dir={str(self.profile_dir)}",
                    ]
                    if prof_dir_name:
                        chrome_args.append(f"--profile-directory={prof_dir_name}")
                    chrome_args.extend([
                        "--no-first-run", "--no-default-browser-check",
                        "--disable-background-timer-throttling",
                        "--disable-backgrounding-occluded-windows",
                        "--disable-renderer-backgrounding",
                        "about:blank",
                    ])
                    subprocess.run(chrome_args, capture_output=True, timeout=8, check=False)
                    # Cold-starting Chrome from closed state can take 2.5-5.0s; wait up to 8.0s so we never collide on SingletonLock!
                    for _ in range(100):
                        await asyncio.sleep(0.08)
                        if _probe_local_port("127.0.0.1", bg_port):
                            break
                self._browser = await self._pw.chromium.connect_over_cdp(f"http://127.0.0.1:{bg_port}")
                contexts = self._browser.contexts
                self._context = contexts[0] if contexts else await self._browser.new_context()
                return self._context
            except Exception:
                # Terminate any half-booted background browser holding SingletonLock before falling back
                try:
                    subprocess.run(
                        ["/usr/bin/pkill", "-f", "--", f"--user-data-dir={str(self.profile_dir)}"],
                        capture_output=True, timeout=3, check=False,
                    )
                    await asyncio.sleep(0.35)
                except Exception:
                    pass
                self._browser = None
                self._context = None

        channel = ep if ep in ("chrome", "msedge", "chrome-beta") else None
        prev_front_app = None
        if sys.platform == "darwin":
            try:
                import AppKit
                prev_front_app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
            except Exception:
                prev_front_app = None
        self._context = await self._pw.chromium.launch_persistent_context(
            user_data_dir=str(self.profile_dir),
            channel=channel,
            headless=False,
            args=[
                *([f"--profile-directory={prof_dir_name}"] if prof_dir_name else []),
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-timer-throttling",
                "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding",
            ],
        )
        if prev_front_app is not None:
            try:
                import AppKit
                cur_front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
                if cur_front is not None and int(cur_front.processIdentifier()) != int(prev_front_app.processIdentifier()):
                    if not prev_front_app.isTerminated():
                        prev_front_app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
            except Exception:
                pass
        return self._context

    async def _open_ai_managed_page_async(self, init_url: str = "about:blank"):
        async with self._create_lock:
            self.check_available()
            return await self._create_ai_page(init_url)

    def dismiss_shields(self, *, immediate: bool = False, stopped: bool = False) -> None:
        """Drop web hit targets on a global handoff or release without blocking the caller thread."""
        loop = self._loop
        if not loop or not loop.is_running():
            return

        async def clear():
            pages = set(self._pages.values())
            await asyncio.gather(
                *(
                    self._sync_inpage_shield(page, remove=True, immediate=immediate, stopped=stopped)
                    for page in pages
                ),
                return_exceptions=True,
            )

        if loop.is_running() and not loop.is_closed():
            loop.call_soon_threadsafe(lambda: asyncio.create_task(clear()))

    def set_takeover_state(self, takeover: bool, window_id: int | None = None) -> None:
        """同步 ⌃⌥Space 热键或菜单栏触发的接管/交还状态至浏览器内嵌流光护盾（实时切换 Tier 1 / Tier 2 流光动画）。"""
        tk = bool(takeover)
        target_wid = int(window_id) if (window_id is not None and int(window_id) > 0) else None
        matched_pages: list[Any] = []
        for p in set(self._pages.values()):
            if p is None or p.is_closed():
                continue
            p_wid = int(getattr(p, "_mcp_cg_window_id", 0) or 0)
            if target_wid is not None and p_wid > 0 and p_wid != target_wid:
                continue
            p._mcp_taken = tk
            if getattr(p, "_mcp_shield_active", False):
                matched_pages.append(p)

        loop = self._loop
        if not matched_pages or not loop or not loop.is_running() or loop.is_closed():
            return

        async def _push_takeover():
            lang = control_strings.language()
            for pg in matched_pages:
                if pg.is_closed():
                    continue
                step = str(getattr(pg, "_mcp_last_step", "") or "正在浏览网页")
                cfg = {
                    "lang": lang,
                    "stepLabel": control_strings.label(step, lang),
                    "ripple": False,
                    "takeover": bool(getattr(pg, "_mcp_taken", False)),
                }
                try:
                    await pg.evaluate(_EGOLITE_INPAGE_SHIELD_SYNC_JS, cfg)
                except Exception:
                    pass

        loop.call_soon_threadsafe(lambda: asyncio.create_task(_push_takeover()))

    def _check_page_control(self, page):
        self.check_available()
        if page is not None and getattr(page, "_mcp_taken", False) is True:
            raise HumanYieldInterrupt("此网页已由用户接管，请等待用户交还给 AI")

    async def _sync_inpage_shield(
        self,
        page,
        step_label: str = "正在浏览网页",
        cursor_xy: tuple[float, float] | None = None,
        ripple: bool = False,
        remove: bool = False,
        *,
        auto_hook: bool = False,
        immediate: bool = False,
        stopped: bool = False,
    ) -> None:
        if auto_hook and self.use_native_window_shield and not remove:
            return
        if page is None or page.is_closed():
            return
        try:
            if remove:
                page._mcp_taken = False
                page._mcp_shield_active = False
                rm_cfg: dict[str, Any] = {"remove": True}
                if immediate:
                    rm_cfg["immediate"] = True
                if stopped:
                    rm_cfg["stopped"] = True
                await page.evaluate(_EGOLITE_INPAGE_SHIELD_SYNC_JS, rm_cfg)
                return
            self.check_available()
            page._mcp_shield_active = True
            page._mcp_last_step = step_label
            if not getattr(page, "_mcp_shield_bound", False):
                if hasattr(page, "expose_function"):
                    async def _bridge(ev_name: str):
                        # A tab may yield its own actions. It must never resume other windows.
                        wid_hint = int(getattr(page, "_mcp_cg_window_id", 0) or 0)
                        if ev_name == "takeover_window":
                            page._mcp_taken = True
                            if wid_hint > 0:
                                self._emit_shield_event("takeover_window", wid_hint)
                        elif ev_name == "release_takeover":
                            page._mcp_taken = False
                            if wid_hint > 0:
                                self._emit_shield_event("release_takeover", wid_hint)
                        elif ev_name == "cancel":
                            page._mcp_shield_active = False
                            self._emit_shield_event("cancel", wid_hint if wid_hint > 0 else None)
                    try:
                        await page.expose_function("__mcpShieldBridge", _bridge)
                        page._mcp_shield_bound = True
                        if hasattr(page, "on"):
                            async def restore_shield_on_nav():
                                # Preserve embedded window aura and takeover state across full-page navigations.
                                if getattr(page, "_mcp_shield_active", False) is True or getattr(page, "_mcp_taken", False) is True:
                                    try:
                                        await self._sync_inpage_shield(
                                            page,
                                            step_label=str(getattr(page, "_mcp_last_step", "") or "正在浏览网页"),
                                            auto_hook=True,
                                        )
                                    except HumanYieldInterrupt:
                                        pass
                            page.on("domcontentloaded", restore_shield_on_nav)
                    except Exception:
                        return
            lang = control_strings.language()
            cfg: dict[str, Any] = {
                "lang": lang,
                "stepLabel": control_strings.label(step_label, lang),
                "ripple": bool(ripple),
                "takeover": getattr(page, "_mcp_taken", False) is True,
            }
            if cursor_xy is not None:
                cfg["cursorX"] = round(float(cursor_xy[0]), 1)
                cfg["cursorY"] = round(float(cursor_xy[1]), 1)
            self.check_available()
            await page.evaluate(_EGOLITE_INPAGE_SHIELD_SYNC_JS, cfg)
        except HumanYieldInterrupt:
            raise
        except Exception:
            pass

    async def _create_ai_page(self, init_url: str):
        ctx = await self._ensure_context()
        target_url = init_url if (init_url and init_url != 'about:blank') else 'about:blank'
        open_before = [p for p in ctx.pages if not p.is_closed()]

        if getattr(self, '_is_isolated_ai_profile', False):
            bound_set = set(self._pages.values())
            for cand_p in open_before:
                if cand_p not in bound_set and cand_p.url in ('about:blank', 'chrome://newtab/', ''):
                    self._ai_created_page_ids.add(id(cand_p))
                    self._has_dedicated_cdp_window = True
                    if target_url != 'about:blank':
                        await cand_p.goto(target_url, wait_until='domcontentloaded', timeout=45000)
                        await self._sync_inpage_shield(cand_p, step_label='正在打开网页', auto_hook=True)
                    return cand_p

        if self._has_dedicated_cdp_window and not any(id(p) in self._ai_created_page_ids for p in open_before):
            self._has_dedicated_cdp_window = False
            self._ai_browser_window_id = None
            self._ai_window_bounds_hint = None

        other_native_app_front = False
        prev_front_app = None
        if sys.platform == 'darwin':
            try:
                import AppKit
                fa = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
                if fa is not None:
                    prev_front_app = fa
                    fn_low = f"{fa.localizedName() or ''} {fa.bundleIdentifier() or ''}".lower()
                    if not any(k in fn_low for k in ('chrome', 'chromium', 'edge', 'brave', 'arc')):
                        other_native_app_front = True
            except Exception:
                pass

        if self.dedicated_ai_window and (not self._has_dedicated_cdp_window):
            try:
                before_set = set(open_before)
                cdp_sess = None
                if self._browser is not None:
                    cdp_sess = await self._browser.new_browser_cdp_session()
                elif open_before:
                    cdp_sess = await ctx.new_cdp_session(open_before[0])
                if cdp_sess is not None:
                    try:
                        created = await cdp_sess.send(
                            'Target.createTarget',
                            {'url': target_url, 'newWindow': True, 'background': True},
                        )
                        try:
                            win_info = await cdp_sess.send('Browser.getWindowForTarget', {'targetId': created['targetId']})
                            self._ai_browser_window_id = int(win_info.get('windowId', 0)) or None
                            wb = win_info.get('bounds') if isinstance(win_info, dict) else None
                            if isinstance(wb, dict) and wb.get('width') and wb.get('height'):
                                self._ai_window_bounds_hint = (
                                    int(wb.get('left', 0)),
                                    int(wb.get('top', 0)),
                                    int(wb.get('width', 0)),
                                    int(wb.get('height', 0)),
                                )
                        except Exception:
                            pass
                    finally:
                        await cdp_sess.detach()
                    if other_native_app_front and prev_front_app is not None:
                        try:
                            import AppKit
                            cur_fa = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
                            if cur_fa is not None and int(cur_fa.processIdentifier()) != int(prev_front_app.processIdentifier()):
                                if not prev_front_app.isTerminated():
                                    prev_front_app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
                        except Exception:
                            pass
                    for _ in range(45):
                        await asyncio.sleep(0.03)
                        added = [p for p in ctx.pages if p not in before_set and not p.is_closed()]
                        for page in added:
                            matched = len(added) == 1
                            if not matched:
                                probe = await ctx.new_cdp_session(page)
                                try:
                                    info = await probe.send('Target.getTargetInfo')
                                    matched = info['targetInfo']['targetId'] == created['targetId']
                                finally:
                                    await probe.detach()
                            if matched:
                                self._ai_created_page_ids.add(id(page))
                                self._has_dedicated_cdp_window = True
                                await self._sync_inpage_shield(page, step_label='正在打开网页', auto_hook=True)
                                return page
            except Exception:
                pass

        page = await ctx.new_page()
        self._ai_created_page_ids.add(id(page))
        self._has_dedicated_cdp_window = True
        if target_url != 'about:blank':
            await page.goto(target_url, wait_until='domcontentloaded', timeout=45000)
        await self._sync_inpage_shield(page, step_label='正在打开网页', auto_hook=True)
        return page

    async def _close_evicted_slots_async(
        self,
        evicted: list[dict[str, Any]],
        *,
        explicit_cleanup: bool = False,
        sweep_all_ai: bool = False,
    ) -> int:
        closed = 0
        seen_pages: set[int] = set()

        async def _close_single_ai_page(p_obj) -> bool:
            pid_mem = id(p_obj)
            if pid_mem in seen_pages:
                return False
            is_isolated = bool(getattr(self, "_is_isolated_ai_profile", False))
            if (not is_isolated) and (pid_mem not in self._ai_created_page_ids):
                return False
            if self.tab_registry.is_user_protected("cdp", str(pid_mem)):
                return False
            seen_pages.add(pid_mem)
            try:
                if not p_obj.is_closed():
                    with contextlib.suppress(Exception):
                        await self._sync_inpage_shield(p_obj, remove=True, immediate=True)
                    open_now = [x for x in (self._context.pages if self._context else []) if not x.is_closed()]
                    if (not explicit_cleanup) and is_isolated and len(open_now) <= 1:
                        await p_obj.goto("about:blank")
                    else:
                        await p_obj.close()
                    self._ai_created_page_ids.discard(pid_mem)
                    return True
            except Exception:
                self._ai_created_page_ids.discard(pid_mem)
            return False

        import contextlib
        for item in evicted:
            slot = str(item.get("slot_tab_id", ""))
            p = self._pages.pop(slot, None)
            self._ref_catalog.pop(slot, None)
            if p is not None and await _close_single_ai_page(p):
                closed += 1

        if sweep_all_ai and self._context is not None:
            is_isolated = bool(getattr(self, "_is_isolated_ai_profile", False))
            for cand_p in list(getattr(self._context, "pages", []) or []):
                if cand_p is None or cand_p.is_closed():
                    continue
                if is_isolated or (id(cand_p) in self._ai_created_page_ids):
                    if await _close_single_ai_page(cand_p):
                        closed += 1
            for s_key, s_page in list(self._pages.items()):
                if s_page is None or s_page.is_closed() or id(s_page) in seen_pages:
                    self._pages.pop(s_key, None)
                    self._ref_catalog.pop(s_key, None)

        if self._context is not None:
            rem_open = [x for x in (getattr(self._context, "pages", []) or []) if not x.is_closed()]
            rem_ai = [x for x in rem_open if id(x) in self._ai_created_page_ids]
            if not rem_ai:
                self._has_dedicated_cdp_window = False
                self._ai_browser_window_id = None
            if explicit_cleanup and getattr(self, "_is_isolated_ai_profile", False) and not rem_open:
                self._context = None
                self._browser = None
        return closed

    @staticmethod
    async def _resolve_locator_across_frames(page, selector: str, ref_num: str = "", ref_attr: str = "data-mcp-ref"):
        loc, found, _ = await resolve_playwright_universal_locator(page, selector, ref_num=ref_num, ref_attr=ref_attr)
        return loc, found

    async def _list_tabs_async(self) -> list[dict[str, Any]]:
        ctx = await self._ensure_context()
        tabs = []
        open_pages = [p for p in ctx.pages if not p.is_closed()]
        for idx, p in enumerate(open_pages):
            try:
                title = await p.title()
            except Exception:
                title = ""
            tabs.append(
                {
                    "index": idx,
                    "title": title,
                    "url": p.url,
                    "ai_managed": id(p) in self._ai_created_page_ids,
                }
            )
        return tabs

    async def _get_page(self, tab_id: str = "default", switch_query: str = ""):
        ctx = await self._ensure_context()
        open_pages = [p for p in ctx.pages if not p.is_closed()]

        if switch_query:
            tabs = await self._list_tabs_async()
            hit = match_tab_by_query(tabs, switch_query)
            if hit is None:
                raise ValueError(f"未在已打开的 {len(tabs)} 个标签页中找到匹配 {switch_query!r} 的页面")
            if hit >= len(open_pages) or open_pages[hit].is_closed() or open_pages[hit].url != tabs[hit]["url"]:
                raise ValueError("页面已变化，请重新选择标签")
            if any(p is open_pages[hit] and slot != tab_id for slot, p in self._pages.items()):
                raise ValueError("此标签已由其他槽位使用，请使用同一个 shared: 槽位或新建标签")
            self._pages[tab_id] = open_pages[hit]
            return self._pages[tab_id]

        page = self._pages.get(tab_id)
        if page is not None and not page.is_closed():
            return page
        if ":" in tab_id:
            raise ValueError("任务尚未绑定标签，请先 new_tab 或显式 switch_tab")
        if open_pages:
            self._pages[tab_id] = open_pages[-1]
            return self._pages[tab_id]
        page = await self._open_ai_managed_page_async("about:blank")
        self._pages[tab_id] = page
        self.tab_registry.register_ai_tab(
            backend="cdp",
            slot_tab_id=tab_id,
            session_id=resolve_effective_session_id(),
            native_identity=str(id(page)),
        )
        return page

    def snapshot(
        self,
        tab_id: str = "default",
        list_tabs: bool = True,
        switch_to_tab: str = "",
        ref_attr: str = "data-mcp-ref",
        scope: str = "viewport",
    ) -> dict[str, Any]:
        snap_js = build_dom_snapshot_js(ref_attr, scope=scope)

        async def _op():
            evicted = self.tab_registry.touch("cdp", tab_id)
            if evicted:
                await self._close_evicted_slots_async(evicted)
            if ":" in tab_id and not switch_to_tab and (tab_id not in self._pages or self._pages[tab_id].is_closed()):
                return {"backend": "cdp", "tab_id": tab_id, "needs_tab": True,
                        "hint": "请选择 switch_to_tab 或 new_tab",
                        "open_tabs": await self._list_tabs_async() if list_tabs else []}
            page = await self._get_page(tab_id, switch_query=switch_to_tab)
            self._check_page_control(page)
            await self._sync_inpage_shield(page, step_label='正在浏览网页', auto_hook=True)
            data = await page.evaluate(snap_js)
            if isinstance(data, dict) and isinstance(data.get("elements"), list):
                self._ref_catalog[tab_id] = {str(el.get("ref", "")).lstrip("@"): dict(el) for el in data["elements"] if el.get("ref")}
            data["backend"] = "cdp"
            data["tab_id"] = tab_id
            if list_tabs:
                data["open_tabs"] = await self._list_tabs_async()
            return data

        return self._run(_op())

    def resolve_safe_upload_files(self, action: dict[str, Any]) -> list[str]:
        if self.upload_resolver is None:
            raise SecurityViolationError("安全沙盒拦截：浏览器上传解析器未绑定，已拒绝上传本地文件")

        raw_specs: list[str | dict[str, Any]] = []
        if action.get("files"):
            raw_specs.extend(action["files"])
        elif action.get("file"):
            raw_specs.append(action["file"])
        elif action.get("rel_path"):
            raw_specs.append({"root": action.get("root", "workspace"), "rel_path": action["rel_path"]})

        if not raw_specs:
            raise ValueError("upload 动作需要提供 file / files 或 root + rel_path")
        return [str(self.upload_resolver(spec)) for spec in raw_specs]

    def execute_action(
        self,
        action: dict[str, Any],
        tab_id: str = "default",
        session_id: str = "local",
        ref_attr: str = "data-mcp-ref",
    ) -> dict[str, Any]:
        act_name = str(action.get("type") or ("script" if action.get("script") else "")).strip().lower()
        if act_name == "cleanup_ai_tabs":
            scope = str(action.get("scope", "session")).strip().lower() or "session"
            targets = self.tab_registry.pop_cleanup_targets(backend="cdp", scope=scope, session_id=session_id)
            closed_n = self._run(
                self._close_evicted_slots_async(
                    targets,
                    explicit_cleanup=True,
                    sweep_all_ai=(scope == "all"),
                )
            )
            return {"ok": True, "type": act_name, "scope": scope, "closed_ai_tabs": closed_n, "user_tabs_untouched": True}

        self._check_page_control(self._pages.get(tab_id))
        if act_name in ("goto", "navigate") or (act_name == "new_tab" and action.get("url")):
            validate_safe_browser_url(str(action.get("url", "")))
        has_upload_files = bool(action.get("files") or action.get("file") or (act_name in ("upload", "set_files") and action.get("rel_path")))
        pre_validated_uploads = self.resolve_safe_upload_files(action) if (act_name in ("upload", "set_files") or (act_name in ("page_script", "cli_script", "flow_script", "script", "ego_script") and has_upload_files)) else []
        if act_name == "list_profiles":
            return self._run(
                execute_cdp_extended_action_async(
                    self, action, tab_id, session_id, ref_attr, download_resolver=self.download_resolver
                )
            )

        if act_name == "fetch_json":
            cur_url = self._run(self._get_page_url_async(tab_id))
            origin, resolved_url, path_key = validate_same_origin_fetch_url(str(action.get("url", "")), cur_url)
            method, headers, body_str, headers_sig = _prepare_fetch_body_and_headers(action)
            scope = json.dumps(["cdp", session_id, tab_id, headers_sig])
            headers_sig = hashlib.sha256(scope.encode()).hexdigest()
            rem_cd = self.api_pacer.check_cooldown(origin, path_key)
            if rem_cd > 0:
                return {
                    "ok": False,
                    "type": act_name,
                    "status": 429,
                    "rate_limited": True,
                    "cooldown_remaining_sec": rem_cd,
                    "error": f"防限流熔断保护中：距离 {path_key} 冷却结束还剩 {rem_cd}s，已拦截本次请求防止触发账号封禁",
                }
            use_cache = bool(action.get("use_cache", True)) and method == "GET"
            cache_ttl = float(action["cache_ttl_sec"]) if "cache_ttl_sec" in action else None
            if use_cache and (cache_ttl is None or cache_ttl > 0):
                cached = self.api_pacer.get_cached(origin, resolved_url, headers_sig)
                if cached is not None:
                    return cached

            paced_ms = self.api_pacer.acquire_human_pace(origin, human_pace=bool(action.get("human_pace", True)))
            # Another task may receive Retry-After while this request is waiting.
            remaining = self.api_pacer.check_cooldown(origin, path_key)
            if remaining:
                return {"ok": False, "type": "fetch_json", "status": 429, "rate_limited": True,
                        "cooldown_remaining_sec": remaining, "error": "服务端要求稍后再试"}
            self.check_available()
            fetch_js = _build_inpage_async_fetch_js(
                resolved_url=resolved_url,
                method=method,
                headers=headers,
                body_str=body_str,
                timeout_ms=int(action.get("timeout_ms", 15000)),
            )

            async def _do_fetch():
                page = await self._get_page(tab_id)
                return await page.evaluate(fetch_js)

            raw_resp = self._run(_do_fetch())
            status = int(raw_resp.get("status", 0))
            parsed_data, is_trunc = _truncate_fetch_payload(
                str(raw_resp.get("bodyText", "")),
                str(raw_resp.get("contentType", "")),
                max_chars=int(action.get("max_chars", 16000)),
            )
            record: dict[str, Any] = {
                "ok": bool(raw_resp.get("ok")),
                "type": act_name,
                "method": method,
                "url": resolved_url,
                "status": status,
                "paced_delay_ms": paced_ms,
                "cached": False,
                "truncated": is_trunc,
                "result": parsed_data,
            }
            return self.api_pacer.record_response(
                origin=origin,
                path_key=path_key,
                resolved_url=resolved_url,
                method=method,
                headers_sig=headers_sig,
                status=status,
                retry_after_header=str(raw_resp.get("retryAfter", "")),
                response_record=record,
                cache_ttl_sec=cache_ttl if use_cache else 0.0,
            )

        async def _op():
            act = act_name
            evicted = self.tab_registry.touch("cdp", tab_id)
            if evicted:
                await self._close_evicted_slots_async(evicted)

            if act == "switch_tab":
                q = str(action.get("query") or action.get("index", ""))
                page = await self._get_page(tab_id, switch_query=q)
                return {"ok": True, "type": act, "url": page.url, "title": await page.title()}

            if act in ("goto", "navigate") and ":" in tab_id and tab_id not in self._pages:
                act = "new_tab"
            if act == "new_tab":
                safe_u = validate_safe_browser_url(str(action["url"])) if action.get("url") else "about:blank"
                page = await self._open_ai_managed_page_async(safe_u)
                self._pages[tab_id] = page
                ev_new = self.tab_registry.register_ai_tab(
                    backend="cdp",
                    slot_tab_id=tab_id,
                    session_id=session_id,
                    native_identity=str(id(page)),
                )
                auto_closed = await self._close_evicted_slots_async(ev_new) if ev_new else 0
                return {
                    "ok": True,
                    "type": act,
                    "url": page.url,
                    "dedicated_ai_window": self._has_dedicated_cdp_window,
                    "auto_gc_closed": auto_closed,
                }

            if act == "close_tab":
                page = await self._get_page(tab_id)
                self._check_page_control(page)
                if id(page) not in self._ai_created_page_ids and not action.get("force_close_user_tab"):
                    self._pages.pop(tab_id, None)
                    return {
                        "ok": True,
                        "type": act,
                        "skipped_user_tab": True,
                        "note": "该标签页属于用户原有白名单页面，已解绑 AI 槽位但保留标签页不关闭",
                    }
                await page.close()
                self._pages.pop(tab_id, None)
                self.tab_registry.unregister("cdp", tab_id)
                return {"ok": True, "type": act}

            page = await self._get_page(tab_id)
            self._check_page_control(page)
            if act in ("goto", "navigate"):
                url = validate_safe_browser_url(str(action["url"]))
                await page.goto(url, wait_until=str(action.get("wait_until", "domcontentloaded")), timeout=45000)
                await self._sync_inpage_shield(page, auto_hook=True)
                return {"ok": True, "type": act, "url": page.url, "title": await page.title()}

            if act == "eval":
                res = await page.evaluate(str(action.get("script", "")))
                return {"ok": True, "type": act, "result": res}

            if act in EXTENDED_ACTION_TYPES:
                return await execute_cdp_extended_action_async(
                    self,
                    action,
                    tab_id,
                    session_id,
                    ref_attr,
                    download_resolver=self.download_resolver,
                    pre_validated_uploads=pre_validated_uploads,
                )

            ref_num = _normalize_ref(action.get("ref", ""))
            selector = str(action.get("selector") or (f'[{ref_attr}="{ref_num}"]' if ref_num else ""))
            if not selector and act not in ("press", "wait_ms"):
                raise ValueError(f"浏览器动作 {act!r} 需要提供 ref（如 '@1'）或 CSS selector")

            rehydrated_note: dict[str, Any] = {}
            if ref_num and not action.get("selector") and act in ("click", "fill", "type", "select", "upload", "set_files"):
                try:
                    probe_state = await page.evaluate(_build_check_ref_exists_js(selector, ref_attr))
                except Exception:
                    probe_state = {"exists": True}
                if isinstance(probe_state, dict) and not probe_state.get("exists"):
                    fresh = await page.evaluate(build_dom_snapshot_js(ref_attr))
                    fresh_els = fresh.get("elements") if isinstance(fresh, dict) else []
                    expected_meta = (self._ref_catalog.get(tab_id) or {}).get(ref_num)
                    if isinstance(fresh_els, list):
                        self._ref_catalog[tab_id] = {str(el.get("ref", "")).lstrip("@"): dict(el) for el in fresh_els if el.get("ref")}
                    remapped = match_rehydrated_element_ref(expected_meta, fresh_els or [])
                    if remapped:
                        ref_num = remapped
                        selector = f'[{ref_attr}="{remapped}"]'
                        rehydrated_note = {"rehydrated_recovered": True, "remapped_ref": f"@{remapped}"}
                    elif action.get("if_exists"):
                        return {"ok": True, "type": act, "skipped": True, "dom_rehydrated": True}
                    else:
                        raise RuntimeError(f"页面发生 SPA 二次水合重绘导致旧引用 @{ref_num} 已变更（已完成 50ms 自动重打标，免等 10s 超时；请直接按最新快照引用重试）")

            async def _adopt_popup_if_opened(pages_before_set: set[Any]) -> dict[str, Any]:
                await asyncio.sleep(0.10)
                ctx_now = self._context
                if ctx_now is None:
                    return {}
                added = [p for p in ctx_now.pages if p not in pages_before_set and not p.is_closed()]
                if not added:
                    return {}
                popup = added[-1]
                self._popup_seq += 1
                parent_archive_slot = f"{tab_id}#parent_{self._popup_seq}"
                self._pages[parent_archive_slot] = page
                if id(page) in self._ai_created_page_ids:
                    self.tab_registry.register_ai_tab(
                        backend="cdp",
                        slot_tab_id=parent_archive_slot,
                        session_id=session_id,
                        native_identity=str(id(page)),
                    )
                self._ai_created_page_ids.add(id(popup))
                self._pages[tab_id] = popup
                self.tab_registry.register_ai_tab(
                    backend="cdp",
                    slot_tab_id=tab_id,
                    session_id=session_id,
                    native_identity=str(id(popup)),
                )
                try:
                    await popup.wait_for_load_state("domcontentloaded", timeout=4000)
                except Exception:
                    pass
                await self._sync_inpage_shield(popup, step_label="已跟焦新标签页", auto_hook=True)
                return {"followed_new_tab": True, "url": popup.url}

            async def _move_shield_cursor_to_loc(loc_obj, label_txt: str, ripple_flag: bool = False):
                cxy = None
                try:
                    bb = await loc_obj.bounding_box(timeout=400)
                    if bb:
                        cxy = (float(bb["x"]) + float(bb["width"]) * 0.5, float(bb["y"]) + float(bb["height"]) * 0.5)
                except Exception:
                    cxy = None
                await self._sync_inpage_shield(page, step_label=label_txt, cursor_xy=cxy, ripple=ripple_flag, auto_hook=True)
                self._check_page_control(page)

            if act == "click" and (action.get("expect_download") or action.get("save_as") or action.get("rel_path")):
                loc, found = await self._resolve_locator_across_frames(page, selector, ref_num=ref_num, ref_attr=ref_attr)
                if action.get("if_exists") and (not found):
                    return {"ok": True, "type": act, "skipped": True, **rehydrated_note}
                dl_out = await execute_cdp_download_click(self, page, loc, action, self.download_resolver)
                return {**dl_out, **rehydrated_note}

            if act == "click":
                loc, found = await self._resolve_locator_across_frames(page, selector, ref_num=ref_num, ref_attr=ref_attr)
                if action.get("if_exists") and (not found):
                    return {"ok": True, "type": act, "skipped": True, **rehydrated_note}
                el_lbl = ((self._ref_catalog.get(tab_id) or {}).get(ref_num) or {}).get("label", "") if ref_num else ""
                short_lbl = f"点击 · {el_lbl[:10]}" if el_lbl else "正在点击元素"
                await _move_shield_cursor_to_loc(loc, short_lbl, ripple_flag=True)
                before_pages = set(self._context.pages) if self._context else set()
                # Let Playwright perform its normal hit test while dispatching the click.
                try:
                    await page.evaluate("() => document.getElementById('__mcp_egolite_overlay__')?.shadowRoot?.getElementById('root')?.style.setProperty('pointer-events','none')")
                    self._check_page_control(page)
                    await loc.click(timeout=int(action.get("timeout_ms", 3500)))
                finally:
                    try:
                        await page.evaluate("() => document.getElementById('__mcp_egolite_overlay__')?.shadowRoot?.getElementById('root')?.style.removeProperty('pointer-events')")
                    except Exception:
                        pass
                pop_note = await _adopt_popup_if_opened(before_pages)
                return {"ok": True, "type": act, "target": selector, **rehydrated_note, **pop_note}

            if act in ("fill", "type"):
                loc, _ = await self._resolve_locator_across_frames(page, selector)
                txt_v = str(action.get("text", ""))
                await _move_shield_cursor_to_loc(loc, "正在输入", ripple_flag=True)
                before_pages = set(self._context.pages) if self._context else set()
                await loc.fill(txt_v, timeout=int(action.get("timeout_ms", 10000)))
                pop_note: dict[str, Any] = {}
                if action.get("submit"):
                    self._check_page_control(page)
                    await loc.press("Enter")
                    pop_note = await _adopt_popup_if_opened(before_pages)
                return {"ok": True, "type": act, "target": selector, **pop_note}

            if act == "select":
                loc, _ = await self._resolve_locator_across_frames(page, selector)
                self._check_page_control(page)
                await loc.select_option(str(action.get("value", "")))
                return {"ok": True, "type": act, "target": selector}

            if act in ("upload", "set_files"):
                loc, _ = await self._resolve_locator_across_frames(page, selector, ref_num=ref_num, ref_attr=ref_attr)
                up_out = await execute_cdp_smart_upload(self, page, loc, pre_validated_uploads, action)
                return {**up_out, **rehydrated_note}

            if act == "press":
                key = str(action.get("key", "Enter"))
                if selector:
                    loc, _ = await self._resolve_locator_across_frames(page, selector)
                    await loc.press(key)
                else:
                    await page.keyboard.press(key)
                return {"ok": True, "type": act, "key": key}

            if act == "wait_ms":
                await asyncio.sleep(max(0.0, float(action.get("ms", 0)) / 1000.0))
                return {"ok": True, "type": act}

            raise ValueError(f"未知浏览器动作类型：{act!r}")

        return self._run(_op())

    async def _get_page_url_async(self, tab_id: str = "default") -> str:
        page = await self._get_page(tab_id)
        return str(page.url or "")
