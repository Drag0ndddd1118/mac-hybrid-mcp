"""Safari 与 Chrome 专属后台 AI 工作窗及蓝色标签组 JXA 构建纯函数。"""

from __future__ import annotations

import json

def build_safari_dedicated_new_tab_jxa(
    init_url: str,
    ai_workspace_win_id: int | None = None,
    dedicated_window: bool = True,
    wait_load: bool = False,
) -> str:
    """生成 Safari 清爽分窗 `new_tab` JXA 脚本：
    - 当 `dedicated_window=True` 时：绝不往用户正在阅读的最前端主窗口（`windows[0]`）塞新标签页！
    - 自动创建或复用独立的后台「AI 协作工作窗」（`ai_workspace_win_id`），并在建窗后立刻将用户原本的前台窗口恢复到 `index = 1`，保持用户视野零干扰。
    """
    return f"""
    const safari = Application('Safari');
    if (!safari.running()) safari.launch();
    const initUrl = {json.dumps(init_url)};
    const useDedicated = {json.dumps(bool(dedicated_window))};
    const knownAiWinId = {json.dumps(ai_workspace_win_id)};
    const winsBefore = safari.windows();
    const userFrontWin = winsBefore.length > 0 ? winsBefore[0] : null;
    const userFrontId = userFrontWin ? userFrontWin.id() : null;

    let targetWin = null;
    let createdNewAiWin = false;
    let nt = null;
    let ti = 0;

    if (!useDedicated) {{
      if (winsBefore.length === 0) safari.Document().make();
      targetWin = safari.windows[0];
      nt = safari.Tab({{url: initUrl}});
      targetWin.tabs.push(nt);
      ti = targetWin.tabs.length - 1;
    }} else {{
      if (knownAiWinId !== null) {{
        targetWin = winsBefore.find(w => w.id() === knownAiWinId) || null;
      }}
      if (targetWin) {{
        nt = safari.Tab({{url: initUrl}});
        targetWin.tabs.push(nt);
        ti = targetWin.tabs.length - 1;
      }} else {{
        const doc = safari.Document({{url: initUrl}});
        safari.documents.push(doc);
        createdNewAiWin = true;
        const winsAfter = safari.windows();
        targetWin = winsAfter.find(w => w.id() !== userFrontId) || winsAfter[0];
        try {{
          targetWin.bounds = {{x: 72, y: 72, width: 1180, height: 820}};
        }} catch (e) {{}}
        if (userFrontWin && userFrontId !== null && targetWin.id() !== userFrontId) {{
          try {{ userFrontWin.index = 1; }} catch (e) {{}}
        }}
        const wTabs = targetWin.tabs();
        ti = Math.max(0, wTabs.length - 1);
        nt = wTabs[ti];
      }}
    }}

    if ({json.dumps(bool(wait_load))} && nt) {{
      for (let step = 0; step < 25; step++) {{
        delay(0.12);
        try {{
          if (safari.doJavaScript('document.readyState', {{in: nt}}) !== 'loading') break;
        }} catch (e) {{}}
      }}
    }}

    let winIdx = 0;
    const finalWins = safari.windows();
    for (let i = 0; i < finalWins.length; i++) {{
      if (finalWins[i].id() === targetWin.id()) {{ winIdx = i; break; }}
    }}
    JSON.stringify({{
      ok: true,
      win_id: targetWin.id(),
      ai_workspace_win_id: useDedicated ? targetWin.id() : null,
      created_dedicated_window: createdNewAiWin,
      win_index: winIdx,
      tab_index: ti,
      url: nt ? nt.url() : initUrl,
      title: nt ? nt.name() : ''
    }});
    """


def build_chrome_ai_tab_group_jxa(target_url: str, group_title: str = "AI 协作") -> str:
    """在 macOS Chrome 中将 AI 打开的标签页归拢至独立后台窗口（免污染用户当前主窗口），供 JXA 或 CDP 辅助整理使用。"""
    return f"""
    const chrome = Application('Google Chrome');
    if (!chrome.running()) {{
      JSON.stringify({{ok: false, reason: 'not_running'}});
    }} else {{
      const wins = chrome.windows();
      const userWin = wins.length > 0 ? wins[0] : null;
      const nw = chrome.Window().make();
      nw.activeTab.url = {json.dumps(target_url)};
      try {{ nw.bounds = {{x: 80, y: 80, width: 1200, height: 840}}; }} catch (e) {{}}
      if (userWin) {{
        try {{ userWin.index = 1; }} catch (e) {{}}
      }}
      JSON.stringify({{ok: true, ai_window_id: nw.id(), group: {json.dumps(group_title)}}});
    }}
    """
