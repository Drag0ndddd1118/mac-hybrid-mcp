"""Localized labels for the local HUD and the in-page control bar."""
from __future__ import annotations

import sys

_DOMAIN = "com.machybridmcp.overlay"
_KEY = "HUDLanguage"


def preference() -> str:
    if sys.platform == "darwin":
        import CoreFoundation as CF
        value = CF.CFPreferencesCopyAppValue(_KEY, _DOMAIN)
        if value in ("zh", "en"):
            return str(value)
    return "auto"


def set_preference(value: str) -> None:
    import CoreFoundation as CF
    if value not in ("auto", "zh", "en"):
        raise ValueError(value)
    CF.CFPreferencesSetAppValue(_KEY, None if value == "auto" else value, _DOMAIN)
    CF.CFPreferencesAppSynchronize(_DOMAIN)


def language() -> str:
    selected = preference()
    if selected != "auto":
        return selected
    if sys.platform == "darwin":
        import CoreFoundation as CF
        preferred = CF.CFLocaleCopyPreferredLanguages()
        if preferred:
            return "zh" if str(preferred[0]).lower().startswith("zh") else "en"
    return "zh"


_EN = {
    "接管": "Take over", "交还给 AI": "Resume AI", "终止任务": "Stop task",
    "你在控制": "Your turn", "AI 已暂停": "AI paused",
    "Agent 正在控制": "Agent in control", "AI 协作中": "Agent working",
    "已终止任务": "Task stopped", "已交还控制": "Control returned",
    "点「接管」手动操作": "Click Take over", "再按一次 Esc 立即解锁": "Esc again to unlock",
    "Agent 任务": "Agent task", "浏览器": "Browser", "脚本": "Script", "快宏": "Macro",
    "流水线": "Workflow", "目标窗口": "Target window", "视觉任务": "On-screen task",
    "请完成验证": "Verify your identity", "完成验证": "Complete verification",
    "暂停截屏": "Capture paused", "松手即续": "Resumes when idle", "正在输入": "Typing",
    "继续": "Continue", "取消": "Cancel", "已暂停": "Paused", "已接管": "You have control",
    "已让位": "Your turn", "点击继续恢复": "Click Continue", "⌃⌥Space 继续": "⌃⌥Space to resume",
    "已完成": "Done", "思考中": "Thinking", "后台静默运行": "Working in background",
    "后台运行": "Running in background", "就绪": "Ready", "已终止": "Stopped",
    "状态 · 就绪": "Status · Ready", "隧道 · 本地模式": "Tunnel · Local",
    "隧道 · 本地直连": "Tunnel · Local only", "接管 / 暂停 AI 控制": "Take over / Pause AI",
    "清理 AI 后台标签页": "Close AI background tabs", "重连公网隧道": "Reconnect tunnel",
    "复制远程 /mcp 地址": "Copy remote /mcp URL", "复制国内 Bearer 配置": "Copy Bearer configuration",
    "静音悬浮护盾": "Hide window shields", "开启悬浮护盾": "Show window shields",
    "状态 · 已终止，AI 已暂停": "Status · Stopped, AI paused",
    "允许 AI 执行新任务": "Allow new AI tasks", "你已接管窗口": "You control this window",
    "交还控制给 AI": "Resume AI", "继续 AI 工作": "Resume AI", "状态 · ": "Status · ",
    "语言": "Language", "跟随系统": "System default",
    "人机接力": "Your turn", "正在粘贴": "Pasting",
    "正在打开网页": "Opening page", "正在浏览网页": "Browsing", "已跟焦新标签页": "New tab",
    "正在点击元素": "Clicking", "正在定位并点击坐标": "Clicking",
    "正在输入文本": "Typing", "正在填入文本": "Filling in text",
    "正在滚动浏览内容": "Scrolling", "Agent 正在控制 · 思考下一步": "Planning next step",
    "点击零变化 → 自动切换前台真实点击重试": "Retrying click",
    "后台输入零变化 → 自动切换前台剪贴板重试": "Retrying paste",
    "未检出文本 → 重试剪贴板粘贴": "Retrying paste",
    "粘贴未命中输入框（需先点击聚焦）": "Select a text field", "OCR 核验通过": "Text verified",
}
_PREFIXES = {
    "点击 · ": "Click · ", "点击 (": "Click (", "正在定位 ": "Finding ", "定位 ": "Finding ",
    "点击文本 · ": "Click text · ", "点击控件 · ": "Click · ", "快捷键 · ": "Shortcut · ",
    "菜单 · ": "Menu · ", "等待出现 · ": "Waiting for ", "正在执行 ": "Running ",
    "已完成 · ": "Done · ", "后台 · ": "Background · ",
}


def label(text: str, lang: str) -> str:
    """Only localize known interface copy. Preserve app names and user content."""
    if lang != "en":
        return text
    if text in _EN:
        return _EN[text]
    if text.startswith("后台 · 已锁定 "):
        return "Window protected"
    if text.startswith("后台 · ") and text.endswith(" 路并行"):
        return "Parallel tasks"
    if text.startswith("Agent 正在控制 · ") and text.endswith(" 路"):
        return "Agent in control · " + text.split()[-2]
    for prefix, replacement in _PREFIXES.items():
        if text.startswith(prefix):
            return replacement + text[len(prefix):]
    return text


def web_labels(lang: str) -> dict[str, str]:
    return {
        "control": "Page controls" if lang == "en" else "网页控制",
        "title": label("Agent 任务", lang), "active": label("Agent 正在控制", lang),
        "take": label("接管", lang), "resume": label("交还给 AI", lang),
        "stop": label("终止任务", lang), "stopped": label("已终止任务", lang),
        "released": label("已交还控制", lang), "nudge": label("点「接管」手动操作", lang),
        "human": label("你在控制", lang), "paused": label("AI 已暂停", lang),
        "browse": label("正在浏览网页", lang),
    }
