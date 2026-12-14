"""v2.1.0 tests for Visual/Custom-Drawn Task Auto-Exclusive Takeover (18s sliding lease)."""
from __future__ import annotations

import time
import unittest
from unittest import mock

from mac_hybrid_mcp.macos.engine import MacGUIEngine
from mac_hybrid_mcp.presence import ExecutionMode, PresenceCoordinator
from mac_hybrid_mcp.security import SecurityGateway


class TestVisualExclusiveTakeoverV210(unittest.TestCase):
    def test_sliding_lease_lifecycle_and_one_shot_restore(self) -> None:
        p = PresenceCoordinator(idle_threshold_sec=10.0)
        p.seconds_since_human_input = lambda: 0.5  # type: ignore[method-assign]
        p.notify_human_input()
        self.assertEqual(p.current_mode(), ExecutionMode.COOP_BACKGROUND)

        ended_calls: list[tuple[int | None, str]] = []
        p.bind_visual_exclusive_end_callback(lambda pid, app: ended_calls.append((pid, app)))

        ok = p.begin_or_extend_visual_exclusive(app_name="WeChat", lease_sec=0.35, saved_user_front_pid=4242)
        self.assertTrue(ok)
        self.assertTrue(p.is_visual_exclusive_active())
        self.assertEqual(p.current_mode(), ExecutionMode.EXCLUSIVE_FOREGROUND)
        self.assertFalse(p.has_human_intervened_since(time.monotonic() - 1.0))

        ok2 = p.begin_or_extend_visual_exclusive(app_name="WeChat", lease_sec=0.35, saved_user_front_pid=9999)
        self.assertTrue(ok2)
        snap = p.status_snapshot()
        self.assertTrue(snap["visual_exclusive_takeover"]["auto_enabled"])
        self.assertTrue(snap["visual_exclusive_takeover"]["active"])
        self.assertEqual(snap["visual_exclusive_takeover"]["app"], "WeChat")
        self.assertGreater(snap["visual_exclusive_takeover"]["remaining_sec"], 0.0)

        time.sleep(0.55)
        self.assertFalse(p.is_visual_exclusive_active())
        self.assertEqual(ended_calls, [(4242, "WeChat")])

    def test_instant_user_reclaim_cancels_lease_without_old_restore(self) -> None:
        p = PresenceCoordinator(idle_threshold_sec=10.0)
        ended_calls: list[tuple[int | None, str]] = []
        p.bind_visual_exclusive_end_callback(lambda pid, app: ended_calls.append((pid, app)))

        p.begin_or_extend_visual_exclusive(app_name="WeChat", lease_sec=18.0, saved_user_front_pid=4242)
        self.assertTrue(p.is_visual_exclusive_active())

        p.set_manual_pause(True)
        self.assertFalse(p.is_visual_exclusive_active())
        self.assertEqual(p.current_mode(), ExecutionMode.COOP_BACKGROUND)
        self.assertEqual(ended_calls, [])

        p.set_manual_pause(False)
        p.register_controlled_window(101, 888, "WeChat")
        p.begin_or_extend_visual_exclusive(app_name="WeChat", lease_sec=18.0, saved_user_front_pid=4242)
        self.assertTrue(p.is_visual_exclusive_active())
        p.set_window_takeover(True, window_id=101)
        self.assertFalse(p.is_visual_exclusive_active())
        self.assertEqual(p.current_mode(), ExecutionMode.COOP_BACKGROUND)

    def test_runtime_toggle_disables_auto_visual_exclusive(self) -> None:
        p = PresenceCoordinator(idle_threshold_sec=10.0)
        p.seconds_since_human_input = lambda: 0.5  # type: ignore[method-assign]
        p.notify_human_input()
        self.assertTrue(p.is_visual_exclusive_auto_enabled())
        p.set_visual_exclusive_auto(False)
        self.assertFalse(p.is_visual_exclusive_auto_enabled())
        self.assertFalse(p.begin_or_extend_visual_exclusive(app_name="WeChat", lease_sec=18.0, saved_user_front_pid=4242))
        self.assertEqual(p.current_mode(), ExecutionMode.COOP_BACKGROUND)

    def test_engine_batch_classifier_and_no_ping_pong_restore(self) -> None:
        p = PresenceCoordinator(idle_threshold_sec=10.0)
        p.seconds_since_human_input = lambda: 0.5  # type: ignore[method-assign]
        p.notify_human_input()
        sec = SecurityGateway(profile="standard")
        eng = MacGUIEngine(presence=p, security=sec)

        needs, app = eng._batch_needs_visual_exclusive([{"type": "paste", "app": "WeChat", "text": "hello"}])
        self.assertTrue(needs)
        self.assertEqual(app, "WeChat")

        needs2, _ = eng._batch_needs_visual_exclusive([{"type": "click", "from_screenshot": True, "img_x": 100, "img_y": 200}])
        self.assertTrue(needs2)

        needs3, _ = eng._batch_needs_visual_exclusive([{"type": "wait_ms", "ms": 10}])
        self.assertFalse(needs3)

        p.begin_or_extend_visual_exclusive(app_name="WeChat", lease_sec=18.0, saved_user_front_pid=4242)
        eng._pending_restore_front_pid = 4242
        with mock.patch.object(eng.ax, "restore_frontmost_app_pid", return_value=True) as m_restore:
            self.assertFalse(eng.restore_pending_borrowed_focus())
            m_restore.assert_not_called()
        p.end_visual_exclusive_takeover(invoke_callback=False)

    def test_v211_standalone_activate_and_stale_window_fallback(self) -> None:
        import numpy as np

        p = PresenceCoordinator(idle_threshold_sec=10.0)
        p.seconds_since_human_input = lambda: 0.5  # type: ignore[method-assign]
        p.notify_human_input()
        sec = SecurityGateway(profile="standard")
        eng = MacGUIEngine(presence=p, security=sec)

        # 1. Standalone activate triggers full foreground takeover
        needs_act, app_act = eng._batch_needs_visual_exclusive([{"type": "activate", "app": "WeChat"}])
        self.assertTrue(needs_act)
        self.assertEqual(app_act, "WeChat")

        # Explicit background activate stays silent
        needs_bg_act, _ = eng._batch_needs_visual_exclusive([{"type": "activate", "app": "WeChat", "background": True}])
        self.assertFalse(needs_bg_act)

        # 2. Explicit release fires immediately before 60s failsafe
        released: list[tuple[int | None, str]] = []
        p.bind_visual_exclusive_end_callback(lambda pid, a: released.append((pid, a)))
        p.begin_or_extend_visual_exclusive(app_name="WeChat", lease_sec=60.0, saved_user_front_pid=5555)
        self.assertTrue(p.is_visual_exclusive_active())
        p.end_visual_exclusive_takeover(reason="explicit_release", invoke_callback=True)
        self.assertFalse(p.is_visual_exclusive_active())
        self.assertEqual(released, [(5555, "WeChat")])

        # 3. Stale window_id capture falls back cleanly to cached bounds region / full screen
        vis = eng.vision
        vis._known_window_meta[99999] = ((100, 120, 400, 300), "WeChat")
        fake_rgb = np.zeros((300, 400, 3), dtype=np.uint8)
        calls: list[tuple[int | None, tuple[int, int, int, int] | None]] = []

        def fake_capture(window_id=None, region=None, all_displays=False, preserve_retina=False):
            calls.append((window_id, region))
            if window_id == 99999:
                raise RuntimeError("stale window_id 99999")
            return fake_rgb, (region[0], region[1]) if region else (0, 0), "WeChat"

        with mock.patch.object(vis, "_invoke_capture_rgb_and_meta", side_effect=fake_capture):
            snap = vis.capture_for_llm(window_id=99999, include_ocr=False)
        self.assertEqual(calls, [(99999, None), (None, (100, 120, 400, 300))])
        self.assertEqual(snap["window_capture_fallback"]["mode"], "last_bounds_region")
        self.assertEqual(snap["window_capture_fallback"]["stale_window_id"], 99999)


