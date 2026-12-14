"""微内核专业软件高速桥接模块（app_bridge.py）：
1. 按需加载的纯文本 App Skill 引擎（平时占 0 上下文 Token，兼容内置 `app_skills/*.md` 与用户自定义 `<state_dir>/app_skills/*.md`）；
2. `/usr/bin/sdef` Apple Events 脚本字典动态反射器：零硬编码自动解析任意本地 `.app` 支持的原生对象类与命令；
3. 受纵深安全沙盒保护的 JXA / AppleScript 进程间通信桥接：
   - 词法级剥离字符串字面量与注释后再做动态属性下标检测（彻底消除日志/JSON 字符串内含 `[` 与 `+` 的误杀，同时精准拦截 `obj["doShell" + "Script"]`）；
   - 同步拦截 ExtendScript 内部系统调用（`app.system(...)`、`system.callSystem(...)`、`File.execute()`）及 `ObjC.import`、`NSWorkspace`、`eval`、`Function`、`currentApplication` 等全部逃逸原语；
   - 强制校验所有 `Application(...)` 与 `tell application ...` 必须使用静态字符串字面量并通过 `SecurityGateway` 审计。
"""

from __future__ import annotations

import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from .security import SecurityGateway, SecurityViolationError

BUILTIN_SKILLS_DIR = Path(__file__).resolve().parent / "app_skills"

_SHELL_ESCAPE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("doShellScript (JXA Shell escape)", re.compile(r"\bdoShellScript\b", re.IGNORECASE)),
    ("do shell script (AppleScript Shell escape)", re.compile(r"\bdo\s+shell\s+script\b", re.IGNORECASE)),
    ("AppleScript dynamic 'run script' eval", re.compile(r"\brun\s+script\b", re.IGNORECASE)),
    ("Dynamic JS code eval / Function constructor", re.compile(r"\beval\s*\(|\bFunction\s*\(")),
    ("ObjC bridge import / bindFunction / registerSubclass", re.compile(r"\bObjC\s*\.\s*(?:import|bindFunction|registerSubclass)\b|\bObjC\s*\[")),
    ("C / ObjC '$' namespace invocation", re.compile(r"\$\s*(?:\.|\[)")),
    ("Cocoa subprocess / workspace launcher (NSTask/NSWorkspace/NSAppleScript)", re.compile(r"\b(?:NSTask|NSPipe|NSWorkspace|NSAppleScript|OSAScript)\b", re.IGNORECASE)),
    ("Adobe ExtendScript OS command escape (app.system / callSystem / File.execute)", re.compile(r"\b(?:app|system)\s*\.\s*(?:system|callSystem)\s*\(|\.\s*execute\s*\(\s*\)", re.IGNORECASE)),
    ("StandardAdditions currentApplication() host", re.compile(r"\bcurrentApplication\s*\(")),
)

_ADJACENT_STR_CONCAT_RE = re.compile(r"""(['"])([^'"]*)\1\s*(?:\+|&)\s*(['"])([^'"]*)\3""")
_JXA_ANY_APP_CALL_RE = re.compile(r"\bApplication(?:\.byId)?\s*\(([^)]*)\)")
_JXA_STATIC_LITERAL_RE = re.compile(r"^\s*(['\"])([^'\"]+)\1\s*$")
_AS_TELL_ANY_RE = re.compile(r"\btell\s+application\s+(?:id\s+)?([^\r\n]+)", re.IGNORECASE)
_AS_LEADING_LITERAL_RE = re.compile(r"^\s*\"([^\"]+)\"")


