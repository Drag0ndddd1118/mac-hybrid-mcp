import io, json, time, zipfile
from unittest.mock import MagicMock, patch
from mac_hybrid_mcp.macos.ax import (
    MacAXInspector, get_internal_excluded_pids, is_custom_drawn_hid_app,
    is_stage_manager_parked_bounds, register_internal_excluded_pid,
    score_primary_window_candidate, unregister_internal_excluded_pid,
)
from mac_hybrid_mcp.macos.hud import build_hud_payload, compute_window_control_bar_rect, HudVisualState
from mac_hybrid_mcp.macos.vision import MacVisionEngine, build_structured_ocr_layout
from mac_hybrid_mcp.files import _render_docx_bytes, parse_markdown_to_rich_doc
from mac_hybrid_mcp.browser import EgoBrowserBackend, ManagedTabRegistry, SafariJXABackend, build_dom_snapshot_js
from mac_hybrid_mcp.server import RuntimeContainer
from mac_hybrid_mcp.presence import PresenceCoordinator
from mac_hybrid_mcp.security import SecurityGateway

def test_wechat_blank_700x640_skipped_and_stage_manager_320_threshold():
    disp = [(0.0, 0.0, 1470.0, 956.0)]
    assert is_stage_manager_parked_bounds((120.0, 200.0, 240.0, 240.0), disp) is True
    assert is_stage_manager_parked_bounds((220.0, 100.0, 920.0, 680.0), disp) is False
    blank_aux = {'window_id': 29815, 'app': '微信', 'title': '', 'width': 700, 'height': 640, 'onscreen': False, 'stage_manager_parked': True}
    real_parked = {'window_id': 29812, 'app': '微信', 'title': '微信', 'width': 107, 'height': 115, 'onscreen': False, 'stage_manager_parked': True}
    aliases = {'wechat', '微信'}
    assert score_primary_window_candidate(real_parked, aliases) > score_primary_window_candidate(blank_aux, aliases)

def test_hud_worker_pid_exclusion_and_outer_edge_control_bar():
    register_internal_excluded_pid(999991)
    try:
        assert 999991 in get_internal_excluded_pids()
    finally:
        unregister_internal_excluded_pid(999991)
    bx, by, bw, bh = compute_window_control_bar_rect((300.0, 200.0, 800.0, 600.0), (0.0, 60.0, 1470.0, 860.0))
    assert bh == 58.0 and by + bh + 10 == 200.0
    bx2, by2, _, _ = compute_window_control_bar_rect((300.0, 70.0, 800.0, 700.0), (0.0, 60.0, 1470.0, 860.0))
    assert by2 == 70.0 + 700.0 + 10.0
    p = build_hud_payload(HudVisualState.BACKGROUND, locked_windows=[{'window_id': 42, 'app': 'Chrome', 'in_page_shield': True}])
    assert p['locked_windows'][0]['in_page_shield'] is True

def test_custom_drawn_app_detection_and_double_offset_guard():
    assert is_custom_drawn_hid_app('WeChat') is True
    assert is_custom_drawn_hid_app('微信') is True
    assert is_custom_drawn_hid_app('企业微信') is True
    assert is_custom_drawn_hid_app('WPS Office') is True
    assert is_custom_drawn_hid_app('Safari') is False
    lines = build_structured_ocr_layout([{'text': '搜索', 'center_x': 448.0, 'center_y': 158.0}])
    assert '@(x=448,y=158)' in lines[0]
    pres = PresenceCoordinator(idle_threshold_sec=12.0)
    sec = SecurityGateway()
    vis = MacVisionEngine(pres, sec, MacAXInspector(pres, sec))
    vis._snapshot_ring['snap_0099'] = {
        'snapshot_id': 'snap_0099', 'session_id': 'local', 'window_id': 101,
        'capture_origin': (385, 130), 'image_size': (700, 640),
        'transform': (385, 130, 1.0), 'logical_bounds': (385, 130, 700, 640),
        'marks': {}, 'ts': time.monotonic(),
    }
    vis._session_last_snapshot['local'] = 'snap_0099'
    gx, gy = vis.map_screenshot_pixel_to_logical(850, 200, snapshot_id='snap_0099', session_id='local')
    assert (gx, gy) == (850.0, 200.0)
    lx, ly = vis.map_screenshot_pixel_to_logical(63, 28, snapshot_id='snap_0099', session_id='local')
    assert (lx, ly) == (448.0, 158.0)
    grounding = RuntimeContainer._extract_screenshot_grounding_summary({
        'snapshot_id': 'snap_0099', 'ocr_count': 3, 'ocr_layout_lines': lines,
        'global_offset_x': 385, 'global_offset_y': 130,
    })
    assert grounding['ocr_layout_lines'] == lines and grounding['global_offset_x'] == 385

