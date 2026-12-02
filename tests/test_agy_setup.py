from __future__ import annotations

import json

import pytest

from kopitiam.cli import main
from kopitiam.wake import agy, agy_setup, hookfile

HERDR = {"Stop": [{"type": "command", "command": "herdr hook", "timeout": 5}]}
EXE = r"C:\Program Files\Kopitiam\kopitiam.exe"
OTHER_RULE = "command(regex:^git status$)"


def write_json(path, data, newline="\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline=newline)


@pytest.fixture
def agy_configs(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda program: EXE if program == "kopitiam" else None)
    monkeypatch.setattr(hookfile, "exe_path", lambda: EXE)
    write_json(agy_setup.mcp_path(), {"mcpServers": {"kopitiam": {"command": EXE}, "other": {}}})
    write_json(agy_setup.hooks_path(), {"herdr": HERDR}, newline="\r\n")
    write_json(agy.settings_path(), {"theme": "深色", "permissions": {"allow": [OTHER_RULE], "deny": ["write_file"]}})
    paths = [agy_setup.mcp_path(), agy_setup.hooks_path(), agy.settings_path()]
    return {path: path.read_bytes() for path in paths}


def test_preview_and_check_are_read_only(agy_configs, capsys):
    assert main(["setup", "agy", "--check"]) == 0
    assert "agy：需要安装" in capsys.readouterr().out
    assert main(["setup", "agy", "--print"]) == 0
    preview = capsys.readouterr().out
    assert "PreInvocation" in preview and "hook agy-stop" in preview and agy.RELAY_PERMISSION in preview
    assert "herdr" not in preview and "深色" not in preview
    assert {p: p.read_bytes() for p in agy_configs} == agy_configs
    assert not list(agy.config_root().rglob("*.bak"))


def test_batch_setup_and_remove_preserve_unrelated_agy_settings(agy_configs, capsys):
    assert main(["setup"]) == 0
    output = capsys.readouterr().out
    assert output.index(agy.RELAY_PERMISSION) < output.index("agy：已安装")
    assert "重开 agy 后生效" in output
    hooks, settings = agy_setup.hooks_path(), agy.settings_path()
    assert hookfile.read_object(hooks) == {"herdr": HERDR, "kopitiam": agy_setup.hook_group(EXE)}
    assert hookfile.read_object(settings) == {"theme": "深色", "permissions": {
        "allow": [OTHER_RULE, agy.RELAY_PERMISSION], "deny": ["write_file"],
    }}
    assert b"\r\n" not in settings.read_bytes()
    assert b"\r\n" in hooks.read_bytes()
    assert b"\n" not in hooks.read_bytes().replace(b"\r\n", b"")
    for p in (hooks, settings):
        assert p.with_suffix(".json.bak").read_bytes() == agy_configs[p]
    assert agy_setup.mcp_path().read_bytes() == agy_configs[agy_setup.mcp_path()]

    snapshots = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in agy.config_root().rglob("*") if p.is_file()}
    assert main(["setup", "agy"]) == 0
    assert "agy：已是最新" in capsys.readouterr().out
    assert {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in snapshots} == snapshots

    agy_setup.mcp_path().unlink()  # 已断开 MCP 也可以移除
    assert main(["setup", "--remove"]) == 0
    assert "agy：已删除" in capsys.readouterr().out
    for p in (hooks, settings):
        assert p.read_bytes() == agy_configs[p]
        assert p.with_suffix(".json.bak").read_bytes() == snapshots[p][1]


def test_agy_setup_skips_disconnected_and_reports_missing_path(agy_configs, monkeypatch, capsys):
    monkeypatch.setattr("shutil.which", lambda _: None)
    assert main(["setup", "agy"]) == 1
    assert "找不到 PATH 里的 kopitiam" in capsys.readouterr().out
    assert {p: p.read_bytes() for p in agy_configs} == agy_configs
    write_json(agy_setup.mcp_path(), {"mcpServers": {"other": {}}})
    assert main(["setup", "agy"]) == 0
    assert "没接 kopitiam，跳过" in capsys.readouterr().out
    assert not list(agy.config_root().rglob("*.bak"))
