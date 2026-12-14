"""纵深安全网关（v1.2.6 支持多账号 CloudStorage 云盘受控写入 + Touch ID + 像素级隐私打码）。"""

from __future__ import annotations

import ctypes
import fnmatch
import sys
import threading
from pathlib import Path
from typing import Any, Iterable

import numpy as np

from .browser_v126_ext import is_cloud_storage_write_allowed

BLOCKED_APPS_STANDARD: tuple[str, ...] = (
    "terminal",
    "终端",
    "com.apple.terminal",
    "iterm",
    "iterm2",
    "com.googlecode.iterm2",
    "warp",
    "dev.warp.warp-stable",
    "alacritty",
    "kitty",
    "ghostty",
    "hyper",
    "keychain access",
    "钥匙串访问",
    "com.apple.keychainaccess",
    "1password",
    "com.1password.1password",
    "bitwarden",
    "keepassxc",
    "passwords",
    "密码",
    "com.apple.passwords",
    "system settings",
    "system preferences",
    "系统设置",
    "系统偏好设置",
    "com.apple.systempreferences",
    "activity monitor",
    "活动监视器",
)

PRIVACY_WINDOW_OWNERS: tuple[str, ...] = (
    "1password",
    "bitwarden",
    "keepassxc",
    "keychain access",
    "钥匙串访问",
    "passwords",
    "密码",
    "securityagent",
    "coreservicesuiagent",
    "authtool",
)

PRIVACY_TITLE_KEYWORDS: tuple[str, ...] = (
    ".env",
    "id_rsa",
    "id_ed25519",
    "secret",
    "passcode",
    "private key",
    "助记词",
    "私钥",
    "密钥",
)

SENSITIVE_DIR_NAMES: frozenset[str] = frozenset({".ssh", ".gnupg", ".aws", ".kube", ".gcloud"})

SENSITIVE_FILE_GLOBS: tuple[str, ...] = (
    ".env",
    ".env.*",
    ".oauth_state.json",
    ".oauth_state.tmp",
    ".oauth_state.*.tmp",
    ".mcp-*.tmp",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    "id_dsa*",
    "known_hosts",
    "authorized_keys",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.kdbx",
    "*.keychain*",
    "*credentials*.json",
    "*client_secret*.json",
)

BLOCKED_HOTKEYS_STANDARD: tuple[frozenset[str], ...] = (
    frozenset({"command", "space"}),
    frozenset({"cmd", "space"}),
    frozenset({"command", "option", "escape"}),
    frozenset({"control", "command", "q"}),
)


class SecurityViolationError(PermissionError):
    """触发安全策略拦截时抛出的明确异常。"""


def is_secure_event_input_enabled() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        carbon = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")
        carbon.IsSecureEventInputEnabled.restype = ctypes.c_ubyte
        return bool(carbon.IsSecureEventInputEnabled())
    except Exception:
        return False


def request_touch_id_approval(reason: str, timeout_sec: float = 30.0) -> bool:
    if sys.platform != "darwin":
        return False
    ns: dict = {}
    try:
        import LocalAuthentication as LA

        ctx_cls = LA.LAContext
        policy = LA.LAPolicyDeviceOwnerAuthentication
    except Exception:
        try:
            import objc

            objc.loadBundle(
                "LocalAuthentication",
                bundle_path="/System/Library/Frameworks/LocalAuthentication.framework",
                module_globals=ns,
            )
            ctx_cls = ns["LAContext"]
            policy = 2
        except Exception:
            return False

    ctx = ctx_cls.alloc().init()
    can_eval, _ = ctx.canEvaluatePolicy_error_(policy, None)
    if not can_eval:
        return False

    done = threading.Event()
    outcome = {"ok": False}

    def _reply(success: bool, _err) -> None:
        outcome["ok"] = bool(success)
        done.set()

    ctx.evaluatePolicy_localizedReason_reply_(policy, reason, _reply)
    done.wait(timeout=max(5.0, timeout_sec))
    return outcome["ok"]


