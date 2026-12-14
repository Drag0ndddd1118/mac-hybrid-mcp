"""多对话并发会话隔离、多 Agent 防打架协调器与物理桌面滑动焦点租约调度器（v1.2.3）：
1. `SessionNamespaceASGI` + `CURRENT_SESSION_ID`（`ContextVar`）：
   - 自动从 HTTP 请求头（`Mcp-Session-Id` / `X-Mcp-Session-Id` / `X-Conversation-Id` / `X-Task-Space` 等）、SSE 查询串或鉴权凭证指纹派生独立会话标识；
   - 支持工具层传入显式 `task_space` 覆盖命名空间；
2. 浏览器标签页与 DOM 引用命名空间隔离：
   - `resolve_namespaced_tab_id`：多会话并发时自动将 `"default"` 映射为 `"{session_id}:default"`（显式 `"shared:..."` 前缀可跨会话共享）；
   - `resolve_dom_ref_attr`：为不同对话生成独立的 `data-mcp-ref-<sid>` 属性名，两路 AI 同时读同一网页也绝不覆盖彼此的 `@1, @2`；
3. `DesktopFocusLeaseManager`（物理桌面 FIFO 滑动焦点租约锁）：
   - 同一对话连续执行物理键鼠操作 `0ms` 无锁重入并自动续期滑动租约；
   - 其他对话的物理 GUI 动作自动 FIFO 排队等候租约释放（杜绝抢焦点与按键交错），而后台 `fetch_json`、文件读写与后台 JXA 全程 `0ms` 并行不阻塞；
4. `MultiAgentCoordinator`（跨会话活跃态势感知、路径级细粒度写锁与 RMW 并发覆盖防冲突守卫）：
   - 实时追踪并发对话正在执行的工具、目标应用、受控窗口与读写文件指纹；
   - 对同一物理路径加细粒度可重入写锁，支持 `expected_sha256` 乐观并发校验与跨会话「读旧写新（Lost Update）」自动拦截保护。
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import re
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import parse_qs

CURRENT_SESSION_ID: contextvars.ContextVar[str] = contextvars.ContextVar("mcp_current_session_id", default="local")

_SAFE_SESSION_RE = re.compile(r"[^a-zA-Z0-9_]+")

_SESSION_HEADER_CANDIDATES: tuple[str, ...] = (
    "x-task-space",
    "mcp-session-id",
    "x-mcp-session-id",
    "x-request-session",
    "x-conversation-id",
    "x-gemini-conversation-id",
    "x-thread-id",
    "x-client-session-id",
)

_SESSION_QUERY_CANDIDATES: tuple[str, ...] = (
    "task_space",
    "session_id",
    "sessionId",
    "conversation_id",
    "conversationId",
    "thread_id",
)


def normalize_session_token(raw: str, fallback: str = "local") -> str:
    value = str(raw or "").strip().lower()
    if not value:
        return fallback
    cleaned = _SAFE_SESSION_RE.sub("_", value).strip("_")
    if cleaned == value and len(cleaned) <= 20:
        return cleaned
    # Preserve distinctions for non-ASCII names and long common prefixes.
    return f"{cleaned[:7] or 't'}_{hashlib.sha256(value.encode()).hexdigest()[:12]}"


def derive_session_id_from_http_scope(scope: dict[str, Any]) -> str:
    """从 ASGI HTTP 请求上下文提取稳定的短会话指纹（绝不暴露原始 Bearer 密钥）。"""
    raw_headers = scope.get("headers") or []
    hdrs: dict[str, str] = {}
    for k_b, v_b in raw_headers:
        hdrs[k_b.decode("latin-1").lower()] = v_b.decode("latin-1").strip()

    for h_name in _SESSION_HEADER_CANDIDATES:
        val = hdrs.get(h_name, "")
        if val:
            digest = hashlib.sha256(val.encode("utf-8")).hexdigest()[:8]
            prefix = normalize_session_token(val[:8], fallback="s")
            return f"{prefix}_{digest}"[:20]

    qs_bytes = scope.get("query_string") or b""
    if qs_bytes:
        try:
            q_map = parse_qs(qs_bytes.decode("latin-1"))
            for q_key in _SESSION_QUERY_CANDIDATES:
                vals = q_map.get(q_key)
                if vals and vals[0].strip():
                    v0 = vals[0].strip()
                    digest = hashlib.sha256(v0.encode("utf-8")).hexdigest()[:8]
                    return f"sse_{digest}"
        except Exception:
            pass

    auth_val = hdrs.get("authorization", "")
    ua_val = hdrs.get("user-agent", "")
    if auth_val:
        # 结合凭证与客户端 UA 指纹区分不同平台（如同时用 Gemini OAuth 与飞书/TRAE Bearer）
        fp = hashlib.sha256(f"{auth_val}|{ua_val}".encode("utf-8")).hexdigest()[:10]
        return f"c_{fp}"
    return "local"


def resolve_effective_session_id(explicit_task_space: str = "") -> str:
    if explicit_task_space and str(explicit_task_space).strip():
        return normalize_session_token(str(explicit_task_space), fallback="local")
    return normalize_session_token(CURRENT_SESSION_ID.get(), fallback="local")


@contextlib.contextmanager
def bind_session_id(session_id: str) -> Iterator[str]:
    norm = normalize_session_token(session_id, fallback="local")
    tok = CURRENT_SESSION_ID.set(norm)
    try:
        yield norm
    finally:
        CURRENT_SESSION_ID.reset(tok)


def resolve_namespaced_tab_id(tab_id: str = "default", session_id: str = "local") -> str:
    """将浏览器标签槽位按会话自动隔离：
    - 单机默认 `"local"` 会话保持原样（`"default"` -> `"default"`），100% 兼容单客户端直连；
    - 多会话 / 指定 `task_space` 时，`"default"` 自动映射为 `"{session_id}:default"`，防止两路对话互抢同一标签页；
    - 若显式传入 `"shared:xxx"`，则剥离前缀后跨会话共享同一槽位。
    """
    raw_tab = str(tab_id or "default").strip() or "default"
    if raw_tab.lower().startswith("shared:"):
        shared_name = raw_tab.split(":", 1)[1].strip() or "default"
        return f"shared:{shared_name}"
    sid = normalize_session_token(session_id, fallback="local")
    if sid in ("", "local", "default"):
        return raw_tab
    if raw_tab.startswith(f"{sid}:"):
        return raw_tab
    return f"{sid}:{raw_tab}"


def resolve_dom_ref_attr(session_id: str = "local") -> str:
    """为不同并发会话生成互不冲突的 DOM 标记属性名（`local` 保持 `data-mcp-ref`，多会话使用 `data-mcp-ref-<sid>`）。"""
    sid = normalize_session_token(session_id, fallback="local")
    if sid in ("", "local", "default"):
        return "data-mcp-ref"
    return f"data-mcp-ref-{sid}"


class SessionNamespaceASGI:
    """HTTP / SSE 请求级会话命名空间注入中间件。"""

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        sid = derive_session_id_from_http_scope(scope)
        tok = CURRENT_SESSION_ID.set(sid)
        try:
            await self.app(scope, receive, send)
        finally:
            CURRENT_SESSION_ID.reset(tok)


class DesktopFocusLeaseManager:
    """物理桌面 FIFO 滑动焦点租约管理器：
    - 当会话 A 正在执行 `mac_fast_action`（或在刚执行完后的 `lease_hold_sec` 连续动作粘滞窗口内），会话 A 再次进入 `0ms` 直通；
    - 会话 B 若在此期间发起物理桌面动作，按 FIFO 顺序平滑排队等候（既不会在动作中途穿插按键，也不会在会话 A 两步连招间抢走前台焦点）；
    - 纯后台操作（`fetch_json`、浏览器 DOM、文件读写、后台 JXA）不走此锁，全程 `0ms` 真并行。
    """

    def __init__(
        self,
        default_lease_sec: float = 1.8,
        max_wait_sec: float = 25.0,
        clock_fn: Callable[[], float] = time.monotonic,
    ):
        self.default_lease_sec = max(0.0, float(default_lease_sec))
        self.max_wait_sec = max(0.2, float(max_wait_sec))
        self._clock = clock_fn
        self._cond = threading.Condition(threading.RLock())
        self._active_owner: str | None = None
        self._active_depth: int = 0
        self._lease_owner: str | None = None
        self._lease_until: float = 0.0
        self._wait_queue: deque[tuple[object, str]] = deque()
        self._active_thread: int | None = None

    def status_snapshot(self) -> dict[str, Any]:
        with self._cond:
            now = self._clock()
            rem = max(0.0, round(self._lease_until - now, 2)) if self._lease_owner else 0.0
            if rem <= 0.0 and self._active_depth == 0:
                eff_owner = None
            else:
                eff_owner = self._active_owner or self._lease_owner
            return {
                "lease_owner": eff_owner,
                "active_executing": self._active_depth > 0,
                "lease_remaining_sec": rem,
                "queued_sessions": [sid for _, sid in self._wait_queue],
            }

    def release_session_lease(self, session_id: str) -> None:
        sid = normalize_session_token(session_id, fallback="local")
        with self._cond:
            if self._lease_owner == sid and self._active_depth == 0:
                self._lease_owner = None
                self._lease_until = 0.0
                self._cond.notify_all()

    @contextlib.contextmanager
    def acquire(
        self,
        session_id: str = "local",
        hold_after_sec: float | None = None,
        max_wait_sec: float | None = None,
    ) -> Iterator[float]:
        """进入物理桌面临界区并返回本次排队等待的毫秒数（`waited_ms`）。"""
        sid = normalize_session_token(session_id, fallback="local")
        eff_hold = self.default_lease_sec if hold_after_sec is None else max(0.0, min(15.0, float(hold_after_sec)))
        eff_timeout = self.max_wait_sec if max_wait_sec is None else max(0.05, float(max_wait_sec))
        t_enter = self._clock()
        deadline = t_enter + eff_timeout
        queued_ticket = False
        ticket = (object(), sid)
        thread_id = threading.get_ident()

        with self._cond:
            try:
                while True:
                    now = self._clock()
                    reentrant = self._active_owner == sid and self._active_thread == thread_id
                    leased = now < self._lease_until
                    held_by_other_lease = leased and self._lease_owner != sid
                    at_front = not self._wait_queue or self._wait_queue[0] == ticket
                    using_lease = leased and self._lease_owner == sid
                    if reentrant or (not self._active_depth and not held_by_other_lease and (at_front or using_lease)):
                        if queued_ticket:
                            self._wait_queue.remove(ticket)
                            queued_ticket = False
                        # Allow follow-up actions within a lease, but don't extend
                        # a contested lease indefinitely.
                        if using_lease and self._wait_queue:
                            eff_hold = 0.0
                        self._active_owner = sid
                        self._active_thread = thread_id
                        self._active_depth += 1
                        self._lease_owner = sid
                        break

                    if not queued_ticket:
                        self._wait_queue.append(ticket)
                        queued_ticket = True

                    rem_wait = deadline - now
                    if self._active_depth == 0 and held_by_other_lease:
                        rem_wait = min(rem_wait, max(0.005, self._lease_until - now))
                    if rem_wait <= 0:
                        if (deadline - now) <= 0:
                            raise TimeoutError(
                                f"等待物理桌面焦点租约超时（当前由会话 {self._active_owner or self._lease_owner!r} 占用，请稍后重试或改用后台接口/JXA）"
                            )
                    self._cond.wait(timeout=max(0.005, rem_wait))
            except Exception:
                if queued_ticket:
                    with contextlib.suppress(ValueError):
                        self._wait_queue.remove(ticket)
                self._cond.notify_all()
                raise

        waited_ms = round(max(0.0, (self._clock() - t_enter) * 1000.0), 1)
        try:
            yield waited_ms
        finally:
            with self._cond:
                self._active_depth = max(0, self._active_depth - 1)
                if self._active_depth == 0:
                    self._active_owner = None
                    self._active_thread = None
                    if eff_hold > 0.0:
                        self._lease_owner = sid
                        self._lease_until = self._clock() + eff_hold
                    else:
                        self._lease_owner = None
                        self._lease_until = 0.0
                self._cond.notify_all()


class FileConcurrencyConflictError(FileExistsError):
    """多 Agent 并发写同一文件检测到乐观并发指纹不匹配或读旧写新冲突时抛出。"""


class MultiAgentCoordinator:
    """多 Agent 并发态势感知与文件读写防覆盖协调器：
    - 追踪所有活跃会话（`in_flight` 执行态、最近调用工具、操控应用、受控窗口、最近读写文件）；
    - 为每个规范化文件路径提供独立可重入写锁，彻底杜绝并发 `mkstemp` / `.bak` / `os.replace` 竞态；
    - 记录每个会话读取文件时的 SHA-256 前缀：当会话 A 读到 `v1` 后、会话 B 已将文件改写为 `v2` 时，自动拦截会话 A 的陈旧 `overwrite=True`（除非显式传 `force_overwrite_conflict=True` 或更新后的 `expected_sha256`）。
    """

    def __init__(
        self,
        session_ttl_sec: float = 180.0,
        file_lease_ttl_sec: float = 180.0,
        clock_fn: Callable[[], float] = time.monotonic,
    ):
        self.session_ttl_sec = max(10.0, float(session_ttl_sec))
        self.file_lease_ttl_sec = max(10.0, float(file_lease_ttl_sec))
        self._clock = clock_fn
        self._lock = threading.RLock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._path_locks: dict[str, threading.RLock] = {}
        self._active_writers: dict[str, tuple[str, float]] = {}
        # canonical_path_str -> {"last_writer_sid": str, "last_write_mono": float, "sha256_prefix": str, "readers": {sid: (sha_prefix, read_mono)}}
        self._file_records: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _canon_path(path: Path | str) -> str:
        try:
            return str(Path(path).resolve())
        except Exception:
            return str(path)

    def _prune_locked(self, now: float) -> None:
        stale_sids = [
            sid
            for sid, info in self._sessions.items()
            if int(info.get("in_flight", 0)) <= 0 and (now - float(info.get("last_seen_mono", 0.0))) > self.session_ttl_sec
        ]
        for sid in stale_sids:
            self._sessions.pop(sid, None)

        stale_files = [
            fp
            for fp, rec in self._file_records.items()
            if (now - float(rec.get("last_touch_mono", 0.0))) > max(self.file_lease_ttl_sec * 2.0, 300.0)
        ]
        for fp in stale_files:
            self._file_records.pop(fp, None)
            if fp not in self._active_writers:
                self._path_locks.pop(fp, None)

    def touch_session(
        self,
        session_id: str,
        *,
        tool_name: str = "",
        target_app: str = "",
        window_id: int | None = None,
        file_path: Path | str = "",
        parent_session_id: str = "",
    ) -> dict[str, Any]:
        sid = normalize_session_token(session_id, fallback="local")
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            entry = self._sessions.get(sid)
            if entry is None:
                entry = {
                    "session_id": sid,
                    "first_seen_mono": now,
                    "last_seen_mono": now,
                    "in_flight": 0,
                    "last_tool": "",
                    "target_app": "",
                    "window_ids": set(),
                    "recent_files": deque(maxlen=8),
                    "parent_session_id": "",
                }
                self._sessions[sid] = entry
            entry["last_seen_mono"] = now
            if parent_session_id:
                norm_parent = normalize_session_token(parent_session_id, fallback="")
                if norm_parent and norm_parent != sid:
                    entry["parent_session_id"] = norm_parent
            if tool_name:
                entry["last_tool"] = str(tool_name)
            if target_app:
                entry["target_app"] = str(target_app)
            if window_id and int(window_id) > 0:
                entry["window_ids"].add(int(window_id))
            if file_path:
                cp = self._canon_path(file_path)
                rf: deque[str] = entry["recent_files"]
                if cp in rf:
                    rf.remove(cp)
                rf.append(cp)
            return dict(entry)

    def release_session_windows(self, session_id: str, window_id: int | None = None) -> None:
        sid = normalize_session_token(session_id, fallback="local")
        with self._lock:
            entry = self._sessions.get(sid)
            if entry is None:
                return
            if window_id is None:
                entry["window_ids"].clear()
            else:
                entry["window_ids"].discard(int(window_id))

    @contextlib.contextmanager
    def begin_tool_call(self, session_id: str, tool_name: str, target_app: str = "") -> Iterator[str]:
        sid = normalize_session_token(session_id, fallback="local")
        now = self._clock()
        with self._lock:
            self.touch_session(sid, tool_name=tool_name, target_app=target_app)
            self._sessions[sid]["in_flight"] = int(self._sessions[sid].get("in_flight", 0)) + 1
            self._sessions[sid]["last_seen_mono"] = now
        try:
            yield sid
        finally:
            with self._lock:
                if sid in self._sessions:
                    self._sessions[sid]["in_flight"] = max(0, int(self._sessions[sid].get("in_flight", 1)) - 1)
                    self._sessions[sid]["last_seen_mono"] = self._clock()

    @contextlib.contextmanager
    def path_write_lock(self, resolved_path: Path | str, session_id: str = "local") -> Iterator[None]:
        sid = normalize_session_token(session_id, fallback="local")
        cp = self._canon_path(resolved_path)
        with self._lock:
            plock = self._path_locks.get(cp)
            if plock is None:
                plock = threading.RLock()
                self._path_locks[cp] = plock
        plock.acquire()
        with self._lock:
            self._active_writers[cp] = (sid, self._clock())
        try:
            yield
        finally:
            with self._lock:
                cur = self._active_writers.get(cp)
                if cur is not None and cur[0] == sid:
                    self._active_writers.pop(cp, None)
            plock.release()

    def record_file_read(self, session_id: str, resolved_path: Path | str, sha256_hex: str) -> None:
        sid = normalize_session_token(session_id, fallback="local")
        cp = self._canon_path(resolved_path)
        prefix = str(sha256_hex or "").strip().lower()[:16]
        now = self._clock()
        with self._lock:
            self.touch_session(sid, file_path=cp)
            rec = self._file_records.get(cp)
            if rec is None:
                rec = {
                    "path": cp,
                    "last_writer_sid": "",
                    "last_write_mono": 0.0,
                    "sha256_prefix": prefix,
                    "last_touch_mono": now,
                    "readers": {},
                }
                self._file_records[cp] = rec
            rec["last_touch_mono"] = now
            if prefix and not rec.get("sha256_prefix"):
                rec["sha256_prefix"] = prefix
            rec["readers"][sid] = (prefix, now)

    def check_and_record_file_write_precheck(
        self,
        session_id: str,
        resolved_path: Path | str,
        current_disk_sha256: str = "",
        *,
        overwrite: bool = False,
        expected_sha256: str = "",
        force_overwrite_conflict: bool = False,
    ) -> None:
        sid = normalize_session_token(session_id, fallback="local")
        cp = self._canon_path(resolved_path)
        disk_hex = str(current_disk_sha256 or "").strip().lower()
        disk_prefix = disk_hex[:16]
        exp_clean = str(expected_sha256 or "").strip().lower()

        with self._lock:
            rec = self._file_records.get(cp)
            last_writer = str(rec.get("last_writer_sid") or "") if rec else ""

            if exp_clean:
                if not disk_hex:
                    raise FileConcurrencyConflictError(
                        f"并发校验失败：目标文件尚不存在，但传入了 expected_sha256={exp_clean[:16]!r}"
                    )
                if not disk_hex.startswith(exp_clean) and not exp_clean.startswith(disk_hex):
                    writer_hint = f"（最近写入会话：{last_writer}）" if last_writer else ""
                    raise FileConcurrencyConflictError(
                        f"多 Agent 乐观并发校验拦截：文件 '{Path(cp).name}' 当前指纹为 {disk_prefix!r}，"
                        f"与预期 expected_sha256={exp_clean[:16]!r} 不一致{writer_hint}。请重新读取最新内容后再合并修改。"
                    )

            if overwrite and disk_prefix and (not force_overwrite_conflict) and (not exp_clean) and rec is not None:
                last_write_t = float(rec.get("last_write_mono", 0.0))
                if last_writer and last_writer != sid and (self._clock() - last_write_t) <= self.file_lease_ttl_sec:
                    reader_info = (rec.get("readers") or {}).get(sid)
                    if reader_info is not None:
                        read_sha, read_t = reader_info
                        if read_sha and read_sha != disk_prefix and last_write_t >= read_t:
                            raise FileConcurrencyConflictError(
                                f"多 Agent 并发写冲突拦截：文件 '{Path(cp).name}' 在你读取（{read_sha}）后已被并行会话 "
                                f"{last_writer!r} 更新为 {disk_prefix}。为防止覆盖对方改动，请先重新读取最新文件，或传 force_overwrite_conflict=True 强制覆盖。"
                            )

    def record_file_write_commit(
        self,
        session_id: str,
        resolved_path: Path | str,
        new_sha256_hex: str,
    ) -> dict[str, Any] | None:
        sid = normalize_session_token(session_id, fallback="local")
        cp = self._canon_path(resolved_path)
        prefix = str(new_sha256_hex or "").strip().lower()[:16]
        now = self._clock()
        parent_dir = str(Path(cp).parent)
        with self._lock:
            self.touch_session(sid, file_path=cp)
            rec = self._file_records.get(cp)
            prev_readers = dict(rec.get("readers") or {}) if rec else {}
            prev_readers[sid] = (prefix, now)
            self._file_records[cp] = {
                "path": cp,
                "last_writer_sid": sid,
                "last_write_mono": now,
                "sha256_prefix": prefix,
                "last_touch_mono": now,
                "readers": prev_readers,
            }
            peer_readers = [
                r_sid
                for r_sid, (_r_sha, r_t) in prev_readers.items()
                if r_sid != sid and (now - float(r_t)) <= self.file_lease_ttl_sec
            ]
            peer_dir_sessions = [
                o_sid
                for o_sid, o_info in self._sessions.items()
                if o_sid != sid
                and (now - float(o_info.get("last_seen_mono", 0.0))) <= self.file_lease_ttl_sec
                and any(str(Path(fp).parent) == parent_dir for fp in o_info.get("recent_files", ()))
            ]
            active_peers = sorted(set(peer_readers) | set(peer_dir_sessions))
            if active_peers:
                return {
                    "shared_directory_peers": active_peers,
                    "same_file_readers": sorted(set(peer_readers)),
                }
            return None

    def status_snapshot(self, current_session_id: str = "local") -> dict[str, Any]:
        cur_sid = normalize_session_token(current_session_id, fallback="local")
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            claimed_parents = {
                str(info.get("parent_session_id") or "")
                for s_id, info in self._sessions.items()
                if info.get("parent_session_id") and s_id != info.get("parent_session_id")
            }
            peers: list[dict[str, Any]] = []
            effective_active_count = 0
            for sid, info in sorted(self._sessions.items()):
                in_fl = int(info.get("in_flight", 0))
                w_ids = sorted(int(w) for w in info.get("window_ids", set()))
                r_files = [Path(p).name for p in list(info.get("recent_files", ()))[-4:]]
                if (
                    sid != cur_sid
                    and sid in claimed_parents
                    and in_fl <= 0
                    and not w_ids
                    and not r_files
                ):
                    # 折叠仅用于派生 task_space 的闲置底层传输父会话，避免计入幽灵并发会话
                    continue
                effective_active_count += 1
                item = {
                    "session_id": sid,
                    "is_self": sid == cur_sid,
                    "in_flight": in_fl,
                    "idle_sec": round(max(0.0, now - float(info.get("last_seen_mono", now))), 2),
                    "last_tool": str(info.get("last_tool") or ""),
                    "target_app": str(info.get("target_app") or ""),
                    "window_ids": w_ids,
                    "recent_files": r_files,
                }
                if sid != cur_sid:
                    peers.append(item)
            recent_leases = [
                {
                    "file": Path(fp).name,
                    "last_writer_session": rec.get("last_writer_sid", ""),
                    "sha256_prefix": rec.get("sha256_prefix", ""),
                    "age_sec": round(max(0.0, now - float(rec.get("last_touch_mono", now))), 2),
                }
                for fp, rec in sorted(
                    self._file_records.items(),
                    key=lambda kv: float(kv[1].get("last_touch_mono", 0.0)),
                    reverse=True,
                )[:8]
                if (now - float(rec.get("last_touch_mono", 0.0))) <= self.file_lease_ttl_sec
            ]
            return {
                "current_session": cur_sid,
                "active_session_count": effective_active_count,
                "peer_session_count": len(peers),
                "peer_sessions": peers,
                "recent_file_leases": recent_leases,
            }


GLOBAL_MULTI_AGENT_COORDINATOR = MultiAgentCoordinator()