def strip_js_strings_and_comments(code: str) -> str:
    """词法级剥离 JS/JXA 注释并将引号/模板字符串字面量替换为无害占位符 `"__S__"`（保留模板字符串 `${...}` 内部的表达式供语法审查）。
    这样可以避免 `" [" + ly.typename + "]"` 这类普通字符串拼接被误判为属性下标访问。
    """
    out: list[str] = []
    i = 0
    n = len(code)
    while i < n:
        ch = code[i]
        nxt = code[i + 1] if i + 1 < n else ""
        # 单行注释 //
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and code[i] not in "\r\n":
                i += 1
            continue
        # 多行注释 /* ... */
        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (code[i] == "*" and code[i + 1] == "/"):
                i += 1
            i += 2
            continue
        # 单引号或双引号字符串
        if ch in ("'", '"'):
            quote = ch
            i += 1
            while i < n:
                if code[i] == "\\":
                    i += 2
                    continue
                if code[i] == quote:
                    i += 1
                    break
                i += 1
            out.append('"__S__"')
            continue
        # 反引号模板字符串（保留 ${...} 内部表达式，其余文字替换为 "__S__" + ...）
        if ch == "`":
            i += 1
            parts: list[str] = ['"__S__"']
            while i < n:
                if code[i] == "\\":
                    i += 2
                    continue
                if code[i] == "`":
                    i += 1
                    break
                if code[i] == "$" and i + 1 < n and code[i + 1] == "{":
                    i += 2
                    depth = 1
                    expr_start = i
                    while i < n and depth > 0:
                        if code[i] == "{":
                            depth += 1
                        elif code[i] == "}":
                            depth -= 1
                            if depth == 0:
                                break
                        i += 1
                    inner_expr = code[expr_start:i]
                    i += 1  # skip closing '}'
                    parts.append(f"({strip_js_strings_and_comments(inner_expr)})")
                    continue
                i += 1
            out.append(" + ".join(parts))
            continue

        out.append(ch)
        i += 1
    return "".join(out)


def _collapse_string_concatenations(script: str) -> str:
    cur = script
    for _ in range(4):
        nxt = _ADJACENT_STR_CONCAT_RE.sub(lambda m: f'"{m.group(2)}{m.group(4)}"', cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def parse_skill_frontmatter(md_text: str, fallback_name: str) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "skill": fallback_name,
        "app": fallback_name,
        "summary": "",
        "keywords": [],
    }
    stripped = md_text.lstrip()
    if not stripped.startswith("---"):
        first_line = next((ln.lstrip("# ").strip() for ln in stripped.splitlines() if ln.strip()), "")
        meta["summary"] = first_line[:140]
        return meta

    parts = stripped.split("---", 2)
    if len(parts) < 3:
        return meta
    fm_block = parts[1]
    for line in fm_block.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        key = k.strip().lower()
        val = v.strip().strip("'\"")
        if key in ("skill", "name"):
            meta["skill"] = val
        elif key == "app":
            meta["app"] = val
        elif key in ("summary", "description"):
            meta["summary"] = val
        elif key == "keywords":
            meta["keywords"] = [x.strip().strip("'\"") for x in val.strip("[]").split(",") if x.strip()]
    return meta


