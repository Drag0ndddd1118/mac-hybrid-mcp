"""v1.2.0 Dual Exclusive Lock Modes tests: global_exclusive + window_exclusive (Z-Order hit-test, same-PID Chrome isolation, thinking-gap auto-downgrade, and full-window browser lock)."""
from __future__ import annotations

import threading
import time
from pathlib import Path
from unittest.mock import patch

from mac_hybrid_mcp.config import AppConfig
from mac_hybrid_mcp.fast_json import fast_loads
from mac_hybrid_mcp.macos.engine import MacGUIEngine
from mac_hybrid_mcp.macos.hud import HudController
from mac_hybrid_mcp.presence import (
    MCP_EVENT_MAGIC_TAG,
    ExecutionMode,
    LockScopeMode,
    PresenceCoordinator,
    hit_test_topmost_window_id,
    resolve_frontmost_window_id_for_pid,
    should_block_human_key_for_locked_window,
    should_block_human_pointer_for_locked_windows,
)
from mac_hybrid_mcp.server import RuntimeContainer


def _get_tool_fn(rt: RuntimeContainer, name: str):
    if hasattr(rt.mcp, "registered_tools"):
        return next(fn for n, _, fn in rt.mcp.registered_tools if n == name)
    return rt.mcp._tool_manager.get_tool(name).fn


def test_z_order_window_exclusive_pointer_occlusion_and_control_bar_passthrough():
    """用户自有窗口叠在受锁 AI 浏览器窗口上方时，点击用户窗口 100% 放行；点击露出的 AI 浏览器标签栏/地址栏/页面则精准拦截。"""
    hud_pid = 99901
    z_windows = [
        {"window_id": 8801, "pid": hud_pid, "app": "Python", "layer": 0, "bounds": (100, 60, 1100, 760)},
        {"window_id": 8802, "pid": 401, "app": "WindowManager", "layer": 0, "bounds": (0, 0, 1470, 956)},
        {"window_id": 202, "pid": 2002, "app": "备忘录", "layer": 0, "bounds": (300, 200, 600, 450)},
        {"window_id": 101, "pid": 1001, "app": "Google Chrome", "layer": 0, "bounds": (100, 60, 1100, 760)},
    ]
    locked = {101}
    excl = {hud_pid}

    assert hit_test_topmost_window_id(450, 350, z_windows, excluded_pids=excl) == 202
    assert should_block_human_pointer_for_locked_windows(0, 450, 350, locked, z_windows, excluded_pids=excl) is None

    assert hit_test_topmost_window_id(180, 82, z_windows, excluded_pids=excl) == 101
    assert should_block_human_pointer_for_locked_windows(0, 180, 82, locked, z_windows, excluded_pids=excl) == 101

    assert (
        should_block_human_pointer_for_locked_windows(
            MCP_EVENT_MAGIC_TAG, 180, 82, locked, z_windows, excluded_pids=excl
        )
        is None
    )

    assert (
        should_block_human_pointer_for_locked_windows(
            0, 640, 790, locked, z_windows, excluded_pids=excl, in_control_bar=True
        )
        is None
    )

    assert should_block_human_pointer_for_locked_windows(0, 30, 30, locked, z_windows, excluded_pids=excl) is None


