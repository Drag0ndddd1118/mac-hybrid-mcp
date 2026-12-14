"""v1.2.0 regression tests: zero-click new-task continuation after Stop/Cancel & sub-200ms capture/action hot path."""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from mac_hybrid_mcp.config import AppConfig
from mac_hybrid_mcp.macos.ax import MacAXInspector
from mac_hybrid_mcp.macos.engine import MacGUIEngine
from mac_hybrid_mcp.macos.hud import HudController
from mac_hybrid_mcp.macos.vision import MacVisionEngine
from mac_hybrid_mcp.presence import PresenceCoordinator
from mac_hybrid_mcp.security import SecurityGateway
from mac_hybrid_mcp.server import RuntimeContainer


def _get_tool_fn(rt: RuntimeContainer, name: str):
    mgr = getattr(rt.mcp, "_tool_manager", None)
    tools = getattr(mgr, "_tools", {}) if mgr else {}
    if name in tools:
        return tools[name].fn
    raise KeyError(f"Tool {name} not registered")


def test_31_task_stop_drains_current_burst_then_auto_unlocks_for_new_ai_instructions(tmp_path: Path) -> None:
    cfg = AppConfig(
        tmp_path,
        tmp_path / ".env",
        tmp_path / "oauth",
        tmp_path / "macros",
        tmp_path / "audit",
        workspace_dir=tmp_path,
    )
    cfg.transport = "http"
    cfg.allow_remote_resume = False

    with patch.object(MacGUIEngine, "warmup_frameworks"), patch.object(HudController, "_send_worker_frame_locked"):
        rt = RuntimeContainer(cfg)
        try:
            list_fn = _get_tool_fn(rt, "list_mac_windows_and_ui")
            act_fn = _get_tool_fn(rt, "mac_fast_action")
            status_fn = _get_tool_fn(rt, "get_runtime_and_presence_status")

            # 1) User clicks "终止任务" (cancel) on HUD capsule
            rt.hud.handle_worker_event("cancel")
            assert rt.presence.is_manual_paused() is True
            assert rt.presence.manual_pause_source() == "task_stopped"

            # Immediate leftover RPC from the SAME turn (<1.5s) is cleanly drained/blocked
            immediate_out = json.loads(list_fn())
            assert immediate_out["ok"] is False and immediate_out["blocked"] is True
            assert "终止" in immediate_out["error"]

            # 2) Once the 1.5s burst-drain window passes, a new user instruction runs automatically with ZERO manual click!
            rt.presence._task_stopped_until_mono = time.monotonic() - 0.05
            with patch.object(rt.gui, "list_visible_windows", return_value=[]):
                fresh_out = json.loads(list_fn())
            assert fresh_out["count"] == 0
            assert rt.presence.is_manual_paused() is False
            assert rt.hud._manual_paused is False

            # 3) Even within <1.5s, explicit new_task=True or mac_fast_action(resume_if_paused=True) unlocks "task_stopped" immediately!
            rt.hud.handle_worker_event("cancel")
            assert rt.presence.is_manual_paused() is True
            st_new = json.loads(status_fn(new_task=True))
            assert st_new["manual_paused"] is False

            rt.hud.handle_worker_event("cancel")
            assert rt.presence.is_manual_paused() is True
            with (
                patch.object(rt.gui, "execute_actions", return_value=[{"index": 0, "type": "wait_ms", "ok": True}]),
                patch.object(rt.gui, "get_post_action_summary", return_value={"visible_window_count": 0}),
            ):
                resumed_act = json.loads(act_fn([{"type": "wait", "ms": 1}], resume_if_paused=True))
            assert resumed_act["actions"][0]["ok"] is True
            assert rt.presence.is_manual_paused() is False

            # 4) Security invariant: genuine local pause (⌃⌥Space, source="local") STILL blocks unauthorized HTTP resume_if_paused!
            rt.presence.set_manual_pause(True, hud=rt.hud, source="local")
            blocked_act = json.loads(act_fn([{"type": "wait", "ms": 1}], resume_if_paused=True))
            assert blocked_act["ok"] is False and blocked_act["blocked"] is True
            assert rt.presence.is_manual_paused() is True
        finally:
            rt.hud.shutdown()


