---
skill: creative_and_pro_apps
app: Final Cut Pro / DaVinci Resolve / Stata / Figma
keywords: [final cut, fcp, fcpxml, davinci, 达芬奇, stata, spss, figma, premiere, 剪辑, 专业软件]
summary: 针对无脚本字典或重度 Metal/OpenGL 自绘专业软件（音视频剪辑、统计计量、设计工具）的 5ms 菜单树穿透与零截图组合套路
---
# 重度自绘专业软件（剪辑 / 设计 / 科研计量）提速通用套路

许多跨平台或 GPU 加速专业软件（如 Final Cut Pro、DaVinci Resolve、Premiere Pro、Figma 桌面端、Stata）主工作区采用 Metal / OpenGL / Canvas 自绘，无障碍树（AX）扫不到画布内部的小图标，也不一定提供完整的 `.sdef` 脚本字典。操控这类软件请按以下优先级组合，比纯看图点鼠标快 **10 倍以上**：

## 1. 第一优先级：顶栏 `trigger_app_menu` 穿透（覆盖 90% 功能命令）

macOS 规范要求所有桌面应用将核心命令挂载到顶部系统菜单栏（`AXMenuBar`），即便主窗口在后台未置顶也能直接触发：
1. 首次接手陌生软件时，先调一次 `trigger_app_menu(app_name="Final Cut Pro")`（不传 `menu_path`），10ms 即可拿到完整菜单树及每项对应的原生快捷键；
2. 直接按路径触发深层功能，例如：
   - Final Cut Pro 导出母版：`trigger_app_menu(app_name="Final Cut Pro", menu_path=["文件", "共享", "导出文件"])`
   - DaVinci Resolve 切到交付页：`trigger_app_menu(app_name="DaVinci Resolve", menu_path=["Workspace", "Switch to Page", "Deliver"])`
   - Figma 搜索并运行任意插件/命令：发纯 Quartz 快捷键 `{"type": "hotkey", "keys": ["command", "k"]}` 打开命令面板后直接 `set_text` + `enter`！

## 2. 第二优先级：“命令面板（Command Palette）”快捷键直达

现代专业软件几乎都有全局命令搜索框（比翻多级面板快得多）：
- **VS Code / Cursor / Windsurf**：`Cmd + Shift + P`
- **Figma / Notion / Linear / Slack**：`Cmd + K` 或 `Cmd + /`
- **macOS 任意软件自带菜单搜索**：系统帮助菜单快捷键 `Cmd + Shift + /`（或 `["command", "?"]`）

## 3. 第三优先级：画布内非标文字按钮用 `look_at_mac_screen(include_ocr=True)` / `click_text`

当必须点击自绘画布或浮动时间线里的文字标签（如达芬奇节点名、剪映/小程序内部按钮）且 `list_mac_windows_and_ui` 自动回退后仍需定向窗口识别时：
直接调用 `mac_fast_action([{"type": "click_text", "text": "开始渲染", "window_id": 123}])`，引擎会自动按 `window_id` 离线运行 50ms Apple Neural Engine `Vision` OCR 定位文字，并在借隙微时间片内瞬时置顶该窗口完成点击后切回用户原焦点。

## 4. 第四优先级：时间线工程文件直出 + GUI 混合交接（百倍提速）

面对 20+ 镜多轨剪辑、批量双语字幕或音频闪避关键帧，切勿用鼠标逐段拖拽画布：
- **剪映专业版（JianyingPro）**：先调 `pro_app_bridge(operation="get_skill", skill_name="jianying_pro")`，通过 `write_workspace_file(root="movies", ...)` 直写 `com.lveditor.draft` 非破坏性草稿 JSON（自动 `.bak` 备份），再用 `mac_fast_action(..., release_control=True, keep_target_frontmost=True)` 冷启动剪映打开草稿留在前台交接。
- **Final Cut Pro / Premiere Pro / DaVinci Resolve**：用 `write_workspace_file` 生成标准 `.fcpxml`（FCPXML v1.10+）后传 `open_with_app="Final Cut Pro", open_in_background=False` 直接导入完整多轨时间线。