def validate_osa_script_safety(script: str, declared_app: str, security: SecurityGateway) -> None:
    security.check_mutation_allowed(f"run app script ({declared_app or 'unspecified'})")
    if declared_app:
        security.check_app_allowed(declared_app)

    if security.profile == "unrestricted":
        return

    # 1. 先折叠相邻字符串常量拼接（如 `"doShell" + "Script"` -> `"doShellScript"`）再扫描黑名单原语（包含模板内嵌的 ExtendScript 代码）
    collapsed = _collapse_string_concatenations(script)
    for label, pattern in _SHELL_ESCAPE_PATTERNS:
        if pattern.search(collapsed):
            raise SecurityViolationError(
                f"安全沙盒拦截：JXA/AppleScript 脚本包含被禁止的逃逸或动态执行原语 [{label}]。"
                "专业软件桥接仅允许操作应用自身的静态对象模型（DOM），禁止执行 Shell/系统命令或底层桥接。"
            )

    # 2. 校验所有 JXA Application(...) 调用必须使用单一静态字符串字面量（在原始脚本上校验，未折叠前即可直接拦截 `Application("Ter" + "minal")`）
    referenced_apps: set[str] = set()
    for raw_arg in _JXA_ANY_APP_CALL_RE.findall(script):
        m = _JXA_STATIC_LITERAL_RE.match(raw_arg)
        if not m:
            raise SecurityViolationError(
                f"安全沙盒拦截：Application({raw_arg.strip()}) 必须使用静态应用名称字面量，禁止动态表达式或字符串拼接。"
            )
        referenced_apps.add(m.group(2))

    # 3. 校验所有 AppleScript `tell application ...` 语句
    for raw_rest in _AS_TELL_ANY_RE.findall(script):
        if "&" in raw_rest.split("to ", 1)[0]:
            raise SecurityViolationError("安全沙盒拦截：AppleScript `tell application` 目标禁止使用 `&` 动态拼接字符串。")
        m_as = _AS_LEADING_LITERAL_RE.match(raw_rest)
        if not m_as:
            raise SecurityViolationError("安全沙盒拦截：AppleScript `tell application` 必须使用静态双引号应用名称字面量。")
        referenced_apps.add(m_as.group(1))

    # 4. 剥离字符串字面量与注释后，检查真实语法层面的对象属性下标调用：
    # 允许静态字符串键 `ws.ranges["A1:C4"]` 与数字/循环变量下标 `doc.layers[i]`，
    # 但严禁在对象属性下标内做字符串拼接或紧跟函数调用 `obj[expr](...)`（如 `const k = ...; app[k]("id")` 或 `app["do" + x]()`）！
    masked_code = strip_js_strings_and_comments(script)
    if re.search(r'(?:[A-Za-z0-9_$)\]])\s*\[[^\]]*"__S__"[^\]]*\+', masked_code):
        raise SecurityViolationError("安全沙盒拦截：禁止在对象属性下标中使用动态字符串拼接。")
    if re.search(r"(?:[A-Za-z0-9_$)\]])\s*\[[^\]]+\]\s*\(", masked_code):
        raise SecurityViolationError("安全沙盒拦截：禁止通过动态计算下标 `obj[expr](...)` 间接调用对象方法。")

    for target in referenced_apps:
        security.check_app_allowed(target)


def parse_sdef_xml_summary(xml_bytes: bytes, max_suites: int = 8, max_items_per_suite: int = 25) -> dict[str, Any]:
    root = ET.fromstring(xml_bytes)
    suites = []
    for suite_el in root.findall("suite"):
        if suite_el.attrib.get("hidden") == "yes":
            continue
        sname = suite_el.attrib.get("name", "")
        if sname in ("Standard Suite", "Type Definitions") and len(suites) >= 2:
            continue
        classes = []
        for cls_el in suite_el.findall("class")[:max_items_per_suite]:
            props = [p.attrib.get("name", "") for p in cls_el.findall("property")[:15] if p.attrib.get("name")]
            elems = [e.attrib.get("type", "") for e in cls_el.findall("element")[:10] if e.attrib.get("type")]
            classes.append(
                {
                    "class": cls_el.attrib.get("name", ""),
                    "description": cls_el.attrib.get("description", "")[:100],
                    "properties": props,
                    "elements": elems,
                }
            )
        commands = []
        for cmd_el in suite_el.findall("command")[:max_items_per_suite]:
            params = [p.attrib.get("name", "") for p in cmd_el.findall("parameter")[:10] if p.attrib.get("name")]
            commands.append(
                {
                    "command": cmd_el.attrib.get("name", ""),
                    "description": cmd_el.attrib.get("description", "")[:100],
                    "parameters": params,
                }
            )
        if classes or commands:
            suites.append({"suite": sname, "classes": classes, "commands": commands})
        if len(suites) >= max_suites:
            break
    return {"suite_count": len(suites), "suites": suites}



