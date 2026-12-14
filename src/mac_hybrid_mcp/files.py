"""沙盒文件浏览、多 Agent 并发读写防冲突守卫、富文本排版直出（.docx / .doc / .rtf / .html）与 WPS/Office 后台静默原生唤起模块（v1.2.3）。"""

from __future__ import annotations

import base64
import binascii
import contextlib
import errno
import hashlib
import html as html_mod
import io
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from PIL import Image as PILImage

from .config import AppConfig, filter_roots_by_allowlist
from .fast_json import fast_dumps
from .macos.ax import expand_app_query_aliases
from .browser_v126_ext import list_mounted_drive_accounts, resolve_multi_drive_path
from .security import SecurityGateway
from .session_mux import (
    GLOBAL_MULTI_AGENT_COORDINATOR,
    MultiAgentCoordinator,
    normalize_session_token,
    resolve_effective_session_id,
)

MAX_TEXT_BYTES = 15 * 1024 * 1024  # 15 MiB
MAX_DOC_BYTES = 60 * 1024 * 1024   # 60 MiB


def _sha256_file_hex(path: Path, max_bytes: int = MAX_DOC_BYTES) -> str:
    try:
        if not path.is_file() or path.stat().st_size > max_bytes:
            return ""
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(262144)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return ""


def _publish_new(tmp: str, target: Path) -> None:
    try:
        os.link(tmp, target)
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EXDEV, errno.ENOSYS):
            raise
        with open(tmp, "rb") as src:
            fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as dst:
                try:
                    shutil.copyfileobj(src, dst)
                    dst.flush()
                except OSError:
                    target.unlink(missing_ok=True)
                    raise


def safe_resolve(root: Path, rel_path: str) -> Path:
    root_r = root.resolve()
    target = (root / (rel_path or "")).resolve()
    if target != root_r and root_r not in target.parents:
        raise ValueError(f"路径越界：'{rel_path}' 不在允许的沙盒目录 {root_r} 内")
    return target


def _check_size(path: Path, limit: int) -> None:
    sz = path.stat().st_size
    if sz > limit:
        raise ValueError(f"文件体积过大（{sz / (1024 * 1024):.2f} MiB > {limit / (1024 * 1024):.0f} MiB 上限），已拦截防阻塞")


def build_styled_office_html(content: str = "", rich_doc: dict[str, Any] | None = None) -> str:
    """将结构化 rich_doc 或 HTML 片段包装为 WPS Office / Microsoft Word 完美兼容的带样式富文本 HTML（纯 Python 可单测）。"""
    if isinstance(rich_doc, dict) and rich_doc:
        parts: list[str] = []
        title = html_mod.escape(str(rich_doc.get("title") or "未命名文稿"))
        parts.append(f"<h1>{title}</h1>")
        if rich_doc.get("subtitle"):
            parts.append(f"<p class='subtitle'>{html_mod.escape(str(rich_doc['subtitle']))}</p>")
        if rich_doc.get("callout"):
            parts.append(f"<div class='callout'><strong>导读：</strong>{html_mod.escape(str(rich_doc['callout']))}</div>")
        for sec in rich_doc.get("sections") or []:
            if not isinstance(sec, dict):
                continue
            if sec.get("heading"):
                parts.append(f"<h2>{html_mod.escape(str(sec['heading']))}</h2>")
            for para in sec.get("paragraphs") or []:
                parts.append(f"<p>{html_mod.escape(str(para))}</p>")
            bullets = sec.get("bullets") or []
            if bullets:
                li_html = "".join(f"<li>{html_mod.escape(str(b))}</li>" for b in bullets)
                parts.append(f"<ul>{li_html}</ul>")
            tbl = sec.get("table")
            if isinstance(tbl, dict) and (tbl.get("headers") or tbl.get("rows")):
                t_rows: list[str] = []
                hdrs = tbl.get("headers") or []
                if hdrs:
                    th_s = "".join(f"<th>{html_mod.escape(str(h))}</th>" for h in hdrs)
                    t_rows.append(f"<tr>{th_s}</tr>")
                for r in tbl.get("rows") or []:
                    td_s = "".join(f"<td>{html_mod.escape(str(c))}</td>" for c in r)
                    t_rows.append(f"<tr>{td_s}</tr>")
                parts.append(f"<table>{''.join(t_rows)}</table>")
        body_inner = "\n".join(parts)
    else:
        raw = str(content or "")
        if "<html" in raw.lower():
            return raw
        if "<h1" in raw.lower() or "<p>" in raw.lower() or "<table" in raw.lower() or "<div" in raw.lower():
            body_inner = raw
        else:
            paras = [p.strip() for p in raw.splitlines() if p.strip()]
            body_inner = "\n".join(f"<p>{html_mod.escape(p)}</p>" for p in paras) or "<p></p>"

    return f"""<!DOCTYPE html>
<html xmlns:o="urn:schemas-microsoft-com:office:office" xmlns:w="urn:schemas-microsoft-com:office:word" lang="zh-CN">
<head>
<meta charset="utf-8">
<style>
  body {{ font-family: "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif; font-size: 11.5pt; line-height: 1.72; color: #1f2937; margin: 28pt 36pt; }}
  h1 {{ font-size: 20pt; color: #0f172a; margin-bottom: 6pt; border-bottom: 1.5pt solid #2563eb; padding-bottom: 6pt; }}
  h2 {{ font-size: 14.5pt; color: #1e3a8a; margin-top: 18pt; margin-bottom: 8pt; }}
  .subtitle {{ font-size: 10.5pt; color: #64748b; margin-top: 0; margin-bottom: 14pt; }}
  .callout {{ background-color: #eff6ff; border-left: 3.5pt solid #2563eb; padding: 10pt 14pt; margin: 12pt 0; color: #1e40af; }}
  p {{ margin: 7pt 0; text-align: justify; }}
  table {{ border-collapse: collapse; width: 100%; margin: 12pt 0; font-size: 10.5pt; }}
  th {{ background-color: #1e3a8a; color: #ffffff; font-weight: bold; padding: 7pt 10pt; border: 1pt solid #cbd5e1; text-align: left; }}
  td {{ padding: 6.5pt 10pt; border: 1pt solid #cbd5e1; }}
</style>
</head>
<body>
{body_inner}
</body>
</html>"""


