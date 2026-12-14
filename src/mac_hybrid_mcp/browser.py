"""通用多浏览器统一调度管理器、AI 托管标签白名单注册表、同源防限流节拍器与向后兼容门面。"""

from __future__ import annotations
import math
import random

import copy
import inspect
import re
import sys
import threading
import time
from email.utils import parsedate_to_datetime
from functools import wraps
from pathlib import Path
from typing import Any, Callable

from . import control_strings
from .browser_cache import (
    _BoundedSnapshotLRU,
    _SnapshotByteBudget,
    _TrackedPageDict,
    _measure_snapshot_utf8_bytes,
)
from .browser_cdp import CDPPlaywrightBackend
from .browser_chromium_discovery import (
    _build_inpage_async_fetch_js,
    _build_safari_sync_xhr_js,
    _default_chromium_user_data_dirs,
    _is_devtools_port_valid_for_udir,
    _is_pid_alive,
    _is_port_owned_by_chromium_channel,
    _is_same_cdp_endpoint_url,
    _normalize_ref,
    _parse_chromium_singleton_lock_pid,
    _prepare_fetch_body_and_headers,
    _probe_local_port,
    _truncate_fetch_payload,
    detect_latest_chromium_profile,
    discover_local_chromium_cdp_ws,
    is_real_chromium_remote_debugging_enabled,
    match_tab_by_query,
    sync_latest_chromium_profile,
)
from .browser_dom_js import (
    ALLOWED_BROWSER_SCHEMES,
    _DOM_SNAPSHOT_JS,
    _DOM_SNAPSHOT_JS_TEMPLATE,
    _EGOLITE_INPAGE_SHIELD_SYNC_JS,
    _FIND_DEEP_ELEMENT_JS_FN,
    _build_check_ref_exists_js,
    build_dom_snapshot_js,
    compute_dom_snapshot_diff,
    extract_url_origin,
    match_rehydrated_element_ref,
    sample_human_api_interval_sec,
    validate_safe_browser_url,
    validate_same_origin_fetch_url,
)
from .browser_ego import EgoBrowserBackend
from .browser_flow_actions import (
    EXTENDED_ACTION_TYPES,
    build_ego_batch_script_js,
    execute_cdp_download_click,
    execute_cdp_extended_action_async,
    execute_cdp_smart_upload,
    resolve_action_download_path,
)
from .browser_jxa_helpers import (
    build_chrome_ai_tab_group_jxa,
    build_safari_dedicated_new_tab_jxa,
)
from .browser_safari import SafariJXABackend
from .browser_v126_ext import (
    CHROMIUM_CHANNEL_SPECS,
    build_ego_space_bootstrap_js,
    build_ego_subprocess_env,
    detect_running_macos_browsers,
    discover_dynamic_chromium_user_data_dirs,
    discover_ego_browser_cli,
    discover_installed_macos_browsers,
    list_chromium_profiles,
    match_profile_record,
    normalize_browser_backend_and_channel,
    parse_universal_selector,
    resolve_dynamic_chromium_channel_spec,
    resolve_playwright_universal_locator,
    select_smart_browser_backend,
    to_ego_selector_string,
)
from .presence import HumanYieldInterrupt
from .security import SecurityGateway, SecurityViolationError
from .session_mux import (
    resolve_dom_ref_attr,
    resolve_effective_session_id,
    resolve_namespaced_tab_id,
)

