"""受控 UTF-8 字节预算快照 LRU 缓存与多连接池槽位活跃度追踪字典。"""

from __future__ import annotations

import collections
import json
from typing import Any, Callable

def _measure_snapshot_utf8_bytes(value: Any) -> int:
    """精确计量快照对象序列化后的真实 UTF-8 字节数（兼容 (ts, snap_dict) 预取元组，杜绝中文多字节低估）。"""
    payload = value[1] if (isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], dict)) else value
    try:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
        return len(encoded) + 64
    except Exception:
        return len(str(payload).encode("utf-8", errors="replace")) + 64


class _SnapshotByteBudget:
    """跨普通快照缓存与预取快照缓存共享的 UTF-8 字节总预算协调器。"""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max(1024, int(max_bytes))
        self.caches: list[_BoundedSnapshotLRU] = []

    @property
    def total_bytes(self) -> int:
        return sum(c.total_bytes for c in self.caches)

    def enforce(self, preferred_keep: _BoundedSnapshotLRU | None = None) -> None:
        while self.total_bytes > self.max_bytes:
            # Prefer evicting oldest entry from caches that still have items (evict non-preferred first if tied, or oldest overall)
            candidates = [c for c in self.caches if len(c) > 0]
            if not candidates:
                break
            victim = max(candidates, key=lambda c: (c.total_bytes, len(c), 0 if c is preferred_keep else 1))
            victim.popitem(last=False)


class _BoundedSnapshotLRU(collections.OrderedDict):
    """在 __setitem__ 入口统一强制槽位数与真实 UTF-8 字节上限的受控快照 LRU 字典（任何分支直接赋值均不可能绕过淘汰）。"""

    def __init__(
        self,
        max_slots: int = 64,
        max_bytes: int = 8 * 1024 * 1024,
        shared_budget: _SnapshotByteBudget | None = None,
    ) -> None:
        super().__init__()
        self.max_slots = max(1, int(max_slots))
        self.max_bytes = max(1024, int(max_bytes))
        self._sizes: dict[Any, int] = {}
        self.total_bytes: int = 0
        self._budget = shared_budget
        if self._budget is not None:
            self._budget.caches.append(self)

    def __setitem__(self, key: Any, value: Any) -> None:
        sz = _measure_snapshot_utf8_bytes(value)
        if key in self:
            old_sz = self._sizes.pop(key, 0)
            self.total_bytes = max(0, self.total_bytes - old_sz)
            super().__delitem__(key)
        if sz > self.max_bytes:
            return
        super().__setitem__(key, value)
        self.move_to_end(key)
        self._sizes[key] = sz
        self.total_bytes += sz
        while len(self) > self.max_slots or self.total_bytes > self.max_bytes:
            self.popitem(last=False)
        if self._budget is not None:
            self._budget.enforce(preferred_keep=self)

    def __delitem__(self, key: Any) -> None:
        super().__delitem__(key)
        old_sz = self._sizes.pop(key, 0)
        self.total_bytes = max(0, self.total_bytes - old_sz)

    def pop(self, key: Any, *args: Any) -> Any:
        if key in self:
            val = self[key]
            del self[key]
            return val
        if args:
            return args[0]
        raise KeyError(key)

    def popitem(self, last: bool = True) -> tuple[Any, Any]:
        k, v = super().popitem(last=last)
        old_sz = self._sizes.pop(k, 0)
        self.total_bytes = max(0, self.total_bytes - old_sz)
        return k, v

    def clear(self) -> None:
        super().clear()
        self._sizes.clear()
        self.total_bytes = 0




class _TrackedPageDict(dict):
    """监控连接池槽位页面绑定的轻量字典：每次写入或更新 `pool._pages[slot] = page` 自动刷新四元组最近活跃归属。"""

    def __init__(self, on_bind: Callable[[str], None] | None = None) -> None:
        super().__init__()
        self._on_bind = on_bind

    def __setitem__(self, key: str, value: Any) -> None:
        super().__setitem__(key, value)
        if self._on_bind is not None and value is not None:
            self._on_bind(str(key))
