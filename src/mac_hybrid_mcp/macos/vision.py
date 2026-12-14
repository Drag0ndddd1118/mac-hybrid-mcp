"""纯内存极速截屏（支持台前调度离屏窗口后台直截）、32-bit CGImage 零拷贝离线 Vision OCR、录屏 TCC 权限热诊断与高密度带坐标纯文本布局摘要模块（v1.9.0）。"""

from __future__ import annotations

import hashlib
import io
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from typing import Any

import numpy as np
from PIL import Image as PILImage, ImageDraw

from ..presence import PresenceCoordinator
from ..security import SecurityGateway, SecurityViolationError, is_secure_event_input_enabled
from ..session_mux import resolve_effective_session_id
from .ax import MacAXInspector


DEFAULT_VISION_MAX_DIM = 1568
MAX_SNAPSHOT_HISTORY = 16

FAIL_CLOSED_GROUNDING_CONTRACT = (
    "FAIL_CLOSED_VISUAL_CONTRACT: Verify the attached image against image_byte_length, ocr_text_digest, ocr_layout_lines, and visible_windows. "
    "If your remote MCP bridge filtered the image block into {} or unreadable bytes, rely STRICTLY on ocr_layout_lines / ocr_text_digest and visible_windows "
    "and explicitly report 'image payload filtered by bridge'. NEVER infer, guess, or fabricate contact names, chat messages, "
    "or UI states from prior conversation or cross-device user remarks."
)


_SR_PERM_GRANTED_CACHE: bool = False


def check_screen_recording_permission() -> bool:
    global _SR_PERM_GRANTED_CACHE
    if _SR_PERM_GRANTED_CACHE:
        return True
    """预检当前守护进程是否已获得生效的 macOS 屏幕录制（Screen Recording）TCC 权限。"""
    if sys.platform != "darwin":
        return True
    try:
        import Quartz

        if hasattr(Quartz, "CGPreflightScreenCaptureAccess"):
            _ok = bool(Quartz.CGPreflightScreenCaptureAccess())
            if _ok:
                _SR_PERM_GRANTED_CACHE = True
            return _ok
    except Exception:
        pass
    return True


def diagnose_screen_capture_health(
    preflight_ok: bool,
    ocr_count: int,
    visible_windows: list[dict[str, Any]],
    rgb_std: float = 25.0,
) -> tuple[str, str]:
    """诊断 macOS 录屏权限热开启后守护进程未重启导致的“空桌面壁纸截图”退化（纯 Python 可单测）。"""
    if not preflight_ok:
        return (
            "permission_denied_or_needs_restart",
            "当前进程尚未生效 macOS「屏幕录制」权限。若你刚在「系统设置 - 隐私与安全性 - 录屏与系统录音」勾选授权，请重启本地 MacHybridMCP 服务使权限在当前守护进程中激活，否则系统截图接口仅返回空桌面壁纸。",
        )
    if ocr_count == 0:
        non_empty_titles = sum(1 for w in (visible_windows or []) if str(w.get("title") or "").strip())
        if len(visible_windows or []) >= 2 and non_empty_titles == 0:
            return (
                "needs_service_restart",
                "检测到可见应用窗口标题全部被系统抹空且 OCR 为 0 条：这是 macOS 现场授予录屏权限后守护进程尚未重启的典型特征。请重启本地 MacHybridMCP 服务以激活窗口像素采集。",
            )
        if rgb_std < 2.0:
            return (
                "blank_frame",
                "当前截取画面接近纯色空白帧（窗口可能处于未渲染或空白页状态）。",
            )
    return ("ok", "")


def compute_vision_downscale(
    width: int,
    height: int,
    max_dimension: int = DEFAULT_VISION_MAX_DIM,
) -> tuple[int, int, float]:
    w = max(1, int(width))
    h = max(1, int(height))
    cap = int(max_dimension)
    longest = max(w, h)
    if cap <= 0 or longest <= cap:
        return w, h, 1.0
    scale = cap / float(longest)
    sw = max(1, int(round(w * scale)))
    sh = max(1, int(round(h * scale)))
    return sw, sh, scale


def project_image_pixel_to_logical(
    img_x: float,
    img_y: float,
    offset_x: int = 0,
    offset_y: int = 0,
    coordinate_scale: float = 1.0,
) -> tuple[float, float]:
    sc = float(coordinate_scale) if coordinate_scale > 0 else 1.0
    return round(float(offset_x) + float(img_x) * sc, 2), round(float(offset_y) + float(img_y) * sc, 2)


def compute_focus_crop_region(
    center_logical_x: float,
    center_logical_y: float,
    display_bounds: tuple[int, int, int, int],
    zoom: float = 2.5,
    base_span: tuple[int, int] = (1400, 900),
) -> tuple[int, int, int, int]:
    dx, dy, dw, dh = [int(v) for v in display_bounds]
    dw = max(64, dw)
    dh = max(64, dh)
    eff_zoom = max(1.2, min(8.0, float(zoom or 2.5)))

    ref_w = min(dw, max(320, int(base_span[0])))
    ref_h = min(dh, max(240, int(base_span[1])))
    rw = max(120, min(dw, int(round(ref_w / eff_zoom))))
    rh = max(90, min(dh, max(1, int(round(ref_h / eff_zoom)))))

    rx = int(round(float(center_logical_x) - rw / 2.0))
    ry = int(round(float(center_logical_y) - rh / 2.0))
    rx = max(dx, min(dx + dw - rw, rx))
    ry = max(dy, min(dy + dh - rh, ry))
    return (rx, ry, rw, rh)


def compute_union_display_bounds(display_rects: list[tuple[int, int, int, int]]) -> tuple[int, int, int, int]:
    valid = [(int(x), int(y), int(w), int(h)) for (x, y, w, h) in display_rects if w > 0 and h > 0]
    if not valid:
        return (0, 0, 1440, 900)
    min_x = min(r[0] for r in valid)
    min_y = min(r[1] for r in valid)
    max_x = max(r[0] + r[2] for r in valid)
    max_y = max(r[1] + r[3] for r in valid)
    return (min_x, min_y, max(1, max_x - min_x), max(1, max_y - min_y))


def compute_frame_signature_change_ratio(
    sig_before: np.ndarray | None,
    sig_after: np.ndarray | None,
    pixel_threshold: int = 12,
) -> float:
    """计算动作前后 48x48 窗口微缩帧的像素变化率（0.0 代表 0% 变化，-1.0 代表不可比；纯 Python 可单测）。"""
    if sig_before is None or sig_after is None or sig_before.shape != sig_after.shape or sig_before.size == 0:
        return -1.0
    diff = np.abs(sig_after.astype(np.int16) - sig_before.astype(np.int16))
    mask = (diff.max(axis=2) > pixel_threshold) if diff.ndim == 3 else (diff > pixel_threshold)
    return float(np.count_nonzero(mask)) / float(max(1, mask.size))


