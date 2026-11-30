"""忙闲状态由各适配器负责，测试仅使用伪造事件和临时记录文件。"""
import json
import os
import shutil
import subprocess
import time
import uuid

import pytest

from kopitiam.config import wake_dir
from kopitiam.export import agy as agy_export
from kopitiam.export import claude as claude_export
from kopitiam.export import codex as codex_export
from kopitiam.wake import agy, claude, codex, dsh, pi, service, signals


def test_claude_background_prompt_marks_busy_and_stop_marks_idle(home):
    pid = os.getpid()
    agent = {"pid": pid, "cwd": str(home)}
    env = {"CLAUDE_PID": str(pid)}
    claude.hook_prompt('{"source":"system","prompt":"后台消息"}', env)
    assert claude.activity(agent)["busy"] is True
    claude.hook_stop(env)
    assert claude.activity(agent)["busy"] is False
    stop, = claude.hook_entries("kopitiam.exe")["Stop"]["hooks"]
    assert stop["args"] == ["hook", "claude-stop"] and stop["async"]


def test_claude_rewake_invalidates_idle_and_uses_recent_transcript(home, monkeypatch):
    session = home / "conversation.jsonl"
    session.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(claude_export, "find_session", lambda cwd: session)
    pid = os.getpid()
    env = {"CLAUDE_PID": str(pid)}
    agent = {"pid": pid, "cwd": str(home)}
    claude.hook_start(env)
    claude.hook_stop(env)
    sig = claude.signal_path(pid)
    sig.write_text('{"id":"1-2","text":"test"}', encoding="utf-8")
    assert claude.hook_wake(json.dumps({"file_path": str(sig)}), env)[0] == 2
    assert claude.activity(agent) == {"busy": True, "since": session.stat().st_mtime, "source": "transcript"}


def test_codex_expired_or_corrupt_state_uses_recent_transcript(home, monkeypatch):
    thread = "sample"
    record = home / "sample.jsonl"
    record.touch()
    monkeypatch.setattr(codex_export, "find_by_thread", lambda key: record if key == thread else None)
    codex._set_busy(thread, True)
    path = codex._state_path(thread)
    path.write_text(json.dumps({"busy": True, "at": time.time() - signals.STATE_STALE - 1}), encoding="utf-8")
    assert codex._busy(thread) is None
    assert codex.activity({"thread_id": thread})["source"] == "transcript"
    codex._set_busy(thread, False)
    assert codex.activity({"thread_id": thread})["busy"] is False
    path.write_text("partial", encoding="utf-8")
    old = time.time() - signals.TRANSCRIPT_ACTIVE - 1
    os.utime(record, (old, old))
    assert codex.activity({"thread_id": thread})["busy"] is None


def test_dsh_uses_its_session_and_pids_separately():
    pid = os.getpid()
    signals.write_activity(wake_dir() / f"dsh-{pid}.state-a%2Fb.json", True)
    signals.write_activity(wake_dir() / f"dsh-{pid}.state-other.json", False)
    assert dsh.activity({"pid": pid, "thread_id": "a/b"})["busy"] is True
    assert dsh.activity({"pid": pid, "thread_id": "other"})["busy"] is False
    assert dsh.activity({"pid": pid + 1, "thread_id": "a/b"})["busy"] is None
    assert dsh.defer({"pid": pid, "thread_id": "a/b"})
    assert dsh.defer({"pid": pid, "thread_id": "other"}) is None


def test_pi_waits_only_with_recent_hook_activity(home):
    pid = os.getpid()
    path = wake_dir() / f"pi-{pid}.state.json"
    agent = {"pid": pid, "cwd": str(home)}
    signals.write_activity(path, True)
    assert pi.defer(agent)
    signals.write_activity(path, False)
    assert pi.defer(agent) is None


def test_codex_daemon_waits_when_its_hook_reports_busy(monkeypatch):
    monkeypatch.setattr(codex, "hosted_by_desktop", lambda pid: False)
    agent = {"host": "codex-daemon", "pid": os.getpid(), "thread_id": "test"}
    codex._set_busy("test", True)
    assert codex.defer(agent)
    codex._set_busy("test", False)
    assert codex.defer(agent) is None


def test_agy_activity_reads_only_its_transcript(home):
    thread = str(uuid.uuid4())
    path = agy_export.ROOT / thread / ".system_generated/logs/transcript.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("{}\n", encoding="utf-8")
    assert agy.activity({"thread_id": thread}) == {"busy": True, "since": path.stat().st_mtime, "source": "transcript"}
    assert agy.activity({"thread_id": str(uuid.uuid4())})["busy"] is None
    assert service.activity({"kind": "nextchat"}) is None
    assert not wake_dir().exists()


def test_cleanup_removes_stale_runtime_files():
    pid = os.getpid()
    paths = [
        wake_dir() / f"pi-{pid}.state.json",
        wake_dir() / "pi-99999999.state.json",
        wake_dir() / "claude-99999999.state.json",
        wake_dir() / "dsh-99999999.state-sample.json",
        codex._state_path("old"),
    ]
    for path in paths:
        signals.write_activity(path, False)
    old = time.time() - signals.TAKEN_MAX_AGE - 1
    os.utime(paths[-1], (old, old))
    signals.cleanup()
    assert paths[0].exists() and all(not path.exists() for path in paths[1:])


@pytest.mark.skipif(not shutil.which("node"), reason="需要 Node.js")
def test_pi_events_record_and_forget_activity(home):
    version = subprocess.check_output(["node", "--version"], text=True).strip()
    if int(version.lstrip("v").split(".")[0]) < 24:
        pytest.skip("此测试用 Node 的 TypeScript 加载器")
    driver = r"""
import { readFileSync, existsSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
const entry = (await import(pathToFileURL(process.argv[2]).href)).default;
const handlers = {};
const messages = [];
entry({ on: (name, fn) => { handlers[name] = fn; }, sendUserMessage: text => messages.push(text) });
handlers.session_start();
const dir = join(process.env.KOPITIAM_HOME, "wake");
const state = join(dir, `pi-${process.pid}.state.json`);
const sig = join(dir, `pi-${process.pid}.signal`);
const read = () => JSON.parse(readFileSync(state, "utf8")).busy;
const statuses = [read()];
handlers.agent_start(); statuses.push(read());
handlers.agent_end(); statuses.push(read());
for (const id of ["1-2", "1-2", "1-2-mnew"]) {
  writeFileSync(sig, JSON.stringify({id, text:"test"}));
  await new Promise(resolve => setTimeout(resolve, 240));
}
handlers.session_shutdown();
console.log(JSON.stringify({statuses, messages, removed: !existsSync(state)}));
"""
    runner = home / "pi-activity.mjs"
    runner.write_text(driver, encoding="utf-8")
    run = subprocess.run(["node", str(runner), str(pi.EXTENSION)],
                         capture_output=True, text=True, timeout=15, encoding="utf-8")
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == {"statuses": [False, True, False], "messages": ["test", "test"], "removed": True}
