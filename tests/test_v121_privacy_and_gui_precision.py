"""Unit tests for v1.2.1 fail-closed window capture privacy guard, iOS-on-Mac & anti-double-tap click precision,
viewport-filtered interactive_elements, drag/long_press/mouse_down normalization, and parent session folding."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

from mac_hybrid_mcp.config import AppConfig
from mac_hybrid_mcp.macos.action_norm import normalize_mac_action
from mac_hybrid_mcp.macos.ax import MacAXInspector
from mac_hybrid_mcp.macos.ax_discovery import is_ios_on_mac_bundle_path
from mac_hybrid_mcp.macos.engine import MacGUIEngine
from mac_hybrid_mcp.macos.hud import HudController
from mac_hybrid_mcp.macos.vision import MacVisionEngine
from mac_hybrid_mcp.presence import PresenceCoordinator
from mac_hybrid_mcp.security import SecurityGateway
from mac_hybrid_mcp.server import RuntimeContainer
from mac_hybrid_mcp.session_mux import MultiAgentCoordinator


def test_34_window_id_fail_closed_privacy_guard(tmp_path: Path) -> None:
    p = PresenceCoordinator()
    sec = SecurityGateway(profile="standard")
    ax = MagicMock(spec=MacAXInspector)
    ax.list_visible_windows.return_value = [
        {"window_id": 47343, "pid": 18759, "app": "WeChat", "title": "WeChat", "x": 300, "y": 100, "width": 800, "height": 650}
    ]
    vis = MacVisionEngine(p, sec, ax)

    calls: list[tuple[int | None, tuple[int, int, int, int] | None]] = []
    fake_rgb = np.zeros((200, 300, 3), dtype=np.uint8)

    def fake_capture(window_id=None, region=None, all_displays=False, preserve_retina=True):
        calls.append((window_id, region))
        if window_id is not None:
            raise RuntimeError(f"window_id {window_id} closed")
        return fake_rgb, (0, 0), "WeChat"

    vis._invoke_capture_rgb_and_meta = fake_capture  # type: ignore[method-assign]

    # Case A: uncached window_id closed -> must NOT fall back to full_screen by default
    snap_uncached = vis.capture_for_llm(window_id=51539, include_ocr=True)
    assert snap_uncached["window_closed"] is True
    assert "image_bytes" not in snap_uncached
    assert snap_uncached["window_capture_fallback"]["mode"] == "blocked_fullscreen_privacy_guard"
    assert calls == [(51539, None)]

    # Case B: cached window_id closed, and background foreign app ("WeChat") now covers cached bounds of "Runner"
    calls.clear()
    vis._known_window_meta[51610] = ((591, 122, 375, 699), "Runner")
    snap_foreign = vis.capture_for_llm(window_id=51610, include_ocr=True)
    assert snap_foreign["window_closed"] is True
    assert "image_bytes" not in snap_foreign
    assert snap_foreign["window_capture_fallback"]["mode"] == "blocked_foreign_window_privacy_guard"
    assert calls == [(51610, None)]

    # Case C: explicit allow_fullscreen_fallback=True permits full_screen fallback when uncaching
    calls.clear()
    snap_explicit = vis.capture_for_llm(window_id=51999, include_ocr=False, allow_fullscreen_fallback=True)
    assert snap_explicit.get("window_closed") is not True
    assert snap_explicit["window_capture_fallback"]["mode"] == "full_screen"


def test_35_action_norm_drag_long_press_and_foreground_override() -> None:
    d1 = normalize_mac_action({"type": "drag", "start_x": 640, "start_y": 212, "end_x": 640, "end_y": 680, "duration_ms": 180})
    assert d1["type"] == "click"
    assert d1["drag_to"] == [640.0, 680.0]
    assert d1["x"] == 640 and d1["y"] == 212
    assert d1["drag_duration_ms"] == 180
    assert d1["force_foreground"] is True

    sw_drag = normalize_mac_action({"type": "swipe", "from_x": 100, "from_y": 300, "to_x": 100, "to_y": 600})
    assert sw_drag["type"] == "click" and sw_drag["drag_to"] == [100.0, 600.0]

    sw_scroll = normalize_mac_action({"type": "swipe", "direction": "down"})
    assert sw_scroll["type"] == "scroll"

    lp = normalize_mac_action({"type": "long_press", "x": 778, "y": 520})
    assert lp["type"] == "click"
    assert lp["hold_ms"] == 650
    assert lp["force_foreground"] is True

    md = normalize_mac_action({"type": "mouse_down", "x": 120, "y": 240})
    mu = normalize_mac_action({"type": "mouse_up", "x": 120, "y": 240})
    assert md["type"] == "mouse_down" and md["force_foreground"] is True
    assert mu["type"] == "mouse_up" and mu["force_foreground"] is True

    fg_click = normalize_mac_action({"type": "click", "x": 917, "y": 212, "background": False})
    assert fg_click["force_foreground"] is True

    fg_click2 = normalize_mac_action({"type": "click", "x": 917, "y": 212, "prefer_background": False})
    assert fg_click2["force_foreground"] is True


def test_36_ios_on_mac_bundle_detection_and_anti_double_tap(tmp_path: Path) -> None:
    # 1. Wrapped iOS-on-Mac bundle detection
    wrapped_inner = tmp_path / "Wrapper" / "Runner.app"
    wrapped_inner.mkdir(parents=True)
    (wrapped_inner / "Info.plist").write_text("<plist/>", encoding="utf-8")
    assert is_ios_on_mac_bundle_path(wrapped_inner) is True

    outer_wrap = tmp_path / "OuterRunner.app"
    (outer_wrap / "Wrapper").mkdir(parents=True)
    assert is_ios_on_mac_bundle_path(outer_wrap) is True

    native_mac = tmp_path / "NativeMac.app"
    (native_mac / "Contents" / "MacOS").mkdir(parents=True)
    (native_mac / "Contents" / "Info.plist").write_text("<plist/>", encoding="utf-8")
    assert is_ios_on_mac_bundle_path(native_mac) is False

    # 2. Progressive animation check prevents double-tap when sheet starts sliding up between 55ms and 120ms
    cfg = AppConfig(tmp_path, tmp_path / ".env", tmp_path / "oauth", tmp_path / "macros", tmp_path / "audit", workspace_dir=tmp_path)
    with patch.object(MacGUIEngine, "warmup_frameworks"), patch.object(HudController, "_send_worker_frame_locked"):
        rt = RuntimeContainer(cfg)
        try:
            sig0 = np.zeros((32, 32), dtype=np.uint8)
            sig_animating = np.full((32, 32), 180, dtype=np.uint8)
            # Sample 0: before click (sig0); Sample 1 at 55ms: still sig0; Sample 2 at 120ms: sheet animating (sig_animating)
            rt.gui.vision.capture_window_frame_signature = MagicMock(side_effect=[sig0, sig0, sig_animating])
            rt.gui.input.click = MagicMock(return_value="ax_press_at_position_background_silent")
            rt.gui.ax.locate_app_window_detail = MagicMock(
                return_value={"ok": True, "window_id": 501, "pid": 321, "app": "Runner", "bounds": (591, 122, 375, 699), "mode": "background"}
            )
            with patch("time.sleep"):
                res = rt.gui.execute_actions([{"type": "click", "app": "Runner", "x": 925, "y": 196, "window_id": 501}])
            assert len(res) == 1 and res[0]["ok"] is True
            # Must NOT have fired a second physical click on top of the opening sheet!
            assert rt.gui.input.click.call_count == 1
            assert "auto_escalated_foreground" not in res[0]
        finally:
            rt.hud.shutdown()


def test_37_viewport_filtered_interactive_elements(tmp_path: Path) -> None:
    cfg = AppConfig(tmp_path, tmp_path / ".env", tmp_path / "oauth", tmp_path / "macros", tmp_path / "audit", workspace_dir=tmp_path)
    with patch.object(MacGUIEngine, "warmup_frameworks"), patch.object(HudController, "_send_worker_frame_locked"):
        rt = RuntimeContainer(cfg)
        try:
            rt.gui.ax.list_visible_windows = MagicMock(
                return_value=[{"window_id": 51657, "pid": 86877, "app": "Runner", "title": "Runner", "x": 591, "y": 122, "width": 375, "height": 699}]
            )
            rt.gui.ax.get_focused_element_summary = MagicMock(return_value=None)
            rt.gui.ax.collect_ui_elements = MagicMock(
                return_value=(
                    86877,
                    [
                        {"role": "AXButton", "title": "取消", "center_x": 640.0, "center_y": 212.0},
                        {"role": "AXButton", "title": "搜索地点", "center_x": 777.8, "center_y": -469.5},
                        {"role": "AXButton", "title": "导入 GPX", "center_x": 669.5, "center_y": -323.0},
                        {"role": "AXButton", "title": "套入间歇课表", "center_x": 682.0, "center_y": 252.0},
                        {"role": "AXButton", "title": "保存", "center_x": 778.5, "center_y": 780.0},
                    ],
                )
            )
            post = rt.gui.get_post_action_summary()
            titles = [e["title"] for e in post["interactive_elements"]]
            assert titles == ["取消", "套入间歇课表", "保存"]
        finally:
            rt.hud.shutdown()


def test_38_parent_transport_session_folding_on_new_task() -> None:
    coord = MultiAgentCoordinator()
    # Transport parent session touched first (e.g. list_mac_windows_and_ui without task_space)
    coord.touch_session("c_4c578ed922", tool_name="list_mac_windows_and_ui", target_app="Runner")
    # Then new_task=True spawns job_759506d935661735 on the same underlying connection
    coord.touch_session("job_759506d935661735", tool_name="get_runtime_and_presence_status", parent_session_id="c_4c578ed922")

    snap = coord.status_snapshot("job_759506d935661735")
    assert snap["active_session_count"] == 1
    assert snap["peer_session_count"] == 0
    assert snap["peer_sessions"] == []

    # A genuinely distinct second task_space or active peer MUST still appear!
    coord.touch_session("job_second_agent", tool_name="mac_fast_action", target_app="Safari", parent_session_id="c_4c578ed922")
    snap2 = coord.status_snapshot("job_759506d935661735")
    assert snap2["active_session_count"] == 2
    assert snap2["peer_session_count"] == 1
    assert snap2["peer_sessions"][0]["session_id"] == "job_second_agent"