def compute_dirty_rect(
    prev_rgb: np.ndarray | None,
    curr_rgb: np.ndarray,
    pixel_threshold: int = 18,
    min_changed_ratio: float = 0.0008,
    pad: int = 64,
) -> tuple[bool, tuple[int, int, int, int] | None, float]:
    if prev_rgb is None or prev_rgb.shape != curr_rgb.shape:
        return True, None, 1.0

    p_sub = prev_rgb[::2, ::2].astype(np.int16)
    c_sub = curr_rgb[::2, ::2].astype(np.int16)
    diff_mask = np.abs(c_sub - p_sub).max(axis=2) > pixel_threshold
    total_px = diff_mask.size
    changed_px = int(np.count_nonzero(diff_mask))
    ratio = changed_px / max(1, total_px)

    if ratio < min_changed_ratio:
        return False, None, ratio
    if ratio > 0.45:
        return True, None, ratio

    ys, xs = np.nonzero(diff_mask)
    h, w = curr_rgb.shape[:2]
    x1 = max(0, int(xs.min()) * 2 - pad)
    y1 = max(0, int(ys.min()) * 2 - pad)
    x2 = min(w, int(xs.max()) * 2 + pad)
    y2 = min(h, int(ys.max()) * 2 + pad)
    if (x2 - x1) * (y2 - y1) >= 0.72 * (w * h):
        return True, None, ratio
    return True, (x1, y1, x2, y2), ratio


def apply_privacy_redaction_numpy(
    rgb: np.ndarray,
    boxes: list[tuple[int, int, int, int]],
    origin_xy: tuple[int, int] = (0, 0),
) -> int:
    if not boxes:
        return 0
    ox, oy = origin_xy
    h, w = rgb.shape[:2]
    count = 0
    for bx, by, bw, bh in boxes:
        x1 = max(0, bx - ox)
        y1 = max(0, by - oy)
        x2 = min(w, bx + bw - ox)
        y2 = min(h, by + bh - oy)
        if x2 > x1 and y2 > y1:
            rgb[y1:y2, x1:x2] = (26, 28, 34)
            rgb[y1 : min(y2, y1 + 2), x1:x2] = (90, 100, 120)
            rgb[max(y1, y2 - 2) : y2, x1:x2] = (90, 100, 120)
            count += 1
    return count


def apply_privacy_mask_numpy(rgb: np.ndarray, mask: np.ndarray | None) -> int:
    if mask is None:
        return 0
    eff_mask = mask
    if eff_mask.shape != rgb.shape[:2]:
        if eff_mask.size == 0:
            return 0
        scaled_mask_im = PILImage.fromarray(eff_mask.astype(np.uint8) * 255).resize(
            (rgb.shape[1], rgb.shape[0]),
            PILImage.NEAREST,
        )
        eff_mask = np.array(scaled_mask_im) > 0
    px_count = int(np.count_nonzero(eff_mask))
    if px_count <= 0:
        return 0
    rgb[eff_mask] = (26, 28, 34)
    return px_count


def encode_pil_fast(img: PILImage.Image, quality: int = 72, prefer_webp: bool = False) -> tuple[bytes, str]:
    q = max(10, min(95, int(quality)))
    if prefer_webp:
        try:
            buf = io.BytesIO()
            img.save(buf, "WEBP", quality=q, method=0)
            data = buf.getvalue()
            if len(data) > 32:
                return data, "webp"
        except Exception:
            pass
    buf = io.BytesIO()
    rgb_img = img if img.mode == "RGB" else img.convert("RGB")
    rgb_img.save(buf, "JPEG", quality=q)
    return buf.getvalue(), "jpeg"


def build_ocr_text_digest(ocr_items: list[dict[str, Any]], max_lines: int = 60) -> list[str]:
    if not ocr_items:
        return []
    sorted_items = sorted(ocr_items, key=lambda it: (round(float(it.get("center_y", 0.0)) / 14.0), float(it.get("center_x", 0.0))))
    seen: set[str] = set()
    digest: list[str] = []
    for it in sorted_items:
        txt = str(it.get("text", "")).strip()
        if not txt or txt in seen:
            continue
        seen.add(txt)
        digest.append(txt[:100])
        if len(digest) >= max_lines:
            break
    return digest


def build_structured_ocr_layout(ocr_items: list[dict[str, Any]], max_rows: int = 44) -> list[str]:
    """生成带精确逻辑点击坐标的高密度行分组 OCR 摘要（供剥离图片块的纯文本远程网关精准阅读微信消息与点击坐标，纯 Python 可单测）。"""
    if not ocr_items:
        return []
    sorted_items = sorted(ocr_items, key=lambda it: (float(it.get("center_y", 0.0)), float(it.get("center_x", 0.0))))
    rows: list[list[dict[str, Any]]] = []
    for it in sorted_items:
        txt = str(it.get("text", "")).strip()
        if not txt:
            continue
        cy = float(it.get("center_y", 0.0))
        if rows and abs(cy - float(rows[-1][0].get("center_y", 0.0))) <= 14.0:
            rows[-1].append(it)
        else:
            rows.append([it])

    formatted: list[str] = []
    for r in rows[:max_rows]:
        r.sort(key=lambda x: float(x.get("center_x", 0.0)))
        row_y = int(round(sum(float(x.get("center_y", 0.0)) for x in r) / len(r)))
        segs = []
        for cell in r[:8]:
            t = str(cell.get("text", "")).strip()[:64]
            cx = int(round(float(cell.get("center_x", 0.0))))
            cy = int(round(float(cell.get("center_y", 0.0))))
            segs.append(f"{t} @(x={cx},y={cy})")
        formatted.append(f"[y={row_y}] " + " | ".join(segs))
    return formatted