def parse_markdown_to_rich_doc(md_text: str) -> dict[str, Any]:
    """将 Markdown 文稿（含 # 一级标题、## 二级标题、> 导读框、- 列表与 | 管道表格 |）解析为结构化 rich_doc，直出原生无兼容模式 .docx！"""
    lines = str(md_text or "").splitlines()
    title = ""
    subtitle = ""
    callout_lines: list[str] = []
    sections: list[dict[str, Any]] = []
    cur_sec: dict[str, Any] = {"heading": "", "paragraphs": [], "bullets": [], "table": None}

    def _flush_sec():
        nonlocal cur_sec
        if cur_sec["heading"] or cur_sec["paragraphs"] or cur_sec["bullets"] or cur_sec["table"]:
            sections.append(cur_sec)
            cur_sec = {"heading": "", "paragraphs": [], "bullets": [], "table": None}

    idx = 0
    while idx < len(lines):
        raw = lines[idx].strip()
        if not raw:
            idx += 1
            continue
        if raw.startswith("# ") and not title:
            title = raw[2:].strip()
            idx += 1
            continue
        if raw.startswith(("## ", "### ")):
            _flush_sec()
            cur_sec["heading"] = raw.lstrip("#").strip()
            idx += 1
            continue
        if raw.startswith(">"):
            q = raw.lstrip(">").strip()
            if q:
                if not sections and not cur_sec["paragraphs"]:
                    callout_lines.append(q)
                else:
                    cur_sec["paragraphs"].append(q)
            idx += 1
            continue
        if raw.startswith("|") and raw.endswith("|"):
            tbl_rows_raw: list[list[str]] = []
            while idx < len(lines):
                tr = lines[idx].strip()
                if not (tr.startswith("|") and tr.endswith("|")):
                    break
                cells = [c.strip() for c in tr.strip("|").split("|")]
                if not all(re.fullmatch(r"[:\- ]+", c or "-") for c in cells):
                    tbl_rows_raw.append(cells)
                idx += 1
            if tbl_rows_raw:
                if cur_sec["table"] is not None:
                    _flush_sec()
                cur_sec["table"] = {
                    "headers": tbl_rows_raw[0],
                    "rows": tbl_rows_raw[1:],
                }
            continue
        if re.match(r"^[-*•]\s+", raw):
            cur_sec["bullets"].append(re.sub(r"^[-*•]\s+", "", raw).strip())
            idx += 1
            continue
        clean_p = re.sub(r"\*\*(.+?)\*\*", r"\1", raw)
        if not title and not sections and not cur_sec["heading"] and idx == 0 and len(clean_p) <= 42:
            title = clean_p
        else:
            cur_sec["paragraphs"].append(clean_p)
        idx += 1

    _flush_sec()
    return {
        "title": title,
        "subtitle": subtitle,
        "callout": " ".join(callout_lines).strip(),
        "sections": sections,
    }


