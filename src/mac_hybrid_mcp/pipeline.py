"""极速跨引擎混合流水线（支持保留原生 Python 对象类型的 `{{vars.xxx}}` 模板直传、多会话隔离透传与内置零拼装安全快宏引擎 v1.6.0）。"""

from __future__ import annotations

import copy
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from .app_bridge import ProAppBridge
from .browser import BrowserManager
from .fast_json import fast_dumps, fast_loads
from .files import SandboxedFileManager
from .macos import MacGUIEngine
from .session_mux import resolve_effective_session_id

_TEMPLATE_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.\[\]]+)\s*\}\}")
_EXACT_TEMPLATE_RE = re.compile(r"^\{\{\s*([a-zA-Z0-9_.\[\]]+)\s*\}\}$")

# 内置高频零拼装安全快宏（大模型只需传 2~3 个短参数，省去每轮现场吐出 11 步 JSON 数组的 1.5s 推理开销，且强制内置防误发双重锁）
DEFAULT_BROADCAST_GUARD_TITLES: list[str] = ["All Hands", "Announcements", "Broadcast", "全员群", "公告群", "全员通知"]

BUILTIN_ACTION_MACROS: dict[str, dict[str, Any]] = {
    "app_safe_search_draft": {
        "name": "app_safe_search_draft",
        "builtin": True,
        "description": "通用桌面应用 Cmd+F 搜索直达草稿填入快宏（自动 Cmd+F 搜索目标 -> wait_for_text 感知跳转 -> assert_text + forbid_text 双重防误发断言锁 -> 填入草稿不自动回车）",
        "parameters": ["app", "contact", "message", "forbid_titles"],
        "defaults": {
            "app": os.environ.get("MCP_DEFAULT_IM_APP", "Messages"),
            "forbid_titles": DEFAULT_BROADCAST_GUARD_TITLES,
        },
        "steps": [
            {
                "step_type": "mac",
                "stop_on_error": True,
                "actions": [
                    {"type": "activate", "app": "{{args.app}}", "force_foreground": True},
                    {"type": "hotkey", "keys": ["command", "f"]},
                    {"type": "wait_ms", "ms": 90},
                    {"type": "paste", "app": "{{args.app}}", "text": "{{args.contact}}"},
                    {"type": "wait_ms", "ms": 220},
                    {"type": "hotkey", "keys": ["return"]},
                    {"type": "wait_for_text", "app": "{{args.app}}", "text": "{{args.contact}}", "timeout_ms": 1400, "poll_ms": 40, "if_exists": True},
                    {"type": "assert_text", "app": "{{args.app}}", "text": "{{args.contact}}"},
                    {"type": "forbid_text", "app": "{{args.app}}", "any_of": "{{args.forbid_titles}}"},
                    {"type": "paste", "app": "{{args.app}}", "text": "{{args.message}}"},
                ],
            }
        ],
    },
    "app_quick_jump_draft": {
        "name": "app_quick_jump_draft",
        "builtin": True,
        "description": "通用桌面协作软件 Cmd+K 快速跳转草稿填入快宏（适配 Slack / Discord / Notion / Lark / Feishu / Teams 等支持 Cmd+K 跳转的应用，参数化 app 与防误发词表）",
        "parameters": ["app", "target", "message", "forbid_titles"],
        "defaults": {
            "app": os.environ.get("MCP_DEFAULT_COLLAB_APP", "Slack"),
            "forbid_titles": DEFAULT_BROADCAST_GUARD_TITLES,
        },
        "steps": [
            {
                "step_type": "mac",
                "stop_on_error": True,
                "actions": [
                    {"type": "activate", "app": "{{args.app}}", "force_foreground": True},
                    {"type": "hotkey", "keys": ["command", "k"]},
                    {"type": "wait_ms", "ms": 110},
                    {"type": "paste", "app": "{{args.app}}", "text": "{{args.target}}"},
                    {"type": "wait_ms", "ms": 240},
                    {"type": "hotkey", "keys": ["return"]},
                    {"type": "wait_for_text", "app": "{{args.app}}", "text": "{{args.target}}", "timeout_ms": 1400, "poll_ms": 40, "if_exists": True},
                    {"type": "assert_text", "app": "{{args.app}}", "text": "{{args.target}}"},
                    {"type": "forbid_text", "app": "{{args.app}}", "any_of": "{{args.forbid_titles}}"},
                    {"type": "paste", "app": "{{args.app}}", "text": "{{args.message}}"},
                ],
            }
        ],
    },
    "im_safe_send": {
        "name": "im_safe_send",
        "builtin": True,
        "description": "即时通讯安全搜人填草稿快宏（app_safe_search_draft 兼容别名，内置 assert_text + forbid_text 双重防误发熔断锁）",
        "parameters": ["app", "contact", "message", "forbid_titles"],
        "defaults": {
            "app": os.environ.get("MCP_DEFAULT_IM_APP", "WeChat"),
            "forbid_titles": DEFAULT_BROADCAST_GUARD_TITLES,
        },
        "steps": [
            {
                "step_type": "mac",
                "stop_on_error": True,
                "actions": [
                    {"type": "activate", "app": "{{args.app}}", "force_foreground": True},
                    {"type": "hotkey", "keys": ["command", "f"]},
                    {"type": "wait_ms", "ms": 90},
                    {"type": "paste", "app": "{{args.app}}", "text": "{{args.contact}}"},
                    {"type": "wait_ms", "ms": 220},
                    {"type": "hotkey", "keys": ["return"]},
                    {"type": "wait_for_text", "app": "{{args.app}}", "text": "{{args.contact}}", "timeout_ms": 1400, "poll_ms": 40, "if_exists": True},
                    {"type": "assert_text", "app": "{{args.app}}", "text": "{{args.contact}}"},
                    {"type": "forbid_text", "app": "{{args.app}}", "any_of": "{{args.forbid_titles}}"},
                    {"type": "paste", "app": "{{args.app}}", "text": "{{args.message}}"},
                ],
            }
        ],
    },
    "feishu_safe_jump": {
        "name": "feishu_safe_jump",
        "builtin": True,
        "description": "Cmd+K 快速跳转安全填草稿快宏（app_quick_jump_draft 兼容别名，支持通过 app 参数覆盖目标应用）",
        "parameters": ["app", "target", "message", "forbid_titles"],
        "defaults": {
            "app": "Feishu",
            "forbid_titles": DEFAULT_BROADCAST_GUARD_TITLES,
        },
        "steps": [
            {
                "step_type": "mac",
                "stop_on_error": True,
                "actions": [
                    {"type": "activate", "app": "{{args.app}}", "force_foreground": True},
                    {"type": "hotkey", "keys": ["command", "k"]},
                    {"type": "wait_ms", "ms": 110},
                    {"type": "paste", "app": "{{args.app}}", "text": "{{args.target}}"},
                    {"type": "wait_ms", "ms": 240},
                    {"type": "hotkey", "keys": ["return"]},
                    {"type": "wait_for_text", "app": "{{args.app}}", "text": "{{args.target}}", "timeout_ms": 1400, "poll_ms": 40, "if_exists": True},
                    {"type": "assert_text", "app": "{{args.app}}", "text": "{{args.target}}"},
                    {"type": "forbid_text", "app": "{{args.app}}", "any_of": "{{args.forbid_titles}}"},
                    {"type": "paste", "app": "{{args.app}}", "text": "{{args.message}}"},
                ],
            }
        ],
    },
    "web_api_get": {
        "name": "web_api_get",
        "builtin": True,
        "description": "复用浏览器已登录会话的同源拟人防限流 GET 接口快查宏（单发 0 等待，连续请求自动对数正态错峰并带 3s 去重缓存与 429 熔断保护）",
        "parameters": ["url", "tab_id"],
        "defaults": {"tab_id": "default"},
        "steps": [
            {
                "step_type": "browser",
                "tab_id": "{{args.tab_id}}",
                "stop_on_error": True,
                "save_output_as": "api_json",
                "actions": [
                    {"type": "fetch_json", "method": "GET", "url": "{{args.url}}", "human_pace": True}
                ],
            }
        ],
    },
}

