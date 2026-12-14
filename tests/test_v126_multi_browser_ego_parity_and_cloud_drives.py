"""Open-source regression tests for v1.2.6 / v1.3.0 universal capabilities:
1. Multi-provider & multi-account CloudStorage discovery (`~/Library/CloudStorage/<Provider>-<Account>`, `MCP_EXTRA_BROWSE_ROOTS`) & cross-account `root="drive"` resolution + `~/Library/CloudStorage` write gate;
2. Dynamic macOS Chromium `.app` bundle / `Local State` discovery + smart multi-browser routing (`ego`, `chrome`, `arc`, `brave`, `edge`, `opera`, `vivaldi`, custom `.app`, `safari`);
3. Multi-profile targeting (`profile="Work"` / `"Profile 2"`) + single-invocation multi-step workflow batching (`goto` -> `click` -> dynamic `FileChooser` `upload` -> `wait text_gone` -> async `download` `saveAs`) verified in Node.js;
4. Chromium (`CDPPlaywrightBackend`) workflow parity: multi-profile selection, universal semantic locators (`text=`, `loc=role:`, `loc=href:`, `>> nth=-1`), smart `wait`, dynamic `FileChooser` upload, `expect_download` stream saving, and app-agnostic parameterized action macros.
"""

from __future__ import annotations

import asyncio
import glob
import json
import os
import plistlib
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

from mac_hybrid_mcp.browser import (
    EgoBrowserBackend,
    sync_latest_chromium_profile,
)
from mac_hybrid_mcp.browser_flow_actions import (
    execute_cdp_download_click,
    execute_cdp_extended_action_async,
    execute_cdp_smart_upload,
)
from mac_hybrid_mcp.browser_v126_ext import (
    discover_all_cloud_drive_roots,
    parse_extra_browse_roots,
    parse_universal_selector,
    resolve_dynamic_chromium_channel_spec,
    select_smart_browser_backend,
    to_ego_selector_string,
)
from mac_hybrid_mcp.config import AppConfig
from mac_hybrid_mcp.files import SandboxedFileManager
from mac_hybrid_mcp.pipeline import BUILTIN_ACTION_MACROS
from mac_hybrid_mcp.security import SecurityGateway, SecurityViolationError


def _find_node_cmd_and_env() -> tuple[str, dict[str, str]]:
    env = dict(os.environ)
    for cand in (shutil.which("node"), "/opt/homebrew/bin/node", "/usr/local/bin/node", "/usr/bin/node"):
        if cand and Path(cand).is_file():
            return cand, env
    ego_nodes = sorted(
        glob.glob(
            "/Applications/ego lite.app/Contents/Frameworks/ego Framework.framework/Versions/*/Helpers/ego Helper (Node).app/Contents/MacOS/ego Helper (Node)"
        )
    )
    if ego_nodes:
        env["ELECTRON_RUN_AS_NODE"] = "1"
        return ego_nodes[-1], env
    raise RuntimeError("No Node.js runtime found")


