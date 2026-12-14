"""Exercise display-only translations without touching the user's preferences."""
from unittest.mock import Mock, patch

import pytest

from mac_hybrid_mcp import control_strings as strings
from mac_hybrid_mcp.macos.engine import MacGUIEngine


@pytest.mark.parametrize("language,take,resume,stop", [
    ("en", "Take over", "Resume AI", "Stop task"),
    ("zh", "接管", "交还给 AI", "终止任务"),
])
def test_dock_labels_are_shared(language, take, resume, stop):
    ui = strings.web_labels(language)
    assert (ui["take"], ui["resume"], ui["stop"]) == (take, resume, stop)
    assert strings.label("Example 你好", language) == "Example 你好"
    assert ui["active"] == strings.label("Agent 正在控制", language)


def test_dock_english_status():
    assert strings.label("Agent 正在控制 · 3 路", "en") == "Agent in control · 3"
    assert strings.label("点击 · Inbox", "en") == "Click · Inbox"
    assert strings.label("已交还控制", "en") == "Control returned"
    assert strings.label("已终止任务", "en") == "Task stopped"


def test_dock_language_preference():
    cf = Mock()
    with patch.dict("sys.modules", CoreFoundation=cf), patch("sys.platform", "darwin"):
        cf.CFPreferencesCopyAppValue.return_value = None
        cf.CFLocaleCopyPreferredLanguages.return_value = ["zh-Hans-CN"]
        assert strings.language() == "zh"
        cf.CFPreferencesCopyAppValue.return_value = "en"
        assert strings.language() == "en"
        strings.set_preference("auto")
        cf.CFPreferencesSetAppValue.assert_called_once_with(strings._KEY, None, strings._DOMAIN)
        with pytest.raises(ValueError):
            strings.set_preference("invalid")


def test_dock_english_dialog():
    with patch("sys.platform", "darwin"), patch.object(strings, "language", return_value="en"), patch(
        "mac_hybrid_mcp.macos.engine.subprocess.run", return_value=Mock(returncode=0, stdout="button returned:Continue")
    ) as run:
        assert MacGUIEngine.request_user_handoff_dialog("请完成验证")["approved"]
        assert 'buttons {"Cancel", "Continue"}' in run.call_args.args[0][-1]


def test_login_page_bilingual_and_language_resolution():
    from mac_hybrid_mcp import auth as auth_mod

    assert auth_mod.resolve_login_language("en", "zh-CN,zh;q=0.9") == "en"
    assert auth_mod.resolve_login_language("zh", "en-US,en;q=0.9") == "zh"
    assert auth_mod.resolve_login_language(None, "en-US,en;q=0.9") == "en"
    assert auth_mod.resolve_login_language(None, "zh-CN,zh;q=0.9,en;q=0.8") == "zh"

    en_html = auth_mod.render_login_page(
        "req_en_1",
        require_pin=True,
        client_label="Google Gemini",
        callback_host="gemini.google.com",
        host_label="MacBookPro",
        lang="en",
    )
    assert '<html lang="en">' in en_html
    assert "Authorize Connection" in en_html
    assert "Google Gemini wants to connect to MacBookPro" in en_html
    assert "Callback · gemini.google.com" in en_html
    assert "6-digit pairing code" in en_html

    zh_html = auth_mod.render_login_page(
        "req_zh_1",
        client_label="Google Gemini",
        callback_host="gemini.google.com",
        host_label="MacBookPro",
        lang="zh",
    )
    assert '<html lang="zh-CN">' in zh_html
    assert "Google Gemini 请求连接 MacBookPro" in zh_html
    assert "回调域 · gemini.google.com" in zh_html


def test_screen_pin_notification_english():
    from mac_hybrid_mcp import auth as auth_mod

    with patch("sys.platform", "darwin"), patch.object(strings, "language", return_value="en"), patch(
        "mac_hybrid_mcp.auth.subprocess.Popen"
    ) as popen:
        auth_mod.MultiClientOAuthProvider._notify_screen_pin("123456", "Claude")
        cmd = popen.call_args.args[0]
        assert "Pairing code: 123456" in cmd[-1]
        assert "mac-hybrid-mcp Authorization" in cmd[-1]


def test_cli_bilingual_doctor_and_english_help(capsys, tmp_path):
    from mac_hybrid_mcp import __version__, cli

    assert __version__ == "1.2.1"
    help_text = cli.build_parser().format_help()
    assert "Remote MCP server for macOS" in help_text

    with patch.object(strings, "language", return_value="en"), patch.object(
        cli, "_check_macos_permissions", return_value={"accessibility": True, "screen_recording": True}
    ), patch.object(cli, "diagnose_network", return_value=Mock(system_https_proxy="", env_proxy_present=False, utun_interfaces=[], recommendations=[])):
        cli.cmd_doctor(cli.build_parser().parse_args(["doctor", "--state-dir", str(tmp_path)]))
        out_en = capsys.readouterr().out
        assert "Environment & Network Doctor" in out_en

    with patch.object(strings, "language", return_value="zh"), patch.object(
        cli, "_check_macos_permissions", return_value={"accessibility": True, "screen_recording": True}
    ), patch.object(cli, "diagnose_network", return_value=Mock(system_https_proxy="", env_proxy_present=False, utun_interfaces=[], recommendations=[])):
        cli.cmd_doctor(cli.build_parser().parse_args(["doctor", "--state-dir", str(tmp_path)]))
        out_zh = capsys.readouterr().out
        assert "全栈环境与网络自检" in out_zh