class TestV230FullInputLockAndLiquidGlassHud(unittest.TestCase):
    def test_should_block_human_input_during_full_lock(self) -> None:
        from mac_hybrid_mcp.presence import (
            MCP_EVENT_MAGIC_TAG,
            should_block_human_input_during_full_lock,
        )

        self.assertTrue(should_block_human_input_during_full_lock(0, True, False))
        self.assertFalse(should_block_human_input_during_full_lock(MCP_EVENT_MAGIC_TAG, True, False))
        self.assertFalse(should_block_human_input_during_full_lock(0, True, True))
        self.assertFalse(should_block_human_input_during_full_lock(0, False, False))

    def test_emergency_unlock_hotkeys_and_double_escape(self) -> None:
        from mac_hybrid_mcp.presence import (
            CG_FLAG_MASK_ALTERNATE,
            CG_FLAG_MASK_COMMAND,
            CG_FLAG_MASK_CONTROL,
            ESCAPE_VIRTUAL_KEYCODE,
            SPACE_VIRTUAL_KEYCODE,
            DoubleEscapeTracker,
            is_emergency_unlock_hotkey_event,
        )

        self.assertTrue(is_emergency_unlock_hotkey_event(ESCAPE_VIRTUAL_KEYCODE, CG_FLAG_MASK_COMMAND | CG_FLAG_MASK_ALTERNATE))
        self.assertTrue(is_emergency_unlock_hotkey_event(ESCAPE_VIRTUAL_KEYCODE, CG_FLAG_MASK_CONTROL | CG_FLAG_MASK_ALTERNATE))
        self.assertTrue(is_emergency_unlock_hotkey_event(SPACE_VIRTUAL_KEYCODE, CG_FLAG_MASK_CONTROL | CG_FLAG_MASK_ALTERNATE))
        self.assertFalse(is_emergency_unlock_hotkey_event(ESCAPE_VIRTUAL_KEYCODE, 0))

        trk = DoubleEscapeTracker(window_sec=0.70)
        self.assertEqual(trk.press(100.0), "armed")
        self.assertEqual(trk.press(100.4), "unlock")
        self.assertEqual(trk.press(102.0), "armed")
        self.assertEqual(trk.press(103.5), "armed")

    def test_full_input_lock_state_and_hud_v230_defaults(self) -> None:
        from mac_hybrid_mcp.macos.hud import (
            HudVisualState,
            build_hud_payload,
            compute_optimal_hud_tick_interval_sec,
            compute_window_control_bar_rect,
        )
        from mac_hybrid_mcp.presence import PresenceCoordinator

        p = PresenceCoordinator()
        self.assertFalse(p.is_full_input_lock_active())
        p.begin_or_extend_visual_exclusive(app_name="WeChat", lease_sec=60.0)
        self.assertTrue(p.is_full_input_lock_active())
        snap = p.status_snapshot()
        self.assertIn("full_input_lock_active", snap["visual_exclusive_takeover"])
        p.end_visual_exclusive_takeover(reason="test", invoke_callback=False)
        self.assertFalse(p.is_full_input_lock_active())

        payload = build_hud_payload(HudVisualState.EXCLUSIVE, target="微信")
        self.assertEqual(payload["subtitle"], "Agent 正在控制")
        self.assertEqual(
            compute_optimal_hud_tick_interval_sec(True, 0.8, 1.0, False, False, False),
            1.0 / 60.0,
        )
        _, _, bw, bh = compute_window_control_bar_rect((100, 100, 900, 700), (0, 0, 1440, 900))
        self.assertEqual((bw, bh), (396.0, 58.0))


