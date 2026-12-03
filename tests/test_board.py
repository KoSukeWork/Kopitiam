"""一览积压和手动叫醒，全部使用隔离数据库和接收端。"""
import json
import os
import time

import pytest

from kopitiam import db
from kopitiam.config import WAKE_BUSY_QUIET, WAKE_NEEDS_YOU
from kopitiam.export import claude as claude_export
from kopitiam.wake import board, claude, codex, detector, service


@pytest.fixture
def recipient(home):
    aid = db.claim("claude", cwd=str(home), name="recipient", pid=os.getpid())
    claude.hook_start({"CLAUDE_PID": str(os.getpid())})
    db.set_meta("wake_alive", str(time.time()))
    detector.scan(service.check)
    return aid


def _state(aid, **fields):
    with db._conn() as c:
        c.execute("UPDATE wake_state SET " + ", ".join(f"{k}=?" for k in fields) + " WHERE agent_id=?",
                  (*fields.values(), aid))


@pytest.mark.parametrize("status", ["offline", "manual", "disabled", "limited", "failed",
                                   "unread", "delivered", "missed", "new", "clear"])
def test_board_statuses(recipient, status):
    mid = None
    if status != "clear":
        db.Chat().send(db.user_id(), "@recipient hello")
        with db._conn() as c:
            mid = c.execute("SELECT MAX(id) FROM messages").fetchone()[0]
    if status == "offline":
        db.release(recipient)
    elif status == "manual":
        claude.signal_path(os.getpid()).unlink()
    elif status == "disabled":
        detector.set_paused(True)
    elif status == "limited":
        _state(recipient, seen_upto=mid, note="来回上限是 0", note_upto=mid)
    elif status == "failed":
        _state(recipient, seen_upto=mid, note="叫醒失败：测试", note_upto=mid)
    elif status in ("unread", "delivered"):
        age = WAKE_NEEDS_YOU + 1 if status == "unread" else WAKE_NEEDS_YOU - 1
        _state(recipient, seen_upto=mid, woken_upto=mid, woken_at=time.time() - age)
    elif status == "missed":
        _state(recipient, seen_upto=mid)
    summary = board.snapshot()
    item, = summary["agents"]
    needs = status not in ("delivered", "new", "clear")
    assert (item["status"], item["needs_you"], summary["needs_you"]) == (status, needs, int(needs))
    assert board.snapshot(include_agents=False)["needs_you"] == summary["needs_you"]
    assert item["can_wake"] is (needs and status not in ("offline", "manual"))


def test_board_counts_only_visible_addressed_activity(recipient, home):
    chat = db.Chat()
    user = db.user_id()
    author = db.claim("pi", cwd=str(home), name="author", pid=os.getpid())
    stale = db.claim("claude", cwd=str(home), name="stale", pid=99999999)
    archived = db.claim("pi", cwd=str(home), name="archived", pid=os.getpid())
    quiet = db.claim("pi", cwd=str(home), name="quiet", pid=99999999)
    assert not chat.archive("archived").startswith("错误")
    with db._conn() as c:
        c.execute("UPDATE agents SET last_seen='2000-01-01' WHERE id=?", (stale,))
    g = chat.create_group(user, "Active room", members=["recipient", "author"])["id"]
    old = chat.create_group(user, "Archived room", members=["recipient", "author"])["id"]
    chat.send(author, "@recipient archived mention", group=old)
    chat.update_group(user, old, archived=True)
    chat.send(author, "group broadcast", group=g)
    chat.send(user, "explicit group announcement", group=g)
    chat.send(author, "external broadcast", to=["all"])
    chat.send(author, "@recipient direct", to=[])
    chat.send(user, "offline", to=["stale", "archived"])
    chat.send(recipient, "own", to=["recipient"])
    rows = {a["name"]: a for a in board.snapshot()["agents"]}
    assert set(rows) == {"recipient", "author"}
    row = rows["recipient"]
    assert (row["unread_count"], row["broadcast_count"], row["oldest_group"]) == (2, 2, g)
    assert row["senders"] == ["user", "author"]
    assert row["groups"] == [{"id": g, "title": "Active room"}]


