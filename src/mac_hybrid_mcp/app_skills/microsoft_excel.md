---
skill: microsoft_excel
app: Microsoft Excel
keywords: [excel, xlsx, spreadsheet, 表格, 透视表, office]
summary: 通过后台 JXA 毫秒级批量读写 Excel 单元格矩阵、注入公式与导出 PDF（比模拟鼠标点选快 50 倍且完全不抢焦点）
---
# Microsoft Excel 高速后台操控指南

**核心原则**：不要用截图或鼠标去逐格点击 Excel 界面！Excel for Mac 拥有完整的原生 JXA（Apple Events）对象模型，千行数据批量读写与公式重算只需 **30–80ms**，且全程在后台静默完成。

## 1. 批量读取活动工作表已用区域（二维数组一次返回）

```javascript
const excel = Application("Microsoft Excel");
if (!excel.running() || excel.workbooks.length === 0) {
  JSON.stringify({ error: "Excel 未打开任何工作簿" });
} else {
  const sheet = excel.activeSheet;
  const used = sheet.usedRange;
  const values = used.value(); // 二维数组 [[row1_col1, ...], ...]
  JSON.stringify({
    workbook: excel.activeWorkbook.name(),
    sheet: sheet.name(),
    rows: values ? values.length : 0,
    preview: (values || []).slice(0, 30)
  });
}
```

## 2. 批量写入二维矩阵与公式（严禁在循环中逐格赋值）

将整块二维数组一次性赋给 `range.value` 或 `range.formula` 是最快方式：

```javascript
const excel = Application("Microsoft Excel");
const wb = excel.workbooks.length > 0 ? excel.activeWorkbook : excel.make({ new: "workbook" });
const ws = wb.activeSheet;

// 一次 IPC 写入 4 行 x 3 列
ws.ranges["A1:C4"].value = [
  ["项目", "Q1 营收", "Q2 营收"],
  ["产品 A", 125000, 148000],
  ["产品 B", 89000, 102000],
  ["合计", "=SUM(B2:B3)", "=SUM(C2:C3)"]
];
ws.ranges["A1:C1"].fontObject.bold = true;
ws.columns["A:C"].autofit();
JSON.stringify({ ok: true, savedName: wb.name() });
```

## 3. 深层 UI 功能（数据透视表、条件格式、冻结窗格）

若某个 UI 向导在脚本里较繁琐，直接用 `trigger_app_menu` 后台 5ms 穿透顶栏菜单：
- 冻结首行：`trigger_app_menu(app_name="Microsoft Excel", menu_path=["窗口", "冻结首行"])`（英文版为 `["Window", "Freeze Top Row"]`）
- 删除重复项：`trigger_app_menu(app_name="Microsoft Excel", menu_path=["数据", "删除重复项"])`
