"""Regression tests for v1.2.5:
1. True Physical In-Window Embedding for Browser Windows (`0.00ms` absolute zero drag lag):
   - `_use_native_browser_overlay_panel()` defaults to `False` (unless `MCP_BROWSER_NATIVE_OVERLAY=1`), enabling `in_page_shield=True` so external `NonKeyOverlayPanel` (`shield_win` / `bar_win`) never chases Chrome windows across the desktop;
   - `_EGOLITE_INPAGE_SHIELD_SYNC_JS` renders all 3 Apple Intelligence liquid-glass aura tiers (`ai_active` boosted dual counter-rotating `0..104px` + `0..44px` + `2.85px` pearl rim, `takeover` baseline `0..44px` + `2.0px` rim with 100% mouse/keyboard passthrough, `leaving` smooth fade-out & capsule contraction receipt `已交还控制` / `已终止任务`) directly inside Chrome's own Shadow DOM (`#__mcp_egolite_overlay__`);
   - Double-Escape (`<= 720ms`) inside the tab triggers temporary takeover; `domcontentloaded` navigation re-mounts the embedded aura seamlessly; `CDPPlaywrightBackend.set_takeover_state()` synchronizes `⌃⌥Space` and menu-bar toggles without unmounting the aura;
   - Scoped multi-tab takeover isolation (`wid_hint == 0` stays tab-local, `wid_hint > 0` syncs HUD/Presence).
2. Zero-Redraw Native Window Drag Fast-Path for Non-Browser macOS Windows (`hud.py` + `hud_worker.py`):
   - `classify_window_bounds_delta(prev, new)` distinguishes `'unchanged'`, `'translate_only'`, and `'resize'`;
   - `compute_optimal_hud_tick_interval_sec(..., window_dragging=True)` boosts tick frequency to `120Hz` (`1/120s`) during window movement;
   - `hud_worker.py` binds optional `SkyLight` WindowServer movement group APIs (`SLSAddWindowToWindowMovementGroup` / `SLSRemoveWindowFromWindowMovementGroup`), `O(1)` single-window Quartz bounds lookup, and `NSEventMaskLeftMouseDragged` global HID monitor (`setFrameOrigin_` without redundant `display=True` CPU redraws).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess

def _find_node_cmd_and_env():
    import os as _os, shutil as _shutil, glob as _glob
    env = dict(_os.environ)
    for cand in (_shutil.which("node"), "/opt/homebrew/bin/node", "/usr/local/bin/node", "/usr/bin/node"):
        if cand and Path(cand).is_file():
            return cand, env
    ego_nodes = sorted(_glob.glob("/Applications/ego lite.app/Contents/Frameworks/ego Framework.framework/Versions/*/Helpers/ego Helper (Node).app/Contents/MacOS/ego Helper (Node)"))
    if ego_nodes:
        env["ELECTRON_RUN_AS_NODE"] = "1"
        return ego_nodes[-1], env
    raise RuntimeError("No Node.js runtime found")

from pathlib import Path
from unittest.mock import patch

from mac_hybrid_mcp.browser import (
    _EGOLITE_INPAGE_SHIELD_SYNC_JS,
    CDPPlaywrightBackend,
)
from mac_hybrid_mcp.config import AppConfig
from mac_hybrid_mcp.macos.engine import MacGUIEngine
from mac_hybrid_mcp.macos.hud import (
    HudController,
    classify_window_bounds_delta,
    compute_optimal_hud_tick_interval_sec,
)
from mac_hybrid_mcp.security import SecurityGateway
from mac_hybrid_mcp.server import RuntimeContainer, _use_native_browser_overlay_panel


def test_browser_defaults_to_true_in_window_embedded_aura(tmp_path: Path) -> None:
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("MCP_BROWSER_NATIVE_OVERLAY", None)
        assert _use_native_browser_overlay_panel() is False

    with patch.dict(os.environ, {"MCP_BROWSER_NATIVE_OVERLAY": "1"}, clear=False):
        assert _use_native_browser_overlay_panel() is True

    cfg = AppConfig(
        tmp_path,
        tmp_path / ".env",
        tmp_path / "oauth",
        tmp_path / "macros",
        tmp_path / "audit",
        workspace_dir=tmp_path / "ws",
    )
    with (
        patch.dict(os.environ, {}, clear=False),
        patch.object(MacGUIEngine, "warmup_frameworks"),
        patch.object(HudController, "_send_worker_frame_locked"),
    ):
        os.environ.pop("MCP_BROWSER_NATIVE_OVERLAY", None)
        rt = RuntimeContainer(cfg)
        try:
            assert rt.browser._cdp.use_native_window_shield is False

            # Locking a Chrome window in embedded mode sets in_page_shield=True on the locked entry
            entry = rt.hud.lock_window(
                777,
                7770,
                "Google Chrome",
                (120.0, 60.0, 1280.0, 820.0),
                step_label="正在检索网页公开资料",
                presence=rt.presence,
                in_page_shield=not rt.browser._cdp.use_native_window_shield,
                session_id="job_test_embed",
            )
            assert entry["window_id"] == 777
            assert entry["in_page_shield"] is True

            # Toggling takeover via HUD/Presence/Server syncs CDP embedded aura state instead of dismissing shields
            synced_states: list[tuple[bool, int | None]] = []
            with patch.object(
                rt.browser._cdp,
                "set_takeover_state",
                side_effect=lambda tk, window_id=None: synced_states.append((bool(tk), window_id)),
            ):
                rt.hud.handle_worker_event("takeover_window", window_id=777)
                rt.hud.handle_worker_event("release_takeover", window_id=777)
            assert synced_states == [(True, 777), (False, 777)]
        finally:
            rt.hud.shutdown()


def test_inpage_embedded_aura_shadow_dom_3tier_transitions_in_nodejs() -> None:
    """Execute the exact `_EGOLITE_INPAGE_SHIELD_SYNC_JS` inside Node.js with a minimal Shadow DOM mock
    to verify 3-tier liquid-glass aura layers, blocked-click nudge, double-Escape takeover, and graceful shrink exit."""
    harness_js = r"""