def test_manual_wake_resends_with_distinct_id_even_when_paused(recipient, home):
    env = {"CLAUDE_PID": str(os.getpid())}
    event = json.dumps({"file_path": str(claude.signal_path(os.getpid()))})
    other = db.claim("pi", cwd=str(home), name="sender", pid=os.getpid())
    chat = db.Chat()
    chat.send(db.user_id(), "@recipient first", to=[])
    first, = service.run_once()
    assert claude.hook_wake(event, env)[0] == 2
    assert claude.hook_wake(event, env)[0] == 0
    detector.set_paused(True)
    detector.set_enabled(recipient, False)
    detector.set_max_rounds(0)
    chat.send(other, "@recipient second", to=[])
    assert service.run_once() == []
    board.request_wake("recipient", db.user_id())
    with db._conn() as c:
        requested = c.execute("SELECT * FROM wake_state WHERE agent_id=?", (recipient,)).fetchone()
    assert requested["manual_id"] and requested["user_at"] > time.time() - 5
    manual, = service.run_once()
    assert manual[1] is None and len(manual[0].message_ids) == 2
    assert manual[0].wake_id.endswith("-m" + requested["manual_id"])
    assert claude.hook_wake(event, env)[0] == 2
    board.request_wake("recipient", db.user_id())
    same_batch, = service.run_once()
    assert same_batch[0].message_ids == manual[0].message_ids
    assert same_batch[0].wake_id != manual[0].wake_id
    assert claude.hook_wake(event, env)[0] == 2
    assert service.run_once() == []
    assert first[0].wake_id != manual[0].wake_id
    chat.read(recipient)
    with pytest.raises(ValueError, match="没有点名未读"):
        board.request_wake("recipient", db.user_id())


def test_notify_only_agent_cannot_be_manually_woken(home):
    aid = db.claim("agy", cwd=str(home), name="agy", pid=os.getpid())
    db.set_meta("wake_alive", str(time.time()))
    db.Chat().send(db.user_id(), "@agy hi")
    item, = board.snapshot()["agents"]
    assert item["status"] == "manual" and not item["can_wake"]
    with pytest.raises(ValueError, match="唤醒 relay 未就绪"):
        board.request_wake("agy", db.user_id())
    assert aid not in detector.states()


def test_busy_codex_does_not_report_overdue(home, monkeypatch):
    monkeypatch.setattr(codex, "check", lambda _: None)
    monkeypatch.setattr(codex, "hint", lambda _: "命令行窗口里的对话")
    aid = db.claim_thread("codex", "test-thread", str(home), pid=os.getpid())
    db.set_meta("wake_alive", str(time.time()))
    detector.scan(service.check)
    with db._conn() as c:
        name = c.execute("SELECT name FROM agents WHERE id=?", (aid,)).fetchone()[0]
    db.Chat().send(db.user_id(), "hello", [name])
    call, = detector.scan(service.check)
    _state(aid, woken_at=time.time() - WAKE_NEEDS_YOU - 1)
    codex._set_busy("test-thread", True)
    item, = board.snapshot()["agents"]
    assert item["status"] == "delivered" and item["activity"]["busy"] is True
    codex._set_busy("test-thread", False)
    item, = board.snapshot()["agents"]
    assert item["status"] == "manual" and item["open_url"] == "codex://threads/test-thread"


@pytest.fixture
def claude_transcript(home, monkeypatch):
    record = home / "claude-example.jsonl"
    record.touch()
    monkeypatch.setattr(claude_export, "find_session", lambda cwd: record)
    return record


def _mark_claude_busy():
    env = {"CLAUDE_PID": str(os.getpid())}
    claude.hook_prompt('{"source":"system","prompt":"后台消息"}', env)
    return env