class MacVisionEngine:
    """负责多屏/离屏窗口精确内存截屏、16 槽位环形 snapshot_id 坐标矩阵绑定、32-bit 零拷贝 Vision OCR 与录屏权限诊断。"""

    def __init__(
        self,
        presence: PresenceCoordinator,
        security: SecurityGateway,
        ax: MacAXInspector,
        default_max_dimension: int = DEFAULT_VISION_MAX_DIM,
        prefer_webp: bool = False,
    ):
        self.presence = presence
        self.security = security
        self.ax = ax
        self.default_max_dimension = int(default_max_dimension)
        self.prefer_webp = bool(prefer_webp)
        self._state_lock = threading.RLock()
        self._known_window_meta: dict[int, tuple[tuple[int, int, int, int], str]] = {}
        self._frames: OrderedDict[tuple, np.ndarray] = OrderedDict()
        self._ocr_cache: OrderedDict[tuple[str, int | None], tuple[float, list[dict[str, Any]]]] = OrderedDict()
        self._snapshot_seq: int = 0
        self._snapshot_ring: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._session_last_snapshot: dict[str, str] = {}
        self._tls = threading.local()

    def invalidate_ocr_cache(self, window_id: int | None = None) -> None:
        with self._state_lock:
            if window_id is None:
                self._ocr_cache.clear()
            else:
                for key in list(self._ocr_cache):
                    if key[1] in (None, int(window_id)):
                        self._ocr_cache.pop(key)

    def store_ocr_cache(self, window_id: int | None, items: list[dict[str, Any]], session_id: str = "") -> None:
        with self._state_lock:
            key = (resolve_effective_session_id(session_id), int(window_id) if window_id is not None else None)
            self._ocr_cache[key] = (time.monotonic(), list(items))
            self._ocr_cache.move_to_end(key)
            if len(self._ocr_cache) > 32:
                self._ocr_cache.popitem(last=False)

    def get_recent_or_run_ocr(
        self,
        window_id: int | None = None,
        max_age_sec: float = 1.8,
        use_cache: bool = True,
    ) -> list[dict[str, Any]]:
        key = int(window_id) if window_id is not None else None
        self.presence.require_available()
        if use_cache and max_age_sec > 0:
            now = time.monotonic()
            with self._state_lock:
                hit = self._ocr_cache.get((resolve_effective_session_id(), key))
                if hit is not None and (now - hit[0] <= max_age_sec):
                    return list(hit[1])
        items = self.ocr_screen_text(window_id=key)
        self.store_ocr_cache(key, items)
        return items

    def _resolve_snapshot_entry_locked(self, snapshot_id: str = "", session_id: str = "") -> dict[str, Any] | None:
        sid = resolve_effective_session_id(session_id)
        ident = snapshot_id or self._session_last_snapshot.get(sid, "")
        entry = self._snapshot_ring.get(ident)
        if snapshot_id and (not entry or entry["session_id"] != sid):
            raise SecurityViolationError("快照不存在或不属于当前任务，请重新截图")
        if entry and time.monotonic() - entry["ts"] > 90:
            raise SecurityViolationError("快照已过期，请重新截图")
        return entry

    def get_mark(self, mark_id: int, snapshot_id: str = "", session_id: str = "") -> dict[str, Any] | None:
        with self._state_lock:
            entry = self._resolve_snapshot_entry_locked(snapshot_id=snapshot_id, session_id=session_id)
            marks_src = entry["marks"] if entry else {}
            info = marks_src.get(int(mark_id))
            return dict(info) if info is not None else None

    def get_last_snapshot_meta(self, snapshot_id: str = "", session_id: str = "") -> dict[str, Any] | None:
        with self._state_lock:
            try:
                entry = self._resolve_snapshot_entry_locked(snapshot_id=snapshot_id, session_id=session_id)
                return dict(entry) if entry else None
            except Exception:
                return None

    def map_screenshot_pixel_to_logical(
        self,
        img_x: float,
        img_y: float,
        snapshot_id: str = "",
        session_id: str = "",
    ) -> tuple[float, float]:
        with self._state_lock:
            entry = self._resolve_snapshot_entry_locked(snapshot_id=snapshot_id, session_id=session_id)
            if not entry:
                raise SecurityViolationError("当前任务没有有效截图，请先截图")
            ox, oy, cscale = entry["transform"]
            img_sz = entry.get("image_size")
            log_bounds = entry.get("logical_bounds")
        # 防二次叠加保护：若局部窗口截图 (ox>0 或 oy>0) 下模型把 ocr_layout_lines 中已含窗口偏移的全局逻辑坐标 @(x=...,y=...) 误传进 img_x/img_y：
        # 当点超出局部图片宽高，或 cscale≈1 且点已落在全局窗口外框内但加偏移后会越出窗口右/下边界时，直接按全局逻辑坐标返回！
        fx, fy = float(img_x), float(img_y)
        if (ox != 0 or oy != 0) and img_sz and log_bounds:
            iw, ih = float(img_sz[0]), float(img_sz[1])
            bx, by, bw, bh = [float(v) for v in log_bounds]
            in_global_win = (bx <= fx <= bx + bw) and (by <= fy <= by + bh)
            projected_x, projected_y = project_image_pixel_to_logical(fx, fy, offset_x=ox, offset_y=oy, coordinate_scale=cscale)
            projected_out_of_win = not ((bx <= projected_x <= bx + bw) and (by <= projected_y <= by + bh))
            if in_global_win and (fx > iw or fy > ih or (abs(cscale - 1.0) < 0.05 and projected_out_of_win)):
                return round(fx, 2), round(fy, 2)
        return project_image_pixel_to_logical(fx, fy, offset_x=ox, offset_y=oy, coordinate_scale=cscale)

    @staticmethod
    def _resolve_display_capture_bounds(all_displays: bool = False) -> tuple[int, int, int, int]:
        if sys.platform != "darwin":
            return (0, 0, 1440, 900)
        import Quartz

        if not all_displays:
            mid = Quartz.CGMainDisplayID()
            mb = Quartz.CGDisplayBounds(mid)
            return (
                int(mb.origin.x),
                int(mb.origin.y),
                max(1, int(mb.size.width)),
                max(1, int(mb.size.height)),
            )

        try:
            err, active_ids, count = Quartz.CGGetActiveDisplayList(16, None, None)
            if err == 0 and active_ids and count > 0:
                rects = []
                for did in list(active_ids)[: int(count)]:
                    b = Quartz.CGDisplayBounds(did)
                    rects.append((int(b.origin.x), int(b.origin.y), int(b.size.width), int(b.size.height)))
                return compute_union_display_bounds(rects)
        except Exception:
            pass

        mid = Quartz.CGMainDisplayID()
        mb = Quartz.CGDisplayBounds(mid)
        return (int(mb.origin.x), int(mb.origin.y), max(1, int(mb.size.width)), max(1, int(mb.size.height)))

    @staticmethod
    def _cgimage_to_rgb_numpy(cg_img) -> np.ndarray | None:
        import Quartz

        if cg_img is None:
            return None
        w = int(Quartz.CGImageGetWidth(cg_img))
        h = int(Quartz.CGImageGetHeight(cg_img))
        if w <= 0 or h <= 0:
            return None
        bpr = int(Quartz.CGImageGetBytesPerRow(cg_img))
        prov = Quartz.CGImageGetDataProvider(cg_img)
        raw = Quartz.CGDataProviderCopyData(prov)
        if raw is None:
            return None
        arr = np.frombuffer(raw, dtype=np.uint8)
        if arr.size < h * bpr:
            return None
        px = arr[: h * bpr].reshape((h, bpr))[:, : w * 4].reshape((h, w, 4))
        binfo = int(Quartz.CGImageGetBitmapInfo(cg_img))
        if (binfo & Quartz.kCGBitmapByteOrderMask) == Quartz.kCGBitmapByteOrder32Little:
            return np.ascontiguousarray(px[:, :, [2, 1, 0]])
        return np.ascontiguousarray(px[:, :, :3])

    @staticmethod
    def _rgb_numpy_to_cgimage(rgb: np.ndarray):
        """构造 CoreGraphics 原生支持的 32-bit RGBX (kCGImageAlphaNoneSkipLast) CGImage（修复 24-bit CGImageCreate 返回 None 的问题）。"""
        import Quartz

        h, w = rgb.shape[:2]
        rgba = np.empty((h, w, 4), dtype=np.uint8)
        rgba[:, :, :3] = rgb
        rgba[:, :, 3] = 255
        provider = Quartz.CGDataProviderCreateWithData(None, rgba, rgba.nbytes, None)
        color_space = Quartz.CGColorSpaceCreateDeviceRGB()
        binfo = int(Quartz.kCGBitmapByteOrder32Big) | int(Quartz.kCGImageAlphaNoneSkipLast)
        cg_img = Quartz.CGImageCreate(
            w,
            h,
            8,
            32,
            w * 4,
            color_space,
            binfo,
            provider,
            None,
            False,
            Quartz.kCGRenderingIntentDefault,
        )
        return cg_img, rgba

    def _capture_rgb_and_meta(
        self,
        window_id: int | None = None,
        region: tuple[int, int, int, int] | None = None,
        all_displays: bool = False,
        preserve_retina: bool = False,
    ) -> tuple[np.ndarray, tuple[int, int], str]:
        self.presence.require_available()
        if is_secure_event_input_enabled():
            raise SecurityViolationError("系统安全输入期间暂停截图")
        if self.presence.is_privacy_shield_active():
            raise SecurityViolationError("人机接力隐私护盾生效中：等待用户输入期间已物理暂停云端截屏")
        import Quartz

        ordered_wins = self.ax.list_visible_windows(preserve_z_order=True)
        self._tls.last_ordered_wins = ordered_wins
        self.presence.pulse_display_wake(4)
        owner_app = ""

        if window_id is not None:
            wid = int(window_id)
            origin = (0, 0)
            logical_sz = None
            matched_win = False
            wins_info = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionIncludingWindow, wid)
            for w in wins_info or []:
                if int(w.get(Quartz.kCGWindowNumber, -1)) == wid:
                    matched_win = True
                    owner_app = str(w.get(Quartz.kCGWindowOwnerName, "") or "")
                    meta = {
                        "app": owner_app,
                        "title": str(w.get(Quartz.kCGWindowName, "") or ""),
                    }
                    self.security.check_window_capture_allowed(meta)
                    b = w.get(Quartz.kCGWindowBounds, {}) or {}
                    origin = (int(b.get("X", 0)), int(b.get("Y", 0)))
                    lw, lh = int(b.get("Width", 0)), int(b.get("Height", 0))
                    if lw > 0 and lh > 0:
                        logical_sz = (lw, lh)
                    break

            if not matched_win:
                raise RuntimeError(f"window_id {wid} closed or unavailable in WindowServer")

            # 纯内存零焦点抢占优先截屏：直接从 WindowServer 读取窗口离屏纹理（4ms，即使应用主线程正满载编译或停靠在台前调度侧栏也不阻塞！）
            cg_img = Quartz.CGWindowListCreateImage(
                Quartz.CGRectNull,
                Quartz.kCGWindowListOptionIncludingWindow,
                wid,
                Quartz.kCGWindowImageBoundsIgnoreFraming,
            )
            cg_w = int(Quartz.CGImageGetWidth(cg_img)) if cg_img is not None else 0
            cg_h = int(Quartz.CGImageGetHeight(cg_img)) if cg_img is not None else 0
            if (cg_img is None or cg_w < 64 or cg_h < 64) and owner_app:
                pid, _ = self.ax.get_window_owner_info(wid)
                unparked = self.ax.ensure_window_ready_for_physical_click(pid, wid, owner_app)
                if unparked:
                    wid = int(unparked.get("window_id") or wid)
                    origin = (int(unparked["x"]), int(unparked["y"]))
                    logical_sz = (int(unparked["width"]), int(unparked["height"]))
                    cg_img = Quartz.CGWindowListCreateImage(
                        Quartz.CGRectNull,
                        Quartz.kCGWindowListOptionIncludingWindow,
                        wid,
                        Quartz.kCGWindowImageBoundsIgnoreFraming,
                    )
                    cg_w = int(Quartz.CGImageGetWidth(cg_img)) if cg_img is not None else 0
                    cg_h = int(Quartz.CGImageGetHeight(cg_img)) if cg_img is not None else 0
            elif logical_sz and (logical_sz[0] < 240 or logical_sz[1] < 240) and cg_w > logical_sz[0] * 3:
                # 台前调度侧栏缩略窗：WindowServer 纹理仍是完整 Retina 尺寸，修正其真实逻辑宽高而不偷焦点
                logical_sz = (max(1, cg_w // 2), max(1, cg_h // 2))

            if logical_sz and logical_sz[0] > 0 and logical_sz[1] > 0:
                with self._state_lock:
                    self._known_window_meta[int(wid)] = ((int(origin[0]), int(origin[1]), int(logical_sz[0]), int(logical_sz[1])), str(owner_app or ""))
                    if len(self._known_window_meta) > 64:
                        self._known_window_meta.pop(next(iter(self._known_window_meta)))
            fallback_rect = None
        else:
            if region is not None:
                rx, ry, rw, rh = [int(v) for v in region]
                rw, rh = max(1, rw), max(1, rh)
            else:
                rx, ry, rw, rh = self._resolve_display_capture_bounds(all_displays=all_displays)
            rect = Quartz.CGRectMake(rx, ry, rw, rh)
            origin = (rx, ry)
            logical_sz = (rw, rh)
            fallback_rect = (rx, ry, rw, rh)
            cg_img = None
            if hasattr(Quartz, "CGWindowListCreateImageFromArray"):
                try:
                    _on_screen = Quartz.CGWindowListCopyWindowInfo(
                        Quartz.kCGWindowListOptionOnScreenOnly,
                        Quartz.kCGNullWindowID,
                    ) or []
                    _keep_ids = []
                    for _w in _on_screen:
                        _owner = str(_w.get(Quartz.kCGWindowOwnerName, "") or "").lower()
                        _layer = int(_w.get(Quartz.kCGWindowLayer, 0))
                        if _owner == "machybridmcp" and _layer >= 0:
                            continue
                        _wid = int(_w.get(Quartz.kCGWindowNumber, 0))
                        if _wid > 0:
                            _keep_ids.append(_wid)
                    if _keep_ids:
                        cg_img = Quartz.CGWindowListCreateImageFromArray(
                            rect,
                            _keep_ids,
                            Quartz.kCGWindowImageDefault,
                        )
                except Exception:
                    cg_img = None
            if cg_img is None:
                cg_img = Quartz.CGWindowListCreateImage(
                    rect,
                    Quartz.kCGWindowListOptionOnScreenOnly,
                    Quartz.kCGNullWindowID,
                    Quartz.kCGWindowImageDefault,
                )

        rgb = self._cgimage_to_rgb_numpy(cg_img)
        if rgb is None:
            tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False).name
            try:
                cmd = ["screencapture", "-x"]
                if window_id is not None:
                    cmd.extend(["-o", "-l", str(int(window_id))])
                elif fallback_rect is not None:
                    fx, fy, fw, fh = fallback_rect
                    cmd.extend(["-R", f"{fx},{fy},{fw},{fh}"])
                else:
                    cmd.append("-m")
                cmd.append(tmp)
                subprocess.run(cmd, check=True, capture_output=True)
                with PILImage.open(tmp) as im:
                    rgb = np.array(im.convert("RGB"))
            finally:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

        self._tls.last_logical_size = logical_sz
        if (not preserve_retina) and logical_sz and (rgb.shape[1], rgb.shape[0]) != logical_sz:
            rgb = np.array(PILImage.fromarray(rgb).resize(logical_sz, PILImage.BILINEAR))

        if window_id is None and self.security.privacy_redact:
            mask_h = logical_sz[1] if logical_sz else rgb.shape[0]
            mask_w = logical_sz[0] if logical_sz else rgb.shape[1]
            mask = self.security.compute_privacy_redaction_mask(
                mask_h,
                mask_w,
                ordered_wins,
                origin_xy=origin,
            )
            apply_privacy_mask_numpy(rgb, mask)

        return rgb, origin, owner_app

    def _invoke_capture_rgb_and_meta(
        self,
        window_id: int | None = None,
        region: tuple[int, int, int, int] | None = None,
        all_displays: bool = False,
        preserve_retina: bool = False,
    ) -> tuple[np.ndarray, tuple[int, int], str]:
        try:
            return self._capture_rgb_and_meta(
                window_id=window_id,
                region=region,
                all_displays=all_displays,
                preserve_retina=preserve_retina,
            )
        except TypeError:
            return self._capture_rgb_and_meta(
                window_id=window_id,
                region=region,
                all_displays=all_displays,
            )

    def capture_window_frame_signature(self, window_id: int | None) -> np.ndarray | None:
        """在 < 2ms 纯内存中抓取目标窗口 48x48 采样签名，用于检测后台注入/点击 0% 画面变化的假阳性。"""
        if sys.platform != "darwin" or not window_id or int(window_id) <= 0 or self.presence.is_privacy_shield_active():
            return None
        try:
            import Quartz

            cg_img = Quartz.CGWindowListCreateImage(
                Quartz.CGRectNull,
                Quartz.kCGWindowListOptionIncludingWindow,
                int(window_id),
                Quartz.kCGWindowImageBoundsIgnoreFraming,
            )
            rgb = self._cgimage_to_rgb_numpy(cg_img)
            if rgb is None or rgb.size == 0:
                return None
            h, w = rgb.shape[:2]
            step_y = max(1, h // 64)
            step_x = max(1, w // 64)
            sub = rgb[::step_y, ::step_x]
            return np.array(PILImage.fromarray(sub).resize((48, 48), PILImage.BILINEAR), dtype=np.uint8)
        except Exception:
            return None

    def capture_rgb_in_memory(
        self,
        window_id: int | None = None,
        region: tuple[int, int, int, int] | None = None,
        all_displays: bool = False,
    ) -> tuple[np.ndarray, tuple[int, int]]:
        rgb, origin, _ = self._invoke_capture_rgb_and_meta(window_id=window_id, region=region, all_displays=all_displays)
        return rgb, origin

    def draw_som_annotations(
        self,
        pil_img: PILImage.Image,
        app_name: str,
        origin_xy: tuple[int, int] = (0, 0),
        render_scale: float = 1.0,
    ) -> tuple[list[dict[str, Any]], dict[int, dict[str, Any]]]:
        target_app = app_name
        if not target_app:
            wins = self.ax.list_visible_windows(preserve_z_order=True)
            if wins:
                target_app = wins[0]["app"]
        if not target_app:
            return [], {}

        _, elements = self.ax.collect_ui_elements(target_app, include_ref=False, use_cache=False)
        draw = ImageDraw.Draw(pil_img)
        ox, oy = origin_xy
        w, h = pil_img.size
        marks_out: list[dict[str, Any]] = []
        new_marks: dict[int, dict[str, Any]] = {}

        mark_id = 1
        for el in elements:
            cx, cy = el.get("center_x"), el.get("center_y")
            if cx is None or cy is None:
                continue
            lx, ly = (float(cx) - ox) * render_scale, (float(cy) - oy) * render_scale
            if not (0 <= lx < w and 0 <= ly < h):
                continue
            tag = str(mark_id)
            tw = 8 * len(tag) + 8
            bx1, by1 = max(0, int(lx - tw / 2)), max(0, int(ly - 9))
            bx2, by2 = min(w - 1, bx1 + tw), min(h - 1, by1 + 18)
            draw.rectangle([bx1, by1, bx2, by2], fill=(220, 38, 38), outline=(255, 255, 255), width=1)
            draw.text((bx1 + 4, by1 + 2), tag, fill=(255, 255, 255))
            info = {"mark": mark_id, "role": el["role"], "title": el["title"], "x": cx, "y": cy, "app": target_app}
            new_marks[mark_id] = info
            marks_out.append(info)
            mark_id += 1
            if mark_id > 80:
                break

        return marks_out, new_marks

    def ocr_from_rgb(
        self,
        rgb: np.ndarray,
        origin_xy: tuple[int, int] = (0, 0),
        logical_size: tuple[int, int] | None = None,
    ) -> list[dict[str, Any]]:
        if sys.platform != "darwin":
            raise RuntimeError("Vision OCR 仅在 macOS 上可用")

        import Foundation

        ns: dict = {}
        try:
            import Vision

            req_cls = Vision.VNRecognizeTextRequest
            handler_cls = Vision.VNImageRequestHandler
            accurate_level = Vision.VNRequestTextRecognitionLevelAccurate
        except Exception:
            import objc

            objc.loadBundle("Vision", bundle_path="/System/Library/Frameworks/Vision.framework", module_globals=ns)
            req_cls = ns["VNRecognizeTextRequest"]
            handler_cls = ns["VNImageRequestHandler"]
            accurate_level = 0

        ox, oy = origin_xy
        lh, lw = (logical_size[1], logical_size[0]) if logical_size else rgb.shape[:2]

        req = req_cls.alloc().init()
        req.setRecognitionLevel_(accurate_level)
        req.setUsesLanguageCorrection_(True)
        raw_langs = os.environ.get("MCP_OCR_LANGUAGES", "").strip()
        ocr_langs = [s.strip() for s in raw_langs.split(",") if s.strip()] if raw_langs else ["zh-Hans", "en-US"]
        req.setRecognitionLanguages_(ocr_langs)

        empty_opts = Foundation.NSDictionary.dictionary()
        handler = None
        _keep_alive_buf = None
        try:
            cg_img, _keep_alive_buf = self._rgb_numpy_to_cgimage(rgb)
            if cg_img is not None:
                handler = handler_cls.alloc().initWithCGImage_options_(cg_img, empty_opts)
        except Exception:
            handler = None

        if handler is None:
            png_buf = io.BytesIO()
            PILImage.fromarray(rgb).save(png_buf, "PNG", compress_level=1)
            raw_png = png_buf.getvalue()
            ns_data = Foundation.NSData.dataWithBytes_length_(raw_png, len(raw_png))
            handler = handler_cls.alloc().initWithData_options_(ns_data, empty_opts)

        perf_res = handler.performRequests_error_([req], None)
        if isinstance(perf_res, tuple):
            ok, err = perf_res[0], (perf_res[1] if len(perf_res) > 1 else None)
        else:
            ok, err = bool(perf_res), None
        if not ok:
            raise RuntimeError(f"Vision OCR 执行失败：{err}")

        items: list[dict[str, Any]] = []
        for obs in req.results() or []:
            cands = obs.topCandidates_(1)
            if not cands:
                continue
            txt = str(cands[0].string() or "").strip()
            if not txt:
                continue
            bb = obs.boundingBox()
            bx = ox + float(bb.origin.x) * lw
            by = oy + (1.0 - float(bb.origin.y + bb.size.height)) * lh
            bw = float(bb.size.width) * lw
            bh = float(bb.size.height) * lh
            items.append(
                {
                    "text": txt,
                    "confidence": round(float(cands[0].confidence()), 3),
                    "center_x": round(bx + bw / 2.0, 1),
                    "center_y": round(by + bh / 2.0, 1),
                    "x": round(bx, 1),
                    "y": round(by, 1),
                    "w": round(bw, 1),
                    "h": round(bh, 1),
                }
            )
        return items

    def ocr_screen_text(
        self,
        window_id: int | None = None,
        region: tuple[int, int, int, int] | None = None,
    ) -> list[dict[str, Any]]:
        if hasattr(self, "_tls"):
            self._tls.last_logical_size = None
            self._tls.last_ordered_wins = None
        rgb, origin, _ = self._invoke_capture_rgb_and_meta(
            window_id=window_id,
            region=region,
            preserve_retina=True,
        )
        log_sz = getattr(getattr(self, "_tls", None), "last_logical_size", None)
        items = self.ocr_from_rgb(rgb, origin_xy=origin, logical_size=log_sz)
        if region is None:
            self.store_ocr_cache(window_id, items)
        return items

    def _safe_visible_windows_digest(self, limit: int = 12, preloaded_wins: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        try:
            raw_wins = preloaded_wins if preloaded_wins is not None else self.ax.list_visible_windows(preserve_z_order=True)
            redacted = self.security.redact_window_list_for_output(raw_wins)
            return [
                {
                    "app": w.get("app", ""),
                    "title": w.get("title", ""),
                    "window_id": w.get("window_id"),
                    "bounds": [w.get("x", 0), w.get("y", 0), w.get("width", 0), w.get("height", 0)],
                    **({"stage_manager_parked": True} if w.get("stage_manager_parked") else {}),
                }
                for w in redacted[:limit]
            ]
        except Exception:
            return []

    def capture_for_llm(
        self,
        window_id: int | None = None,
        region: tuple[int, int, int, int] | None = None,
        quality: int = 72,
        diff_only: bool = False,
        annotate_ui: bool = False,
        annotate_app: str = "",
        include_ocr: bool = True,
        detail_ocr: bool = False,
        all_displays: bool = False,
        max_dimension: int | None = None,
        focus_point: tuple[float, float] | list[float] | None = None,
        zoom: float = 2.5,
        focus_from_logical: bool = False,
        snapshot_id: str = "",
        session_id: str = "",
        allow_fullscreen_fallback: bool = False,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        eff_sid = resolve_effective_session_id(session_id)
        self.presence.require_available()
        prior_bounds = None
        magnifier_meta: dict[str, Any] | None = None
        eff_region = region
        preserve_retina = True
        is_magnifier = False
        if hasattr(self, "_tls"):
            self._tls.last_logical_size = None

        if focus_point is not None and len(focus_point) >= 2 and window_id is None and eff_region is None:
            fx, fy = float(focus_point[0]), float(focus_point[1])
            with self._state_lock:
                prior_entry = self._resolve_snapshot_entry_locked(snapshot_id=snapshot_id, session_id=eff_sid)
                prior_bounds = prior_entry["logical_bounds"] if (prior_entry and prior_entry.get("logical_bounds")) else None
                has_prior = prior_bounds is not None
            if (not focus_from_logical) and has_prior:
                cx_log, cy_log = self.map_screenshot_pixel_to_logical(fx, fy, snapshot_id=snapshot_id, session_id=eff_sid)
            else:
                cx_log, cy_log = fx, fy

            disp_bounds = prior_bounds if (prior_bounds is not None and sys.platform != "darwin") else self._resolve_display_capture_bounds(all_displays=all_displays)
            base_span = (min(1600, disp_bounds[2]), min(1000, disp_bounds[3]))
            eff_zoom = max(1.2, min(8.0, float(zoom or 2.5)))
            eff_region = compute_focus_crop_region(cx_log, cy_log, disp_bounds, zoom=eff_zoom, base_span=base_span)
            is_magnifier = True
            magnifier_meta = {
                "center_logical": [round(cx_log, 1), round(cy_log, 1)],
                "zoom": round(eff_zoom, 2),
                "crop_region": list(eff_region),
                "retina_native": True,
            }

        eff_window_id = window_id
        window_fallback_meta: dict[str, Any] | None = None
        try:
            rgb, origin, win_owner_app = self._invoke_capture_rgb_and_meta(
                window_id=eff_window_id,
                region=eff_region,
                all_displays=all_displays,
                preserve_retina=preserve_retina,
            )
        except Exception as cap_err:
            if eff_window_id is None or isinstance(cap_err, SecurityViolationError) or type(cap_err).__name__ == 'HumanYieldInterrupt':
                raise
            stale_wid = int(eff_window_id)
            with self._state_lock:
                cached_meta = self._known_window_meta.get(stale_wid)
            eff_window_id = None

            def _blocked_window_closed_payload(mode_tag: str, reason_msg: str) -> dict[str, Any]:
                return {
                    "ok": False,
                    "unchanged": False,
                    "window_closed": True,
                    "stale_window_id": stale_wid,
                    "visible_windows": self._safe_visible_windows_digest(),
                    "window_capture_fallback": {
                        "mode": mode_tag,
                        "stale_window_id": stale_wid,
                        "reason": reason_msg,
                    },
                    "capture_ms": round((time.perf_counter() - t0) * 1000, 1),
                }

            foreign_covering_app = ""
            if cached_meta is not None and not allow_fullscreen_fallback:
                cb_x, cb_y, cb_w, cb_h = cached_meta[0]
                cached_app_low = str(cached_meta[1] or "").strip().lower()
                if cached_app_low and cb_w > 0 and cb_h > 0:
                    try:
                        live_ws = self.ax.list_visible_windows(preserve_z_order=True)
                        probe_cx = float(cb_x) + float(cb_w) / 2.0
                        probe_cy = float(cb_y) + float(cb_h) / 2.0
                        for lw in (live_ws or []):
                            if lw.get("stage_manager_parked"):
                                continue
                            lx, ly = float(lw.get("x", 0)), float(lw.get("y", 0))
                            lw_w, lw_h = float(lw.get("width", 0)), float(lw.get("height", 0))
                            if lx <= probe_cx <= (lx + lw_w) and ly <= probe_cy <= (ly + lw_h):
                                top_owner = str(lw.get("app") or "").strip()
                                if top_owner and top_owner.lower() != cached_app_low:
                                    foreign_covering_app = top_owner
                                break
                    except Exception:
                        pass

            if foreign_covering_app and not allow_fullscreen_fallback:
                return _blocked_window_closed_payload(
                    "blocked_foreign_window_privacy_guard",
                    f"window_id {stale_wid} closed; region now exposes unrelated app {foreign_covering_app!r}",
                )

            if cached_meta is not None:
                cached_bounds, cached_app = cached_meta
                try:
                    eff_region = cached_bounds
                    rgb, origin, win_owner_app = self._invoke_capture_rgb_and_meta(
                        window_id=None,
                        region=eff_region,
                        all_displays=all_displays,
                        preserve_retina=preserve_retina,
                    )
                    if (
                        not allow_fullscreen_fallback
                        and win_owner_app
                        and cached_app
                        and win_owner_app.strip().lower() != str(cached_app).strip().lower()
                    ):
                        return _blocked_window_closed_payload(
                            "blocked_foreign_window_privacy_guard",
                            f"window_id {stale_wid} closed; captured owner {win_owner_app!r} != {cached_app!r}",
                        )
                    win_owner_app = win_owner_app or cached_app
                    window_fallback_meta = {"mode": "last_bounds_region", "stale_window_id": stale_wid, "region": list(cached_bounds), "reason": str(cap_err)}
                except Exception as reg_err:
                    if not allow_fullscreen_fallback:
                        return _blocked_window_closed_payload("blocked_fullscreen_privacy_guard", f"{cap_err}; region fallback failed: {reg_err}")
                    eff_region = None
                    rgb, origin, win_owner_app = self._invoke_capture_rgb_and_meta(
                        window_id=None,
                        region=None,
                        all_displays=all_displays,
                        preserve_retina=preserve_retina,
                    )
                    window_fallback_meta = {"mode": "full_screen", "stale_window_id": stale_wid, "reason": str(cap_err)}
            else:
                if not allow_fullscreen_fallback:
                    return _blocked_window_closed_payload("blocked_fullscreen_privacy_guard", str(cap_err))
                eff_region = None
                rgb, origin, win_owner_app = self._invoke_capture_rgb_and_meta(
                    window_id=None,
                    region=None,
                    all_displays=all_displays,
                    preserve_retina=preserve_retina,
                )
                window_fallback_meta = {"mode": "full_screen", "stale_window_id": stale_wid, "reason": str(cap_err)}
        self.presence.require_available()
        secure_input = is_secure_event_input_enabled()
        if secure_input:
            raise SecurityViolationError("系统安全输入期间暂停截图")

        crop_offset = origin
        changed_ratio = 1.0
        with self._state_lock:
            if window_id is None and eff_region is None:
                key = (eff_sid, all_displays, origin)
                prev = self._frames.pop(key, None)
                self._frames[key] = rgb
                while len(self._frames) > 4 or sum(frame.nbytes for frame in self._frames.values()) > 96 * 1024**2:
                    self._frames.popitem(last=False)
            if diff_only and window_id is None and eff_region is None:
                changed, crop_box, changed_ratio = compute_dirty_rect(prev, rgb)
                if not changed:
                    return {
                        "unchanged": True,
                        "changed_ratio": round(changed_ratio, 5),
                        "secure_password_input_active": secure_input,
                        "visible_windows": self._safe_visible_windows_digest(),
                        "capture_ms": round((time.perf_counter() - t0) * 1000, 1),
                    }
                if crop_box is not None:
                    x1, y1, x2, y2 = crop_box
                    full_ph, full_pw = rgb.shape[:2]
                    # 防窄条截断保护：若局部变化仅占屏幕高度 < 28%（如顶部标签栏/筛选条高亮），回退保留完整视口以免截丢下方列表
                    if (y2 - y1) >= int(0.28 * full_ph):
                        tls_lsz0 = getattr(getattr(self, "_tls", None), "last_logical_size", None)
                        rx_sc = (float(tls_lsz0[0]) / float(max(1, full_pw))) if tls_lsz0 else 1.0
                        ry_sc = (float(tls_lsz0[1]) / float(max(1, full_ph))) if tls_lsz0 else 1.0
                        rgb = rgb[y1:y2, x1:x2]
                        crop_offset = (int(round(origin[0] + x1 * rx_sc)), int(round(origin[1] + y1 * ry_sc)))
                        if tls_lsz0 and hasattr(self, "_tls"):
                            self._tls.last_logical_size = (max(1, int(round((x2 - x1) * rx_sc))), max(1, int(round((y2 - y1) * ry_sc))))

        phys_h, phys_w = rgb.shape[:2]
        tls_lsz = getattr(getattr(self, "_tls", None), "last_logical_size", None)
        if eff_region is not None:
            logical_w, logical_h = int(eff_region[2]), int(eff_region[3])
        elif tls_lsz is not None:
            logical_w, logical_h = int(tls_lsz[0]), int(tls_lsz[1])
        else:
            logical_w, logical_h = phys_w, phys_h

        eff_max_dim = self.default_max_dimension if max_dimension is None else int(max_dimension)
        target_base_w = phys_w if is_magnifier else logical_w
        target_base_h = phys_h if is_magnifier else logical_h
        scaled_w, scaled_h, _ = compute_vision_downscale(target_base_w, target_base_h, eff_max_dim)

        pil_img = PILImage.fromarray(rgb)
        ocr_rgb = rgb
        if (not detail_ocr) and (not is_magnifier) and max(phys_w, phys_h) > 1600:
            if max(scaled_w, scaled_h) >= 1280 and (scaled_w, scaled_h) != (phys_w, phys_h):
                pil_img = pil_img.resize((scaled_w, scaled_h), PILImage.BILINEAR)
                ocr_rgb = np.asarray(pil_img)
            else:
                ow, oh, _ = compute_vision_downscale(phys_w, phys_h, 1600)
                ocr_rgb = np.asarray(pil_img.resize((ow, oh), PILImage.BILINEAR))

        ocr_items: list[dict[str, Any]] = []
        ocr_err_note = ""
        if include_ocr or detail_ocr:
            try:
                ocr_items = self.ocr_from_rgb(ocr_rgb, origin_xy=crop_offset, logical_size=(logical_w, logical_h))
                if eff_region is None and crop_offset == origin and not diff_only:
                    self.store_ocr_cache(window_id, ocr_items, eff_sid)
            except Exception as oe:
                ocr_items = []
                ocr_err_note = str(oe)

        if (pil_img.width, pil_img.height) != (scaled_w, scaled_h):
            pil_img = pil_img.resize((scaled_w, scaled_h), PILImage.BILINEAR)

        coord_scale = round(float(logical_w) / float(max(1, pil_img.width)), 6)
        render_scale_from_logical = float(pil_img.width) / float(max(1, logical_w))

        effective_annotate_app = annotate_app or win_owner_app
        marks, marks_dict = (
            self.draw_som_annotations(
                pil_img,
                app_name=effective_annotate_app,
                origin_xy=crop_offset,
                render_scale=render_scale_from_logical,
            )
            if annotate_ui
            else ([], {})
        )

        transform_tuple = (int(crop_offset[0]), int(crop_offset[1]), coord_scale)
        cur_logical_bounds = (int(crop_offset[0]), int(crop_offset[1]), int(logical_w), int(logical_h))
        with self._state_lock:
            self._snapshot_seq += 1
            new_snap_id = f"snap_{self._snapshot_seq:04d}"
            self._snapshot_ring[new_snap_id] = {
                "snapshot_id": new_snap_id,
                "session_id": eff_sid,
                "window_id": int(window_id) if window_id is not None else None,
                "capture_origin": (int(crop_offset[0]), int(crop_offset[1])),
                "image_size": (int(pil_img.width), int(pil_img.height)),
                "transform": transform_tuple,
                "logical_bounds": prior_bounds or cur_logical_bounds,
                "marks": marks_dict,
                "ts": time.monotonic(),
            }
            while len(self._snapshot_ring) > MAX_SNAPSHOT_HISTORY:
                old_id, old = self._snapshot_ring.popitem(last=False)
                if self._session_last_snapshot.get(old["session_id"]) == old_id:
                    self._session_last_snapshot.pop(old["session_id"])
            self._session_last_snapshot[eff_sid] = new_snap_id

        eff_q = quality if magnifier_meta is None else max(quality, 82)
        img_bytes, fmt = encode_pil_fast(pil_img, quality=eff_q, prefer_webp=self.prefer_webp)
        sha_prefix = hashlib.sha256(img_bytes).hexdigest()[:12]
        cached_wins = getattr(getattr(self, "_tls", None), "last_ordered_wins", None)
        vis_wins = self._safe_visible_windows_digest(preloaded_wins=cached_wins)

        preflight_ok = check_screen_recording_permission()
        sampled_std = (float(rgb[::8, ::8].std()) if (not ocr_items and rgb.size) else 25.0)
        sr_status, diag_warn = diagnose_screen_capture_health(
            preflight_ok=preflight_ok,
            ocr_count=len(ocr_items),
            visible_windows=vis_wins,
            rgb_std=sampled_std,
        )
        sharing_blocked: list[dict[str, Any]] = []
        if sys.platform == "darwin" and not ocr_items:
            try:
                import Quartz as _Q
                opt = _Q.kCGWindowListOptionIncludingWindow if window_id is not None else _Q.kCGWindowListOptionOnScreenOnly
                ref_wid = int(window_id) if window_id is not None else _Q.kCGNullWindowID
                q_wins = _Q.CGWindowListCopyWindowInfo(opt, ref_wid) or []
                for qw in q_wins:
                    if int(qw.get(_Q.kCGWindowLayer, 0)) != 0:
                        continue
                    if int(qw.get(_Q.kCGWindowSharingState, 1)) != 0:
                        continue
                    q_owner = str(qw.get(_Q.kCGWindowOwnerName, "") or "")
                    if q_owner.lower() in ("window server", "windowserver", "windowmanager", "dock", "python", "python3", "machybridmcp") or int(qw.get(_Q.kCGWindowOwnerPID, -1)) == os.getpid():
                        continue
                    qb = qw.get(_Q.kCGWindowBounds, {}) or {}
                    if int(qb.get("Width", 0)) < 200 or int(qb.get("Height", 0)) < 150:
                        continue
                    sharing_blocked.append({
                        "window_id": int(qw.get(_Q.kCGWindowNumber, 0)),
                        "app": q_owner,
                        "sharing_state": 0,
                        "reason": "kCGWindowSharingNone (应用开启了系统级防截屏/窗口防共享保护，macOS WindowServer 硬件级屏蔽了该窗口像素)",
                    })
            except Exception:
                pass
        if sharing_blocked and not diag_warn:
            apps_str = "、".join(sorted({x["app"] for x in sharing_blocked if x.get("app")}))
            diag_warn = (
                f"检测到「{apps_str}」窗口设置了系统级防截屏保护（kCGWindowSharingNone / sharing=0），"
                "macOS WindowServer 硬件级屏蔽了该窗口像素，导致截屏与 OCR 呈空白帧（并非台前调度或隐私打码导致）。"
            )

        res: dict[str, Any] = {
            "unchanged": False,
            "snapshot_id": new_snap_id,
            "image_bytes": img_bytes,
            "format": fmt,
            "image_byte_length": len(img_bytes),
            "image_sha256_prefix": sha_prefix,
            "width": pil_img.width,
            "height": pil_img.height,
            "logical_width": logical_w,
            "logical_height": logical_h,
            "coordinate_scale": coord_scale,
            "ocr_coordinate_space": "global_logical",
            "global_offset_x": crop_offset[0],
            "global_offset_y": crop_offset[1],
            "changed_ratio": round(changed_ratio, 4),
            "secure_password_input_active": secure_input,
            "screen_recording_status": sr_status,
            "visible_windows": vis_wins,
            "marks": marks,
            "grounding_guard": FAIL_CLOSED_GROUNDING_CONTRACT,
            "capture_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
        if diag_warn:
            res["diagnostic_warning"] = diag_warn
        if sharing_blocked:
            res["capture_blocked_windows"] = sharing_blocked
        if ocr_err_note:
            res["ocr_error_note"] = ocr_err_note
        if eff_sid not in ("", "local"):
            res["session_id"] = eff_sid
        if magnifier_meta is not None:
            res["magnifier"] = magnifier_meta
        if window_fallback_meta is not None:
            res["window_capture_fallback"] = window_fallback_meta
        if abs(coord_scale - 1.0) > 0.001 or crop_offset != (0, 0):
            if coord_scale > 1.001 or magnifier_meta is not None:
                res["click_hint"] = (
                    f"ocr_layout_lines @(x,y) are ALREADY 1:1 global logical screen coordinates — pass directly as click x, y. "
                    f"Use img_x & img_y (snapshot_id={new_snap_id}) ONLY for pixel coordinates read visually from the image."
                )
        if include_ocr or detail_ocr:
            res["ocr_count"] = len(ocr_items)
            res["ocr_text_digest"] = build_ocr_text_digest(ocr_items)
            res["ocr_layout_lines"] = build_structured_ocr_layout(ocr_items)
            if detail_ocr:
                res["ocr_items"] = ocr_items
        return res
