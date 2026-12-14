"""Regression tests for the 6 Jianying 52-shot stress-test feedback fixes."""

from __future__ import annotations

import base64
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest

from mac_hybrid_mcp.app_bridge import ProAppBridge, parse_osascript_error_context
from mac_hybrid_mcp.config import AppConfig
from mac_hybrid_mcp.files import SandboxedFileManager
from mac_hybrid_mcp.macos.ax import expand_app_query_aliases
from mac_hybrid_mcp.macos.engine import MacGUIEngine, normalize_mac_action
from mac_hybrid_mcp.macos.vision import MacVisionEngine
from mac_hybrid_mcp.presence import PresenceCoordinator
from mac_hybrid_mcp.security import SecurityGateway, SecurityViolationError


def test_fix1_keep_target_frontmost_skips_restoring_saved_pid():
    pres = PresenceCoordinator()
    ended_events: list[tuple[int | None, str]] = []
    pres.bind_visual_exclusive_end_callback(lambda pid, app: ended_events.append((pid, app)))

    assert pres.begin_or_extend_visual_exclusive(app_name="剪映专业版", lease_sec=30.0, saved_user_front_pid=4321)
    ret = pres.end_visual_exclusive_takeover(reason="explicit_release", invoke_callback=True, restore_previous_app=False)
    assert ret is None
    assert ended_events[-1] == (None, "剪映专业版")

    assert pres.begin_or_extend_visual_exclusive(app_name="剪映专业版", lease_sec=30.0, saved_user_front_pid=9876)
    pres.set_keep_target_frontmost(True)
    ret2 = pres.end_visual_exclusive_takeover(reason="timer_or_release", invoke_callback=True)
    assert ret2 is None
    assert ended_events[-1] == (None, "剪映专业版")


def test_fix2_action_alias_normalization_and_cold_launch():
    assert normalize_mac_action({"type": "sleep", "ms": 600}) == {"type": "wait_ms", "ms": 600}
    assert normalize_mac_action({"type": "delay", "seconds": 1.5})["type"] == "wait_ms"
    assert normalize_mac_action({"type": "delay", "seconds": 1.5})["ms"] == 1500.0

    k1 = normalize_mac_action({"type": "key", "key": "z", "modifiers": ["command", "shift"]})
    assert k1["type"] == "hotkey"
    assert k1["keys"] == ["command", "shift", "z"]

    k2 = normalize_mac_action({"type": "shortcut", "keys": "cmd+shift+p"})
    assert k2["type"] == "hotkey"
    assert k2["keys"] == ["cmd", "shift", "p"]

    dc = normalize_mac_action({"type": "double_click", "x": 100, "y": 200})
    assert dc["type"] == "click" and dc["clicks"] == 2

    rc = normalize_mac_action({"type": "right_click", "x": 50, "y": 60})
    assert rc["type"] == "click" and rc["button"] == "right"

    tp = normalize_mac_action({"type": "type", "value": "Hello 双语字幕"})
    assert tp["type"] == "paste" and tp["text"] == "Hello 双语字幕"

    aliases = expand_app_query_aliases("剪映专业版")
    assert "jianyingpro" in aliases and "com.lemon.lvpro" in aliases

    pres = PresenceCoordinator()
    sec = SecurityGateway(profile="standard")
    eng = MacGUIEngine(pres, sec)
    eng.ax.locate_app_window_detail = MagicMock(return_value={"ok": False, "mode": "not_running"})
    eng.ax.launch_app = MagicMock(
        return_value={
            "ok": True,
            "launched": True,
            "mode": "cold_launched_foreground",
            "app": "剪映专业版",
            "pid": 5566,
            "window_id": 778,
            "bounds": (100, 80, 1280, 800),
        }
    )
    res = eng.execute_actions(
        [
            {"type": "activate", "app_name": "剪映专业版", "launch_if_needed": True, "force_foreground": True},
            {"type": "sleep", "ms": 10},
        ]
    )
    assert res[0]["ok"] is True
    assert res[0]["launched"] is True
    assert res[0]["execution_mode"] == "cold_launched_foreground"
    assert res[1]["ok"] is True and res[1]["type"] == "wait_ms"

    bad = eng.execute_actions([{"type": "activate", "app_name": "Terminal", "launch_if_needed": True}])
    assert bad[0]["ok"] is False


