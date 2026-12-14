"""Comprehensive regression suite covering all 12 findings (01–12) from mac-hybrid-mcp-review-2026-12-13.md."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

from mac_hybrid_mcp.browser import BrowserManager
from mac_hybrid_mcp.cli import cmd_print_config, cmd_service, generate_client_mcp_config
from mac_hybrid_mcp.config import AppConfig
from mac_hybrid_mcp.files import SandboxedFileManager
from mac_hybrid_mcp.network import StateDirInstanceLock
from mac_hybrid_mcp.security import SecurityGateway, SecurityViolationError
from mac_hybrid_mcp.server import RuntimeContainer


def _get_tool(rt: RuntimeContainer, name: str):
    tm = getattr(rt.mcp, "_tool_manager", None)
    tools = getattr(tm, "_tools", {})
    return tools[name].fn


# --- 01: Local manual pause & window takeover cannot be cleared remotely or by invalid mutations ---
def test_01_local_pause_and_window_takeover_resist_remote_resume_and_invalid_settings(tmp_path: Path) -> None:
    cfg = AppConfig.load(state_dir=tmp_path / "state")
    cfg.transport = "http"
    cfg.hud_enabled = False
    cfg.allow_remote_controls = False
    cfg.allow_remote_resume = False
    rt = RuntimeContainer(cfg)
    status_fn = _get_tool(rt, "get_runtime_and_presence_status")

    rt.presence.register_controlled_window(4242, pid=999, app_name="Safari", session_id="job_a")
    rt.presence._controlled_windows[4242]["human_takeover"] = True
    rt.presence.set_manual_pause(True, source="local")

    # 1) Query from another task preserves pause and window takeover
    q_res = json.loads(status_fn(task_space="job_b"))
    assert rt.presence.is_manual_paused() is True
    assert rt.presence._controlled_windows[4242]["human_takeover"] is True
    assert q_res["manual_paused"] is True

    # 2) Remote resume=True over HTTP only records resume_requested; does NOT unlock!
    r_res = json.loads(status_fn(resume=True, task_space="job_b"))
    assert r_res["ok"] is False
    assert r_res["blocked"] is True
    assert r_res["resume_requested"] is True
    assert rt.presence.is_manual_paused() is True
    assert rt.presence.is_remote_resume_requested() is True
    assert rt.presence._controlled_windows[4242]["human_takeover"] is True

    # 3) Even when paused remotely (source="remote"), invalid set_mode with resume=True fails atomically before mutating pause!
    rt.presence.set_manual_pause(True, source="remote")
    rt.presence._controlled_windows[4242]["human_takeover"] = False
    bad_res = json.loads(status_fn(resume=True, set_mode="bogus_mode_xyz"))
    assert bad_res["ok"] is False
    assert rt.presence.is_manual_paused() is True

    # 4) Local toggle/resume unlocks cleanly
    rt.presence.set_manual_pause(False, source="local")
    assert rt.presence.is_manual_paused() is False


# --- 02: Read-only browse roots vs writable/movable roots ---
def test_02_default_standard_profile_allows_only_workspace_writes_and_checks_move_source(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    docs = tmp_path / "Documents"
    ro_drive = tmp_path / "DriveReadonly"
    rw_drive = tmp_path / "DriveOptIn"
    for d in (ws, docs, ro_drive, rw_drive):
        d.mkdir(parents=True)
    (docs / "secret_note.txt").write_text("keep", encoding="utf-8")
    (ro_drive / "clip.mp4").write_bytes(b"MP4")

    cfg = AppConfig.load(state_dir=tmp_path / "state")
    cfg.workspace_dir = ws
    cfg.browse_roots = {"workspace": ws, "documents": docs, "drive_ro": ro_drive, "drive_rw": rw_drive}
    sec = SecurityGateway(profile="standard")
    fm = SandboxedFileManager(cfg, sec)

    kind, _, txt = fm.read_or_browse(root="documents", rel_path="secret_note.txt")
    assert kind == "text" and txt == "keep"
    with pytest.raises(SecurityViolationError):
        fm.write_workspace_file(root="documents", rel_path="pwn.txt", content="nope", overwrite=True)
    with pytest.raises(SecurityViolationError):
        fm.resolve_download_spec({"root": "documents", "rel_path": "dl.txt"})

    cp_ok = fm.write_workspace_file(
        root="workspace",
        rel_path="copied_clip.mp4",
        copy_from_root="drive_ro",
        copy_from_rel_path="clip.mp4",
        move_source=False,
        overwrite=True,
    )
    assert Path(cp_ok["path"]).is_file()
    assert (ro_drive / "clip.mp4").is_file()

    with pytest.raises(SecurityViolationError):
        fm.write_workspace_file(
            root="workspace",
            rel_path="moved_clip.mp4",
            copy_from_root="drive_ro",
            copy_from_rel_path="clip.mp4",
            move_source=True,
            overwrite=True,
        )
    assert (ro_drive / "clip.mp4").is_file()


# --- 03: Directory overwrite atomicity, rollback on failure, non-clobbering .bak, overlap rejection ---
def test_03_directory_overwrite_rollback_unique_backup_and_overlap_guards(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = AppConfig.load(state_dir=tmp_path / "state")
    cfg.workspace_dir = ws
    cfg.browse_roots = {"workspace": ws}
    fm = SandboxedFileManager(cfg, SecurityGateway(profile="standard"))

    src_dir = ws / "src_pkg"
    dst_dir = ws / "dst_pkg"
    old_bak = ws / "dst_pkg.bak"
    src_dir.mkdir()
    dst_dir.mkdir()
    old_bak.mkdir()
    (src_dir / "file.txt").write_text("NEW_V2", encoding="utf-8")
    (dst_dir / "file.txt").write_text("ORIG_V1", encoding="utf-8")
    (old_bak / "legacy.txt").write_text("USER_OLD_BAK", encoding="utf-8")

    with pytest.raises((ValueError, IsADirectoryError)):
        fm.write_workspace_file(rel_path=".", copy_from_rel_path="src_pkg", overwrite=True)
    with pytest.raises(ValueError):
        fm.write_workspace_file(rel_path="src_pkg", copy_from_rel_path="src_pkg", overwrite=True)
    with pytest.raises(ValueError):
        fm.write_workspace_file(rel_path="src_pkg/sub/nested", copy_from_rel_path="src_pkg", overwrite=True)

    with mock.patch.object(fm, "_commit_staged_directory", side_effect=OSError("simulated swap failure")):
        with pytest.raises(OSError, match="simulated swap failure"):
            fm.write_workspace_file(
                rel_path="dst_pkg",
                copy_from_rel_path="src_pkg",
                move_source=True,
                overwrite=True,
                backup_existing=False,
            )
    assert (src_dir / "file.txt").read_text(encoding="utf-8") == "NEW_V2"
    assert (dst_dir / "file.txt").read_text(encoding="utf-8") == "ORIG_V1"
    assert (old_bak / "legacy.txt").read_text(encoding="utf-8") == "USER_OLD_BAK"

    ok_res = fm.write_workspace_file(
        rel_path="dst_pkg",
        copy_from_rel_path="src_pkg",
        move_source=True,
        overwrite=True,
        backup_existing=True,
    )
    assert (dst_dir / "file.txt").read_text(encoding="utf-8") == "NEW_V2"
    assert not src_dir.exists()
    assert (old_bak / "legacy.txt").read_text(encoding="utf-8") == "USER_OLD_BAK"
    new_bak = Path(ok_res["backup_path"])
    assert new_bak != old_bak and (new_bak / "file.txt").read_text(encoding="utf-8") == "ORIG_V1"


# --- 04: Real Uvicorn SIGTERM cleans up managed tunnel child via ASGI lifespan + single-instance lock ---
def test_04_uvicorn_sigterm_cleans_up_tunnel_child_and_enforces_state_lock(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    lock1 = StateDirInstanceLock(state_dir)
    lock1.acquire()
    lock2 = StateDirInstanceLock(state_dir)
    with pytest.raises(RuntimeError):
        lock2.acquire()
    lock1.close()

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        free_port = int(s.getsockname()[1])

    child_pid_file = tmp_path / "fake_tunnel.pid"
    runner_script = tmp_path / "run_uvicorn_sigterm.py"
    repo_src = str(Path(__file__).resolve().parents[1] / "src")
    runner_script.write_text(
        "\n".join(
            [
                "import os, pathlib, subprocess, sys",
                f"sys.path.insert(0, {repo_src!r})",
                'os.environ["MCP_DISABLE_QUARTZ_HID_POLL"] = "1"',
                "import uvicorn",
                "from mac_hybrid_mcp.config import AppConfig",
                "from mac_hybrid_mcp.network import ManagedTunnelProcess",
                "from mac_hybrid_mcp.server import RuntimeContainer",
                f"st = pathlib.Path({str(state_dir)!r})",
                "cfg = AppConfig.load(state_dir=st)",
                'cfg.transport = "http"',
                'cfg.host = "127.0.0.1"',
                f"cfg.port = {free_port}",
                "cfg.hud_enabled = False",
                'fake_tunnel_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])',
                f"pathlib.Path({str(child_pid_file)!r}).write_text(str(fake_tunnel_proc.pid))",
                'mt = ManagedTunnelProcess("quick", "https://demo.trycloudflare.com", fake_tunnel_proc, state_dir=st)',
                "rt = RuntimeContainer(cfg)",
                "rt.bind_managed_tunnel(mt)",
                "app = rt.build_asgi_app()",
                f'uvicorn.run(app, host="127.0.0.1", port={free_port}, log_level="warning", access_log=False)',
            ]
        ),
        encoding="utf-8",
    )

    srv = subprocess.Popen([sys.executable, str(runner_script)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.time() + 10.0
        ready = False
        while time.time() < deadline:
            if child_pid_file.is_file():
                try:
                    with socket.create_connection(("127.0.0.1", free_port), timeout=0.2):
                        ready = True
                        break
                except OSError:
                    pass
            time.sleep(0.1)
        assert ready, "test uvicorn server did not become ready"
        fake_child_pid = int(child_pid_file.read_text().strip())

        srv.send_signal(signal.SIGTERM)
        srv.wait(timeout=8.0)

        time.sleep(0.35)
        with pytest.raises(ProcessLookupError):
            os.kill(fake_child_pid, 0)
        assert not (state_dir / ".tunnel_instance.json").exists()
    finally:
        if srv.poll() is None:
            srv.kill()
        if child_pid_file.is_file():
            try:
                os.kill(int(child_pid_file.read_text().strip()), signal.SIGKILL)
            except ProcessLookupError:
                pass


# --- 05 & 06: Malformed client config preserved byte-for-byte + explicit stdio flags ---
def test_05_and_06_client_config_preserves_malformed_file_and_forces_stdio(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "home"
    cursor_dir = fake_home / ".cursor"
    cursor_dir.mkdir(parents=True)
    malformed = b'{"mcpServers": {"existing": {"command": "node"},}}\n'
    mcp_json = cursor_dir / "mcp.json"
    mcp_json.write_bytes(malformed)

    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    args = argparse.Namespace(
        client="cursor",
        public_url="",
        state_dir=str(tmp_path / "state"),
        project_dir=str(tmp_path),
        write=True,
        copy=False,
    )
    rc = cmd_print_config(args)
    assert rc != 0
    assert mcp_json.read_bytes() == malformed

    valid_orig = {"customKey": 123, "mcpServers": {"other": {"command": "uvx"}}}
    mcp_json.write_text(json.dumps(valid_orig), encoding="utf-8")
    rc_ok = cmd_print_config(args)
    assert rc_ok == 0
    merged = json.loads(mcp_json.read_text(encoding="utf-8"))
    assert merged["customKey"] == 123
    assert "other" in merged["mcpServers"]
    gen_args = merged["mcpServers"]["mac-hybrid"]["args"]
    assert gen_args[-5:] == ["run", "--transport", "stdio", "--tunnel", "none"]

    snippet = generate_client_mcp_config(tmp_path)
    assert snippet["mcpServers"]["mac-hybrid"]["args"][-5:] == ["run", "--transport", "stdio", "--tunnel", "none"]


# --- 07 & 08: Pipeline expected_sha256 enforcement + unified task_space read/write resolution ---
def test_07_and_08_pipeline_sha256_and_unified_task_space_paths(tmp_path: Path) -> None:
    cfg = AppConfig.load(state_dir=tmp_path / "state")
    cfg.workspace_dir = tmp_path / "ws"
    cfg.browse_roots = {"workspace": cfg.workspace_dir}
    cfg.hud_enabled = False
    rt = RuntimeContainer(cfg)

    cfg.workspace_dir.mkdir(parents=True, exist_ok=True)
    (cfg.workspace_dir / "report.txt").write_text("SHARED_V0", encoding="utf-8")

    w1 = rt.files.write_workspace_file("report.txt", content="TASK_V1", overwrite=True, task_space="job_42")
    real_sha = hashlib.sha256(b"TASK_V1").hexdigest()[:16]
    assert w1["sha256_prefix"] == real_sha

    k_auto, _, v_auto = rt.files.read_or_browse("workspace", "report.txt", session_id="job_42")
    assert k_auto == "text" and v_auto == "TASK_V1"
    k_shared, _, v_shared = rt.files.read_or_browse("workspace", "report.txt", session_id="job_42", scope="shared")
    assert k_shared == "text" and v_shared == "SHARED_V0"

    bad_pipe = rt.pipeline.execute_pipeline(
        [
            {
                "step_type": "file_write",
                "rel_path": "report.txt",
                "content": "CLOBBER",
                "overwrite": True,
                "expected_sha256": "00000000deadbeef",
            }
        ],
        task_space="job_42",
    )
    assert bad_pipe["ok"] is False
    assert Path(w1["path"]).read_text(encoding="utf-8") == "TASK_V1"

    unk_pipe = rt.pipeline.execute_pipeline(
        [{"step_type": "file_write", "rel_path": "report.txt", "content": "X", "expected_sha_typo": "123"}],
        task_space="job_42",
    )
    assert unk_pipe["ok"] is False

    good_pipe = rt.pipeline.execute_pipeline(
        [
            {
                "step_type": "file_write",
                "rel_path": "report.txt",
                "content": "TASK_V2",
                "overwrite": True,
                "expected_sha256": real_sha,
            },
            {"step_type": "file_read", "rel_path": "report.txt"},
        ],
        task_space="job_42",
    )
    assert good_pipe["ok"] is True
    assert good_pipe["steps"][1]["output"] == "TASK_V2"


# --- 09 & 10: CDP target switching never silently reuses wrong browser + bounded snapshot cache ---
def test_09_and_10_cdp_target_isolation_and_bounded_snapshot_cache(tmp_path: Path) -> None:
    sec = SecurityGateway(profile="standard")
    bm = BrowserManager("cdp", "chrome", tmp_path / "state", sec)

    class _FakeOpenPage:
        def is_closed(self) -> bool:
            return False

    bm._cdp._pages["slot_1"] = _FakeOpenPage()

    with pytest.raises(RuntimeError):
        bm._cdp.configure_target(channel_hint="msedge")
    assert bm._cdp.endpoint == "chrome"

    edge_pool = bm._get_cdp_backend("msedge", "")
    assert edge_pool is not bm._cdp
    assert edge_pool.endpoint == "msedge"

    for i in range(1000):
        bm.format_snapshot_output(
            {"backend": "cdp", "url": f"https://example.com/{i}", "elements": [{"ref": "@1", "label": "ok" * 20}]},
            tab_id=f"job_{i}:default",
            backend="cdp",
        )
    assert len(bm._last_snapshots) <= bm.MAX_SNAPSHOT_SLOTS
    bm.evict_snapshot_cache(session_id="job_999")
    assert all("job_999:" not in k[-1] for k in bm._last_snapshots)


# --- 11: Service installation checks launchctl exit codes ---
def test_11_service_install_checks_launchctl_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform != "darwin":
        pytest.skip("darwin only")
    fake_home = tmp_path / "home"
    (fake_home / "Library" / "LaunchAgents").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))

    def _fake_run(cmd, *a, **kw):
        if "bootstrap" in cmd:
            return subprocess.CompletedProcess(cmd, 5, stdout="", stderr="Bootstrap failed: 5: Input/output error")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    args = argparse.Namespace(
        service_action="install",
        state_dir=str(tmp_path / "state"),
        cf_token="",
        public_url="",
        invite_code="",
        provisioner_url="",
        tunnel="none",
        cloudflared_config="",
        ngrok_domain="",
        human_jitter=False,
        keep_display_awake=False,
    )
    rc = cmd_service(args)
    assert rc != 0


# --- 12: Un-mocked real idle path (`presence.py` os) & service install retry loop (`cli.py` time) ---
def test_12_real_unmocked_idle_path_and_service_install_retry_sleep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mac_hybrid_mcp.cli as cli_mod
    import mac_hybrid_mcp.presence as pres_mod

    # 1) Disable conftest's injected _GLOBAL_DEFAULT_IDLE_PROVIDER so the real seconds_since_human_input
    #    branch (lines 1715-1734 & _ensure_hid_idle_sampler line 1662) executes end-to-end without NameError!
    monkeypatch.setattr(pres_mod, "_GLOBAL_DEFAULT_IDLE_PROVIDER", None)
    monkeypatch.setenv("MCP_DISABLE_QUARTZ_HID_POLL", "1")
    cfg = AppConfig.load(state_dir=tmp_path / "state_real_idle")
    cfg.hud_enabled = False
    rt = RuntimeContainer(cfg)
    rt.presence._ensure_hid_idle_sampler()
    status_fn = _get_tool(rt, "get_runtime_and_presence_status")
    out = json.loads(status_fn())
    assert out["manual_paused"] is False
    assert isinstance(out["presence"]["seconds_since_human_input"], (int, float))

    # 2) Exercise service install health retry loop (first probe fails -> calls time.sleep(0.35) -> second succeeds)
    if sys.platform == "darwin":
        fake_home = tmp_path / "home_retry"
        (fake_home / "Library" / "LaunchAgents").mkdir(parents=True)
        monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, *a, **kw: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
        )
        probe_calls = {"n": 0}
        sleeps: list[float] = []

        def _flaky_probe(url: str, timeout: float = 0.5) -> bool:
            probe_calls["n"] += 1
            return probe_calls["n"] >= 3  # 1st (/login + /health) fail -> triggers time.sleep(0.35) -> 2nd succeeds

        monkeypatch.setattr(cli_mod, "probe_http_health_no_proxy", _flaky_probe)
        monkeypatch.setattr(cli_mod.time, "sleep", lambda s: sleeps.append(float(s)))
        args = argparse.Namespace(
            service_action="install",
            state_dir=str(tmp_path / "state_srv"),
            cf_token="",
            public_url="",
            invite_code="",
            provisioner_url="",
            tunnel="none",
            cloudflared_config="",
            ngrok_domain="",
            human_jitter=False,
            keep_display_awake=False,
        )
        rc = cmd_service(args)
        assert rc == 0
        assert sleeps == [0.35]


# --- 13: `MCP_MOVABLE_ROOTS` does NOT inherit `MCP_WRITABLE_ROOTS` ---
def test_13_movable_roots_strictly_independent_of_writable_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_WRITABLE_ROOTS", "workspace,downloads")
    monkeypatch.delenv("MCP_MOVABLE_ROOTS", raising=False)
    cfg = AppConfig.load(state_dir=tmp_path / "state_mov")
    ws = tmp_path / "ws"
    dl = tmp_path / "dl"
    ws.mkdir()
    dl.mkdir()
    cfg.workspace_dir = ws
    cfg.browse_roots = {"workspace": ws, "downloads": dl}

    assert cfg.writable_roots == {"workspace", "downloads"}
    assert cfg.movable_roots == {"workspace"}

    sec = SecurityGateway(profile="standard")
    fm = SandboxedFileManager(cfg, sec)

    # Writing to downloads is allowed because MCP_WRITABLE_ROOTS includes downloads
    w_res = fm.write_workspace_file("note.txt", content="ok", root="downloads", overwrite=True)
    assert Path(w_res["path"]).read_text(encoding="utf-8") == "ok"

    # Moving (deleting source) from downloads is REJECTED because MCP_MOVABLE_ROOTS was not granted
    with pytest.raises(SecurityViolationError):
        fm.write_workspace_file(
            "moved_note.txt",
            root="workspace",
            copy_from_root="downloads",
            copy_from_rel_path="note.txt",
            move_source=True,
            overwrite=True,
        )
    assert (dl / "note.txt").read_text(encoding="utf-8") == "ok"


# --- 14: Explicit/pinned CDP URL self-target & multi-pool shield/window/cleanup fan-out ---
def test_14_pinned_cdp_url_self_target_and_multi_pool_fanout(tmp_path: Path) -> None:
    sec = SecurityGateway(profile="standard")

    # 1) Explicit pinned CDP endpoint accepts default, 'cdp', identical URL, trailing slash, and localhost alias
    bm_pinned = BrowserManager(
        preferred="cdp",
        cdp_endpoint="http://127.0.0.1:9222",
        state_dir=tmp_path / "pinned",
        security=sec,
    )
    assert bm_pinned._get_cdp_backend("") is bm_pinned._cdp
    assert bm_pinned._get_cdp_backend("cdp") is bm_pinned._cdp
    assert bm_pinned._get_cdp_backend("http://127.0.0.1:9222") is bm_pinned._cdp
    assert bm_pinned._get_cdp_backend("http://127.0.0.1:9222/") is bm_pinned._cdp
    assert bm_pinned._get_cdp_backend("http://localhost:9222") is bm_pinned._cdp
    with pytest.raises(RuntimeError):
        bm_pinned._get_cdp_backend("msedge")
    with pytest.raises(RuntimeError):
        bm_pinned._get_cdp_backend("http://127.0.0.1:9333")

    # 2) Multi-pool fan-out: peek_active_url, set_cdp_takeover_state, dismiss_cdp_shields
    bm_multi = BrowserManager(
        preferred="cdp",
        cdp_endpoint="chrome",
        state_dir=tmp_path / "multi",
        security=sec,
    )

    class _FakeOpenPage:
        def __init__(self, url: str) -> None:
            self.url = url

        def is_closed(self) -> bool:
            return False

    bm_multi._cdp._pages["job_a:default"] = _FakeOpenPage("https://chrome.example.com")
    edge_pool = bm_multi._get_cdp_backend("msedge")
    assert edge_pool is not bm_multi._cdp
    edge_pool._pages["job_b:default"] = _FakeOpenPage("https://edge.example.com")

    assert bm_multi.peek_active_url("default", session_id="job_a") == "https://chrome.example.com"
    assert bm_multi.peek_active_url("default", session_id="job_b") == "https://edge.example.com"

    takeover_calls: list[tuple[str, bool, int | None]] = []
    dismiss_calls: list[tuple[str, bool]] = []
    for label, pool in (("chrome", bm_multi._cdp), ("msedge", edge_pool)):
        pool.set_takeover_state = lambda tk, window_id=None, _l=label: takeover_calls.append((_l, tk, window_id))  # type: ignore[method-assign]
        pool.dismiss_shields = lambda stopped=False, _l=label: dismiss_calls.append((_l, stopped))  # type: ignore[method-assign]

    bm_multi.set_cdp_takeover_state(True, window_id=501)
    assert takeover_calls == [("chrome", True, 501), ("msedge", True, 501)]
    bm_multi.dismiss_cdp_shields(stopped=True)
    assert dismiss_calls == [("chrome", True), ("msedge", True)]


# --- 15: Safari prefetch 64-slot cap & Chinese UTF-8 8 MiB byte budget ---
def test_15_safari_prefetch_slot_cap_and_chinese_utf8_byte_budget(tmp_path: Path) -> None:
    sec = SecurityGateway(profile="standard")
    bm = BrowserManager(preferred="safari", cdp_endpoint="chrome", state_dir=tmp_path / "snap_utf8", security=sec)

    # 1) Simulate 95 Safari batch prefetched slots -> strictly capped at 64 slots
    now = time.monotonic()
    for i in range(95):
        bm._prefetched_snapshots[("safari", f"job_{i}:default")] = (
            now,
            {"backend": "safari", "elements": [{"ref": "1", "text": f"标签_{i}"}]},
        )
    assert len(bm._prefetched_snapshots) == bm.MAX_SNAPSHOT_SLOTS == 64

    bm.evict_snapshot_cache(clear_all=True)
    assert bm._last_snapshot_total_bytes == 0

    # 2) Insert 20 snapshots of Chinese text (~165,000 Chinese chars = ~495 KiB UTF-8 each;
    #    20 * 495 KiB ≈ 9.67 MiB UTF-8, while character count is only ~3.3M chars < 8M).
    #    Verify UTF-8 byte accounting evicts older entries so total UTF-8 bytes stays <= 8 MiB!
    cn_chunk = "测试中文多字节快照容量上限" * 13800  # 165,600 chars, 496,800 UTF-8 bytes
    for i in range(20):
        bm.format_snapshot_output(
            {"backend": "cdp", "elements": [{"ref": "1", "text": cn_chunk}]},
            tab_id=f"cn_slot_{i}",
            backend="cdp",
        )
    assert len(bm._last_snapshots) < 20
    assert bm._last_snapshot_total_bytes <= bm.MAX_SNAPSHOT_BYTES
    # Double-check actual sum of UTF-8 serialized JSON bytes across retained snapshots is <= 8 MiB
    actual_utf8 = sum(
        len(json.dumps(v, ensure_ascii=False).encode("utf-8")) for v in bm._last_snapshots.values()
    )
    assert actual_utf8 <= 8 * 1024 * 1024


# --- 16: Tunnel watchdog respawn updates `.tunnel_instance.json` child PID ---
def test_16_tunnel_watchdog_respawn_updates_instance_record(tmp_path: Path) -> None:
    from mac_hybrid_mcp.network import ManagedTunnelProcess

    state_dir = tmp_path / "tunnel_state"
    state_dir.mkdir()
    cmd = [sys.executable, "-c", "import time; time.sleep(30)"]
    p1 = subprocess.Popen(cmd)
    managed = ManagedTunnelProcess(
        "cloudflare",
        "https://mcp.example.org",
        p1,
        restart_cmd=cmd,
        restart_env=dict(os.environ),
        check_interval_sec=5.0,
        state_dir=state_dir,
    )
    try:
        rec_path = state_dir / ".tunnel_instance.json"
        rec1 = json.loads(rec_path.read_text(encoding="utf-8"))
        assert rec1["child_pid"] == p1.pid

        assert managed.trigger_immediate_reconnect() is True
        assert managed.process is not None
        assert managed.process.pid != p1.pid
        rec2 = json.loads(rec_path.read_text(encoding="utf-8"))
        assert rec2["child_pid"] == managed.process.pid
    finally:
        managed.stop()


# --- 17: Missing hardware idle sample & EventTap degrades to coop_background even if last_human was 40s ago ---
def test_17_unavailable_hid_and_tap_degrade_to_coop_background_despite_old_last_human(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import mac_hybrid_mcp.presence as pres_mod
    from mac_hybrid_mcp.presence import ExecutionMode, PresenceCoordinator

    if sys.platform != "darwin":
        pytest.skip("darwin only")
    monkeypatch.setattr(pres_mod, "_GLOBAL_DEFAULT_IDLE_PROVIDER", None)
    monkeypatch.setenv("MCP_DISABLE_QUARTZ_HID_POLL", "1")

    pres = PresenceCoordinator(idle_threshold_sec=12.0)
    pres._tap_available = False
    pres._cached_hw_idle = (0.0, 0.0)
    pres.notify_human_input(time.monotonic() - 40.0)

    assert pres.seconds_since_human_input() == 0.0
    assert pres.current_mode() == ExecutionMode.COOP_BACKGROUND


# --- 18: 4-Tuple `(channel, profile, session_id, tab_id)` disambiguates Chrome vs Edge on identical `job_a:default` ---
def test_18_four_tuple_browser_target_disambiguates_same_slot_across_browsers(tmp_path: Path) -> None:
    sec = SecurityGateway(profile="standard")
    bm = BrowserManager(preferred="cdp", cdp_endpoint="chrome", state_dir=tmp_path / "quad", security=sec)

    class _FakePage:
        def __init__(self, url: str) -> None:
            self.url = url

        def is_closed(self) -> bool:
            return False

    # Chrome binds job_a:default, then Edge (Profile 2) ALSO binds job_a:default
    bm._cdp._pages["job_a:default"] = _FakePage("https://chrome.example.com/flow")
    edge_work = bm._get_cdp_backend("msedge", profile="Profile 2")
    edge_work._pages["job_a:default"] = _FakePage("https://edge.example.com/flow")

    # 1) Explicit 4-tuple lookup addresses each browser & profile without ambiguity
    assert (
        bm.peek_active_url("default", session_id="job_a", backend="chrome")
        == "https://chrome.example.com/flow"
    )
    assert (
        bm.peek_active_url("default", session_id="job_a", backend="msedge", profile="Profile 2")
        == "https://edge.example.com/flow"
    )
    assert bm.peek_active_url("default", session_id="job_a", backend="msedge", profile="WrongProfile") == ""

    # 2) Unqualified lookup follows most recently active browser on `job_a:default` (Edge), NOT static Chrome priority!
    assert bm.peek_active_url("default", session_id="job_a") == "https://edge.example.com/flow"

    # Touching Chrome makes Chrome the active target for `job_a:default`
    bm._record_pool_slot_activity(bm._cdp, "job_a:default")
    assert bm.peek_active_url("default", session_id="job_a") == "https://chrome.example.com/flow"

    # 3) Full 4-tuple target listing exposes both concurrent pages distinctly
    open_targets = bm.list_open_cdp_targets(tab_id="default", session_id="job_a")
    assert {(t["channel"], t["profile"], t["session_id"], t["tab_id"]) for t in open_targets} == {
        ("chrome", "", "job_a", "default"),
        ("msedge", "profile 2", "job_a", "default"),
    }


# --- 19: `service install` returns non-zero exit code when all 16 health checks fail ---
def test_19_service_install_fails_when_all_health_probes_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import mac_hybrid_mcp.cli as cli_mod

    if sys.platform != "darwin":
        pytest.skip("darwin only")
    fake_home = tmp_path / "home_unhealthy"
    (fake_home / "Library" / "LaunchAgents").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))

    def _fake_launchctl(cmd, *a, **kw):
        if "print" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="\tstate = running\n\tpid = 4242\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    probe_count = {"n": 0}

    def _always_dead_probe(url: str, timeout: float = 0.5) -> bool:
        probe_count["n"] += 1
        return False

    monkeypatch.setattr(subprocess, "run", _fake_launchctl)
    monkeypatch.setattr(cli_mod, "probe_http_health_no_proxy", _always_dead_probe)
    monkeypatch.setattr(cli_mod.time, "sleep", lambda _s: None)

    args = argparse.Namespace(
        service_action="install",
        state_dir=str(tmp_path / "state_unhealthy"),
        cf_token="",
        public_url="",
        invite_code="",
        provisioner_url="",
        tunnel="none",
        cloudflared_config="",
        ngrok_domain="",
        human_jitter=False,
        keep_display_awake=False,
    )
    rc = cmd_service(args)
    captured = capsys.readouterr()
    assert probe_count["n"] == 16
    assert rc == 2
    assert "[1/3]" in captured.out
    assert "[2/3]" in captured.out
    assert "[3/3]" in captured.out


# --- 20: Core modules stay decomposed & preserve backward-compatible facade exports ---
def test_20_core_modules_decomposed_below_monolith_threshold() -> None:
    import mac_hybrid_mcp.browser as br_mod
    import mac_hybrid_mcp.network as net_mod
    import mac_hybrid_mcp.presence as pres_mod
    import mac_hybrid_mcp.server as srv_mod

    pkg_dir = Path(br_mod.__file__).resolve().parent
    for core_name in ("browser.py", "presence.py", "server.py", "network.py", "cli.py"):
        line_count = len((pkg_dir / core_name).read_text(encoding="utf-8").splitlines())
        assert line_count <= 1300, f"{core_name} regressed into a monolith ({line_count} lines)"

    # Facade backward-compatibility exports remain intact
    for sym in ("BrowserManager", "CDPPlaywrightBackend", "SafariJXABackend", "EgoBrowserBackend", "ManagedTabRegistry"):
        assert hasattr(br_mod, sym)
    for sym in ("PresenceCoordinator", "ExecutionMode", "HumanYieldInterrupt", "handle_cg_event_tap_event"):
        assert hasattr(pres_mod, sym)
    for sym in ("RuntimeContainer", "extract_trusted_client_ip", "SelectiveGZipASGI", "BearerBruteForceGuardASGI"):
        assert hasattr(srv_mod, sym)
    for sym in ("TunnelOrchestrator", "ManagedTunnelProcess", "StateDirInstanceLock", "claim_hosted_cloudflare_tunnel"):
        assert hasattr(net_mod, sym)


# --- 21: Idle secondary CDP pool reclamation & RuntimeContainer.shutdown() browser teardown ---
def test_21_idle_cdp_pool_reclamation_and_runtime_browser_shutdown(tmp_path: Path) -> None:
    cfg = AppConfig.load(state_dir=tmp_path / "state_pool_gc")
    cfg.hud_enabled = False
    rt = RuntimeContainer(cfg)

    class _OpenPage:
        def is_closed(self) -> bool:
            return False

    rt.browser._cdp._pages["job_main:default"] = _OpenPage()
    edge_pool = rt.browser._get_cdp_backend("msedge", profile="TempWork")
    assert ("msedge", "tempwork") in rt.browser._cdp_pools
    shutdown_called = {"edge": 0, "primary": 0}
    orig_edge_shut = edge_pool.shutdown
    orig_prim_shut = rt.browser._cdp.shutdown
    edge_pool.shutdown = lambda timeout=3.0: (shutdown_called.__setitem__("edge", shutdown_called["edge"] + 1), orig_edge_shut(timeout))  # type: ignore[method-assign]
    rt.browser._cdp.shutdown = lambda timeout=3.0: (shutdown_called.__setitem__("primary", shutdown_called["primary"] + 1), orig_prim_shut(timeout))  # type: ignore[method-assign]

    edge_pool._last_used_mono = time.monotonic() - 1200.0
    reaped = rt.browser.reap_idle_cdp_pools(idle_ttl_sec=60.0)
    assert reaped == 1
    assert shutdown_called["edge"] == 1
    assert ("msedge", "tempwork") not in rt.browser._cdp_pools

    rt.shutdown()
    assert shutdown_called["primary"] == 1


# --- 22: Multi-generation 0600 log rotation & stale unbound OAuth DCR client pruning ---
def test_22_multi_generation_log_rotation_and_stale_dcr_pruning(tmp_path: Path) -> None:
    import asyncio as _asyncio
    from mac_hybrid_mcp.auth import MultiClientOAuthProvider
    from mac_hybrid_mcp.fast_json import AuditLogger
    from mcp.shared.auth import OAuthClientInformationFull

    log_p = tmp_path / "audit.jsonl"
    al = AuditLogger(log_p, max_bytes=300, max_backups=3)
    for i in range(12):
        al.record("test_tool", "coop_background", True, {"step": i, "pad": "x" * 120})
    assert (tmp_path / "audit.jsonl.1").is_file()
    assert (tmp_path / "audit.jsonl.2").is_file()
    assert (tmp_path / "audit.jsonl.3").is_file()
    assert not (tmp_path / "audit.jsonl.4").exists()
    assert ((tmp_path / "audit.jsonl.1").stat().st_mode & 0o777) == 0o600

    now = [10000.0]
    cfg = AppConfig.load(state_dir=tmp_path / "oauth_st")
    prov = MultiClientOAuthProvider(cfg, clock_fn=lambda: now[0])
    c_stale = OAuthClientInformationFull(client_id="stale_dcr", redirect_uris=["http://127.0.0.1:9999/cb"])
    _asyncio.run(prov.register_client(c_stale))
    assert "stale_dcr" in prov.clients

    now[0] += 7200.0
    c_fresh = OAuthClientInformationFull(client_id="fresh_dcr", redirect_uris=["http://127.0.0.1:9999/cb"])
    _asyncio.run(prov.register_client(c_fresh))
    assert "stale_dcr" not in prov.clients
    assert "fresh_dcr" in prov.clients
    assert (cfg.oauth_state_file.stat().st_mode & 0o777) == 0o600


# --- 23: Every Python module across `src/mac_hybrid_mcp/**` stays below 1,500 lines ---
def test_23_entire_src_tree_including_macos_stays_modular() -> None:
    import mac_hybrid_mcp

    pkg_root = Path(mac_hybrid_mcp.__file__).resolve().parent
    oversized: list[str] = []
    for py_file in sorted(pkg_root.rglob("*.py")):
        n_lines = len(py_file.read_text(encoding="utf-8").splitlines())
        if n_lines > 1500:
            oversized.append(f"{py_file.relative_to(pkg_root)} ({n_lines}L)")
    assert oversized == [], f"Oversized modules remain: {oversized}"


# --- 24: Split hud_worker (hud_worker + hud_worker_views + hud_worker_capsule) runs real frame cleanly ---
def test_24_split_hud_worker_subprocess_renders_frame_and_exits_cleanly() -> None:
    if sys.platform != "darwin":
        pytest.skip("darwin only")
    frame = json.dumps(
        {
            "state": "background",
            "visible": True,
            "aura": False,
            "aura_mode": "exited",
            "title": "就绪自检",
            "subtitle": "HUD 模块化验证",
            "actions": [],
            "locked_windows": [],
        },
        ensure_ascii=False,
    ) + "\n"
    r = subprocess.run(
        [sys.executable, "-m", "mac_hybrid_mcp.macos.hud_worker"],
        input=frame,
        text=True,
        capture_output=True,
        timeout=8.0,
    )
    assert r.returncode == 0, f"hud_worker stderr: {r.stderr}"


# --- 25: Out-of-the-box cloudflared binary tgz auto-bootstrap extraction ---
def test_25_auto_bootstrap_cloudflared_tgz_extraction(tmp_path: Path) -> None:
    import io as _io
    import tarfile as _tarfile
    from mac_hybrid_mcp.network import ensure_cloudflared_binary

    buf = _io.BytesIO()
    fake_bin = b"#!/bin/sh\necho cloudflared\n" + (b"#" * 2048)
    with _tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = _tarfile.TarInfo(name="cloudflared")
        info.size = len(fake_bin)
        info.mode = 0o755
        tf.addfile(info, _io.BytesIO(fake_bin))
    tgz_bytes = buf.getvalue()

    out_bin = ensure_cloudflared_binary(
        tmp_path / "fresh_state",
        auto_download=True,
        which_fn=lambda _n: None,
        download_fn=lambda _url: tgz_bytes,
    )
    assert Path(out_bin).is_file()
    assert os.access(out_bin, os.X_OK)