def _lookup_template_expr(expr: str, context: dict[str, Any]) -> tuple[bool, Any]:
    cur: Any = context
    for token in re.split(r"\.|\[|\]", expr):
        if not token:
            continue
        if isinstance(cur, list) and token.isdigit():
            idx = int(token)
            if 0 <= idx < len(cur):
                cur = cur[idx]
            else:
                return False, ""
        elif isinstance(cur, dict):
            if token in cur:
                cur = cur[token]
            else:
                return False, ""
        else:
            return False, None
    return True, cur


def resolve_templates(obj: Any, context: dict[str, Any]) -> Any:
    """递归解析流水线参数中的 `{{vars.xxx}}` / `{{args.xxx}}` 占位符。"""
    if isinstance(obj, str):
        m_exact = _EXACT_TEMPLATE_RE.match(obj)
        if m_exact:
            found, val = _lookup_template_expr(m_exact.group(1), context)
            if found:
                return copy.deepcopy(val)
            return "" if val == "" else obj

        def _repl(match: re.Match) -> str:
            found, val = _lookup_template_expr(match.group(1), context)
            if not found:
                return "" if val == "" else match.group(0)
            return str(val) if not isinstance(val, (dict, list)) else fast_dumps(val)

        return _TEMPLATE_RE.sub(_repl, obj)
    if isinstance(obj, dict):
        return {k: resolve_templates(v, context) for k, v in obj.items()}
    if isinstance(obj, list):
        return [resolve_templates(x, context) for x in obj]
    return obj


