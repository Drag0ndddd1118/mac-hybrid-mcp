"""网页语义快照提取脚本、三级液态玻璃页内 Shadow DOM 护盾、同源 URL 校验与增量 DOM Diff 模块。"""

from __future__ import annotations
from . import control_strings

import json
import math
import random
from typing import Any
from urllib.parse import urljoin, urlparse

from .security import SecurityViolationError

_FIND_DEEP_ELEMENT_JS_FN = r"""
function __mcpFindDeep(sel, rootNode, depth) {
  const d = depth || 0;
  if (!sel || !rootNode || d > 5) return null;
  try {
    const direct = rootNode.querySelector(sel);
    if (direct) return direct;
  } catch (e) {}
  let all = [];
  try { all = rootNode.querySelectorAll('*'); } catch (e) { all = []; }
  for (let i = 0; i < all.length; i++) {
    const node = all[i];
    if (node.id === '__mcp_egolite_overlay__' || (node.hasAttribute && node.hasAttribute('data-mcp-shield-ignore'))) continue;
    if (node.shadowRoot) {
      const hitShadow = __mcpFindDeep(sel, node.shadowRoot, d + 1);
      if (hitShadow) return hitShadow;
    }
    const tag = (node.tagName || '').toUpperCase();
    if (tag === 'IFRAME' || tag === 'FRAME') {
      try {
        const subDoc = node.contentDocument || (node.contentWindow && node.contentWindow.document);
        if (subDoc) {
          const hitFrame = __mcpFindDeep(sel, subDoc, d + 1);
          if (hitFrame) return hitFrame;
        }
      } catch (e) {}
    }
  }
  return null;
}
"""


