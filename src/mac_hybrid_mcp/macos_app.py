"""极薄原生 macOS 菜单栏 `.app` 应用包一键生成器（v1.7.0）：
- 生成不占 Dock 栏（`LSUIElement=True`）、拥有独立 `CFBundleIdentifier`（`io.github.machybridmcp.app`）的标准 macOS 应用包；
- 通过固定标识符本地自签名（`codesign --force --deep --sign - --identifier ...`）让 macOS TCC「屏幕录制 / 辅助功能 / AppleEvents」权限永久绑定在独立应用名下，彻底告别 `Terminal.app` 权限连坐与切后台掉权限痛点；
- 保持约 40MB 微内核内存占用，零 Electron / WebView 膨胀。
"""

from __future__ import annotations

import os
import plistlib
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import __version__

DEFAULT_APP_BUNDLE_ID = "io.github.machybridmcp.app"
DEFAULT_APP_NAME = "MacHybridMCP"


def build_macos_menu_app_bundle(
    output_dir: Path,
    state_dir: Path,
    python_executable: str | None = None,
    tunnel_mode: str = "auto",
    app_name: str = DEFAULT_APP_NAME,
    bundle_id: str = DEFAULT_APP_BUNDLE_ID,
    ad_hoc_sign: bool = True,
) -> dict[str, Any]:
    """在指定目录构建标准 macOS `.app` 菜单栏应用包（跨平台纯函数可单测，在 macOS 上自动执行固定标识符自签名）。"""
    clean_name = (app_name or DEFAULT_APP_NAME).strip() or DEFAULT_APP_NAME
    if clean_name.endswith(".app"):
        clean_name = clean_name[:-4]

    out_root = output_dir.expanduser().resolve()
    app_bundle = out_root / f"{clean_name}.app"
    contents_dir = app_bundle / "Contents"
    macos_dir = contents_dir / "MacOS"
    resources_dir = contents_dir / "Resources"

    macos_dir.mkdir(parents=True, exist_ok=True)
    resources_dir.mkdir(parents=True, exist_ok=True)

    py_exec = str(Path(python_executable or sys.executable).expanduser().absolute())
    st_dir = str(state_dir.expanduser().resolve())
    logs_dir = Path(st_dir) / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    info_plist: dict[str, Any] = {
        "CFBundleDevelopmentRegion": "zh_CN",
        "CFBundleDisplayName": clean_name,
        "CFBundleExecutable": clean_name,
        "CFBundleIdentifier": bundle_id,
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": clean_name,
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": __version__,
        "CFBundleVersion": __version__,
        "LSMinimumSystemVersion": "13.0",
        "LSUIElement": True,
        "NSHighResolutionCapable": True,
        "NSSupportsAutomaticGraphicsSwitching": True,
        "NSAccessibilityUsageDescription": "MacHybridMCP 需要辅助功能权限以执行后台菜单穿透与人机共存控制。",
        "NSScreenCaptureUsageDescription": "MacHybridMCP 需要屏幕录制权限以执行离线 Vision OCR 与像素级隐私遮挡保护。",
        "NSAppleEventsUsageDescription": "MacHybridMCP 需要自动化权限以静默驱动 Safari、Numbers、Pages 与办公套件。",
    }

    info_plist_path = contents_dir / "Info.plist"
    with info_plist_path.open("wb") as fp:
        plistlib.dump(info_plist, fp)

    # 写入极简启动器：设置纯净 PATH 与回环 NO_PROXY，将日志输出至 state_dir/logs/app.log
    safe_py = shlex.quote(py_exec)
    safe_state = shlex.quote(st_dir)
    safe_tunnel = shlex.quote((tunnel_mode or "auto").strip())
    safe_log = shlex.quote(str(logs_dir / "menubar_app.log"))
    py_bin_dir = shlex.quote(str(Path(py_exec).parent))
    home_local_bin = shlex.quote(str(Path.home() / ".local" / "bin"))

    launcher_script = f"""#!/bin/bash
set -euo pipefail
umask 077
export PATH={py_bin_dir}:{home_local_bin}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
export PYTHONUNBUFFERED=1
export LANG=en_US.UTF-8
export NO_PROXY="localhost,127.0.0.1,::1"
export no_proxy="localhost,127.0.0.1,::1"
mkdir -p {shlex.quote(str(logs_dir))}
if [ -f {safe_log} ] && [ "$(stat -f%z {safe_log} 2>/dev/null || echo 0)" -ge 10485760 ]; then mv -f {safe_log} {safe_log}.1; fi
exec {safe_py} -u -m mac_hybrid_mcp up --tunnel {safe_tunnel} --state-dir {safe_state} >> {safe_log} 2>&1
"""
    exec_path = macos_dir / clean_name
    exec_path.write_text(launcher_script, encoding="utf-8")
    os.chmod(exec_path, 0o755)

    signed = False
    sign_note = "skipped"
    if ad_hoc_sign and sys.platform == "darwin" and Path("/usr/bin/codesign").is_file():
        r = subprocess.run(
            [
                "/usr/bin/codesign",
                "--force",
                "--deep",
                "--sign",
                "-",
                "--identifier",
                bundle_id,
                str(app_bundle),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        signed = r.returncode == 0
        sign_note = "ad_hoc_signed" if signed else (r.stderr or "").strip()[:200]

    return {
        "ok": True,
        "app_path": str(app_bundle),
        "executable_path": str(exec_path),
        "info_plist_path": str(info_plist_path),
        "bundle_id": bundle_id,
        "ls_ui_element": True,
        "signed": signed,
        "sign_note": sign_note,
    }
