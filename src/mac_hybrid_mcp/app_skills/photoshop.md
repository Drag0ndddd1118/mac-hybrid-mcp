---
skill: photoshop
app: Adobe Photoshop
keywords: [photoshop, ps, adobe, 修图, 图层, 抠图, psd]
summary: 通过 JXA 桥接 Photoshop 内置 ExtendScript (doJavascript) 后台毫秒级操作图层、替换文字与批量无损导出，或用菜单树触发滤镜
---
# Adobe Photoshop 高速操控指南

**核心原则**：Photoshop 左侧工具栏与图层面板包含大量自绘小图标，千万不要靠截图去猜画笔或图层眼睛坐标！最快路径有两条：
1. **后台 `doJavascript` 直通 PS 内部 DOM**（可批量改文字图层、裁切画布、调整透明度、静默导出 PNG/WebP/JPG，无需切到前台）；
2. **`trigger_app_menu` 穿透顶栏菜单**（5ms 直接触发任意滤镜、自动色调或动作面板功能）。

## 1. JXA 桥接 Photoshop 内部 ExtendScript（自动适配各年份版本）

使用 Bundle ID `com.adobe.Photoshop` 可通吃 Photoshop 2024 / 2025 / 2026 等所有版本，无需写死年份名称：

```javascript
const ps = Application.byId("com.adobe.Photoshop");
const jsx = `
  (function() {
    if (app.documents.length === 0) return '{"error":"未打开任何 PSD/图片文档"}';
    var doc = app.activeDocument;
    var layers = [];
    for (var i = 0; i < Math.min(doc.layers.length, 40); i++) {
      var ly = doc.layers[i];
      layers.push(ly.name + " [" + ly.typename + ", visible=" + ly.visible + "]");
    }
    return '{"name":"' + doc.name + '","width":' + doc.width.as("px") + ',"height":' + doc.height.as("px") + ',"layers":["' + layers.join('","') + '"]}';
  })();
`;
ps.doJavascript(jsx);
```

## 2. 批量替换海报/电商模版中的文字图层并静默导出 PNG

```javascript
const ps = Application.byId("com.adobe.Photoshop");
const outFile = "/path/to/MCP_Workspace/banner_out.png"; // 替换为实际 workspace 路径
const jsx = `
  (function() {
    var doc = app.activeDocument;
    for (var i = 0; i < doc.artLayers.length; i++) {
      var layer = doc.artLayers[i];
      if (layer.kind === LayerKind.TEXT && layer.name === "主标题") {
        layer.textItem.contents = "限时春季新品发布";
      }
    }
    var opts = new ExportOptionsSaveForWeb();
    opts.format = SaveDocumentType.PNG;
    opts.PNG8 = false;
    doc.exportDocument(new File(${JSON.stringify(outFile)}), ExportType.SAVEFORWEB, opts);
    return "OK";
  })();
`;
ps.doJavascript(jsx);
```

## 3. 用菜单穿透一键触发滤镜或自动调色

先调用 `trigger_app_menu(app_name="Adobe Photoshop")` 查看当前语言版本的顶栏菜单结构，再按路径直调：
- 自动色调：`trigger_app_menu(app_name="Adobe Photoshop", menu_path=["图像", "自动色调"])`
- 液化 / 高斯模糊：`trigger_app_menu(app_name="Adobe Photoshop", menu_path=["滤镜", "模糊", "高斯模糊"])`（无需手写末尾省略号 `…`，引擎会自动模糊匹配）