class SecurityGateway:
    """统一校验所有 GUI 动作、应用激活、敏感文件读写/上传沙盒、单窗口拍摄权限与像素级 Z-Order 敏感区域遮罩。"""

    def __init__(self, profile: str = "standard", touch_id_approval: bool = False, privacy_redact: bool = True):
        self.profile = profile.lower()
        self.touch_id_approval = touch_id_approval
        self.privacy_redact = privacy_redact

    @staticmethod
    def is_sensitive_window(w: dict[str, Any]) -> bool:
        owner = str(w.get("app", "") or "").lower()
        title = str(w.get("title", "") or "").lower()
        return any(p in owner for p in PRIVACY_WINDOW_OWNERS) or any(kw in title for kw in PRIVACY_TITLE_KEYWORDS)

    @staticmethod
    def is_sensitive_file_path(path: Path) -> bool:
        lower_name = path.name.lower()
        if lower_name == ".env.example":
            return False
        if any(p.lower() in SENSITIVE_DIR_NAMES for p in path.parts):
            return True
        return any(fnmatch.fnmatch(lower_name, pat) for pat in SENSITIVE_FILE_GLOBS)

    def check_mutation_allowed(self, action_desc: str) -> None:
        if self.profile == "readonly":
            raise SecurityViolationError(f"当前处于 readonly 只读安全模式，已拦截写操作/控制动作：{action_desc}")

    def check_app_inspection_allowed(self, app_name: str) -> None:
        if self.profile == "unrestricted":
            return
        norm = (app_name or "").strip().lower()
        if not norm:
            return
        for blocked in (*PRIVACY_WINDOW_OWNERS, *BLOCKED_APPS_STANDARD):
            if norm == blocked or blocked in norm:
                if self.touch_id_approval and request_touch_id_approval(f"AI 请求读取敏感应用「{app_name}」界面结构"):
                    return
                raise SecurityViolationError(
                    f"隐私沙盒拦截：禁止通过无障碍树或菜单枚举读取高危/密码库应用 '{app_name}'。"
                )

    def redact_window_list_for_output(self, windows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not self.privacy_redact or self.profile == "unrestricted":
            return [dict(w) for w in windows]
        sanitized: list[dict[str, Any]] = []
        for w in windows:
            item = dict(w)
            if self.is_sensitive_window(item):
                item["title"] = "[REDACTED]"
                item["redacted"] = True
            sanitized.append(item)
        return sanitized

    def check_app_allowed(self, app_name: str) -> None:
        self.check_mutation_allowed(f"activate/control {app_name}")
        self.check_app_inspection_allowed(app_name)

    def check_hotkey_allowed(self, keys: Iterable[str]) -> None:
        alias_map = {
            "cmd": "command", "super": "command", "meta": "command", "win": "command", "⌘": "command",
            "opt": "option", "alt": "option", "⌥": "option",
            "ctrl": "control", "ctl": "control", "⌃": "control",
            "⇧": "shift", "esc": "escape", "spacebar": "space",
        }
        norm_set: set[str] = set()
        for raw in keys:
            for part in (str(raw).split("+") if ("+" in str(raw) and len(str(raw).strip()) > 1) else [str(raw)]):
                tok = part.strip().lower()
                if tok:
                    norm_set.add(alias_map.get(tok, tok))
        key_set = frozenset(norm_set)
        self.check_mutation_allowed(f"hotkey {'+'.join(sorted(key_set))}")
        if self.profile == "unrestricted":
            return
        for blocked in BLOCKED_HOTKEYS_STANDARD:
            if key_set == blocked:
                if self.touch_id_approval and request_touch_id_approval(f"AI 请求发送系统热键 {'+'.join(sorted(key_set))}"):
                    return
                raise SecurityViolationError(f"安全网关拦截：禁止发送系统逃逸组合键 {'+'.join(sorted(key_set))}")

    def check_sensitive_file_access(self, resolved_path: Path, operation: str = "read") -> Path:
        rp = resolved_path.resolve()
        if self.profile != "unrestricted" and self.is_sensitive_file_path(rp):
            if self.touch_id_approval and request_touch_id_approval(f"AI 请求 {operation} 敏感凭据文件「{rp.name}」"):
                return rp
            raise SecurityViolationError(
                f"安全沙盒拦截：禁止 {operation} 敏感密钥或凭据文件 '{rp.name}'（防止提示词注入窃取私钥或口令）"
            )
        return rp

    def check_controlled_write_allowed(
        self,
        resolved_path: Path,
        root: str,
        allowed_roots: dict[str, Path],
    ) -> Path:
        self.check_mutation_allowed(f"write/copy file {resolved_path.name} in {root}")
        if root not in allowed_roots:
            raise SecurityViolationError(
                f"安全沙盒拦截：目录 {root!r} 当前为只读或未授权写/移（当前允许：{sorted(allowed_roots.keys())}；如需开放可配置 MCP_WRITABLE_ROOTS / MCP_MOVABLE_ROOTS）"
            )
        root_dir = allowed_roots[root].expanduser().resolve()
        rp = resolved_path.resolve()
        if rp != root_dir and root_dir not in rp.parents:
            raise SecurityViolationError(f"安全沙盒拦截：目标路径 '{rp}' 越出受控根目录 '{root_dir}'")

        if self.profile != "unrestricted":
            blocked_dotfiles = {
                ".zshrc", ".bashrc", ".bash_profile", ".zprofile", ".profile",
                ".gitconfig", ".npmrc", ".pypirc", ".netrc",
            }
            if rp.name.lower() in blocked_dotfiles:
                raise SecurityViolationError(f"安全沙盒拦截：禁止修改 Shell 或凭据配置文件 '{rp.name}'")
            if root != "workspace":
                blocked_exts = (".app", ".pkg", ".dmg", ".command", ".plist", ".kext", ".dylib", ".so")
                rel_parts = [p.lower() for p in rp.relative_to(root_dir).parts]
                if rp.name.lower().endswith(blocked_exts) or any(p.endswith(".app") for p in rel_parts):
                    raise SecurityViolationError(f"安全沙盒拦截：禁止在非 workspace 目录写入可执行包或系统配置 '{rp.name}'")
                lib_dir = (Path.home() / "Library").resolve()
                if not is_cloud_storage_write_allowed(root, rp) and (rp == lib_dir or lib_dir in rp.parents):
                    raise SecurityViolationError("安全沙盒拦截：禁止写入 ~/Library 系统配置目录")

        return self.check_sensitive_file_access(rp, operation="write")

    def check_file_upload_allowed(self, resolved_path: Path, allowed_roots: dict[str, Path]) -> Path:
        self.check_mutation_allowed(f"upload/export file {resolved_path.name}")
        rp = resolved_path.resolve()
        in_sandbox = False
        for root_dir in allowed_roots.values():
            rr = root_dir.expanduser().resolve()
            if rp == rr or rr in rp.parents:
                in_sandbox = True
                break
        if not in_sandbox:
            raise SecurityViolationError(
                f"安全沙盒拦截：禁止向浏览器上传沙盒目录以外的本地文件 '{rp}'（仅允许上传 {list(allowed_roots.keys())} 内的文件）"
            )
        return self.check_sensitive_file_access(rp, operation="upload")

    def check_window_capture_allowed(self, win_meta: dict[str, Any]) -> None:
        if not self.privacy_redact:
            return
        if self.is_sensitive_window(win_meta):
            raise SecurityViolationError("隐私安全拦截：禁止对敏感窗口进行单窗口截图")

    def compute_privacy_redaction_mask(
        self,
        height: int,
        width: int,
        ordered_windows: list[dict[str, Any]],
        origin_xy: tuple[int, int] = (0, 0),
    ) -> np.ndarray | None:
        if not self.privacy_redact or height <= 0 or width <= 0 or not ordered_windows:
            return None
        if not any(self.is_sensitive_window(w) for w in ordered_windows):
            return None

        ox, oy = int(origin_xy[0]), int(origin_xy[1])
        occluded = np.zeros((height, width), dtype=bool)
        redact = np.zeros((height, width), dtype=bool)

        for w in ordered_windows:
            wx, wy = int(w.get("x", 0)) - ox, int(w.get("y", 0)) - oy
            ww, wh = int(w.get("width", 0)), int(w.get("height", 0))
            if ww <= 0 or wh <= 0:
                continue
            x1, y1 = max(0, wx), max(0, wy)
            x2, y2 = min(width, wx + ww), min(height, wy + wh)
            if x2 <= x1 or y2 <= y1:
                continue

            alpha = float(w.get("alpha", 1.0))
            if self.is_sensitive_window(w):
                redact[y1:y2, x1:x2] |= ~occluded[y1:y2, x1:x2]
                if alpha >= 0.95:
                    occluded[y1:y2, x1:x2] = True
            else:
                if alpha >= 0.95:
                    occluded[y1:y2, x1:x2] = True

        return redact if bool(redact.any()) else None

    def find_privacy_redaction_boxes(self, ordered_windows: list[dict[str, Any]]) -> list[tuple[int, int, int, int]]:
        if not self.privacy_redact or not ordered_windows:
            return []

        sens_indices = [i for i, w in enumerate(ordered_windows) if self.is_sensitive_window(w)]
        if not sens_indices:
            return []

        boxes: list[tuple[int, int, int, int]] = []
        for idx in sens_indices:
            sw = ordered_windows[idx]
            sx, sy = int(sw.get("x", 0)), int(sw.get("y", 0))
            s_w, s_h = int(sw.get("width", 0)), int(sw.get("height", 0))
            if s_w <= 0 or s_h <= 0:
                continue

            exposed = np.ones((s_h, s_w), dtype=bool)
            for fg in ordered_windows[:idx]:
                if float(fg.get("alpha", 1.0)) < 0.95 and not self.is_sensitive_window(fg):
                    continue
                fx, fy = int(fg.get("x", 0)) - sx, int(fg.get("y", 0)) - sy
                fw, fh = int(fg.get("width", 0)), int(fg.get("height", 0))
                if fw <= 0 or fh <= 0:
                    continue
                x1, y1 = max(0, fx), max(0, fy)
                x2, y2 = min(s_w, fx + fw), min(s_h, fy + fh)
                if x2 > x1 and y2 > y1:
                    exposed[y1:y2, x1:x2] = False
                    if not exposed.any():
                        break

            if exposed.any():
                ys, xs = np.nonzero(exposed)
                bx1, by1 = int(xs.min()), int(ys.min())
                bx2, by2 = int(xs.max()) + 1, int(ys.max()) + 1
                boxes.append((sx + bx1, sy + by1, bx2 - bx1, by2 - by1))
        return boxes
