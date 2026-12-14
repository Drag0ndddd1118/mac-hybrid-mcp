"""Regression tests for v1.2.3:
1. Three-tier 4-edge liquid-glass aura targets (`exited` vs `takeover` baseline vs `ai_active` boosted + wider spread) & smooth critically-damped spring transitions across all 6 state pairs;
2. Stage Manager (`台前调度`) same-Space switch / Cmd+H instant suspend (`should_suspend=True` when `on_active_space=True` and `not target_is_onscreen` or parked in left strip) + `60Hz` app-activation wake boost & zero cooldown freeze when already onscreen on active Space;
3. Native window top-left traffic lights (`98x42pt`), fullscreen hover menu popup (`layer > 0`), and top `36pt` titlebar drag passthrough while keeping body content locked;
4. Multi-agent anti-collision coordination (`MultiAgentCoordinator`, session-scoped `release_control=True` window/exclusive ownership reference counting, peer-safe `cleanup_ai_tabs`, and cross-session Read-Modify-Write lost-update conflict guard).
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from mac_hybrid_mcp.config import AppConfig
from mac_hybrid_mcp.fast_json import fast_loads
from mac_hybrid_mcp.macos.engine import MacGUIEngine
from mac_hybrid_mcp.macos.hud import (
    HudController,
    HudVisualState,
    build_hud_payload,
    compute_aura_tier_targets,
    compute_optimal_hud_tick_interval_sec,
    reconcile_space_locked_window_bounds,
    step_critically_damped_spring,
)
from mac_hybrid_mcp.presence import (
    is_point_in_native_window_menu_popup,
    is_point_in_window_chrome_passthrough_zone,
    should_block_human_pointer_for_locked_windows,
)
from mac_hybrid_mcp.server import RuntimeContainer
from mac_hybrid_mcp.session_mux import (
    derive_session_id_from_http_scope,
)


def _get_tool_fn(rt: RuntimeContainer, name: str):
    if hasattr(rt.mcp, "registered_tools"):
        return next(fn for n, _, fn in rt.mcp.registered_tools if n == name)
    return rt.mcp._tool_manager.get_tool(name).fn


def test_three_tier_aura_targets_and_silky_spring_transitions() -> None:
    # Tier 0: Exited
    assert compute_aura_tier_targets("exited") == (0.0, 0.0)
    assert compute_aura_tier_targets("hidden") == (0.0, 0.0)

    # Tier 1: User Temporary Takeover (exact baseline 4-edge glow, boost=0.0)
    assert compute_aura_tier_targets("takeover") == (1.0, 0.0)
    assert compute_aura_tier_targets("paused") == (1.0, 0.0)

    # Tier 2: AI Active Control (presence=1.0, boost=1.0, nudged up to 1.18)
    assert compute_aura_tier_targets("ai_active") == (1.0, 1.0)
    p_nudge, b_nudge = compute_aura_tier_targets("ai_active", nudge_strength=1.0)
    assert p_nudge == 1.0 and b_nudge > 1.15

    # Smooth monotonic transition across Exited -> AI Active -> User Takeover -> Exited at 60Hz (~0.28s)
    presence, p_vel = 0.0, 0.0
    boost, b_vel = 0.0, 0.0
    dt = 1.0 / 60.0

    # 1) Exited -> AI Active
    for _ in range(18):  # 0.30s
        next_p, p_vel = step_critically_damped_spring(presence, p_vel, 1.0, dt, omega=18.5)
        next_b, b_vel = step_critically_damped_spring(boost, b_vel, 1.0, dt, omega=18.5)
        assert next_p >= presence and next_p <= 1.0001  # monotonic, zero overshoot
        assert next_b >= boost and next_b <= 1.0001
        presence, boost = next_p, next_b
    assert presence > 0.96 and boost > 0.96

    # 2) AI Active -> User Takeover (presence stays ~1.0, boost glides 1.0 -> 0.0 smoothly)
    mid_boosts = []
    for _ in range(20):
        presence, p_vel = step_critically_damped_spring(presence, p_vel, 1.0, dt, omega=18.5)
        boost, b_vel = step_critically_damped_spring(boost, b_vel, 0.0, dt, omega=18.5)
        mid_boosts.append(boost)
        assert presence > 0.96
    assert 0.15 < mid_boosts[4] < 0.85  # smooth intermediate frames, not an instant cut
    assert boost < 0.04

    # 3) User Takeover -> Exited (presence glides 1.0 -> 0.0 smoothly)
    for _ in range(22):
        presence, p_vel = step_critically_damped_spring(presence, p_vel, 0.0, dt, omega=20.0)
        boost, b_vel = step_critically_damped_spring(boost, b_vel, 0.0, dt, omega=22.0)
    assert presence < 0.03 and boost < 0.01


def test_global_exclusive_pause_keeps_takeover_aura_until_stopped() -> None:
    # Default standalone PAUSED payload keeps aura=False for backwards compatibility
    p_default = build_hud_payload(HudVisualState.PAUSED, progress=0.5)
    assert p_default["aura"] is False
    assert p_default["aura_mode"] == "exited"

    # Global exclusive session paused by user -> keeps baseline takeover aura!
    with patch.object(HudController, "_send_worker_frame_locked"):
        hud = HudController(enabled=True)
        try:
            ex_frame = hud.show_exclusive(target="Google Chrome")
            assert ex_frame["aura"] is True
            assert ex_frame["aura_mode"] == "ai_active"

            hud.set_manual_paused_flag(True)
            paused_frame = hud.show_paused(manual=True)
            assert paused_frame["state"] == "paused"
            assert paused_frame["aura"] is True
            assert paused_frame["aura_mode"] == "takeover"

            # Clicking "终止任务" (show_stopped) exits completely (aura=False, aura_mode="exited")
            hud.show_stopped()
            stopped_frame = hud.last_payload
            assert stopped_frame["aura"] is False
            assert stopped_frame["aura_mode"] == "exited"
        finally:
            hud.shutdown()


def test_stage_manager_same_space_switch_suspends_and_wake_boost_runs_60hz() -> None:
    disp = [(0.0, 0.0, 1470.0, 956.0)]
    prev_cocoa = (236.0, 134.0, 1200.0, 789.0)

    # 1) Stage Manager switches to another app on the SAME Space (active_space=1, target_spaces=(1,), target_is_onscreen=False)
    rec_offstage = reconcile_space_locked_window_bounds(
        target_exists=True,
        target_is_onscreen=False,
        target_quartz_bounds=(236.0, 33.0, 1200.0, 789.0),
        target_spaces=(1,),
        active_space=1,
        display_animating=False,
        space_switch_cooldown_active=False,
        prev_cocoa_bounds=prev_cocoa,
        shield_quartz_bounds=(236.0, 33.0, 1200.0, 789.0),
        shield_bound_space=1,
        primary_screen_height=956.0,
        display_rects=disp,
    )
    assert rec_offstage["should_suspend"] is True

    # 2) Window shrunk/pushed into Stage Manager left thumbnail strip on active Space -> suspends immediately
    rec_strip = reconcile_space_locked_window_bounds(
        target_exists=True,
        target_is_onscreen=True,
        target_quartz_bounds=(-980.0, 80.0, 1100.0, 720.0),
        target_spaces=(1,),
        active_space=1,
        display_animating=False,
        space_switch_cooldown_active=False,
        prev_cocoa_bounds=prev_cocoa,
        shield_quartz_bounds=None,
        shield_bound_space=1,
        primary_screen_height=956.0,
        display_rects=disp,
    )
    assert rec_strip["should_suspend"] is True

    # 3) Switching BACK to window on active Space while cooldown timer is still active:
    #    must NOT freeze or mark is_space_transitioning=True once target_is_onscreen=True!
    rec_return = reconcile_space_locked_window_bounds(
        target_exists=True,
        target_is_onscreen=True,
        target_quartz_bounds=(236.0, 33.0, 1200.0, 789.0),
        target_spaces=(1,),
        active_space=1,
        display_animating=False,
        space_switch_cooldown_active=True,
        prev_cocoa_bounds=None,
        shield_quartz_bounds=None,
        shield_bound_space=0,
        primary_screen_height=956.0,
        display_rects=disp,
    )
    assert rec_return["should_suspend"] is False
    assert rec_return["is_space_transitioning"] is False
    assert rec_return["interactive_on_active_space"] is True
    assert rec_return["cocoa_bounds"] == (236.0, 134.0, 1200.0, 789.0)

    # 4) App activation wake boost forces 60Hz tick instead of 0.25s (4Hz) while waiting for Stage Manager slide-in
    dt_idle = compute_optimal_hud_tick_interval_sec(
        False, 0.0, 0.0, False, False, shield_visible=False, shield_pending=True, wake_boost_active=False
    )
    dt_boost = compute_optimal_hud_tick_interval_sec(
        False, 0.0, 0.0, False, False, shield_visible=False, shield_pending=True, wake_boost_active=True
    )
    assert dt_idle == pytest.approx(0.25)
    assert dt_boost == pytest.approx(1.0 / 60.0)


def test_window_traffic_lights_fullscreen_popup_and_titlebar_drag_passthrough() -> None:
    win_bounds = (100.0, 60.0, 1100.0, 760.0)
    # Green zoom/fullscreen button (dx=60, dy=20) & titlebar drag (dx=520, dy=20) pass through
    assert is_point_in_window_chrome_passthrough_zone(160.0, 80.0, win_bounds) is True
    assert is_point_in_window_chrome_passthrough_zone(620.0, 80.0, win_bounds) is True
    # Content body (dx=520, dy=220) is NOT in chrome passthrough zone
    assert is_point_in_window_chrome_passthrough_zone(620.0, 280.0, win_bounds) is False

    z_windows = [
        {"window_id": 101, "pid": 1001, "app": "Google Chrome", "layer": 0, "bounds": win_bounds},
    ]
    # With allow_window_chrome=True (LeftMouseDown), traffic lights & titlebar drag return None (allowed), body returns 101 (blocked)
    assert (
        should_block_human_pointer_for_locked_windows(
            0, 160.0, 80.0, {101}, z_windows, allow_window_chrome=True
        )
        is None
    )
    assert (
        should_block_human_pointer_for_locked_windows(
            0, 620.0, 80.0, {101}, z_windows, allow_window_chrome=True
        )
        is None
    )
    assert (
        should_block_human_pointer_for_locked_windows(
            0, 620.0, 280.0, {101}, z_windows, allow_window_chrome=True
        )
        == 101
    )

    # Hovering green traffic-light pops up macOS fullscreen/tiling menu at layer 101 extending to dy=130 -> allowed!
    z_with_zoom_popup = [
        {"window_id": 9901, "pid": 1001, "app": "Google Chrome", "layer": 101, "bounds": (112.0, 96.0, 240.0, 168.0)},
        {"window_id": 101, "pid": 1001, "app": "Google Chrome", "layer": 0, "bounds": win_bounds},
    ]
    assert is_point_in_native_window_menu_popup(180.0, 160.0, z_with_zoom_popup) is True
    assert (
        should_block_human_pointer_for_locked_windows(
            0, 180.0, 160.0, {101}, z_with_zoom_popup, allow_window_chrome=True
        )
        is None
    )


def test_multi_agent_session_scoped_window_locks_and_file_conflict_guard(tmp_path: Path) -> None:
    # Distinct conversation headers derive distinct session IDs automatically
    s_a = derive_session_id_from_http_scope({"headers": [(b"x-conversation-id", b"conv-session-alpha")]})
    s_b = derive_session_id_from_http_scope({"headers": [(b"x-conversation-id", b"conv-mcp-review")]})
    assert s_a != s_b

    cfg = AppConfig(
        tmp_path,
        tmp_path / ".env",
        tmp_path / "oauth",
        tmp_path / "macros",
        tmp_path / "audit",
        workspace_dir=tmp_path / "ws",
    )
    shared_dir = tmp_path / "downloads"
    shared_dir.mkdir(parents=True, exist_ok=True)
    cfg.browse_roots["downloads"] = shared_dir
    cfg.writable_roots = {"workspace", "downloads"}

    with patch.object(MacGUIEngine, "warmup_frameworks"), patch.object(HudController, "_send_worker_frame_locked"):
        rt = RuntimeContainer(cfg)
        try:
            status_fn = _get_tool_fn(rt, "get_runtime_and_presence_status")
            read_fn = _get_tool_fn(rt, "read_or_browse_path")
            write_fn = _get_tool_fn(rt, "write_workspace_file")

            job_a = fast_loads(status_fn(new_task=True))["task_space"]
            job_b = fast_loads(status_fn(new_task=True))["task_space"]
            assert job_a != job_b

            # 1) Session A locks Flow browser window 505; Session B locks Preview window 606 AND shares 505
            rt.hud.lock_window(505, 5005, "Google Chrome", (100, 80, 1200, 800), presence=rt.presence, session_id=job_a)
            rt.hud.lock_window(505, 5005, "Google Chrome", (100, 80, 1200, 800), presence=rt.presence, session_id=job_b)
            rt.hud.lock_window(606, 6006, "预览", (200, 120, 900, 700), presence=rt.presence, session_id=job_b)
            rt.presence.begin_or_extend_visual_exclusive(app_name="Google Chrome", lease_sec=30.0, session_id=job_a)

            # Session B finishes and calls release_control=True with its task_space:
            # - Window 606 (owned only by B) unlocks!
            # - Window 505 (still owned by A) stays locked!
            # - Session A's visual exclusive lease stays active!
            st_after_b = fast_loads(status_fn(release_control=True, task_space=job_b))
            assert rt.presence.actively_locked_window_ids() == {505}
            assert rt.presence.is_visual_exclusive_active() is True
            assert st_after_b["multi_agent"]["peer_session_count"] >= 1

            # Now Session A finishes and releases control -> Window 505 and visual exclusive both release cleanly!
            fast_loads(status_fn(release_control=True, task_space=job_a))
            assert rt.presence.actively_locked_window_ids() == set()
            assert rt.presence.is_visual_exclusive_active() is False

            # 2) Cross-session Read-Modify-Write lost-update protection on shared files
            w1 = fast_loads(
                write_fn(
                    rel_path="shared_code.py",
                    content="VALUE = 1\n",
                    overwrite=True,
                    backup_existing=False,
                    root="downloads",
                    task_space=job_a,
                )
            )
            sha_v1 = w1["sha256_prefix"]
            assert len(sha_v1) == 16

            # Both Session A and Session B read v1
            assert "VALUE = 1" in read_fn(root="downloads", rel_path="shared_code.py", task_space=job_a)
            assert "VALUE = 1" in read_fn(root="downloads", rel_path="shared_code.py", task_space=job_b)

            # Session A writes v2 first
            w2 = fast_loads(
                write_fn(
                    rel_path="shared_code.py",
                    content="VALUE = 2\n",
                    overwrite=True,
                    backup_existing=False,
                    root="downloads",
                    task_space=job_a,
                )
            )
            assert w2["sha256_prefix"] != sha_v1
            assert w2.get("peer_notice") is not None

            # Session B now attempts to overwrite based on stale v1 read -> blocked automatically!
            w_conflict = fast_loads(
                write_fn(
                    rel_path="shared_code.py",
                    content="VALUE = 999_CLOBBER\n",
                    overwrite=True,
                    backup_existing=False,
                    root="downloads",
                    task_space=job_b,
                )
            )
            assert "error" in w_conflict and "并发写冲突拦截" in w_conflict["error"]
            assert (shared_dir / "shared_code.py").read_text(encoding="utf-8") == "VALUE = 2\n"

            # Once Session B re-reads v2, Session B can cleanly write v3!
            assert "VALUE = 2" in read_fn(root="downloads", rel_path="shared_code.py", task_space=job_b)
            w3 = fast_loads(
                write_fn(
                    rel_path="shared_code.py",
                    content="VALUE = 3\n",
                    overwrite=True,
                    backup_existing=False,
                    root="downloads",
                    task_space=job_b,
                    expected_sha256=w2["sha256_prefix"],
                )
            )
            assert w3.get("created") is True
            assert (shared_dir / "shared_code.py").read_text(encoding="utf-8") == "VALUE = 3\n"
        finally:
            rt.hud.shutdown()