@pytest.mark.parametrize("read_while_busy", [False, True])
def test_claude_busy_retains_all_unread_until_idle(recipient, claude_transcript, read_while_busy):
    env = _mark_claude_busy()
    chat = db.Chat()
    chat.send(db.user_id(), "@recipient first")
    assert service.run_once() == []
    assert not claude.signal_path(os.getpid()).read_text(encoding="utf-8")
    summary = board.snapshot()
    item, = summary["agents"]
    assert item["status"] == "waiting" and not item["can_wake"]
    assert summary["needs_you"] == board.snapshot(include_agents=False)["needs_you"] == 0

    chat.send(db.user_id(), "@recipient second")
    assert service.run_once() == []
    with db._conn() as c:
        row = c.execute("SELECT * FROM wake_state WHERE agent_id=?", (recipient,)).fetchone()
    assert row["seen_upto"] == row["woken_upto"] == 0
    assert row["note_upto"] == 2 and row["note"].startswith(detector.WAITING_NOTE_PREFIX)

    if read_while_busy:
        assert "#2" in chat.read(recipient)
    claude.hook_stop(env)
    calls = service.run_once()
    if read_while_busy:
        assert calls == [] and board.snapshot()["agents"][0]["status"] == "clear"
        assert not detector.states()[recipient]["note"]
    else:
        (call, error), = calls
        assert error is None and call.message_ids == [1, 2]
        assert board.snapshot()["agents"][0]["status"] == "delivered"
        assert service.run_once() == []


def test_new_deferred_mention_survives_until_prior_batch_is_read(recipient):
    chat = db.Chat()
    chat.send(db.user_id(), "@recipient already delivered")
    assert service.run_once()[0][0].message_ids == [1]
    env = _mark_claude_busy()
    chat.send(db.user_id(), "@recipient wait for this too")
    assert service.run_once() == []
    assert board.snapshot()["agents"][0]["status"] == "waiting"
    claude.hook_stop(env)
    assert service.run_once() == []  # 上一批仍没读，先不重复打扰
    assert "#1" in chat.read(recipient, limit=1)
    (call, error), = service.run_once()
    assert error is None and call.message_ids == [2]


def test_manual_request_bypasses_busy_wait(recipient, claude_transcript):
    _mark_claude_busy()
    db.Chat().send(db.user_id(), "@recipient test")
    assert service.run_once() == []
    board.request_wake("recipient", db.user_id())
    (call, error), = service.run_once()
    assert call.manual_id and call.message_ids == [1] and error is None


def test_chain_limit_wins_over_busy_wait(recipient, home, claude_transcript):
    _mark_claude_busy()
    sender = db.claim("pi", cwd=str(home), name="sender", pid=os.getpid())
    detector.set_max_rounds(0)
    db.Chat().send(sender, "@recipient test", to=[])
    assert service.run_once() == []
    item = next(row for row in board.snapshot()["agents"] if row["name"] == "recipient")
    assert item["status"] == "limited" and item["needs_you"]


def test_limit_warning_clears_once_the_blocked_messages_are_read(recipient, home):
    """超过来回上限没叫醒的那批，它后来读了（比如用户直接在它窗口里说了话）：侧栏和唤醒面板不再一直挂着「超上限」。"""
    sender = db.claim("pi", cwd=str(home), name="sender", pid=os.getpid())
    detector.set_max_rounds(1)
    chat = db.Chat()
    chat.send(sender, "@recipient a", to=[])
    (call, error), = service.run_once()
    assert call.name == "recipient" and error is None
    chat.read(recipient)
    chat.send(recipient, "@sender b", to=[])
    chat.send(sender, "@recipient c", to=[])  # 第 3 条连续互发，超过 1 个来回
    assert service.run_once() == []
    w = service.overview()["agents"]["recipient"]
    assert w["limited"] and w["warn"] and "连续来回超过 1 次" in w["note"]
    chat.read(recipient)
    w = service.overview()["agents"]["recipient"]
    assert not w["limited"] and not w["warn"] and w["note"] == ""


@pytest.mark.parametrize("source", ["transcript_only", "quiet", "no_transcript"])
def test_claude_busy_fallback_does_not_block_wake(recipient, home, claude_transcript, source):
    agent = {"pid": os.getpid(), "cwd": str(home)}
    if source == "transcript_only":
        assert claude.activity(agent)["source"] == "transcript" and claude.activity(agent)["busy"] is True
    else:
        _mark_claude_busy()
        old = time.time() - WAKE_BUSY_QUIET - 1
        if source == "no_transcript":
            claude_transcript.unlink()
            claude._activity_path(os.getpid()).write_text(json.dumps({"busy": True, "at": old}), encoding="utf-8")
        else:
            os.utime(claude_transcript, (old, old))
        assert claude.activity(agent)["source"] == "hook" and claude.activity(agent)["busy"] is True
    db.Chat().send(db.user_id(), "@recipient test")
    (call, error), = service.run_once()
    assert error is None and call.message_ids == [1]
