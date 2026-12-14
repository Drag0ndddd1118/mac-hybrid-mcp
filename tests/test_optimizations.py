"""Hardware-free regression tests for the 1.8 task, browser and file behavior."""

import asyncio
import errno
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from email.utils import formatdate
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

from mac_hybrid_mcp.browser import CDPPlaywrightBackend, SameOriginApiPacer, SafariJXABackend
from mac_hybrid_mcp.config import AppConfig
from mac_hybrid_mcp.files import SandboxedFileManager
from mac_hybrid_mcp.macos import MacGUIEngine
from mac_hybrid_mcp.macos_app import build_macos_menu_app_bundle
from mac_hybrid_mcp.pipeline import format_pipeline_output
from mac_hybrid_mcp.presence import HumanYieldInterrupt, PresenceCoordinator
from mac_hybrid_mcp.security import SecurityGateway, SecurityViolationError
from mac_hybrid_mcp.session_mux import DesktopFocusLeaseManager, bind_session_id, normalize_session_token


@pytest.fixture
def files(tmp_path):
    cfg = AppConfig(
        tmp_path,
        tmp_path / ".env",
        tmp_path / "auth",
        tmp_path / "macros",
        tmp_path / "audit",
        workspace_dir=tmp_path,
        browse_roots={"workspace": tmp_path},
    )
    return SandboxedFileManager(cfg, SecurityGateway())


def test_simultaneous_no_clobber(files):
    with (
        patch("mac_hybrid_mcp.files.time.strftime", return_value="same_second"),
        ThreadPoolExecutor(8) as pool,
    ):
        jobs = list(pool.map(lambda i: files.write_workspace_file("a.txt", content=str(i)), range(32)))
    assert len({item["path"] for item in jobs}) == 32
    assert all(Path(item["path"]).read_text() == str(i) for i, item in enumerate(jobs))


def test_cloud_storage_exclusive_fallback(files):
    with patch("mac_hybrid_mcp.files.os.link", side_effect=OSError(errno.ENOTSUP, "no links")):
        files.write_workspace_file("x", content="first")
        second = files.write_workspace_file("x", content="second")
    assert (files.config.workspace_dir / "x").read_text() == "first"
    assert Path(second["path"]).read_text() == "second"


def test_same_path_different_tasks(files):
    with bind_session_id("研究一"):
        first = files.write_workspace_file("demo.md")
    with bind_session_id("研究二"):
        second = files.write_workspace_file("demo.md")
    assert Path(first["path"]).parent != Path(second["path"]).parent
    assert normalize_session_token("x" * 30 + "a") != normalize_session_token("x" * 30 + "b")
    with pytest.raises(ValueError):
        files.write_workspace_file("../other/demo.md", task_space="a")


def test_xlsx_and_cleanup(files):
    openpyxl = pytest.importorskip("openpyxl")
    result = files.write_workspace_file("rows.xlsx", xlsx_sheets={"one": [[1, 2]]})
    assert openpyxl.load_workbook(result["path"])["one"]["B1"].value == 2
    with pytest.raises(ValueError, match="至少需要一个工作表"):
        files.write_workspace_file("rows.xlsx", overwrite=True, xlsx_sheets={})
    assert openpyxl.load_workbook(result["path"])["one"]["B1"].value == 2
    assert not list(files.config.workspace_dir.glob(".mcp-*"))


def test_compact_summary_full():
    r = {
        "ok": True,
        "vars": {"x": "abc"},
        "steps": [
            {
                "output": "abc",
                "save_output_as": "x",
                "actions": [{"type": "fetch_json", "result": "abc", "status": 200}],
            }
        ],
    }
    assert str(format_pipeline_output(r)).count("abc") == 1
    assert "abc" not in str(format_pipeline_output(r, "summary"))
    assert str(format_pipeline_output(r, "full")).count("abc") == 3


def test_cdp_no_implicit_user_page(tmp_path):
    backend = CDPPlaywrightBackend("chrome", tmp_path)
    page = SimpleNamespace(
        is_closed=lambda: False, url="https://example.invalid", title=AsyncMock(return_value="sample")
    )
    backend._ensure_context = AsyncMock(return_value=SimpleNamespace(pages=[page]))

    async def scenario():
        with pytest.raises(ValueError):
            await backend._get_page("job_a:default")
        assert await backend._get_page("job_a:default", "sample") is page
        with pytest.raises(ValueError):
            await backend._get_page("job_b:default", "sample")

    asyncio.run(scenario())


