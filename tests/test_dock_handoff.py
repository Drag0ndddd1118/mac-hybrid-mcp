"""Native HUD state tests. Never register system event taps or start the server."""
import time
from unittest.mock import patch

import pytest

from mac_hybrid_mcp.config import AppConfig
from mac_hybrid_mcp.macos.engine import MacGUIEngine
from mac_hybrid_mcp.macos.hud import HudController, dock_breath, dock_exit_frame
from mac_hybrid_mcp.presence import HumanYieldInterrupt
from mac_hybrid_mcp.server import RuntimeContainer


@pytest.fixture
def runtime(tmp_path):
    cfg = AppConfig(tmp_path, tmp_path/'.env', tmp_path/'oauth', tmp_path/'macros',
                    tmp_path/'audit', workspace_dir=tmp_path)
    with patch.object(MacGUIEngine, "warmup_frameworks"), patch.object(HudController, "_send_worker_frame_locked"):
        rt = RuntimeContainer(cfg)
        rt.presence.begin_or_extend_visual_exclusive("微信")
        rt.hud.show_exclusive("微信")
        rt.hud.lock_window(1, 101, "微信", (0, 0, 600, 400), presence=rt.presence)
        try:
            yield rt
        finally:
            rt.presence.end_visual_exclusive_takeover(invoke_callback=False)
            rt.hud.shutdown()


def test_dock_expiry_and_exception(runtime):
    h = runtime.hud
    with pytest.raises(ValueError):
        with h.activity_scope("微信", lambda: True):
            raise ValueError("test")
    h._locked_windows[1]["expires_mono"] = time.monotonic() - 1
    h._on_lease_reaper_fire()
    assert not h.has_locked_window()
    assert h.last_payload["state"] == "exclusive"
    assert h.last_payload["title"] == "微信"
    assert h.last_payload["full_lock"]
    runtime.presence.end_visual_exclusive_takeover()
    assert h.last_payload["title"] == "已交还控制"


def test_dock_takeover_and_return(runtime):
    h, p = runtime.hud, runtime.presence
    h.trigger_resume_signal()
    h.handle_worker_event("toggle_pause")
    assert p.is_manual_paused() and not p.is_full_input_lock_active()
    assert not h.consume_resume_signal()
    h.show_exclusive("stale")
    assert h.last_payload["state"] == "paused"
    h.handle_worker_event("release_takeover", 1)
    assert p.is_manual_paused()
    p.toggle_manual_pause(h, debounce_sec=0)
    assert not p.is_manual_paused()
    assert h.consume_resume_signal()


@pytest.mark.parametrize("registered", [False, True])
def test_dock_stop(runtime, registered):
    h, p = runtime.hud, runtime.presence
    if not registered:
        h.unlock_all_windows()
        p.unregister_controlled_window()
    for _ in range(2):
        h.handle_worker_event("cancel")
        assert h.last_payload["stopped"] and not h.last_payload["visible"]
        assert not p.is_full_input_lock_active() and not p.actively_locked_pids()
        with pytest.raises(HumanYieldInterrupt):
            p.require_available()
    h.handle_worker_event("toggle_pause")
    p.require_available()
    assert not h.consume_cancel_signal()


def test_dock_verification(runtime):
    h, p = runtime.hud, runtime.presence
    def input_probe():
        assert p.is_privacy_shield_active()
        assert not p.is_full_input_lock_active() and not p.actively_locked_pids()
        assert not p.begin_or_extend_visual_exclusive()
        assert h.last_payload["state"] == "handoff"
        h.trigger_resume_signal()
        return False
    result = runtime.gui.coordinate_user_handoff("完成验证", secure_input_fn=input_probe)
    assert result["ready"] and not p.is_full_input_lock_active()


def test_dock_motion():
    assert dock_breath(0) == dock_breath(3.2) == 0.
    assert dock_breath(1.28) == pytest.approx(1.)
    for reduced in [False, True]:
        frames = [dock_exit_frame(i/120, reduced) for i in range(121)]
        assert frames[0] == (0, 1, 0, 0)
        assert frames[-1] == (0 if reduced else 1, 0, 1, 1)
        assert all(not (old and new) for _,old,new,_ in frames)
        for a,b in zip(frames, frames[1:], strict=False):
            assert a[0] <= b[0] and a[1] >= b[1] and a[2] <= b[2] and a[3] <= b[3]