def test_32_ram_first_window_capture_skips_unpark_focus_theft_and_fast_fails_stale_window() -> None:
    pres = PresenceCoordinator()
    sec = SecurityGateway(profile="standard")
    ax = MagicMock(spec=MacAXInspector)
    ax.list_visible_windows.return_value = []
    vis = MacVisionEngine(pres, sec, ax)

    fake_quartz = MagicMock()
    fake_quartz.kCGWindowListOptionIncludingWindow = 8
    fake_quartz.kCGWindowImageBoundsIgnoreFraming = 1
    fake_quartz.CGRectNull = "CGRectNull"
    fake_quartz.kCGWindowNumber = "kCGWindowNumber"
    fake_quartz.kCGWindowOwnerName = "kCGWindowOwnerName"
    fake_quartz.kCGWindowName = "kCGWindowName"
    fake_quartz.kCGWindowBounds = "kCGWindowBounds"

    # Case A: Stage-Manager-parked thumbnail (137x162 on screen, 2498x1672 backing texture in WindowServer)
    fake_quartz.CGWindowListCopyWindowInfo.return_value = [
        {
            "kCGWindowNumber": 50358,
            "kCGWindowOwnerName": "Xcode",
            "kCGWindowName": "Runner.xcodeproj",
            "kCGWindowBounds": {"X": 16, "Y": 200, "Width": 137, "Height": 162},
        }
    ]
    fake_quartz.CGWindowListCreateImage.return_value = "fake_cg_img"
    fake_quartz.CGImageGetWidth.return_value = 2498
    fake_quartz.CGImageGetHeight.return_value = 1672

    dummy_rgb = np.zeros((1672, 2498, 3), dtype=np.uint8)
    with (
        patch.dict("sys.modules", {"Quartz": fake_quartz}),
        patch("mac_hybrid_mcp.macos.vision.sys.platform", "darwin"),
        patch("mac_hybrid_mcp.macos.vision.is_secure_event_input_enabled", return_value=False),
        patch.object(vis, "_cgimage_to_rgb_numpy", return_value=dummy_rgb),
    ):
        rgb, origin, owner = vis._capture_rgb_and_meta(window_id=50358, preserve_retina=True)

    assert owner == "Xcode"
    assert rgb.shape == (1672, 2498, 3)
    # Inferred unshrunk logical dimensions (1249x836) WITHOUT stealing focus or unparking!
    assert vis._tls.last_logical_size == (1249, 836)
    ax.ensure_window_ready_for_physical_click.assert_not_called()

    # Case B: Closed/stale window_id fails fast in <1ms without spawning /usr/sbin/screencapture
    fake_quartz.CGWindowListCopyWindowInfo.return_value = []
    with (
        patch.dict("sys.modules", {"Quartz": fake_quartz}),
        patch("mac_hybrid_mcp.macos.vision.sys.platform", "darwin"),
        patch("mac_hybrid_mcp.macos.vision.is_secure_event_input_enabled", return_value=False),
        patch("mac_hybrid_mcp.macos.vision.subprocess.run") as spy_subproc,
    ):
        with pytest.raises(RuntimeError, match="closed"):
            vis._capture_rgb_and_meta(window_id=99999, preserve_retina=True)
        spy_subproc.assert_not_called()


def test_33_pre_ocr_downscale_and_post_state_interactive_preview(tmp_path: Path) -> None:
    pres = PresenceCoordinator()
    sec = SecurityGateway(profile="standard")
    ax = MagicMock()
    ax.list_visible_windows.return_value = [
        {"window_id": 501, "pid": 321, "app": "Runner", "title": "Runner", "x": 591, "y": 179, "width": 375, "height": 699}
    ]
    vis = MacVisionEngine(pres, sec, ax, default_max_dimension=1440)

    huge_retina = np.full((1912, 2940, 3), 120, dtype=np.uint8)
    ocr_shapes: list[tuple[int, int]] = []

    def fake_cap(window_id=None, region=None, all_displays=False, preserve_retina=False):
        vis._tls.last_logical_size = (1470, 956)
        vis._tls.last_ordered_wins = ax.list_visible_windows.return_value
        return huge_retina, (0, 0), ""

    def spy_ocr(arr, origin_xy=(0, 0), logical_size=None):
        ocr_shapes.append((arr.shape[1], arr.shape[0]))
        return [{"text": "开始", "confidence": 0.99, "center_x": 778.0, "center_y": 820.0}]

    vis._capture_rgb_and_meta = fake_cap
    vis.ocr_from_rgb = spy_ocr

    snap = vis.capture_for_llm(include_ocr=True, detail_ocr=False, session_id="s_fast")
    assert snap["unchanged"] is False
    # OCR received downscaled <=1600px frame instead of 2940x1912 5.6M-pixel buffer!
    assert len(ocr_shapes) == 1 and max(ocr_shapes[0]) <= 1600
    # Reused cached window list instead of calling list_visible_windows twice
    ax.list_visible_windows.assert_not_called()

    # Verify MacGUIEngine.get_post_action_summary attaches interactive_elements preview
    cfg = AppConfig(tmp_path, tmp_path / ".env", tmp_path / "oauth", tmp_path / "macros", tmp_path / "audit", workspace_dir=tmp_path)
    with patch.object(MacGUIEngine, "warmup_frameworks"), patch.object(HudController, "_send_worker_frame_locked"):
        rt = RuntimeContainer(cfg)
        try:
            rt.gui.ax.list_visible_windows = MagicMock(
                return_value=[{"window_id": 501, "pid": 321, "app": "Runner", "title": "Runner", "x": 591, "y": 179, "width": 375, "height": 699}]
            )
            rt.gui.ax.get_focused_element_summary = MagicMock(return_value=None)
            rt.gui.ax.collect_ui_elements = MagicMock(
                return_value=(
                    321,
                    [
                        {"role": "AXButton", "title": "开始", "center_x": 778.5, "center_y": 780.0},
                        {"role": "AXRadioButton", "title": "趋势", "center_x": 864.5, "center_y": 826.0},
                        {"role": "AXStaticText", "title": "5.00 公里", "center_x": 728.0, "center_y": 662.0},
                    ],
                )
            )
            post = rt.gui.get_post_action_summary()
            assert [e["title"] for e in post["interactive_elements"]] == ["开始", "趋势"]
        finally:
            rt.hud.shutdown()
