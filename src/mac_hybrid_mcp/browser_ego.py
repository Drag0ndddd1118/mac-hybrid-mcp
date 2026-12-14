"""Ego Lite 等 CLI 协同浏览器多 Profile 独立 Space 驱动与原生 Node 脚本批处理后端。"""

from __future__ import annotations
import re
from typing import TYPE_CHECKING
from .browser_dom_js import _FIND_DEEP_ELEMENT_JS_FN
from .browser_v126_ext import parse_universal_selector

if TYPE_CHECKING:
    from .browser import ManagedTabRegistry, SameOriginApiPacer

import json
import subprocess
from pathlib import Path
from typing import Any, Callable

from .browser_chromium_discovery import (
    _build_inpage_async_fetch_js,
    _normalize_ref,
    _prepare_fetch_body_and_headers,
    _truncate_fetch_payload,
)
from .browser_dom_js import (
    build_dom_snapshot_js,
    validate_safe_browser_url,
    validate_same_origin_fetch_url,
)
from .browser_flow_actions import (
    build_ego_batch_script_js,
    resolve_action_download_path,
)
from .browser_v126_ext import (
    build_ego_space_bootstrap_js,
    build_ego_subprocess_env,
    to_ego_selector_string,
)
from .security import SecurityViolationError

class EgoBrowserBackend:
    _JSON_START = "__MCP_EGO_JSON_START__"
    _JSON_END = "__MCP_EGO_JSON_END__"

    def __init__(
        self,
        bin_path: str,
        tab_registry: ManagedTabRegistry | None = None,
        api_pacer: SameOriginApiPacer | None = None,
        upload_resolver: Callable[[str | dict[str, Any]], Path] | None = None,
        download_resolver: Callable[[str | dict[str, Any]], Path] | None = None,
    ):
        self.bin_path = bin_path
        if api_pacer is None or tab_registry is None:
            from .browser import ManagedTabRegistry as _MTR, SameOriginApiPacer as _SOAP
            tab_registry = tab_registry if tab_registry is not None else _MTR()
            api_pacer = api_pacer if api_pacer is not None else _SOAP()
        self.tab_registry = tab_registry
        self.api_pacer = api_pacer
        self.upload_resolver = upload_resolver
        self.download_resolver = download_resolver
        self._slot_bindings: dict[str, dict[str, Any]] = {}
        self._slot_titles: dict[str, str] = {}
        self._session_spaces: dict[tuple[str, str], Any] = {}
        self._ref_catalog: dict[str, dict[str, dict[str, Any]]] = {}

    def run_script(self, script: str, timeout_sec: int = 90) -> dict[str, Any]:
        r = subprocess.run(
            [self.bin_path, "nodejs"],
            input=script,
            capture_output=True,
            text=True,
            timeout=max(1, int(timeout_sec)),
            env=build_ego_subprocess_env(),
        )
        combined = (r.stdout or "") + chr(10) + (r.stderr or "")
        parsed_json = None
        if self._JSON_START in combined and self._JSON_END in combined:
            raw_seg = combined.split(self._JSON_START, 1)[1].split(self._JSON_END, 1)[0].strip()
            try:
                parsed_json = json.loads(raw_seg)
            except Exception:
                parsed_json = None
        return {
            "ok": r.returncode == 0,
            "returncode": r.returncode,
            "stdout": (r.stdout or "").strip(),
            "stderr": (r.stderr or "").strip(),
            "parsed": parsed_json,
        }

    @staticmethod
    def _norm_prof_key(profile: str = "") -> str:
        raw = str(profile or "").strip().lower()
        return re.sub(r"[^a-z0-9]+", "_", raw).strip("_") if raw else ""

    def _space_expr_and_fallback(self, tab_id: str, session_id: str, profile: str = "") -> tuple[str, str]:
        p_slug = self._norm_prof_key(profile)
        sid = session_id or (tab_id.split(":", 1)[0] if ":" in tab_id else "default")
        fallback_name = f"mcp-{sid}-{p_slug}" if p_slug else f"mcp-{sid}"

        # Explicit space:<id> tab_id override
        if str(tab_id).lower().startswith("space:") or ":space:" in str(tab_id).lower():
            tail = str(tab_id).split("space:", 1)[1].split(":", 1)[0].strip()
            if tail.isdigit():
                return str(int(tail)), fallback_name

        b = self._slot_bindings.get(tab_id)
        if b and b.get("space") is not None:
            bound_prof = self._norm_prof_key(str(b.get("profile_query") or ""))
            if not p_slug or bound_prof == p_slug or self._norm_prof_key(str(b.get("profile_name") or "")) == p_slug or self._norm_prof_key(str(b.get("profile_id") or "")) == p_slug:
                sp = b["space"]
                expr = str(int(sp)) if isinstance(sp, int) or str(sp).isdigit() else json.dumps(str(sp))
                return expr, fallback_name

        known = self._session_spaces.get((sid, p_slug))
        if known is not None:
            expr = str(int(known)) if isinstance(known, int) or str(known).isdigit() else json.dumps(str(known))
            return expr, fallback_name
        return json.dumps(fallback_name), fallback_name

    def _resolve_upload_files(self, action: dict[str, Any]) -> list[str]:
        if self.upload_resolver is None:
            raise SecurityViolationError("安全沙盒拦截：上传路径解析器未绑定")
        specs: list[str | dict[str, Any]] = []
        if action.get("files"):
            specs.extend(action["files"])
        elif action.get("file"):
            specs.append(action["file"])
        elif action.get("rel_path"):
            specs.append({"root": action.get("root", "workspace"), "rel_path": action["rel_path"]})
        if not specs:
            raise ValueError("upload 动作需要提供 file / files 或 root + rel_path")
        return [str(self.upload_resolver(s)) for s in specs]

    def snapshot(
        self,
        tab_id: str = "default",
        list_tabs: bool = True,
        switch_to_tab: str = "",
        ref_attr: str = "data-mcp-ref",
        session_id: str = "local",
        profile: str = "",
        scope: str = "viewport",
    ) -> dict[str, Any]:
        self.tab_registry.touch("ego", tab_id)
        eff_prof = str(profile or (self._slot_bindings.get(tab_id) or {}).get("profile_query") or "").strip()
        space_expr, fallback_name = self._space_expr_and_fallback(tab_id, session_id, eff_prof)
        cur_label = (self._slot_bindings.get(tab_id) or {}).get("label", "")
        snap_js = build_dom_snapshot_js(ref_attr, scope=scope)
        bootstrap = build_ego_space_bootstrap_js(space_expr, eff_prof, fallback_name)
        js = f"""
        {bootstrap}
        const {{ task, matchedProfile }} = await __openManagedTaskSpace();
        let pages = await task.pages();
        if (pages.length === 0) {{
          const tabs0 = await task.tabs();
          const activeT = tabs0.find(x => x.active) || tabs0[0];
          if (activeT && !activeT.label) {{ try {{ await task.adopt(activeT.page); }} catch (e) {{}} }}
          pages = await task.pages();
        }}
        let page = null;
        const wantSwitch = {json.dumps(switch_to_tab or "")};
        const curLbl = {json.dumps(cur_label)};
        if (wantSwitch) {{
          const q = wantSwitch.toLowerCase();
          for (const ut of await task.tabs()) {{
            if (!ut.label && ((ut.url || '').toLowerCase().includes(q) || (ut.title || '').toLowerCase().includes(q))) {{
              try {{ await task.adopt(ut.page); }} catch (e) {{}}
            }}
          }}
          pages = await task.pages();
          for (const p of pages) {{
            const u = (await p.url() || '').toLowerCase();
            const t = (await p.title() || '').toLowerCase();
            if (p.label.toLowerCase() === q || u.includes(q) || t.includes(q)) {{ page = p; break; }}
          }}
        }}
        if (!page && curLbl) page = pages.find(p => p.label === curLbl) || null;
        if (!page) page = pages[pages.length - 1] || await task.newPage();
        const domData = await page.evaluate((code) => (0, eval)(code), {json.dumps(snap_js)});
        const rawTabs = {'await task.tabs()' if list_tabs else '[]'};
        const openTabs = rawTabs.map((t, idx) => ({{
          index: idx, label: t.label || '', title: t.title || '', url: t.url || '', active: Boolean(t.active), ai_managed: t.openedBy !== 'unknown'
        }}));
        const out = Object.assign({{}}, domData || {{}}, {{
          backend: 'ego', tab_id: {json.dumps(tab_id)}, space_id: task.spaceId, page_label: page.label,
          profile_id: matchedProfile ? matchedProfile.id : undefined,
          profile_name: matchedProfile ? matchedProfile.name : undefined,
          url: (domData && domData.url) || await page.url(), title: (domData && domData.title) || await page.title(),
          open_tabs: {'openTabs' if list_tabs else 'undefined'}
        }});
        console.log({json.dumps(self._JSON_START)} + JSON.stringify(out) + {json.dumps(self._JSON_END)});
        """
        res = self.run_script(js, timeout_sec=45)
        if not res["ok"] or not isinstance(res.get("parsed"), dict):
            raise RuntimeError(f"Ego Lite 快照读取失败：{res.get('stderr') or res.get('stdout') or '无 JSON 输出'}")
        parsed = res["parsed"]
        sp_id = parsed.get("space_id")
        p_lbl = parsed.get("page_label") or "p1"
        if sp_id is not None:
            p_slug = self._norm_prof_key(eff_prof)
            self._session_spaces[(session_id, p_slug)] = sp_id
            _b1: dict[str, Any] = {"space": sp_id, "label": p_lbl}
            if eff_prof:
                _b1["profile_query"] = eff_prof
            if parsed.get("profile_id"):
                _b1["profile_id"] = parsed["profile_id"]
            if parsed.get("profile_name"):
                _b1["profile_name"] = parsed["profile_name"]
            self._slot_bindings[tab_id] = _b1
        if parsed.get("title"):
            self._slot_titles[tab_id] = str(parsed["title"])
        els = parsed.get("elements")
        if isinstance(els, list):
            self._ref_catalog[tab_id] = {
                str(el.get("ref", "")).lstrip("@"): dict(el)
                for el in els
                if isinstance(el, dict) and el.get("ref")
            }
        return parsed

    def can_batch_actions(self, actions: list[dict[str, Any]]) -> bool:
        if not actions:
            return False
        for a in actions:
            t = str(a.get("type", "")).strip().lower()
            if t in ("cleanup_ai_tabs", "fetch_json"):
                return False
            if (not t or t in ("script", "ego_script")) and "taskSpace(" in str(a.get("script", "")):
                return False
        return True

    def _prepare_batch_item(
        self,
        action: dict[str, Any],
        tab_id: str,
        ref_attr: str,
    ) -> dict[str, Any]:
        act = str(action.get("type") or ("ego_script" if action.get("script") else "")).strip().lower()
        if act in ("goto", "navigate", "download_url") or (act == "new_tab" and action.get("url")):
            validate_safe_browser_url(str(action.get("url", "")))
        files: list[str] = []
        if act in ("upload", "set_files") or (
            act in ("script", "page_script", "cli_script", "ego_script", "flow_script")
            and (action.get("files") or action.get("file"))
        ):
            files = self._resolve_upload_files(action)

        save_path = ""
        if act in ("download", "download_url") or (
            act in ("click", "script", "page_script", "cli_script", "ego_script", "flow_script")
            and (action.get("save_as") or (act == "click" and action.get("rel_path")) or action.get("expect_download"))
        ):
            raw_s = str(action.get("save_as") or action.get("rel_path") or "")
            p_out = resolve_action_download_path(action, self.download_resolver)
            save_path = str(p_out) + ("/" if raw_s.endswith("/") else "")

        ref_num = _normalize_ref(action.get("ref", ""))
        raw_sel = str(action.get("selector") or "")
        parsed_sel = parse_universal_selector(raw_sel, ref_num=ref_num, ref_attr=ref_attr) if (raw_sel or ref_num) else {}
        ego_loc = to_ego_selector_string(parsed_sel) if parsed_sel else ""
        css_sel = str(parsed_sel.get("css") or "") if parsed_sel.get("kind") == "ref" else ""

        dst_ref = _normalize_ref(action.get("target_ref", ""))
        dst_raw = str(action.get("target") or action.get("target_selector") or "")
        dst_parsed = parse_universal_selector(dst_raw, ref_num=dst_ref, ref_attr=ref_attr) if (dst_raw or dst_ref) else {}
        dst_ego_loc = to_ego_selector_string(dst_parsed) if dst_parsed else ""

        expected_meta = (self._ref_catalog.get(tab_id) or {}).get(ref_num) if (ref_num and not raw_sel) else None
        need_rehydrate = bool(ref_num and not raw_sel and act in ("click", "dblclick", "hover", "fill", "type", "paste", "select", "press", "upload", "set_files", "download"))

        ms_val = float(action.get("ms", float(action.get("seconds", 0.5)) * 1000.0))
        return {
            "act": act,
            "url": str(action.get("url", "")),
            "egoLoc": ego_loc,
            "targetEgoLoc": dst_ego_loc,
            "cssSel": css_sel,
            "refNum": ref_num,
            "refAttr": ref_attr,
            "expectedMeta": expected_meta,
            "snapCode": build_dom_snapshot_js(ref_attr) if need_rehydrate else "",
            "text": str(action.get("text", "")),
            "waitText": str(action.get("text", "")) if act in ("wait", "wait_for_text") else "",
            "textGone": str(action.get("text_gone", "")),
            "urlContains": str(action.get("url_contains", "")),
            "jsPredicate": str(action.get("js_predicate") or action.get("predicate") or ""),
            "loadState": str(action.get("load_state", "")),
            "state": str(action.get("state", "visible")),
            "ms": ms_val,
            "timeoutMs": int(action.get("timeout_ms", 120_000 if act in ("download", "download_url") else 30_000)),
            "value": action.get("value", ""),
            "key": str(action.get("key", "Enter")),
            "submit": bool(action.get("submit", False)),
            "ifExists": bool(action.get("if_exists", False)),
            "viaChooser": bool(action.get("via_chooser", False)),
            "files": files,
            "savePath": save_path,
            "triggerScript": str(action.get("trigger_script", "")),
            "script": str(action.get("script", "")),
            "query": str(action.get("query") or action.get("index", "")),
            "keep": action.get("keep", []),
            "dx": float(action.get("dx", 0.0)),
            "dy": float(action.get("dy", action.get("amount", 520.0))),
            "x": float(action["x"]) if action.get("x") is not None else None,
            "y": float(action["y"]) if action.get("y") is not None else None,
            "stopOnError": bool(action.get("stop_on_error", True)),
        }

    def execute_actions_batch(
        self,
        actions: list[dict[str, Any]],
        tab_id: str = "default",
        session_id: str = "local",
        ref_attr: str = "data-mcp-ref",
        profile: str = "",
        include_snapshot: bool = False,
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        self.tab_registry.touch("ego", tab_id)
        act_prof = next((str(a.get("profile") or a.get("profile_id") or "").strip() for a in actions if (a.get("profile") or a.get("profile_id"))), "")
        eff_prof = str(profile or act_prof or (self._slot_bindings.get(tab_id) or {}).get("profile_query") or "").strip()
        space_expr, fallback_name = self._space_expr_and_fallback(tab_id, session_id, eff_prof)
        cur_label = (self._slot_bindings.get(tab_id) or {}).get("label", "")

        prepared = [self._prepare_batch_item(a, tab_id, ref_attr) for a in actions]
        total_timeout_sec = max(
            60,
            min(
                360,
                sum(max(15, int(item["timeoutMs"] / 1000) + 10) for item in prepared),
            ),
        )
        js = build_ego_batch_script_js(
            space_expr=space_expr,
            fallback_space_name=fallback_name,
            profile_query=eff_prof,
            cur_label=cur_label,
            prepared_actions=prepared,
            include_snapshot=include_snapshot,
            snap_js=build_dom_snapshot_js(ref_attr) if include_snapshot else "",
            list_tabs=True,
            find_deep_src=_FIND_DEEP_ELEMENT_JS_FN,
            json_start=self._JSON_START,
            json_end=self._JSON_END,
        )
        r = self.run_script(js, timeout_sec=total_timeout_sec)
        if not r["ok"] or not isinstance(r.get("parsed"), dict):
            raise RuntimeError(f"Ego Lite 批量流水线执行失败：{r.get('stderr') or r.get('stdout') or 'CLI 返回异常'}")

        payload = r["parsed"]
        sp_id = payload.get("space_id")
        p_lbl = str(payload.get("page_label") or "")
        p_title = str(payload.get("page_title") or payload.get("title") or "")
        fresh_els = payload.get("fresh_elements") if payload.get("fresh_elements") is not None else payload.get("_fresh_elements")
        snap_out = payload.get("snapshot") if isinstance(payload.get("snapshot"), dict) else None
        if snap_out is not None:
            snap_out["tab_id"] = tab_id
            if isinstance(snap_out.get("elements"), list):
                fresh_els = snap_out["elements"]
        if isinstance(fresh_els, list):
            self._ref_catalog[tab_id] = {
                str(el.get("ref", "")).lstrip("@"): dict(el)
                for el in fresh_els
                if isinstance(el, dict) and el.get("ref")
            }
        if p_title:
            self._slot_titles[tab_id] = p_title
        if sp_id is not None:
            p_slug = self._norm_prof_key(eff_prof)
            self._session_spaces[(session_id, p_slug)] = sp_id
            if p_lbl:
                _b2: dict[str, Any] = {"space": sp_id, "label": p_lbl}
                if eff_prof:
                    _b2["profile_query"] = eff_prof
                if payload.get("profile_id"):
                    _b2["profile_id"] = payload["profile_id"]
                if payload.get("profile_name"):
                    _b2["profile_name"] = payload["profile_name"]
                self._slot_bindings[tab_id] = _b2
                self.tab_registry.register_ai_tab(
                    backend="ego",
                    slot_tab_id=f"{tab_id}:{p_lbl}",
                    session_id=session_id,
                    native_identity=f"{sp_id}:{p_lbl}",
                )
        raw_results = list(payload.get("results") or [])
        if not raw_results and "results" not in payload and ("ok" in payload or "type" in payload):
            raw_results = [{k: v for k, v in payload.items() if k != "_fresh_elements"}]
        formatted = [{"index": i, "backend": "ego", **item} for i, item in enumerate(raw_results)]
        return formatted, snap_out

    def execute_action(
        self,
        action: dict[str, Any],
        tab_id: str = "default",
        session_id: str = "local",
        ref_attr: str = "data-mcp-ref",
        profile: str = "",
    ) -> dict[str, Any]:
        act = str(action.get("type", "")).strip().lower()
        raw_script = str(action.get("script", ""))
        # Full standalone top-level ego-browser nodejs script (calling taskSpace directly)
        if ((not act) or act in ("script", "ego_script")) and raw_script and "taskSpace(" in raw_script:
            raw_r = self.run_script(raw_script, timeout_sec=int(action.get("timeout_sec", 120)))
            return {"ok": raw_r["ok"], "type": act or "script", "stdout": raw_r["stdout"], "stderr": raw_r["stderr"]}

        eff_prof = str(profile or action.get("profile") or action.get("profile_id") or (self._slot_bindings.get(tab_id) or {}).get("profile_query") or "").strip()
        space_expr, fallback_name = self._space_expr_and_fallback(tab_id, session_id, eff_prof)

        if act == "cleanup_ai_tabs":
            bootstrap = build_ego_space_bootstrap_js(space_expr, eff_prof, fallback_name)
            js = f"""
            {bootstrap}
            const {{ task }} = await __openManagedTaskSpace();
            let closed = 0;
            for (const t of await task.tabs()) {{
              if (t.label && t.openedBy !== 'unknown') {{
                try {{ await task.page(t.label).close(); closed++; }} catch (e) {{}}
              }}
            }}
            try {{ await task.finish({{ keep: [] }}); }} catch (e) {{}}
            console.log({json.dumps(self._JSON_START)} + JSON.stringify({{ closed }}) + {json.dumps(self._JSON_END)});
            """
            r = self.run_script(js, timeout_sec=30)
            self.tab_registry.pop_cleanup_targets(backend="ego", scope=str(action.get("scope", "session")), session_id=session_id)
            for k in [k for k in list(self._slot_bindings) if k == tab_id or k.startswith(f"{session_id}:")]:
                self._slot_bindings.pop(k, None)
                self._ref_catalog.pop(k, None)
            self._ref_catalog.pop(tab_id, None)
            for sk in [sk for sk in list(self._session_spaces) if sk[0] == session_id]:
                self._session_spaces.pop(sk, None)
            closed_n = int((r.get("parsed") or {}).get("closed", 0))
            return {"ok": True, "type": act, "closed_ai_tabs": closed_n, "user_tabs_untouched": True}

        if act == "fetch_json":
            snap_cur = self.snapshot(tab_id=tab_id, list_tabs=False, ref_attr=ref_attr, session_id=session_id, profile=eff_prof)
            cur_url = str(snap_cur.get("url") or "")
            origin, resolved_url, path_key = validate_same_origin_fetch_url(str(action.get("url", "")), cur_url)
            method, headers, body_str, headers_sig = _prepare_fetch_body_and_headers(action)
            rem_cd = self.api_pacer.check_cooldown(origin, path_key)
            if rem_cd > 0:
                return {"ok": False, "type": act, "status": 429, "rate_limited": True, "cooldown_remaining_sec": rem_cd, "error": f"冷却中（剩余 {rem_cd}s）"}
            paced_ms = self.api_pacer.acquire_human_pace(origin, human_pace=bool(action.get("human_pace", True)))
            fetch_js = _build_inpage_async_fetch_js(resolved_url, method, headers, body_str, int(action.get("timeout_ms", 15000)))
            ev_res, _ = self.execute_actions_batch([{"type": "eval", "script": fetch_js}], tab_id=tab_id, session_id=session_id, ref_attr=ref_attr, profile=eff_prof)
            raw_resp = (ev_res[0].get("result") or {}) if ev_res else {}
            status = int(raw_resp.get("status", 0))
            parsed_data, is_trunc = _truncate_fetch_payload(str(raw_resp.get("bodyText", "")), str(raw_resp.get("contentType", "")), max_chars=int(action.get("max_chars", 16000)))
            rec = {"ok": bool(raw_resp.get("ok")), "type": act, "method": method, "url": resolved_url, "status": status, "paced_delay_ms": paced_ms, "cached": False, "truncated": is_trunc, "result": parsed_data}
            return self.api_pacer.record_response(origin=origin, path_key=path_key, resolved_url=resolved_url, method=method, headers_sig=headers_sig, status=status, retry_after_header=str(raw_resp.get("retryAfter", "")), response_record=rec, cache_ttl_sec=0.0)

        batch_items, _ = self.execute_actions_batch(
            [action],
            tab_id=tab_id,
            session_id=session_id,
            ref_attr=ref_attr,
            profile=eff_prof,
            include_snapshot=False,
        )
        if not batch_items:
            raise RuntimeError(f"Ego Lite 动作 {act!r} 未返回结果")
        item0 = dict(batch_items[0])
        item0.pop("index", None)
        item0.pop("backend", None)
        if not item0.get("ok", True):
            raise RuntimeError(str(item0.get("error") or f"Ego Lite 动作 {act!r} 执行失败"))
        return item0
