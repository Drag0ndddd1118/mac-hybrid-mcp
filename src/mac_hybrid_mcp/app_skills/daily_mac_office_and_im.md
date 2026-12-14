---
skill: daily_mac_office_and_im
app: WeChat / Feishu / WeCom / Numbers / Pages / Notes / Reminders / Mail / Chrome / Safari / Arc / WPS
keywords: [wechat, 微信, wecom, 企业微信, 企微, feishu, lark, 飞书, numbers, pages, notes, 备忘录, reminders, 提醒事项, calendar, 日历, mail, 邮件, chrome, safari, arc, wps, wpsoffice, preview, 预览, 多对话, 并发, 持久连接]
summary: 高频日常办公与多对话持久清爽并发指南（v1.0.0）：内置泛域名永久隧道与休眠2s自愈、AI专属后台浏览窗与托管标签自动回收、多会话 task_space 分槽、同源拟人防限流 fetch_json、im_safe_send 安全快宏、Numbers/备忘录/邮件后台 JXA 静默读写
---
# 高频 Mac 原生办公、即时通讯与多对话持久清爽并发操控指南（v1.0.0）

本指南已内置于 `mac-hybrid-mcp` `v1.0.0`（也可覆盖放入 `~/.mac-hybrid-mcp/app_skills/daily_mac_office_and_im.md` 免重启热更新），专为同时实现**“内置泛域名永久不断连、多对话并发不打架、日常 Chrome/Safari 零杂乱标签污染、后台接口 80ms 拟人防限流直读、零丢图幻觉与 IM 零误发”**而设计。

## 0. 极速、清爽并发与防幻觉五条铁律（最高优先级）

1. **能走后台同源接口绝不点前端按钮（内置拟人防限流 `fetch_json`）**：凡是浏览器已登录的业务工作台、工单系统、配额查询或列表筛选，优先使用 `browser_action` 的一等公民动作 `{"type": "fetch_json", "url": "/api/..."}`（或调用快宏 `manage_action_macros(operation="run", name="web_api_get", args={"url": "/api/..."})`）。底层已内置**严格同源校验、320~1250ms 对数正态拟人节拍错峰、3 秒幂等 GET 去重缓存与 HTTP 429 / Retry-After 自动冷却熔断**，且多路对话并发调用时完全在后台并行、0 抢鼠标焦点。
2. **清爽浏览器工作区（不用专用浏览器也绝不弄乱用户主窗口）**：在日常 Chrome / Safari 中调用 `{"type": "new_tab", "url": "https://..."}` 时，底层默认在**独立的非激活后台 AI 工作窗**打开页面（100% 共享已登录 Cookie 免重登，并立即恢复用户原本正在阅读的前台主窗口顺序），且把用户原本打开的所有标签页列入**永久保护白名单**。任务彻底结束时可顺手调用 `{"type": "cleanup_ai_tabs", "scope": "session"}` 一键收起当前对话开的临时页（用户也可随时在屏幕右上角菜单栏控制中心或按住 `Option (⌥)` 悬停顶部灵动胶囊一键清场）。
3. **多对话并发隔离（自动会话分槽 + `task_space` + `snapshot_id`）**：
   - 多个对话连接同一 MCP 时，网关已自动按会话将默认 `tab_id="default"` 隔离为独立槽位、并将网页元素引用隔离为 `data-mcp-ref-<sid>`（若两路对话确需协作操作同一个标签页，显式传 `tab_id="shared:任务名"`）；同一对话内拆分子任务也可传 `task_space="audit_a"` 进一步隔离浏览器槽位与 `MCP_Workspace/<task_space>/` 输出目录。
   - 若多路对话都需要操作物理桌面 GUI，底层自动启用 **1.8 秒 FIFO 滑动焦点租约**防止连招中途被抢焦点；跨轮看图点击时建议在 `click` 或 `click_mark` 中带上截图返回的 `"snapshot_id": "snap_xxxx"`（底层已按会话自动绑定最新快照，显式传入更稳）。
4. **Fail-Closed 视觉双通道核验（严禁对着 `{}` 空包盲猜）**：`look_at_mac_screen` 默认输出全网关兼容 `jpeg` 并附带 `ocr_text_digest` 与 `visible_windows`。若上游网关将图片块过滤成 `{}`，只能严格依据 `ocr_text_digest` 与 `visible_windows` 作答并如实报告图片载荷被过滤；且**跨设备记忆物理隔离**，未在本机检出对应会话前严禁假设本机企微/微信存在手机端聊过的联系人。
5. **IM 发消息优先调内置 `im_safe_send` / `feishu_safe_jump` 快宏，或必加 `assert_text` + `forbid_text` 双重锁**：一次调用自动完成“搜人 -> `wait_for_text` 0等待感知 -> 双重防误发断言 -> 填入输入框”。

## 1. 通道选择总表（按并发友好度与速度从高到低排序）