def test_same_pid_two_chrome_windows_keyboard_isolation():
    """同进程 Chrome 双窗口场景：AI 锁住专属工作窗 wid=101 时，用户在自己的个人 Chrome 窗 wid=102 内可自由打字。"""
    chrome_pid = 1001
    locked_wids = {101}
    locked_pids = {chrome_pid}

    wins_user_front = [
        {"kCGWindowNumber": 102, "kCGWindowOwnerPID": chrome_pid, "kCGWindowOwnerName": "Google Chrome", "kCGWindowLayer": 0, "kCGWindowBounds": {"X": 60, "Y": 50, "Width": 1200, "Height": 800}},
        {"kCGWindowNumber": 101, "kCGWindowOwnerPID": chrome_pid, "kCGWindowOwnerName": "Google Chrome", "kCGWindowLayer": 0, "kCGWindowBounds": {"X": 120, "Y": 80, "Width": 1100, "Height": 760}},
    ]
    f_wid_user = resolve_frontmost_window_id_for_pid(chrome_pid, wins_user_front)
    assert f_wid_user == 102
    assert (
        should_block_human_key_for_locked_window(
            0,
            chrome_pid,
            locked_pids,
            True,
            frontmost_window_id=f_wid_user,
            locked_window_ids=locked_wids,
        )
        is False
    )

    wins_ai_front = [wins_user_front[1], wins_user_front[0]]
    f_wid_ai = resolve_frontmost_window_id_for_pid(chrome_pid, wins_ai_front)
    assert f_wid_ai == 101
    assert (
        should_block_human_key_for_locked_window(
            0,
            chrome_pid,
            locked_pids,
            True,
            frontmost_window_id=f_wid_ai,
            locked_window_ids=locked_wids,
        )
        is True
    )
    assert (
        should_block_human_key_for_locked_window(
            MCP_EVENT_MAGIC_TAG,
            chrome_pid,
            locked_pids,
            True,
            frontmost_window_id=f_wid_ai,
            locked_window_ids=locked_wids,
        )
        is False
    )
    assert (
        should_block_human_key_for_locked_window(
            0,
            chrome_pid,
            locked_pids,
            True,
            is_hotkey_toggle=True,
            frontmost_window_id=f_wid_ai,
            locked_window_ids=locked_wids,
        )
        is False
    )


def test_fail_closed_hud_visibility_and_blocked_bump_throttling():
    """验证启用 require_visible_controls 后，仅当窗口悬浮接管舱实时可见时才激活硬件拦截，且误触反馈带节流防抖。"""
    p = PresenceCoordinator()
    p.require_visible_controls()
    p.register_controlled_window(101, 1001, "Google Chrome")
    assert p.active_lock_scope() == LockScopeMode.WINDOW_EXCLUSIVE.value

    assert p.effective_locked_window_ids() == set()
    assert not p.is_point_in_window_control_rect(620, 840)

    p.report_visible_controls(None, [101], {"101": [500.0, 820.0, 320.0, 58.0]})
    assert p.effective_locked_window_ids() == {101}
    assert p.is_point_in_window_control_rect(620.0, 845.0)
    assert p.is_point_in_any_control_rect(620.0, 845.0)
    assert not p.is_point_in_window_control_rect(200.0, 200.0)

    bumped: list[int] = []
    p.bind_blocked_window_input_callback(lambda wid: bumped.append(wid))
    p._emit_blocked_window_bump(101)
    p._emit_blocked_window_bump(101)
    assert bumped == [101]

    future_now = time.monotonic() + 1.5
    assert p.effective_locked_window_ids(now_mono=future_now) == set()