def _render_docx_bytes(content: str = "", rich_doc: dict[str, Any] | None = None) -> bytes:
    """使用 python-docx 构建生产级原生 OpenXML .docx（支持中文字体绑定、页边距、导读底纹框、表头着色表格与 Markdown 自动结构化，WPS 打开零『兼容模式』）。"""
    spec = dict(rich_doc) if (isinstance(rich_doc, dict) and rich_doc) else parse_markdown_to_rich_doc(content)

    import docx
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement, parse_xml
    from docx.oxml.ns import nsdecls, qn
    from docx.shared import Cm, Pt, RGBColor

    doc = docx.Document()
    font_family = str(spec.get("font_family") or "PingFang SC")
    body_pt = float(spec.get("body_size_pt") or 11.5)
    title_pt = float(spec.get("title_size_pt") or 20.0)
    h2_pt = float(spec.get("heading_size_pt") or 14.5)
    line_spacing = float(spec.get("line_spacing") or 1.5)
    margins = spec.get("margins_cm") or [2.54, 2.54, 2.54, 2.54]
    if isinstance(margins, (list, tuple)) and len(margins) >= 4:
        for sec_p in doc.sections:
            sec_p.top_margin = Cm(float(margins[0]))
            sec_p.bottom_margin = Cm(float(margins[1]))
            sec_p.left_margin = Cm(float(margins[2]))
            sec_p.right_margin = Cm(float(margins[3]))

    def _bind_east_asia_font(run_or_style, fname: str, size_pt: float, bold: bool = False, rgb: tuple[int, int, int] | None = None):
        f = run_or_style.font
        f.name = fname
        f.size = Pt(size_pt)
        f.bold = bold
        if rgb is not None:
            f.color.rgb = RGBColor(*rgb)
        rpr_parent = run_or_style._element.get_or_add_rPr()
        rfonts = rpr_parent.find(qn("w:rFonts"))
        if rfonts is None:
            rfonts = OxmlElement("w:rFonts")
            rpr_parent.insert(0, rfonts)
        rfonts.set(qn("w:ascii"), fname)
        rfonts.set(qn("w:hAnsi"), fname)
        rfonts.set(qn("w:eastAsia"), fname)

    normal = doc.styles["Normal"]
    _bind_east_asia_font(normal, font_family, body_pt, bold=False, rgb=(0x1F, 0x29, 0x37))
    normal.paragraph_format.line_spacing = line_spacing
    normal.paragraph_format.space_after = Pt(6)

    if spec.get("title"):
        p_t = doc.add_paragraph()
        p_t.paragraph_format.space_before = Pt(2)
        p_t.paragraph_format.space_after = Pt(8)
        p_t.alignment = WD_ALIGN_PARAGRAPH.LEFT
        rt = p_t.add_run(str(spec["title"]))
        _bind_east_asia_font(rt, font_family, title_pt, bold=True, rgb=(0x0F, 0x17, 0x2A))
        p_bdr = parse_xml(f'<w:pBdr {nsdecls("w")}><w:bottom w:val="single" w:sz="12" w:space="6" w:color="2563EB"/></w:pBdr>')
        p_t._p.get_or_add_pPr().append(p_bdr)

    if spec.get("subtitle"):
        p_sub = doc.add_paragraph()
        p_sub.paragraph_format.space_after = Pt(12)
        rs = p_sub.add_run(str(spec["subtitle"]))
        _bind_east_asia_font(rs, font_family, 10.5, bold=False, rgb=(0x64, 0x74, 0x8B))

    if spec.get("callout"):
        p_call = doc.add_paragraph()
        p_call.paragraph_format.space_before = Pt(6)
        p_call.paragraph_format.space_after = Pt(12)
        p_call.paragraph_format.left_indent = Cm(0.25)
        p_call.paragraph_format.right_indent = Cm(0.25)
        ppr = p_call._p.get_or_add_pPr()
        ppr.append(parse_xml(f'<w:pBdr {nsdecls("w")}><w:left w:val="single" w:sz="24" w:space="10" w:color="2563EB"/></w:pBdr>'))
        ppr.append(parse_xml(f'<w:shd {nsdecls("w")} w:val="clear" w:color="auto" w:fill="EFF6FF"/>'))
        r_lbl = p_call.add_run("导读：")
        _bind_east_asia_font(r_lbl, font_family, 11.0, bold=True, rgb=(0x1E, 0x40, 0xAF))
        r_cb = p_call.add_run(str(spec["callout"]))
        _bind_east_asia_font(r_cb, font_family, 11.0, bold=False, rgb=(0x1E, 0x3A, 0x8A))

    first_indent_pt = float(spec.get("first_line_indent_chars", 0) or 0) * body_pt

    for sec in spec.get("sections") or []:
        if not isinstance(sec, dict):
            continue
        if sec.get("heading"):
            p_h = doc.add_paragraph()
            p_h.paragraph_format.space_before = Pt(14)
            p_h.paragraph_format.space_after = Pt(6)
            p_h.paragraph_format.keep_with_next = True
            rh = p_h.add_run(str(sec["heading"]))
            _bind_east_asia_font(rh, font_family, h2_pt, bold=True, rgb=(0x1E, 0x3A, 0x8A))
        for para in sec.get("paragraphs") or []:
            pp = doc.add_paragraph()
            pp.paragraph_format.line_spacing = line_spacing
            pp.paragraph_format.space_after = Pt(6)
            if first_indent_pt > 0:
                pp.paragraph_format.first_line_indent = Pt(first_indent_pt)
            rp = pp.add_run(str(para))
            _bind_east_asia_font(rp, font_family, body_pt, bold=False, rgb=(0x1F, 0x29, 0x37))
        for b in sec.get("bullets") or []:
            pb = doc.add_paragraph(style="List Bullet")
            pb.paragraph_format.space_after = Pt(4)
            rb = pb.add_run(str(b))
            _bind_east_asia_font(rb, font_family, body_pt, bold=False, rgb=(0x1F, 0x29, 0x37))
        tbl_spec = sec.get("table")
        if isinstance(tbl_spec, dict):
            hdrs = list(tbl_spec.get("headers") or [])
            rows = list(tbl_spec.get("rows") or [])
            col_n = max(len(hdrs), max((len(r) for r in rows), default=0))
            if col_n > 0:
                t_obj = doc.add_table(rows=(1 if hdrs else 0) + len(rows), cols=col_n)
                t_obj.alignment = WD_TABLE_ALIGNMENT.CENTER
                t_obj.style = "Table Grid"
                tbl_pr = t_obj._tbl.tblPr
                tbl_pr.append(parse_xml(
                    f'<w:tblCellMar {nsdecls("w")}>'
                    '<w:top w:w="110" w:type="dxa"/><w:left w:w="160" w:type="dxa"/>'
                    '<w:bottom w:w="110" w:type="dxa"/><w:right w:w="160" w:type="dxa"/>'
                    '</w:tblCellMar>'
                ))
                row_cursor = 0
                if hdrs:
                    for ci in range(col_n):
                        cell = t_obj.cell(0, ci)
                        cell.text = ""
                        tc_pr = cell._tc.get_or_add_tcPr()
                        tc_pr.append(parse_xml(f'<w:shd {nsdecls("w")} w:val="clear" w:color="auto" w:fill="1E3A8A"/>'))
                        p_c = cell.paragraphs[0]
                        p_c.paragraph_format.space_after = Pt(0)
                        hv = str(hdrs[ci]) if ci < len(hdrs) else ""
                        rc = p_c.add_run(hv)
                        _bind_east_asia_font(rc, font_family, 10.5, bold=True, rgb=(0xFF, 0xFF, 0xFF))
                    row_cursor = 1
                for r_idx, r_vals in enumerate(rows):
                    fill_hex = "F8FAFC" if (r_idx % 2 == 1) else ""
                    for ci in range(col_n):
                        cell = t_obj.cell(row_cursor, ci)
                        cell.text = ""
                        if fill_hex:
                            cell._tc.get_or_add_tcPr().append(
                                parse_xml(f'<w:shd {nsdecls("w")} w:val="clear" w:color="auto" w:fill="{fill_hex}"/>')
                            )
                        p_c = cell.paragraphs[0]
                        p_c.paragraph_format.space_after = Pt(0)
                        cv = str(r_vals[ci]) if ci < len(r_vals) else ""
                        rc = p_c.add_run(cv)
                        _bind_east_asia_font(rc, font_family, 10.5, bold=False, rgb=(0x1F, 0x29, 0x37))
                    row_cursor += 1
                doc.add_paragraph().paragraph_format.space_after = Pt(2)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def extract_pdf_text(path: Path, max_chars: int = 40000) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise RuntimeError("未安装 PDF 解析可选依赖，请运行 `uv sync --extra docs` 或 `uv sync --extra all`") from exc
    _check_size(path, MAX_DOC_BYTES)
    reader = PdfReader(str(path))
    total_pages = len(reader.pages)
    parts: list[str] = []
    acc = 0
    cap = max(1000, int(max_chars))
    for i, page in enumerate(reader.pages, 1):
        chunk = f"--- Page {i}/{total_pages} ---\n{page.extract_text() or ''}"
        parts.append(chunk)
        acc += len(chunk) + 1
        if acc >= cap + 512 and i < total_pages:
            parts.append(f"\n…[已提前停止解析后续 {total_pages - i} 页（达 {cap} 字符上限）]…")
            break
    return "\n".join(parts)


