"""零外部依赖的 macOS Safari 单事务 JXA 浏览器驱动后端。"""

from __future__ import annotations
import hashlib
from typing import TYPE_CHECKING
from .browser_dom_js import extract_url_origin
from .session_mux import resolve_effective_session_id

if TYPE_CHECKING:
    from .browser import ManagedTabRegistry, SameOriginApiPacer

import json
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from .browser_chromium_discovery import (
    _build_safari_sync_xhr_js,
    _normalize_ref,
    _prepare_fetch_body_and_headers,
    _truncate_fetch_payload,
    match_tab_by_query,
)
from .browser_dom_js import (
    _FIND_DEEP_ELEMENT_JS_FN,
    build_dom_snapshot_js,
    validate_safe_browser_url,
    validate_same_origin_fetch_url,
)
from .browser_jxa_helpers import build_safari_dedicated_new_tab_jxa

class SafariJXABackend:
    """macOS 原生 Safari JXA 桥接后端（v1.6.0 支持专属后台 AI 工作窗隔离、用户原标签白名单保护、托管标签自动 GC、DOM 引用按会话隔离与单事务批量执行）。"""

    SUPPORTED_ACTIONS: frozenset[str] = frozenset(
        {
            "switch_tab",
            "new_tab",
            "close_tab",
            "cleanup_ai_tabs",
            "goto",
            "navigate",
            "eval",
            "fetch_json",
            "click",
            "fill",
            "type",
            "select",
            "press",
            "wait_ms",
        }
    )
    BATCHABLE_DOM_ACTIONS: frozenset[str] = frozenset({"click", "fill", "type", "select", "press", "eval"})

    def __init__(
        self,
        api_pacer: SameOriginApiPacer | None = None,
        tab_registry: ManagedTabRegistry | None = None,
        dedicated_ai_window: bool = True,
    ):
        self._bound_tabs: dict[str, dict[str, Any]] = {}
        self._ai_workspace_win_id: int | None = None
        self._popup_seq: int = 0
        self.dedicated_ai_window = bool(dedicated_ai_window)
        self.check_available: Callable[[], None] = lambda: None
        if api_pacer is None or tab_registry is None:
            from .browser import ManagedTabRegistry as _MTR, SameOriginApiPacer as _SOAP
            api_pacer = api_pacer if api_pacer is not None else _SOAP()
            tab_registry = tab_registry if tab_registry is not None else _MTR()
        self.api_pacer = api_pacer
        self.tab_registry = tab_registry

    @staticmethod
    def _exec_jxa(wrapper: str) -> dict[str, Any]:
        if sys.platform != "darwin":
            raise RuntimeError("Safari JXA 后端仅在 macOS 上可用")

        if threading.current_thread() is threading.main_thread():
            try:
                import OSAKit  # type: ignore[import-not-found]

                lang = OSAKit.OSALanguage.languageForName_("JavaScript")
                if lang is not None:
                    script_obj = OSAKit.OSAScript.alloc().initWithSource_language_(wrapper, lang)
                    res_desc, err_dict = script_obj.executeAndReturnError_(None)
                    if err_dict is None and res_desc is not None:
                        raw_str = str(res_desc.stringValue() or "{}").strip() or "{}"
                        parsed_inproc = json.loads(raw_str)
                        if parsed_inproc.get("error"):
                            raise RuntimeError(parsed_inproc["error"])
                        return parsed_inproc
            except RuntimeError:
                raise
            except Exception:
                pass

        r = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", wrapper], capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            err = (r.stderr or "").strip()
            raise RuntimeError(f"Safari JXA 执行失败：{err}（首次使用请在 Safari「开发」菜单勾选「允许来自 Apple 事件的 JavaScript」）")
        parsed = json.loads((r.stdout or "{}").strip() or "{}")
        if parsed.get("error"):
            raise RuntimeError(parsed["error"])
        return parsed

    def _run_jxa_in_tab(
        self,
        js_code: str,
        binding: dict[str, Any] | None = None,
        navigate_url: str = "",
        include_tabs: bool = False,
        close_target: bool = False,
    ) -> dict[str, Any]:
        bind_json = json.dumps(binding or None)
        nav_json = json.dumps(navigate_url or "")
        code_json = json.dumps(js_code)

        wrapper = f"""
        const safari = Application('Safari');
        if (!safari.running() || safari.windows.length === 0) {{
          JSON.stringify({{error: 'Safari 未运行或无打开的窗口'}});
        }} else {{
          const wins = safari.windows();
          let targetTab = null;
          let targetRefWin = null;
          let activeMeta = null;
          const b = {bind_json};
          if (b !== null) {{
            targetRefWin = wins.find(w => w.id() === b.win_id) || null;
            if (targetRefWin) {{
              const wt = targetRefWin.tabs();
              if (b.tab_index >= 0 && b.tab_index < wt.length) {{
                targetTab = wt[b.tab_index];
                if (!{'true' if close_target else 'false'}) {{
                  activeMeta = {{win_id: targetRefWin.id(), tab_index: b.tab_index, url: targetTab.url(), title: targetTab.name()}};
                }}
              }} else if (b.url && !{'true' if close_target else 'false'}) {{
                for (let ti = 0; ti < wt.length; ti++) {{
                  if (wt[ti].url() === b.url) {{
                    targetTab = wt[ti];
                    activeMeta = {{win_id: targetRefWin.id(), tab_index: ti, url: targetTab.url(), title: targetTab.name()}};
                    break;
                  }}
                }}
              }}
            }}
          }} else {{
            targetRefWin = wins[0];
            targetTab = wins[0].currentTab();
          }}
          if (!targetTab) {{
            JSON.stringify({{error: '目标 Safari 标签页已关闭或不存在'}});
          }} else if ({'true' if close_target else 'false'}) {{
            targetTab.close();
            JSON.stringify({{ok: true, closed: true}});
          }} else {{
            const preWinTabCount = targetRefWin ? targetRefWin.tabs().length : 0;
            const navUrl = {nav_json};
            if (navUrl) {{
              targetTab.url = navUrl;
              for (let step = 0; step < 25; step++) {{
                delay(0.12);
                try {{
                  if (safari.doJavaScript('document.readyState', {{in: targetTab}}) !== 'loading') break;
                }} catch (e) {{}}
              }}
            }}
            const res = safari.doJavaScript({code_json}, {{in: targetTab}});
            if (activeMeta !== null) {{
              activeMeta.url = targetTab.url();
              activeMeta.title = targetTab.name();
            }}
            let spawnedTab = null;
            if (targetRefWin && b !== null) {{
              const mayPop = Boolean(res && (res.mayPopup || (Array.isArray(res.results) && res.results.some(x => x && x.mayPopup))));
              if (mayPop && targetRefWin.tabs().length === preWinTabCount) {{
                delay(0.14);
              }}
              const postTabs = targetRefWin.tabs();
              if (postTabs.length > preWinTabCount) {{
                const newIdx = postTabs.length - 1;
                const nt = postTabs[newIdx];
                spawnedTab = {{win_id: targetRefWin.id(), win_index: 0, tab_index: newIdx, url: nt.url(), title: nt.name()}};
              }}
            }}
            const allTabs = [];
            if ({'true' if include_tabs else 'false'}) {{
              let gIdx = 0;
              for (let wi = 0; wi < wins.length; wi++) {{
                const wTabs = wins[wi].tabs();
                const wid = wins[wi].id();
                for (let ti = 0; ti < wTabs.length; ti++) {{
                  allTabs.push({{index: gIdx++, win_id: wid, win_index: wi, tab_index: ti, title: wTabs[ti].name(), url: wTabs[ti].url()}});
                }}
              }}
            }}
            JSON.stringify({{
              ok: true,
              result: res,
              url: targetTab.url(),
              title: targetTab.name(),
              updated_binding: activeMeta,
              spawned_tab: spawnedTab,
              open_tabs: {'allTabs' if include_tabs else 'undefined'}
            }});
          }}
        }}
        """
        try:
            return self._exec_jxa(wrapper)
        except RuntimeError as exc:
            if binding is not None and "已关闭或不存在" in str(exc):
                for s_k, s_v in list(self._bound_tabs.items()):
                    if s_v is binding or (s_v.get("win_id") == binding.get("win_id") and s_v.get("tab_index") == binding.get("tab_index")):
                        self._bound_tabs.pop(s_k, None)
                        self.tab_registry.unregister("safari", s_k)
            raise

    def _close_evicted_safari_tabs(self, evicted: list[dict[str, Any]]) -> int:
        closed = 0
        to_close: list[dict[str, Any]] = []
        for item in evicted:
            slot = str(item.get("slot_tab_id", ""))
            b = self._bound_tabs.pop(slot, None) or item.get("meta")
            nat_id = str(item.get("native_identity", ""))
            if nat_id and self.tab_registry.is_user_protected("safari", nat_id):
                continue
            if isinstance(b, dict) and b.get("ai_managed"):
                to_close.append(b)
        to_close.sort(key=lambda m: (int(m.get("win_id") or 0), int(m.get("tab_index") or 0)), reverse=True)
        seen_pairs: set[tuple[Any, Any]] = set()
        for b in to_close:
            pair = (b.get("win_id"), b.get("tab_index"))
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            try:
                self._run_jxa_in_tab("true", binding=b, close_target=True)
                closed += 1
            except Exception:
                pass
        return closed

    def _list_tabs(self) -> list[dict[str, Any]]:
        out = self._run_jxa_in_tab("true", include_tabs=True)
        tabs = out.get("open_tabs") or []
        managed_urls = {
            (v.get("win_id"), v.get("tab_index"))
            for v in self._bound_tabs.values()
            if v.get("ai_managed")
        }
        for t in tabs:
            pair = (t.get("win_id"), t.get("tab_index"))
            if pair not in managed_urls and t.get("win_id") != self._ai_workspace_win_id:
                self.tab_registry.protect_user_tab("safari", f"{t.get('win_id')}:{t.get('url')}")
        return tabs

    def _bind_tab(self, tab_id: str, tab: dict[str, Any]) -> None:
        def identity(t):
            return (t.get("win_id"), t.get("tab_index"))
        if any(slot != tab_id and identity(t) == identity(tab) for slot, t in self._bound_tabs.items()):
            raise ValueError("该 Safari 标签已绑定其他槽位，请新建或显式共享标签")
        old = self._bound_tabs.get(tab_id, {})
        managed = bool(old.get("ai_managed") and identity(old) == identity(tab))
        if not managed:
            self.tab_registry.unregister("safari", tab_id)
        self._bound_tabs[tab_id] = {**tab, "ai_managed": managed}

    def _resolve_current_tab_url(self, tab_id: str = "default") -> str:
        binding = self._bound_tabs.get(tab_id)
        if binding and binding.get("url") and extract_url_origin(str(binding["url"])):
            return str(binding["url"])
        out = self._run_jxa_in_tab("location.href", binding=binding)
        u = str(out.get("url") or out.get("result") or "")
        if binding is not None and u:
            binding["url"] = u
        return u

    def snapshot(
        self,
        tab_id: str = "default",
        list_tabs: bool = True,
        switch_to_tab: str = "",
        ref_attr: str = "data-mcp-ref",
    ) -> dict[str, Any]:
        evicted = self.tab_registry.touch("safari", tab_id)
        if evicted:
            self._close_evicted_safari_tabs(evicted)

        if switch_to_tab:
            tabs = self._list_tabs()
            hit = match_tab_by_query(tabs, switch_to_tab)
            if hit is None:
                raise ValueError(f"未在 Safari 的 {len(tabs)} 个标签页中找到匹配 {switch_to_tab!r} 的页面")
            self._bind_tab(tab_id, tabs[hit])

        binding = self._bound_tabs.get(tab_id)
        if binding is None and ":" in tab_id:
            return {"backend": "safari", "tab_id": tab_id, "needs_tab": True,
                    "hint": "请选择 switch_to_tab 或 new_tab", "open_tabs": self._list_tabs() if list_tabs else []}
        out = self._run_jxa_in_tab(build_dom_snapshot_js(ref_attr), binding=binding, include_tabs=list_tabs)
        if out.get("updated_binding"):
            ub = dict(out["updated_binding"])
            if binding and binding.get("ai_managed"):
                ub["ai_managed"] = True
            self._bound_tabs[tab_id] = ub
        elif binding is not None and out.get("url"):
            binding["url"] = out["url"]

        data = out.get("result") or {}
        data["backend"] = "safari"
        data["tab_id"] = tab_id
        if list_tabs and out.get("open_tabs") is not None:
            data["open_tabs"] = out["open_tabs"]
        return data

    @staticmethod
    def build_batched_dom_transaction_js(
        actions: list[dict[str, Any]],
        include_snapshot: bool = False,
        ref_attr: str = "data-mcp-ref",
    ) -> str:
        normalized_steps = []
        for a in actions:
            t = str(a.get("type", "")).lower()
            ref_num = _normalize_ref(a.get("ref", ""))
            sel = str(a.get("selector") or (f'[{ref_attr}="{ref_num}"]' if ref_num else ""))
            normalized_steps.append(
                {
                    "type": t,
                    "sel": sel,
                    "text": str(a.get("text", "")),
                    "value": str(a.get("value", "")),
                    "key": str(a.get("key", "Enter")),
                    "script": str(a.get("script", "")),
                    "submit": bool(a.get("submit", False)),
                    "ifExists": bool(a.get("if_exists", False)),
                    "stopOnError": bool(a.get("stop_on_error", True)),
                }
            )

        snap_expr = build_dom_snapshot_js(ref_attr) if include_snapshot else "null"
        return f"""(() => {{
          {_FIND_DEEP_ELEMENT_JS_FN}
          const steps = {json.dumps(normalized_steps, ensure_ascii=False)};
          const results = [];
          for (let i = 0; i < steps.length; i++) {{
            const s = steps[i];
            try {{
              if (s.type === 'eval') {{
                const val = (0, eval)(s.script);
                results.push({{ ok: true, type: s.type, result: val }});
                continue;
              }}
              if (s.type === 'press') {{
                const target = (s.sel ? __mcpFindDeep(s.sel, document, 0) : null) || document.activeElement || document.body;
                if (!target) throw new Error('页面未找到按键焦点目标');
                const opts = {{ key: s.key, bubbles: true, cancelable: true }};
                target.dispatchEvent(new KeyboardEvent('keydown', opts));
                target.dispatchEvent(new KeyboardEvent('keyup', opts));
                if (s.key === 'Enter' && target.form) {{
                  target.form.requestSubmit ? target.form.requestSubmit() : target.form.submit();
                }}
                results.push({{ ok: true, type: s.type, key: s.key }});
                continue;
              }}
              const el = __mcpFindDeep(s.sel, document, 0);
              if (!el) {{
                if (s.ifExists) {{
                  results.push({{ ok: true, type: s.type, target: s.sel, skipped: true }});
                  continue;
                }}
                throw new Error('Safari 页面未找到目标元素 ' + s.sel);
              }}
              if (s.type === 'click') {{
                const anc = el.closest ? el.closest('a[href]') : null;
                const mayPopup = Boolean((anc && anc.target === '_blank') || (el.getAttribute && el.getAttribute('target') === '_blank'));
                el.click();
                results.push({{ ok: true, type: s.type, target: s.sel, skipped: false, mayPopup: mayPopup }});
              }} else if (s.type === 'fill' || s.type === 'type') {{
                el.focus();
                el.value = s.text;
                el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                if (s.submit) {{
                  el.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true }}));
                  if (el.form) el.form.requestSubmit ? el.form.requestSubmit() : el.form.submit();
                }}
                results.push({{ ok: true, type: s.type, target: s.sel }});
              }} else if (s.type === 'select') {{
                el.value = s.value;
                el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                results.push({{ ok: true, type: s.type, target: s.sel, value: el.value }});
              }}
            }} catch (err) {{
              results.push({{ ok: false, type: s.type, error: String(err && err.message ? err.message : err) }});
              if (s.stopOnError) break;
            }}
          }}
          const snap = {snap_expr};
          return {{ results: results, snapshot: snap }};
        }})()"""

    def can_batch_actions(self, actions: list[dict[str, Any]], include_snapshot: bool = False) -> bool:
        if not actions:
            return False
        if len(actions) == 1 and not include_snapshot:
            return False
        for a in actions:
            t = str(a.get("type", "")).lower()
            if t not in self.BATCHABLE_DOM_ACTIONS:
                return False
            if t in ("click", "fill", "type", "select"):
                ref_num = _normalize_ref(a.get("ref", ""))
                sel = str(a.get("selector") or (f'[data-mcp-ref="{ref_num}"]' if ref_num else ""))
                if not sel:
                    return False
        return True

    def execute_actions_batch(
        self,
        actions: list[dict[str, Any]],
        tab_id: str = "default",
        include_snapshot: bool = False,
        ref_attr: str = "data-mcp-ref",
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        evicted = self.tab_registry.touch("safari", tab_id)
        if evicted:
            self._close_evicted_safari_tabs(evicted)
        binding = self._bound_tabs.get(tab_id)
        if binding is None and ":" in tab_id:
            raise ValueError("请先 new_tab 或 switch_tab 绑定 Safari 标签")
        batch_js = self.build_batched_dom_transaction_js(actions, include_snapshot=include_snapshot, ref_attr=ref_attr)
        out = self._run_jxa_in_tab(batch_js, binding=binding)
        if out.get("updated_binding"):
            ub = dict(out["updated_binding"])
            if binding and binding.get("ai_managed"):
                ub["ai_managed"] = True
            self._bound_tabs[tab_id] = ub
        elif binding is not None and out.get("url"):
            binding["url"] = out["url"]

        payload = out.get("result") or {}
        step_results = payload.get("results") or []
        pop_note = self._adopt_safari_popup_from_out(tab_id, resolve_effective_session_id(), out)
        if pop_note and step_results:
            step_results[-1] = {**step_results[-1], **pop_note}
        formatted = [{"index": i, "backend": "safari", "batched_jxa": True, **r} for i, r in enumerate(step_results)]
        snap = None if pop_note else payload.get("snapshot")
        if isinstance(snap, dict):
            snap["backend"] = "safari"
            snap["tab_id"] = tab_id
        else:
            snap = None
        return formatted, snap

    def _adopt_safari_popup_from_out(self, tab_id: str, session_id: str, out: dict[str, Any]) -> dict[str, Any]:
        binding = self._bound_tabs.get(tab_id)
        if not binding:
            return {}
        new_tab_info = out.get("spawned_tab")
        if not isinstance(new_tab_info, dict):
            win_id = binding.get("win_id")
            win_tabs = [t for t in (out.get("open_tabs") or []) if t.get("win_id") == win_id]
            cur_idx = int(binding.get("tab_index", 0))
            if len(win_tabs) > cur_idx + 1:
                new_tab_info = win_tabs[-1]
        if not isinstance(new_tab_info, dict):
            return {}
        self._popup_seq += 1
        parent_slot = f"{tab_id}#parent_{self._popup_seq}"
        self._bound_tabs[parent_slot] = dict(binding)
        if binding.get("ai_managed"):
            self.tab_registry.register_ai_tab(
                backend="safari",
                slot_tab_id=parent_slot,
                session_id=session_id,
                native_identity=f"{binding.get('win_id')}:{binding.get('tab_index')}",
                meta=dict(binding),
            )
        new_meta = {
            "win_id": new_tab_info["win_id"],
            "win_index": new_tab_info.get("win_index", 0),
            "tab_index": new_tab_info["tab_index"],
            "url": new_tab_info.get("url", ""),
            "title": new_tab_info.get("title", ""),
            "ai_managed": True,
        }
        self._bound_tabs[tab_id] = new_meta
        self.tab_registry.register_ai_tab(
            backend="safari",
            slot_tab_id=tab_id,
            session_id=session_id,
            native_identity=f"{new_meta['win_id']}:{new_meta['tab_index']}",
            meta=new_meta,
        )
        if new_meta.get("url") in ("", "about:blank"):
            for _ in range(10):
                try:
                    chk = self._run_jxa_in_tab("document.readyState", binding=new_meta)
                    if chk.get("url") and chk.get("url") != "about:blank":
                        new_meta["url"] = chk["url"]
                    if chk.get("result") in ("interactive", "complete") and new_meta["url"] not in ("", "about:blank"):
                        break
                except Exception:
                    pass
                time.sleep(0.10)
        return {"followed_new_tab": True, "url": new_meta.get("url", "")}

    def _snapshot_win_tab_counts(self) -> dict[int, int]:
        counts: dict[int, int] = {}
        try:
            for t in self._list_tabs():
                wid = t.get("win_id")
                if wid is not None:
                    counts[int(wid)] = counts.get(int(wid), 0) + 1
        except Exception:
            pass
        return counts

    def execute_action(
        self,
        action: dict[str, Any],
        tab_id: str = "default",
        session_id: str = "local",
        ref_attr: str = "data-mcp-ref",
    ) -> dict[str, Any]:
        act = str(action.get("type", "")).lower()

        if act == "wait_ms":
            time.sleep(max(0.0, min(30.0, float(action.get("ms", 0)) / 1000.0)))
            return {"ok": True, "type": act}

        if act == "cleanup_ai_tabs":
            scope = str(action.get("scope", "session"))
            targets = self.tab_registry.pop_cleanup_targets(backend="safari", scope=scope, session_id=session_id)
            closed_n = self._close_evicted_safari_tabs(targets)
            return {"ok": True, "type": act, "scope": scope, "closed_ai_tabs": closed_n, "user_tabs_untouched": True}

        evicted = self.tab_registry.touch("safari", tab_id)
        if evicted:
            self._close_evicted_safari_tabs(evicted)

        if tab_id not in self._bound_tabs:
            if act == "close_tab":
                return {"ok": True, "type": act, "skipped_user_tab": True}
            if ":" in tab_id:
                if act in ("goto", "navigate"):
                    act = "new_tab"
                elif act not in ("new_tab", "switch_tab"):
                    raise ValueError("请先 new_tab 或 switch_tab 绑定 Safari 标签")
        if act == "fetch_json":
            cur_url = self._resolve_current_tab_url(tab_id)
            origin, resolved_url, path_key = validate_same_origin_fetch_url(str(action.get("url", "")), cur_url)
            method, headers, body_str, headers_sig = _prepare_fetch_body_and_headers(action)
            scope = json.dumps(["safari", session_id, tab_id, headers_sig])
            headers_sig = hashlib.sha256(scope.encode()).hexdigest()
            rem_cd = self.api_pacer.check_cooldown(origin, path_key)
            if rem_cd > 0:
                return {
                    "ok": False,
                    "type": act,
                    "status": 429,
                    "rate_limited": True,
                    "cooldown_remaining_sec": rem_cd,
                    "error": f"防限流熔断保护中：距离 {path_key} 冷却结束还剩 {rem_cd}s，已拦截本次请求防止触发账号封禁",
                }
            use_cache = bool(action.get("use_cache", True)) and method == "GET"
            cache_ttl = float(action["cache_ttl_sec"]) if "cache_ttl_sec" in action else None
            if use_cache and (cache_ttl is None or cache_ttl > 0):
                cached = self.api_pacer.get_cached(origin, resolved_url, headers_sig)
                if cached is not None:
                    return cached

            paced_ms = self.api_pacer.acquire_human_pace(origin, human_pace=bool(action.get("human_pace", True)))
            # Another task may receive Retry-After while this request is waiting.
            remaining = self.api_pacer.check_cooldown(origin, path_key)
            if remaining:
                return {"ok": False, "type": "fetch_json", "status": 429, "rate_limited": True,
                        "cooldown_remaining_sec": remaining, "error": "服务端要求稍后再试"}
            self.check_available()
            xhr_js = _build_safari_sync_xhr_js(
                resolved_url=resolved_url,
                method=method,
                headers=headers,
                body_str=body_str,
            )
            binding = self._bound_tabs.get(tab_id)
            raw_out = self._run_jxa_in_tab(xhr_js, binding=binding)
            raw_resp = raw_out.get("result") or {}
            status = int(raw_resp.get("status", 0))
            parsed_data, is_trunc = _truncate_fetch_payload(
                str(raw_resp.get("bodyText", "")),
                str(raw_resp.get("contentType", "")),
                max_chars=int(action.get("max_chars", 16000)),
            )
            record: dict[str, Any] = {
                "ok": bool(raw_resp.get("ok")),
                "type": act,
                "method": method,
                "url": resolved_url,
                "status": status,
                "paced_delay_ms": paced_ms,
                "cached": False,
                "truncated": is_trunc,
                "result": parsed_data,
            }
            return self.api_pacer.record_response(
                origin=origin,
                path_key=path_key,
                resolved_url=resolved_url,
                method=method,
                headers_sig=headers_sig,
                status=status,
                retry_after_header=str(raw_resp.get("retryAfter", "")),
                response_record=record,
                cache_ttl_sec=cache_ttl if use_cache else 0.0,
            )

        if act == "switch_tab":
            q = str(action.get("query") or action.get("index", ""))
            tabs = self._list_tabs()
            hit = match_tab_by_query(tabs, q)
            if hit is None:
                raise ValueError(f"Safari 未找到匹配 {q!r} 的标签页")
            self._bind_tab(tab_id, tabs[hit])
            return {"ok": True, "type": act, "tab": tabs[hit]}

        if act == "new_tab":
            init_url = validate_safe_browser_url(str(action.get("url") or "about:blank"))
            use_ded = bool(action.get("dedicated_window", self.dedicated_ai_window))
            wrapper = build_safari_dedicated_new_tab_jxa(
                init_url=init_url,
                ai_workspace_win_id=self._ai_workspace_win_id,
                dedicated_window=use_ded,
                wait_load=bool(action.get("url")),
            )
            out = self._exec_jxa(wrapper)
            if out.get("ai_workspace_win_id") is not None:
                self._ai_workspace_win_id = int(out["ai_workspace_win_id"])
            meta = {
                "win_id": out.get("win_id"),
                "win_index": out.get("win_index", 0),
                "tab_index": out.get("tab_index", 0),
                "url": out.get("url", init_url),
                "ai_managed": True,
            }
            self._bound_tabs[tab_id] = meta
            ev_new = self.tab_registry.register_ai_tab(
                backend="safari",
                slot_tab_id=tab_id,
                session_id=session_id,
                native_identity=f"{meta['win_id']}:{meta['tab_index']}:{meta['url']}",
                meta=meta,
            )
            auto_closed = self._close_evicted_safari_tabs(ev_new) if ev_new else 0
            return {
                "ok": True,
                "type": act,
                "url": out.get("url"),
                "title": out.get("title"),
                "dedicated_ai_window": use_ded,
                "ai_workspace_win_id": self._ai_workspace_win_id,
                "auto_gc_closed": auto_closed,
            }

        binding = self._bound_tabs.get(tab_id)
        if act == "close_tab":
            if not binding.get("ai_managed") and not action.get("force_close_user_tab"):
                self._bound_tabs.pop(tab_id, None)
                return {"ok": True, "type": act, "skipped_user_tab": True}
            self._run_jxa_in_tab("true", binding=binding, close_target=True)
            self._bound_tabs.pop(tab_id, None)
            self.tab_registry.unregister("safari", tab_id)
            return {"ok": True, "type": act}

        if act in ("goto", "navigate"):
            safe_nav = validate_safe_browser_url(str(action["url"]))
            out = self._run_jxa_in_tab("document.readyState", binding=binding, navigate_url=safe_nav)
            if binding is not None and out.get("url"):
                binding["url"] = out["url"]
            return {"ok": True, "type": act, "url": out.get("url"), "title": out.get("title")}

        if act == "eval":
            out = self._run_jxa_in_tab(str(action.get("script", "")), binding=binding)
            return {"ok": True, "type": act, "result": out.get("result")}

        ref_num = _normalize_ref(action.get("ref", ""))
        sel = str(action.get("selector") or (f'[{ref_attr}="{ref_num}"]' if ref_num else ""))
        if act == "click":
            js = f"""(() => {{
              {_FIND_DEEP_ELEMENT_JS_FN}
              const el = __mcpFindDeep({json.dumps(sel)}, document, 0);
              if (!el) return {{found: false}};
              const anc = el.closest ? el.closest('a[href]') : null;
              const mayPopup = Boolean((anc && anc.target === '_blank') || (el.getAttribute && el.getAttribute('target') === '_blank'));
              el.click();
              return {{found: true, mayPopup: mayPopup}};
            }})()"""
            out_c = self._run_jxa_in_tab(js, binding=binding)
            if binding is not None and out_c.get("url"):
                binding["url"] = out_c["url"]
            res = out_c.get("result") or {}
            if not res.get("found") and not action.get("if_exists"):
                raise ValueError(f"Safari 页面未找到目标元素 {sel}")
            pop_note = self._adopt_safari_popup_from_out(tab_id, session_id, out_c) if res.get("found") else {}
            return {"ok": True, "type": act, "target": sel, "skipped": not res.get("found"), **pop_note}

        if act in ("fill", "type"):
            txt = str(action.get("text", ""))
            submit_flag = "true" if action.get("submit") else "false"
            js = f"""(() => {{
              {_FIND_DEEP_ELEMENT_JS_FN}
              const el = __mcpFindDeep({json.dumps(sel)}, document, 0);
              if (!el) return {{found: false}};
              el.focus();
              el.value = {json.dumps(txt)};
              el.dispatchEvent(new Event('input', {{bubbles: true}}));
              el.dispatchEvent(new Event('change', {{bubbles: true}}));
              if ({submit_flag}) {{
                el.dispatchEvent(new KeyboardEvent('keydown', {{key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true}}));
                if (el.form) el.form.requestSubmit ? el.form.requestSubmit() : el.form.submit();
              }}
              return {{found: true}};
            }})()"""
            res = self._run_jxa_in_tab(js, binding=binding).get("result") or {}
            if not res.get("found"):
                raise ValueError(f"Safari 页面未找到输入框 {sel}")
            return {"ok": True, "type": act, "target": sel}

        if act == "select":
            val = str(action.get("value", ""))
            js = f"""(() => {{
              {_FIND_DEEP_ELEMENT_JS_FN}
              const el = __mcpFindDeep({json.dumps(sel)}, document, 0);
              if (!el) return {{found: false}};
              el.value = {json.dumps(val)};
              el.dispatchEvent(new Event('input', {{bubbles: true}}));
              el.dispatchEvent(new Event('change', {{bubbles: true}}));
              return {{found: true, value: el.value}};
            }})()"""
            res = self._run_jxa_in_tab(js, binding=binding).get("result") or {}
            if not res.get("found"):
                raise ValueError(f"Safari 页面未找到下拉框 {sel}")
            return {"ok": True, "type": act, "target": sel, "value": res.get("value")}

        if act == "press":
            key = str(action.get("key", "Enter"))
            js = f"""(() => {{
              {_FIND_DEEP_ELEMENT_JS_FN}
              const target = ({json.dumps(sel)} ? __mcpFindDeep({json.dumps(sel)}, document, 0) : null) || document.activeElement || document.body;
              if (!target) return {{found: false}};
              const opts = {{key: {json.dumps(key)}, bubbles: true, cancelable: true}};
              target.dispatchEvent(new KeyboardEvent('keydown', opts));
              target.dispatchEvent(new KeyboardEvent('keyup', opts));
              if ({json.dumps(key)} === 'Enter' && target.form) {{
                target.form.requestSubmit ? target.form.requestSubmit() : target.form.submit();
              }}
              return {{found: true}};
            }})()"""
            out_p = self._run_jxa_in_tab(js, binding=binding)
            if binding is not None and out_p.get("url"):
                binding["url"] = out_p["url"]
            pop_note = self._adopt_safari_popup_from_out(tab_id, session_id, out_p) if key.lower() == "enter" else {}
            return {"ok": True, "type": act, "key": key, **pop_note}

        if act in ("upload", "set_files"):
            raise ValueError("Safari Apple Events 安全限制不支持后台静默注入 <input type='file'>，请安装 `--extra browser` 使用 CDP 后端完成文件上传")

        raise ValueError(f"未知浏览器动作类型：{act!r}")