def parse_osascript_error_context(script: str, stderr_text: str) -> dict[str, Any]:
    """将 osascript 报错中的字符偏移区间（如 `214:268: execution error: ... (-1728)`）反解为精确行号、失败语句片段与修复提示。"""
    err = (stderr_text or "").strip()
    if not err:
        return {}
    out: dict[str, Any] = {}
    m_code = re.search(r"\((-?\d{3,6})\)", err)
    if m_code:
        out["apple_event_error_code"] = int(m_code.group(1))
    m_span = re.match(r"^(?:[^:]*:)?(\d+):(\d+):\s*(?:execution error|syntax error):\s*(.*)$", err, re.DOTALL)
    if m_span and script:
        start_c = min(len(script), max(0, int(m_span.group(1))))
        end_c = min(len(script), max(start_c, int(m_span.group(2))))
        line_no = script[:start_c].count("\n") + 1
        line_start = script.rfind("\n", 0, start_c) + 1
        col_no = start_c - line_start + 1
        lines = script.splitlines()
        stmt = script[start_c:end_c].strip()
        full_line = lines[line_no - 1].strip() if 1 <= line_no <= len(lines) else ""
        out["error_line"] = line_no
        out["error_column"] = col_no
        out["failed_statement"] = stmt or full_line
        if full_line and full_line != out["failed_statement"]:
            out["source_line"] = full_line

    ae_code = out.get("apple_event_error_code")
    if ae_code == -1728:
        if "finder" in script.lower():
            out["diagnostic_hint"] = (
                "errAENoSuchObject (-1728)：Finder AppleEvents 对无扩展名文件（如 draft_settings）的 .files.byName() 或 duplicate 后直接改 .name 极易失败。"
                "纯本地文件读写、Base64 落盘与跨目录复制/重命名请直接改用 write_workspace_file(root='movies', copy_from_root=..., base64_content=...) 原生接口。"
            )
        else:
            out["diagnostic_hint"] = "errAENoSuchObject (-1728)：目标 AppleEvents 对象不存在，请先检查集合长度或窗口/文档是否已打开。"
    elif ae_code == -1743:
        out["diagnostic_hint"] = "errAEEventNotPermitted (-1743)：尚未授予对目标应用的「自动化 (Automation)」AppleEvents 权限。"
    return out