class ManagedTabRegistry:
    """AI 托管临时标签页生命周期与用户自有标签页白名单保护注册表（纯 Python 可单测）：
    - 仅由 AI `new_tab` 创建的标签页会被登记为托管页（`ai_managed=True`）；
    - 用户原本自己打开的标签页进入永久白名单（`protect_user_tab`），自动 GC 与 `cleanup_ai_tabs` 物理跳过一切用户标签；
    - 支持超过 `max_managed_tabs`（默认 6）自动按 LRU 淘汰最旧闲置页，或超过 `idle_ttl_sec`（默认 600s）自动过期回收。
    """

    def __init__(
        self,
        max_managed_tabs: int = 6,
        idle_ttl_sec: float = 600.0,
        clock_fn: Callable[[], float] = time.monotonic,
    ):
        self.max_managed_tabs = max(1, int(max_managed_tabs))
        self.idle_ttl_sec = max(10.0, float(idle_ttl_sec))
        self._clock = clock_fn
        self._lock = threading.RLock()
        self._user_whitelist: set[str] = set()
        # key: (backend, slot_tab_id) -> metadata dict
        self._managed: dict[tuple[str, str], dict[str, Any]] = {}

    def protect_user_tab(self, backend: str, native_identity: str) -> None:
        if not native_identity:
            return
        with self._lock:
            self._user_whitelist.add(f"{backend}:{native_identity}")

    def is_user_protected(self, backend: str, native_identity: str) -> bool:
        if not native_identity:
            return False
        with self._lock:
            return f"{backend}:{native_identity}" in self._user_whitelist

    def register_ai_tab(
        self,
        backend: str,
        slot_tab_id: str,
        session_id: str,
        native_identity: str = "",
        meta: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """登记一个新创建的 AI 托管标签页，并返回因此触发配额/TTL 淘汰的待关闭旧托管条目列表。"""
        now = self._clock()
        with self._lock:
            if native_identity and self.is_user_protected(backend, native_identity):
                return []
            key = (str(backend), str(slot_tab_id))
            self._managed[key] = {
                "backend": str(backend),
                "slot_tab_id": str(slot_tab_id),
                "session_id": str(session_id or "local"),
                "native_identity": str(native_identity or ""),
                "created_ts": now,
                "last_used_ts": now,
                "meta": dict(meta or {}),
            }
            return self._pop_expired_and_overflow_locked(exclude_key=key)

    def touch(self, backend: str, slot_tab_id: str) -> list[dict[str, Any]]:
        now = self._clock()
        key = (str(backend), str(slot_tab_id))
        with self._lock:
            entry = self._managed.get(key)
            if entry is not None:
                entry["last_used_ts"] = now
            return self._pop_expired_and_overflow_locked(exclude_key=key)

    def unregister(self, backend: str, slot_tab_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._managed.pop((str(backend), str(slot_tab_id)), None)

    def pop_cleanup_targets(self, backend: str = "", scope: str = "session", session_id: str = "local") -> list[dict[str, Any]]:
        sc = (scope or "session").strip().lower()
        with self._lock:
            to_pop: list[tuple[str, str]] = []
            for k, entry in self._managed.items():
                if backend and entry["backend"] != backend:
                    continue
                if entry["native_identity"] and self.is_user_protected(entry["backend"], entry["native_identity"]):
                    continue
                if sc == "all" or entry["session_id"] == session_id:
                    to_pop.append(k)
            return [self._managed.pop(k) for k in to_pop]

    def _pop_expired_and_overflow_locked(self, exclude_key: tuple[str, str] | None = None) -> list[dict[str, Any]]:
        now = self._clock()
        evicted: list[dict[str, Any]] = []

        # 1) 先清理超过 idle_ttl_sec 的闲置临时标签页
        expired_keys = [
            k
            for k, entry in self._managed.items()
            if k != exclude_key
            and (now - float(entry["last_used_ts"]) > self.idle_ttl_sec)
            and not (entry["native_identity"] and self.is_user_protected(entry["backend"], entry["native_identity"]))
        ]
        for k in expired_keys:
            item = self._managed.pop(k)
            item["evict_reason"] = "idle_ttl_expired"
            evicted.append(item)

        # 2) 若存活 AI 托管页仍超过 max_managed_tabs，按 LRU 淘汰最久未使用的标签页
        while len(self._managed) > self.max_managed_tabs:
            candidates = [
                (float(entry["last_used_ts"]), k)
                for k, entry in self._managed.items()
                if k != exclude_key
                and not (entry["native_identity"] and self.is_user_protected(entry["backend"], entry["native_identity"]))
            ]
            if not candidates:
                break
            candidates.sort(key=lambda pair: pair[0])
            _, oldest_key = candidates[0]
            item = self._managed.pop(oldest_key)
            item["evict_reason"] = "max_ai_tabs_lru"
            evicted.append(item)

        return evicted

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "managed_count": len(self._managed),
                "max_managed_tabs": self.max_managed_tabs,
                "idle_ttl_sec": self.idle_ttl_sec,
                "protected_user_tab_count": len(self._user_whitelist),
                "managed_slots": [
                    {
                        "backend": v["backend"],
                        "slot_tab_id": v["slot_tab_id"],
                        "session_id": v["session_id"],
                    }
                    for v in self._managed.values()
                ],
            }


class SameOriginApiPacer:
    """同源接口拟人节拍器、GET 短缓存去重与 429/Retry-After 自动退避熔断器（纯 Python 可单测）。"""

    _BACKOFF_STEPS_SEC: tuple[float, ...] = (8.0, 20.0, 45.0, 90.0)

    def __init__(
        self,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        default_get_cache_ttl_sec: float = 3.0,
        idle_instant_threshold_sec: float = 1.05,
        rng: random.Random | None = None,
    ):
        self._clock = clock_fn
        self._sleep = sleep_fn
        self.default_get_cache_ttl_sec = float(default_get_cache_ttl_sec)
        self.idle_instant_threshold_sec = float(idle_instant_threshold_sec)
        self._rng = rng or random.Random()
        self._lock = threading.RLock()
        self._last_request_ts: dict[str, float] = {}
        self._origin_cooldown_until: dict[str, float] = {}
        self._endpoint_cooldown_until: dict[tuple[str, str], float] = {}
        self._rate_limit_strikes: dict[tuple[str, str], int] = {}
        self._get_cache: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}

    def check_cooldown(self, origin: str, path_key: str) -> float:
        now = self._clock()
        with self._lock:
            rem_origin = self._origin_cooldown_until.get(origin, 0.0) - now
            rem_ep = self._endpoint_cooldown_until.get((origin, path_key), 0.0) - now
            rem = max(0.0, rem_origin, rem_ep)
            return math.ceil(rem * 100) / 100

    def get_cached(self, origin: str, resolved_url: str, headers_sig: str) -> dict[str, Any] | None:
        now = self._clock()
        key = (origin, resolved_url, headers_sig)
        with self._lock:
            hit = self._get_cache.get(key)
            if hit is None:
                return None
            exp_ts, payload = hit
            if now <= exp_ts:
                cloned = copy.deepcopy(payload)
                cloned["cached"] = True
                cloned["paced_delay_ms"] = 0
                return cloned
            self._get_cache.pop(key, None)
            return None

    def invalidate_origin_cache(self, origin: str) -> None:
        with self._lock:
            stale_keys = [k for k in self._get_cache if k[0] == origin]
            for k in stale_keys:
                self._get_cache.pop(k, None)

    def acquire_human_pace(self, origin: str, human_pace: bool = True) -> float:
        with self._lock:
            now = self._clock()
            last_ts = self._last_request_ts.get(origin)
            wait_sec = 0.0
            if human_pace and last_ts is not None:
                elapsed = now - last_ts
                if elapsed < self.idle_instant_threshold_sec:
                    target_gap = sample_human_api_interval_sec(rng=self._rng)
                    if elapsed < target_gap:
                        wait_sec = target_gap - elapsed
            if wait_sec > 0.001:
                self._last_request_ts[origin] = now + wait_sec
            else:
                self._last_request_ts[origin] = now

        if wait_sec > 0.001:
            self._sleep(wait_sec)
        return round(wait_sec * 1000.0, 1)

    @staticmethod
    def _parse_retry_after_seconds(retry_after_raw: str) -> float | None:
        s = str(retry_after_raw or "").strip()
        if not s:
            return None
        try:
            val = float(s)
            if math.isfinite(val) and 0 <= val <= 10**12:
                return max(1.0, val)
        except ValueError:
            try:
                return max(1.0, parsedate_to_datetime(s).timestamp() - time.time())
            except (TypeError, ValueError, OverflowError, OSError):
                pass
        return None

    def record_response(
        self,
        origin: str,
        path_key: str,
        resolved_url: str,
        method: str,
        headers_sig: str,
        status: int,
        retry_after_header: str,
        response_record: dict[str, Any],
        cache_ttl_sec: float | None = None,
    ) -> dict[str, Any]:
        now = self._clock()
        m_up = method.upper()
        ttl = self.default_get_cache_ttl_sec if cache_ttl_sec is None else float(cache_ttl_sec)

        with self._lock:
            if m_up != "GET":
                self.invalidate_origin_cache(origin)

            if status in (429, 503):
                ep_key = (origin, path_key)
                strikes = self._rate_limit_strikes.get(ep_key, 0)
                self._rate_limit_strikes[ep_key] = strikes + 1

                parsed_ra = self._parse_retry_after_seconds(retry_after_header)
                if parsed_ra is not None:
                    cooldown = parsed_ra
                    self._origin_cooldown_until[origin] = max(self._origin_cooldown_until.get(origin, 0.0), now + cooldown)
                else:
                    base = self._BACKOFF_STEPS_SEC[min(strikes, len(self._BACKOFF_STEPS_SEC) - 1)]
                    cooldown = round(base * self._rng.uniform(0.85, 1.20), 2)
                    self._endpoint_cooldown_until[ep_key] = max(self._endpoint_cooldown_until.get(ep_key, 0.0), now + cooldown)
                    self._origin_cooldown_until[origin] = max(self._origin_cooldown_until.get(origin, 0.0), now + 1.2)

                response_record["rate_limited"] = True
                response_record["cooldown_sec"] = round(cooldown, 2)
                response_record["hint"] = (
                    f"服务端返回 HTTP {status} 限流，本地防限流熔断器已自动锁定该接口 {cooldown:.1f} 秒；"
                    "请勿在冷却期内重复暴力重试。"
                )
                return response_record

            if 200 <= status < 300:
                self._rate_limit_strikes.pop((origin, path_key), None)
                if m_up == "GET" and ttl > 0:
                    if len(self._get_cache) >= 128:
                        self._get_cache.pop(next(iter(self._get_cache)))
                    self._get_cache[(origin, resolved_url, headers_sig)] = (now + ttl, copy.deepcopy(response_record))
        return response_record


