---
skill: jianying_pro
app: 剪映专业版 / JianyingPro / CapCut
keywords: [剪映, 剪映专业版, jianying, jianyingpro, capcut, draft_content, root_meta_info, 多轨剪辑, 字幕]
summary: 剪映专业版（Qt 自绘无 sdef）非破坏性草稿工程 JSON 直写 + 原生跨目录素材落盘 + 自动冷启动 GUI 交接混合工作流
---
# 剪映专业版（JianyingPro）工程协议 + GUI 混合精剪规范

剪映专业版基于自绘渲染引擎，时间线画布不暴露 macOS 无障碍（AX）控件，也不提供 `.sdef` 脚本字典。处理多镜头粗剪/精剪、音效对齐、闪避关键帧与双语字幕时，**严禁纯靠鼠标拖拽几十段素材或用 Finder JXA 搬运文件**，应采用「原生文件接口直写草稿工程 + 拉起 GUI 可视化交接」两阶段范式：

## 1. 本地草稿目录结构（直连 `root="movies"`，零 Finder JXA）

- 草稿根目录（通过 `read_or_browse_path(root="movies", rel_path="JianyingPro/User Data/Projects/com.lveditor.draft")` 直接读写）：
  - `root_meta_info.json`：草稿箱总索引（记录 `all_draft_store` 卡片元数据与 `tm_draft_modified` 微秒级时间戳）。
  - `<草稿目录名>/draft_content.json`（及部分版本的 `draft_info.json`）：完整多轨时间线、素材库、关键帧与字幕树（时间单位统一为**微秒**，`1 秒 = 1_000_000`）。
  - `<草稿目录名>/draft_meta_info.json`：单草稿封面与导入素材引用。
- **跨目录素材落盘与模板克隆**：
  - 二进制音效/遮幅/封面直接用 `write_workspace_file(root="movies", rel_path="JianyingPro/.../assets/sfx.m4a", base64_content="...", overwrite=True)` 一步落盘。
  - 克隆已有草稿目录或搬运大体积视频直接用 `write_workspace_file(root="movies", rel_path="JianyingPro/.../<新草稿>", copy_from_root="drive", copy_from_rel_path="...", overwrite=True, backup_existing=True)`，底层由 Python `shutil` 毫秒级执行并自动生成 `.bak` 备份，彻底规避 Finder JXA `-1728` 错误。

## 2. 非破坏性写入与防静音必查坑点

1. **防覆盖冲突**：若剪映当前正打开目标草稿进入编辑页，内存态退出时会回写覆盖磁盘 JSON。修改前应**优先新建独立草稿目录**并注入 `root_meta_info.json`（开启 `backup_existing=True` 自动保留 `root_meta_info.json.bak`），或先确认剪映处于首页草稿箱。
2. **音频/原声意外静音三大坑**：
   - **轨道静音位**：每条音频或含原声视频轨道必须满足 `track["attribute"] = 0`（若 bit 0 为 `1` 则整轨静音）且 `track["flag"] = 0`。
   - **片段音量与静音标记**：`segment["volume"] = 1.0`（闪避区间通过 `common_keyframes` 控制），视频素材 `material["has_audio"] = True`，且工程配置 `config["video_mute"] = False`。
   - **`extra_material_refs` 引用完整性**：每个 `segment` 的 `extra_material_refs` 必须包含其绑定的 `speeds`、`sound_channel_mappings`、`Read/vocal` 节点 ID，漏挂会导致剪映打开后波形正常但无声。

## 3. 冷启动唤起 + 台前调度（Stage Manager）保留前台交接

工程 JSON 与素材全部校验落盘后，单次调用即可冷启动剪映、关闭可能弹出的会员弹窗、点开新草稿并**将剪映留在前台交给用户审片**（切勿默认切回原窗口）：

```json
{
  "actions": [
    {"type": "activate", "app_name": "剪映专业版", "launch_if_needed": true, "force_foreground": true},
    {"type": "sleep", "ms": 1200},
    {"type": "click_text", "text": "关闭", "if_exists": true},
    {"type": "sleep", "ms": 500},
    {"type": "click_text", "text": "目标草稿名称", "if_exists": true}
  ],
  "release_control": true,
  "keep_target_frontmost": true
}
```