_EGOLITE_INPAGE_SHIELD_SYNC_JS = r"""
(cfg) => {
  try {
    if (!document || !document.documentElement) return { ok: false };
    const HOST_ID = '__mcp_egolite_overlay__';
    if (cfg && cfg.remove) {
      const old = document.getElementById(HOST_ID);
      clearTimeout(window.__mcpShieldWatchTimer);
      clearTimeout(window.__mcpNudgeTimer);
      if (old) {
        if (cfg.immediate || typeof old.finishControl !== 'function') {
          old.stopWatching?.();
          old.remove();
        } else if (!old.dataset.exiting) {
          const curLang = cfg?.lang === 'en' ? 'en' : (old.shadowRoot?.getElementById('root')?.lang === 'en' ? 'en' : 'zh');
          const curUi = __CONTROL_LABELS__[curLang];
          old.finishControl((cfg && cfg.receiptLabel) || (cfg.stopped ? curUi.stopped : curUi.released));
          return { ok: true, removed: true, animating: true };
        }
      }
      window.__mcpEgoShieldState = null;
      return { ok: true, removed: true };
    }
    const lang = cfg?.lang === 'en' ? 'en' : 'zh';
    const ui = __CONTROL_LABELS__[lang];
    const now = Date.now();
    const prev = window.__mcpEgoShieldState || {};
    const state = {
      active: true, ui,
      title: (cfg && cfg.title) || document.title || ui.title,
      stepLabel: (cfg && cfg.stepLabel) || prev.stepLabel || ui.browse,
      takeover: (cfg && typeof cfg.takeover === 'boolean') ? cfg.takeover : Boolean(prev.takeover),
      cancelled: Boolean(prev.cancelled),
      hasCursor: Number.isFinite(cfg?.cursorX) && Number.isFinite(cfg?.cursorY),
      cursorX: (cfg && typeof cfg.cursorX === 'number') ? cfg.cursorX : (typeof prev.cursorX === 'number' ? prev.cursorX : Math.round(Math.max(90, window.innerWidth * 0.16))),
      cursorY: (cfg && typeof cfg.cursorY === 'number') ? cfg.cursorY : (typeof prev.cursorY === 'number' ? prev.cursorY : Math.round(Math.max(110, window.innerHeight * 0.74))),
      ripple: Boolean(cfg && cfg.ripple),
      leaseUntil: now + ((cfg && cfg.leaseMs) || 45000),
    };
    window.__mcpEgoShieldState = state;

    let host = document.getElementById(HOST_ID);
    if (host && host.dataset.exiting) {
      host.stopWatching?.();
      host.remove();
      host = null;
    }
    let shadow = host && host.shadowRoot;
    if (!host) {
      host = document.createElement('div');
      host.id = HOST_ID;
      host.setAttribute('data-mcp-shield-ignore', '1');
      host.style.cssText = 'position:fixed !important;inset:0 !important;z-index:2147483647 !important;pointer-events:none !important;margin:0 !important;padding:0 !important;border:0 !important;background:transparent !important;';
      shadow = host.attachShadow({ mode: 'open' });
      const deepGrad = 'rgba(0,0,0,0.96) 0px,rgba(0,0,0,0.68) 18px,rgba(0,0,0,0.30) 46px,rgba(0,0,0,0.07) 78px,transparent 104px';
      const deepMask = 'linear-gradient(to bottom,'+deepGrad+'),linear-gradient(to top,'+deepGrad+'),linear-gradient(to right,'+deepGrad+'),linear-gradient(to left,'+deepGrad+')';
      const baseGrad = 'rgba(0,0,0,0.96) 0px,rgba(0,0,0,0.64) 9px,rgba(0,0,0,0.24) 22px,rgba(0,0,0,0.05) 34px,transparent 44px';
      const baseMask = 'linear-gradient(to bottom,'+baseGrad+'),linear-gradient(to top,'+baseGrad+'),linear-gradient(to right,'+baseGrad+'),linear-gradient(to left,'+baseGrad+')';
      const conicPri = 'conic-gradient(from 0deg,rgba(51,122,255,0.98) 0%,rgba(66,184,250,0.94) 16%,rgba(112,179,250,0.88) 30%,rgba(124,108,255,0.99) 48%,rgba(208,112,242,0.94) 64%,rgba(248,128,168,0.88) 76%,rgba(74,166,255,0.98) 90%,rgba(51,122,255,0.98) 100%)';
      const conicSec = 'conic-gradient(from 110deg,rgba(102,163,245,0.80) 0%,rgba(61,143,255,0.94) 25%,(158,107,250,0.88) 52%,rgba(71,216,250,0.95) 78%,rgba(102,163,245,0.80) 100%)'.replace(',(158', ',rgba(158');
      const conicRim = 'conic-gradient(from 35deg,rgba(166,210,255,0.94) 0%,rgba(94,178,255,0.94) 24%,rgba(102,134,255,0.90) 50%,rgba(206,154,255,0.98) 76%,rgba(166,210,255,0.94) 100%)';
      shadow.innerHTML = [
        '<style>',
        ':host { all: initial; }',
        '.shield-root { position: fixed; inset: 0; z-index: 2147483647; font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", sans-serif; user-select: none; -webkit-user-select: none; pointer-events: auto; }',
        '.shield-root.takeover { pointer-events: none; }',
        '.aura-stage { position: absolute; inset: 0; pointer-events: none; overflow: hidden; animation: mcpAuraEnter 0.28s cubic-bezier(0.22, 1, 0.36, 1) both; transition: opacity 0.28s cubic-bezier(0.22, 1, 0.36, 1); }',
        '.aura-dim { position: absolute; inset: 0; pointer-events: none; background: radial-gradient(circle at 50% 50%, rgba(4,8,18,0.016) 44%, rgba(5,10,24,0.095) 100%); opacity: 1; transition: opacity 0.28s cubic-bezier(0.22, 1, 0.36, 1); }',
        '.takeover .aura-dim, .leaving .aura-dim { opacity: 0; }',
        '.aura-deep, .aura-base { position: absolute; inset: 0; pointer-events: none; overflow: hidden; transition: opacity 0.28s cubic-bezier(0.22, 1, 0.36, 1); }',
        '.aura-deep { opacity: 0.74; -webkit-mask-image: ' + deepMask + '; mask-image: ' + deepMask + '; -webkit-mask-composite: source-over; mask-composite: add; }',
        '.nudge .aura-deep { opacity: 0.96; }',
        '.takeover .aura-deep, .leaving .aura-deep { opacity: 0; }',
        '.aura-base { opacity: 0.90; -webkit-mask-image: ' + baseMask + '; mask-image: ' + baseMask + '; -webkit-mask-composite: source-over; mask-composite: add; }',
        '.nudge .aura-base { opacity: 1; }',
        '.takeover .aura-base { opacity: 0.46; }',
        '.leaving .aura-base { opacity: 0; }',
        '.aura-breath { position: absolute; inset: 0; animation: mcpAuraBreath 4.6s ease-in-out infinite; }',
        '.aura-rotor { position: absolute; top: 50%; left: 50%; width: 230vmax; height: 230vmax; transform: translate(-50%, -50%) rotate(0deg); will-change: transform; pointer-events: none; }',
        '.rotor-deep-a { background: ' + conicPri + '; animation: mcpSpinCW 13.8s linear infinite; opacity: 0.95; }',
        '.rotor-deep-b { background: ' + conicSec + '; animation: mcpSpinCCW 19.4s linear infinite; opacity: 0.62; }',
        '.rotor-base-a { background: ' + conicPri + '; animation: mcpSpinCW 10.8s linear infinite; opacity: 0.94; }',
        '.rotor-base-b { background: ' + conicSec + '; animation: mcpSpinCCW 16.8s linear infinite; opacity: 0.54; }',
        '.aura-bezel { position: absolute; inset: 0; padding: 2.85px; box-sizing: border-box; pointer-events: none; overflow: hidden; -webkit-mask: linear-gradient(#000 0 0) content-box, linear-gradient(#000 0 0); -webkit-mask-composite: xor; mask-composite: exclude; opacity: 0.96; transition: opacity 0.28s cubic-bezier(0.22, 1, 0.36, 1), padding 0.28s cubic-bezier(0.22, 1, 0.36, 1); }',
        '.takeover .aura-bezel { padding: 2px; opacity: 0.52; }',
        '.leaving .aura-bezel, .leaving .aura-stage { opacity: 0; }',
        '.rotor-rim { background: ' + conicRim + '; animation: mcpSpinCW 7.2s linear infinite; }',
        '.v-cursor { position: absolute; top: 0; left: 0; pointer-events: none; transition: transform 0.24s cubic-bezier(0.22, 1, 0.36, 1), opacity 0.22s ease; will-change: transform; }',
        '.shield-root.takeover .v-cursor, .leaving .v-cursor { opacity: 0; }',
        '.cursor-halo { position: absolute; top: -10px; left: -10px; width: 20px; height: 20px; border-radius: 50%; background: rgba(56, 152, 255, 0.24); animation: mcpPulse 1.8s ease-in-out infinite; }',
        '.cursor-ripple { position: absolute; top: -18px; left: -18px; width: 36px; height: 36px; border-radius: 50%; border: 1.8px solid rgba(96, 178, 255, 0.92); opacity: 0; transform: scale(0.35); }',
        '.cursor-ripple.fire { animation: mcpRipple 0.38s cubic-bezier(0.16, 1, 0.3, 1) forwards; }',
        '.cursor-pill { position: absolute; top: 20px; left: 11px; white-space: nowrap; background: rgba(34, 38, 46, 0.93); color: #F8FAFC; font-size: 11.5px; font-weight: 500; line-height: 1; padding: 7px 11px; border-radius: 10px; border: 0.8px solid rgba(255, 255, 255, 0.16); box-shadow: 0 4px 14px rgba(0, 0, 0, 0.32); backdrop-filter: blur(10px); -webkit-backdrop-filter: blur(10px); }',
        '.ctrl-bar {position:absolute;bottom:20px;left:50%;transform:translateX(-50%);width:min(var(--dock-width,326px),calc(100vw - 16px));height:57px;box-sizing:border-box;display:flex;align-items:center;gap:8px;padding:0 12px 0 16px;border-radius:999px;color:#fff;background:linear-gradient(180deg,rgba(38,41,50,0.92),rgba(24,26,33,0.95));box-shadow:0 10px 26px rgba(6,10,22,0.38),inset 0 1px 0 rgba(255,255,255,0.20),inset 0 0 0 0.85px rgba(255,255,255,0.12);backdrop-filter:blur(24px) saturate(150%);-webkit-backdrop-filter:blur(24px) saturate(150%);pointer-events:auto;animation:mcpIn .285s cubic-bezier(.22,1,.36,1);}',
        '.pointer {flex:none;width:26px;height:26px;margin:0 1px 0 2px;cursor:grab;touch-action:none;background:radial-gradient(#3daaff57,transparent 70%);} .ring{transform-origin:12px 12px;animation:mcpSpin 2.4s linear infinite;} .takeover .ring,.leaving .ring{animation-play-state:paused;} .rays{clip-path:polygon(0 0,100% 0,100% 62%,46.15% 46.15%,50% 100%,0 100%);} .shield-root:lang(en){--dock-width:352px;} .shield-root:lang(en) .btn{padding-inline:10px;}',
        '.meta {min-width:0;flex:1;} .meta-title,.meta-sub{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;line-height:1.3;}',
        '.meta-title {color:#fff;font-weight:600;font-size:14.6px;} .meta-sub{margin-top:2px;color:#67afff;font-size:12px;font-weight:500;transition:color 0.24s ease;} .takeover .meta-sub{color:#ffce8c;}',
        '.btns{display:flex;gap:8px;} .btn{white-space:nowrap;min-width:56px;height:34px;border:0;border-radius:11.5px;padding:0 12px;color:#fff;background:#ffffff21;box-shadow:inset 0 0 0 1px #ffffff14;cursor:pointer;transition:background 0.16s ease,transform 0.12s ease;font:500 13px -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;}',
        '.btn:hover{background:#ffffff36;} .btn:active{transform:scale(.97);} .btn:focus-visible{outline:2px solid #b9deff;outline-offset:2px;} .btn-cancel{color:#ff8878;background:#ffffff1c;} .btn-cancel:hover{background:rgba(246,102,82,0.28);}',
        '.receipt{display:none;} .leaving,.leaving *{pointer-events:none!important;}',
        '.leaving .ctrl-bar{animation:mcpOut .76s ease-in-out forwards;overflow:hidden;} .leaving .ctrl-bar>*{opacity:0;transition:opacity .08s;}',
        '.leaving .receipt{display:block;position:absolute;inset:0;text-align:center;align-content:center;font-size:14px;font-weight:500;white-space:nowrap;opacity:0;animation:mcpLabel .13s .18s forwards;}',
        '@keyframes mcpAuraEnter{from{opacity:0;}to{opacity:1;}}',
        '@keyframes mcpAuraBreath{0%,100%{opacity:0.88;}50%{opacity:1;}}',
        '@keyframes mcpSpinCW{from{transform:translate(-50%,-50%) rotate(0deg);}to{transform:translate(-50%,-50%) rotate(360deg);}}',
        '@keyframes mcpSpinCCW{from{transform:translate(-50%,-50%) rotate(0deg);}to{transform:translate(-50%,-50%) rotate(-360deg);}}',
        '@keyframes mcpIn{from{opacity:0;transform:translate(-50%,8px) scale(.93);}to{opacity:1;transform:translateX(-50%);}}',
        '@keyframes mcpOut{0%,11%{width:min(var(--dock-width,326px),calc(100vw - 16px));height:57px;opacity:1;}41%,74%{width:150px;height:40px;opacity:1;}100%{width:150px;height:40px;opacity:0;transform:translate(-50%,6px) scale(.96);}}',
        '@keyframes mcpLabel{to{opacity:1;}} @keyframes mcpSpin{to{transform:rotate(360deg);}}',
        '@media(max-width:355px){.ctrl-bar{padding-inline:10px;gap:5px;}.btn{min-width:44px;padding:0 7px;}.btns{gap:5px;}.meta-sub{font-size:11px;}}',
        '@media(max-width:300px){.pointer{display:none;}.ctrl-bar{flex-wrap:wrap;height:auto;min-height:72px;justify-content:center;padding:9px;border-radius:18px;}.meta{flex:0 0 100%;text-align:center;}}',
        '@media(prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important;}.leaving .receipt{opacity:1;}}',
        '@media(prefers-reduced-transparency:reduce){.ctrl-bar{background:#30313a;backdrop-filter:none;-webkit-backdrop-filter:none;}} @media(prefers-contrast:more){.meta-sub,.btn-cancel{color:white;}.btn{border:1px solid white;}}',
        '@keyframes mcpPulse { 0%, 100% { transform: scale(0.9); opacity: 0.55; } 50% { transform: scale(1.25); opacity: 0.95; } }',
        '@keyframes mcpRipple { 0% { opacity: 0.95; transform: scale(0.32); } 100% { opacity: 0; transform: scale(1.45); } }',
        '</style>',
        '<div class="shield-root" id="root">',
        '  <div class="aura-stage" aria-hidden="true">',
        '    <div class="aura-dim"></div>',
        '    <div class="aura-deep"><div class="aura-breath"><div class="aura-rotor rotor-deep-a"></div><div class="aura-rotor rotor-deep-b"></div></div></div>',
        '    <div class="aura-base"><div class="aura-breath"><div class="aura-rotor rotor-base-a"></div><div class="aura-rotor rotor-base-b"></div></div></div>',
        '    <div class="aura-bezel"><div class="aura-rotor rotor-rim"></div></div>',
        '  </div>',
        '  <div class="v-cursor" id="vcur" aria-hidden="true"><div class="cursor-halo"></div><div class="cursor-ripple" id="crip"></div>',
        '    <svg width="20" height="24" viewBox="0 0 20 24" style="filter:drop-shadow(0 2px 3px rgba(0,0,0,0.45));"><path d="M2 2 L2.4 19.6 L6.9 15.3 L10.3 21.8 L13.1 20.4 L9.7 13.9 L15.7 13.6 Z" fill="#14161B" stroke="#FFFFFF" stroke-width="1.65" stroke-linejoin="round"/></svg>',
        '    <div class="cursor-pill" id="cpill"></div></div>',
        '  <div class="ctrl-bar" id="cbar" role="group">',
        '    <svg class="pointer" id="cgrip" aria-hidden="true" viewBox="0 0 26 26"><g class="rays"><g class="ring" stroke="white" stroke-width="1.8" stroke-linecap="round">' + Array.from({length:9},(_,i)=>'<path d="M18.5 12h3.9" transform="rotate('+(-18-40*i)+' 12 12)" opacity="'+(.98-.65*i/8)+'"/>').join('') + '</g></g><path fill="white" d="M13 13l2 11 2.5-2.6 2 3.2 1.6-1-2-3 4-1z"/></svg>',
        '    <span class="receipt" role="status"></span>',
        '    <div class="meta"><div class="meta-title" id="mtitle"></div><div class="meta-sub" id="msub" role="status" aria-live="polite"></div></div>',
        '    <div class="btns"><button class="btn btn-takeover" id="btk" type="button"></button><button class="btn btn-cancel" id="bcan" type="button"></button></div>',
        '  </div></div>'
      ].join('\n');
      document.documentElement.appendChild(host);

      const rootEl = shadow.getElementById('root');
      const barEl = shadow.getElementById('cbar');
      const btk = shadow.getElementById('btk');
      const bcan = shadow.getElementById('bcan');
      const msub = shadow.getElementById('msub');

      let lastEscTs = 0;
      const onWinKeyDown = (ev) => {
        const st = window.__mcpEgoShieldState;
        if (!st || st.takeover || host.dataset.exiting) return;
        if (ev.key === 'Escape' && !ev.repeat) {
          const tNow = Date.now();
          if (tNow - lastEscTs <= 720) {
            lastEscTs = 0;
            ev.preventDefault();
            btk.click();
          } else {
            lastEscTs = tNow;
          }
        }
      };
      window.addEventListener('keydown', onWinKeyDown, true);

      const leave = (label) => {
        if (host.dataset.exiting) return;
        clearTimeout(window.__mcpShieldWatchTimer);
        clearTimeout(window.__mcpNudgeTimer);
        host.stopWatching?.();
        host.dataset.exiting = "1";
        rootEl.classList.remove("takeover", "nudge");
        rootEl.classList.add("leaving");
        shadow.querySelector(".receipt").textContent = label;
        btk.disabled = bcan.disabled = true;
        window.__mcpEgoShieldState = null;
        setTimeout(() => host.remove(), matchMedia("(prefers-reduced-motion: reduce)").matches ? 550 : 780);
      };
      host.finishControl = leave;
      const blockHuman = (ev) => {
        const st = window.__mcpEgoShieldState;
        if (!st || st.takeover) return;
        if (ev.composedPath && ev.composedPath().includes(barEl)) return;
        ev.preventDefault();
        ev.stopPropagation();
        rootEl.classList.add('nudge');
        if (msub) msub.textContent = st.ui.nudge;
        clearTimeout(window.__mcpNudgeTimer);
        window.__mcpNudgeTimer = setTimeout(() => {
          rootEl.classList.remove('nudge');
          const cur = window.__mcpEgoShieldState;
          if (msub && cur && !cur.takeover) msub.textContent = cur.stepLabel || cur.ui.active;
        }, 1200);
      };
      ['mousedown', 'mouseup', 'click', 'dblclick', 'contextmenu', 'wheel'].forEach(evt => {
        rootEl.addEventListener(evt, blockHuman, { capture: true, passive: false });
      });

      btk.addEventListener('click', (ev) => {
        ev.stopPropagation();
        const st = window.__mcpEgoShieldState;
        if (!st) return;
        st.takeover = !st.takeover;
        st.leaseUntil = Date.now() + (st.takeover ? 120000 : 45000);
        clearTimeout(window.__mcpNudgeTimer);
        rootEl.classList.remove('nudge');
        rootEl.classList.toggle('takeover', st.takeover);
        shadow.getElementById('mtitle').textContent = st.takeover ? st.ui.human : st.title.slice(0,26);
        btk.textContent = st.takeover ? st.ui.resume : st.ui.take;
        msub.textContent = st.takeover ? st.ui.paused : (st.stepLabel || st.ui.active);
        if (typeof window.__mcpShieldBridge === 'function') {
          try { window.__mcpShieldBridge(st.takeover ? 'takeover_window' : 'release_takeover'); } catch (e) {}
        }
      });

      bcan.addEventListener('click', (ev) => {
        ev.stopPropagation();
        const st = window.__mcpEgoShieldState;
        if (st) st.cancelled = true;
        if (typeof window.__mcpShieldBridge === 'function') {
          try { window.__mcpShieldBridge('cancel'); } catch (e) {}
        }
        leave(st?.ui.stopped || ui.stopped);
      });

      const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(() => {
        if (!barEl.style.left) return;
        const pad = barEl.offsetWidth / 2 + 8;
        barEl.style.left = Math.max(pad, Math.min(innerWidth-pad, parseFloat(barEl.style.left)))+'px';
        barEl.style.bottom = Math.max(8, Math.min(innerHeight-barEl.offsetHeight-8, parseFloat(barEl.style.bottom)))+'px';
      }) : null;
      observer?.observe(rootEl);
      host.stopWatching = () => {
        observer?.disconnect();
        window.removeEventListener('keydown', onWinKeyDown, true);
      };
      const grip = shadow.getElementById('cgrip');
      let dragStart = null;
      grip.addEventListener('pointerdown', (ev) => {
        const r = barEl.getBoundingClientRect();
        grip.setPointerCapture?.(ev.pointerId);
        dragStart = {mx:ev.clientX,my:ev.clientY,left:r.left+r.width/2,bottom:innerHeight-r.bottom};
      });
      grip.addEventListener('pointermove', ev => {
        if (!dragStart) return;
        const pad = barEl.offsetWidth/2+8;
        barEl.style.left = Math.max(pad, Math.min(innerWidth-pad, dragStart.left+ev.clientX-dragStart.mx))+'px';
        barEl.style.bottom = Math.max(8, Math.min(innerHeight-barEl.offsetHeight-8, dragStart.bottom-ev.clientY+dragStart.my))+'px';
      });
      grip.addEventListener('lostpointercapture', () => {dragStart=null;});
      grip.addEventListener('dblclick', () => {barEl.style.left='';barEl.style.bottom='';});
      barEl.addEventListener('keydown', ev => {
        if (ev.key==='Escape' && !window.__mcpEgoShieldState?.takeover) {
          ev.preventDefault();
          btk.click();
        }
      });
    }
    clearTimeout(window.__mcpShieldWatchTimer);
    const expire = () => {
      const current = window.__mcpEgoShieldState;
      if (!host.isConnected || !current) return;
      const left = current.leaseUntil - Date.now();
      if (left<=0 && !current.takeover) host.finishControl(current.ui.released);
      else window.__mcpShieldWatchTimer=setTimeout(expire, current.takeover ? 500 : Math.max(1,left));
    };
    window.__mcpShieldWatchTimer = setTimeout(expire, Math.max(1,state.leaseUntil-now));

    const rootEl = shadow.getElementById('root');
    const mtitle = shadow.getElementById('mtitle');
    const msub = shadow.getElementById('msub');
    const btk = shadow.getElementById('btk');
    const vcur = shadow.getElementById('vcur');
    const cpill = shadow.getElementById('cpill');
    const crip = shadow.getElementById('crip');

    rootEl.lang = lang;
    shadow.getElementById('cbar').setAttribute('aria-label',ui.control);
    shadow.getElementById('bcan').textContent = ui.stop;
    rootEl.classList.toggle('takeover', state.takeover);
    mtitle.textContent = state.takeover ? ui.human : state.title.slice(0, 26);
    msub.textContent = state.takeover ? ui.paused : (state.stepLabel || ui.active);
    btk.textContent = state.takeover ? ui.resume : ui.take;
    cpill.textContent = state.stepLabel || ui.browse;
    const cx = Math.max(14, Math.min(window.innerWidth - 36, state.cursorX));
    const cy = Math.max(14, Math.min(window.innerHeight - 40, state.cursorY));
    vcur.hidden = !state.hasCursor;
    vcur.style.transform = 'translate3d(' + cx + 'px, ' + cy + 'px, 0)';
    if (state.ripple && crip) {
      crip.classList.remove('fire');
      void crip.offsetWidth;
      crip.classList.add('fire');
    }
    return { ok: true, takeover: state.takeover, cancelled: state.cancelled };
  } catch (e) {
    return { ok: false };
  }
}
""".replace("__CONTROL_LABELS__", json.dumps(
    {lang: control_strings.web_labels(lang) for lang in ("zh", "en")}, ensure_ascii=False
))