def test_native_docx_structured_and_markdown_generation():
    md = chr(10).join([
        '# 2026 智能桌面协同架构报告',
        '> 核心结论：原生 OpenXML 直出彻底告别 WPS 兼容模式。',
        '## 一、压测对比数据',
        '正文段落支持东亚中文字体绑定与标准公文行距。',
        '- 零抢占焦点后台运行',
        '| 模块 | 旧版表现 | v2.0 表现 |',
        '| --- | --- | --- |',
        '| 文档输出 | HTML 兼容模式 | 原生 OpenXML .docx |',
    ])
    parsed = parse_markdown_to_rich_doc(md)
    assert parsed['title'] == '2026 智能桌面协同架构报告'
    assert '原生 OpenXML' in parsed['callout']
    assert parsed['sections'][0]['table']['headers'] == ['模块', '旧版表现', 'v2.0 表现']
    raw_docx = _render_docx_bytes(content=md)
    assert raw_docx[:2] == b'PK'
    with zipfile.ZipFile(io.BytesIO(raw_docx), 'r') as zf:
        doc_xml = zf.read('word/document.xml').decode('utf-8')
    assert 'eastAsia' in doc_xml and '1E3A8A' in doc_xml and '原生 OpenXML .docx' in doc_xml

def test_safari_inpage_navigation_no_unbind_and_popup_autofollow():
    reg = ManagedTabRegistry()
    saf = SafariJXABackend(tab_registry=reg)
    saf._bound_tabs['s1:default'] = {'win_id': 10, 'tab_index': 0, 'url': 'https://www.bing.com/', 'ai_managed': True}
    reg.register_ai_tab('safari', 's1:default', 's1', native_identity='10:0')
    calls = []
    def fake_exec_jxa(wrapper: str):
        calls.append(wrapper)
        if 'else if (true)' not in wrapper:
            return {
                'ok': True, 'result': {'found': True, 'mayPopup': True}, 'url': 'https://www.bing.com/search?q=mcp',
                'updated_binding': {'win_id': 10, 'tab_index': 0, 'url': 'https://www.bing.com/search?q=mcp', 'title': 'mcp'},
                'spawned_tab': {'win_id': 10, 'win_index': 0, 'tab_index': 1, 'title': 'MCP', 'url': 'https://modelcontextprotocol.io/'},
            }
        return {'ok': True, 'closed': True}
    def _unused_old_fake(wrapper: str):
        calls.append(wrapper)
        if 'allTabs.push' in wrapper:
            if len(calls) >= 3:
                return {
                    'ok': True, 'result': {'found': True}, 'url': 'https://www.bing.com/search?q=mcp',
                    'updated_binding': {'win_id': 10, 'tab_index': 0, 'url': 'https://www.bing.com/search?q=mcp', 'title': 'mcp'},
                    'open_tabs': [
                        {'index': 0, 'win_id': 10, 'win_index': 0, 'tab_index': 0, 'title': 'mcp', 'url': 'https://www.bing.com/search?q=mcp'},
                        {'index': 1, 'win_id': 10, 'win_index': 0, 'tab_index': 1, 'title': 'MCP', 'url': 'https://modelcontextprotocol.io/'},
                    ],
                }
            return {
                'ok': True, 'result': {'found': True}, 'url': 'https://www.bing.com/search?q=mcp',
                'updated_binding': {'win_id': 10, 'tab_index': 0, 'url': 'https://www.bing.com/search?q=mcp', 'title': 'mcp'},
                'open_tabs': [{'index': 0, 'win_id': 10, 'win_index': 0, 'tab_index': 0, 'title': 'mcp', 'url': 'https://www.bing.com/search?q=mcp'}],
            }
        return {'ok': True}
    saf._exec_jxa = fake_exec_jxa
    res = saf.execute_action({'type': 'click', 'ref': '@1'}, tab_id='s1:default', session_id='s1')
    assert res['ok'] is True and res.get('followed_new_tab') is True
    assert saf._bound_tabs['s1:default']['tab_index'] == 1
    clean_res = saf.execute_action({'type': 'cleanup_ai_tabs', 'scope': 'session'}, tab_id='s1:default', session_id='s1')
    assert clean_res['closed_ai_tabs'] == 2

