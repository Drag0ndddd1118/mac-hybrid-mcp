---
skill: finder_and_shortcuts
app: Finder / Shortcuts
keywords: [finder, 访达, shortcuts, 快捷指令, 选中文件, 工作流]
summary: 零截图直接读取用户在 Finder 当前选中的文件列表，或后台静默调用用户 Mac 上已有的 Apple 快捷指令
---
# Finder（访达）与 Apple 快捷指令高速桥接指南

## 1. 瞬间获取用户在 Finder 当前高亮选中的文件路径（无需截图）

当用户说“帮我处理一下我刚在访达里选中的这几个文件”时，直接运行 4 行 JXA：

```javascript
const finder = Application("Finder");
const sel = finder.selection();
const paths = sel.map(item => Path(item.url().replace(/^file:\/\//, "")).toString());
JSON.stringify({ count: paths.length, selected_paths: paths.map(decodeURIComponent) });
```

## 2. 列出并后台调用 macOS「快捷指令（Shortcuts）」

可通过 `Shortcuts Events` 无界面直接触发用户配置好的系统自动化快捷指令：

```javascript
const se = Application("Shortcuts Events");
const names = se.shortcuts().map(s => s.name());
// 运行指定快捷指令并传入文本输入：
// const output = se.shortcuts.byName("图片压缩归档").run({ withInput: "/path/to/image.png" });
JSON.stringify({ shortcut_count: names.length, available: names.slice(0, 50) });
```