def format_pipeline_output(result: dict[str, Any], mode: str = "compact") -> dict[str, Any]:
    """Keep template inputs intact until execution finishes. Compact only on return."""
    if mode == "full":
        return result
    if mode not in ("compact", "summary"):
        raise ValueError("result_mode 必须是 compact、summary 或 full")
    out = dict(result)
    out["steps"] = []
    if mode == "summary":
        out.pop("vars", None)
    for record in result["steps"]:
        step = dict(record)
        name = step.get("save_output_as")
        if mode == "summary" or (name and name in result["vars"] and result["vars"][name] == step.get("output")):
            step.pop("output", None)
        if mode == "compact":
            if "actions" in step:
                step["actions"] = [
                    {k: v for k, v in action.items()
                     if k not in ("result", "matched_text") or v != record.get("output")}
                    for action in step["actions"]
                ]
            if "snapshot" in step and step["snapshot"].get("text_excerpt") == record.get("output"):
                step["snapshot"] = {k: v for k, v in step["snapshot"].items() if k != "text_excerpt"}
        elif "actions" in step:
            step["actions"] = [
                {k: v for k, v in action.items() if k in (
                    "ok", "type", "index", "error", "status", "rate_limited", "cooldown_sec",
                    "cooldown_remaining_sec", "cached", "truncated", "elapsed_ms",
                )}
                for action in step["actions"]
            ]
        if mode == "summary":
            step.pop("snapshot", None)
        if "result" in step:
            step["result"] = {k: v for k, v in step["result"].items() if k != "stdout"}
        out["steps"].append(step)
    return out