_DOM_SNAPSHOT_JS_TEMPLATE = r"""
(() => {
  const REF_ATTR = __MCP_REF_ATTR_JSON__;
  const MAX_ITEMS = 180;
  const MAX_DEPTH = 4;
  const selectors = 'a[href], button, input, textarea, select, [role="button"], [role="link"], [role="tab"], [role="menuitem"], [role="checkbox"], [contenteditable="true"]';
  const items = [];
  const seen = new Set();
  const textChunks = [];
  const titledHrefs = new Set();
  let refId = 1;
  const FOOTER_NOISE_RE = /(ICP备|公网安备|网械平台备字|互联网药品信息|违法和不良信息举报|网络文化经营许可证|营业执照|增值电信业务经营许可证|亲清政商|沪公网安备|京公网安备)/i;
  const FOOTER_HREF_RE = /(beian\.miit\.gov\.cn|beian\.gov\.cn|12377\.cn|shjbzx\.cn)/i;
  const ICON_HINTS = [
    [/search|magnif|find|query|sousuo/i, '搜索'],
    [/close|dismiss|cancel|clear|guanbi/i, '关闭'],
    [/back|prev|return|fanhui/i, '返回'],
    [/send|submit|publish|post|fasong/i, '发送'],
    [/like|heart|thumb|praise|zan/i, '点赞'],
    [/collect|star|fav|bookmark|shoucang/i, '收藏'],
    [/comment|reply|chat|pinglun/i, '评论'],
    [/share|forward|fenxiang/i, '分享'],
    [/filter|sort|shaixuan/i, '筛选'],
    [/refresh|reload/i, '刷新'],
    [/more|ellipsis|menu|setting/i, '更多'],
    [/add|plus|create|new/i, '新建'],
  ];
  function normalizeHref(raw) {
    if (!raw) return '';
    const s = String(raw).trim();
    if (!s || s.startsWith('javascript:')) return '';
    try {
      const u = new URL(s, location.href);
      return (u.origin === location.origin ? (u.pathname + u.search) : u.href).slice(0, 140);
    } catch (e) { return s.slice(0, 140); }
  }
  function isElementVisibleFast(el, winCtx) {
    if (typeof el.checkVisibility === 'function') {
      try { return el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true }); } catch (e) {}
    }
    try {
      const style = (winCtx || window).getComputedStyle(el);
      if (style && (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0')) return false;
    } catch (e) { return false; }
    return true;
  }
  function inferIconSemanticLabel(el) {
    const bagParts = [el.getAttribute('data-testid') || '', el.getAttribute('data-icon') || '', el.id || '', typeof el.className === 'string' ? el.className : ''];
    try {
      const kids = el.querySelectorAll('svg, use, i, span, img');
      for (let i = 0; i < Math.min(kids.length, 6); i++) {
        const k = kids[i];
        bagParts.push(k.getAttribute('alt') || '', k.getAttribute('aria-label') || '', k.getAttribute('xlink:href') || '', k.getAttribute('href') || '', typeof k.className === 'string' ? k.className : (k.getAttribute('class') || ''));
      }
    } catch (e) {}
    const bag = bagParts.join(' ');
    let iconWord = '';
    for (let j = 0; j < ICON_HINTS.length; j++) { if (ICON_HINTS[j][0].test(bag)) { iconWord = ICON_HINTS[j][1]; break; } }
    let nearPlaceholder = '';
    try {
      const parent = el.parentElement;
      if (parent) {
        const sibInput = parent.querySelector('input[placeholder], textarea[placeholder]') || (parent.parentElement && parent.parentElement.querySelector('input[placeholder], textarea[placeholder]'));
        if (sibInput) nearPlaceholder = (sibInput.getAttribute('placeholder') || '').trim().slice(0, 32);
      }
    } catch (e) {}
    if (iconWord && nearPlaceholder) return '[图标: ' + iconWord + ' · ' + nearPlaceholder + ']';
    if (iconWord) return '[图标: ' + iconWord + ']';
    if (nearPlaceholder) return '[图标按钮 · ' + nearPlaceholder + ']';
    return '';
  }
  function preScanTitledLinks(rootNode) {
    try {
      const links = rootNode.querySelectorAll('a[href]');
      for (let i = 0; i < links.length; i++) {
        const a = links[i];
        const txt = (a.innerText || a.getAttribute('aria-label') || a.getAttribute('title') || '').replace(/\s+/g, ' ').trim();
        if (txt.length >= 2) { const nh = normalizeHref(a.getAttribute('href')); if (nh) titledHrefs.add(nh); }
      }
    } catch (e) {}
  }
  function pushItem(el, winCtx, scopeTag) {
    if (refId > MAX_ITEMS || seen.has(el)) return;
    if (el.id === '__mcp_egolite_overlay__' || (el.closest && el.closest('[data-mcp-shield-ignore]'))) return;
    seen.add(el);
    if (!isElementVisibleFast(el, winCtx)) return;
    let rect; try { rect = el.getBoundingClientRect(); } catch (e) { return; }
    const tag = (el.tagName || '').toLowerCase();
    if (rect.width < 2 && rect.height < 2 && tag !== 'input') return;
    const role = el.getAttribute('role') || tag;
    const type = (el.getAttribute('type') || '').toLowerCase();
    const auto = (el.getAttribute('autocomplete') || '').toLowerCase();
    const isSecretField = (type === 'password') || auto.includes('password') || auto === 'one-time-code';
    const safeVal = isSecretField ? '' : (el.value || '');
    const normHref = tag === 'a' ? normalizeHref(el.getAttribute('href')) : '';
    let label = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('name') || safeVal || '').replace(/\s+/g, ' ').trim().slice(0, 90);
    if (FOOTER_NOISE_RE.test(label) || (normHref && FOOTER_HREF_RE.test(normHref))) return;
    if (!label && tag === 'a' && normHref && titledHrefs.has(normHref)) return;
    if (!label && (tag === 'button' || role === 'button' || tag === 'a')) {
      label = inferIconSemanticLabel(el);
      if (!label && tag === 'a') return;
    }
    el.setAttribute(REF_ATTR, String(refId));
    const entry = { ref: '@' + refId, tag, type, role, label };
    if (normHref) entry.href = normHref;
    if (scopeTag) entry.scope = scopeTag;
    items.push(entry);
    refId++;
  }
  function walkRoot(rootNode, winCtx, scopeTag, depth) {
    if (!rootNode || depth > MAX_DEPTH || refId > MAX_ITEMS) return;
    try {
      const staleTagged = rootNode.querySelectorAll('[' + REF_ATTR + ']');
      for (let s = 0; s < staleTagged.length; s++) staleTagged[s].removeAttribute(REF_ATTR);
    } catch (e) {}
    preScanTitledLinks(rootNode);
    let matched = []; try { matched = rootNode.querySelectorAll(selectors); } catch (e) { matched = []; }
    for (let i = 0; i < matched.length; i++) { if (refId > MAX_ITEMS) break; pushItem(matched[i], winCtx, scopeTag); }
    let allNodes = []; try { allNodes = rootNode.querySelectorAll('*'); } catch (e) { allNodes = []; }
    for (let j = 0; j < allNodes.length; j++) {
      if (refId > MAX_ITEMS) break;
      const node = allNodes[j];
      if (node.id === '__mcp_egolite_overlay__' || (node.hasAttribute && node.hasAttribute('data-mcp-shield-ignore'))) continue;
      if (node.shadowRoot) walkRoot(node.shadowRoot, winCtx, scopeTag ? (scopeTag + '>shadow') : 'shadow', depth + 1);
      const utag = (node.tagName || '').toUpperCase();
      if (utag === 'IFRAME' || utag === 'FRAME') {
        try {
          const subWin = node.contentWindow;
          const subDoc = node.contentDocument || (subWin && subWin.document);
          if (subDoc) {
            if (subDoc.body && subDoc.body.innerText) textChunks.push(subDoc.body.innerText);
            walkRoot(subDoc, subWin || winCtx, scopeTag ? (scopeTag + '>iframe') : 'iframe', depth + 1);
          }
        } catch (e) {}
      }
    }
  }
  if (document.body && document.body.innerText) textChunks.unshift(document.body.innerText);
  walkRoot(document, window, '', 0);
  const rawLines = textChunks.join('\n').split(/\r?\n/).filter(ln => !FOOTER_NOISE_RE.test(ln));
  const bodyText = rawLines.join('\n').replace(/\n{3,}/g, '\n\n').trim().slice(0, 3500);
  return { title: document.title || '', url: location.href, ref_attr: REF_ATTR, element_count: items.length, elements: items, text_excerpt: bodyText };
})()
"""