| 目标场景 / 软件 | 最优极速通道（耗时量级 · 并发度） | 核心调用工具 | 严禁踩坑事项 |
| :--- | :--- | :--- | :--- |
| **已登录网页后台 / 工单 / 配额接口** | 页内同源拟人防限流 `fetch_json`（~80ms · 多路真并行） | `browser_action` (`fetch_json`) | 严禁手写 `Promise.all` 零间隔暴力轮询；遇到 `rate_limited: true` 严格等待冷却结束 |
| **网页新开调研 / 多站点并行查资料** | 独立后台 AI 工作窗 `new_tab` + 完事后 `cleanup_ai_tabs`（多路真并行） | `browser_action` (`new_tab` / `cleanup_ai_tabs`) | 绝不要手调 `close_tab` 去关用户原本打开的工作标签；统一用 `cleanup_ai_tabs` 安全收尾 |
| **Numbers / Pages / 备忘录 / 提醒事项 / 邮件** | 原生 JXA 后台秒级读写与导出（~40ms · 多路真并行不抢焦点） | `pro_app_bridge` (`run_script`) | 严禁逐格模拟鼠标点表格；邮件外发统一生成可见草稿交由真人确认 |
| **WPS Office (`wpsoffice`) / 预览 (`Preview`)** | `trigger_app_menu` 5ms 顶栏菜单树后台穿透 | `trigger_app_menu` | 优先调一次无参 `trigger_app_menu` 获取完整菜单层级 |
| **微信 (`WeChat`) / 企业微信 (`企业微信`) / 飞书** | 内置 `im_safe_send` / `feishu_safe_jump` 快宏（~280ms · 自动焦点租约排队） | `manage_action_macros` (`run`) | 严禁滚屏估坐标找人；自定义序列在粘贴前必加 `assert_text` 与 `forbid_text` |

## 2. 已登录网页后台：同源拟人防限流 `fetch_json` 与清爽标签收尾

### 2.1 页内同源拟人防限流直读接口 JSON（免开新页、零弹窗遮挡）

```json
[
  {
    "type": "fetch_json",
    "method": "GET",
    "url": "/api/v1/tasks/status",
    "human_pace": true,
    "cache_ttl_sec": 3.0,
    "max_chars": 16000
  }
]
```

- 如需发送同源 `POST` JSON 请求，传入 `"method": "POST"` 与 `"json": {"key": "value"}`（自动附加 JSON 头并刷新同源 GET 缓存）。
- 后台温和盯守状态变更时每轮间隔建议保持 `20~45` 秒以上；遇 `rate_limited: true` 严格按 `cooldown_sec` 退避。

### 2.2 在专属后台 AI 工作窗查资料并在任务结束一键清场

```json
[
  {"type": "new_tab", "url": "https://developer.apple.com/documentation"},
  {"type": "cleanup_ai_tabs", "scope": "session"}
]
```

- `scope: "session"` 仅清理**当前对话**创建的临时标签页（不影响另一路正在跑的 AI 对话，也 100% 不碰用户自己开的标签页）；传 `scope: "all"` 则一键清理所有 AI 托管临时页。

## 3. 微信 / 企业微信 / 飞书：内置一键安全快宏与 `wait_for_text` 极速序列

### 3.1 推荐方式：直接调用内置 `im_safe_send` / `feishu_safe_jump` 快宏

调用 `manage_action_macros`：
- **企业微信 / 微信**：`operation="run"`, `name="im_safe_send"`, `args={"app": "企业微信", "contact": "产品研发对接", "message": "本周汇总表已整理完毕，请查收。"}`（操作微信传 `"app": "WeChat"`）。
- **飞书**：`operation="run"`, `name="feishu_safe_jump"`, `args={"target": "Q4 经营分析周会", "message": "会议纪要已同步。"}`。

### 3.2 自定义多步动作或发送沙盒文件：滑动焦点租约 + `wait_for_text`

```json
[
  {"type": "activate", "app": "企业微信", "force_foreground": true},
  {"type": "hotkey", "keys": ["command", "f"]},
  {"type": "wait_ms", "ms": 90},
  {"type": "paste", "app": "企业微信", "text": "产品研发对接"},
  {"type": "wait_ms", "ms": 220},
  {"type": "hotkey", "keys": ["return"]},
  {"type": "wait_for_text", "app": "企业微信", "text": "产品研发对接", "timeout_ms": 1400, "if_exists": true},
  {"type": "assert_text", "app": "企业微信", "text": "产品研发对接"},
  {"type": "forbid_text", "app": "企业微信", "any_of": ["All Hands", "全员群", "公告群"]},
  {"type": "paste_file", "app": "企业微信", "root": "workspace", "rel_path": "周报汇总.xlsx"}
]
```

## 4. Apple Numbers / Pages：后台 JXA 秒级读写与格式导出（真并行不抢鼠标）

### 4.1 批量读取当前 Numbers 工作表有效数据矩阵

