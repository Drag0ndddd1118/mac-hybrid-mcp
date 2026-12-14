---
skill: keynote
app: Keynote
keywords: [keynote, 讲演, 幻灯片, presentation, slides, ppt]
summary: 通过 JXA 后台批量创建 Keynote 幻灯片、填充母版标题正文与演讲者注释，并一键静默导出 PDF 或 PPTX
---
# Apple Keynote 高速后台操控指南

**核心原则**：Keynote 的画布元素在无障碍树中嵌套较深，切勿用鼠标拖拽文本框。直接通过 `pro_app_bridge(operation="run_script")` 运行 JXA 操作 `document.slides`，1 秒内即可在后台生成整套多页演示文稿。

## 1. 读取当前演示文稿大纲与母版列表

```javascript
const kn = Application("Keynote");
const doc = kn.documents.length > 0 ? kn.documents[0] : kn.Document().make();
const masters = doc.masterSlides().map(m => m.name());
const outline = doc.slides().map((s, idx) => ({
  index: idx + 1,
  title: s.defaultTitleItem() ? s.defaultTitleItem.objectText() : "",
  body: s.defaultBodyItem() ? s.defaultBodyItem.objectText() : "",
  skipped: s.skipped()
}));
JSON.stringify({ name: doc.name(), masters, slide_count: outline.length, outline });
```

## 2. 批量新增幻灯片并写入标题、正文与演讲者备注

```javascript
const kn = Application("Keynote");
const doc = kn.documents.length > 0 ? kn.documents[0] : kn.Document().make();
const layout = doc.masterSlides().find(m => /Title & Bullets|标题与项目符号/i.test(m.name())) || doc.masterSlides[1];

const pages = [
  { title: "核心架构演进", body: "双模传输协议\n人机共存后台静默执行\n端侧 Vision 离线 OCR", notes: "重点强调零抢鼠标特性。" },
  { title: "性能对比", body: "纯内存 WebP 截屏提速 10 倍\nDirty-Rect 帧差节省 80% 视觉 Token", notes: "展示实测延迟数据。" }
];

for (const p of pages) {
  const slide = kn.Slide({ baseSlide: layout });
  doc.slides.push(slide);
  if (slide.defaultTitleItem()) slide.defaultTitleItem.objectText = p.title;
  if (slide.defaultBodyItem()) slide.defaultBodyItem.objectText = p.body;
  slide.presenterNotes = p.notes;
}
JSON.stringify({ ok: true, total_slides: doc.slides.length });
```

## 3. 后台一键导出 PDF

```javascript
const kn = Application("Keynote");
const doc = kn.documents[0];
const outPath = Path("/Users/Shared/deck_export.pdf"); // 请替换为 MCP_Workspace 沙盒内的绝对路径
kn.export(doc, { to: outPath, as: "PDF" });
JSON.stringify({ exported: outPath.toString() });
```
