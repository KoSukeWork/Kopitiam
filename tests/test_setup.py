import json
from pathlib import Path

import pytest

from kopitiam.cli import main
from kopitiam.wake import claude, codex, dsh, hookfile, notify, pi

EXE = str(Path("tools with spaces") / "kopitiam.exe")
LABELS = ["Claude Code", "Codex", "pi", "dsh"]
DSH_MCP = "- insert:\n    - config:\n        serverName: 'kopitiam'  # MCP\n"
USER_HOOK = {"type": "http", "url": "http://localhost/own-hook"}
USER_GROUP = {"hooks": [USER_HOOK]}
CODEX_USER_GROUP = {"hooks": [USER_HOOK, {"type": "command", "command": "echo C:/tools/kopitiam.exe hook codex-stop"}]}


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def write_json(path, data):
    return write(path, json.dumps(data))


def snapshot():
    return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in Path.home().rglob("*")}


@pytest.fixture(autouse=True)
def setup_environment(monkeypatch, home):
    registry = []
    monkeypatch.setattr(hookfile, "exe_path", lambda: EXE)
    monkeypatch.setattr("shutil.which", lambda _: None)
    monkeypatch.setattr(notify, "register", lambda: registry.append("register"))
    monkeypatch.setattr(notify, "unregister", lambda: registry.append("unregister"))
    assert Path.home().is_relative_to(home)
    return registry


@pytest.fixture
def outdated():
    write_json(claude.settings_path().parent / ".claude.json", {
        "projects": {"my-project": {"mcpServers": {"kopitiam": {"command": EXE}}}},
    })
    hooks = claude.hook_entries(EXE)
    del hooks["Stop"]
    claude_settings = write_json(claude.settings_path(), {"theme": "dark", "hooks": {
        **{event: [group] for event, group in hooks.items()},
        "SubagentStop": [{"hooks": [USER_HOOK, *hooks["UserPromptSubmit"]["hooks"]]}],
    }})

    write(codex.codex_home() / "config.toml", '[mcp_servers.kopitiam]\ncommand = "kopitiam"\n')
    codex_stop = codex.hook_entries(EXE)["Stop"]["hooks"][0]
    codex_hooks = write_json(codex.hooks_path(), {"hooks": {
        "Stop": [{"hooks": [*CODEX_USER_GROUP["hooks"], codex_stop]}],
    }})

    write_json(pi.config_dir() / "mcp.json", {"mcpServers": {"kopitiam": {"command": EXE}, "other": {}}})
    extension = write(pi.extensions_dir() / pi.INSTALLED_NAME, "// old pi extension\n")

    profile = dsh.profiles_dir() / "web"
    old_plugin = write(profile / "kopitiam-wake-00000000.mjs", "// old dsh plugin\n")
    patch = write(profile / "cordis.patch.yml", DSH_MCP + dsh.patch_block(old_plugin))
    return [claude_settings, codex_hooks, extension, patch]