def test_safari_unbound_slot_does_not_use_current_tab():
    safari = SafariJXABackend()
    with patch.object(safari, "_run_jxa_in_tab") as execute:
        assert safari.snapshot("job:default", list_tabs=False)["needs_tab"]
        assert safari.execute_action({"type": "close_tab"}, tab_id="job:default")["skipped_user_tab"]
        with pytest.raises(ValueError):
            safari.execute_actions_batch([{"type": "click", "ref": "1"}], "job:default")
        execute.assert_not_called()


def test_cache_and_origin_cooldown():
    pace = SameOriginApiPacer()
    safari = SafariJXABackend(api_pacer=pace)
    safari._bound_tabs["default"] = {"url": "https://example.invalid/page"}
    action = {"type": "fetch_json", "url": "/demo", "human_pace": False}
    reply = {"result": {"status": 200, "ok": True, "bodyText": "[]", "contentType": "application/json"}}
    with patch.object(safari, "_run_jxa_in_tab", return_value=reply) as execute:
        assert not safari.execute_action(action, session_id="a")["cached"]
        assert safari.execute_action(action, session_id="a")["cached"]
        assert not safari.execute_action(action, session_id="b")["cached"]
        assert execute.call_count == 2
    with patch("mac_hybrid_mcp.browser.time.time", return_value=1000):
        assert pace._parse_retry_after_seconds(formatdate(1900, usegmt=True)) == 900
        assert pace._parse_retry_after_seconds("3600") == 3600
    pace.record_response("https://example.invalid", "/demo", "", "GET", "", 429, "900", {})
    assert pace.check_cooldown("https://example.invalid", "/other") > 890


def test_same_session_threads_do_not_overlap():
    lease = DesktopFocusLeaseManager(default_lease_sec=0)
    first = threading.Event()

    def enter():
        first.set()
        with lease.acquire("same"):
            return True

    with ThreadPoolExecutor(1) as pool:
        with lease.acquire("same"):
            with lease.acquire("same"):
                future = pool.submit(enter)
                assert first.wait(1)
                time.sleep(0.03)
                assert not future.done()
        assert future.result(timeout=1)


def test_diff_frame_and_mark_belong_to_task():
    engine = MacGUIEngine(PresenceCoordinator(), SecurityGateway())
    v = engine.vision
    frame = np.full((128, 128, 3), 88, dtype=np.uint8)
    with (
        patch.object(v, "_invoke_capture_rgb_and_meta", return_value=(frame, (0, 0), "")),
        patch.object(v, "_safe_visible_windows_digest", return_value=[]),
        patch("mac_hybrid_mcp.macos.vision.is_secure_event_input_enabled", return_value=False),
    ):
        first = v.capture_for_llm(session_id="a", include_ocr=False, diff_only=True)
        assert v.capture_for_llm(session_id="b", include_ocr=False, diff_only=True)["snapshot_id"]
        assert v.capture_for_llm(session_id="a", include_ocr=False, diff_only=True)["unchanged"]
        with pytest.raises(SecurityViolationError):
            v.map_screenshot_pixel_to_logical(1, 2, first["snapshot_id"], "b")
        with pytest.raises(SecurityViolationError):
            v.map_screenshot_pixel_to_logical(1, 2, "missing", "a")
        with pytest.raises(SecurityViolationError):
            v.map_screenshot_pixel_to_logical(1, 2, session_id="never_seen")


def test_pause_is_sticky():
    coordinator = PresenceCoordinator()
    coordinator.set_manual_pause(True)
    coordinator.grant_immediate_resume()
    with pytest.raises(HumanYieldInterrupt):
        coordinator.require_available()
    coordinator.set_manual_pause(False)
    with coordinator.privacy_shield(), pytest.raises(HumanYieldInterrupt):
        coordinator.require_available()


def test_paste_does_not_overwrite_new_copy():
    gui = MacGUIEngine(PresenceCoordinator(), SecurityGateway())
    appkit = MagicMock()
    board = appkit.NSPasteboard.generalPasteboard.return_value
    board.changeCount.side_effect = [1, 1, 2, 2, 3]
    with (
        patch.dict(sys.modules, {"AppKit": appkit}),
        patch.object(gui.presence, "is_user_active", return_value=False),
        patch.object(gui.input, "_ensure_pid_frontmost"),
        patch.object(gui.input, "snapshot_pasteboard", return_value=[]),
        patch.object(gui.input, "hotkey"),
        patch.object(gui.input, "restore_pasteboard") as restore,
    ):
        gui.input.paste_text_with_restore("abc")
        restore.assert_not_called()