const syncFn = %s;

class MockClassList {
  constructor(el) { this.el = el; this.set = new Set(); }
  add(...names) { names.forEach(n => { if (n) this.set.add(n); }); }
  remove(...names) { names.forEach(n => this.set.delete(n)); }
  toggle(name, force) {
    if (force === undefined) {
      if (this.set.has(name)) { this.set.delete(name); return false; }
      this.set.add(name); return true;
    }
    if (force) this.set.add(name); else this.set.delete(name);
    return !!force;
  }
  contains(name) { return this.set.has(name); }
}

class MockElement {
  constructor(tag) {
    this.tagName = String(tag || 'div').toUpperCase();
    this.id = '';
    this.className = '';
    this.dataset = {};
    this.disabled = false;
    this.lang = 'zh';
    this.style = { cssText: '', setProperty(k, v) { this[k] = v; }, removeProperty(k) { delete this[k]; } };
    this.classList = new MockClassList(this);
    this.children = [];
    this.parentNode = null;
    this.listeners = {};
    this._innerHTML = '';
    this.textContent = '';
    this.shadowRoot = null;
  }
  set innerHTML(val) {
    this._innerHTML = String(val || '');
    this._byId = {};
    this._byClass = {};
    const idRe = /id="([^"]+)"/g;
    let m;
    while ((m = idRe.exec(this._innerHTML)) !== null) {
      const child = new MockElement('div');
      child.id = m[1];
      this._byId[m[1]] = child;
    }
    const clsRe = /class="([^"]+)"/g;
    while ((m = clsRe.exec(this._innerHTML)) !== null) {
      for (const token of m[1].split(/\s+/)) {
        if (token && !this._byClass[token]) {
          const child = new MockElement('span');
          child.className = token;
          this._byClass[token] = child;
        }
      }
    }
  }
  get innerHTML() { return this._innerHTML; }
  appendChild(ch) { ch.parentNode = this; this.children.push(ch); return ch; }
  remove() {
    if (this.parentNode) {
      this.parentNode.children = this.parentNode.children.filter(c => c !== this);
      this.parentNode = null;
    }
  }
  attachShadow() {
    this.shadowRoot = new MockElement('shadow-root');
    return this.shadowRoot;
  }
  getElementById(id) {
    if (this.id === id) return this;
    if (this._byId && this._byId[id]) return this._byId[id];
    for (const c of this.children) {
      const hit = c.getElementById && c.getElementById(id);
      if (hit) return hit;
    }
    return null;
  }
  querySelector(sel) {
    if (sel.startsWith('#')) return this.getElementById(sel.slice(1));
    if (sel.startsWith('.') && this._byClass && this._byClass[sel.slice(1)]) {
      return this._byClass[sel.slice(1)];
    }
    return new MockElement('span');
  }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  removeEventListener(type, fn) {
    if (!this.listeners[type]) return;
    this.listeners[type] = this.listeners[type].filter(f => f !== fn);
  }
  dispatchEvent(ev) {
    const arr = (this.listeners[ev.type] || []).slice();
    for (const fn of arr) fn(ev);
  }
  click() {
    this.dispatchEvent({ type: 'click', stopPropagation(){}, preventDefault(){}, target: this });
  }
  setAttribute(k, v) { this[k] = v; }
  hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this, k); }
}