def test_ego_backend_unified_json_from_stderr_and_action_execution():
    ego = EgoBrowserBackend('/usr/local/bin/ego-browser')
    sample_snap = {
        'backend': 'ego', 'tab_id': 's1:default', 'space_id': 7, 'page_label': 'p1',
        'url': 'https://www.bing.com/', 'title': 'Bing',
        'elements': [{'ref': '@1', 'tag': 'input', 'label': '搜索'}],
        'open_tabs': [{'index': 0, 'label': 'p1', 'title': 'Bing', 'url': 'https://www.bing.com/', 'active': True, 'ai_managed': True}],
    }
    stderr_blob = '[ego] log' + chr(10) + EgoBrowserBackend._JSON_START + json.dumps(sample_snap) + EgoBrowserBackend._JSON_END + chr(10)
    with patch('subprocess.run') as m_run:
        m_run.return_value = MagicMock(returncode=0, stdout='', stderr=stderr_blob)
        out = ego.snapshot(tab_id='s1:default', session_id='s1')
        assert out['backend'] == 'ego' and out['url'] == 'https://www.bing.com/'
        assert ego._slot_bindings['s1:default'] == {'space': 7, 'label': 'p1'}
        act_payload = {'ok': True, 'type': 'goto', 'url': 'https://www.bing.com/', 'title': 'Bing', 'space_id': 7, 'page_label': 'p1'}
        act_blob = f'{EgoBrowserBackend._JSON_START}{json.dumps(act_payload)}{EgoBrowserBackend._JSON_END}'
        m_run.return_value = MagicMock(returncode=0, stdout='', stderr=act_blob)
        ares = ego.execute_action({'type': 'goto', 'url': 'https://www.bing.com/'}, tab_id='s1:default', session_id='s1')
        assert ares['ok'] is True and ares['url'] == 'https://www.bing.com/'

def test_dom_snapshot_js_ignores_inpage_egolite_shield():
    js = build_dom_snapshot_js('data-mcp-ref-test')
    assert '__mcp_egolite_overlay__' in js and 'data-mcp-shield-ignore' in js


def test_stage_manager_slide_in_settle_and_electron_bundle_detection(tmp_path):
    from mac_hybrid_mcp.macos.ax import is_custom_drawn_bundle_path, wait_for_window_geometry_settled
    import numpy as np
    from mac_hybrid_mcp.macos.vision import compute_frame_signature_change_ratio

    app_bundle = tmp_path / "DemoElectron.app"
    (app_bundle / "Contents" / "Frameworks" / "Electron Framework.framework").mkdir(parents=True)
    assert is_custom_drawn_bundle_path(app_bundle) is True
    assert is_custom_drawn_hid_app("Cursor") is True

    # Simulate Stage Manager slide-in: frame 0 parked (-194), frame 1 sliding (90), frame 2 sliding (260), frame 3 settled (385), frame 4 settled (385)
    seq = iter([
        {"window_id": 1, "x": -194, "y": 514, "width": 107, "height": 115, "stage_manager_parked": True},
        {"window_id": 1, "x": 90, "y": 140, "width": 700, "height": 640, "stage_manager_parked": False},
        {"window_id": 1, "x": 260, "y": 132, "width": 700, "height": 640, "stage_manager_parked": False},
        {"window_id": 1, "x": 385, "y": 130, "width": 700, "height": 640, "stage_manager_parked": False},
        {"window_id": 1, "x": 385, "y": 130, "width": 700, "height": 640, "stage_manager_parked": False},
    ])
    settled = wait_for_window_geometry_settled(lambda: next(seq, None), sleep_fn=lambda _s: None)
    assert settled is not None and settled["x"] == 385 and settled["y"] == 130

    a = np.zeros((48, 48, 3), dtype=np.uint8)
    b = np.zeros((48, 48, 3), dtype=np.uint8)
    assert compute_frame_signature_change_ratio(a, b) == 0.0
    b[10:20, 10:20] = 200
    assert compute_frame_signature_change_ratio(a, b) > 0.04


