"""mac-hybrid-mcp v1.9.0 全新特性与四大真实场景压测修复专项测试套件。"""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from mac_hybrid_mcp.browser import build_dom_snapshot_js, match_rehydrated_element_ref
from mac_hybrid_mcp.config import AppConfig
from mac_hybrid_mcp.files import SandboxedFileManager, build_styled_office_html, extract_docx_text
from mac_hybrid_mcp.macos import (
    HudController,
    build_structured_ocr_layout,
    clean_ax_attribute_text,
    compute_window_control_bar_rect,
    convert_quartz_rect_to_cocoa,
    count_meaningful_ui_elements,
    diagnose_screen_capture_health,
    expand_app_query_aliases,
    is_background_helper_process,
    is_stage_manager_parked_bounds,
    is_window_traffic_light_or_chrome,
)
from mac_hybrid_mcp.presence import (
    MCP_EVENT_MAGIC_TAG,
    PresenceCoordinator,
    should_block_human_key_for_locked_window,
)
from mac_hybrid_mcp.security import SecurityGateway


class TestMacHybridMCPv190(unittest.TestCase):
    def test_multi_window_egolite_lock_shield_lease_and_independent_takeover(self):
        """验证所有 Agent 掌控的窗口（如 Chrome + 微信 + WPS）可同时锁定、跨轮次保租约，且点击单窗口接管可独立解锁与恢复。"""
        pres = PresenceCoordinator()
        taken_events: list[tuple[bool, int | None]] = []
        expired_wids: list[int] = []
        hud = HudController(
            enabled=True,
            window_lock_lease_sec=0.55,
            on_window_takeover_changed=lambda tk, wid: (
                taken_events.append((tk, wid)),
                pres.set_window_takeover(tk, window_id=wid, hud=None),
            ),
            on_window_lease_expired=lambda wid: (
                expired_wids.append(wid),
                pres.unregister_controlled_window(wid),
            ),
        )
        hud._ensure_worker_locked = lambda: False
        try:
            # 同时锁住 Chrome 工作窗 (101) 与 微信主窗口 (202)
            hud.lock_window(window_id=101, pid=1001, app="Google Chrome", bounds=(80, 60, 1200, 800), step_label="读取小红书", presence=pres)
            hud.lock_window(window_id=202, pid=2002, app="微信", bounds=(320, 120, 774, 640), step_label="检索公众号", presence=pres)

            locks = hud.last_payload["locked_windows"]
            self.assertEqual([w["window_id"] for w in locks], [101, 202])
            self.assertEqual(pres.actively_locked_pids(), {1001, 2002})

            # 用户在其他窗口（如备忘录 PID=9999）移动鼠标或打字：绝不打断已锁定的任务，也不拦截按键
            t_step = time.monotonic()
            time.sleep(0.01)
            pres.notify_human_input(time.monotonic())
            self.assertFalse(pres.has_human_intervened_since(t_step))
            self.assertFalse(should_block_human_key_for_locked_window(0, 9999, pres.actively_locked_pids(), True))

            # 若被锁定的微信 (PID=2002) 恰在前台且未点接管，拦截真人误敲键盘，但放行 MCP 合成按键与 ⌃⌥Space 热键
            self.assertTrue(should_block_human_key_for_locked_window(0, 2002, pres.actively_locked_pids(), True))
            self.assertFalse(should_block_human_key_for_locked_window(MCP_EVENT_MAGIC_TAG, 2002, pres.actively_locked_pids(), True))
            self.assertFalse(should_block_human_key_for_locked_window(0, 2002, pres.actively_locked_pids(), True, is_hotkey_toggle=True))

            # 用户点击微信窗口底部控制舱的「接管」按钮 -> 仅微信解锁给真人，Chrome 仍受保护
            hud.handle_worker_event("takeover_window", window_id=202)
            self.assertTrue(pres.is_window_takeover_active(202))
            self.assertFalse(pres.is_window_takeover_active(101))
            self.assertEqual(pres.actively_locked_pids(), {1001})

            # 真人操作完微信后点击「交还控制」 -> 微信重新上锁，Agent 0ms 继续
            def _release_soon():
                time.sleep(0.06)
                hud.handle_worker_event("release_takeover", window_id=202)

            threading.Thread(target=_release_soon, daemon=True).start()
            resumed = pres.wait_if_window_taken_over(hud=hud, window_id=202, max_pause_sec=1.0)
            self.assertTrue(resumed)
            self.assertFalse(pres.is_window_takeover_active(202))
            self.assertEqual(pres.actively_locked_pids(), {1001, 2002})

            # 思考期租约到期后自动平滑释放所有窗口锁
            exp_deadline = time.monotonic() + 1.2
            while hud.locked_windows and time.monotonic() < exp_deadline:
                time.sleep(0.03)
            self.assertEqual(hud.locked_windows, [])
            self.assertEqual(pres.actively_locked_pids(), set())
        finally:
            hud.shutdown()

    def test_window_shield_cocoa_geometry_and_bottom_control_bar_clamping(self):
        """验证 Quartz 窗口坐标转 Cocoa 护盾坐标与底部控制舱防越界居中排版。"""
        cx, cy, cw, ch = convert_quartz_rect_to_cocoa(348, 130, 774, 640, primary_screen_height=956.0)
        self.assertEqual((cx, cy, cw, ch), (348.0, 186.0, 774.0, 640.0))
        bx, by, bw, bh = compute_window_control_bar_rect((cx, cy, cw, ch), (0.0, 90.0, 1470.0, 833.0))
        self.assertEqual((bw, bh), (396.0, 58.0))
        self.assertAlmostEqual(bx, 348.0 + (774.0 - 396.0) * 0.5, places=1)
        self.assertAlmostEqual(by, 186.0 - 58.0 - 10.0, places=1)

    def test_custom_drawn_app_traffic_light_filter_and_ax_error_25212_sanitization(self):
        """验证 P0-1：剔除微信 4.x / WPS 左上角 16x16 红绿灯假阳性按钮并清洗 -25212 错误码，强制触发离线 OCR 回退。"""
        self.assertEqual(clean_ax_attribute_text("-25212"), "")
        self.assertEqual(clean_ax_attribute_text("<AXError kAXErrorNoValue -25212>"), "")
        self.assertEqual(clean_ax_attribute_text("AXValueIllegal"), "")
        self.assertEqual(clean_ax_attribute_text("微信搜索"), "微信搜索")

        self.assertTrue(is_window_traffic_light_or_chrome("AXButton", "AXCloseButton", "", 14.0, 14.0, 12.0, 10.0))
        self.assertTrue(is_window_traffic_light_or_chrome("AXButton", "", "", 16.0, 16.0, 54.0, 12.0))
        self.assertFalse(is_window_traffic_light_or_chrome("AXButton", "", "发送", 64.0, 28.0, 520.0, 580.0))

        # 仅有无标签小按钮时 meaningful 计数为 0 (< 3)，必然触发 Vision OCR 回退
        els = [{"role": "AXButton", "title": ""}]
        self.assertEqual(count_meaningful_ui_elements(els), 0)

    def test_bidirectional_app_aliases_and_helper_renderer_exclusion(self):
        """验证 P0-2：中英文应用名与进程名双向映射，且物理屏蔽 WeChatAppEx Helper (Renderer) 渲染子进程。"""
        wx_aliases = expand_app_query_aliases("WeChat")
        self.assertIn("微信", wx_aliases)
        self.assertIn("com.tencent.xinwechat", wx_aliases)

        wps_aliases = expand_app_query_aliases("wpsoffice")
        self.assertIn("wps office", wps_aliases)
        self.assertIn("com.kingsoft.wpsoffice.mac", wps_aliases)

        self.assertTrue(is_background_helper_process("WeChatAppEx Helper (Renderer)", "com.tencent.xinWeChat.helper", "WeChatAppEx", 2))
        self.assertTrue(is_background_helper_process("WPS Office", "com.kingsoft.wpsoffice.mac", "wpsoffice", 1))
        self.assertFalse(is_background_helper_process("微信", "com.tencent.xinWeChat", "WeChat", 0))

    def test_stage_manager_detection_screen_recording_diagnosis_and_structured_ocr(self):
        """验证 P0-3 & P1-4：录屏热授权未重启诊断、台前调度侧边栏负坐标判定与带坐标纯文本 OCR 布局摘要。"""
        displays = [(0.0, 0.0, 1470.0, 956.0)]
        self.assertTrue(is_stage_manager_parked_bounds((-1110.0, 130.0, 774.0, 640.0), displays))
        self.assertTrue(is_stage_manager_parked_bounds((12.0, 320.0, 137.0, 169.0), displays))
        self.assertFalse(is_stage_manager_parked_bounds((348.0, 130.0, 774.0, 640.0), displays))

        st_denied, msg_denied = diagnose_screen_capture_health(False, 0, [])
        self.assertEqual(st_denied, "permission_denied_or_needs_restart")
        self.assertIn("重启", msg_denied)

        st_stale, msg_stale = diagnose_screen_capture_health(
            True, 0, [{"app": "微信", "title": ""}, {"app": "WPS Office", "title": ""}]
        )
        self.assertEqual(st_stale, "needs_service_restart")
        self.assertIn("重启", msg_stale)

        rows = build_structured_ocr_layout([
            {"text": "公众号", "center_x": 96.2, "center_y": 162.4},
            {"text": "最新推送标题", "center_x": 380.8, "center_y": 164.1},
            {"text": "发送", "center_x": 680.0, "center_y": 590.0},
        ])
        self.assertEqual(len(rows), 2)
        self.assertIn("公众号 @(x=96,y=162) | 最新推送标题 @(x=381,y=164)", rows[0])

    def test_spa_hydration_fast_recovery_and_dom_noise_pruning_js(self):
        """验证 P1-5：小红书等 SPA 二次水合抹除引用后 50ms 语义重映射与 SVG 搜索图标提取。"""
        js_src = build_dom_snapshot_js("data-mcp-ref-s1")
        self.assertIn("inferIconSemanticLabel", js_src)
        self.assertIn("FOOTER_NOISE_RE", js_src)
        self.assertIn("titledHrefs", js_src)

        old_meta = {"ref": "@4", "tag": "a", "role": "a", "label": "DeepSeek 本地部署实测", "href": "/explore/67a1b2c3"}
        fresh_hydrated = [
            {"ref": "@1", "tag": "input", "role": "input", "label": "搜索小红书"},
            {"ref": "@2", "tag": "button", "role": "button", "label": "[图标: 搜索 · 搜索小红书]"},
            {"ref": "@9", "tag": "a", "role": "a", "label": "DeepSeek 本地部署实测", "href": "/explore/67a1b2c3"},
        ]
        self.assertEqual(match_rehydrated_element_ref(old_meta, fresh_hydrated), "9")
        self.assertIsNone(match_rehydrated_element_ref({"tag": "button", "label": "登录"}, fresh_hydrated))

    def test_rich_docx_and_styled_office_doc_generation_for_wps(self):
        """验证 P2-7：一等公民富文本 .docx / .doc 生成（含标题、导读框、章节与对比表格）。"""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg = AppConfig(
                state_dir=base,
                env_file=base / ".env",
                oauth_state_file=base / ".oauth.json",
                macros_file=base / "macros.json",
                audit_log_file=base / "audit.jsonl",
                workspace_dir=base / "MCP_Workspace",
            )
            fm = SandboxedFileManager(cfg, SecurityGateway(profile="standard"))
            spec = {
                "title": "AI 协同桌面架构深度评测",
                "subtitle": "2026 技术内参",
                "callout": "本文对比后台静默控制与传统抢焦点脚本的核心差异。",
                "sections": [
                    {
                        "heading": "一、核心指标对比",
                        "paragraphs": ["窗口级光学点阵锁从根本上消除了人机抢鼠标冲突。"],
                        "bullets": ["零窗口弹跳", "支持台前调度离屏直截"],
                        "table": {
                            "headers": ["方案", "是否抢焦点", "防误触锁"],
                            "rows": [["mac-hybrid-mcp v1.9", "否（后台静默）", "支持多窗口独立点阵锁"]],
                        },
                    }
                ],
            }
            out_docx = fm.write_workspace_file("评测报告.docx", rich_doc=spec, overwrite=True)
            self.assertTrue(Path(out_docx["path"]).is_file())
            extracted = extract_docx_text(Path(out_docx["path"]))
            self.assertIn("AI 协同桌面架构深度评测", extracted)
            self.assertIn("支持多窗口独立点阵锁", extracted)

            html_str = build_styled_office_html(rich_doc=spec)
            self.assertIn("callout", html_str)
            self.assertIn("<table>", html_str)