def test_fix3_base64_binary_creative_roots_copy_and_backup(tmp_path: Path):
    ws = tmp_path / "MCP_Workspace"
    movies = tmp_path / "Movies"
    drive = tmp_path / "Drive"
    ws.mkdir()
    movies.mkdir()
    drive.mkdir()

    cfg = AppConfig.load(state_dir=tmp_path / "state")
    cfg.workspace_dir = ws
    cfg.browse_roots = {
        "workspace": ws,
        "movies": movies,
        "drive": drive,
        "downloads": tmp_path / "Downloads",
    }
    cfg.writable_roots = {"workspace", "movies"}
    sec = SecurityGateway(profile="standard")
    fm = SandboxedFileManager(cfg, sec)

    raw_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR_FAKE_BINARY_ASSET"
    b64_str = "data:image/png;base64," + base64.b64encode(raw_bytes).decode("ascii")
    w1 = fm.write_workspace_file(
        root="movies",
        rel_path="JianyingPro/User Data/Projects/com.lveditor.draft/Demo52/assets/mask.png",
        base64_content=b64_str,
        overwrite=True,
    )
    assert Path(w1["path"]).read_bytes() == raw_bytes

    meta_rel = "JianyingPro/User Data/Projects/com.lveditor.draft/root_meta_info.json"
    fm.write_workspace_file(root="movies", rel_path=meta_rel, content='{"v":1}', overwrite=True)
    w_upd = fm.write_workspace_file(root="movies", rel_path=meta_rel, content='{"v":2}', overwrite=True, backup_existing=True)
    assert Path(w_upd["path"]).read_text(encoding="utf-8") == '{"v":2}'
    assert Path(w_upd["backup_path"]).read_text(encoding="utf-8") == '{"v":1}'

    src_mp4 = drive / "shot01.mp4"
    src_mp4.write_bytes(b"FAKE_MP4_STREAM_DATA")
    copied = fm.write_workspace_file(
        root="movies",
        rel_path="JianyingPro/User Data/Projects/com.lveditor.draft/Demo52/shot01.mp4",
        copy_from_root="drive",
        copy_from_rel_path="shot01.mp4",
        overwrite=True,
    )
    assert Path(copied["path"]).read_bytes() == b"FAKE_MP4_STREAM_DATA"

    with pytest.raises(SecurityViolationError):
        fm.write_workspace_file(root="movies", rel_path=".zshrc", content="malicious", overwrite=True)
    with pytest.raises(SecurityViolationError):
        fm.write_workspace_file(root="movies", rel_path="Evil.app/Contents/MacOS/run", content="x", overwrite=True)


def test_fix4_osascript_error_context_parser():
    jxa = (
        'const finder = Application("Finder");\n'
        'const folder = finder.folders.byName("DemoDraft");\n'
        'const cfg = folder.files.byName("draft_settings").name();\n'
    )
    start = jxa.index('folder.files.byName("draft_settings")')
    end = start + len('folder.files.byName("draft_settings").name()')
    stderr = f"{start}:{end}: execution error: Error: Error: 不能获取对象。 (-1728)"

    ctx = parse_osascript_error_context(jxa, stderr)
    assert ctx["apple_event_error_code"] == -1728
    assert ctx["error_line"] == 3
    assert 'folder.files.byName("draft_settings")' in ctx["failed_statement"]
    assert "write_workspace_file" in ctx["diagnostic_hint"]


def test_fix5_retina_diff_crop_preserves_1to1_global_logical_ocr_coords():
    pres = PresenceCoordinator()
    sec = SecurityGateway(profile="standard")
    ax = MagicMock()
    ax.list_visible_windows.return_value = []
    vis = MacVisionEngine(pres, sec, ax, default_max_dimension=1568)

    frame1 = np.zeros((1912, 2940, 3), dtype=np.uint8)
    frame2 = np.zeros((1912, 2940, 3), dtype=np.uint8)
    frame2[300:1100, 400:1600] = 220
    frames = [frame1, frame2]

    def fake_capture(window_id=None, region=None, all_displays=False, preserve_retina=False):
        vis._tls.last_logical_size = (1470, 956)
        return frames.pop(0).copy(), (0, 0), ""

    vis._capture_rgb_and_meta = fake_capture

    def fake_ocr(rgb, origin_xy=(0, 0), logical_size=None):
        ox, oy = origin_xy
        lw, lh = logical_size
        cx = round(ox + 0.5 * lw, 1)
        cy = round(oy + 0.5 * lh, 1)
        return [{"text": "开始导出", "confidence": 0.99, "center_x": cx, "center_y": cy, "x": cx - 20, "y": cy - 10, "w": 40, "h": 20}]

    vis.ocr_from_rgb = fake_ocr

    vis.capture_for_llm(diff_only=True, include_ocr=True, session_id="s_retina")
    snap2 = vis.capture_for_llm(diff_only=True, include_ocr=True, session_id="s_retina")

    assert snap2["unchanged"] is False
    assert snap2["global_offset_x"] > 0 and snap2["global_offset_y"] > 0
    assert snap2["ocr_coordinate_space"] == "global_logical"
    assert snap2["logical_width"] < 900
    assert abs(snap2["coordinate_scale"] - 1.0) < 0.01
    assert "@(x=500,y=350)" in snap2["ocr_layout_lines"][0]

    mx, my = vis.map_screenshot_pixel_to_logical(
        snap2["width"] * 0.5,
        snap2["height"] * 0.5,
        snapshot_id=snap2["snapshot_id"],
        session_id="s_retina",
    )
    assert abs(mx - 500.0) <= 1.5 and abs(my - 350.0) <= 1.5


def test_fix6_jianying_pro_skill_registered(tmp_path: Path):
    bridge = ProAppBridge(state_dir=tmp_path, security=SecurityGateway())
    sk = bridge.get_skill("剪映")
    assert sk.get("skill") == "jianying_pro"
    assert "com.lveditor.draft" in sk["content"]
    assert "keep_target_frontmost" in sk["content"]
    assert "extra_material_refs" in sk["content"]
