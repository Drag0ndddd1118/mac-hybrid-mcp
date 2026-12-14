"""v1.1.0 真实微信与内嵌 WebView 体验打磨专项回归测试：
1. 跨轮次粘性全局独占保持（微信/企微等默认 35s 免切换 + keep_exclusive / hold_exclusive_sec + 完工立即释放）；
2. WebView 像素级多脉冲平滑滚轮（kCGScrollEventUnitPixel + 独立弹出子窗『搜一搜』正文命中 + direction/dy/pixels 全别名）；
3. Page Down / 方向键等全量键名分隔符无关归一化 + 动作原语直觉同义词 + 安全组合键别名防绕过；
4. 默认完整事后截图（diff_screenshot=False）+ 显式 diff_only 下顶栏窄条（<28% 高度）防截断保护；
5. 两阶段异步渲染视觉停稳状态机（跳过仅标签高亮的旧帧，等新列表刷出停稳后再截屏）。
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from mac_hybrid_mcp.config import AppConfig
from mac_hybrid_mcp.fast_json import fast_loads
from mac_hybrid_mcp.macos.action_norm import (
    normalize_mac_action,
    resolve_scroll_pixel_deltas,
    should_hold_sticky_global_exclusive,
    split_scroll_burst_steps,
    wait_for_window_visual_settle,
)
from mac_hybrid_mcp.macos.engine import MacGUIEngine
from mac_hybrid_mcp.macos.hud import HudController
from mac_hybrid_mcp.macos.input import MAC_KEYCODES, MacInputController, resolve_hotkey_codes_and_shift
from mac_hybrid_mcp.macos.vision import MacVisionEngine
from mac_hybrid_mcp.presence import LockScopeMode, PresenceCoordinator
from mac_hybrid_mcp.security import SecurityGateway, SecurityViolationError
from mac_hybrid_mcp.server import RuntimeContainer


def _get_tool_fn(rt: RuntimeContainer, name: str):
    if hasattr(rt.mcp, "registered_tools"):
        return next(fn for n, _, fn in rt.mcp.registered_tools if n == name)
    return rt.mcp._tool_manager.get_tool(name).fn


def test_26_wechat_sticky_global_exclusive_across_turns_and_clean_release(tmp_path: Path):
    ok_wx, sec_wx = should_hold_sticky_global_exclusive("微信", default_sticky_sec=35.0)
    assert ok_wx is True and sec_wx == 35.0
    ok_std, sec_std = should_hold_sticky_global_exclusive("Safari", default_sticky_sec=35.0)
    assert ok_std is False and sec_std == 0.0
    ok_forced, sec_forced = should_hold_sticky_global_exclusive("Safari", keep_exclusive=True, default_sticky_sec=35.0)
    assert ok_forced is True and sec_forced == 35.0
    ok_off, _ = should_hold_sticky_global_exclusive("微信", keep_exclusive=False, default_sticky_sec=35.0)
    assert ok_off is False

    cfg = AppConfig(
        tmp_path,
        tmp_path / ".env",
        tmp_path / "oauth",
        tmp_path / "macros",
        tmp_path / "audit",
        workspace_dir=tmp_path,
    )
    with patch.object(MacGUIEngine, "warmup_frameworks"), patch.object(HudController, "_send_worker_frame_locked"):
        rt = RuntimeContainer(cfg)
        try:
            m_act = _get_tool_fn(rt, "mac_fast_action")
            look_fn = _get_tool_fn(rt, "look_at_mac_screen")

            rt.presence.seconds_since_human_input = lambda: 0.2  # type: ignore[method-assign]
            rt.presence.notify_human_input()

            def fake_locate_wx(app_q: str, force_foreground: bool = False):
                return {
                    "ok": True,
                    "mode": "activated_foreground",
                    "pid": 6688,
                    "window_id": 601,
                    "app": "微信",
                    "bounds": (180, 100, 1040, 740),
                }

            with (
                patch.object(rt.gui.ax, "get_frontmost_app_pid", return_value=4242),
                patch.object(rt.gui.ax, "locate_app_window_detail", side_effect=fake_locate_wx),
                patch.object(rt.gui.ax, "restore_frontmost_app_pid", return_value=True) as mock_restore,
                patch.object(rt.gui.input, "click", return_value="foreground_direct"),
                patch.object(rt.gui, "get_post_action_summary", return_value={"visible_window_count": 1}),
                patch.object(
                    rt.gui,
                    "capture_for_llm",
                    return_value={
                        "unchanged": False,
                        "snapshot_id": "snap_0001",
                        "image_bytes": b"fakejpeg",
                        "format": "jpeg",
                        "ocr_text_digest": ["搜一搜"],
                        "ocr_layout_lines": ["[y=140] 搜一搜 @(x=500,y=140)"],
                    },
                ),
            ):
                # Step 1 on WeChat with release_control=False -> MUST stay in global_exclusive without downgrading!
                out1 = fast_loads(
                    m_act(
                        [{"type": "click", "app_name": "微信", "x": 500, "y": 140}],
                        release_control=False,
                    )
                )
                assert out1["lock_scope"] == LockScopeMode.GLOBAL_EXCLUSIVE.value
                assert out1["exclusive_hold_sec"] == 35.0
                assert rt.presence.is_full_input_lock_active()
                assert rt.hud.last_payload.get("state") == "exclusive"

                # Intermediate look_at_mac_screen extends the sticky global exclusive lease
                _ = look_fn()
                assert rt.presence.is_full_input_lock_active()

                # Final step with release_control=True immediately releases exclusive & restores previous app
                out_done = fast_loads(
                    m_act(
                        [{"type": "click", "app_name": "微信", "x": 520, "y": 280}],
                        release_control=True,
                    )
                )
                assert out_done["lock_scope"] == LockScopeMode.UNLOCKED.value
                assert not rt.presence.is_full_input_lock_active()
                mock_restore.assert_called_once_with(4242)
        finally:
            rt.presence.end_visual_exclusive_takeover(invoke_callback=False)
            rt.hud.shutdown()


def test_27_webview_pixel_burst_scroll_and_subwindow_hit_targeting():
    # Direction & unit normalization
    assert resolve_scroll_pixel_deltas({"type": "scroll", "direction": "down"}) == (-520, 0)
    assert resolve_scroll_pixel_deltas({"type": "scroll", "direction": "down", "amount": 5}) == (-420, 0)
    assert resolve_scroll_pixel_deltas({"type": "scroll", "direction": "up", "pixels": 640}) == (640, 0)
    assert resolve_scroll_pixel_deltas({"type": "scroll", "dy": -6}) == (-504, 0)
    assert resolve_scroll_pixel_deltas({"type": "scroll", "delta_y": -750}) == (-750, 0)
    assert resolve_scroll_pixel_deltas({"type": "scroll"}) == (-520, 0)

    steps = split_scroll_burst_steps(-520, 0)
    assert 4 <= len(steps) <= 10
    assert sum(sy for sy, _ in steps) == -520
    assert all(sy < 0 for sy, _ in steps)

    # Subwindow targeting: WeChat main window wid=601, newly popped-up '搜一搜' window wid=777 on top
    pres = PresenceCoordinator()
    sec = SecurityGateway(profile="standard")
    eng = MacGUIEngine(pres, sec)

    eng.ax.locate_app_window_detail = MagicMock(
        return_value={
            "ok": True,
            "mode": "activated_foreground",
            "pid": 6688,
            "window_id": 601,
            "app": "微信",
            "bounds": (80, 80, 900, 620),
        }
    )
    eng.ax.list_visible_windows = MagicMock(
        return_value=[
            {"window_id": 777, "pid": 6688, "app": "微信", "title": "搜一搜", "x": 300, "y": 120, "width": 1000, "height": 750},
            {"window_id": 601, "pid": 6688, "app": "微信", "title": "微信", "x": 80, "y": 80, "width": 900, "height": 620},
        ]
    )
    eng.ax.ensure_window_ready_for_physical_click = MagicMock(return_value=None)
    eng.vision.capture_window_frame_signature = MagicMock(return_value=None)
    eng.input.scroll = MagicMock(return_value={"dy_px": -520, "dx_px": 0, "ticks": 8})

    res = eng.execute_actions(
        [
            {"type": "activate", "app": "微信"},
            {"action": "scroll_down"},
        ]
    )
    assert res[0]["ok"] and res[1]["ok"]
    assert res[1]["window_id"] == 777
    assert res[1]["dy_px"] == -520
    # Content-body point (52% width, 56% height) of the active '搜一搜' subwindow (300, 120, 1000, 750)
    assert res[1]["x"] == 820.0 and res[1]["y"] == 540.0
    _, kwargs = eng.input.scroll.call_args
    assert kwargs["dy_px"] == -520
    assert kwargs["at_xy"] == (820.0, 540.0)
    assert kwargs["force_foreground"] is True


def test_28_paging_navigation_key_aliases_and_forgiving_action_synonyms():
    for alias in ("Page Down", "page_down", "page-down", "PageDown", "PgDn", "next", "下一页"):
        codes, sh = resolve_hotkey_codes_and_shift([alias])
        assert codes == [MAC_KEYCODES["pagedown"]] and not sh

    for alias in ("Page Up", "page_up", "page-up", "PgUp", "prior", "上一页"):
        codes, sh = resolve_hotkey_codes_and_shift([alias])
        assert codes == [MAC_KEYCODES["pageup"]] and not sh

    assert resolve_hotkey_codes_and_shift(["Arrow Down"])[0] == [MAC_KEYCODES["down"]]
    assert resolve_hotkey_codes_and_shift(["up_arrow"])[0] == [MAC_KEYCODES["up"]]
    assert resolve_hotkey_codes_and_shift(["left_arrow"])[0] == [MAC_KEYCODES["left"]]
    assert resolve_hotkey_codes_and_shift(["ArrowRight"])[0] == [MAC_KEYCODES["right"]]
    assert resolve_hotkey_codes_and_shift(["Forward Delete"])[0] == [MAC_KEYCODES["forwarddelete"]]
    assert resolve_hotkey_codes_and_shift(["Home", "End"])[0] == [MAC_KEYCODES["home"], MAC_KEYCODES["end"]]

    # Forgiving action schemas
    a1 = normalize_mac_action({"action": "press_key", "key": "Page Down"})
    assert a1["type"] == "hotkey" and a1["keys"] == ["Page Down"]
    assert resolve_hotkey_codes_and_shift(a1["keys"])[0] == [0x79]

    a2 = normalize_mac_action({"op": "page_down"})
    assert a2 == {"type": "hotkey", "keys": ["pagedown"]}

    a3 = normalize_mac_action({"type": "tap_text", "label": "最新"})
    assert a3["type"] == "click_text" and a3["text"] == "最新"

    a4 = normalize_mac_action({"type": "hover", "point": [420, 560]})
    assert a4["type"] == "move" and a4["x"] == 420 and a4["y"] == 560

    a5 = normalize_mac_action({"type": "wait", "text": "公众号文章"})
    assert a5["type"] == "wait_for_text" and a5["text"] == "公众号文章"

    # Security gateway blocks escaped system hotkeys even via symbol/short aliases
    sec = SecurityGateway(profile="standard")
    with pytest.raises(SecurityViolationError):
        sec.check_hotkey_allowed(["⌘", "spacebar"])
    with pytest.raises(SecurityViolationError):
        sec.check_hotkey_allowed(["cmd+opt+esc"])

    # Quartz pixel scroll posting smoke test with mocked Quartz
    pres = PresenceCoordinator()
    ctrl = MacInputController(pres, sec)
    posted_events: list[tuple] = []
    fake_quartz = MagicMock()
    fake_quartz.kCGScrollEventUnitPixel = 0
    fake_quartz.kCGEventMouseMoved = 5
    fake_quartz.kCGMouseButtonLeft = 0
    fake_quartz.kCGHIDEventTap = 0
    fake_quartz.CGEventCreateMouseEvent.side_effect = lambda _s, _t, pt, _b: ("move", pt)
    fake_quartz.CGEventCreateScrollWheelEvent.side_effect = lambda _s, unit, wc, *deltas: ("wheel", unit, wc, deltas)
    fake_quartz.CGEventPost.side_effect = lambda _tap, ev: posted_events.append(ev)

    with patch.dict("sys.modules", {"Quartz": fake_quartz}), patch.object(pres, "is_user_active", return_value=False):
        meta = ctrl.scroll(0, at_xy=(640.0, 480.0), dy_px=-480)
    assert meta["dy_px"] == -480 and meta["ticks"] >= 4
    assert posted_events[0] == ("move", (640.0, 480.0))
    wheel_sum = sum(ev[3][0] for ev in posted_events if ev[0] == "wheel")
    assert wheel_sum == -480


def test_29_default_uncropped_post_action_screenshot_and_anti_sliver_guard(tmp_path: Path):
    # 1) Anti-sliver guard: when diff_only=True sees only a 110px-tall top tab strip (<28% of 1912px), keep full viewport
    pres = PresenceCoordinator()
    sec = SecurityGateway(profile="standard")
    ax = MagicMock()
    ax.list_visible_windows.return_value = []
    vis = MacVisionEngine(pres, sec, ax, default_max_dimension=1568)

    f1 = np.zeros((1912, 2940, 3), dtype=np.uint8)
    f2 = np.zeros((1912, 2940, 3), dtype=np.uint8)
    f2[60:150, 200:2600] = 240  # Only top tab bar changed (90px + 128px pad = 218px < 28% of 1912px)
    seq = [f1, f2]

    def fake_cap(window_id=None, region=None, all_displays=False, preserve_retina=False):
        vis._tls.last_logical_size = (1470, 956)
        return seq.pop(0).copy(), (0, 0), ""

    vis._capture_rgb_and_meta = fake_cap
    vis.ocr_from_rgb = MagicMock(return_value=[{"text": "底部文章标题", "confidence": 0.99, "center_x": 600.0, "center_y": 820.0}])

    vis.capture_for_llm(diff_only=True, include_ocr=True, session_id="s_tab")
    snap_tab = vis.capture_for_llm(diff_only=True, include_ocr=True, session_id="s_tab")
    assert snap_tab["unchanged"] is False
    assert snap_tab["logical_width"] == 1470 and snap_tab["logical_height"] == 956
    assert snap_tab["global_offset_y"] == 0

    # 2) mac_fast_action defaults diff_screenshot to False
    cfg = AppConfig(
        tmp_path,
        tmp_path / ".env",
        tmp_path / "oauth",
        tmp_path / "macros",
        tmp_path / "audit",
        workspace_dir=tmp_path,
    )
    with patch.object(MacGUIEngine, "warmup_frameworks"), patch.object(HudController, "_send_worker_frame_locked"):
        rt = RuntimeContainer(cfg)
        try:
            m_act = _get_tool_fn(rt, "mac_fast_action")
            seen_diff_flags: list[bool] = []

            def spy_capture(**kw):
                seen_diff_flags.append(bool(kw.get("diff_only")))
                return {
                    "unchanged": False,
                    "snapshot_id": "snap_0009",
                    "image_bytes": b"jpegbytes",
                    "format": "jpeg",
                    "ocr_text_digest": ["文章1", "文章2"],
                    "ocr_layout_lines": ["[y=300] 文章1 @(x=400,y=300)", "[y=420] 文章2 @(x=400,y=420)"],
                }

            with (
                patch.object(rt.gui, "capture_for_llm", side_effect=spy_capture),
                patch.object(rt.gui, "get_post_action_summary", return_value={"visible_window_count": 1}),
            ):
                _ = m_act([{"type": "wait_ms", "ms": 1}], return_screenshot=True)
            assert seen_diff_flags == [False]
        finally:
            rt.hud.shutdown()


def test_30_two_stage_async_render_settle_waits_for_fresh_list():
    # Baseline frame (old article list)
    base = np.full((48, 48, 3), 30, dtype=np.uint8)
    # Frame 1 & 2: only tiny tab underline changed (2 pixels out of 2304 = 0.08% < 1.2%)
    tab_only = base.copy()
    tab_only[2, :2] = 220
    # Frame 3: async search results start rendering (top half repaints = 50% change)
    rendering_half = base.copy()
    rendering_half[10:34, :] = 200
    # Frame 4 & 5: full new article list rendered and stabilized (0% step delta between Frame 4 & 5)
    fresh_stable = base.copy()
    fresh_stable[10:46, :] = 200

    frames = [tab_only, tab_only, rendering_half, fresh_stable, fresh_stable]
    fake_now = [100.0]

    def fake_sleep(dt: float):
        fake_now[0] += dt

    def poll_sig():
        return frames.pop(0) if frames else fresh_stable

    res = wait_for_window_visual_settle(
        poll_sig,
        baseline_sig=base,
        max_wait_ms=1350,
        poll_ms=65,
        sleep_fn=fake_sleep,
        clock_fn=lambda: fake_now[0],
    )
    assert res["changed"] is True
    assert res["settled"] is True
    # Must have polled through all 5 frames (2 stale + 1 mid-paint + 2 stable) instead of exiting on frame 1/2!
    assert res["polls"] == 5
    assert 300.0 <= res["waited_ms"] <= 360.0