def extract_docx_text(path: Path, max_chars: int = 40000) -> str:
    try:
        import docx
    except ImportError as exc:
        raise RuntimeError("未安装 Word 解析可选依赖，请运行 `uv sync --extra docs` 或 `uv sync --extra all`") from exc
    _check_size(path, MAX_DOC_BYTES)
    doc = docx.Document(str(path))
    cap = max(1000, int(max_chars))
    lines: list[str] = []
    acc = 0
    for p in doc.paragraphs:
        if p.text.strip():
            lines.append(p.text)
            acc += len(p.text) + 1
            if acc >= cap + 512:
                return "\n".join(lines)
    for tbl in doc.tables:
        for row in tbl.rows:
            ln = " | ".join(c.text for c in row.cells)
            lines.append(ln)
            acc += len(ln) + 1
            if acc >= cap + 512:
                return "\n".join(lines)
    return "\n".join(lines)


def extract_xlsx_text(path: Path, max_chars: int = 40000) -> str:
    try:
        import openpyxl
    except ImportError as exc:
        raise RuntimeError("未安装 Excel 解析可选依赖，请运行 `uv sync --extra docs` 或 `uv sync --extra all`") from exc
    _check_size(path, MAX_DOC_BYTES)
    cap = max(1000, int(max_chars))
    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    try:
        parts: list[str] = []
        acc = 0
        for ws in wb.worksheets:
            hdr = f"=== Sheet: {ws.title} ==="
            parts.append(hdr)
            acc += len(hdr) + 1
            for row in ws.iter_rows(values_only=True):
                ln = "\t".join("" if c is None else str(c) for c in row)
                parts.append(ln)
                acc += len(ln) + 1
                if acc >= cap + 512:
                    return "\n".join(parts)
        return "\n".join(parts)
    finally:
        wb.close()