def _is_cleanup_only_actions(actions: Any) -> bool:
    return bool(
        isinstance(actions, (list, tuple))
        and actions
        and all(isinstance(a, dict) and str(a.get("type", "")).strip().lower() == "cleanup_ai_tabs" for a in actions)
    )


def _serialized_browser_call(fn):
    """Serialize calls for the same slot, including aliases of shared tabs."""
    signature = inspect.signature(fn)

    @wraps(fn)
    def guarded(self, *args, **kwargs):
        params = signature.bind(self, *args, **kwargs).arguments
        skip_avail = fn.__name__ == "execute_actions" and _is_cleanup_only_actions(params.get("actions"))
        with self.slot_lock(params.get("tab_id", "default"), params.get("backend", ""), params.get("session_id", "")):
            if not skip_avail:
                self.check_available()
            return fn(self, *args, **kwargs)
    return guarded


class BrowserManager:
    MAX_SNAPSHOT_SLOTS = 64
    MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024

    def __init__(
        self,
        preferred: str,
        cdp_endpoint: str,
        state_dir: Path,
        security: SecurityGateway,
        upload_resolver: Callable[[str | dict[str, Any]], Path] | None = None,
        download_resolver: Callable[[str | dict[str, Any]], Path] | None = None,
        dedicated_ai_window: bool = True,
        max_ai_tabs: int = 6,
        ai_tab_ttl_sec: float = 600.0,
    ):
        self.preferred = preferred
        self.cdp_endpoint = cdp_endpoint
        self.state_dir = state_dir
        self.security = security
        self.upload_resolver = upload_resolver
        self.download_resolver = download_resolver
        self.dedicated_ai_window = bool(dedicated_ai_window)
        self.api_pacer = SameOriginApiPacer()
        self.tab_registry = ManagedTabRegistry(max_managed_tabs=max_ai_tabs, idle_ttl_sec=ai_tab_ttl_sec)
        self._cdp = CDPPlaywrightBackend(
            cdp_endpoint,
            state_dir / ".browser_profile",
            upload_resolver=upload_resolver,
            download_resolver=download_resolver,
            api_pacer=self.api_pacer,
            tab_registry=self.tab_registry,
            dedicated_ai_window=self.dedicated_ai_window,
        )
        self._safari = SafariJXABackend(
            api_pacer=self.api_pacer,
            tab_registry=self.tab_registry,
            dedicated_ai_window=self.dedicated_ai_window,
        )
        ego_bin = discover_ego_browser_cli()
        self._ego = (
            EgoBrowserBackend(
                ego_bin,
                tab_registry=self.tab_registry,
                api_pacer=self.api_pacer,
                upload_resolver=upload_resolver,
                download_resolver=download_resolver,
            )
            if ego_bin
            else None
        )
        self._state_lock = threading.RLock()
        self._slots = [threading.RLock() for _ in range(64)]
        self._safari_lock = threading.RLock()
        self.check_available: Callable[[], None] = lambda: None
        self._safari.check_available = self._cdp.check_available = lambda: self.check_available()
        self._cdp_pools: dict[tuple[str, str], CDPPlaywrightBackend] = {}
        self._slot_target_affinity: dict[str, tuple[int, str, str, CDPPlaywrightBackend]] = {}
        self._affinity_seq: int = 0
        self._cdp._on_slot_bound = self._record_pool_slot_activity
        self._snapshot_budget = _SnapshotByteBudget(self.MAX_SNAPSHOT_BYTES)
        self._last_snapshots: _BoundedSnapshotLRU = _BoundedSnapshotLRU(
            max_slots=self.MAX_SNAPSHOT_SLOTS,
            max_bytes=self.MAX_SNAPSHOT_BYTES,
            shared_budget=self._snapshot_budget,
        )
        self._armed_prefetch: dict[tuple[str, ...], bool] = {}
        self._prefetched_snapshots: _BoundedSnapshotLRU = _BoundedSnapshotLRU(
            max_slots=self.MAX_SNAPSHOT_SLOTS,
            max_bytes=self.MAX_SNAPSHOT_BYTES,
            shared_budget=self._snapshot_budget,
        )

    @staticmethod
    def _has_playwright() -> bool:
        try:
            import importlib.util

            return importlib.util.find_spec("playwright") is not None
        except Exception:
            return False

    def _select_backend_and_channel(self, override: str = "") -> tuple[str, str]:
        return select_smart_browser_backend(
            override=override,
            preferred=self.preferred,
            default_channel=self.cdp_endpoint or "chrome",
            has_playwright=self._has_playwright(),
            has_ego=(self._ego is not None),
        )

    def _select_backend_name(self, override: str = "") -> str:
        return self._select_backend_and_channel(override)[0]

    def _resolve_slot_and_attr(self, tab_id: str, session_id: str = "") -> tuple[str, str, str]:
        eff_sid = resolve_effective_session_id(session_id)
        eff_slot = resolve_namespaced_tab_id(tab_id, eff_sid)
        ref_attr = resolve_dom_ref_attr(eff_sid)
        return eff_sid, eff_slot, ref_attr

    def _record_pool_slot_activity(self, pool: CDPPlaywrightBackend, eff_slot: str) -> None:
        with self._state_lock:
            self._affinity_seq += 1
            ch = str(pool.endpoint or "chrome").strip()
            prof = str(pool.preferred_profile or "").strip().lower()
            self._slot_target_affinity[eff_slot] = (self._affinity_seq, ch, prof, pool)

    def _make_prefetch_key(self, b: str, chan: str, profile: str, eff_slot: str) -> tuple[str, str, str, str]:
        eff_chan = (chan or self.cdp_endpoint or "chrome").strip().lower() if b == "cdp" else b
        return (b, eff_chan, str(profile or "").strip().lower(), eff_slot)

    @staticmethod
    def build_target_quad(
        channel: str,
        profile: str,
        session_id: str,
        tab_id: str,
    ) -> tuple[str, str, str, str]:
        _, norm_ch = normalize_browser_backend_and_channel(channel or "chrome", default_channel="chrome")
        eff_sid = resolve_effective_session_id(session_id)
        raw_tab = str(tab_id or "default").strip() or "default"
        prefix = f"{eff_sid}:"
        if raw_tab.startswith(prefix):
            raw_tab = raw_tab[len(prefix) :]
        return (norm_ch or "chrome", str(profile or "").strip().lower(), eff_sid, raw_tab)

    def slot_lock(self, tab_id: str, backend: str, session_id: str = "", profile: str = ""):
        b, chan = self._select_backend_and_channel(backend)
        if b == "safari":
            return self._safari_lock
        _, slot, _ = self._resolve_slot_and_attr(tab_id, session_id)
        key = self._make_prefetch_key(b, chan, profile, slot)
        return self._slots[hash(key) % len(self._slots)]

    def arm_post_snapshot_prefetch(
        self,
        tab_id: str = "default",
        backend: str = "",
        session_id: str = "",
        profile: str = "",
    ) -> None:
        b, chan = self._select_backend_and_channel(backend)
        _, eff_slot, _ = self._resolve_slot_and_attr(tab_id, session_id)
        with self._state_lock:
            self._armed_prefetch[self._make_prefetch_key(b, chan, profile, eff_slot)] = True

    def has_prefetched_snapshot(
        self,
        tab_id: str = "default",
        backend: str = "",
        session_id: str = "",
        profile: str = "",
    ) -> bool:
        b, chan = self._select_backend_and_channel(backend)
        _, eff_slot, _ = self._resolve_slot_and_attr(tab_id, session_id)
        with self._state_lock:
            hit = self._prefetched_snapshots.get(self._make_prefetch_key(b, chan, profile, eff_slot))
            return bool(hit is not None and (time.monotonic() - hit[0] <= 1.5))

    @property
    def _last_snapshot_total_bytes(self) -> int:
        return self._snapshot_budget.total_bytes

    def reap_idle_cdp_pools(self, idle_ttl_sec: float | None = None) -> int:
        """自动回收无活跃标签且闲置超时的副浏览器连接池，释放后台事件循环线程与 Playwright 驱动进程。"""
        ttl = max(1.0, float(self.tab_registry.idle_ttl_sec if idle_ttl_sec is None else idle_ttl_sec))
        now = time.monotonic()
        to_close: list[CDPPlaywrightBackend] = []
        with self._state_lock:
            for key, pool in list(self._cdp_pools.items()):
                last_u = float(getattr(pool, "_last_used_mono", now))
                if not pool.has_active_open_pages() and (now - last_u) >= ttl:
                    self._cdp_pools.pop(key, None)
                    to_close.append(pool)
                    for slot_k, aff in list(self._slot_target_affinity.items()):
                        if aff[3] is pool:
                            self._slot_target_affinity.pop(slot_k, None)
        for pool in to_close:
            try:
                pool.shutdown(timeout=2.0)
            except Exception:
                pass
        return len(to_close)

    def shutdown(self) -> None:
        """幂等关闭所有浏览器连接池并清空快照缓存。"""
        pools = self.iter_cdp_backends()
        with self._state_lock:
            self._cdp_pools.clear()
            self._slot_target_affinity.clear()
        self.evict_snapshot_cache(clear_all=True)
        for pool in pools:
            if hasattr(pool, "shutdown"):
                try:
                    pool.shutdown(timeout=2.0)
                except Exception:
                    pass

    def iter_cdp_backends(self) -> list[CDPPlaywrightBackend]:
        with self._state_lock:
            seen: set[int] = {id(self._cdp)}
            pools: list[CDPPlaywrightBackend] = [self._cdp]
            for p in self._cdp_pools.values():
                if id(p) not in seen:
                    seen.add(id(p))
                    pools.append(p)
            return pools

    def list_open_cdp_targets(self, tab_id: str = "", session_id: str = "") -> list[dict[str, str]]:
        '''按 `(channel, profile, session_id, tab_id)` 四元组列出当前所有连接池中的活跃页面。'''
        want_slot = ""
        if tab_id:
            _, want_slot, _ = self._resolve_slot_and_attr(tab_id, session_id)
        elif session_id:
            eff_sid = resolve_effective_session_id(session_id)
            want_prefix = f"{eff_sid}:" if eff_sid not in ("", "local") else ""
        else:
            want_prefix = ""
        items: list[dict[str, str]] = []
        for pool in self.iter_cdp_backends():
            ch = str(pool.endpoint or "chrome")
            prof = str(pool.preferred_profile or "").strip().lower()
            for slot_k, page in list(pool._pages.items()):
                if page is None or page.is_closed():
                    continue
                if want_slot and slot_k != want_slot:
                    continue
                if not want_slot and want_prefix and not slot_k.startswith(want_prefix):
                    continue
                if ":" in slot_k and not slot_k.startswith("shared:"):
                    sid_part, tab_part = slot_k.split(":", 1)
                else:
                    sid_part, tab_part = "local", slot_k
                items.append(
                    {
                        "channel": ch,
                        "profile": prof,
                        "session_id": sid_part,
                        "tab_id": tab_part,
                        "slot": slot_k,
                        "url": str(getattr(page, "url", "") or ""),
                    }
                )
        return items

    def find_cdp_page_and_pool(
        self,
        eff_slot: str,
        *,
        channel: str = "",
        profile: str = "",
    ) -> tuple[CDPPlaywrightBackend | None, Any]:
        req_ch = ""
        if channel and channel.strip().lower() not in ("", "auto", "cdp"):
            _, norm_ch = normalize_browser_backend_and_channel(channel, default_channel=self.cdp_endpoint or "chrome")
            req_ch = norm_ch
        req_prof = str(profile or "").strip().lower()

        matches: list[tuple[CDPPlaywrightBackend, Any]] = []
        for pool in self.iter_cdp_backends():
            p_end = str(pool.endpoint or "chrome")
            p_prof = str(pool.preferred_profile or "").strip().lower()
            if req_ch:
                if p_end != req_ch and not _is_same_cdp_endpoint_url(req_ch, p_end):
                    continue
            if req_prof and p_prof != req_prof:
                continue
            page = pool._pages.get(eff_slot)
            if page is not None and not page.is_closed():
                matches.append((pool, page))

        if not matches:
            return None, None
        if len(matches) == 1:
            return matches[0]

        with self._state_lock:
            aff = self._slot_target_affinity.get(eff_slot)
        if aff is not None:
            aff_pool = aff[3]
            for pool, page in matches:
                if pool is aff_pool:
                    return pool, page
        return matches[-1]

    def set_cdp_takeover_state(self, takeover: bool, window_id: int | None = None) -> None:
        for pool in self.iter_cdp_backends():
            if hasattr(pool, "set_takeover_state"):
                if window_id is None:
                    pool.set_takeover_state(bool(takeover))
                else:
                    pool.set_takeover_state(bool(takeover), window_id=window_id)

    def dismiss_cdp_shields(self, *, stopped: bool = False) -> None:
        for pool in self.iter_cdp_backends():
            if hasattr(pool, "dismiss_shields"):
                if stopped:
                    pool.dismiss_shields(stopped=True)
                else:
                    pool.dismiss_shields()

    def set_cdp_use_native_window_shield(self, enabled: bool) -> None:
        flag = bool(enabled)
        for pool in self.iter_cdp_backends():
            pool.use_native_window_shield = flag

    def _get_cdp_backend(self, channel_hint: str = "", profile: str = "") -> CDPPlaywrightBackend:
        self.reap_idle_cdp_pools()
        _, norm_ch = normalize_browser_backend_and_channel(channel_hint or self.cdp_endpoint or "chrome", default_channel=self.cdp_endpoint or "chrome")
        eff_ch = norm_ch or str(self._cdp.endpoint or "chrome")
        clean_prof = str(profile or "").strip()
        if str(self._cdp.endpoint).startswith(("ws://", "wss://", "http://", "https://")):
            if (
                channel_hint
                and eff_ch not in ("", "auto", "chrome", "cdp")
                and not _is_same_cdp_endpoint_url(eff_ch, str(self._cdp.endpoint))
                and not _is_same_cdp_endpoint_url(channel_hint, str(self._cdp.endpoint))
            ):
                raise RuntimeError(f"当前 CDP 端点已固定为 {self._cdp.endpoint}，无法切换至 {eff_ch!r}")
            return self._cdp

        with self._state_lock:
            same_ch = (eff_ch == self._cdp.endpoint)
            same_prof = (not clean_prof) or (clean_prof == self._cdp.preferred_profile)
            if same_ch and same_prof:
                return self._cdp
            if not self._cdp.has_active_open_pages() and not self._cdp_pools:
                self._cdp.configure_target(channel_hint=eff_ch, profile=clean_prof)
                return self._cdp
            pool_key = (eff_ch, clean_prof.lower())
            existing = self._cdp_pools.get(pool_key)
            if existing is not None:
                return existing
            slug = re.sub(r"[^a-z0-9]+", "_", f"{eff_ch}_{clean_prof}".lower()).strip("_") or eff_ch
            pool = CDPPlaywrightBackend(
                eff_ch,
                self.state_dir / f".browser_profile_{slug}",
                upload_resolver=self.upload_resolver,
                download_resolver=self.download_resolver,
                api_pacer=self.api_pacer,
                tab_registry=self.tab_registry,
                dedicated_ai_window=self.dedicated_ai_window,
            )
            pool.preferred_profile = clean_prof
            pool.check_available = lambda: self.check_available()
            pool.on_shield_event = self._cdp.on_shield_event
            pool.on_cdp_approval_needed = self._cdp.on_cdp_approval_needed
            pool.use_native_window_shield = self._cdp.use_native_window_shield
            pool._on_slot_bound = self._record_pool_slot_activity
            self._cdp_pools[pool_key] = pool
            return pool

    def evict_snapshot_cache(
        self,
        tab_id: str = "",
        backend: str = "",
        session_id: str = "",
        clear_all: bool = False,
    ) -> int:
        removed = 0
        with self._state_lock:
            if clear_all:
                removed = len(self._last_snapshots) + len(self._prefetched_snapshots)
                self._last_snapshots.clear()
                self._prefetched_snapshots.clear()
                self._armed_prefetch.clear()
                return removed
            prefix = f"{session_id}:" if session_id and session_id not in ("local", "default") else ""
            target_slot = resolve_namespaced_tab_id(tab_id, session_id) if (tab_id and session_id) else tab_id
            for k in list(self._last_snapshots.keys()):
                slot_part = str(k[-1])
                b_part = str(k[0])
                match_b = (not backend) or (b_part == backend)
                match_s = (
                    (bool(target_slot) and slot_part == target_slot)
                    or (bool(prefix) and not tab_id and slot_part.startswith(prefix))
                )
                if match_b and match_s:
                    self._last_snapshots.pop(k, None)
                    removed += 1
            for k in list(self._prefetched_snapshots.keys()):
                slot_part = str(k[-1])
                b_part = str(k[0])
                match_b = (not backend) or (b_part == backend)
                if match_b and ((bool(target_slot) and slot_part == target_slot) or (bool(prefix) and not tab_id and slot_part.startswith(prefix))):
                    self._prefetched_snapshots.pop(k, None)
                    removed += 1
        return removed

    def format_snapshot_output(
        self,
        raw_snap: dict[str, Any],
        tab_id: str = "default",
        backend: str = "",
        incremental: bool = False,
        channel: str = "",
        profile: str = "",
    ) -> dict[str, Any]:
        b = str(raw_snap.get("backend") or self._select_backend_name(backend))
        key = (b, channel, profile.strip().lower(), tab_id) if (channel or profile) else (b, tab_id)
        with self._state_lock:
            prev = self._last_snapshots.get(key)
            if prev is not None:
                self._last_snapshots.move_to_end(key)
            if "elements" in raw_snap:
                self._last_snapshots[key] = copy.deepcopy(raw_snap)
        if incremental and prev is not None:
            return compute_dom_snapshot_diff(prev, raw_snap)
        return raw_snap

    @_serialized_browser_call
    def snapshot(
        self,
        tab_id: str = "default",
        list_tabs: bool = True,
        switch_to_tab: str = "",
        backend: str = "",
        incremental: bool = False,
        session_id: str = "",
        profile: str = "",
        scope: str = "viewport",
    ) -> dict[str, Any]:
        b, chan = self._select_backend_and_channel(backend)
        eff_sid, eff_slot, ref_attr = self._resolve_slot_and_attr(tab_id, session_id)
        key = self._make_prefetch_key(b, chan, profile, eff_slot)

        if not switch_to_tab and not list_tabs and scope == "viewport":
            with self._state_lock:
                prefetched = self._prefetched_snapshots.pop(key, None)
            if prefetched is not None and (time.monotonic() - prefetched[0] <= 1.5):
                out_p = self.format_snapshot_output(prefetched[1], tab_id=eff_slot, backend=b, incremental=incremental)
                if eff_sid not in ("", "local"):
                    out_p["session_id"] = eff_sid
                return out_p

        if b == "safari":
            raw = self._safari.snapshot(tab_id=eff_slot, list_tabs=list_tabs, switch_to_tab=switch_to_tab, ref_attr=ref_attr)
            out = self.format_snapshot_output(raw, tab_id=eff_slot, backend=b, incremental=incremental)
            if eff_sid not in ("", "local"):
                out["session_id"] = eff_sid
            return out
        if b == "ego" and self._ego is not None:
            raw = self._ego.snapshot(
                tab_id=eff_slot,
                list_tabs=list_tabs,
                switch_to_tab=switch_to_tab,
                ref_attr=ref_attr,
                session_id=eff_sid,
                profile=profile,
                scope=scope,
            )
            out = self.format_snapshot_output(raw, tab_id=eff_slot, backend=b, incremental=incremental, profile=profile)
            if eff_sid not in ("", "local"):
                out["session_id"] = eff_sid
            return out
        cdp_pool = self._get_cdp_backend(chan, profile)
        cdp_pool.touch_activity()
        self._record_pool_slot_activity(cdp_pool, eff_slot)
        raw = cdp_pool.snapshot(tab_id=eff_slot, list_tabs=list_tabs, switch_to_tab=switch_to_tab, ref_attr=ref_attr, scope=scope)
        out = self.format_snapshot_output(raw, tab_id=eff_slot, backend=b, incremental=incremental, channel=chan, profile=profile)
        if eff_sid not in ("", "local"):
            out["session_id"] = eff_sid
        return out

    @_serialized_browser_call
    def execute_actions(
        self,
        actions: list[dict[str, Any]],
        tab_id: str = "default",
        backend: str = "",
        session_id: str = "",
        profile: str = "",
    ) -> list[dict[str, Any]]:
        self.security.check_mutation_allowed("browser automation")
        b, chan = self._select_backend_and_channel(backend)
        eff_sid, eff_slot, ref_attr = self._resolve_slot_and_attr(tab_id, session_id)
        key = self._make_prefetch_key(b, chan, profile, eff_slot)
        with self._state_lock:
            want_prefetch = self._armed_prefetch.pop(key, False)

        cdp_pool = self._get_cdp_backend(chan, profile) if b == "cdp" else self._cdp
        if b == "cdp":
            cdp_pool.touch_activity()
        self._record_pool_slot_activity(cdp_pool, eff_slot)

        if b == "ego" and self._ego is not None and self._ego.can_batch_actions(actions):
            try:
                batch_res, batch_snap = self._ego.execute_actions_batch(
                    actions,
                    tab_id=eff_slot,
                    session_id=eff_sid,
                    ref_attr=ref_attr,
                    profile=profile,
                    include_snapshot=want_prefetch,
                )
                if any(str(a.get("type", "")).strip().lower() in ("close_tab", "cleanup_ai_tabs") for a in actions):
                    self.evict_snapshot_cache(tab_id=tab_id, session_id=eff_sid)
                elif batch_snap is not None:
                    with self._state_lock:
                        self._prefetched_snapshots[key] = (time.monotonic(), batch_snap)
                        while len(self._prefetched_snapshots) > self.MAX_SNAPSHOT_SLOTS:
                            self._prefetched_snapshots.popitem(last=False)
                return batch_res
            except Exception as e:
                return [{"index": 0, "backend": b, "ok": False, "type": actions[0].get("type"), "error": str(e)}]

        if b == "safari" and self._safari.can_batch_actions(actions, include_snapshot=want_prefetch):
            try:
                batch_res, batch_snap = self._safari.execute_actions_batch(
                    actions,
                    tab_id=eff_slot,
                    include_snapshot=want_prefetch,
                    ref_attr=ref_attr,
                )
                if batch_snap is not None:
                    with self._state_lock:
                        self._prefetched_snapshots[key] = (time.monotonic(), batch_snap)
                return batch_res
            except Exception as e:
                return [{"index": 0, "backend": b, "ok": False, "type": actions[0].get("type"), "error": str(e)}]

        results: list[dict[str, Any]] = []
        for idx, act in enumerate(actions):
            if str(act.get("type", "")).strip().lower() != "cleanup_ai_tabs":
                self.check_available()
            try:
                if b == "safari":
                    res = self._safari.execute_action(act, tab_id=eff_slot, session_id=eff_sid, ref_attr=ref_attr)
                elif b == "ego" and self._ego is not None:
                    res = self._ego.execute_action(act, tab_id=eff_slot, session_id=eff_sid, ref_attr=ref_attr, profile=profile)
                else:
                    act_type_low = str(act.get("type", "")).strip().lower()
                    if act_type_low == "cleanup_ai_tabs" and not backend:
                        res = cdp_pool.execute_action(act, tab_id=eff_slot, session_id=eff_sid, ref_attr=ref_attr)
                        extra_closed = 0
                        for extra_pool in self.iter_cdp_backends():
                            if extra_pool is not cdp_pool and extra_pool.has_active_open_pages():
                                r_ext = extra_pool.execute_action(act, tab_id=eff_slot, session_id=eff_sid, ref_attr=ref_attr)
                                extra_closed += int(r_ext.get("closed_count", 0) or 0)
                        if extra_closed:
                            res["closed_count"] = int(res.get("closed_count", 0) or 0) + extra_closed
                    elif act_type_low == "close_tab" and not backend:
                        owner_pool, _ = self.find_cdp_page_and_pool(eff_slot)
                        target_pool = owner_pool or cdp_pool
                        res = target_pool.execute_action(act, tab_id=eff_slot, session_id=eff_sid, ref_attr=ref_attr)
                    else:
                        res = cdp_pool.execute_action(act, tab_id=eff_slot, session_id=eff_sid, ref_attr=ref_attr)
                if str(act.get("type", "")).strip().lower() in ("close_tab", "cleanup_ai_tabs"):
                    if str(act.get("scope", "")).strip().lower() == "all":
                        self.evict_snapshot_cache(clear_all=True)
                    else:
                        self.evict_snapshot_cache(tab_id=tab_id, session_id=eff_sid)
                results.append({"index": idx, "backend": b, **res})
                if res.get("rate_limited") or (not res.get("ok", True) and act.get("stop_on_error", True)):
                    break
            except Exception as e:
                results.append({"index": idx, "backend": b, "ok": False, "type": act.get("type"), "error": str(e)})
                if act.get("stop_on_error", True):
                    break
        return results

    def peek_active_url(
        self,
        tab_id: str = "default",
        session_id: str = "",
        backend: str = "",
        profile: str = "",
    ) -> str:
        _, eff_slot, _ = self._resolve_slot_and_attr(tab_id, session_id)
        try:
            b_kind = ""
            chan_filter = ""
            if backend:
                b_kind, chan_filter = self._select_backend_and_channel(backend)
            if b_kind in ("", "cdp"):
                _, page = self.find_cdp_page_and_pool(
                    eff_slot,
                    channel=chan_filter if backend else "",
                    profile=profile,
                )
                if page is not None and not page.is_closed():
                    return str(page.url or "")
                if b_kind == "cdp":
                    return ""
            if ":" in eff_slot:
                with self._safari_lock:
                    if eff_slot not in self._safari._bound_tabs:
                        return ""
                    out = self._safari._run_jxa_in_tab("location.href", binding=self._safari._bound_tabs[eff_slot])
                return str(out.get("url", ""))
            if sys.platform == "darwin":
                out = self._safari._exec_jxa(
                    "(() => { const s = Application('Safari'); "
                    "if (!s.running() || s.windows.length === 0) return JSON.stringify({url: ''}); "
                    "return JSON.stringify({url: s.windows[0].currentTab.url() || ''}); })()"
                )
                return str(out.get("url", ""))
        except Exception:
            pass
        return ""

    def resolve_controlled_macos_window(
        self,
        tab_id: str = 'default',
        backend: str = '',
        session_id: str = '',
        profile: str = '',
    ) -> dict[str, Any] | None:
        if sys.platform != 'darwin':
            return None
        b, chan = self._select_backend_and_channel(backend)
        _, eff_slot, _ = self._resolve_slot_and_attr(tab_id, session_id)
        try:
            import Quartz
            title_hint = ''
            cdp_bounds_hint: tuple[int, int, int, int] | None = None
            cached_cg_wid: int = 0
            page_ref = None
            if b == 'cdp':
                cdp_owner, page = self.find_cdp_page_and_pool(
                    eff_slot,
                    channel=chan if backend else '',
                    profile=profile,
                )
                if cdp_owner is None or page is None or page.is_closed():
                    return None
                page_ref = page
                cached_cg_wid = int(getattr(page, '_mcp_cg_window_id', 0) or 0)
                title_hint = str(cdp_owner._run(page.title(), timeout=1.2) or '').strip()
                cdp_bounds_hint = getattr(cdp_owner, '_ai_window_bounds_hint', None)
                if cdp_owner._context is not None and hasattr(cdp_owner._context, 'new_cdp_session'):
                    async def _refresh_bounds(p_obj):
                        s_cdp = await cdp_owner._context.new_cdp_session(p_obj)
                        try:
                            t_info = await s_cdp.send('Target.getTargetInfo')
                            tid = t_info.get('targetInfo', {}).get('targetId')
                            if tid:
                                w_info = await s_cdp.send('Browser.getWindowForTarget', {'targetId': tid})
                                wb = w_info.get('bounds') if isinstance(w_info, dict) else None
                                if isinstance(wb, dict) and wb.get('width') and wb.get('height'):
                                    return (
                                        int(wb.get('left', 0)),
                                        int(wb.get('top', 0)),
                                        int(wb.get('width', 0)),
                                        int(wb.get('height', 0)),
                                    )
                        finally:
                            await s_cdp.detach()
                        return None
                    try:
                        coro_b = _refresh_bounds(page)
                        got_b = cdp_owner._run(coro_b, timeout=1.0)
                        if inspect.iscoroutine(got_b):
                            got_b.close()
                        elif isinstance(got_b, tuple) and len(got_b) == 4:
                            cdp_bounds_hint = got_b
                            cdp_owner._ai_window_bounds_hint = got_b
                    except Exception:
                        pass
                dyn_app = str(resolve_dynamic_chromium_channel_spec(str(cdp_owner.endpoint or 'chrome')).get('app_name') or '').strip().lower()
                base_tokens = ['google chrome', 'chromium', 'chrome', 'arc', 'microsoft edge', 'brave', 'vivaldi', 'opera', 'thorium', 'dia']
                if dyn_app and dyn_app not in base_tokens:
                    base_tokens.append(dyn_app)
                owner_tokens = tuple(base_tokens)
            elif b == 'safari':
                b_meta = self._safari._bound_tabs.get(eff_slot)
                if not b_meta:
                    return None
                title_hint = str(b_meta.get('title') or '').strip()
                owner_tokens = ('safari',)
            elif b == 'ego' and self._ego is not None:
                if eff_slot not in self._ego._slot_bindings:
                    return None
                title_hint = str(self._ego._slot_titles.get(eff_slot, '') or '').strip()
                owner_tokens = ('ego', 'egolite', 'ego lite', 'chromium', 'google chrome', 'chrome')
            else:
                return None

            use_inpage = bool(b in ('cdp', 'ego') and not getattr(self._cdp, 'use_native_window_shield', False) and not getattr(self._ego, 'use_native_window_shield', False))

            def _scan_window_list(list_opts: int) -> dict[str, Any] | None:
                wins = Quartz.CGWindowListCopyWindowInfo(list_opts, Quartz.kCGNullWindowID)
                candidates: list[dict[str, Any]] = []
                bounds_matches: list[dict[str, Any]] = []
                title_matches: list[dict[str, Any]] = []
                for w in wins or []:
                    if int(w.get(Quartz.kCGWindowLayer, 1)) != 0:
                        continue
                    if float(w.get(Quartz.kCGWindowAlpha, 1.0)) <= 0.02:
                        continue
                    owner = str(w.get(Quartz.kCGWindowOwnerName, '') or '')
                    if not any(tok in owner.lower() for tok in owner_tokens):
                        continue
                    bd = w.get(Quartz.kCGWindowBounds, {}) or {}
                    wx, wy = int(bd.get('X', 0)), int(bd.get('Y', 0))
                    ww, wh = int(bd.get('Width', 0)), int(bd.get('Height', 0))
                    if ww < 240 or wh < 180:
                        continue
                    wid_cur = int(w.get(Quartz.kCGWindowNumber, 0))
                    wname = str(w.get(Quartz.kCGWindowName, '') or '')
                    item = {
                        'window_id': wid_cur,
                        'pid': int(w.get(Quartz.kCGWindowOwnerPID, 0)),
                        'app': owner,
                        'title': wname,
                        'bounds': (wx, wy, ww, wh),
                        'in_page_shield': use_inpage,
                    }
                    if cached_cg_wid > 0 and wid_cur == cached_cg_wid:
                        return item
                    if cdp_bounds_hint is not None:
                        hx, hy, hw, hh = cdp_bounds_hint
                        if abs(wx - hx) <= 12 and abs(wy - hy) <= 44 and abs(ww - hw) <= 12 and abs(wh - hh) <= 44:
                            bounds_matches.append(item)
                    if title_hint and wname and (title_hint.lower() in wname.lower() or wname.lower() in title_hint.lower()):
                        title_matches.append(item)
                    candidates.append(item)
                if bounds_matches:
                    if title_matches:
                        for bm in bounds_matches:
                            if any(tm['window_id'] == bm['window_id'] for tm in title_matches):
                                return bm
                    return bounds_matches[0]
                if title_matches:
                    return title_matches[0]
                if len(candidates) == 1:
                    return candidates[0]
                if len(candidates) >= 2:
                    if not title_hint:
                        blank_tokens = ('about:blank', 'new tab', '新标签页', '无标题', 'untitled')
                        for cand in reversed(candidates):
                            ct = str(cand.get('title') or '').strip().lower()
                            if (not ct) or any(bt in ct for bt in blank_tokens):
                                return cand
                    return candidates[-1]
                return None

            chosen = _scan_window_list(Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements)
            if chosen is None:
                chosen = _scan_window_list(Quartz.kCGWindowListOptionAll | Quartz.kCGWindowListExcludeDesktopElements)
            if chosen is not None and page_ref is not None and chosen.get('window_id'):
                try:
                    page_ref._mcp_cg_window_id = int(chosen['window_id'])
                except Exception:
                    pass
            return chosen
        except Exception:
            return None

    def capabilities_status(self) -> dict[str, Any]:
        return {
            "preferred_backend": self.preferred,
            "resolved_default": self._select_backend_name(),
            "playwright_installed": self._has_playwright(),
            "cdp_endpoint": self.cdp_endpoint,
            "discovered_cdp_ws": discover_local_chromium_cdp_ws(channel_hint=self.cdp_endpoint),
            "active_chrome_profile": (
                self._cdp.active_profile_name
                or (
                    lambda _p: f"{_p['profile_dir_name']} ({_p['display_name']})" if _p else ""
                )(detect_latest_chromium_profile(channel_hint=self.cdp_endpoint))
            ),
            "embedded_in_window_aura": not bool(self._cdp.use_native_window_shield),
            "safari_jxa_available": sys.platform == "darwin",
            "ego_cli_detected": self._ego is not None,
            "supported_browsers": discover_installed_macos_browsers(),
            "running_browsers": detect_running_macos_browsers(),
            "dedicated_ai_window": self.dedicated_ai_window,
            "managed_tabs": self.tab_registry.summary(),
            "same_origin_fetch_json_pacer": True,
            "incremental_dom_diff": True,
        }

