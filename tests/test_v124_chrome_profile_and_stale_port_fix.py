from __future__ import annotations

import json
import os
import time
from pathlib import Path

from mac_hybrid_mcp.browser import (
    _is_devtools_port_valid_for_udir,
    _is_port_owned_by_chromium_channel,
    _parse_chromium_singleton_lock_pid,
    discover_local_chromium_cdp_ws,
    sync_latest_chromium_profile,
)


def _make_chrome_udir(root: Path, prof_name: str = "Profile 6", display_name: str = "Work") -> tuple[Path, Path]:
    udir = root / "Chrome"
    prof = udir / prof_name
    (prof / "Network").mkdir(parents=True, exist_ok=True)
    ls = {
        "profile": {
            "last_used": prof_name,
            "info_cache": {
                prof_name: {"name": display_name, "active_time": 100.0},
            },
        }
    }
    (udir / "Local State").write_text(json.dumps(ls), encoding="utf-8")
    (prof / "Preferences").write_text(json.dumps({"profile": {"name": display_name}}), encoding="utf-8")
    (prof / "Network" / "Cookies").write_bytes(b"SQLite-base-cookies")
    return udir, prof


def test_parse_singleton_lock_and_reject_ego_ghost_port(tmp_path: Path) -> None:
    udir, _ = _make_chrome_udir(tmp_path)
    os.symlink("MacBook-Pro.local-21423", udir / "SingletonLock")
    (udir / "DevToolsActivePort").write_text(
        "9222\n/devtools/browser/dab235c0-c105-4001-9691-ed39b09fc977\n",
        encoding="utf-8",
    )

    assert _parse_chromium_singleton_lock_pid(udir) == 21423

    def fake_lsof_ego_only(cmd: list[str]) -> tuple[int, str]:
        if "-p" in cmd and "21423" in cmd:
            return 1, ""
        return 0, "p94436\ncego\\x20lite\n"

    assert (
        _is_devtools_port_valid_for_udir(
            udir,
            9222,
            "chrome",
            pid_alive_fn=lambda pid: pid == 21423,
            lsof_runner=fake_lsof_ego_only,
        )
        is False
    )
    assert _is_port_owned_by_chromium_channel(9222, "chrome", lsof_runner=fake_lsof_ego_only) is False

    ws_rejected = discover_local_chromium_cdp_ws(
        channel_hint="chrome",
        user_data_dirs=[udir],
        port_probe_fn=lambda _h, p: p == 9222,
        ownership_check_fn=lambda u, p, c: _is_devtools_port_valid_for_udir(
            u, p, c, pid_alive_fn=lambda pid: pid == 21423, lsof_runner=fake_lsof_ego_only
        ),
    )
    assert ws_rejected == ""

    def fake_lsof_real_chrome(cmd: list[str]) -> tuple[int, str]:
        return 0, "p21423\ncGoogle\\x20Ch\n"

    ws_accepted = discover_local_chromium_cdp_ws(
        channel_hint="chrome",
        user_data_dirs=[udir],
        port_probe_fn=lambda _h, p: p == 9222,
        ownership_check_fn=lambda u, p, c: _is_devtools_port_valid_for_udir(
            u, p, c, pid_alive_fn=lambda pid: pid == 21423, lsof_runner=fake_lsof_real_chrome
        ),
    )
    assert ws_accepted == "ws://127.0.0.1:9222/devtools/browser/dab235c0-c105-4001-9691-ed39b09fc977"


def test_sync_profile_detects_sqlite_wal_cookie_update_immediately(tmp_path: Path) -> None:
    udir, src_prof = _make_chrome_udir(tmp_path)
    shadow_udir = tmp_path / "shadow_profile"

    res1 = sync_latest_chromium_profile(shadow_udir, user_data_dirs=[udir])
    assert res1 is not None and res1["synced"] is True
    assert res1["changed"] is True

    wal_file = src_prof / "Network" / "Cookies-wal"
    wal_file.write_bytes(b"WAL-xhs-session-logged-in")
    future_t = time.time() + 3.0
    os.utime(wal_file, (future_t, future_t))

    res2 = sync_latest_chromium_profile(shadow_udir, user_data_dirs=[udir])
    assert res2 is not None
    assert res2["synced"] is True
    assert res2["cookies_updated"] is True
    assert (shadow_udir / "Profile 6" / "Network" / "Cookies-wal").read_bytes() == b"WAL-xhs-session-logged-in"


def test_sync_profile_never_clobbers_newer_ai_window_qr_login(tmp_path: Path) -> None:
    udir, _ = _make_chrome_udir(tmp_path)
    shadow_udir = tmp_path / "shadow_profile"

    res1 = sync_latest_chromium_profile(shadow_udir, user_data_dirs=[udir])
    assert res1 is not None and res1["synced"] is True

    dst_wal = shadow_udir / "Profile 6" / "Network" / "Cookies-wal"
    dst_wal.write_bytes(b"AI-WINDOW-DIRECT-QR-LOGIN")
    newer_t = time.time() + 10.0
    os.utime(dst_wal, (newer_t, newer_t))

    res2 = sync_latest_chromium_profile(shadow_udir, user_data_dirs=[udir])
    assert res2 is not None
    assert res2.get("preserved_ai_login") is True
    assert res2["synced"] is False
    assert dst_wal.read_bytes() == b"AI-WINDOW-DIRECT-QR-LOGIN"


def test_sync_profile_advances_when_main_chrome_logs_in_and_cleans_stale_wal(tmp_path: Path) -> None:
    import os
    from mac_hybrid_mcp.browser import sync_latest_chromium_profile

    src_udir = tmp_path / "src_chrome"
    prof = src_udir / "Profile 2"
    prof.mkdir(parents=True)
    (src_udir / "Local State").write_text('{"profile": {"info_cache": {"Profile 2": {"name": "Work", "active_time": 100.0}}}}', encoding="utf-8")
    (prof / "Preferences").write_text("{}", encoding="utf-8")
    src_cookies = prof / "Cookies"
    src_cookies.write_bytes(b"OLD_GUEST_COOKIES")
    os.utime(src_cookies, (1000.0, 1000.0))

    dst_udir = tmp_path / "dst_shadow"
    r1 = sync_latest_chromium_profile(dst_udir, user_data_dirs=[src_udir], preferred_profile="Work")
    assert r1 is not None and r1["synced"] is True

    dst_cookies = dst_udir / "Profile 2" / "Cookies"
    dst_wal = dst_udir / "Profile 2" / "Cookies-wal"
    dst_wal.write_bytes(b"STALE_SHADOW_WAL")
    os.utime(dst_cookies, (2000.0, 2000.0))
    os.utime(dst_wal, (2000.0, 2000.0))

    src_cookies.write_bytes(b"FRESH_MAIN_LOGIN_ID_TOKEN")
    os.utime(src_cookies, (1500.0, 1500.0))

    r2 = sync_latest_chromium_profile(dst_udir, user_data_dirs=[src_udir], preferred_profile="Work")
    assert r2 is not None and r2["synced"] is True and r2["cookies_updated"] is True
    assert dst_cookies.read_bytes() == b"FRESH_MAIN_LOGIN_ID_TOKEN"
    assert not dst_wal.exists()