def match_rehydrated_element_ref(
    expected_meta: dict[str, Any] | None,
    fresh_elements: list[dict[str, Any]],
) -> str | None:
    if not expected_meta or not fresh_elements:
        return None
    exp_href = str(expected_meta.get('href') or '').strip()
    exp_tag = str(expected_meta.get('tag') or '').strip().lower()
    exp_role = str(expected_meta.get('role') or '').strip().lower()
    exp_lbl = str(expected_meta.get('label') or '').strip()
    if exp_href:
        href_hits = [str(el.get('ref', '')) for el in fresh_elements if str(el.get('href') or '').strip() == exp_href]
        if len(href_hits) == 1 and href_hits[0]:
            return href_hits[0].lstrip('@')
        if len(href_hits) > 1 and exp_lbl:
            exact_both = [str(el.get('ref', '')) for el in fresh_elements if str(el.get('href') or '').strip() == exp_href and str(el.get('label') or '').strip() == exp_lbl]
            if len(exact_both) == 1 and exact_both[0]:
                return exact_both[0].lstrip('@')
    exp_scope = str(expected_meta.get('scope') or '').strip()
    if exp_lbl:
        tag_hits = [
            el for el in fresh_elements
            if str(el.get('label') or '').strip() == exp_lbl
            and (not exp_tag or str(el.get('tag') or '').strip().lower() == exp_tag or str(el.get('role') or '').strip().lower() == exp_role)
        ]
        if len(tag_hits) == 1 and tag_hits[0].get('ref'):
            return str(tag_hits[0]['ref']).lstrip('@')
        if len(tag_hits) > 1 and exp_scope:
            scoped_hits = [el for el in tag_hits if str(el.get('scope') or '').strip() == exp_scope]
            if len(scoped_hits) == 1 and scoped_hits[0].get('ref'):
                return str(scoped_hits[0]['ref']).lstrip('@')
        if len(tag_hits) > 1 and any(k in exp_lbl.lower() for k in ('关闭', 'close', 'dismiss', '取消', '返回')):
            # SPA 浮层/弹窗通常挂载在 DOM 尾部（Portal 顶层），存在多个关闭图标时优先匹配最顶层的新增浮层按钮
            last_ref = str(tag_hits[-1].get('ref') or '').lstrip('@')
            if last_ref:
                return last_ref
    return None