def test_batch_updates_outdated_receivers_only_once(outdated, setup_environment, capsys):
    before = snapshot()
    assert main(["setup", "--check"]) == 0
    out = capsys.readouterr().out
    assert out.count("需要更新") == 4
    assert snapshot() == before and setup_environment == []

    assert main(["setup"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.split("：", 1)[0] for line in lines[:4]] == LABELS
    assert all("已更新" in line for line in lines[:4])
    assert lines[4] == "agy：没装这个 agent，跳过"
    assert "/hooks" in lines[5]
    assert lines[6] == "重开 Claude Code、Codex、pi、dsh 后生效。"
    assert "NextChat" in lines[-1]

    claude_settings, codex_hooks, extension, patch = outdated
    assert hookfile.read_object(claude_settings)["hooks"]["Stop"] == [claude.hook_entries(EXE)["Stop"]]
    assert hookfile.read_object(claude_settings)["hooks"]["SubagentStop"] == [USER_GROUP]
    assert hookfile.read_object(codex_hooks)["hooks"]["Stop"] == [CODEX_USER_GROUP, codex.hook_entries(EXE)["Stop"]]
    assert extension.read_bytes() == pi.EXTENSION.read_bytes()
    assert dsh.plugin_status(patch.parent) == (True, True)
    for path in outdated:
        suffix = ".bak-kopitiam" if path == patch else ".bak"
        assert path.with_name(path.name + suffix).read_bytes() == before[path][1]

    after = snapshot()
    assert main(["setup"]) == 0
    out = capsys.readouterr().out
    assert out.count("已是最新") == 4
    assert "无需重开程序" in out and "/hooks" not in out
    assert snapshot() == after and setup_environment == ["register"]


def test_batch_installs_only_connected_agents(monkeypatch, capsys, setup_environment):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    write_json(Path.home() / ".claude.json", {"mcpServers": {"kopitiam": {"command": EXE}}})
    write(codex.codex_home() / "config.toml", '[mcp_servers.other]\ncommand = "other"\n')
    write(dsh.profiles_dir() / "desktop" / "cordis.patch.yml",
          "# serverName: kopitiam\n- config:\n    serverName: kopitiam-experimental\n")

    before = snapshot()
    assert main(["setup", "--check"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "Claude Code：需要安装"
    assert "没接 kopitiam，跳过" in lines[1] and "README" in lines[1]
    assert lines[2] == "pi：没装这个 agent，跳过"
    assert "没接 kopitiam，跳过" in lines[3] and "README" in lines[3]
    assert snapshot() == before and setup_environment == []

    assert main(["setup"]) == 0
    out = capsys.readouterr().out
    assert "Claude Code：已安装" in out and "重开 Claude Code 后生效。" in out
    assert claude.settings_path().is_file() and not codex.hooks_path().exists()
    assert dsh.target_profiles(dsh.profiles_dir()) == [] and setup_environment == []


def test_batch_remove_finds_disconnected_receivers(outdated, setup_environment, capsys):
    assert main(["setup"]) == 0
    capsys.readouterr()
    claude_settings, codex_hooks, extension, patch = outdated
    (claude_settings.parent / ".claude.json").unlink()
    (codex_hooks.parent / "config.toml").unlink()
    pi_mcp = write_json(pi.config_dir() / "mcp.json", {"mcpServers": {"other": {}}})
    patch_text = "# user setting\n" + dsh.patch_block(patch.parent / dsh.installed_name())
    write(patch, patch_text)
    orphan = write(dsh.profiles_dir() / "leftover" / "kopitiam-wake.mjs", "// no patch here\n")
    other_plugin = write(patch.parent / "kopitiam-wake-helper.mjs", "// custom plugin\n")

    before = snapshot()
    assert main(["setup", "--remove"]) == 0
    out = capsys.readouterr().out
    assert "重开 Claude Code、Codex、pi、dsh 后生效。" in out and "/hooks" not in out
    assert hookfile.read_object(claude_settings) == {"theme": "dark", "hooks": {"SubagentStop": [USER_GROUP]}}
    assert hookfile.read_object(codex_hooks) == {"hooks": {"Stop": [CODEX_USER_GROUP]}}
    assert not extension.exists() and not orphan.exists()
    assert not (orphan.parent / "cordis.patch.yml").exists()
    assert pi_mcp.read_bytes() == before[pi_mcp][1]
    assert patch.read_text(encoding="utf-8") == "# user setting\n"
    assert list(patch.parent.glob("kopitiam-wake*.mjs")) == [other_plugin]
    for path in outdated:
        suffix = ".bak-kopitiam" if path == patch else ".bak"
        assert path.with_name(path.name + suffix).read_bytes() == before[path][1]

    after = snapshot()
    assert main(["setup", "--remove"]) == 0
    assert "无需重开程序" in capsys.readouterr().out
    assert snapshot() == after and setup_environment == ["register", "unregister"]


def test_batch_write_failure_does_not_stop_other_agents(outdated, monkeypatch, setup_environment, capsys):
    write_text = Path.write_text

    def reject_codex(path, *args, **kwargs):
        if path == codex.hooks_path():
            raise PermissionError("test: access denied")
        return write_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", reject_codex)
    assert main(["setup"]) == 1
    out = capsys.readouterr().out
    assert "Codex：错误：test: access denied" in out
    assert "重开 Claude Code、pi、dsh 后生效。" in out and "/hooks" not in out
    assert "Stop" in hookfile.read_object(claude.settings_path())["hooks"]
    assert outdated[2].read_bytes() == pi.EXTENSION.read_bytes()
    assert dsh.plugin_status(outdated[-1].parent) == (True, True)
    assert setup_environment == []


def test_batch_dsh_skips_current_profile(outdated, capsys):
    current = dsh.profiles_dir() / "desktop"
    write(current / "cordis.patch.yml", DSH_MCP)
    dsh.install(current)
    before = {p: state for p, state in snapshot().items() if p.is_relative_to(current)}
    assert main(["setup"]) == 0
    out = capsys.readouterr().out
    assert "desktop 已是最新" in out and "web 已更新" in out
    assert {p: state for p, state in snapshot().items() if p.is_relative_to(current)} == before


def test_batch_rejects_profile_flag_but_explicit_dsh_accepts_it(capsys):
    profile = dsh.profiles_dir() / "custom"
    profile.mkdir(parents=True)
    before = snapshot()
    with pytest.raises(SystemExit) as error:
        main(["setup", "--profile", "custom"])
    assert error.value.code == 2
    assert "--profile" in capsys.readouterr().err
    assert snapshot() == before
    assert main(["setup", "dsh", "--profile", "custom", "--print"]) == 0
    assert snapshot() == before
    assert main(["setup", "dsh", "--profile", "custom"]) == 0
    assert dsh.plugin_status(profile) == (True, True)