def test_launch_preserves_venv(tmp_path):
    exe = tmp_path / "venv" / "bin" / "python"
    exe.parent.mkdir(parents=True)
    exe.symlink_to(sys.executable)
    built = build_macos_menu_app_bundle(tmp_path, tmp_path, python_executable=str(exe), ad_hoc_sign=False)
    launcher = Path(built["executable_path"]).read_text()
    assert str(exe) in launcher and "umask 077" in launcher


def test_no_directory_as_output(files):
    for path in (".", "/", "report/.."):
        for space in ("", "new_task"):
            with pytest.raises(IsADirectoryError):
                files.write_workspace_file(path, task_space=space)


def test_compact_keeps_distinct_results():
    result = {"steps": [{"output": "last", "actions": [{"result": "first"}, {"result": "last"}]}]}
    assert format_pipeline_output(result)["steps"][0]["actions"] == [{"result": "first"}, {}]
    assert result["steps"][0]["actions"][-1]["result"] == "last"


def test_auto_domain_reuse_and_redirected_logs(tmp_path):
    import io
    import os
    from contextlib import redirect_stderr

    from mac_hybrid_mcp import cli

    url = "https://example.invalid"
    mock_server = SimpleNamespace(RuntimeContainer=MagicMock())
    managed = SimpleNamespace(public_url=url, provider="cloudflare", stop=MagicMock())
    output = io.StringIO()
    server = MagicMock()

    def start(**options):
        assert options["provider"] == "auto"
        if options["cf_token"]:
            assert options["cf_token"] == "test-tunnel-key"
            assert options["configured_public_url"] == url
        else:
            options["on_credentials_claimed"](url, "test-tunnel-key")
        return managed, None

    with (
        patch.dict(sys.modules, {"mac_hybrid_mcp.server": mock_server, "uvicorn": server}),
        patch.object(cli, "TunnelOrchestrator") as tunnel,
        patch.object(cli, "_configure_stderr_logging"),
        redirect_stderr(output),
    ):
        tunnel.return_value.start.side_effect = start
        for _ in range(2):
            with patch.dict(os.environ, {"HOME": str(tmp_path)}, clear=True):
                assert cli.main(["up", "--state-dir", str(tmp_path), "--no-hud"]) == 0
    assert tunnel.return_value.start.call_args.kwargs["cf_token"] == "test-tunnel-key"
    assert server.run.call_args.kwargs["access_log"] is False
    env = tmp_path / ".env"
    assert env.stat().st_mode & 0o777 == 0o600
    assert url in output.getvalue()
    for key in ("MCP_PASSCODE", "MCP_BEARER_TOKEN", "MCP_CF_TUNNEL_TOKEN"):
        secret = AppConfig._read_env_key_from_file(env, key)
        assert secret and secret not in output.getvalue()


def test_failed_pipeline_avoids_duplicate_side_effects(files):
    from mac_hybrid_mcp.pipeline import HybridPipelineRunner

    gui, browser = MagicMock(), MagicMock()
    gui.presence.is_manual_paused.return_value = False
    runner = HybridPipelineRunner(gui, browser, files, files.config.workspace_dir / "macros.json")
    write = {"step_type": "file_write", "rel_path": "unexpected.txt"}
    gui.execute_actions.return_value = [{"ok": True}, {"ok": False}]
    fail = {"step_type": "mac", "actions": [{}], "retry": {"attempts": 3}}
    assert not runner.execute_pipeline([fail, write])["ok"]
    gui.execute_actions.assert_called_once()
    browser.snapshot.return_value = {"needs_tab": True}
    result = runner.execute_pipeline([{"step_type": "browser", "snapshot": True}, write])
    assert not result["ok"] and len(result["steps"]) == 1
    assert not (files.config.workspace_dir / "unexpected.txt").exists()
    gui.execute_actions.return_value = [{"ok": False, "yielded_to_human": True}]
    runner.execute_pipeline([{**fail, "stop_on_error": False, "retry": {"attempts": 3, "idempotent": True}}, write])
    assert gui.execute_actions.call_count == 2
    assert not (files.config.workspace_dir / "unexpected.txt").exists()