class SandboxedFileManager:
    """多根目录只读浏览提取合一 + 多 Agent 并发读写防覆盖守卫 + 富文本排版直出（.docx/.doc/.html）+ 后台静默唤起 WPS/Office 应用。"""

    def __init__(
        self,
        config: AppConfig,
        security: SecurityGateway,
        coordinator: MultiAgentCoordinator | None = None,
    ):
        self.config = config
        self.security = security
        self.coordinator = coordinator if coordinator is not None else GLOBAL_MULTI_AGENT_COORDINATOR

    def _effective_roots_map(self) -> dict[str, Path]:
        roots = dict(self.config.browse_roots)
        roots.setdefault("workspace", self.config.workspace_dir)
        return roots

    def _writable_roots_map(self) -> dict[str, Path]:
        all_r = self._effective_roots_map()
        pats = getattr(self.config, "writable_roots", {"workspace"}) or {"workspace"}
        return filter_roots_by_allowlist(all_r, pats, self.security.profile)

    def _movable_roots_map(self) -> dict[str, Path]:
        all_r = self._effective_roots_map()
        pats = getattr(self.config, "movable_roots", None) or getattr(self.config, "writable_roots", {"workspace"}) or {"workspace"}
        return filter_roots_by_allowlist(all_r, pats, self.security.profile)

    @staticmethod
    def _allocate_unique_backup_path(target: Path) -> Path:
        cand = target.with_name(f"{target.name}.bak")
        if not cand.exists():
            return cand
        return target.with_name(f"{target.name}.bak.{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}")

    @staticmethod
    def _commit_staged_directory(stage_dir: Path, target: Path) -> None:
        os.replace(stage_dir, target)

    def resolve_workspace_task_rel(
        self,
        rel_path: str,
        task_space: str = "",
        *,
        for_write: bool = False,
        scope: str = "auto",
    ) -> tuple[str, str]:
        clean_scope = (scope or "auto").strip().lower()
        if clean_scope not in ("auto", "task", "shared"):
            raise ValueError(f"未知文件作用域 scope={scope!r}，仅支持 'auto' | 'task' | 'shared'")
        eff_rel = (rel_path or "").strip().lstrip("/")
        if clean_scope == "shared":
            return "", eff_rel
        eff_sid = resolve_effective_session_id(task_space)
        raw_ts = str(task_space or eff_sid or "").strip()
        norm_space = normalize_session_token(raw_ts, fallback="") if raw_ts else ""
        if not norm_space or norm_space in ("local", "default"):
            return "", eff_rel
        prefix_s = norm_space + "/"
        if eff_rel == norm_space or eff_rel.startswith(prefix_s):
            return norm_space, eff_rel
        ws_root = self.config.workspace_dir
        space_root = safe_resolve(ws_root, norm_space)
        if space_root != ws_root.resolve() / norm_space:
            raise ValueError("任务目录不能是重定向到其他目录的链接")
        if for_write or clean_scope == "task":
            return norm_space, (f"{norm_space}/{eff_rel}" if eff_rel else norm_space)
        # clean_scope == "auto" for read/browse: prefer task-local output if present, else fall back to shared input
        if eff_rel:
            cand = safe_resolve(space_root, eff_rel)
            if cand.exists():
                return norm_space, f"{norm_space}/{eff_rel}"
        else:
            if space_root.is_dir():
                return norm_space, norm_space
        return "", eff_rel

    def resolve_sandbox_path(self, root: str, rel_path: str) -> Path:
        roots = self._effective_roots_map()
        eff_root, base_dir, eff_rel = resolve_multi_drive_path(root, rel_path, roots, for_write=False)
        if eff_root == "workspace":
            base_dir.mkdir(parents=True, exist_ok=True)
        resolved = safe_resolve(base_dir, eff_rel)
        return self.security.check_file_upload_allowed(resolved, roots)

    def resolve_download_spec(self, save_spec: str | dict[str, Any]) -> Path:
        roots = self._effective_roots_map()
        writable = self._writable_roots_map()
        self.config.workspace_dir.mkdir(parents=True, exist_ok=True)
        if isinstance(save_spec, dict):
            eff_root, base_dir, eff_rel = resolve_multi_drive_path(
                str(save_spec.get("root", "workspace")),
                str(save_spec.get("rel_path", "")),
                roots,
                for_write=True,
            )
            if eff_root == "workspace":
                base_dir.mkdir(parents=True, exist_ok=True)
            candidate = safe_resolve(base_dir, eff_rel)
            return self.security.check_controlled_write_allowed(candidate, root=eff_root, allowed_roots=writable)

        raw = str(save_spec or "").strip()
        if not raw:
            raise ValueError("下载保存路径不能为空")
        if ":" in raw and not raw.startswith(("/", "~")):
            prefix, rest = raw.split(":", 1)
            if prefix in roots or prefix.lower().startswith("drive"):
                eff_root, base_dir, eff_rel = resolve_multi_drive_path(prefix, rest, roots, for_write=True)
                if eff_root == "workspace":
                    base_dir.mkdir(parents=True, exist_ok=True)
                candidate = safe_resolve(base_dir, eff_rel)
                return self.security.check_controlled_write_allowed(candidate, root=eff_root, allowed_roots=writable)

        p = Path(raw).expanduser()
        if not p.is_absolute():
            candidate = safe_resolve(self.config.workspace_dir, raw)
            return self.security.check_controlled_write_allowed(candidate, root="workspace", allowed_roots=writable)
        candidate = p.resolve()
        matched_root = ""
        best_depth = -1
        for r_name, r_dir in roots.items():
            rr = r_dir.expanduser().resolve()
            if candidate == rr or rr in candidate.parents:
                depth = len(rr.parts)
                if depth > best_depth:
                    best_depth = depth
                    matched_root = r_name
        if not matched_root:
            raise ValueError(f"安全沙盒拦截：下载路径 '{candidate}' 不在受控沙盒根目录 {list(roots.keys())} 内")
        return self.security.check_controlled_write_allowed(candidate, root=matched_root, allowed_roots=writable)

    def resolve_upload_spec(self, file_spec: str | dict[str, Any]) -> Path:
        roots = self.config.browse_roots
        self.config.workspace_dir.mkdir(parents=True, exist_ok=True)

        if isinstance(file_spec, dict):
            return self.resolve_sandbox_path(str(file_spec.get("root", "workspace")), str(file_spec.get("rel_path", "")))

        raw = str(file_spec or "").strip()
        if not raw:
            raise ValueError("上传文件路径不能为空")

        if ":" in raw and not raw.startswith(("/", "~")):
            prefix, rest = raw.split(":", 1)
            if prefix in roots or prefix.lower().startswith("drive"):
                return self.resolve_sandbox_path(prefix, rest)

        p = Path(raw).expanduser()
        if not p.is_absolute():
            candidate = safe_resolve(self.config.workspace_dir, raw)
        else:
            candidate = p.resolve()

        checked = self.security.check_file_upload_allowed(candidate, roots)
        if not checked.is_file():
            raise FileNotFoundError(f"待上传的沙盒文件不存在：{checked}")
        return checked

    def list_dir(self, root: str = "workspace", rel_path: str = "") -> dict[str, Any]:
        roots = self._effective_roots_map()
        try:
            eff_root, root_dir, eff_rel = resolve_multi_drive_path(root, rel_path, roots, for_write=False)
        except ValueError as exc:
            return {"error": str(exc), "available_roots": list(roots.keys())}
        if eff_root == "workspace":
            root_dir.mkdir(parents=True, exist_ok=True)
        if not root_dir.exists():
            return {"error": f"根目录尚不存在：{root_dir}"}

        base = safe_resolve(root_dir, eff_rel)
        if not base.is_dir():
            return {"error": f"不是有效目录：{base}"}

        root_resolved = root_dir.resolve()
        entries = []
        for p in sorted(base.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            try:
                resolved = p.resolve()
                if resolved != root_resolved and root_resolved not in resolved.parents:
                    continue
                st = p.stat()
            except OSError:
                continue
            item: dict[str, Any] = {
                "name": p.name,
                "path": str(p),
                "is_dir": p.is_dir(),
                "size": st.st_size,
                "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
            }
            if self.security.profile != "unrestricted" and self.security.is_sensitive_file_path(resolved):
                item["protected"] = True
            if p.name.endswith((".gdoc", ".gsheet", ".gslides", ".gdraw")):
                item["note"] = "Google 云端在线文档指针文件，需通过浏览器打开"
            entries.append(item)

        out_dir: dict[str, Any] = {
            "type": "directory",
            "root": eff_root,
            "rel_path": eff_rel,
            "abs_path": str(base),
            "count": len(entries),
            "entries": entries,
        }
        if root == "drive" or eff_root.startswith("drive") or eff_root == "cloud":
            mounted = list_mounted_drive_accounts(roots)
            if len(mounted) > 1:
                out_dir["mounted_drive_accounts"] = mounted
        return out_dir

    def read_file(
        self,
        root: str = "workspace",
        rel_path: str = "",
        max_chars: int = 40000,
        session_id: str = "",
        scope: str = "auto",
    ) -> tuple[str, bytes | None, str]:
        roots = self._effective_roots_map()
        try:
            eff_root, root_dir, eff_rel = resolve_multi_drive_path(root, rel_path, roots, for_write=False)
            if eff_root == "workspace":
                _, eff_rel = self.resolve_workspace_task_rel(eff_rel, session_id, for_write=False, scope=scope)
        except ValueError as exc:
            return "error", None, str(exc)
        p = safe_resolve(root_dir, eff_rel)
        if not p.is_file():
            return "error", None, f"文件不存在：{p}"

        self.security.check_sensitive_file_access(p, operation="read")
        eff_sid = resolve_effective_session_id(session_id)

        suf = p.suffix.lower()
        if suf in (".png", ".jpg", ".jpeg", ".webp"):
            _check_size(p, MAX_DOC_BYTES)
            if self.coordinator is not None:
                self.coordinator.record_file_read(eff_sid, p, _sha256_file_hex(p))
            with PILImage.open(p) as im:
                rgb = im.convert("RGB")
            cap_dim = max(1568, int(self.config.vision_max_dimension or 1568))
            longest = max(rgb.width, rgb.height)
            if cap_dim > 0 and longest > cap_dim:
                sc = cap_dim / float(longest)
                rgb = rgb.resize((max(1, int(round(rgb.width * sc))), max(1, int(round(rgb.height * sc)))), PILImage.BILINEAR)
            buf = io.BytesIO()
            if getattr(self.config, "image_format", "jpeg") == "webp":
                try:
                    rgb.save(buf, "WEBP", quality=80, method=0)
                    return "image", buf.getvalue(), "webp"
                except Exception:
                    pass
            rgb.save(buf, "JPEG", quality=82)
            return "image", buf.getvalue(), "jpeg"

        if suf == ".pdf":
            if self.coordinator is not None:
                self.coordinator.record_file_read(eff_sid, p, _sha256_file_hex(p))
            text = extract_pdf_text(p, max_chars=max_chars)
        elif suf == ".docx":
            if self.coordinator is not None:
                self.coordinator.record_file_read(eff_sid, p, _sha256_file_hex(p))
            text = extract_docx_text(p, max_chars=max_chars)
        elif suf == ".xlsx":
            if self.coordinator is not None:
                self.coordinator.record_file_read(eff_sid, p, _sha256_file_hex(p))
            text = extract_xlsx_text(p, max_chars=max_chars)
        else:
            _check_size(p, MAX_TEXT_BYTES)
            raw = p.read_bytes()
            if self.coordinator is not None:
                self.coordinator.record_file_read(eff_sid, p, hashlib.sha256(raw).hexdigest())
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                return "error", None, f"二进制文件（{len(raw)} 字节），不支持按纯文本读取"

        if len(text) > max_chars:
            text = text[:max_chars] + f"\n\n…[已截断，剩余 {len(text) - max_chars} 字符]…"
        return "text", None, text

    def read_or_browse(
        self,
        root: str = "workspace",
        rel_path: str = "",
        max_chars: int = 40000,
        session_id: str = "",
        scope: str = "auto",
    ) -> tuple[str, bytes | None, str]:
        roots = self._effective_roots_map()
        try:
            eff_root, root_dir, eff_rel = resolve_multi_drive_path(root, rel_path, roots, for_write=False)
            if eff_root == "workspace":
                root_dir.mkdir(parents=True, exist_ok=True)
                _, eff_rel = self.resolve_workspace_task_rel(eff_rel, session_id, for_write=False, scope=scope)
        except ValueError as exc:
            return "error", None, str(exc)
        target = safe_resolve(root_dir, eff_rel)
        if target.is_dir():
            return "directory", None, fast_dumps(self.list_dir(root=eff_root, rel_path=eff_rel), indent=True)
        if target.is_file():
            return self.read_file(root=eff_root, rel_path=eff_rel, max_chars=max_chars, session_id=session_id, scope=scope)
        return "error", None, f"路径不存在：{target}"

    def _resolve_installed_app_for_open(self, app_query: str) -> str:
        aliases = expand_app_query_aliases(app_query)
        for d in (Path("/Applications"), Path.home() / "Applications", Path("/System/Applications")):
            if not d.is_dir():
                continue
            try:
                for entry in d.iterdir():
                    if entry.suffix.lower() == ".app" and entry.stem.lower() in aliases:
                        return entry.stem
            except OSError:
                continue
        return app_query.strip()

    def write_workspace_file(
        self,
        rel_path: str,
        content: str = "",
        xlsx_sheets: dict[str, list[list[Any]]] | None = None,
        rich_doc: dict[str, Any] | None = None,
        overwrite: bool = False,
        task_space: str = "",
        open_with_app: str = "",
        open_in_background: bool = True,
        base64_content: str = "",
        root: str = "workspace",
        copy_from_root: str = "",
        copy_from_rel_path: str = "",
        move_source: bool = False,
        backup_existing: bool = True,
        expected_sha256: str = "",
        force_overwrite_conflict: bool = False,
        scope: str = "auto",
    ) -> dict[str, Any]:
        self.security.check_mutation_allowed(f"write file {rel_path} (root={root})")
        if not rel_path:
            raise ValueError("rel_path 不能为空")
        if not str(rel_path).strip().strip("/"):
            raise IsADirectoryError("请指定文件名，不能写入目录")
        roots_map = self._effective_roots_map()
        writable_map = self._writable_roots_map()
        movable_map = self._movable_roots_map()

        eff_root_name, resolved_root_dir, eff_rel = resolve_multi_drive_path(
            root or "workspace",
            rel_path,
            roots_map,
            for_write=True,
        )
        if not eff_rel or Path(eff_rel).parts in ((), (".",)):
            raise IsADirectoryError("安全拦截：禁止直接覆盖沙盒根目录")

        eff_sid_for_coord = resolve_effective_session_id(task_space)
        ws_root = self.config.workspace_dir if eff_root_name == "workspace" else resolved_root_dir
        # Validate target root write permission BEFORE creating directories in non-workspace roots!
        prelim_target = safe_resolve(ws_root, eff_rel)
        self.security.check_controlled_write_allowed(prelim_target, root=eff_root_name, allowed_roots=writable_map)
        ws_root.mkdir(parents=True, exist_ok=True)

        safe_space = ""
        space_root = ws_root.resolve()
        if eff_root_name == "workspace":
            safe_space, eff_rel = self.resolve_workspace_task_rel(
                eff_rel,
                task_space or eff_sid_for_coord,
                for_write=True,
                scope=scope,
            )

        if safe_space:
            space_root = safe_resolve(ws_root, safe_space)
            if space_root != ws_root.resolve() / safe_space:
                raise ValueError("任务目录不能是重定向到其他目录的链接")
            sub_rel = eff_rel[len(safe_space) + 1 :] if eff_rel.startswith(safe_space + "/") else ""
            if not sub_rel:
                raise IsADirectoryError("安全拦截：禁止直接覆盖任务空间根目录")
            target = safe_resolve(space_root, sub_rel)
        else:
            target = safe_resolve(ws_root, eff_rel)

        if target.resolve() in (ws_root.resolve(), resolved_root_dir.resolve(), space_root.resolve()):
            raise IsADirectoryError("安全拦截：禁止将根目录作为写入或覆盖目标")

        src_path: Path | None = None
        c_key = ""
        c_dir: Path | None = None
        if copy_from_root or copy_from_rel_path:
            c_key, c_dir, c_rel = resolve_multi_drive_path(
                copy_from_root or "workspace",
                copy_from_rel_path,
                roots_map,
                for_write=False,
            )
            if c_key == "workspace":
                _, c_rel = self.resolve_workspace_task_rel(c_rel, task_space or eff_sid_for_coord, for_write=False, scope=scope)
            src_path = safe_resolve(c_dir, c_rel)
            if not src_path.exists():
                raise FileNotFoundError(f"源路径不存在：{src_path}")
            self.security.check_sensitive_file_access(src_path, operation="read")
            if move_source:
                if src_path.resolve() == c_dir.resolve():
                    raise ValueError("安全拦截：禁止移走整个源根目录")
                self.security.check_controlled_write_allowed(src_path, root=c_key, allowed_roots=movable_map)
            src_r = src_path.resolve()
            dst_r = target.resolve()
            if src_r == dst_r:
                raise ValueError(f"安全拦截：源路径与目标路径相同 ({src_r})")
            if src_r in dst_r.parents or dst_r in src_r.parents:
                raise ValueError(f"安全拦截：源目录与目标目录存在祖先/后代包含重叠 ({src_r} <-> {dst_r})")

        with contextlib.ExitStack() as lock_stack:
            if self.coordinator is not None:
                raw_locks = [target] + ([src_path] if src_path is not None else [])
                ordered_locks = sorted({str(p.resolve()): p.resolve() for p in raw_locks}.values(), key=lambda p: str(p))
                for lp in ordered_locks:
                    lock_stack.enter_context(self.coordinator.path_write_lock(lp, eff_sid_for_coord))

            if src_path is not None and src_path.is_dir():
                self.security.check_controlled_write_allowed(target, root=eff_root_name, allowed_roots=writable_map)
                for child in src_path.rglob("*"):
                    if child.is_file():
                        self.security.check_sensitive_file_access(child, operation="read")
                if target.exists() and not overwrite:
                    raise FileExistsError(f"目标目录已存在（传 overwrite=True 可覆盖）：{target}")

                target.parent.mkdir(parents=True, exist_ok=True)
                stage_dir = target.parent / f".mcp_stage_{target.name}_{secrets.token_hex(6)}"
                try:
                    shutil.copytree(src_path, stage_dir)
                except Exception:
                    shutil.rmtree(stage_dir, ignore_errors=True)
                    raise

                backup_path_str = ""
                hold_dir: Path | None = None
                if target.exists():
                    if backup_existing:
                        hold_dir = self._allocate_unique_backup_path(target)
                        backup_path_str = str(hold_dir)
                    else:
                        hold_dir = target.parent / f".mcp_rollback_{target.name}_{secrets.token_hex(6)}"
                    os.replace(target, hold_dir)

                try:
                    self._commit_staged_directory(stage_dir, target)
                except Exception:
                    if hold_dir is not None and hold_dir.exists() and not target.exists():
                        with contextlib.suppress(OSError):
                            os.replace(hold_dir, target)
                    shutil.rmtree(stage_dir, ignore_errors=True)
                    raise

                if not backup_existing and hold_dir is not None and hold_dir.exists():
                    shutil.rmtree(hold_dir, ignore_errors=True)
                if move_source:
                    shutil.rmtree(src_path)

                dir_out: dict[str, Any] = {
                    "path": str(target),
                    "root": eff_root_name,
                    "rel_path": str(target.relative_to(ws_root.resolve())),
                    "is_dir": True,
                    "copied_from": str(src_path),
                    "moved": bool(move_source),
                    "created": True,
                }
                if backup_path_str:
                    dir_out["backup_path"] = backup_path_str
                return dir_out

            if target == (space_root if safe_space else ws_root.resolve()) or target.is_dir():
                raise IsADirectoryError("请指定文件名，不能写入目录")
            self.security.check_controlled_write_allowed(target, root=eff_root_name, allowed_roots=writable_map)

            if self.coordinator is not None and (overwrite or expected_sha256):
                cur_sha = _sha256_file_hex(target) if target.is_file() else ""
                self.coordinator.check_and_record_file_write_precheck(
                    eff_sid_for_coord,
                    target,
                    cur_sha,
                    overwrite=bool(overwrite),
                    expected_sha256=expected_sha256,
                    force_overwrite_conflict=bool(force_overwrite_conflict),
                )

            target.parent.mkdir(parents=True, exist_ok=True)
            suf = target.suffix.lower()
            wb = None
            binary_payload: bytes | None = None

            if src_path is not None:
                _check_size(src_path, MAX_DOC_BYTES)
            elif base64_content and str(base64_content).strip():
                raw_b64 = str(base64_content).strip()
                if raw_b64.startswith("data:") and "," in raw_b64:
                    raw_b64 = raw_b64.split(",", 1)[1]
                try:
                    binary_payload = base64.b64decode(raw_b64, validate=False)
                except (binascii.Error, ValueError) as exc:
                    raise ValueError(f"base64_content 解码失败：{exc}") from exc
                if len(binary_payload) > MAX_DOC_BYTES:
                    raise ValueError(f"二进制体积过大（{len(binary_payload) / (1024 * 1024):.2f} MiB > 60 MiB 上限）")
            elif xlsx_sheets is not None:
                if not xlsx_sheets:
                    raise ValueError("工作簿至少需要一个工作表")
                try:
                    import openpyxl
                except ImportError as exc:
                    raise RuntimeError("生成 .xlsx 需要安装可选依赖：`uv sync --extra docs`") from exc
                wb = openpyxl.Workbook()
                wb.remove(wb.active)
                for sname, rows in xlsx_sheets.items():
                    ws = wb.create_sheet(title=str(sname)[:31])
                    for row in rows:
                        ws.append(list(row))
            elif suf == ".docx":
                binary_payload = _render_docx_bytes(content=content, rich_doc=rich_doc)
            elif suf == ".doc" or (rich_doc is not None and suf in (".html", ".htm")):
                binary_payload = build_styled_office_html(content=content, rich_doc=rich_doc).encode("utf-8")

            backup_path_str = ""
            fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".mcp-", suffix=".tmp")
            try:
                if src_path is not None:
                    os.close(fd)
                    shutil.copy2(src_path, tmp)
                else:
                    with os.fdopen(fd, "wb") as stream:
                        if wb is not None:
                            wb.save(stream)
                        elif binary_payload is not None:
                            stream.write(binary_payload)
                        else:
                            stream.write(content.encode("utf-8"))
                if overwrite:
                    if backup_existing and target.is_file():
                        bak_file = self._allocate_unique_backup_path(target)
                        shutil.copy2(target, bak_file)
                        backup_path_str = str(bak_file)
                    os.replace(tmp, target)
                else:
                    ts = time.strftime("%Y%m%d_%H%M%S")
                    original = target
                    for index in range(10000):
                        try:
                            _publish_new(tmp, target)
                            break
                        except FileExistsError:
                            suffix = f"_{index}" if index else ""
                            target = original.with_name(f"{original.stem}_{ts}{suffix}{original.suffix}")
                    else:
                        raise FileExistsError("同名文件过多，请更换文件名")
                if src_path is not None and move_source and src_path.resolve() != target.resolve():
                    src_path.unlink(missing_ok=True)
            finally:
                Path(tmp).unlink(missing_ok=True)

            new_sha = _sha256_file_hex(target)
            peer_notice = (
                self.coordinator.record_file_write_commit(eff_sid_for_coord, target, new_sha)
                if self.coordinator is not None
                else None
            )

        out: dict[str, Any] = {
            "path": str(target),
            "root": eff_root_name,
            "rel_path": str(target.relative_to(ws_root.resolve())),
            "size": target.stat().st_size,
            "sha256_prefix": new_sha[:16] if new_sha else "",
            "created": True,
        }
        if backup_path_str:
            out["backup_path"] = backup_path_str
        if src_path is not None:
            out["copied_from"] = str(src_path)
            if move_source:
                out["moved"] = True
        if safe_space:
            out["task_space"] = safe_space
        if peer_notice:
            out["peer_notice"] = peer_notice

        if open_with_app and open_with_app.strip():
            resolved_app = self._resolve_installed_app_for_open(open_with_app)
            self.security.check_app_allowed(resolved_app)
            if sys.platform == "darwin":
                cmd = ["/usr/bin/open"]
                if open_in_background:
                    cmd.append("-g")
                if resolved_app.lower() not in ("default", "system"):
                    cmd.extend(["-a", resolved_app])
                cmd.append(str(target))
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
                out["opened"] = r.returncode == 0
                out["opened_with"] = resolved_app
                out["opened_in_background"] = bool(open_in_background)
                if r.returncode != 0:
                    out["open_error"] = (r.stderr or "").strip()
        return out
