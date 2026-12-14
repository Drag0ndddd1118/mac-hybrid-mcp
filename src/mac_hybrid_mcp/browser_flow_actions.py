"""v1.2.6 Ego Lite 与 Chrome/CDP 双引擎复杂网页流水线执行器（面向通用现代 SPA、富媒体创作台与异步多步网页工作流）：
1. 为 Chrome / Arc / Brave / Edge (`CDPPlaywrightBackend`) 注入与 Ego Lite 对齐的全套流水线原语：
   - 语义定位器（`@ref`、`text=...`、`loc=role:button[name*='...']`、`loc=href:...`、`xpath=...`、`>> nth=N`）；
   - 统一智能等待（`wait` 支持 `ms`、`selector`、`text`、`text_gone` 生成完成轮询、`url_contains`、`js_predicate`、`load_state`）；
   - 动态文件选择器拦截上传（点击普通按钮触发 `FileChooser` 自动注入本地/多账号云盘素材）；
   - 异步下载流捕获（`download` / `click + save_as` 提前挂载 `expect_download` 并落盘 1080p 视频流，以及带登录 Cookie 的 `download_url`）；
   - `hover`、`dblclick`、`scroll`、`drag_and_drop`、`paste`、`reload`、`hand_off`、`list_profiles`、`flow_script`；
2. 为 Ego Lite (`EgoBrowserBackend`) 提供单次 Node.js 进程批处理执行器（`build_ego_batch_script_js`）：
   - 多步 `actions` 在同一个 `ego-browser nodejs` ESM 进程内连续执行，彻底消除逐动作起进程的延迟与下载临时文件回收丢失；
   - 原生支持 `profile` 精准选空间、`waitForEvent("download") + download.saveAs()`、`waitForFileChooser()`、`ego_script` 原生脚本直通。
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any, Callable

from .browser_v126_ext import (
    build_ego_space_bootstrap_js,
    list_chromium_profiles,
    resolve_playwright_universal_locator,
)

EXTENDED_ACTION_TYPES: frozenset[str] = frozenset(
    {
        "list_profiles",
        "wait",
        "wait_for_selector",
        "wait_for_text",
        "wait_for_url",
        "wait_for_function",
        "wait_for_load_state",
        "reload",
        "hover",
        "dblclick",
        "focus",
        "scroll",
        "wheel",
        "drag_and_drop",
        "paste",
        "download",
        "download_url",
        "hand_off",
        "page_script",
        "cli_script",
        "flow_script",
        "ego_script",
        "script",
    }
)


def resolve_action_download_path(
    action: dict[str, Any],
    download_resolver: Callable[[str | dict[str, Any]], Path] | None,
    suggested_filename: str = "",
) -> Path:
    """将动作中的 save_as 或 root + rel_path 安全解析为本机受控写入路径（支持多账号 Google Drive）。"""
    if download_resolver is None:
        raise RuntimeError("安全沙盒拦截：浏览器下载路径解析器未绑定")

    spec: str | dict[str, Any]
    if action.get("save_as"):
        spec = str(action["save_as"])
    elif action.get("rel_path"):
        spec = {"root": str(action.get("root") or "workspace"), "rel_path": str(action["rel_path"])}
    else:
        default_name = suggested_filename or "browser_download.bin"
        spec = {"root": str(action.get("root") or "downloads"), "rel_path": default_name}

    target = download_resolver(spec)
    # If caller specified a directory (or trailing slash), append suggested_filename
    raw_s = str(action.get("save_as") or action.get("rel_path") or "")
    if (target.exists() and target.is_dir()) or raw_s.endswith("/"):
        fname = Path(suggested_filename or "download.bin").name
        target = download_resolver(str(target / fname))
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


async def _with_cdp_overlay_passthrough(page: Any, coro_fn: Callable[[], Any]) -> Any:
    """在 Chrome 真实指针/点击动作期间瞬时将内嵌流光护盾设为 pointer-events:none，点击完成后恢复防误触。"""
    try:
        await page.evaluate(
            "() => document.getElementById('__mcp_egolite_overlay__')?.shadowRoot?.getElementById('root')?.style.setProperty('pointer-events','none')"
        )
    except Exception:
        pass
    try:
        return await coro_fn()
    finally:
        try:
            await page.evaluate(
                "() => document.getElementById('__mcp_egolite_overlay__')?.shadowRoot?.getElementById('root')?.style.removeProperty('pointer-events')"
            )
        except Exception:
            pass


async def execute_cdp_smart_upload(
    backend: Any,
    page: Any,
    loc: Any,
    files: list[str],
    action: dict[str, Any],
) -> dict[str, Any]:
    """智能文件上传：若目标是 <input type='file'>（或唯一包含 file input），直接 set_input_files；
    若目标是普通按钮（如非 <input> 动态触发文件选择对话框的上传按钮）或显式 via_chooser=True，则自动拦截 FileChooser 注入文件。"""
    timeout_ms = max(1000, min(120_000, int(action.get("timeout_ms", 15_000))))
    via_chooser = bool(action.get("via_chooser", False))

    if not via_chooser:
        is_file_input = False
        try:
            tag_info = await loc.evaluate(
                """(el) => {
                  if (!el) return { direct: false, childCount: 0 };
                  if (el.tagName === 'INPUT' && String(el.type || '').toLowerCase() === 'file') {
                    return { direct: true, childCount: 0 };
                  }
                  const kids = el.querySelectorAll ? el.querySelectorAll('input[type="file"]') : [];
                  return { direct: false, childCount: kids.length };
                }"""
            )
            if isinstance(tag_info, dict):
                if tag_info.get("direct"):
                    is_file_input = True
                elif int(tag_info.get("childCount", 0)) == 1:
                    loc = loc.locator('input[type="file"]').first
                    is_file_input = True
        except Exception:
            is_file_input = False

        if is_file_input:
            backend._check_page_control(page)
            await loc.set_input_files(files, timeout=timeout_ms)
            return {"ok": True, "type": "upload", "mode": "direct_input", "files": files}

    backend._check_page_control(page)
    async with page.expect_file_chooser(timeout=timeout_ms) as fc_info:
        await _with_cdp_overlay_passthrough(page, lambda: loc.click(timeout=min(timeout_ms, 8000)))
    chooser = await fc_info.value
    await chooser.set_files(files)
    return {"ok": True, "type": "upload", "mode": "file_chooser", "files": files}


async def execute_cdp_download_click(
    backend: Any,
    page: Any,
    loc: Any | None,
    action: dict[str, Any],
    download_resolver: Callable[[str | dict[str, Any]], Path] | None,
) -> dict[str, Any]:
    """提前挂载 expect_download 并点击触发器（或执行 trigger_script），等待异步流（如异步渲染导出的媒体或归档文件）下载完毕后落盘。"""
    timeout_ms = max(2000, min(300_000, int(action.get("timeout_ms", 120_000))))
    backend._check_page_control(page)
    await backend._sync_inpage_shield(page, step_label="正在捕获下载流", auto_hook=True)

    async with page.expect_download(timeout=timeout_ms) as dl_info:
        if loc is not None:
            await _with_cdp_overlay_passthrough(page, lambda: loc.click(timeout=min(timeout_ms, 10_000)))
        elif action.get("trigger_script"):
            await page.evaluate(str(action["trigger_script"]))
        else:
            raise ValueError("download 动作需要提供 ref / selector 或 trigger_script 以触发下载")

    dl = await dl_info.value
    fail_reason = await dl.failure()
    if fail_reason:
        raise RuntimeError(f"浏览器下载失败：{fail_reason}")
    suggested = str(dl.suggested_filename or "download.bin")
    final_path = resolve_action_download_path(action, download_resolver, suggested_filename=suggested)
    await dl.save_as(str(final_path))
    sz = final_path.stat().st_size if final_path.is_file() else 0
    return {
        "ok": True,
        "type": "download",
        "path": str(final_path),
        "size": sz,
        "suggested_filename": suggested,
        "url": str(dl.url or ""),
    }


async def execute_cdp_extended_action_async(
    backend: Any,
    action: dict[str, Any],
    tab_id: str,
    session_id: str,
    ref_attr: str,
    download_resolver: Callable[[str | dict[str, Any]], Path] | None = None,
    pre_validated_uploads: list[str] | None = None,
) -> dict[str, Any]:
    """在 CDPPlaywrightBackend 事件循环内执行 v1.2.6 扩展动作。"""
    act = str(action.get("type") or ("script" if action.get("script") else "")).strip().lower()
    timeout_ms = max(200, min(300_000, int(action.get("timeout_ms", 30_000))))

    if act == "list_profiles":
        profs = list_chromium_profiles(channel_hint=backend.endpoint)
        return {
            "ok": True,
            "type": "list_profiles",
            "channel": backend.endpoint,
            "active_profile": backend.active_profile_name,
            "profiles": profs,
        }

    page = await backend._get_page(tab_id)
    if act != "hand_off":
        backend._check_page_control(page)

    if act == "hand_off":
        msg = str(action.get("message") or "请手动操作网页后点击「交还给 AI」")
        page._mcp_taken = True
        await backend._sync_inpage_shield(page, step_label=msg, auto_hook=True)
        wid_h = int(getattr(page, "_mcp_cg_window_id", 0) or 0)
        if wid_h > 0:
            backend._emit_shield_event("takeover_window", wid_h)
        return {"ok": True, "type": "hand_off", "message": msg, "url": page.url}

    if act == "reload":
        await page.reload(wait_until=str(action.get("wait_until", "domcontentloaded")), timeout=min(timeout_ms, 60_000))
        await backend._sync_inpage_shield(page, step_label="已刷新网页", auto_hook=True)
        return {"ok": True, "type": "reload", "url": page.url, "title": await page.title()}

    if act in ("wait", "wait_for_selector", "wait_for_text", "wait_for_url", "wait_for_function", "wait_for_load_state"):
        ref_num = str(action.get("ref") or "").strip().lstrip("@")
        raw_sel = str(action.get("selector") or "")
        if act == "wait_for_text" or action.get("text") or action.get("text_gone"):
            if action.get("text_gone"):
                t_gone = str(action["text_gone"])
                await page.get_by_text(t_gone, exact=bool(action.get("exact", False))).first.wait_for(
                    state="hidden", timeout=timeout_ms
                )
                return {"ok": True, "type": act, "waited_text_gone": t_gone}
            t_vis = str(action.get("text") or "")
            await page.get_by_text(t_vis, exact=bool(action.get("exact", False))).first.wait_for(
                state=str(action.get("state") or "visible"), timeout=timeout_ms
            )
            return {"ok": True, "type": act, "waited_text": t_vis}

        if act == "wait_for_url" or action.get("url_contains"):
            u_sub = str(action.get("url_contains") or action.get("url") or "")
            await page.wait_for_url(lambda u: u_sub in str(u), timeout=timeout_ms)
            return {"ok": True, "type": act, "url": page.url}

        if act == "wait_for_function" or action.get("js_predicate") or action.get("predicate"):
            pred = str(action.get("js_predicate") or action.get("predicate") or action.get("script") or "")
            await page.wait_for_function(pred, timeout=timeout_ms)
            return {"ok": True, "type": act, "predicate_matched": True}

        if act == "wait_for_load_state" or action.get("load_state"):
            st = str(action.get("load_state") or "load")
            await page.wait_for_load_state(st, timeout=timeout_ms)
            return {"ok": True, "type": act, "load_state": st}

        if raw_sel or ref_num:
            loc, _, _ = await resolve_playwright_universal_locator(page, raw_sel, ref_num=ref_num, ref_attr=ref_attr)
            st = str(action.get("state") or "visible")
            await loc.wait_for(state=st, timeout=timeout_ms)
            return {"ok": True, "type": act, "target": raw_sel or f"@{ref_num}", "state": st}

        ms_val = float(action.get("ms", float(action.get("seconds", 0.5)) * 1000.0))
        await asyncio.sleep(max(0.0, min(120.0, ms_val / 1000.0)))
        return {"ok": True, "type": act, "slept_ms": round(ms_val, 1)}

    if act in ("scroll", "wheel"):
        dx = float(action.get("dx", 0.0))
        dy = float(action.get("dy", action.get("amount", 520.0)))
        ref_num = str(action.get("ref") or "").strip().lstrip("@")
        raw_sel = str(action.get("selector") or "")
        if raw_sel or ref_num:
            loc, found, _ = await resolve_playwright_universal_locator(page, raw_sel, ref_num=ref_num, ref_attr=ref_attr)
            if found:
                if "dy" not in action and "dx" not in action and "amount" not in action:
                    await loc.scroll_into_view_if_needed(timeout=4000)
                    return {"ok": True, "type": act, "scrolled_into_view": raw_sel or f"@{ref_num}"}
                bb = await loc.bounding_box(timeout=1000)
                if bb:
                    await _with_cdp_overlay_passthrough(
                        page,
                        lambda: page.mouse.move(bb["x"] + bb["width"] * 0.5, bb["y"] + bb["height"] * 0.5),
                    )
        elif action.get("x") is not None and action.get("y") is not None:
            await _with_cdp_overlay_passthrough(page, lambda: page.mouse.move(float(action["x"]), float(action["y"])))
        await backend._sync_inpage_shield(page, step_label="正在滚动浏览内容", auto_hook=True)
        await _with_cdp_overlay_passthrough(page, lambda: page.mouse.wheel(dx, dy))
        return {"ok": True, "type": act, "dx": dx, "dy": dy}

    if act in ("hover", "dblclick", "focus"):
        ref_num = str(action.get("ref") or "").strip().lstrip("@")
        raw_sel = str(action.get("selector") or "")
        loc, found, _ = await resolve_playwright_universal_locator(page, raw_sel, ref_num=ref_num, ref_attr=ref_attr)
        if action.get("if_exists") and not found:
            return {"ok": True, "type": act, "skipped": True}
        if act == "hover":
            await _with_cdp_overlay_passthrough(page, lambda: loc.hover(timeout=min(timeout_ms, 8000)))
        elif act == "dblclick":
            await _with_cdp_overlay_passthrough(page, lambda: loc.dblclick(timeout=min(timeout_ms, 8000)))
        else:
            await loc.focus(timeout=min(timeout_ms, 8000))
        return {"ok": True, "type": act, "target": raw_sel or f"@{ref_num}"}

    if act == "drag_and_drop":
        src_ref = str(action.get("ref") or action.get("source_ref") or "").strip().lstrip("@")
        src_sel = str(action.get("selector") or action.get("source") or "")
        dst_ref = str(action.get("target_ref") or "").strip().lstrip("@")
        dst_sel = str(action.get("target") or action.get("target_selector") or "")
        src_loc, _, _ = await resolve_playwright_universal_locator(page, src_sel, ref_num=src_ref, ref_attr=ref_attr)
        dst_loc, _, _ = await resolve_playwright_universal_locator(page, dst_sel, ref_num=dst_ref, ref_attr=ref_attr)
        await _with_cdp_overlay_passthrough(page, lambda: src_loc.drag_to(dst_loc, timeout=min(timeout_ms, 12_000)))
        return {"ok": True, "type": act}

    if act == "paste":
        txt_v = str(action.get("text") or "")
        ref_num = str(action.get("ref") or "").strip().lstrip("@")
        raw_sel = str(action.get("selector") or "")
        if raw_sel or ref_num:
            loc, _, _ = await resolve_playwright_universal_locator(page, raw_sel, ref_num=ref_num, ref_attr=ref_attr)
            await _with_cdp_overlay_passthrough(page, lambda: loc.click(timeout=min(timeout_ms, 5000)))
        await backend._sync_inpage_shield(page, step_label="正在填入文本", auto_hook=True)
        await page.keyboard.insert_text(txt_v)
        if action.get("submit"):
            await page.keyboard.press("Enter")
        return {"ok": True, "type": "paste", "length": len(txt_v)}

    if act == "download":
        ref_num = str(action.get("ref") or "").strip().lstrip("@")
        raw_sel = str(action.get("selector") or "")
        loc = None
        if raw_sel or ref_num:
            loc, _, _ = await resolve_playwright_universal_locator(page, raw_sel, ref_num=ref_num, ref_attr=ref_attr)
        return await execute_cdp_download_click(backend, page, loc, action, download_resolver)

    if act == "download_url":
        dl_url = str(action.get("url") or "").strip()
        if not dl_url:
            raise ValueError("download_url 需要提供 url")
        guess_name = Path(dl_url.split("?", 1)[0]).name or "download.bin"
        final_path = resolve_action_download_path(action, download_resolver, suggested_filename=guess_name)
        b64_res = await page.evaluate(
            """async ({ u, tms }) => {
              const ctrl = new AbortController();
              const tid = setTimeout(() => ctrl.abort(), tms);
              try {
                const r = await fetch(u, { credentials: 'include', signal: ctrl.signal });
                if (!r.ok) return { ok: false, status: r.status, statusText: r.statusText };
                const buf = new Uint8Array(await r.arrayBuffer());
                let bin = '';
                const chunk = 0x8000;
                for (let i = 0; i < buf.length; i += chunk) {
                  bin += String.fromCharCode.apply(null, buf.subarray(i, i + chunk));
                }
                return { ok: true, status: r.status, b64: btoa(bin), size: buf.length };
              } finally {
                clearTimeout(tid);
              }
            }""",
            {"u": dl_url, "tms": timeout_ms},
        )
        if not isinstance(b64_res, dict) or not b64_res.get("ok"):
            raise RuntimeError(f"download_url 请求失败：{b64_res}")
        raw_bytes = base64.b64decode(str(b64_res.get("b64") or ""))
        final_path.write_bytes(raw_bytes)
        return {"ok": True, "type": "download_url", "path": str(final_path), "size": len(raw_bytes), "url": dl_url}

    if act in ("page_script", "cli_script", "flow_script", "script", "ego_script"):
        code = str(action.get("script") or "")
        save_p = (
            str(resolve_action_download_path(action, download_resolver))
            if (download_resolver and (action.get("save_as") or action.get("rel_path")))
            else ""
        )
        res = await page.evaluate(
            """async ({ code, savePath, files, arg }) => {
              const fn = new Function('ctx', 'return (async () => { ' + code + '\\n})();');
              return await fn({ savePath, files, arg });
            }""",
            {"code": code, "savePath": save_p, "files": pre_validated_uploads or [], "arg": action.get("arg")},
        )
        return {"ok": True, "type": act, "result": res, "url": page.url}

    raise ValueError(f"未知扩展浏览器动作：{act!r}")


def build_ego_batch_script_js(
    *,
    space_expr: str,
    fallback_space_name: str,
    profile_query: str,
    cur_label: str,
    prepared_actions: list[dict[str, Any]],
    include_snapshot: bool,
    snap_js: str,
    list_tabs: bool,
    find_deep_src: str,
    json_start: str,
    json_end: str,
) -> str:
    """编译单次 `ego-browser nodejs` 多步流水线批处理 ESM 脚本（1 次进程完成空间/Profile 绑定 + 多步交互 + 异步下载保存 + 可选预取快照）。"""
    bootstrap = build_ego_space_bootstrap_js(
        space_expr=space_expr,
        profile_query=profile_query,
        fallback_space_name=fallback_space_name,
    )
    return f"""
    const fs = await import("node:fs");
    {bootstrap}
    const ACTIONS = {json.dumps(prepared_actions, ensure_ascii=False)};
    const FIND_DEEP_SRC = {json.dumps(find_deep_src)};
    const INCLUDE_SNAP = {json.dumps(bool(include_snapshot))};
    const SNAP_CODE = {json.dumps(snap_js)};
    const LIST_TABS = {json.dumps(bool(list_tabs))};

    if (ACTIONS.length === 1 && ACTIONS[0].act === 'list_profiles') {{
      const allProfs = await profiles();
      const allSpaces = await listTaskSpaces();
      console.log({json.dumps(json_start)} + JSON.stringify({{
        results: [{{ ok: true, type: 'list_profiles', profiles: allProfs, spaces: allSpaces }}]
      }}) + {json.dumps(json_end)});
      process.exit(0);
    }}

    const {{ task, matchedProfile }} = await __openManagedTaskSpace();
    let pages = await task.pages();
    if (pages.length === 0) {{
      const tabs0 = await task.tabs();
      const candT = tabs0.find(x => x.active) || tabs0[0];
      if (candT && !candT.label) {{
        try {{ await task.adopt(candT.page); }} catch (e) {{}}
        pages = await task.pages();
      }}
    }}
    let curLbl = {json.dumps(cur_label)};
    let page = (curLbl && pages.find(p => p.label === curLbl)) || pages[pages.length - 1] || null;

    function isBlankUrl(u) {{
      const s = String(u || '').trim().toLowerCase();
      return !s || s === 'about:blank' || s.startsWith('chrome://newtab') || s.startsWith('ego://');
    }}

    function ensurePlaywrightLocatorShim(pg) {{
      if (!pg || typeof pg.locator === "function") return pg;
      function makeLoc(rawSel, nthIdx) {{
        const egoSel = (rawSel.startsWith("loc=") || rawSel.startsWith("@")) ? rawSel : ("loc=css:" + rawSel);
        const idx = (typeof nthIdx === "number") ? nthIdx : 0;
        async function evalOnEl(fnBody, argVal) {{
          return await pg.evaluate((arg) => {{
            const s = arg.s; const i = arg.i; const mode = arg.mode; const val = arg.val;
            let nodes = [];
            if (s.startsWith("loc=text:")) {{
              const q = s.slice(9).toLowerCase();
              nodes = Array.from(document.querySelectorAll("*")).filter(e => (e.textContent || "").toLowerCase().includes(q));
            }} else {{
              const css = s.startsWith("loc=css:") ? s.slice(8) : s;
              try {{ nodes = Array.from(document.querySelectorAll(css)); }} catch (e) {{ nodes = []; }}
            }}
            if (mode === "count") return nodes.length;
            const el = nodes[i] || null;
            if (!el) return mode === "isVisible" ? false : null;
            if (mode === "textContent") return el.textContent;
            if (mode === "innerText") return el.innerText || el.textContent || "";
            if (mode === "innerHTML") return el.innerHTML;
            if (mode === "inputValue") return el.value !== undefined ? String(el.value) : "";
            if (mode === "getAttribute") return el.getAttribute(String(val || ""));
            if (mode === "isVisible") {{
              const r = el.getBoundingClientRect();
              return r.width > 0 && r.height > 0;
            }}
            return true;
          }}, {{ s: egoSel, i: idx, mode: fnBody, val: argVal }});
        }}
        return {{
          first() {{ return makeLoc(rawSel, 0); }},
          nth(k) {{ return makeLoc(rawSel, Number(k) || 0); }},
          async click(opts) {{ return await pg.click(egoSel, Object.assign({{ label: "点击元素" }}, opts || {{}})); }},
          async dblclick(opts) {{ return await pg.dblclick(egoSel, Object.assign({{ label: "双击元素" }}, opts || {{}})); }},
          async hover(opts) {{ return await pg.hover(egoSel, Object.assign({{ label: "悬停元素" }}, opts || {{}})); }},
          async fill(v) {{ return await pg.fill(egoSel, String(v ?? "")); }},
          async press(k) {{ return await pg.press(egoSel, String(k || "Enter")); }},
          async setInputFiles(f) {{ return await pg.setInputFiles(egoSel, f); }},
          async waitFor(opts) {{ return await pg.waitFor(egoSel, opts || {{}}); }},
          async textContent() {{ return await evalOnEl("textContent"); }},
          async innerText() {{ return await evalOnEl("innerText"); }},
          async innerHTML() {{ return await evalOnEl("innerHTML"); }},
          async inputValue() {{ return await evalOnEl("inputValue"); }},
          async getAttribute(name) {{ return await evalOnEl("getAttribute", name); }},
          async count() {{ return await evalOnEl("count"); }},
          async isVisible() {{ return await evalOnEl("isVisible"); }},
        }};
      }}
      try {{ pg.locator = (sel) => makeLoc(String(sel || ""), 0); if (typeof pg.locator === "function") return pg; }} catch (e) {{}}
      return new Proxy(pg, {{ get(t, p) {{ if (p === "locator") return (sel) => makeLoc(String(sel || ""), 0); const v = Reflect.get(t, p, t); return typeof v === "function" ? v.bind(t) : v; }} }});
    }}

    async function deepDomAction(pg, cssSel, mode, val) {{
      if (!cssSel) return false;
      return await pg.evaluate(({{ fnSrc, s, m, v }}) => {{
        const findDeep = (0, eval)('(' + fnSrc + ')');
        const el = findDeep(s, document, 0);
        if (!el || !el.isConnected) return false;
        if (typeof el.scrollIntoView === 'function') el.scrollIntoView({{ block: 'center', inline: 'center' }});
        if (m === 'click') {{ el.click(); return true; }}
        if (m === 'fill') {{
          el.focus();
          el.value = v;
          el.dispatchEvent(new Event('input', {{ bubbles: true }}));
          el.dispatchEvent(new Event('change', {{ bubbles: true }}));
          return true;
        }}
        return false;
      }}, {{ fnSrc: FIND_DEEP_SRC, s: cssSel, m: mode, v: val || '' }});
    }}

    function matchRehydratedJs(expectedMeta, freshEls) {{
      if (!expectedMeta || !Array.isArray(freshEls) || freshEls.length === 0) return null;
      const expHref = String(expectedMeta.href || '').trim();
      const expTag = String(expectedMeta.tag || '').trim().toLowerCase();
      const expRole = String(expectedMeta.role || '').trim().toLowerCase();
      const expLbl = String(expectedMeta.label || '').trim();
      const expScope = String(expectedMeta.scope || '').trim();
      if (expHref) {{
        const hrefHits = freshEls.filter(el => String(el.href || '').trim() === expHref);
        if (hrefHits.length === 1 && hrefHits[0].ref) return String(hrefHits[0].ref).replace(/^@/, '');
      }}
      if (expLbl) {{
        const tagHits = freshEls.filter(el =>
          String(el.label || '').trim() === expLbl &&
          (!expTag || String(el.tag || '').trim().toLowerCase() === expTag || String(el.role || '').trim().toLowerCase() === expRole)
        );
        if (tagHits.length === 1 && tagHits[0].ref) return String(tagHits[0].ref).replace(/^@/, '');
        if (tagHits.length > 1 && expScope) {{
          const scoped = tagHits.filter(el => String(el.scope || '').trim() === expScope);
          if (scoped.length === 1 && scoped[0].ref) return String(scoped[0].ref).replace(/^@/, '');
        }}
      }}
      return null;
    }}

    const results = [];
    let latestFreshElements = null;
    let spaceFinished = false;

    for (let i = 0; i < ACTIONS.length; i++) {{
      const A = ACTIONS[i];
      try {{
        let res = {{ ok: true, type: A.act }};
        if (A.act === 'new_tab') {{
          if (pages.length === 1 && !curLbl && isBlankUrl(await pages[0].url())) page = pages[0];
          else page = await task.newPage();
          curLbl = page.label;
          if (A.url && A.url !== 'about:blank') await page.goto(A.url);
          res.url = await page.url(); res.title = await page.title();
        }} else if (A.act === 'goto' || A.act === 'navigate') {{
          if (!page) {{ page = await task.newPage(); curLbl = page.label; }}
          await page.goto(A.url);
          res.url = await page.url(); res.title = await page.title();
        }} else if (A.act === 'reload') {{
          if (!page) throw new Error('当前无活动标签页');
          await page.reload();
          res.url = await page.url(); res.title = await page.title();
        }} else if (A.act === 'switch_tab') {{
          const q = String(A.query || '').toLowerCase();
          for (const ut of await task.tabs()) {{
            if (!ut.label && ((ut.url || '').toLowerCase().includes(q) || (ut.title || '').toLowerCase().includes(q))) {{
              try {{ await task.adopt(ut.page); }} catch (e) {{}}
            }}
          }}
          pages = await task.pages();
          let hit = null;
          if (/^\\d+$/.test(q) && Number(q) < pages.length) hit = pages[Number(q)];
          for (const p of pages) {{
            if (hit) break;
            const u = (await p.url() || '').toLowerCase();
            const t = (await p.title() || '').toLowerCase();
            if (p.label.toLowerCase() === q || u.includes(q) || t.includes(q)) hit = p;
          }}
          if (!hit) throw new Error('Ego Lite 未找到匹配标签页：' + A.query);
          page = hit; curLbl = page.label;
          res.url = await page.url(); res.title = await page.title();
        }} else if (A.act === 'adopt_tab') {{
          const tabsNow = await task.tabs();
          const targetT = tabsNow.find(t => !t.label && t.active) || tabsNow.find(t => !t.label);
          if (targetT) {{ page = await task.adopt(targetT.page); curLbl = page.label; }}
          else if (!page) {{ pages = await task.pages(); page = pages[0] || null; }}
          res.page_label = page ? page.label : '';
          res.url = page ? await page.url() : '';
        }} else if (A.act === 'close_tab') {{
          if (page) await page.close();
          pages = await task.pages();
          page = pages[pages.length - 1] || null;
          curLbl = page ? page.label : '';
        }} else if (A.act === 'hand_off') {{
          await task.handOff();
          res.handed_off = true;
          results.push(res);
          break;
        }} else if (A.act === 'finish_space') {{
          const keepArr = Array.isArray(A.keep) ? A.keep : (A.keep === true && page ? [page.label] : []);
          await task.finish({{ keep: keepArr }});
          spaceFinished = true;
          res.finished = true;
          results.push(res);
          break;
        }} else if (A.act === 'eval') {{
          if (!page) page = (await task.pages())[0] || await task.newPage();
          res.result = await page.evaluate((code) => (0, eval)(code), A.script);
        }} else if (A.act === 'script' || A.act === 'page_script' || A.act === 'cli_script' || A.act === 'ego_script' || A.act === 'flow_script') {{
          if (!page) page = (await task.pages())[0] || await task.newPage();
          const AsyncFn = Object.getPrototypeOf(async function(){{}}).constructor;
          const runner = new AsyncFn('task', 'page', 'SAVE_PATH', 'UPLOAD_FILES', 'fs', A.script);
          res.result = await runner(task, ensurePlaywrightLocatorShim(page), A.savePath || '', A.files || [], fs);
          pages = await task.pages();
          if ((!page || !pages.find(p => p.label === page.label)) && pages.length > 0) page = pages[pages.length - 1];
          res.url = page ? await page.url() : '';
        }} else if (A.act === 'wait' || A.act === 'wait_ms' || A.act === 'wait_for_selector' || A.act === 'wait_for_text' || A.act === 'wait_for_url' || A.act === 'wait_for_function' || A.act === 'wait_for_load_state') {{
          if (!page) page = (await task.pages())[0] || await task.newPage();
          const tms = A.timeoutMs || 30000;
          if (A.textGone) {{
            await page.waitForSelector('text=' + A.textGone, {{ state: 'hidden', timeout: tms }});
            res.waited_text_gone = A.textGone;
          }} else if (A.waitText) {{
            await page.waitForSelector('text=' + A.waitText, {{ state: A.state || 'visible', timeout: tms }});
            res.waited_text = A.waitText;
          }} else if (A.urlContains) {{
            await page.waitForURL((u) => String(u).includes(A.urlContains), {{ timeout: tms }});
            res.url = await page.url();
          }} else if (A.jsPredicate) {{
            await page.waitForFunction((code) => Boolean((0, eval)(code)), A.jsPredicate, {{ timeout: tms }});
            res.predicate_matched = true;
          }} else if (A.loadState) {{
            await page.waitForLoadState(A.loadState, {{ timeout: tms }});
          }} else if (A.egoLoc) {{
            await page.waitForSelector(A.egoLoc, {{ state: A.state || 'visible', timeout: tms }});
          }} else {{
            await page.waitForTimeout(Math.max(0, Math.min(180000, A.ms || 500)));
          }}
        }} else if (A.act === 'download_url') {{
          if (!page) page = (await task.pages())[0] || await task.newPage();
          await page.fetch(A.url, {{ saveAs: A.savePath, timeout: A.timeoutMs || 120000 }});
          const st = fs.existsSync(A.savePath) ? fs.statSync(A.savePath).size : 0;
          res.path = A.savePath; res.size = st; res.url = A.url;
        }} else {{
          if (!page) page = (await task.pages())[0] || await task.newPage();
          const labelsBefore = new Set((await task.pages()).map(p => p.label));
          let activeCss = A.cssSel;
          let targetLoc = A.egoLoc;

          if (activeCss && A.refNum && A.snapCode) {{
            let existsNow = false;
            try {{
              existsNow = await page.evaluate(({{ fnSrc, s }}) => {{
                const findDeep = (0, eval)('(' + fnSrc + ')');
                const hit = findDeep(s, document, 0);
                return Boolean(hit && hit.isConnected);
              }}, {{ fnSrc: FIND_DEEP_SRC, s: activeCss }});
            }} catch (e) {{ existsNow = false; }}
            if (!existsNow) {{
              try {{
                const fresh = await page.evaluate((code) => (0, eval)(code), A.snapCode);
                const freshEls = (fresh && Array.isArray(fresh.elements)) ? fresh.elements : [];
                latestFreshElements = freshEls;
                const remapped = matchRehydratedJs(A.expectedMeta, freshEls);
                if (remapped) {{
                  activeCss = '[' + A.refAttr + '="' + remapped + '"]';
                  targetLoc = 'loc=css:' + activeCss;
                  res.rehydrated_recovered = true;
                  res.remapped_ref = '@' + remapped;
                }} else if (A.ifExists) {{
                  res.skipped = true;
                }} else {{
                  throw new Error('页面 SPA 重绘导致旧引用 @' + A.refNum + ' 已变更，请使用最新快照编号重试');
                }}
              }} catch (reErr) {{
                if (A.ifExists) res.skipped = true; else throw reErr;
              }}
            }}
          }}

          if (!res.skipped) {{
            if (A.act === 'download' || (A.act === 'click' && A.savePath)) {{
              const dlP = page.waitForEvent('download', {{ timeout: A.timeoutMs || 120000 }});
              if (targetLoc) await page.click(targetLoc, {{ label: '触发下载' }});
              else if (A.triggerScript) await page.evaluate((code) => (0, eval)(code), A.triggerScript);
              else throw new Error('download 需提供 ref / selector 或 trigger_script');
              const dl = await dlP;
              const sug = dl.suggestedFilename() || 'download.bin';
              let outPath = A.savePath;
              if (outPath.endsWith('/')) outPath = outPath + sug;
              await dl.saveAs(outPath);
              const sz = fs.existsSync(outPath) ? fs.statSync(outPath).size : 0;
              res.type = 'download'; res.path = outPath; res.size = sz; res.suggested_filename = sug; res.url = dl.url();
            }} else if (A.act === 'upload' || A.act === 'set_files') {{
              let usedDirect = false;
              if (!A.viaChooser && activeCss) {{
                try {{
                  const isInput = await page.evaluate((s) => {{
                    const el = document.querySelector(s);
                    return Boolean(el && ((el.tagName === 'INPUT' && el.type === 'file') || el.querySelector('input[type="file"]')));
                  }}, activeCss);
                  if (isInput) {{
                    await page.setInputFiles(targetLoc, A.files);
                    usedDirect = true; res.mode = 'direct_input';
                  }}
                }} catch (e) {{ usedDirect = false; }}
              }}
              if (!usedDirect) {{
                if (!A.viaChooser && targetLoc && !activeCss) {{
                  try {{ await page.setInputFiles(targetLoc, A.files); usedDirect = true; res.mode = 'direct_input'; }}
                  catch (e) {{ usedDirect = false; }}
                }}
                if (!usedDirect) {{
                  const fcP = page.waitForFileChooser({{ timeout: A.timeoutMs || 15000 }});
                  await page.click(targetLoc, {{ label: '选择上传文件' }});
                  const chooser = await fcP;
                  await chooser.setFiles(A.files.length === 1 ? A.files[0] : A.files);
                  res.mode = 'file_chooser';
                }}
              }}
              res.files = A.files;
            }} else if (A.act === 'click') {{
              try {{ await page.click(targetLoc, {{ label: '点击元素' }}); }}
              catch (e1) {{
                const okDeep = await deepDomAction(page, activeCss, 'click', '');
                if (okDeep) res.shadow_dom_fallback = true;
                else if (A.ifExists) res.skipped = true;
                else throw e1;
              }}
            }} else if (A.act === 'dblclick') {{
              await page.dblclick(targetLoc, {{ label: '双击元素' }});
            }} else if (A.act === 'hover') {{
              await page.hover(targetLoc, {{ label: '悬停元素' }});
            }} else if (A.act === 'focus') {{
              await page.focus(targetLoc);
            }} else if (A.act === 'drag_and_drop') {{
              await page.dragAndDrop(targetLoc, A.targetEgoLoc, {{ label: '拖拽元素' }});
            }} else if (A.act === 'scroll' || A.act === 'wheel') {{
              if (A.x !== null && A.y !== null) await page.mouse.move(A.x, A.y, {{ label: '移动至滚动区' }});
              await page.mouse.wheel(A.dx || 0, A.dy || 520, {{ label: '滚动页面' }});
            }} else if (A.act === 'fill' || A.act === 'type') {{
              try {{ await page.fill(targetLoc, A.text); }}
              catch (e1) {{
                const okDeep = await deepDomAction(page, activeCss, 'fill', A.text);
                if (!okDeep) throw e1;
                res.shadow_dom_fallback = true;
              }}
              if (A.submit) await page.keyboard.press('Enter');
            }} else if (A.act === 'paste') {{
              if (targetLoc) await page.click(targetLoc, {{ label: '聚焦输入框' }});
              await page.keyboard.paste(A.text);
              if (A.submit) await page.keyboard.press('Enter');
            }} else if (A.act === 'select') {{
              await page.selectOption(targetLoc, A.value);
            }} else if (A.act === 'press') {{
              if (targetLoc) await page.press(targetLoc, A.key);
              else await page.keyboard.press(A.key);
            }} else {{
              throw new Error('Ego Lite 不支持的动作类型：' + A.act);
            }}

            await page.waitForTimeout(100);
            for (const ut of await task.tabs()) {{
              if (!ut.label && ut.openedBy !== 'unknown') {{ try {{ await task.adopt(ut.page); }} catch (e) {{}} }}
            }}
            const pagesAfter = await task.pages();
            const addedP = pagesAfter.filter(p => !labelsBefore.has(p.label));
            if (addedP.length > 0) {{ page = addedP[addedP.length - 1]; curLbl = page.label; res.followed_new_tab = true; }}
            res.url = await page.url(); res.title = await page.title();
          }}
        }}
        results.push(res);
      }} catch (err) {{
        results.push({{ ok: false, type: A.act, error: String(err && err.message ? err.message : err) }});
        if (A.stopOnError !== false) break;
      }}
    }}

    let snapshotOut = null;
    if (!spaceFinished && INCLUDE_SNAP && page && SNAP_CODE) {{
      try {{
        const domData = await page.evaluate((code) => (0, eval)(code), SNAP_CODE);
        const rawTabs = LIST_TABS ? await task.tabs() : [];
        snapshotOut = Object.assign({{}}, domData || {{}}, {{
          backend: 'ego',
          space_id: task.spaceId,
          profile_id: matchedProfile ? matchedProfile.id : undefined,
          profile_name: matchedProfile ? matchedProfile.name : undefined,
          page_label: page.label,
          url: (domData && domData.url) || await page.url(),
          title: (domData && domData.title) || await page.title(),
          open_tabs: LIST_TABS ? rawTabs.map((t, idx) => ({{
            index: idx, label: t.label || '', title: t.title || '', url: t.url || '', active: Boolean(t.active), ai_managed: t.openedBy !== 'unknown'
          }})) : undefined,
        }});
      }} catch (e) {{}}
    }}

    console.log({json.dumps(json_start)} + JSON.stringify({{
      space_id: spaceFinished ? null : task.spaceId,
      profile_id: matchedProfile ? matchedProfile.id : null,
      profile_name: matchedProfile ? matchedProfile.name : null,
      page_label: (!spaceFinished && page) ? page.label : '',
      page_title: (!spaceFinished && page) ? (await page.title().catch(() => '')) : '',
      fresh_elements: latestFreshElements,
      results,
      snapshot: snapshotOut,
    }}) + {json.dumps(json_end)});
    """