def test_dock_filter_requires_live_visible_controls(runtime):
    p = runtime.presence
    rect = (559, 794, 352, 57)
    p.set_dock_quartz_rect(rect)
    assert not p.can_filter_desktop_input()
    p.report_visible_controls(rect, [])
    assert p.can_filter_desktop_input()
    with patch("mac_hybrid_mcp.presence.time.monotonic", return_value=time.monotonic()+1.4):
        assert not p.can_filter_desktop_input()
    p.report_visible_controls(None, [])
    assert not p.can_filter_desktop_input()
    p.report_visible_controls(rect, [])
    runtime.hud.handle_worker_event("toggle_pause")
    assert not p.can_filter_desktop_input()


def test_dock_stopped_task_cannot_restart_on_resume(runtime):
    h, p = runtime.hud, runtime.presence
    with h.activity_scope("微信", lambda: True), p.task_scope():
        h.handle_worker_event("cancel")
        h.handle_worker_event("toggle_pause")
        with pytest.raises(HumanYieldInterrupt):
            p.require_available()
        with pytest.raises(HumanYieldInterrupt):
            p.wait_if_window_taken_over(h)
    with p.task_scope():
        p.require_available()
        assert not h.consume_cancel_signal()


def test_dock_independent_window_callbacks(runtime):
    h, p = runtime.hud, runtime.presence
    h.lock_window(2, 102, "第二窗口", (0, 0, 600, 400), presence=p)
    for w in (1, 2):
        h.handle_worker_event("takeover_window", w)
    h.handle_worker_event("release_takeover", 999)
    assert all(p.is_window_takeover_active(w) for w in (1, 2))
    h.handle_worker_event("release_takeover", 1)
    assert not p.is_window_takeover_active(1)
    assert not p.wait_if_window_taken_over(h, window_id=1)
    assert p.is_window_takeover_active(2)
    assert not h.consume_resume_signal()
    assert h.consume_takeover_window_id() is None and h.consume_release_window_id() is None


def test_dock_handoff_cancel_before_resume(runtime):
    def stop():
        runtime.hud.trigger_resume_signal()
        runtime.hud.handle_worker_event("cancel")
        return False
    result = runtime.gui.coordinate_user_handoff("完成验证", secure_input_fn=stop)
    assert result["cancelled"] and not result["approved"]
    assert runtime.presence.is_manual_paused()
    assert not runtime.presence.is_privacy_shield_active()


def test_dock_web_tab_scope(runtime):
    import asyncio
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    cdp = runtime.browser._cdp
    def new_page():
        return SimpleNamespace(is_closed=lambda: False, expose_function=AsyncMock(), evaluate=AsyncMock())
    one, two = new_page(), new_page()
    async def check():
        await cdp._sync_inpage_shield(one)
        await cdp._sync_inpage_shield(two)
        send = one.expose_function.await_args.args[1]
        await send("takeover_window")
        with pytest.raises(HumanYieldInterrupt):
            cdp._check_page_control(one)
        cdp._check_page_control(two)
        await send("release_takeover")
        cdp._check_page_control(one)
        await send("cancel")
        with pytest.raises(HumanYieldInterrupt):
            cdp._check_page_control(two)
    asyncio.run(check())


def test_dock_handoff_no_auto_resume(runtime):
    calls = []
    def probe():
        calls.append(1)
        runtime.presence.notify_human_input()
        if len(calls) == 3:
            runtime.hud.trigger_resume_signal()
        return len(calls) == 1
    result = runtime.gui.coordinate_user_handoff(
        "手动交还", secure_input_fn=probe, auto_resume_after_input=False,
        timeout_sec=1, poll_interval_sec=.015,
    )
    assert result["approved"] and result["resumed_by"] == "capsule_continue"
    assert len(calls) == 3


def test_dock_handoff_probe_error_removes_prompt(runtime):
    with pytest.raises(RuntimeError):
        runtime.gui.coordinate_user_handoff(
            "完成验证", secure_input_fn=lambda: (_ for _ in ()).throw(RuntimeError())
        )
    assert not runtime.hud.last_payload["visible"]
    assert not runtime.presence.is_privacy_shield_active()


def test_dock_hud_disabled_handoff_has_local_prompt(runtime):
    runtime.hud.set_enabled(False)
    with patch("mac_hybrid_mcp.macos.engine.sys.platform", "darwin"), patch.object(
        runtime.gui, "request_user_handoff_dialog", return_value={"approved": True}
    ) as prompt:
        result = runtime.gui.coordinate_user_handoff("确认", url_probe_fn=lambda: "")
        assert result["approved"]
        prompt.assert_called_once()


def test_dock_hud_disable_releases_controls_immediately(runtime):
    h, p = runtime.hud, runtime.presence
    p.report_visible_controls((559, 794, 352, 57), [1])
    h.set_enabled(False)
    assert not p.can_filter_desktop_input()
    assert not p.actively_locked_pids()
    assert not h.has_locked_window()