def _build_check_ref_exists_js(selector: str, ref_attr: str) -> str:
    return (
        '(() => {' + _FIND_DEEP_ELEMENT_JS_FN +
        f' const hit = __mcpFindDeep({json.dumps(selector)}, document, 0);'
        ' if (hit) return { exists: true, anyTagged: true };' +
        f' const anyTag = __mcpFindDeep({json.dumps(chr(91) + ref_attr + chr(93))}, document, 0);'
        ' return { exists: false, anyTagged: Boolean(anyTag) }; })()'
    )

def build_dom_snapshot_js(ref_attr: str = "data-mcp-ref", scope: str = "viewport") -> str:
    safe_attr = str(ref_attr or "data-mcp-ref").strip() or "data-mcp-ref"
    code = _DOM_SNAPSHOT_JS_TEMPLATE.replace("__MCP_REF_ATTR_JSON__", json.dumps(safe_attr))
    if str(scope or "").strip().lower() == "full_page":
        code = code.replace("const MAX_ITEMS = 180;", "const MAX_ITEMS = 360;").replace(".slice(0, 3500)", ".slice(0, 7500)")
    return code


_DOM_SNAPSHOT_JS = build_dom_snapshot_js("data-mcp-ref")

ALLOWED_BROWSER_SCHEMES: frozenset[str] = frozenset({"http", "https"})


