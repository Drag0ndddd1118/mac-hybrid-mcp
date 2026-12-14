"""人机协同接力（带本地隐私护盾、安全输入哨兵、URL 跳转感知与原生弹窗回退）独立模块。"""

from __future__ import annotations

import subprocess
import sys
import time
from typing import Any, Callable
from urllib.parse import urlparse

from .. import control_strings
from ..security import is_secure_event_input_enabled
from .hud import sanitize_hud_copy


def url_identity(u: str) -> str:
    if not u:
        return ""
    p = urlparse(str(u).strip())
    return f"{(p.hostname or '').lower()}{p.path.rstrip('/')}"


def request_user_handoff_dialog_macos(message: str, timeout_sec: int = 75, *, run_fn: Any = None) -> dict[str, Any]:
    if sys.platform != "darwin":
        return {"approved": False, "error": "仅支持 macOS"}
    lang = control_strings.language()
    title = control_strings.label("人机接力", lang)
    resume = control_strings.label("继续", lang)
    cancel = control_strings.label("取消", lang)
    safe_msg = control_strings.label(sanitize_hud_copy(message, max_len=60, fallback="请完成验证"), lang)
    safe_msg = safe_msg.replace("\\", "\\\\").replace('"', '\\"')
    osa = (
        f'display dialog "{safe_msg}" with title "{title}" '
        f'buttons {{"{cancel}", "{resume}"}} default button "{resume}" '
        f"giving up after {max(10, int(timeout_sec))}"
    )
    try:
        runner = run_fn or subprocess.run
        r = runner(["/usr/bin/osascript", "-e", osa], capture_output=True, text=True, timeout=timeout_sec + 5)
        out = (r.stdout or "").strip()
        if "gave up:true" in out:
            return {"approved": False, "timed_out": True}
        return {"approved": r.returncode == 0 and resume in out, "timed_out": False}
    except Exception as e:
        return {"approved": False, "error": str(e)}


def run_user_handoff_sentinel(
    presence: Any,
    hud: Any,
    message: str,
    *,
    timeout_sec: int = 65,
    resume_when_url_not_contains: str = "",
    auto_resume_after_input: bool = True,
    url_probe_fn: Callable[[], str] | None = None,
    secure_input_fn: Callable[[], bool] | None = None,
    poll_interval_sec: float = 0.06,
    dialog_fn: Callable[[str, int], dict[str, Any]] = request_user_handoff_dialog_macos,
) -> dict[str, Any]:
    clean_title = sanitize_hud_copy(message, max_len=14, fallback="请完成验证")
    check_secure = secure_input_fn or is_secure_event_input_enabled
    max_wait = max(0.3, min(120.0, float(timeout_sec)))
    use_sentinel_loop = hud.enabled or (secure_input_fn is not None) or (sys.platform != "darwin")

    with presence.privacy_shield():
        presence.unregister_controlled_window()
        hud.unlock_all_windows()
        if not use_sentinel_loop and sys.platform == "darwin":
            res = dialog_fn(clean_title, int(max_wait))
            presence.check_not_stopped()
            if res.get("approved"):
                presence.grant_immediate_resume()
            return res

        hud.clear_action_signals()
        hud.show_handoff(prompt=clean_title, subtitle="暂停截屏", progress=0.0)

        start_mono = time.monotonic()
        deadline = start_mono + max_wait
        initial_url = ""
        if url_probe_fn is not None:
            try:
                initial_url = str(url_probe_fn() or "")
            except Exception:
                initial_url = ""
        initial_url_id = url_identity(initial_url)
        url_forbid = (resume_when_url_not_contains or "").strip().lower()

        try:
            saw_secure_input = bool(check_secure())
            human_interacted = False
            idle_target = presence.auto_resume_idle_sec
            while time.monotonic() < deadline:
                if hud.consume_cancel_signal():
                    return {"approved": False, "cancelled": True, "resumed_by": "capsule_cancel"}
                presence.check_not_stopped()
                if presence.is_manual_paused():
                    return {"ready": False, "approved": False, "resumed_by": "manual_pause"}
                if hud.consume_resume_signal():
                    presence.grant_immediate_resume()
                    return {"approved": True, "ready": True, "resumed_by": "capsule_continue", "privacy_shield_enforced": True}

                if presence._last_human_mono > start_mono:
                    human_interacted = True

                secure_now = bool(check_secure())
                if secure_now:
                    saw_secure_input = True

                if auto_resume_after_input and saw_secure_input and human_interacted and (not secure_now):
                    presence.grant_immediate_resume()
                    return {"approved": False, "ready": True, "resumed_by": "secure_input_completed", "privacy_shield_enforced": True}

                if url_probe_fn is not None and not secure_now and (auto_resume_after_input or url_forbid):
                    try:
                        cur_url = str(url_probe_fn() or "")
                    except Exception:
                        cur_url = ""
                    if cur_url:
                        if url_forbid and url_forbid in initial_url.lower() and url_forbid not in cur_url.lower():
                            presence.grant_immediate_resume()
                            return {
                                "approved": False,
                                "ready": True,
                                "resumed_by": "url_transition",
                                "privacy_shield_enforced": True,
                            }
                        if auto_resume_after_input and not url_forbid and human_interacted and initial_url_id and (url_identity(cur_url) != initial_url_id):
                            presence.grant_immediate_resume()
                            return {
                                "approved": False,
                                "ready": True,
                                "resumed_by": "url_transition",
                                "privacy_shield_enforced": True,
                            }

                if auto_resume_after_input and human_interacted and (not secure_now):
                    idle = presence.seconds_since_human_input()
                    if idle >= idle_target:
                        presence.grant_immediate_resume()
                        return {"approved": False, "ready": True, "resumed_by": "auto_idle_after_input", "privacy_shield_enforced": True}
                    prog = min(1.0, max(0.0, (idle - 0.25) / max(0.15, idle_target - 0.25))) if idle > 0.25 else 0.0
                    hud.show_handoff(prompt=clean_title, subtitle="松手即续", progress=prog)
                elif human_interacted:
                    hud.show_handoff(prompt=clean_title, subtitle="正在输入", progress=0.0)

                time.sleep(max(0.015, float(poll_interval_sec)))

            still_busy = bool(check_secure()) or (human_interacted and presence.seconds_since_human_input() < 4.0)
            if still_busy:
                return {
                    "approved": False,
                    "timed_out": False,
                    "status": "human_still_operating",
                    "hint": "用户正在输入中，请立即再次调用 request_user_handoff 以无缝续接等待",
                }
            return {"approved": False, "timed_out": True}
        finally:
            hud.hide()