def test_v230_exclusive_dock_1to1_and_zero_flicker_activity_scope():
    from mac_hybrid_mcp.macos.hud import HudController, HudVisualState, build_hud_payload

    p = build_hud_payload(HudVisualState.EXCLUSIVE, target="微信")
    assert p["state"] == "exclusive"
    assert p["aura"] is True
    assert p["interactive"] is True
    assert p["title"] == "微信"
    assert p["subtitle"] == "Agent 正在控制"
    assert p["actions"] == ["接管", "终止任务"]

    locked = [True]
    hud = HudController(enabled=True, thinking_hold_sec=0.05, completion_flash_sec=0.05, is_full_lock_active_fn=lambda: locked[0])
    # 模拟全机锁控下连续工具调用：退出 activity_scope 后必须坚决停留在 exclusive，绝不闪回 thinking/hidden
    with hud.activity_scope("微信", lambda: True):
        assert hud.last_payload["state"] == "exclusive"
    assert hud.last_payload["state"] == "exclusive"
    # 全机锁控期间调用 show_background 也不会降级闪烁
    hud.show_background("微信")
    assert hud.last_payload["state"] == "exclusive"
    # 释放锁控后，show_completed(target=...) 正常过渡
    locked[0] = False
    res = hud.show_completed(target="微信")
    assert res["state"] == "completed"
    hud.shutdown()


def test_v231_dock_quartz_rect_passthrough_helper():
    from mac_hybrid_mcp.presence import PresenceCoordinator

    p = PresenceCoordinator()
    assert not p.is_point_in_dock_rect(720.0, 845.0)
    p.set_dock_quartz_rect([500.0, 814.0, 440.0, 64.0])
    assert p.is_point_in_dock_rect(720.0, 845.0)
    assert p.is_point_in_dock_rect(496.0, 845.0)
    assert not p.is_point_in_dock_rect(200.0, 200.0)
    p.set_dock_quartz_rect(None)
    assert not p.is_point_in_dock_rect(720.0, 845.0)