def test_thinking_gap_auto_downgrade_and_set_mode_overrides(tmp_path: Path):
    """验证 mac_fast_action 执行期全局独占 (global_exclusive)，未传 release_control 时跨轮次思考间隙自动降级为窗口独占 (window_exclusive)，完工释放恢复原应用。"""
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
            status_fn = _get_tool_fn(rt, "get_runtime_and_presence_status")

            rt.presence.seconds_since_human_input = lambda: 0.2  # type: ignore[method-assign]
            rt.presence.notify_human_input()

            observed_during_exec: list[str] = []
            restored_pids: list[int] = []

            def fake_locate(app_q: str, force_foreground: bool = False):
                return {
                    "ok": True,
                    "mode": "activated_foreground" if force_foreground else "located_background_silent",
                    "pid": 8888,
                    "window_id": 303,
                    "app": "剪映专业版",
                    "bounds": (100, 80, 1280, 800),
                }

            def fake_click(x, y, **kwargs):
                observed_during_exec.append(rt.presence.active_lock_scope())
                return "foreground_direct"

            with (
                patch.object(rt.gui.ax, "get_frontmost_app_pid", return_value=4242),
                patch.object(rt.gui.ax, "locate_app_window_detail", side_effect=fake_locate),
                patch.object(rt.gui.ax, "restore_frontmost_app_pid", side_effect=lambda pid: restored_pids.append(pid) or True),
                patch.object(rt.gui.input, "click", side_effect=fake_click),
                patch.object(rt.gui, "get_post_action_summary", return_value={"visible_window_count": 1}),
            ):
                out1 = fast_loads(
                    m_act(
                        [{"type": "click", "app_name": "剪映专业版", "x": 500, "y": 400}],
                        release_control=False,
                    )
                )
                assert observed_during_exec == [LockScopeMode.GLOBAL_EXCLUSIVE.value]
                assert out1["lock_scope"] == LockScopeMode.WINDOW_EXCLUSIVE.value
                assert not rt.presence.is_full_input_lock_active()
                assert rt.presence.actively_locked_window_ids() == {303}
                assert restored_pids == []

                st_glob = fast_loads(status_fn(set_mode="global_exclusive"))
                assert st_glob["presence"]["forced_mode"] == ExecutionMode.EXCLUSIVE_FOREGROUND.value
                observed_during_exec.clear()
                out2 = fast_loads(
                    m_act(
                        [{"type": "click", "app_name": "剪映专业版", "x": 520, "y": 410}],
                        release_control=False,
                    )
                )
                assert observed_during_exec == [LockScopeMode.GLOBAL_EXCLUSIVE.value]
                assert out2["lock_scope"] == LockScopeMode.GLOBAL_EXCLUSIVE.value
                assert rt.presence.is_full_input_lock_active()

                st_win = fast_loads(status_fn(set_mode="window_exclusive"))
                assert st_win["presence"]["forced_mode"] == ExecutionMode.COOP_BACKGROUND.value
                assert not rt.presence.is_full_input_lock_active()
                observed_during_exec.clear()
                out3 = fast_loads(
                    m_act(
                        [{"type": "click", "app_name": "剪映专业版", "x": 540, "y": 420}],
                        release_control=False,
                    )
                )
                assert observed_during_exec == [LockScopeMode.WINDOW_EXCLUSIVE.value]
                assert out3["lock_scope"] == LockScopeMode.WINDOW_EXCLUSIVE.value

                status_fn(set_mode="auto")
                out4 = fast_loads(
                    m_act(
                        [{"type": "click", "app_name": "剪映专业版", "x": 560, "y": 430}],
                        release_control=True,
                        keep_target_frontmost=False,
                    )
                )
                assert out4["lock_scope"] == LockScopeMode.UNLOCKED.value
                assert rt.presence.actively_locked_window_ids() == set()
                assert restored_pids == [4242]
        finally:
            rt.presence.end_visual_exclusive_takeover(invoke_callback=False)
            rt.hud.shutdown()


def test_browser_window_exclusive_full_window_shield_and_takeover_pause_resume(tmp_path: Path):
    """验证浏览器操控 (browser_snapshot / browser_action) 自动挂载整窗原生护盾 (in_page_shield=False)，且支持点击『接管 / 交还给 AI』阻塞与续跑。"""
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
            b_snap = _get_tool_fn(rt, "browser_snapshot")
            b_act = _get_tool_fn(rt, "browser_action")

            fake_b_win = {
                "window_id": 505,
                "pid": 5005,
                "app": "Google Chrome",
                "title": "抖音创作者中心 - Google Chrome",
                "bounds": (120, 70, 1240, 820),
                "in_page_shield": False,
            }
            with (
                patch.object(rt.browser, "resolve_controlled_macos_window", return_value=fake_b_win),
                patch.object(rt.browser, "snapshot", return_value={"title": "抖音创作者中心", "url": "https://creator.douyin.com/", "elements": []}),
                patch.object(rt.browser, "execute_actions", return_value=[{"index": 0, "ok": True, "type": "click"}]),
            ):
                s_res = fast_loads(b_snap())
                assert s_res["title"] == "抖音创作者中心"
                assert rt.presence.active_lock_scope() == LockScopeMode.WINDOW_EXCLUSIVE.value
                assert rt.presence.actively_locked_window_ids() == {505}
                lw = rt.hud.locked_windows
                assert len(lw) == 1 and lw[0]["window_id"] == 505 and lw[0]["in_page_shield"] is False

                rt.hud.handle_worker_event("takeover_window", window_id=505)
                assert rt.presence.is_window_takeover_active(505)
                assert rt.presence.actively_locked_window_ids() == set()

                def _user_returns_control():
                    time.sleep(0.06)
                    rt.hud.handle_worker_event("release_takeover", window_id=505)

                threading.Thread(target=_user_returns_control, daemon=True).start()
                a_res = fast_loads(b_act([{"type": "click", "ref": "@1"}], settle_ms=0))
                assert a_res["actions"][0]["ok"] is True
                assert not rt.presence.is_window_takeover_active(505)
                assert rt.presence.actively_locked_window_ids() == {505}

                fast_loads(b_act([{"type": "cleanup_ai_tabs"}], return_snapshot=False))
                assert rt.presence.actively_locked_window_ids() == set()
                assert rt.presence.active_lock_scope() == LockScopeMode.UNLOCKED.value
        finally:
            rt.hud.shutdown()