__all__ = [
    "control_strings",
    "_BoundedSnapshotLRU",
    "_SnapshotByteBudget",
    "_TrackedPageDict",
    "_measure_snapshot_utf8_bytes",
    "CDPPlaywrightBackend",
    "_build_inpage_async_fetch_js",
    "_build_safari_sync_xhr_js",
    "_default_chromium_user_data_dirs",
    "_is_devtools_port_valid_for_udir",
    "_is_pid_alive",
    "_is_port_owned_by_chromium_channel",
    "_is_same_cdp_endpoint_url",
    "_normalize_ref",
    "_parse_chromium_singleton_lock_pid",
    "_prepare_fetch_body_and_headers",
    "_probe_local_port",
    "_truncate_fetch_payload",
    "detect_latest_chromium_profile",
    "discover_local_chromium_cdp_ws",
    "is_real_chromium_remote_debugging_enabled",
    "match_tab_by_query",
    "sync_latest_chromium_profile",
    "ALLOWED_BROWSER_SCHEMES",
    "_DOM_SNAPSHOT_JS",
    "_DOM_SNAPSHOT_JS_TEMPLATE",
    "_EGOLITE_INPAGE_SHIELD_SYNC_JS",
    "_FIND_DEEP_ELEMENT_JS_FN",
    "_build_check_ref_exists_js",
    "build_dom_snapshot_js",
    "compute_dom_snapshot_diff",
    "extract_url_origin",
    "match_rehydrated_element_ref",
    "sample_human_api_interval_sec",
    "validate_safe_browser_url",
    "validate_same_origin_fetch_url",
    "EgoBrowserBackend",
    "EXTENDED_ACTION_TYPES",
    "build_ego_batch_script_js",
    "execute_cdp_download_click",
    "execute_cdp_extended_action_async",
    "execute_cdp_smart_upload",
    "resolve_action_download_path",
    "build_chrome_ai_tab_group_jxa",
    "build_safari_dedicated_new_tab_jxa",
    "SafariJXABackend",
    "CHROMIUM_CHANNEL_SPECS",
    "build_ego_space_bootstrap_js",
    "build_ego_subprocess_env",
    "detect_running_macos_browsers",
    "discover_dynamic_chromium_user_data_dirs",
    "discover_ego_browser_cli",
    "discover_installed_macos_browsers",
    "list_chromium_profiles",
    "match_profile_record",
    "normalize_browser_backend_and_channel",
    "parse_universal_selector",
    "resolve_dynamic_chromium_channel_spec",
    "resolve_playwright_universal_locator",
    "select_smart_browser_backend",
    "to_ego_selector_string",
    "HumanYieldInterrupt",
    "SecurityGateway",
    "SecurityViolationError",
    "resolve_dom_ref_attr",
    "resolve_effective_session_id",
    "resolve_namespaced_tab_id",
    "ManagedTabRegistry",
    "SameOriginApiPacer",
    "_is_cleanup_only_actions",
    "_serialized_browser_call",
    "BrowserManager",
]
