[English](CHANGELOG.md) | 简体中文

# 更新日志

本文件记录 `mac-hybrid-mcp` 的重要版本变更。安装与快速上手请参阅 [README_ZH.md](README_ZH.md)。

## v1.2.1 (2026-12-14) - 窗口级截图防越界隐私护盾与 SwiftUI/UIKit 精准操控

### 窗口级截图失败闭锁（杜绝静默退化全屏扫入私人窗口）
- **`window_id` 失效默认闭锁防越界**：显式传入 `look_at_mac_screen(window_id=...)` 时，若目标窗口刚刚关闭或意外退出，默认不再静默退化为全屏截图与全屏 OCR，而是直接返回轻量的 `window_closed: true`（`blocked_fullscreen_privacy_guard`）；即使命中历史区域缓存，若检测到原矩形位置现已暴露其他后台应用窗口也会自动拦截（`blocked_foreign_window_privacy_guard`），仅在显式传 `allow_fullscreen_fallback=true` 时才允许退化全屏。

### SwiftUI / iOS-on-Mac 点击精度与动作原语增强
- **iOS-on-Mac 容器识别与防弹窗二次误触（Anti-Double-Tap）**：自动识别 Apple Silicon 上的 `Designed for iPhone/iPad`（`Wrapper/*.app`）应用，跳过导航栏可能假成功的后台 `AXPress` 直走单次精准点击；在前台补点升级前新增两阶段渐进动画检测（`55ms + 65ms`），防止弹窗刚起滑时原地补第二枪误点右上角「完成/关闭」按钮，并支持 `background=false` / `prefer_background=false` 显式强制物理点击。
- **`post_state.interactive_elements` 视口裁剪与深层弹窗穿透**：自动按 `frontmost_window.bounds` 剔除已滚出窗口外的负坐标节点，确保当前屏幕可见控件不被挤出预览列表（容量提升至 20 项），并将无障碍树遍历深度提升至 `12` 层且穿透 `AXSheets` 子层。
- **补齐 `drag` / `long_press` / `mouse_down` / `mouse_up` 原语**：`mac_fast_action` 原生支持 `drag` 与带起止坐标的 `swipe`（兼容 `start_x/end_x`、`from_x/to_x`、`duration_ms`）、长按解锁 `long_press`（`hold_ms`）以及原子 `mouse_down` / `mouse_up`。
- **折叠同源闲置父连接会话**：调用 `new_task=true` 派生独立 `task_space` 后，自动折叠底层闲置空父会话，消除 `multi_agent.peer_sessions` 中的幽灵并发计数。

## v1.2.0 (2026-12-14) - 终止任务无感续接与热路径极速升级

### 任务终止与手动暂停解耦（发新指令零点击直通）
- **结束旧任务后新指令免手动恢复**：将灵动岛胶囊的 **「终止任务」**（`source="task_stopped"`）与 **「`⌃⌥Space` 临时暂停」**（`source="local"`）彻底解耦。点击终止后立即中断在途任务并在 `1.5 秒` 内排空同轮并发残余请求，随后自动解锁，用户下一轮发送新指令无需手动点击恢复即可直接执行（显式传 `new_task=true` 或 `resume_if_paused=true` 更可 `0ms` 即刻放行）。
- **修正 `resume_if_paused` 守卫顺序**：修复 `@guarded` 装饰器拦截顺序，使 `mac_fast_action(resume_if_paused=true)` 在合法场景下优先生效，同时严格保留本机 `⌃⌥Space` 手动暂停对未授权远端恢复的拦截保护。

### 5x～25x 热路径提速与单轮交互预览
- **`WindowServer` 纯内存直截快路径**：指定 `window_id` 截图时优先直接调 `CGWindowListCreateImage` 读取离屏纹理（实测 `~58ms`，彻底消除此前对 `<320px` 窄窗或繁忙编译中应用执行同步 AX 菜单唤醒导致的 `3.2s～10.4s` 阻塞与抢焦点问题）；已关闭窗口 ID `<1ms` 极速回退，不再拉起失败的 `screencapture` 子进程。
- **Retina 预降采样神经 OCR 与零冗余拷贝**：超 `1600px` 全屏 Retina 图像先降采样再送入 Vision OCR，消除 `22MB` `rgba.tobytes()` 拷贝与 `135MB` 全图方差分配，并合并同帧窗口枚举与录屏权限预检。
- **单轮直出 `post_state.interactive_elements`**：`mac_fast_action` 执行后自动在 `post_state` 附带前 16 个原生可交互控件坐标（`~5ms`），配合已置顶窗口 `0ms` 短路与 `40ms` 紧凑视觉停稳轮询，省去一半跟进查询轮次。