class ProAppBridge:
    def __init__(self, state_dir: Path, security: SecurityGateway):
        self.user_skills_dir = state_dir / "app_skills"
        self.security = security

    def _skill_search_dirs(self) -> list[Path]:
        dirs = []
        if self.user_skills_dir.is_dir():
            dirs.append(self.user_skills_dir)
        if BUILTIN_SKILLS_DIR.is_dir():
            dirs.append(BUILTIN_SKILLS_DIR)
        return dirs

    def list_skills(self) -> dict[str, Any]:
        seen: set[str] = set()
        skills: list[dict[str, Any]] = []
        for d in self._skill_search_dirs():
            source_kind = "user" if d == self.user_skills_dir else "builtin"
            for p in sorted(d.glob("*.md")):
                if p.name.startswith("_") or p.stem.lower() in seen:
                    continue
                seen.add(p.stem.lower())
                try:
                    meta = parse_skill_frontmatter(p.read_text(encoding="utf-8", errors="replace"), p.stem)
                    meta["source"] = source_kind
                    skills.append(meta)
                except OSError:
                    continue
        return {
            "count": len(skills),
            "user_skills_dir": str(self.user_skills_dir),
            "skills": skills,
        }

    def get_skill(self, query: str) -> dict[str, Any]:
        q = (query or "").strip().lower().removesuffix(".md")
        if not q:
            return {"error": "请传入 skill_name（可先用 operation='list_skills' 查看可用专业软件指南）"}

        entries: list[tuple[Path, str, list[str]]] = []
        for d in self._skill_search_dirs():
            for p in sorted(d.glob("*.md")):
                if p.name.startswith("_"):
                    continue
                text = p.read_text(encoding="utf-8", errors="replace")
                meta = parse_skill_frontmatter(text, p.stem)
                tokens = [
                    p.stem.lower(),
                    str(meta.get("skill", "")).lower(),
                    str(meta.get("app", "")).lower(),
                    *[str(k).lower() for k in meta.get("keywords", [])],
                ]
                entries.append((p, text, [t for t in tokens if t]))

        for p, text, tokens in entries:
            if q in tokens:
                return {"skill": p.stem, "path": str(p), "content": text}

        for p, text, tokens in entries:
            if any((len(q) >= 3 and q in t) or (len(t) >= 3 and t in q) for t in tokens):
                return {"skill": p.stem, "path": str(p), "content": text}

        return {
            "error": f"未找到与 {query!r} 匹配的 App Skill",
            "tip": "你可以通过 operation='inspect_sdef' 动态探测该软件的原生脚本字典，或调用 trigger_app_menu 列出其全部菜单树。",
            "available": [s["skill"] for s in self.list_skills()["skills"]],
        }

    @staticmethod
    def resolve_app_bundle_path(app_name: str) -> Path | None:
        clean = (app_name or "").strip().removesuffix(".app")
        if not clean:
            return None
        candidates = [
            Path(f"/Applications/{clean}.app"),
            Path(f"/System/Applications/{clean}.app"),
            Path(f"/System/Applications/Utilities/{clean}.app"),
            Path.home() / "Applications" / f"{clean}.app",
        ]
        for c in candidates:
            if c.is_dir():
                return c
        apps_dir = Path("/Applications")
        if apps_dir.is_dir():
            ql = clean.lower()
            for entry in sorted(apps_dir.iterdir()):
                if entry.suffix == ".app" and ql in entry.stem.lower():
                    return entry
                if entry.is_dir() and entry.suffix != ".app" and ql in entry.name.lower():
                    for sub in sorted(entry.glob("*.app")):
                        if ql in sub.stem.lower():
                            return sub
        return None

    def inspect_app_sdef(self, app_name: str) -> dict[str, Any]:
        if sys.platform != "darwin":
            return {"error": "sdef 脚本字典反射仅在 macOS 上可用"}
        self.security.check_app_allowed(app_name)
        bundle = self.resolve_app_bundle_path(app_name)
        if bundle is None:
            return {"error": f"未在 /Applications 中找到应用 {app_name!r}"}

        try:
            r = subprocess.run(["/usr/bin/sdef", str(bundle)], capture_output=True, timeout=15)
            if r.returncode != 0 or not r.stdout.strip():
                return {
                    "app": bundle.name,
                    "scriptable": False,
                    "note": "该软件未提供原生 Apple Events (.sdef) 脚本字典，建议使用 trigger_app_menu 穿透其顶部菜单栏或使用 click_ui / Vision OCR。",
                }
            summary = parse_sdef_xml_summary(r.stdout)
            return {"app": bundle.name, "path": str(bundle), "scriptable": True, **summary}
        except Exception as e:
            return {"app": bundle.name, "error": f"解析 sdef 失败：{e}"}

    def run_script(self, app_name: str, script: str, language: str = "jxa", timeout_sec: int = 45) -> dict[str, Any]:
        if sys.platform != "darwin":
            return {"ok": False, "error": "JXA / AppleScript 仅在 macOS 上可用"}
        validate_osa_script_safety(script=script, declared_app=app_name, security=self.security)

        lang_flag = ["-l", "JavaScript"] if language.strip().lower() in ("jxa", "javascript", "js") else []
        try:
            r = subprocess.run(
                ["/usr/bin/osascript", *lang_flag, "-e", script],
                capture_output=True,
                text=True,
                timeout=max(1, min(180, int(timeout_sec))),
            )
            stderr_clean = (r.stderr or "").strip()[:4000]
            res_out: dict[str, Any] = {
                "ok": r.returncode == 0,
                "returncode": r.returncode,
                "stdout": (r.stdout or "").strip()[:15000],
                "stderr": stderr_clean,
            }
            if r.returncode != 0 and stderr_clean:
                res_out.update(parse_osascript_error_context(script, stderr_clean))
            return res_out
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"脚本执行超时（>{timeout_sec}s）"}
        except Exception as e:
            return {"ok": False, "error": str(e)}