def test_v238_ego_spa_modal_route_ref_sync_and_stale_attr_cleanup():
    """验证 v2.3.8：SPA 浮层路由切换后清理旧 data-mcp-ref、同步 Ego _ref_catalog、禁止误回退 Ego 原生 @ref 报 Unknown ref。"""
    from mac_hybrid_mcp.browser import match_rehydrated_element_ref

    snap_js = build_dom_snapshot_js("data-mcp-ref-s9")
    assert "removeAttribute(REF_ATTR)" in snap_js

    # 多个关闭按钮（背景卡片 + 顶层帖子浮层）时优先命中顶层浮层关闭按钮
    old_close = {"ref": "@18", "tag": "button", "role": "button", "label": "[图标: 关闭]"}
    fresh_modal_els = [
        {"ref": "@3", "tag": "button", "role": "button", "label": "[图标: 关闭]"},
        {"ref": "@42", "tag": "button", "role": "button", "label": "[图标: 关闭]"},
    ]
    assert match_rehydrated_element_ref(old_close, fresh_modal_els) == "42"

    ego = EgoBrowserBackend("/usr/local/bin/ego-browser")
    captured_scripts: list[str] = []

    def fake_run(script: str, timeout_sec: int = 90):
        captured_scripts.append(script)
        if len(captured_scripts) == 1:
            snap = {
                "title": "帖子详情浮层",
                "url": "https://example.com/explore/post123",
                "space_id": 7,
                "page_label": "p1",
                "elements": [
                    {"ref": "@18", "tag": "button", "role": "button", "label": "[图标: 关闭]"},
                ],
                "text_excerpt": "帖子正文",
            }
            return {"ok": True, "returncode": 0, "stdout": "", "stderr": "", "parsed": snap}
        act_res = {
            "ok": True,
            "type": "click",
            "url": "https://example.com/explore",
            "title": "发现页",
            "space_id": 7,
            "page_label": "p1",
            "rehydrated_recovered": True,
            "remapped_ref": "@42",
            "_fresh_elements": [
                {"ref": "@42", "tag": "button", "role": "button", "label": "[图标: 关闭]"},
            ],
        }
        return {"ok": True, "returncode": 0, "stdout": "", "stderr": "", "parsed": act_res}

    ego.run_script = fake_run  # type: ignore[method-assign]
    ego.snapshot(tab_id="s9:default", list_tabs=False, ref_attr="data-mcp-ref-s9", session_id="s9")
    assert "18" in ego._ref_catalog.get("s9:default", {})

    res = ego.execute_action({"type": "click", "ref": "@18"}, tab_id="s9:default", session_id="s9", ref_attr="data-mcp-ref-s9")
    assert res["ok"] is True
    assert res.get("rehydrated_recovered") is True
    assert res.get("remapped_ref") == "@42"
    assert "_fresh_elements" not in res
    assert "42" in ego._ref_catalog.get("s9:default", {})

    click_script = captured_scripts[1]
    assert "matchRehydratedJs" in click_script
    assert "deepDomAction" in click_script
    assert "page.click('@' + A.refNum" not in click_script