const docEl = new MockElement('html');
const winListeners = {};
const calls = [];
let timers = [];
let nextTimerId = 1;

globalThis.matchMedia = () => ({ matches: false });
globalThis.MutationObserver = class { observe(){} disconnect(){} };
globalThis.window = {
  innerWidth: 1280,
  innerHeight: 820,
  __mcpShieldBridge: (act) => calls.push(act),
  addEventListener(type, fn) { (winListeners[type] = winListeners[type] || []).push(fn); },
  removeEventListener(type, fn) {
    if (!winListeners[type]) return;
    winListeners[type] = winListeners[type].filter(f => f !== fn);
  },
  dispatchKey(key) {
    const ev = {
      type: 'keydown',
      key,
      repeat: false,
      preventDefault() { this.prevented = true; },
      stopPropagation() { this.stopped = true; },
    };
    for (const fn of (winListeners['keydown'] || []).slice()) fn(ev);
    return ev;
  }
};
globalThis.document = {
  title: 'Example Docs - Search',
  documentElement: docEl,
  createElement: (tag) => new MockElement(tag),
  getElementById: (id) => docEl.getElementById(id),
};
globalThis.requestAnimationFrame = (fn) => { fn(); return 1; };
globalThis.setTimeout = (fn, ms) => { const id = nextTimerId++; timers.push({ id, fn, ms }); return id; };
globalThis.clearTimeout = (id) => { timers = timers.filter(t => t.id !== id); };

// 1) Mount Tier 2 (AI Active)
const r1 = syncFn({ stepLabel: '正在读取网页搜索结果', takeover: false, leaseMs: 45000 });
const host = document.getElementById('__mcp_egolite_overlay__');
if (!host || !host.shadowRoot) {
  throw new Error('Overlay host not mounted: ' + JSON.stringify(r1));
}
const rootEl = host.shadowRoot.getElementById('root');
const styleHtml = host.shadowRoot.innerHTML;
if (!styleHtml.includes('aura-deep') || !styleHtml.includes('aura-base') || !styleHtml.includes('aura-bezel') || !styleHtml.includes('aura-dim')) {
  throw new Error('Missing 3-tier liquid-glass aura CSS layers');
}
if (rootEl.classList.contains('takeover')) {
  throw new Error('Expected AI Active tier (!takeover)');
}

// 2) Blocked click on page body triggers .nudge pulse on rootEl
rootEl.dispatchEvent({ type: 'mousedown', composedPath: () => [rootEl], preventDefault(){}, stopPropagation(){} });
if (!rootEl.classList.contains('nudge')) {
  throw new Error('Expected .nudge on blocked mousedown');
}

// 3) Double-Escape within 720ms transitions smoothly into Tier 1 (.takeover) and notifies Python bridge
window.dispatchKey('Escape');
window.dispatchKey('Escape');
if (!rootEl.classList.contains('takeover') || calls[calls.length - 1] !== 'takeover_window') {
  throw new Error('Double-Escape failed to enter Tier 1 takeover: ' + JSON.stringify(calls));
}

// 4) Sync back to Tier 2 (AI Active) via Python set_takeover_state(False)
syncFn({ stepLabel: 'AI 已恢复控制', takeover: false, leaseMs: 45000 });
if (rootEl.classList.contains('takeover')) {
  throw new Error('Expected .takeover removed when AI resumes');
}

// 5) Graceful remove triggers .leaving contraction receipt before delayed unmount
const rLeave = syncFn({ remove: true, immediate: false });
if (!rootEl.classList.contains('leaving')) {
  throw new Error('Expected graceful .leaving transition');
}
if (!document.getElementById('__mcp_egolite_overlay__')) {
  throw new Error('Host should remain mounted during shrink animation');
}