```javascript
const num = Application("Numbers");
if (!num.running() || num.documents.length === 0) {
  JSON.stringify({ error: "Numbers 未打开任何表格文档" });
} else {
  const doc = num.documents[0];
  const sheet = doc.activeSheet();
  const table = sheet.tables[0];
  const rowCount = Math.min(table.rowCount(), 80);
  const colCount = Math.min(table.columnCount(), 20);
  const matrix = [];
  for (let r = 0; r < rowCount; r++) {
    const rowVals = table.rows[r].cells().slice(0, colCount).map(c => c.formattedValue());
    if (rowVals.some(v => v !== null && v !== "")) {
      matrix.push(rowVals);
    }
  }
  JSON.stringify({
    document: doc.name(),
    sheet: sheet.name(),
    table: table.name(),
    rows_returned: matrix.length,
    data: matrix
  });
}
```

### 4.2 向 Numbers 指定单元格写入数据或公式

```javascript
const num = Application("Numbers");
const doc = num.documents[0];
const table = doc.activeSheet().tables[0];
table.rows[1].cells[0].value = "华东区营收";
table.rows[1].cells[1].value = 128500;
table.rows[2].cells[1].value = "=SUM(B2:B2)";
JSON.stringify({ ok: true, updated_table: table.name() });
```

### 4.3 读取当前 Pages 文稿标题与正文摘要

```javascript
const pages = Application("Pages");
if (!pages.running() || pages.documents.length === 0) {
  JSON.stringify({ error: "Pages 当前无打开文档" });
} else {
  const doc = pages.documents[0];
  JSON.stringify({ ok: true, name: doc.name(), body_preview: doc.bodyText().slice(0, 600) });
}
```

## 5. 备忘录 / 提醒事项 / 邮件：全后台零界面知识库与日程联动

### 5.1 检索 Apple 备忘录（`Notes`）

```javascript
const notesApp = Application("Notes");
const keyword = "会议纪要";
const allNotes = notesApp.notes();
const hits = [];
for (let i = 0; i < allNotes.length && hits.length < 10; i++) {
  const n = allNotes[i];
  const title = n.name();
  if (title.indexOf(keyword) !== -1) {
    hits.push({
      title: title,
      modified: String(n.modificationDate()),
      snippet: n.plaintext().slice(0, 300)
    });
  }
}
JSON.stringify({ match_count: hits.length, matches: hits });
```

### 5.2 读取未完成提醒事项（`Reminders`）

```javascript
const rem = Application("Reminders");
const defaultList = rem.defaultList();
const openItems = defaultList.reminders.whose({ completed: false })();
const summary = openItems.slice(0, 25).map(item => ({
  name: item.name(),
  due: item.dueDate() ? String(item.dueDate()) : null,
  priority: item.priority()
}));
JSON.stringify({ list: defaultList.name(), pending_count: openItems.length, items: summary });
```

### 5.3 读取 Apple 邮件最新未读摘要（`Mail`）

```javascript
const mail = Application("Mail");
const inbox = mail.inbox();
const unread = inbox.messages.whose({ readStatus: false })();
const topUnread = unread.slice(0, 12).map(m => ({
  sender: m.sender(),
  subject: m.subject(),
  date: String(m.dateReceived()),
  preview: m.content().slice(0, 200)
}));
JSON.stringify({ unread_total: unread.length, items: topUnread });
```

## 6. 免 Playwright 模式下后台直读 Google Chrome 已登录标签页（零打扰枚举）

```javascript
const chrome = Application("Google Chrome");
if (!chrome.running() || chrome.windows.length === 0) {
  JSON.stringify({ error: "Google Chrome 未运行或无打开窗口" });
} else {
  const tabsOut = [];
  const wins = chrome.windows();
  for (let wi = 0; wi < wins.length; wi++) {
    const tabs = wins[wi].tabs();
    for (let ti = 0; ti < tabs.length; ti++) {
      tabsOut.push({ win: wi, tab: ti, title: tabs[ti].title(), url: tabs[ti].url() });
    }
  }
  const activeTab = wins[0].activeTab();
  JSON.stringify({ active_title: activeTab.title(), active_url: activeTab.url(), open_tabs: tabsOut });
}
```


## v1.0.0 后台静默排版与自绘 IM 最佳实践
- **中英文名称自适应与后台静默**：微信传 `"微信"` 或 `"WeChat"`、WPS 传 `"WPS Office"` 或 `"wps"` 均自动命中常规主进程且默认后台静默执行（不传 `force_foreground: true` 绝不跳窗抢焦点）。
- **WPS / Word 富文本一等公民直出**：需要撰写带标题、导读框、多级章节与对比表格的文稿并在 WPS 中打开时，直接调用 `write_workspace_file(rel_path="报告.docx", rich_doc={...}, open_with_app="WPS Office", open_in_background=True)`，一步后台静默成稿。