def validate_safe_browser_url(raw_url: str) -> str:
    """阻止提示词注入通过 `file://`、`view-source:file://`、`chrome://` 或 `javascript:` 协议绕过本地文件沙盒窃取私钥。"""
    u = str(raw_url or "").strip()
    if not u or u.lower() == "about:blank":
        return "about:blank"
    parsed = urlparse(u)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_BROWSER_SCHEMES or not parsed.netloc:
        raise SecurityViolationError(
            f"浏览器安全沙盒拦截：禁止导航至非 HTTP/HTTPS 地址 {u!r}（严禁通过 file:// 或内部协议读取本地系统文件）"
        )
    return u


def extract_url_origin(url: str) -> str:
    parsed = urlparse(str(url or "").strip())
    scheme = (parsed.scheme or "").lower()
    netloc = (parsed.netloc or "").lower()
    if scheme not in ALLOWED_BROWSER_SCHEMES or not netloc:
        return ""
    return f"{scheme}://{netloc}"


def validate_same_origin_fetch_url(target_url: str, current_page_url: str) -> tuple[str, str, str]:
    page_origin = extract_url_origin(current_page_url)
    if not page_origin:
        raise SecurityViolationError(
            f"同源接口沙盒拦截：当前标签页未处于有效的 HTTP/HTTPS 页面（当前 URL: {current_page_url!r}），无法发起同源 fetch_json"
        )

    raw = str(target_url or "").strip()
    if not raw:
        raise ValueError("fetch_json 需要提供非空 url（如 '/api/v1/status'）")
    if raw.startswith("//"):
        raise SecurityViolationError(f"同源接口沙盒拦截：禁止协议相对跨域路径 {raw!r}")

    if raw.startswith("/"):
        resolved = page_origin + raw
    elif "://" in raw:
        target_origin = extract_url_origin(raw)
        if target_origin != page_origin:
            raise SecurityViolationError(
                f"同源接口沙盒拦截：禁止跨源请求 {raw!r}（当前标签页同源域为 {page_origin!r}）"
            )
        resolved = raw
    else:
        resolved = urljoin(current_page_url, raw)
        if extract_url_origin(resolved) != page_origin:
            raise SecurityViolationError(
                f"同源接口沙盒拦截：解析后地址 {resolved!r} 超出当前同源域 {page_origin!r}"
            )

    p = urlparse(resolved)
    path_key = p.path or "/"
    return page_origin, resolved, path_key


