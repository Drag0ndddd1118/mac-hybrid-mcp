from __future__ import annotations

import json
from pathlib import Path

from mac_hybrid_mcp.browser import is_real_chromium_remote_debugging_enabled
from mac_hybrid_mcp.macos.hud import (
    compute_optimal_hud_tick_interval_sec,
    reconcile_space_locked_window_bounds,
)


def test_shield_visible_runs_at_60hz() -> None:
    dt = compute_optimal_hud_tick_interval_sec(
        want_visible=False,
        aura_alpha=0.0,
        capsule_alpha=0.0,
        spring_in_motion=False,
        ripple_active=False,
        shield_visible=True,
    )
    assert dt is not None and abs(dt - (1.0 / 60.0)) < 1e-6


def test_reconcile_space_swipe_plane_sliding_prevents_separation() -> None:
    prim_h = 956.0
    prev_cocoa = (236.0, 134.0, 1200.0, 789.0)
    rec = reconcile_space_locked_window_bounds(
        target_exists=True,
        target_is_onscreen=True,
        target_quartz_bounds=(-714.0, 33.0, 1200.0, 789.0),
        target_spaces=(1,),
        active_space=1,
        display_animating=False,
        space_switch_cooldown_active=False,
        prev_cocoa_bounds=prev_cocoa,
        shield_quartz_bounds=(-714.0, 33.0, 1200.0, 789.0),
        shield_bound_space=1,
        primary_screen_height=prim_h,
    )
    assert rec["should_suspend"] is False
    assert rec["is_space_transitioning"] is True
    assert rec["freeze_frame"] is True
    assert rec["cocoa_bounds"] == prev_cocoa
    assert rec["interactive_on_active_space"] is False


def test_reconcile_off_space_window_stays_coresident_without_suspend() -> None:
    prev_cocoa = (236.0, 134.0, 1200.0, 789.0)
    rec = reconcile_space_locked_window_bounds(
        target_exists=True,
        target_is_onscreen=False,
        target_quartz_bounds=(236.0, 33.0, 1200.0, 789.0),
        target_spaces=(1,),
        active_space=1068,
        display_animating=False,
        space_switch_cooldown_active=False,
        prev_cocoa_bounds=prev_cocoa,
        shield_quartz_bounds=(236.0, 33.0, 1200.0, 789.0),
        shield_bound_space=1,
        primary_screen_height=956.0,
    )
    assert rec["should_suspend"] is False
    assert rec["on_active_space"] is False
    assert rec["freeze_frame"] is True
    assert rec["cocoa_bounds"] == prev_cocoa
    assert rec["interactive_on_active_space"] is False


def test_reconcile_minimized_window_suspends_cleanly() -> None:
    rec = reconcile_space_locked_window_bounds(
        target_exists=True,
        target_is_onscreen=False,
        target_quartz_bounds=(236.0, 33.0, 1200.0, 789.0),
        target_spaces=(),
        active_space=1,
        display_animating=False,
        space_switch_cooldown_active=False,
        prev_cocoa_bounds=(236.0, 134.0, 1200.0, 789.0),
        shield_quartz_bounds=None,
        shield_bound_space=1,
        primary_screen_height=956.0,
    )
    assert rec["should_suspend"] is True


def test_reconcile_normal_window_drag_updates_immediately() -> None:
    prev_cocoa = (236.0, 134.0, 1200.0, 789.0)
    rec = reconcile_space_locked_window_bounds(
        target_exists=True,
        target_is_onscreen=True,
        target_quartz_bounds=(296.0, 33.0, 1200.0, 789.0),
        target_spaces=(1,),
        active_space=1,
        display_animating=False,
        space_switch_cooldown_active=False,
        prev_cocoa_bounds=prev_cocoa,
        shield_quartz_bounds=(236.0, 33.0, 1200.0, 789.0),
        shield_bound_space=1,
        primary_screen_height=956.0,
    )
    assert rec["should_suspend"] is False
    assert rec["freeze_frame"] is False
    assert rec["cocoa_bounds"] == (296.0, 134.0, 1200.0, 789.0)
    assert rec["interactive_on_active_space"] is True


def test_detect_real_chromium_remote_debugging_enabled(tmp_path: Path) -> None:
    udir = tmp_path / "Chrome"
    udir.mkdir()
    (udir / "Local State").write_text(
        json.dumps({"devtools": {"remote_debugging": {"user-enabled": True}}}),
        encoding="utf-8",
    )
    assert is_real_chromium_remote_debugging_enabled(user_data_dirs=[udir]) is True
    (udir / "Local State").write_text(
        json.dumps({"devtools": {"remote_debugging": {"user-enabled": False}}}),
        encoding="utf-8",
    )
    assert is_real_chromium_remote_debugging_enabled(user_data_dirs=[udir]) is False