def test_multi_provider_cloud_drive_discovery_and_cross_account_resolution(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    cs = fake_home / "Library" / "CloudStorage"
    personal_drive = cs / "GoogleDrive-alice@example.com" / "My Drive"
    personal_archive = cs / "GoogleDrive-alice@example.com (2026-11-01 12:00)" / "My Drive"
    work_drive = cs / "GoogleDrive-studio@example.com" / "My Drive"
    proton_drive = cs / "ProtonDrive-alice@example.com"
    box_drive = cs / "Box-TeamSpace"

    personal_drive.mkdir(parents=True)
    personal_archive.mkdir(parents=True)
    proton_drive.mkdir(parents=True)
    box_drive.mkdir(parents=True)
    (work_drive / "media-project").mkdir(parents=True)
    (work_drive / "media-project" / "keyframe_01.png").write_bytes(b"PNG-KEYFRAME")

    primary, extra = discover_all_cloud_drive_roots(home=fake_home)
    assert primary == box_drive or primary in (personal_drive, work_drive, proton_drive)
    assert extra["cloud"] == cs
    assert extra["drive_alice"] == personal_drive
    assert extra["drive_studio"] == work_drive
    assert extra["proton_alice"] == proton_drive
    assert extra["box_teamspace"] == box_drive

    custom_roots = parse_extra_browse_roots(f"nas={tmp_path / 'nas_mount'}")
    assert custom_roots["nas"] == (tmp_path / "nas_mount").resolve()

    # Put personal_drive as primary "drive" to test transparent cross-account fallback into work_drive
    roots_for_cfg = {"workspace": tmp_path / "ws", "downloads": tmp_path / "dl", **extra, "drive": personal_drive}
    cfg = AppConfig(
        tmp_path / "state",
        tmp_path / "state" / ".env",
        tmp_path / "state" / "oauth",
        tmp_path / "state" / "macros",
        tmp_path / "state" / "audit",
        workspace_dir=tmp_path / "ws",
        browse_roots=roots_for_cfg,
        writable_roots={"workspace", "drive*"},
    )
    sec = SecurityGateway("standard")
    with patch("pathlib.Path.home", return_value=fake_home):
        fm = SandboxedFileManager(cfg, sec)

        # 1) Reading media-project via root="drive" automatically resolves into studio@example.com's drive
        kind, _, txt = fm.read_or_browse(root="drive", rel_path="media-project")
        assert kind == "directory"
        assert "keyframe_01.png" in txt

        # 2) Explicit email prefix on root="drive" routes directly to studio@example.com
        up_path = fm.resolve_upload_spec({"root": "drive", "rel_path": "studio@example.com/media-project/keyframe_01.png"})
        assert up_path == (work_drive / "media-project" / "keyframe_01.png").resolve()

        # 3) Writing / downloading a rendered file into root="drive", rel_path="media-project/render_1080p.mp4"
        dl_target = fm.resolve_download_spec({"root": "drive", "rel_path": "media-project/render_1080p.mp4"})
        assert dl_target == (work_drive / "media-project" / "render_1080p.mp4").resolve()

        w_res = fm.write_workspace_file(
            root="drive",
            rel_path="media-project/notes.txt",
            content="render verified",
            overwrite=True,
            backup_existing=False,
        )
        assert Path(w_res["path"]).resolve() == (work_drive / "media-project" / "notes.txt").resolve()

        # 4) System ~/Library directories outside CloudStorage (e.g. LaunchAgents) remain strictly blocked
        bad_root_dir = fake_home / "Library" / "LaunchAgents"
        bad_root_dir.mkdir(parents=True)
        try:
            sec.check_controlled_write_allowed(
                bad_root_dir / "com.test.plist",
                root="downloads",
                allowed_roots={"downloads": fake_home / "Library"},
            )
            raise AssertionError("Expected SecurityViolationError for ~/Library/LaunchAgents")
        except SecurityViolationError:
            pass


def test_dynamic_browser_bundle_discovery_and_smart_routing(tmp_path: Path) -> None:
    # 1) Dynamically discover an unlisted custom Chromium-based .app bundle via Info.plist + Frameworks
    fake_home = tmp_path / "home"
    custom_app = fake_home / "Applications" / "Nebula Browser.app"
    (custom_app / "Contents" / "Frameworks" / "Chromium Framework.framework").mkdir(parents=True)
    with (custom_app / "Contents" / "Info.plist").open("wb") as fp:
        plistlib.dump(
            {
                "CFBundleIdentifier": "org.example.NebulaBrowser",
                "CFBundleName": "Nebula Browser",
                "CFBundleExecutable": "Nebula Browser",
                "CFBundleURLTypes": [{"CFBundleURLSchemes": ["http", "https"]}],
            },
            fp,
        )
    cef_app = fake_home / "Applications" / "StudioVideoEditor.app"
    (cef_app / "Contents" / "Frameworks" / "Chromium Embedded Framework.framework").mkdir(parents=True)
    with (cef_app / "Contents" / "Info.plist").open("wb") as fp:
        plistlib.dump({"CFBundleIdentifier": "com.example.videoeditor", "CFBundleName": "StudioVideoEditor"}, fp)
    from mac_hybrid_mcp.browser_v126_ext import _is_chromium_app_bundle
    assert _is_chromium_app_bundle(custom_app)[0] is True
    assert _is_chromium_app_bundle(cef_app)[0] is False
    udir = fake_home / "Library" / "Application Support" / "Nebula Browser"
    udir.mkdir(parents=True)
    (udir / "Local State").write_text(json.dumps({"profile": {"info_cache": {}}}), encoding="utf-8")

    dyn_spec = resolve_dynamic_chromium_channel_spec(str(custom_app), home=fake_home)
    assert dyn_spec["app_name"] == "Nebula Browser"
    assert dyn_spec["bundle_id"] == "org.example.NebulaBrowser"
    assert "Nebula Browser" in dyn_spec["rel_user_data_dirs"]

    # 2) Auto routing when only CLI browser is running and Chromium is closed
    b_ego, ch_ego = select_smart_browser_backend(
        override="",
        preferred="auto",
        default_channel="chrome",
        has_playwright=True,
        has_ego=True,
        running_probe_fn=lambda: {"chromium_channels": [], "ego_running": True, "safari_running": True},
    )
    assert (b_ego, ch_ego) == ("ego", "ego")

    b_arc, ch_arc = select_smart_browser_backend(
        override="",
        preferred="auto",
        default_channel="chrome",
        has_playwright=True,
        has_ego=True,
        running_probe_fn=lambda: {"chromium_channels": ["arc"], "ego_running": True, "safari_running": False},
    )
    assert (b_arc, ch_arc) == ("cdp", "arc")

    assert select_smart_browser_backend("egolite", has_ego=True) == ("ego", "ego")
    assert select_smart_browser_backend("opera", has_playwright=True) == ("cdp", "opera")
    assert select_smart_browser_backend("edge", has_playwright=True) == ("cdp", "msedge")
    assert select_smart_browser_backend("safari", has_playwright=True) == ("safari", "safari")

    # 3) Built-in action macros are app-agnostic and free of private workflow strings
    assert {"app_safe_search_draft", "app_quick_jump_draft", "web_api_get"}.issubset(BUILTIN_ACTION_MACROS.keys())


def test_cli_browser_multi_profile_and_batched_workflow_in_nodejs(tmp_path: Path) -> None:
    first_frame = tmp_path / "keyframe_01.png"
    first_frame.write_bytes(b"FAKE_PNG_FRAME")
    out_mp4 = tmp_path / "export_1080p.mp4"

    ego = EgoBrowserBackend(
        "/usr/bin/false",
        upload_resolver=lambda spec: Path(str(spec)).resolve(),
        download_resolver=lambda spec: Path(str(spec)).resolve(),
    )

    captured_scripts: list[str] = []

    def fake_run_ego_in_node(esm_body: str, timeout_sec: int = 90) -> dict:
        captured_scripts.append(esm_body)
        mock_header = r"""
let __spaces = [
  { id: 11, name: 'mcp-session_alpha', ownership: 'agent', profileId: 'Profile 1', profileName: 'Personal' }
];
const __actionsLog = [];
globalThis.profiles = async () => [
  { id: 'Profile 1', isDefault: false, name: 'Personal' },
  { id: 'Profile 2', isDefault: true, name: 'Work' },
  { id: 'Profile 5', isDefault: false, name: 'Work (Secondary)' },
];
globalThis.listTaskSpaces = async () => __spaces.slice();
function makeMockPage(spaceId, label) {
  let curUrl = 'about:blank';
  let curTitle = 'Media Studio';
  return {
    label,
    spaceId,
    openedBy: 'agent',
    async url() { return curUrl; },
    async title() { return curTitle; },
    async goto(u) { curUrl = u; __actionsLog.push(['goto', u]); },
    async click(loc, opts) { __actionsLog.push(['click', loc]); },
    async fill(loc, txt) { __actionsLog.push(['fill', loc, txt]); },
    async waitForSelector(loc, opts) { __actionsLog.push(['waitForSelector', loc, opts?.state]); },
    async waitForTimeout(ms) { __actionsLog.push(['waitForTimeout', ms]); },
    async waitForFileChooser() {
      return {
        async setFiles(f) { __actionsLog.push(['chooser.setFiles', f]); return {}; }
      };
    },
    async waitForEvent(evName) {
      if (evName === 'download') {
        return {
          url: () => 'https://cdn.example.com/exports/export_1080p.mp4',
          suggestedFilename: () => 'export_1080p.mp4',
          async saveAs(destPath) {
            const nfs = await import('node:fs');
            nfs.writeFileSync(destPath, 'MP4_1080P_VIDEO_STREAM');
            __actionsLog.push(['download.saveAs', destPath]);
          }
        };
      }
      throw new Error('unexpected event ' + evName);
    },
    async evaluate(fn, arg) {
      if (typeof arg === 'string' && arg.includes('MAX_ITEMS')) {
        return { title: curTitle, url: curUrl, elements: [{ ref: '@1', tag: 'button', role: 'button', label: '1080p' }] };
      }
      return false;
    }
  };
}
globalThis.taskSpace = async (nameOrId, opts) => {
  const profId = (opts && opts.profileId) || 'Profile 1';
  __actionsLog.push(['taskSpace', nameOrId, profId]);
  const pg = makeMockPage(202, 'p1');
  return {
    spaceId: 202,
    name: String(nameOrId),
    async pages() { return [pg]; },
    async tabs() { return [{ label: 'p1', page: pg, title: 'Media Studio', url: await pg.url(), active: true, openedBy: 'agent' }]; },
    async newPage() { return pg; },
    page(lbl) { return pg; },
    async adopt(p) { return pg; },
    async finish() {},
  };
};
"""
        node_cmd, node_env = _find_node_cmd_and_env()
        proc = subprocess.run(
            [node_cmd, "--input-type=module", "-"],
            env=node_env,
            input=mock_header + chr(10) + esm_body,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        raw_seg = combined.split(ego._JSON_START, 1)[1].split(ego._JSON_END, 1)[0].strip()
        return {"ok": True, "returncode": 0, "stdout": proc.stdout, "stderr": proc.stderr, "parsed": json.loads(raw_seg)}

    with patch.object(ego, "run_script", side_effect=fake_run_ego_in_node):
        workflow_steps = [
            {"type": "goto", "url": "https://app.example.com/studio/project-alpha"},
            {"type": "click", "selector": "text=24"},
            {"type": "upload", "selector": "loc=role:button[name*='Upload']", "file": str(first_frame), "via_chooser": True},
            {"type": "wait", "text_gone": "Rendering...", "timeout_ms": 120000},
            {"type": "download", "selector": 'text="1080p"', "save_as": str(out_mp4), "timeout_ms": 120000},
        ]
        results, snap = ego.execute_actions_batch(
            workflow_steps,
            tab_id="session_alpha:default",
            session_id="session_alpha",
            profile="Work",
            include_snapshot=True,
        )

    assert len(captured_scripts) == 1
    assert len(results) == 5 and all(r["ok"] for r in results)
    assert results[2]["mode"] == "file_chooser"
    assert results[3]["waited_text_gone"] == "Rendering..."
    assert results[4]["type"] == "download"
    assert out_mp4.read_bytes() == b"MP4_1080P_VIDEO_STREAM"
    assert snap is not None and snap["profile_id"] == "Profile 2" and snap["profile_name"] == "Work"


def test_chromium_multi_profile_and_workflow_primitives(tmp_path: Path) -> None:
    udir = tmp_path / "Chrome"
    for p_dir, p_name in [("Profile 1", "Personal"), ("Profile 6", "Work")]:
        (udir / p_dir / "Network").mkdir(parents=True)
        (udir / p_dir / "Preferences").write_text(json.dumps({"profile": {"name": p_name}}), encoding="utf-8")
        (udir / p_dir / "Network" / "Cookies").write_bytes(f"COOKIES-{p_name}".encode())
    (udir / "Local State").write_text(
        json.dumps(
            {
                "profile": {
                    "last_used": "Profile 1",
                    "info_cache": {
                        "Profile 1": {"name": "Personal", "active_time": 200.0},
                        "Profile 6": {"name": "Work", "user_name": "studio@example.com", "active_time": 150.0},
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    shadow = tmp_path / "shadow_chrome"
    synced_work = sync_latest_chromium_profile(shadow, user_data_dirs=[udir], preferred_profile="Work")
    assert synced_work is not None
    assert synced_work["profile_dir_name"] == "Profile 6"
    assert (shadow / "Profile 6" / "Network" / "Cookies").read_bytes() == b"COOKIES-Work"

    s_role = parse_universal_selector("loc=role:button[name*='1080p'] >> nth=-1")
    assert s_role["kind"] == "role" and s_role["role"] == "button" and s_role["name"] == "1080p" and s_role["exact"] is False and s_role["nth"] == -1
    assert to_ego_selector_string(s_role) == "loc=role:button[name*='1080p'] >> nth=-1"

    s_txt = parse_universal_selector('text="Export HD"')
    assert s_txt["kind"] == "text" and s_txt["text"] == "Export HD" and s_txt["exact"] is True

    saved_video = tmp_path / "browser_export_1080p.mp4"
    frame_img = tmp_path / "frame01.png"
    frame_img.write_bytes(b"PNG")

    class _FakeAsyncCm:
        def __init__(self, val):
            self._fut = asyncio.Future()
            self._fut.set_result(val)
        async def __aenter__(self):
            class _Info:
                value = self._fut
            return _Info()
        async def __aexit__(self, *a):
            return False

    class _FakeChooser:
        def __init__(self):
            self.files = None
        async def set_files(self, f):
            self.files = f

    class _FakeDownload:
        url = "https://cdn.example.com/export/clip.mp4"
        suggested_filename = "clip.mp4"
        async def failure(self):
            return None
        async def save_as(self, dest: str):
            Path(dest).write_bytes(b"CHROME_1080P_STREAM")

    chooser_obj = _FakeChooser()

    class _FakeLoc:
        async def evaluate(self, _js):
            return {"direct": False, "childCount": 0}
        async def click(self, timeout=5000):
            return None
        async def wait_for(self, state="visible", timeout=5000):
            self.waited_state = state

    class _FakePage:
        url = "https://app.example.com/studio"
        def expect_file_chooser(self, timeout=15000):
            return _FakeAsyncCm(chooser_obj)
        def expect_download(self, timeout=120000):
            return _FakeAsyncCm(_FakeDownload())
        async def evaluate(self, *_a):
            return None
        def get_by_text(self, _t, exact=False):
            class _W:
                first = _FakeLoc()
            return _W()

    class _FakeBackend:
        endpoint = "chrome"
        active_profile_name = "Profile 6 (Work)"
        def _check_page_control(self, _p):
            return None
        async def _sync_inpage_shield(self, *_a, **_kw):
            return None
        async def _get_page(self, _tid):
            return fake_page

    fake_page = _FakePage()
    fake_backend = _FakeBackend()
    fake_loc = _FakeLoc()

    async def _run_cdp_workflow():
        up_r = await execute_cdp_smart_upload(fake_backend, fake_page, fake_loc, [str(frame_img)], {"timeout_ms": 5000})
        assert up_r["mode"] == "file_chooser"
        assert chooser_obj.files == [str(frame_img)]

        w_r = await execute_cdp_extended_action_async(
            fake_backend,
            {"type": "wait", "text_gone": "Rendering...", "timeout_ms": 10000},
            "default",
            "local",
            "data-mcp-ref",
        )
        assert w_r["ok"] is True and w_r["waited_text_gone"] == "Rendering..."

        dl_r = await execute_cdp_download_click(
            fake_backend,
            fake_page,
            fake_loc,
            {"save_as": str(saved_video), "timeout_ms": 10000},
            download_resolver=lambda s: Path(str(s)),
        )
        assert dl_r["ok"] is True and saved_video.read_bytes() == b"CHROME_1080P_STREAM"

    asyncio.run(_run_cdp_workflow())
