"""Relay tests use a local executable stub with no Antigravity credentials or network."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from kopitiam.cli import main
from kopitiam.wake import agy, agy_relay, signals

THREAD = "test-conversation-123456789"


@pytest.fixture
def relay_env(home, monkeypatch):
    monkeypatch.chdir(home)
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "fake-local-service")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "fake-csrf-token")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", THREAD)
    monkeypatch.setenv("ANTIGRAVITY_AGENTAPI_EXE", sys.executable)
    monkeypatch.delenv("ANTIGRAVITY_PROJECT_ID", raising=False)
    # Python runs the script named agentapi, taking the same arguments as the real executable.
    (home / "agentapi").write_text(
        "import json, os, sys\n"
        "with open('deliveries', 'a', encoding='utf-8') as out:\n"
        "    out.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if sys.argv[-1] == 'fail':\n"
        "    print(os.environ['ANTIGRAVITY_CSRF_TOKEN'], file=sys.stderr)\n"
        "    sys.exit(4)\n", encoding="utf-8",
    )
    parent = SimpleNamespace(pid=321, running=True)
    parent.is_running = lambda: parent.running
    monkeypatch.setattr(agy_relay, "agy_parent", lambda: parent)
    monkeypatch.setattr(agy_relay, "presence_locked", lambda thread: thread == THREAD)
    return parent


def test_relay_checks_environment_and_parent(relay_env, monkeypatch, capsys):
    with monkeypatch.context() as env:
        env.delenv("ANTIGRAVITY_LS_ADDRESS")
        assert main(["agy-relay"]) == 1
    assert "run_command" in capsys.readouterr().err
    relay_env.running = False
    assert main(["agy-relay"]) == 1
    assert "找不到所属的 agy" in capsys.readouterr().err
    assert not agy.relay_path(THREAD).parent.exists()


def test_relay_with_executable_stub_takes_messages_once(relay_env, home, monkeypatch, capsys):
    path = agy.relay_path(THREAD)
    signal = agy.signal_path(THREAD)
    path.parent.mkdir()
    prompted = agy.prompted_path(THREAD)
    prompted.touch()
    stale = {"pid": os.getpid(), "agy_pid": 12, "started": psutil.Process().create_time() - 100}
    path.write_text(json.dumps(stale), encoding="utf-8")
    signal.write_text('{"id":"old","text":"stale"}', encoding="utf-8")
    good = 'kopitiam：有人发来消息。\n"引号" & | ^'
    pending = iter([("one", good), ("one", good), ("two", "fail"), ("two", "fail"), None])

    def tick(seconds):
        assert seconds == 0.5
        assert not prompted.exists()
        assert json.loads(path.read_text(encoding="utf-8")) == {
            "pid": os.getpid(), "agy_pid": relay_env.pid, "started": psutil.Process().create_time(),
        }
        item = next(pending)
        if item is None:
            relay_env.running = False
        else:
            wake_id, text = item
            signal.write_text(json.dumps({"id": wake_id, "text": text}), encoding="utf-8")

    monkeypatch.setattr(agy_relay, "sleep", tick)
    assert main(["agy-relay"]) == 0
    assert [json.loads(line) for line in (home / "deliveries").read_text(encoding="utf-8").splitlines()] == [
        ["send-message", THREAD, good], ["send-message", THREAD, "fail"],
    ]
    assert not path.exists() and not signal.exists()
    assert signals.taken("one") and signals.taken("two") and not signals.taken("old")
    output = capsys.readouterr()
    assert output.out.splitlines() == ["agy relay 已启动。"]
    assert output.err.splitlines() == ["agy relay：agentapi 发送失败（退出码 4）"]


def test_duplicate_start_does_not_replace_live_relay(relay_env, monkeypatch, capsys):
    path = agy.relay_path(THREAD)

    def tick(_):
        before = path.read_bytes()
        assert main(["agy-relay"]) == 0
        assert path.read_bytes() == before
        relay_env.running = False

    monkeypatch.setattr(agy_relay, "sleep", tick)
    assert main(["agy-relay"]) == 0
    assert capsys.readouterr().out.splitlines() == ["agy relay 已启动。", "agy relay 已在运行。"]


def test_live_relay_must_match_process_creation_and_command(relay_env, monkeypatch):
    path = agy.relay_path(THREAD)
    path.parent.mkdir()
    data = {"pid": 12, "agy_pid": relay_env.pid, "started": 123.0}
    path.write_text(json.dumps(data), encoding="utf-8")
    process = SimpleNamespace(create_time=lambda: 123.0, is_running=lambda: True,
                              cmdline=lambda: ["python.exe", "kopitiam.exe", "agy-relay"])
    monkeypatch.setattr(agy_relay.psutil, "Process", lambda pid: process)
    assert agy_relay.live_lock(THREAD) == data
    process.cmdline = lambda: ["other.exe", "agy-relay"]
    assert agy_relay.live_lock(THREAD) is None


def test_signal_cleanup_does_not_treat_agy_conversation_as_pid(home, monkeypatch):
    signal = agy.signal_path(THREAD)
    signal.parent.mkdir()
    signal.touch()
    other = signal.with_name("claude-123456789.signal")
    other.touch()
    monkeypatch.setattr(psutil, "pid_exists", lambda pid: False)
    signals.cleanup()
    assert signal.exists() and not other.exists()


def test_relay_refuses_to_start_for_background_conversation(relay_env, monkeypatch, capsys):
    monkeypatch.setattr(agy_relay, "presence_locked", lambda _: False)
    assert main(["agy-relay"]) == 1
    assert "当前对话没有打开" in capsys.readouterr().err
    assert not agy.relay_path(THREAD).exists()
    assert not agy.signal_path(THREAD).exists()


@pytest.mark.parametrize("absent", [False, None])
def test_relay_pauses_until_presence_returns(relay_env, home, monkeypatch, absent):
    active = True
    phases = iter(("leave", "return", "finish"))

    def tick(_):
        nonlocal active
        assert agy.relay_path(THREAD).is_file()
        phase = next(phases)
        if phase == "leave":
            agy.signal_path(THREAD).write_text('{"id":"pending","text":"wait for verification"}', encoding="utf-8")
            active = absent
        elif phase == "return":
            assert not signals.taken("pending") and not (home / "deliveries").exists()
            active = True
        else:
            assert signals.taken("pending")
            relay_env.running = False

    monkeypatch.setattr(agy_relay, "sleep", tick)
    monkeypatch.setattr(agy_relay, "presence_locked", lambda _: active)
    assert main(["agy-relay"]) == 0
    assert [json.loads(line) for line in (home / "deliveries").read_text(encoding="utf-8").splitlines()] == [
        ["send-message", THREAD, "wait for verification"],
    ]
    assert not agy.relay_path(THREAD).exists()


def test_presence_reflects_a_held_system_lock(home, monkeypatch):
    path = agy.config_root() / "antigravity-cli" / "presence" / f"{THREAD}.lock"
    assert not agy_relay.presence_locked(THREAD)
    path.parent.mkdir(parents=True)
    with path.open("a+b") as handle:
        assert not agy_relay.presence_locked(THREAD)
        assert agy_relay._try_lock(handle)
        assert agy_relay.presence_locked(THREAD)
    assert not agy_relay.presence_locked(THREAD)

    def deny(*args, **kwargs):
        raise PermissionError("test: access denied")

    monkeypatch.setattr(Path, "open", deny)
    assert agy_relay.presence_locked(THREAD) is None


def test_cleanup_removes_stale_files_but_preserves_locked_ones(home):
    path = agy.relay_path(THREAD)
    guard = path.with_suffix(".lock")
    signal = agy.signal_path(THREAD)
    path.parent.mkdir()
    path.write_text("{}", encoding="utf-8")
    signal.touch()
    with guard.open("a+b") as handle:
        assert agy_relay._try_lock(handle)
        signals.cleanup()
        assert all(p.exists() for p in (path, guard, signal))
    signals.cleanup()
    assert not any(p.exists() for p in (path, guard, signal))
