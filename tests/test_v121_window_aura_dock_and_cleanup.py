"""Regression tests for v1.2.1 live UX & functional fixes:
1. Embedded in-window 57pt dock geometry (`compute_embedded_window_dock_rect`) + backwards-compatible `compute_window_control_bar_rect`;
2. Hardware `CGEventTap` HUD button hit-testing (`hit_test_live_hud_controls`) across `global_exclusive`, `window_exclusive`, `takeover`, and `manual_paused` states, with Z-Order occlusion safety;
3. Global `resume` / `toggle_pause` unpausing `manual_paused` while stale per-window callbacks remain blocked;
4. Reliable `cleanup_ai_tabs` & `cleanup_all_ai_browser_tabs` even when `manual_paused=True` or page is taken over (`_mcp_taken=True`), closing even the final isolated AI window tab and unlocking browser window shields.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from mac_hybrid_mcp.config import AppConfig
from mac_hybrid_mcp.macos.engine import MacGUIEngine
from mac_hybrid_mcp.macos.hud import (
    HudController,
    compute_embedded_window_dock_rect,
    compute_window_control_bar_rect,
)
from mac_hybrid_mcp.presence import (
    hit_test_live_hud_controls,
)
from mac_hybrid_mcp.server import RuntimeContainer


def test_embedded_window_dock_rect_inside_window_and_dock_safe():
    # Standard window well inside visible screen -> centered horizontally, 20pt inside bottom edge
    win = (200.0, 180.0, 1000.0, 720.0)
    vis = (0.0, 70.0, 1470.0, 853.0)
    bx, by, bw, bh = compute_embedded_window_dock_rect(win, vis, bar_width=340.0, bar_height=57.0, bottom_inset=20.0)
    assert (bw, bh) == (340.0, 57.0)
    assert bx == pytest.approx(200.0 + (1000.0 - 340.0) * 0.5)
    assert by == pytest.approx(200.0)  # wy (180) + 20pt inside window!
    assert bx >= win[0] and (bx + bw) <= (win[0] + win[2])
    assert by >= win[1] and (by + bh) <= (win[1] + win[3])

    # Window extending below macOS Dock (wy=10 < vy=70) -> capsule floats up above Dock while staying inside window
    low_win = (200.0, 10.0, 1000.0, 720.0)
    bx2, by2, bw2, bh2 = compute_embedded_window_dock_rect(low_win, vis, bar_width=340.0, bar_height=57.0)
    assert by2 >= vis[1] + 10.0
    assert (by2 + bh2) <= (low_win[1] + low_win[3])

    # Drag offset clamped safely inside window
    bx3, by3, _, _ = compute_embedded_window_dock_rect(
        win, vis, bar_width=340.0, bar_height=57.0, drag_offset=(9999.0, 9999.0)
    )
    assert (bx3 + 340.0) <= (win[0] + win[2] - 12.0)
    assert (by3 + 57.0) <= (win[1] + win[3] - 16.0)

    # Legacy function preserved untouched
    _, _, leg_w, leg_h = compute_window_control_bar_rect((100, 100, 900, 700), (0, 0, 1440, 900))
    assert (leg_w, leg_h) == (396.0, 58.0)


def test_hit_test_live_hud_controls_in_takeover_paused_and_occluded_states():
    hud_controls = [
        {
            "kind": "window",
            "window_id": 40553,
            "rect": [430.0, 720.0, 340.0, 57.0],
            "buttons": [
                {"event": "release_takeover", "rect": [610.0, 731.5, 76.0, 34.0]},
                {"event": "cancel", "rect": [694.0, 731.5, 76.0, 34.0]},
            ],
        }
    ]
    # Chrome (40553) is topmost at (640, 748) -> hits "release_takeover" button in takeover state!
    wins_chrome_front = [
        {"window_id": 40553, "pid": 4649, "app": "Google Chrome", "layer": 0, "bounds": [231, 100, 1200, 789]},
        {"window_id": 38272, "pid": 2133, "app": "Antigravity", "layer": 0, "bounds": [0, 33, 1470, 923]},
    ]
    hit_btn = hit_test_live_hud_controls(640.0, 748.0, hud_controls, window_entries=wins_chrome_front)
    assert hit_btn == {"hit": "button", "event": "release_takeover", "window_id": 40553, "kind": "window"}

    # Drag area hit on left side of embedded capsule
    hit_bar = hit_test_live_hud_controls(460.0, 748.0, hud_controls, window_entries=wins_chrome_front)
    assert hit_bar == {"hit": "bar", "event": "", "window_id": 40553, "kind": "window"}

    # User puts Antigravity (38272) IN FRONT OF Chrome (40553) covering (640, 748) -> must NOT fire Chrome's hidden button!
    wins_occluded = [
        {"window_id": 38272, "pid": 2133, "app": "Antigravity", "layer": 0, "bounds": [0, 33, 1470, 923]},
        {"window_id": 40553, "pid": 4649, "app": "Google Chrome", "layer": 0, "bounds": [231, 100, 1200, 789]},
    ]
    assert hit_test_live_hud_controls(640.0, 748.0, hud_controls, window_entries=wins_occluded) is None

    # Global paused dock ("kind": "dock") works regardless of underlying app windows (solves SkyLight _pin_capsule click-through!)
    paused_dock = [
        {
            "kind": "dock",
            "window_id": None,
            "rect": [550.0, 840.0, 360.0, 57.0],
            "buttons": [
                {"event": "toggle_pause", "rect": [730.0, 851.5, 84.0, 34.0]},
                {"event": "cancel", "rect": [822.0, 851.5, 76.0, 34.0]},
            ],
        }
    ]
    hit_dock = hit_test_live_hud_controls(760.0, 865.0, paused_dock, window_entries=wins_occluded)
    assert hit_dock == {"hit": "button", "event": "toggle_pause", "window_id": None, "kind": "dock"}


def test_presence_dispatches_hud_button_in_manual_paused_and_takeover(tmp_path):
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
            rt.hud.lock_window(40553, 4649, "Google Chrome", (200, 100, 1200, 789), presence=rt.presence)
            # Simulate hud_worker reporting embedded window capsule buttons
            rt.presence.report_visible_controls(
                None,
                [40553],
                {"40553": [430.0, 720.0, 340.0, 57.0]},
                [
                    {
                        "kind": "window",
                        "window_id": 40553,
                        "rect": [430.0, 720.0, 340.0, 57.0],
                        "buttons": [
                            {"event": "takeover_window", "rect": [610.0, 731.5, 76.0, 34.0]},
                            {"event": "cancel", "rect": [694.0, 731.5, 76.0, 34.0]},
                        ],
                    }
                ],
            )
            # 1) Click "接管"
            hit1 = rt.presence.hit_test_hud_control_at(640.0, 748.0)
            assert hit1 and hit1["event"] == "takeover_window"
            rt.presence._dispatch_live_hud_button_click(hit1["event"], hit1["window_id"], synchronous=True)
            assert rt.presence.is_window_takeover_active(40553)

            # 2) hud_worker updates button to "release_takeover" ("交还给 AI") while takeover=True
            rt.presence.report_visible_controls(
                None,
                [40553],
                {"40553": [430.0, 720.0, 340.0, 57.0]},
                [
                    {
                        "kind": "window",
                        "window_id": 40553,
                        "rect": [430.0, 720.0, 340.0, 57.0],
                        "buttons": [
                            {"event": "release_takeover", "rect": [594.0, 731.5, 92.0, 34.0]},
                            {"event": "cancel", "rect": [694.0, 731.5, 76.0, 34.0]},
                        ],
                    }
                ],
            )
            hit2 = rt.presence.hit_test_hud_control_at(630.0, 748.0)
            assert hit2 and hit2["event"] == "release_takeover"
            rt.presence._dispatch_live_hud_button_click(hit2["event"], hit2["window_id"], synchronous=True)
            assert not rt.presence.is_window_takeover_active(40553)

            # 3) Global manual_paused state: stale window callback blocked, but global "resume" / "toggle_pause" unpauses!
            rt.presence.set_manual_pause(True, hud=rt.hud)
            assert rt.presence.is_manual_paused()
            rt.hud.handle_worker_event("release_takeover", 40553)
            assert rt.presence.is_manual_paused()
            rt.hud.handle_worker_event("resume", None)
            assert not rt.presence.is_manual_paused()
        finally:
            rt.hud.shutdown()


def test_cleanup_ai_tabs_succeeds_while_manual_paused_and_closes_last_isolated_tab(tmp_path):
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
            cdp = rt.browser._cdp
            cdp._is_isolated_ai_profile = True

            closed_flags = []

            def make_fake_page(name: str):
                state = {"closed": False, "url": f"https://www.xiaohongshu.com/{name}"}

                async def close():
                    state["closed"] = True
                    closed_flags.append(name)

                async def goto(u, **_kw):
                    state["url"] = u

                p = SimpleNamespace(
                    url=state["url"],
                    _mcp_taken=True,  # Even taken-over page must clean up!
                    is_closed=lambda: state["closed"],
                    close=close,
                    goto=goto,
                    evaluate=AsyncMock(),
                )
                return p

            p1 = make_fake_page("tab1")
            p2 = make_fake_page("tab2")
            cdp._context = SimpleNamespace(pages=[p1, p2])
            for idx, pg in enumerate((p1, p2), 1):
                slot = f"job_test:xhs_{idx}"
                cdp._pages[slot] = pg
                cdp._ai_created_page_ids.add(id(pg))
                rt.browser.tab_registry.register_ai_tab("cdp", slot, "job_test", str(id(pg)))

            rt.hud.lock_window(40553, 4649, "Google Chrome", (200, 100, 1200, 789), presence=rt.presence)
            # Pause globally (exact state user was in when clicking menubar "清理 AI 后台标签页")
            rt.presence.set_manual_pause(True, hud=rt.hud)
            assert rt.presence.is_manual_paused()
            assert rt.browser.tab_registry.summary()["managed_count"] == 2

            out = rt.cleanup_all_ai_browser_tabs()
            assert out["ok"] is True
            assert set(closed_flags) == {"tab1", "tab2"}
            assert rt.browser.tab_registry.summary()["managed_count"] == 0
            assert not rt.hud.has_locked_window()
            assert 40553 not in rt.presence.actively_locked_window_ids()
        finally:
            rt.hud.shutdown()