// 6) Immediate remove unmounts synchronously (used before tab/page close)
syncFn({ remove: true, immediate: true });
if (document.getElementById('__mcp_egolite_overlay__')) {
  throw new Error('Expected immediate unmount');
}

console.log(JSON.stringify({ ok: true, r1, rLeave, calls }));
""" % (_EGOLITE_INPAGE_SHIELD_SYNC_JS,)

    proc = subprocess.run(
        [_find_node_cmd_and_env()[0], "-e", harness_js], env=_find_node_cmd_and_env()[1],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["ok"] is True
    assert out["calls"] == ["takeover_window"]


def test_cdp_backend_takeover_sync_and_scoped_tab_isolation(tmp_path: Path) -> None:
    cfg = AppConfig(
        tmp_path,
        tmp_path / ".env",
        tmp_path / "oauth",
        tmp_path / "macros",
        tmp_path / "audit",
        workspace_dir=tmp_path / "ws",
    )
    sec = SecurityGateway(cfg.security_profile)
    backend = CDPPlaywrightBackend(cfg, sec)
    assert backend.use_native_window_shield is False

    class FakePage:
        def __init__(self) -> None:
            self.eval_payloads: list[dict] = []
            self.listeners: dict[str, list] = {}
            self.exposed: dict[str, object] = {}
            self._closed = False

        def is_closed(self) -> bool:
            return self._closed

        async def evaluate(self, _script: str, arg: dict | None = None):
            if arg is not None:
                self.eval_payloads.append(dict(arg))
            return {"ok": True}

        async def expose_function(self, name: str, fn):
            self.exposed[name] = fn

        def on(self, ev: str, fn) -> None:
            self.listeners.setdefault(ev, []).append(fn)

    p1 = FakePage()
    p2 = FakePage()
    p1._mcp_cg_window_id = 8801
    p2._mcp_cg_window_id = 8802
    backend._pages = {"job_a:default": p1, "job_b:default": p2}

    async def _scenario() -> None:
        backend._loop = asyncio.get_running_loop()
        await backend._sync_inpage_shield(p1, step_label="检索网页", auto_hook=True)
        await backend._sync_inpage_shield(p2, step_label="并行窗口", auto_hook=True)
        assert p1._mcp_shield_active is True and p2._mcp_shield_active is True

        # Scoped takeover on window 8801 only updates p1 into Tier 1 takeover, leaving p2 in Tier 2 AI Active!
        backend.set_takeover_state(True, window_id=8801)
        await asyncio.sleep(0.02)
        assert p1._mcp_taken is True
        assert p1.eval_payloads[-1]["takeover"] is True
        assert getattr(p2, "_mcp_taken", False) is False

        # Simulated navigation (`domcontentloaded`) re-mounts embedded aura in p1's current takeover tier!
        assert "domcontentloaded" in p1.listeners
        before_n = len(p1.eval_payloads)
        for cb in p1.listeners["domcontentloaded"]:
            res = cb()
            if hasattr(res, "__await__"):
                await res
        assert len(p1.eval_payloads) > before_n
        assert p1.eval_payloads[-1]["takeover"] is True

        # Graceful dismiss_shields triggers contraction animation instead of abrupt DOM tear-out
        backend.dismiss_shields(immediate=False, stopped=False)
        await asyncio.sleep(0.02)
        assert p1.eval_payloads[-1] == {"remove": True}

    asyncio.run(_scenario())


def test_native_window_drag_delta_classification_and_120hz_fast_tick() -> None:
    b0 = (200.0, 140.0, 1180.0, 760.0)
    assert classify_window_bounds_delta(b0, (200.1, 140.0, 1180.0, 760.0)) == "unchanged"
    assert classify_window_bounds_delta(b0, (365.0, 215.0, 1180.0, 760.0)) == "translate_only"
    assert classify_window_bounds_delta(b0, (200.0, 140.0, 1240.0, 760.0)) == "resize"
    assert classify_window_bounds_delta(None, b0) == "resize"

    dt_normal = compute_optimal_hud_tick_interval_sec(
        False, 0.0, 0.0, False, False, shield_visible=True, window_dragging=False
    )
    dt_drag = compute_optimal_hud_tick_interval_sec(
        False, 0.0, 0.0, False, False, shield_visible=True, window_dragging=True
    )
    assert dt_normal <= (1.0 / 30.0) + 1e-6
    assert abs(dt_drag - (1.0 / 120.0)) < 1e-6
