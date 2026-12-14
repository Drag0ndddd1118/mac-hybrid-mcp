---
skill: your_app_id
app: 目标软件名称（如 Capture One）
keywords: [关键词1, 关键词2, 别名]
summary: 一句话说明操控该软件的最快通道（例如通过 JXA 批量导出或通过菜单路径直达核心功能）
---
# 软件名称 高速操控指南（社区贡献模板）

欢迎向 `app_skills/` 目录提交 PR 扩展新软件经验包！无需修改任何 Python 核心代码，保存为 `<skill_id>.md` 即可被 `pro_app_bridge(operation="list_skills")` 自动发现（平时占 0 上下文 Token，仅在用户提及该软件时按需读取）。

## 1. 最快操控通道说明

- 是否支持原生 JXA / AppleScript（可用 `pro_app_bridge(operation="inspect_sdef", app_name="...")` 验证）？
- 哪些操作应该走 JXA 对象模型，哪些走 `trigger_app_menu` 菜单栏穿透？

## 2. 常用 JXA 代码模板（禁止使用 doShellScript）

```javascript
const app = Application("Target App");
// 示例：读取当前打开文档状态并返回 JSON 字符串
JSON.stringify({ running: app.running() });
```

## 3. 高频顶栏菜单路径与快捷键速查

- 导出：`["文件", "导出"]`