## v1.1.0 (2026-12-14) - 微信与内嵌 WebView 丝滑操控升级

- **跨思考间隙粘性全局独占**：针对微信、企微等自绘桌面应用自动保持跨轮次粘性独占租约，避免思考间隙频繁切窗打断用户节奏，完工传 `release_control=true` 即刻交还。
- **像素级多段平滑滚轮与子窗口正文对焦**：升级为 `kCGScrollEventUnitPixel` 多段像素滚轮事件，自动聚焦「搜一搜」等活跃子窗口正文区。
- **宽松键位与动作别名兼容**：支持不区分大小写/分隔符的 `Page Down`、`Page Up`、`Home`、`End`、方向键等翻页导航键及 `press_key` / `scroll_down` / `tap_text` 等常见动作别名。
- **默认全画幅防窄条截断与两阶段异步停稳**：默认关闭局部变化裁剪并内置 `<28%` 顶栏窄条防截断保护，新增两阶段异步列表刷新停稳检测。

## v1.0.0 (2026-12-13) - 首个开源正式版

### 核心架构与 13 工具微内核
- **macOS 原生 + 多浏览器混合控制**：统一的 13 工具 MCP 微内核，覆盖原生桌面键鼠与辅助功能（Quartz / AX）、Retina 离线 Vision OCR、多浏览器后台引擎（Chrome CDP / Safari JXA / Ego Lite）、沙盒文件读写（含原生 `.docx` / `.xlsx` / `.pdf` 解析与生成）、AppleScript/JXA 应用桥接与跨引擎混合流水线。
- **内置应用技能与安全快宏**：内置 Photoshop、Keynote、Microsoft Excel、Finder/快捷指令、专业创作软件及日常办公/IM 的零代码技能指南，并提供内置参数化快宏（`im_safe_send`、`feishu_safe_jump`、`web_api_get`）。

### 人机协同控制与原生流光 HUD
- **Apple Intelligence 级 GPU 液态玻璃 HUD**：纯 PyObjC 原生 CoreAnimation 边缘流光与暗色微透玻璃控制舱，空闲与暂停态自动进入 0Hz 零耗电休眠，稳态窗口护盾 30Hz 省电运行，并兼容 macOS 减弱动态效果与增强对比度无障碍选项。
- **毫秒级人工接管与多窗护盾**：随时按 `⌃⌥Space` 或点击「接管」暂停 AI 并收回控制权；支持多受控窗口独立护盾、跨轮次滑动焦点租约、`release_control=true` 完工即刻释放与 fail-closed 控权校验。

### 完整中英双语开源体验
- **自动跟随系统语言与随时热切换**：原生 HUD、多窗护盾、菜单栏应用、网页内嵌控制条、OAuth `/login` 授权页、macOS 配对码系统通知、CLI 终端输出及全套文档（`README`、`CONTRIBUTING`、`CHANGELOG`）全面支持英文与简体中文。

### 远程持久连接与安全护栏
- **开箱即用隧道与休眠 2 秒自愈**：内置 PoW 自动领号托管子域名，同时支持自有 Cloudflare Tunnel、Tailscale Funnel 与 ngrok，搭配端到端公网探活看门狗与开盖唤醒 2 秒自愈。
- **双模鉴权与隐私遮挡**：支持 OAuth 2.1（7 天令牌 + 90 天滑动续期）与可选 6 位屏幕动态配对码、Streamable HTTP `/mcp` 与 15 秒心跳 `/sse` 兼容端点、Bearer Token 模式、像素级隐私窗口遮挡及三档安全策略（`readonly` / `standard` / `unrestricted`）。