class HybridPipelineRunner:
    def __init__(
        self,
        gui: MacGUIEngine,
        browser: BrowserManager,
        files: SandboxedFileManager,
        macros_file: Path,
        app_bridge: ProAppBridge | None = None,
    ):
        self.gui = gui
        self.browser = browser
        self.files = files
        self.macros_file = macros_file
        self.app_bridge = app_bridge
        self._macro_lock = threading.RLock()

    def execute_pipeline(
        self,
        steps: list[dict[str, Any]],
        args: dict[str, Any] | None = None,
        task_space: str = "",
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        ctx: dict[str, Any] = {
            "args": dict(args or {}),
            "vars": {},
            "steps": [],
        }

        for idx, raw_step in enumerate(steps):
            if self.gui.presence.is_manual_paused():
                self.gui.presence.yield_until_human_returns(
                    0.0,
                    hud=self.gui.hud,
                    target_label="流水线",
                )
            step = resolve_templates(raw_step, ctx)
            st = str(step.get("step_type", "")).lower()
            retry_cfg = step.get("retry") or {}
            attempts = max(1, min(5, int(retry_cfg.get("attempts", 1))))
            # Retrying a partial mouse, script or write batch can duplicate side effects.
            read_only = st == "file_read" or (st == "browser" and step.get("snapshot") and not step.get("switch_to_tab"))
            if not read_only and retry_cfg.get("idempotent") is not True:
                attempts = 1
            delay_s = max(0.05, float(retry_cfg.get("delay_ms", 250)) / 1000.0)

            step_record: dict[str, Any] = {"index": idx, "step_type": st, "ok": False}
            for attempt in range(1, attempts + 1):
                self.gui.presence.require_available()
                try:
                    if st == "browser":
                        tab_id = str(step.get("tab_id", "default"))
                        backend = str(step.get("backend", ""))
                        if step.get("snapshot"):
                            snap = self.browser.snapshot(
                                tab_id=tab_id,
                                switch_to_tab=str(step.get("switch_to_tab", "")),
                                backend=backend,
                            )
                            step_record = {
                                "index": idx,
                                "step_type": st,
                                "ok": not snap.get("needs_tab") and not snap.get("error"),
                                "output": snap.get("text_excerpt", ""),
                                "snapshot": snap,
                            }
                        else:
                            b_res = self.browser.execute_actions(
                                list(step.get("actions", [])),
                                tab_id=tab_id,
                                backend=backend,
                            )
                            all_ok = all(r.get("ok", False) for r in b_res)
                            last_out = next((r.get("result") for r in reversed(b_res) if "result" in r), "")
                            step_record = {
                                "index": idx,
                                "step_type": st,
                                "ok": all_ok,
                                "output": "" if last_out is None else last_out,
                                "actions": b_res,
                            }

                    elif st == "mac":
                        m_res = self.gui.execute_actions(list(step.get("actions", [])), session_id=task_space)
                        all_ok = all(r.get("ok", False) for r in m_res)
                        step_record = {
                            "index": idx,
                            "step_type": st,
                            "ok": all_ok,
                            "output": m_res[-1].get("matched_text", "") if m_res else "",
                            "actions": m_res,
                        }

                    elif st == "app_script":
                        if self.app_bridge is None:
                            raise RuntimeError("ProAppBridge 未初始化")
                        with self.gui.focus_lease.acquire(task_space or resolve_effective_session_id(), hold_after_sec=0), self.gui.lock:
                            self.gui.presence.require_available()
                            s_res = self.app_bridge.run_script(
                                app_name=str(step.get("app", "")),
                                script=str(step.get("script", "")),
                                language=str(step.get("language", "jxa")),
                                timeout_sec=int(step.get("timeout_sec", 45)),
                            )
                        step_record = {
                            "index": idx,
                            "step_type": st,
                            "ok": bool(s_res.get("ok")),
                            "output": s_res.get("stdout", ""),
                            "result": s_res,
                        }

                    elif st == "file_read":
                        _allowed_fr = {
                            "step_type", "id", "name", "when", "if_prev_ok", "stop_on_error", "continue_on_error", "retry", "retry_delay_ms", "save_output_as", "extract_json", "description", "comment",
                            "root", "rel_path", "max_chars", "task_space", "scope",
                        }
                        _unk_fr = set(step.keys()) - _allowed_fr
                        if _unk_fr:
                            raise ValueError(f"file_read 步骤包含未知字段: {sorted(_unk_fr)}")
                        root = str(step.get("root", "workspace"))
                        rel = str(step.get("rel_path", ""))
                        sid = str(step.get("task_space") or task_space or resolve_effective_session_id())
                        kind, _, val = self.files.read_or_browse(
                            root=root,
                            rel_path=rel,
                            max_chars=int(step.get("max_chars", 30000)),
                            session_id=sid,
                            scope=str(step.get("scope", "auto")),
                        )
                        step_record = {
                            "index": idx,
                            "step_type": st,
                            "ok": kind != "error",
                            "output": val,
                        }
                        if kind == "error":
                            step_record["error"] = val

                    elif st == "file_write":
                        _allowed_fw = {
                            "step_type", "id", "name", "when", "if_prev_ok", "stop_on_error", "continue_on_error", "retry", "retry_delay_ms", "save_output_as", "extract_json", "description", "comment",
                            "rel_path", "content", "base64_content", "xlsx_sheets", "rich_doc", "overwrite",
                            "task_space", "open_with_app", "open_in_background", "root", "copy_from_root",
                            "copy_from_rel_path", "move_source", "backup_existing", "expected_sha256",
                            "force_overwrite_conflict", "scope",
                        }
                        _unk_fw = set(step.keys()) - _allowed_fw
                        if _unk_fw:
                            raise ValueError(f"file_write 步骤包含未知字段: {sorted(_unk_fw)}")
                        w_res = self.files.write_workspace_file(
                            rel_path=str(step.get("rel_path", "")),
                            content=str(step.get("content", "")),
                            base64_content=str(step.get("base64_content", "")),
                            xlsx_sheets=step.get("xlsx_sheets"),
                            rich_doc=step.get("rich_doc"),
                            overwrite=bool(step.get("overwrite", False)),
                            task_space=str(step.get("task_space", "") or task_space),
                            open_with_app=str(step.get("open_with_app", "")),
                            open_in_background=bool(step.get("open_in_background", True)),
                            root=str(step.get("root", "workspace")),
                            copy_from_root=str(step.get("copy_from_root", "")),
                            copy_from_rel_path=str(step.get("copy_from_rel_path", "")),
                            move_source=bool(step.get("move_source", False)),
                            backup_existing=bool(step.get("backup_existing", True)),
                            expected_sha256=str(step.get("expected_sha256", "")),
                            force_overwrite_conflict=bool(step.get("force_overwrite_conflict", False)),
                            scope=str(step.get("scope", "auto")),
                        )
                        step_record = {
                            "index": idx,
                            "step_type": st,
                            "ok": True,
                            "output": w_res["path"],
                            "file": w_res,
                        }

                    else:
                        step_record = {"index": idx, "step_type": st, "ok": False, "error": f"未知 step_type: {st!r}"}
                        break

                    if step_record.get("ok"):
                        break
                except Exception as e:
                    step_record = {"index": idx, "step_type": st, "ok": False, "error": str(e)}

                if any(r.get("rate_limited") or r.get("yielded_to_human") for r in step_record.get("actions", [])):
                    break
                if attempt < attempts:
                    time.sleep(delay_s)

            save_as = str(step.get("save_output_as", "")).strip()
            if save_as and "output" in step_record:
                step_record["save_output_as"] = save_as
                ctx["vars"][save_as] = step_record["output"]

            ctx["steps"].append(step_record)
            if any(r.get("yielded_to_human") for r in step_record.get("actions", [])):
                break
            if not step_record.get("ok") and step.get("stop_on_error", True) and not step.get("if_exists", False):
                break

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        return {
            "ok": all(s.get("ok", False) for s in ctx["steps"]),
            "elapsed_ms": elapsed_ms,
            "mode": str(self.gui.presence.current_mode()),
            "vars": ctx["vars"],
            "steps": ctx["steps"],
        }

    def _load_macros_locked(self) -> dict[str, dict[str, Any]]:
        if not self.macros_file.is_file():
            return {}
        try:
            data = fast_loads(self.macros_file.read_bytes())
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_macros_locked(self, macros: dict[str, dict[str, Any]]) -> None:
        tmp = self.macros_file.with_suffix(".tmp")
        tmp.write_text(fast_dumps(macros, indent=True), encoding="utf-8")
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        tmp.replace(self.macros_file)

    def save_macro(self, name: str, description: str, steps: list[dict[str, Any]], parameters: list[str] | None = None) -> dict[str, Any]:
        clean_name = re.sub(r"[^a-zA-Z0-9_-]", "_", (name or "").strip())
        if not clean_name:
            raise ValueError("宏名称不能为空")
        if clean_name in BUILTIN_ACTION_MACROS:
            raise ValueError("请给自定义宏使用独立名称，不能覆盖内置宏")
        self.gui.security.check_mutation_allowed("save macro")
        with self._macro_lock:
            macros = self._load_macros_locked()
            macros[clean_name] = {
                "name": clean_name,
                "builtin": False,
                "description": description,
                "parameters": list(parameters or []),
                "steps": copy.deepcopy(steps),
                "updated_at": time.strftime("%Y-%m-%d %H:%M%S"),
            }
            self._save_macros_locked(macros)
        return {"saved": True, "name": clean_name, "step_count": len(steps)}

    def list_macros(self) -> list[dict[str, Any]]:
        with self._macro_lock:
            merged: dict[str, dict[str, Any]] = {k: copy.deepcopy(v) for k, v in BUILTIN_ACTION_MACROS.items()}
            merged.update({k: v for k, v in self._load_macros_locked().items() if k not in BUILTIN_ACTION_MACROS})
            return [
                {
                    "name": m["name"],
                    "builtin": bool(m.get("builtin", False)),
                    "description": m.get("description", ""),
                    "parameters": m.get("parameters", []),
                    "step_count": len(m.get("steps", [])),
                    "updated_at": m.get("updated_at", "builtin"),
                }
                for m in merged.values()
            ]

    def run_macro(self, name: str, args: dict[str, Any] | None = None, task_space: str = "") -> dict[str, Any]:
        with self._macro_lock:
            user_macros = self._load_macros_locked()
            macro = BUILTIN_ACTION_MACROS.get(name) or user_macros.get(name)
        if not macro:
            raise ValueError(f"未找到名为 {name!r} 的动作宏")
        eff_args: dict[str, Any] = dict(macro.get("defaults") or {})
        if args:
            eff_args.update(args)
        return self.execute_pipeline(macro["steps"], args=eff_args, task_space=task_space)