def sample_human_api_interval_sec(
    median_sec: float = 0.58,
    sigma: float = 0.34,
    min_sec: float = 0.32,
    max_sec: float = 1.25,
    rng: random.Random | None = None,
) -> float:
    r = rng or random
    val = math.exp(r.gauss(math.log(max(0.05, float(median_sec))), float(sigma)))
    return round(max(float(min_sec), min(float(max_sec), val)), 4)


def compute_dom_snapshot_diff(prev_snap: dict[str, Any] | None, curr_snap: dict[str, Any]) -> dict[str, Any]:
    if (
        not prev_snap
        or not isinstance(prev_snap, dict)
        or not curr_snap.get("url")
        or prev_snap.get("url") != curr_snap.get("url")
        or "elements" not in curr_snap
        or "elements" not in prev_snap
    ):
        return curr_snap

    prev_map: dict[str, tuple[str, str, str, str]] = {}
    for el in prev_snap.get("elements") or []:
        ref = str(el.get("ref", ""))
        if ref:
            prev_map[ref] = (
                str(el.get("tag", "")),
                str(el.get("type", "")),
                str(el.get("role", "")),
                str(el.get("label", "")),
            )

    curr_elements = curr_snap.get("elements") or []
    curr_refs: set[str] = set()
    changed_elements: list[dict[str, Any]] = []
    unchanged_count = 0

    for el in curr_elements:
        ref = str(el.get("ref", ""))
        curr_refs.add(ref)
        sig = (
            str(el.get("tag", "")),
            str(el.get("type", "")),
            str(el.get("role", "")),
            str(el.get("label", "")),
        )
        if prev_map.get(ref) == sig:
            unchanged_count += 1
        else:
            changed_elements.append(el)

    removed_refs = [r for r in prev_map if r not in curr_refs]
    prev_txt = str(prev_snap.get("text_excerpt", ""))
    curr_txt = str(curr_snap.get("text_excerpt", ""))

    if curr_elements and (len(changed_elements) > max(25, int(len(curr_elements) * 0.75))):
        return curr_snap

    out: dict[str, Any] = {
        "title": curr_snap.get("title", ""),
        "url": curr_snap.get("url", ""),
        "backend": curr_snap.get("backend", ""),
        "tab_id": curr_snap.get("tab_id", "default"),
        "incremental_diff": True,
        "element_count": curr_snap.get("element_count", len(curr_elements)),
        "unchanged_element_count": unchanged_count,
        "changed_elements": changed_elements,
    }
    if removed_refs:
        out["removed_refs"] = removed_refs[:40]
    if curr_txt == prev_txt:
        out["text_unchanged"] = True
    else:
        out["text_excerpt"] = curr_txt[:1800]
    if "open_tabs" in curr_snap:
        out["open_tabs"] = curr_snap["open_tabs"]
    return out