def test_resolve_controlled_browser_window_cdp_multiwindow_and_ego(tmp_path: Path):
    """验证多 Chrome 窗口下优先命中 AI 工作窗且默认启用整窗原生护盾 (in_page_shield=False)，并支持 Ego 浏览器窗口识别。"""
    import types
    import sys as _sys
    from mac_hybrid_mcp.browser import BrowserManager
    from mac_hybrid_mcp.security import SecurityGateway

    bm = BrowserManager(preferred="cdp", cdp_endpoint="auto", state_dir=tmp_path, security=SecurityGateway())
    bm._cdp.use_native_window_shield = True

    fake_page = types.SimpleNamespace(is_closed=lambda: False, title=lambda: "blank_coro")
    bm._cdp._pages["s1:default"] = fake_page
    bm._cdp._run = lambda _coro, timeout=1.2: ""  # type: ignore[method-assign]

    fake_cg_wins = [
        # 0: 用户前台正在看的个人 Chrome 窗口
        {
            "kCGWindowLayer": 0,
            "kCGWindowOwnerName": "Google Chrome",
            "kCGWindowOwnerPID": 1001,
            "kCGWindowNumber": 901,
            "kCGWindowName": "YouTube - Google Chrome",
            "kCGWindowBounds": {"X": 40, "Y": 40, "Width": 1280, "Height": 820},
        },
        # 1: AI 后台新开的空白工作窗
        {
            "kCGWindowLayer": 0,
            "kCGWindowOwnerName": "Google Chrome",
            "kCGWindowOwnerPID": 1001,
            "kCGWindowNumber": 902,
            "kCGWindowName": "新标签页 - Google Chrome",
            "kCGWindowBounds": {"X": 120, "Y": 80, "Width": 1200, "Height": 780},
        },
        # 2: Ego Lite 独立浏览器窗
        {
            "kCGWindowLayer": 0,
            "kCGWindowOwnerName": "Ego Lite",
            "kCGWindowOwnerPID": 3003,
            "kCGWindowNumber": 903,
            "kCGWindowName": "抖音创作者中心 - Ego Lite",
            "kCGWindowBounds": {"X": 90, "Y": 60, "Width": 1260, "Height": 810},
        },
    ]

    import Quartz
    with patch.object(Quartz, "CGWindowListCopyWindowInfo", return_value=fake_cg_wins), patch.object(_sys, "platform", "darwin"):
        hit_cdp = bm.resolve_controlled_macos_window(tab_id="default", backend="cdp", session_id="s1")
        assert hit_cdp is not None
        assert hit_cdp["window_id"] == 902
        assert hit_cdp["in_page_shield"] is False

        if bm._ego is not None:
            bm._ego._slot_bindings["s1:default"] = {"space": 48, "label": "p1"}
            bm._ego._slot_titles["s1:default"] = "抖音创作者中心"
            hit_ego = bm.resolve_controlled_macos_window(tab_id="default", backend="ego", session_id="s1")
            assert hit_ego is not None
            assert hit_ego["window_id"] == 903
            assert hit_ego["in_page_shield"] is False