if __name__ == "__main__":
    unittest.main()


def test_fake_ip_tun_physical_bypass_and_config_isolation(tmp_path):
    from mac_hybrid_mcp.network import (
        CLOUDFLARE_ANYCAST_EDGE_ADDRS,
        NetworkDiagnosis,
        TunnelOrchestrator,
        detect_verified_physical_edge_bind_ip,
        ensure_isolated_cloudflared_config,
        parse_macos_physical_ipv4_candidates,
        prepare_named_cloudflare_command_and_env,
    )
    sample_ifconfig = chr(10).join([
        "lo0: flags=8049<UP,LOOPBACK,RUNNING>",
        "    inet 127.0.0.1 netmask 0xff000000",
        "en1: flags=8863<UP,BROADCAST,RUNNING>",
        "    inet 192.168.50.12 netmask 0xffffff00",
        "en0: flags=8863<UP,BROADCAST,RUNNING>",
        "    inet 169.254.10.5 netmask 0xffff0000",
        "    inet 10.2.89.218 netmask 0xfffff000",
        "utun4: flags=8051<UP,POINTOPOINT,RUNNING>",
        "    inet 198.18.0.1 --> 198.18.0.1 netmask 0xffff0000",
    ])
    assert parse_macos_physical_ipv4_candidates(sample_ifconfig) == ["10.2.89.218", "192.168.50.12"]
    chosen = detect_verified_physical_edge_bind_ip(
        ifconfig_raw=sample_ifconfig,
        probe_fn=lambda ip, host, port, _t: ip == "10.2.89.218" and port == 7844,
    )
    assert chosen == "10.2.89.218"
    iso_cfg = ensure_isolated_cloudflared_config(tmp_path)
    assert iso_cfg.is_file()
    diag = NetworkDiagnosis(utun_interfaces=["utun4"], fake_ip_detected=True, physical_bypass_bind_ip="10.2.89.218")
    orch = TunnelOrchestrator(local_port=8766, state_dir=tmp_path)
    flags = orch._cf_extra_flags("/opt/homebrew/bin/cloudflared", diag, pin_anycast_edges=True)
    assert "--edge-bind-address" in flags
    assert CLOUDFLARE_ANYCAST_EDGE_ADDRS[0] in flags
    cmd, env = prepare_named_cloudflare_command_and_env(
        "/opt/homebrew/bin/cloudflared",
        flags + ["--dns-resolver-addrs", "1.1.1.1:53"],
        {"PATH": "/usr/bin"},
        cf_token="CF_TOK_ISOLATED_TEST",
        isolated_config_path=iso_cfg,
    )
    assert cmd[:4] == ["/opt/homebrew/bin/cloudflared", "--config", str(iso_cfg), "tunnel"]
    run_idx = cmd.index("run")
    assert cmd[run_idx + 1 :] == ["--dns-resolver-addrs", "1.1.1.1:53"]
    assert env["TUNNEL_TOKEN"] == "CF_TOK_ISOLATED_TEST"
