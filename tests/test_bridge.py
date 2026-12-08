"""桥接模式（kopitiam mcp --kind claude-bridge）：桥接协议 v1 第 8 节的 10 条验收用例，加上目录、清理等。

不依赖那边的插件：手工造 caller 参数和桥接目录里的文件（sessions/、events/、outbox/、transcripts/）。
"""
from __future__ import annotations

import io
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.request
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from kopitiam import bridge, db, mcp_server, relay, relay_guest
from kopitiam.relay import Relay
from kopitiam.db import Chat
from kopitiam.wake import claude_bridge, detector, service

A, B, C = "c1001-77-ab12cd", "c1002-78-ab12cd", "c1003-79-ab12cd"
FORBIDDEN = ["Cage", "cage", "虚拟机", "客机", "VM", "guest", "沙箱", "容器", "sandbox", "container"]
TOOLS = ["whoami", "who", "send", "read", "history", "rename", "switch_identity", "set_cwd", "export_context"]


# ---- 工具 ----


def caller(iid: str, proj: Path | None, *, session: str = "sess-1", name: str | None = None) -> dict:
    return {"v": 1, "iid": iid, "session_id": session, "project_dir": str(proj) if proj else None,
            "project_name": name or (proj.name if proj else "root")}


def call(tool: str, args: dict | None = None, who: dict | None = None) -> str:
    """调用一次桥接模式的工具（经过真的 MCP 协议），返回文字结果。"""
    args = dict(args or {})
    if who is not None:
        args["caller"] = who

    async def go():
        async with create_connected_server_and_client_session(mcp_server.bridge_mcp) as client:
            result = await client.call_tool(tool, args)
            return result.content[0].text

    return anyio.run(go)


def beat(iid: str, *, age: float = 0.0, **fields) -> Path:
    """模拟那边的轮询进程刷新心跳：写 sessions/<iid>.json，age 秒以前写的。"""
    data = {"protocol": 1, "iid": iid, "session_id": "sess-1", "client": "claude-code", "client_version": "2.1.337",
            "project_dir": None, "project_name": "Def", "started_at": "2026-12-05T17:23:00+08:00",
            "heartbeat_at": "2026-12-05T18:01:05+08:00", "wake_ready": True, "busy": False, "busy_since": None,
            "wake_taken": []} | fields
    path = bridge.bridge_dir() / "sessions" / f"{iid}.json"
    bridge.atomic_write(path, json.dumps(data, ensure_ascii=False))
    if age:
        t = time.time() - age
        os.utime(path, (t, t))
    return path


def name_of(text: str) -> str:
    m = re.match(r"你是 (\S+?)（", text)
    assert m, text
    return m.group(1)


def who_line(text: str, name: str) -> str:
    return next(line for line in text.splitlines() if re.match(rf"[●○] {re.escape(name)} ", line))


def wake_files(iid: str) -> list[Path]:
    folder = bridge.bridge_dir() / "wake" / iid
    return sorted(folder.glob("*.json")) if folder.is_dir() else []


def bad_words(text: str) -> list[str]:
    low = text.lower()
    return [w for w in FORBIDDEN if w in text or (w.isascii() and w != "VM" and w.lower() in low)]


class Web:
    """测试用的 kopitiam web（不跑自动唤醒线程，感知由测试自己调 service.run_once）。"""

    def __init__(self):
        from kopitiam import web
        self.srv, self.token, _ = web.make_server(port=0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def __call__(self, path, data=None):
        req = urllib.request.Request(self.base + path, headers={"X-Token": self.token, "Content-Type": "application/json"},
                                     data=None if data is None else json.dumps(data).encode("utf-8"),
                                     method="GET" if data is None else "POST")
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read().decode("utf-8"))

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def proj(home):
    p = home / "Def"
    p.mkdir()
    return p


@pytest.fixture
def server(home):
    assert mcp_server.start("claude-bridge") is None  # 不在启动时认领：每次调用按 caller 认领
    bridge._last.clear()
    bridge._waited.clear()
    return mcp_server.bridge_mcp


@pytest.fixture
def web(server):
    w = Web()
    yield w
    w.close()


def _agent(name: str):
    with closing(db.connect()) as c:
        return c.execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()


# ---- 第 3 节：桥接目录 ----


def test_bridge_dir_files_are_created(server, home):
    root = home / "bridge"
    for sub in bridge.SUBDIRS:
        assert (root / sub).is_dir()
    meta = json.loads((root / "kopitiam.json").read_text(encoding="utf-8"))
    assert meta["protocol"] == 1 and meta["tool_prefix"] == "kopitiam_" and meta["kopitiam_version"]
    datetime.fromisoformat(meta["updated_at"])  # ISO 8601，带时区
    assert datetime.fromisoformat(meta["updated_at"]).tzinfo is not None
    raw = (root / "instructions.md").read_bytes()
    assert len(raw) <= 8 * 1024 and not raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8")
    assert "kopitiam_read" in text and "kopitiam_send" in text and "caller" in text
    assert not [p for p in root.rglob("*") if p.name.endswith(".tmp")]  # 原子写不留临时文件

    # 内容没变就不重写（那边可能正开着它读）
    before = (root / "kopitiam.json").stat().st_mtime_ns
    time.sleep(0.02)
    bridge.ensure()
    assert (root / "kopitiam.json").stat().st_mtime_ns == before


def test_bridge_dir_env_var(home, monkeypatch):
    other = home / "elsewhere" / "br"
    monkeypatch.setenv("KOPITIAM_BRIDGE_DIR", str(other))
    mcp_server.start("claude-bridge")
    assert (other / "kopitiam.json").is_file() and (other / "sessions").is_dir()
    assert not (home / "bridge").exists()

    third = home / "web-br"
    monkeypatch.setenv("KOPITIAM_BRIDGE_DIR", str(third))
    w = Web()
    try:
        assert (third / "instructions.md").is_file() and (third / "wake").is_dir()
    finally:
        w.close()


# ---- 验收 1：认领身份 ----


def test_1_claim_identity_by_iid(server, proj):
    beat(A)
    out = call("kopitiam_whoami", who=caller(A, proj))
    assert out.startswith(f"你是 claude@Def（claude-bridge，工作目录 {proj}）"), out

    beat(B)
    assert name_of(call("kopitiam_whoami", who=caller(B, proj))) == "claude@Def-2"
    # /clear 以后会话 ID 变了：还是同一个身份
    assert name_of(call("kopitiam_whoami", who=caller(A, proj, session="sess-2"))) == "claude@Def"

    # 重启 MCP 进程：进程里的缓存没了，绑定存在库里
    mcp_server.start("claude-bridge")
    assert name_of(call("kopitiam_whoami", who=caller(A, proj))) == "claude@Def"

    # A 心跳超时以后，同一个文件夹里新开的会话 C 认领回 claude@Def
    beat(A, age=30)
    beat(C)
    assert name_of(call("kopitiam_whoami", who=caller(C, proj))) == "claude@Def"
    assert name_of(call("kopitiam_whoami", who=caller(B, proj))) == "claude@Def-2"  # B 还在线，不受影响
    # 旧会话 A 又冒出来：它的身份已经被接走，C、B 都在线，只能新建
    beat(A)
    assert name_of(call("kopitiam_whoami", who=caller(A, proj))) == "claude@Def-3"

    with closing(db.connect()) as c:
        rows = {r["name"]: r for r in c.execute("SELECT * FROM agents WHERE kind='claude-bridge'")}
    assert {n: (r["thread_id"], r["host"], r["pid"]) for n, r in rows.items()} == {
        "claude@Def": (C, "bridge", None), "claude@Def-2": (B, "bridge", None), "claude@Def-3": (A, "bridge", None)}
    assert rows["claude@Def"]["launch_cwd"] == str(proj)


def test_1_claim_without_project_dir_uses_project_name(server):
    out = call("kopitiam_whoami", who=caller(A, None, name="Shop"))
    assert out.startswith("你是 claude@Shop（claude-bridge，工作目录 Shop）"), out
    beat(A)
    assert name_of(call("kopitiam_whoami", who=caller(B, None, name="Shop"))) == "claude@Shop-2"
    beat(A, age=60)  # A 关了：同名项目的新会话接回 claude@Shop
    assert name_of(call("kopitiam_whoami", who=caller(C, None, name="Shop"))) == "claude@Shop"


def test_1_caller_is_checked(server, proj):
    assert call("kopitiam_whoami", who=caller(A, proj) | {"v": 2}) == "错误：caller 协议版本 2 不受支持"
    assert call("kopitiam_read", who=caller(A, proj) | {"v": None}) == "错误：caller 协议版本 null 不受支持"
    assert call("kopitiam_whoami", who=caller("../x", proj)).startswith("错误：caller 里的 iid 不合法")
    assert call("kopitiam_whoami", who=caller("x" * 65, proj)).startswith("错误：caller 里的 iid 不合法")
    with closing(db.connect()) as c:
        assert c.execute("SELECT COUNT(*) FROM agents WHERE kind='claude-bridge'").fetchone()[0] == 0


def test_1_messages_work_without_heartbeat(server, proj):
    """心跳只影响在线和唤醒，不影响收发消息。"""
    assert call("kopitiam_send", {"text": "你好", "to": ["user"]}, who=caller(A, proj)).startswith("已发送 #1 → user")
    Chat().send(db.user_id(), "回你", ["claude@Def"])
    assert "回你" in call("kopitiam_read", who=caller(A, proj))


def test_named_native_claim_skips_offline_bridge_bindings(server, proj):
    beat(A)
    assert name_of(call("kopitiam_whoami", who=caller(A, proj))) == "claude@Def"
    beat(B)
    assert name_of(call("kopitiam_whoami", who=caller(B, proj))) == "claude@Def-2"
    beat(A, age=bridge.ONLINE_WINDOW + 1)
    beat(B, age=bridge.ONLINE_WINDOW + 1)

    native = mcp_server.start("claude", "claude@Def")
    row = _agent("claude@Def-3")
    assert row["id"] == native and db.is_online(row)
    assert row["host"] is None and row["thread_id"] is None
    assert _agent("claude@Def")["thread_id"] == A
    assert _agent("claude@Def-2")["thread_id"] == B
    assert mcp_server.start("claude", "claude@Def") == native


def test_native_base_claim_keeps_offline_bridge_suffix(server, proj):
    native = db.claim("claude", cwd=str(proj), name="claude@Def", pid=os.getpid())
    assert name_of(call("kopitiam_whoami", who=caller(A, proj))) == "claude@Def-2"

    assert db.claim("claude", cwd=str(proj), name="claude@Def", pid=os.getpid()) == native
    assert _agent("claude@Def-2")["thread_id"] == A


# ---- 验收 2：在线状态 ----


def test_2_online_follows_heartbeat(server, proj):
    path = beat(A)
    call("kopitiam_whoami", who=caller(A, proj))
    who = call("kopitiam_who", who=caller(A, proj))
    assert who_line(who, "claude@Def").startswith("● ") and who_line(who, "claude@Def").endswith("在线")

    beat(A, age=21)  # 停止刷新 20 秒以后
    who = call("kopitiam_who", who=caller(A, proj))
    assert who_line(who, "claude@Def").startswith("○ ") and "离线" in who_line(who, "claude@Def")

    beat(A)
    assert who_line(call("kopitiam_who", who=caller(A, proj)), "claude@Def").startswith("● ")
    # 被删掉、200 毫秒内又出现（那边先删再改名）：不会闪一下离线。换成刚启动、还没读过这个文件的进程也一样
    bridge._last.clear()
    bridge._waited.clear()
    path.unlink()
    threading.Timer(0.08, lambda: beat(A, wake_ready=False)).start()
    assert who_line(call("kopitiam_who", who=caller(A, proj)), "claude@Def").startswith("● ")
    assert bridge.session(A)[1]["wake_ready"] is False  # 等了一下，读到的是新写的文件

    # 删掉以后一直没出现：沿用上一次读到的（修改时间也是上一次的），过了 20 秒就是离线
    beat(A, age=25)
    assert not bridge.online(A)
    path.unlink()
    assert not bridge.online(A)
    started = time.monotonic()
    assert not bridge.online(A) and time.monotonic() - started < 0.15  # 已经等过一次的不再每次都等


def test_2_heartbeat_decides_web_and_switch(server, proj, web):
    beat(A)
    call("kopitiam_whoami", who=caller(A, proj))
    beat(B)
    call("kopitiam_whoami", who=caller(B, proj))
    agents = {a["name"]: a for a in web("/api/state?after=0")["agents"]}
    assert agents["claude@Def"]["online"] and agents["claude@Def-2"]["online"]
    # 在线的不能换过去
    assert "正被别的 agent 用着" in call("kopitiam_switch_identity", {"name": "claude@Def"}, who=caller(B, proj))
    beat(A, age=30)
    agents = {a["name"]: a for a in web("/api/state?after=0")["agents"]}
    assert not agents["claude@Def"]["online"]
    # A 离线了：B 可以换回 claude@Def；之后 B 一直用它
    out = call("kopitiam_switch_identity", {"name": "claude@Def"}, who=caller(B, proj))
    assert out.startswith("已换成 claude@Def（原来的 claude@Def-2 还在，想换回去再用 kopitiam_switch_identity）。"), out
    assert "\n唤醒：可用" in out
    assert name_of(call("kopitiam_whoami", who=caller(B, proj))) == "claude@Def"
    # 两个身份交换了绑定的会话：A 回来以后用的是 claude@Def-2
    beat(A)
    assert name_of(call("kopitiam_whoami", who=caller(A, proj))) == "claude@Def-2"


def test_2_release_leaves_bridge_identities_alone(server, proj):
    beat(A)
    call("kopitiam_whoami", who=caller(A, proj))
    mcp_server._release()  # MCP 进程退出
    assert db.is_online(_agent("claude@Def"))


# ---- 验收 3：唤醒 ----


def test_3_wake_writes_file_and_follows_delivery(server, proj, web):
    beat(A)
    call("kopitiam_whoami", who=caller(A, proj))
    service.run_once()  # 第一次感知：记下起点
    out = web("/api/send", {"text": "@claude@Def 帮我看下登录页"})
    assert out["ok"], out
    msg = int(out["message"].split("#")[1].split()[0])
    results = service.run_once()
    assert [(c.name, err) for c, err in results] == [("claude@Def", None)]

    files = wake_files(A)
    assert len(files) == 1
    body = json.loads(files[0].read_text(encoding="utf-8"))
    assert set(body) == {"protocol", "id", "text", "upto", "name", "senders", "count"}
    assert body["protocol"] == 1 and files[0].stem == body["id"] and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", body["id"])
    assert body["upto"] == msg and body["name"] == "claude@Def" and body["senders"] == ["user"] and body["count"] == 1
    assert body["text"].startswith(detector.WAKE_PREFIX + "1 条新消息（来自 user）")
    assert "kopitiam_read" in body["text"] and "kopitiam_send" in body["text"] and "kopitiam 的 read" not in body["text"]
    assert not list((bridge.bridge_dir() / "wake" / A).glob(".*"))  # 原子写，没有留下临时文件

    w = web("/api/wake")["agents"]["claude@Def"]
    assert w["reason"] is None and w["note"].startswith(claude_bridge.PENDING_NOTE)
    db.set_meta("wake_alive", str(time.time()))  # 测试网页没跑感知线程
    assert web("/api/board")["agents"][0]["status"] == "receiving"
    # 那边交给 Claude 以后把编号记进 wake_taken：网页显示已叫醒
    files[0].unlink()
    beat(A, wake_taken=["000000000001-9", body["id"]])
    claude_bridge.remind()
    assert web("/api/wake")["agents"]["claude@Def"]["note"] == "已叫醒（user 的 1 条）"
    board = {a["name"]: a for a in web("/api/board")["agents"]}
    assert board["claude@Def"]["status"] == "delivered"

    # 读了以后再来新消息：这一轮正在跑就不写文件，跑完了再写
    call("kopitiam_read", who=caller(A, proj))
    since = datetime.now().astimezone().isoformat(timespec="seconds")
    beat(A, busy=True, busy_since=since)
    web("/api/send", {"text": "@claude@Def 再看一个"})
    assert service.run_once() == [] and wake_files(A) == []
    assert web("/api/wake")["agents"]["claude@Def"]["note"].startswith(detector.WAITING_NOTE_PREFIX)
    assert {a["name"]: a for a in web("/api/board")["agents"]}["claude@Def"]["activity"]["busy"] is True
    beat(A, busy=False)
    assert [c.name for c, _ in service.run_once()] == ["claude@Def"]
    second = wake_files(A)
    assert len(second) == 1 and second[0].stem > body["id"]  # 编号按字典序递增


def test_manual_wake_waits_for_its_own_receipt(server, proj, web):
    beat(A)
    call("kopitiam_whoami", who=caller(A, proj))
    service.run_once()
    assert web("/api/send", {"text": "@claude@Def 帮我看下登录页"})["ok"]
    (first, err), = service.run_once()
    assert err is None
    earlier_ids = [first.wake_id]
    (file,) = wake_files(A)
    assert file.stem == first.wake_id
    file.unlink()
    beat(A, wake_taken=earlier_ids)
    claude_bridge.remind()
    db.set_meta("wake_alive", str(time.time()))

    for _ in range(2):
        assert web("/api/board/wake", {"name": "claude@Def"})["ok"]
        (manual, err), = service.run_once()
        assert err is None and manual.message_ids == first.message_ids and manual.wake_id not in earlier_ids
        (file,) = wake_files(A)
        assert file.stem == manual.wake_id

        claude_bridge.remind()
        assert web("/api/wake")["agents"]["claude@Def"]["note"].startswith(claude_bridge.PENDING_NOTE)
        assert web("/api/board")["agents"][0]["status"] == "receiving"

        file.unlink()
        earlier_ids.append(manual.wake_id)
        beat(A, wake_taken=earlier_ids)
        claude_bridge.remind()
        assert web("/api/wake")["agents"]["claude@Def"]["note"] == "已叫醒（user 的 1 条）"
        assert web("/api/board")["agents"][0]["status"] == "delivered"


def test_3_busy_too_long_counts_as_interrupted(server, proj):
    long_ago = (datetime.now() - timedelta(minutes=31)).astimezone().isoformat(timespec="seconds")
    beat(A, busy=True, busy_since=long_ago)
    call("kopitiam_whoami", who=caller(A, proj))
    agent = dict(_agent("claude@Def"))
    assert claude_bridge.activity(agent)["busy"] is None and claude_bridge.defer(agent) is None
    beat(A, busy=None)
    assert claude_bridge.activity(agent) == {"busy": None, "since": None, "source": "hook"}


def test_3_receiver_not_ready_is_shown(server, proj, web):
    beat(A, wake_ready=False)
    assert call("kopitiam_whoami", who=caller(A, proj)).endswith("\n唤醒：不可用（接收端未就绪）")
    assert web("/api/wake")["agents"]["claude@Def"]["reason"] == "唤醒接收端未就绪"
    service.run_once()
    web("/api/send", {"text": "@claude@Def 在吗"})
    assert service.run_once() == [] and wake_files(A) == []
    assert web("/api/wake")["agents"]["claude@Def"]["note"] == "唤醒接收端未就绪"
    beat(A)
    assert web("/api/wake")["agents"]["claude@Def"]["reason"] is None


def test_3_whoami_wake_status(server, proj):
    out = call("kopitiam_whoami", who=caller(A, proj))
    assert out.endswith("\n唤醒：不可用（没有心跳：会话没登记，或者桥接目录没共享）")
    beat(A, age=30)
    assert call("kopitiam_whoami", who=caller(A, proj)).endswith("\n唤醒：不可用（心跳超时）")
    beat(A)
    assert call("kopitiam_whoami", who=caller(A, proj)).endswith(
        "\n唤醒：可用（不过自动唤醒现在没在运行，开着 kopitiam web 或 kopitiam wake 时才会叫醒）")
    db.set_meta("wake_alive", str(time.time()))  # 自动唤醒在运行
    assert call("kopitiam_whoami", who=caller(A, proj)).endswith("\n唤醒：可用")


def test_3_new_session_gets_the_undelivered_wake(server, proj):
    """唤醒写给了 A，A 没接就关了；新会话 C 接走身份以后，没读的那一批马上交给 C。"""
    beat(A)
    call("kopitiam_whoami", who=caller(A, proj))
    service.run_once()
    Chat().send(db.user_id(), "看一下", ["claude@Def"])
    service.run_once()
    assert len(wake_files(A)) == 1
    beat(A, age=30)
    beat(C)
    assert name_of(call("kopitiam_whoami", who=caller(C, proj))) == "claude@Def"
    assert [c.name for c, _ in service.run_once()] == ["claude@Def"]
    assert [f.stem for f in wake_files(C)] == [f.stem for f in wake_files(A)]  # 同一批：编号不变，那边按编号去重


# ---- 验收 4：用户发言 ----


def test_4_user_prompt_event_resets_the_chain(server, proj, home):
    beat(A)
    call("kopitiam_whoami", who=caller(A, proj))
    me = _agent("claude@Def")["id"]
    x = db.claim("codex", cwd=str(home), name="X", pid=os.getpid())
    detector.set_max_rounds(1)
    service.run_once()

    def x_says(text):
        Chat().send(x, f"@claude@Def {text}")
        return [c.name for c, _ in service.run_once() if c.name == "claude@Def"]

    assert x_says("一") == ["claude@Def"]
    call("kopitiam_read", who=caller(A, proj))
    Chat().send(me, "收到", ["X"])
    assert x_says("二") == []  # 连续来回超过上限
    assert "连续来回超过 1 次" in detector.states()[me]["note"]

    events = bridge.bridge_dir() / "events"
    bridge.atomic_write(events / f"{A}-1.json", json.dumps(
        {"protocol": 1, "iid": A, "type": "user_prompt", "at": datetime.now().astimezone().isoformat()}))
    bridge.atomic_write(events / f"{A}-2.json", json.dumps({"protocol": 1, "iid": A, "type": "something_new"}))
    (events / f".{A}-3.json.abcd.tmp").write_text("{", encoding="utf-8")  # 那边正在写的：不动
    time.sleep(1.05)  # 消息时间只精确到秒
    assert x_says("三") == ["claude@Def"]  # 用户在会话里说了话：重新计数
    with closing(db.connect()) as c:
        assert c.execute("SELECT user_at FROM wake_state WHERE agent_id=?", (me,)).fetchone()[0]
    assert sorted(p.name for p in events.iterdir()) == [f".{A}-3.json.abcd.tmp"]


# ---- 验收 5：长正文 ----


def test_5_text_file(server, proj, home):
    box = bridge.bridge_dir() / "outbox" / "0f1e2d3c"
    box.mkdir(parents=True)
    body = ("这是一段很长的正文，用来测试长正文。" * 200)[:3000]
    assert len(body) == 3000
    (box / "text.txt").write_text(body, encoding="utf-8")
    me = caller(A, proj)
    out = call("kopitiam_send", {"text": "", "to": ["user"], "text_file": str(box / "text.txt")}, who=me)
    assert out.startswith("已发送 #1 → user"), out
    with closing(db.connect()) as c:
        assert c.execute("SELECT text FROM messages WHERE id=1").fetchone()[0] == body
    assert (box / "text.txt").is_file()  # outbox 由那边清理

    outside = home / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    for path in (str(outside), str(box / ".." / ".." / "kopitiam.json"), "relative/text.txt"):
        out = call("kopitiam_send", {"text": "", "to": ["user"], "text_file": path}, who=me)
        assert out.startswith("错误：text_file 必须是 ") and "outbox" in out, out
    assert call("kopitiam_send", {"text": "也有正文", "text_file": str(box / "text.txt")}, who=me) == \
        "错误：text 和 text_file 只能用一个"
    assert call("kopitiam_send", {"text": "", "text_file": str(box / "nope.txt")}, who=me).startswith(
        "错误：找不到 text_file")
    (box / "long.txt").write_text("长" * 4001, encoding="utf-8")
    out = call("kopitiam_send", {"text": "", "to": ["user"], "text_file": str(box / "long.txt")}, who=me)
    assert out.startswith("错误：消息太长（4001 字 > 4000）")
    with closing(db.connect()) as c:
        assert c.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1


# ---- 验收 6：附件 ----


def test_6_attachments_are_copied_into_the_bridge(server, proj, home):
    me = caller(A, proj)
    call("kopitiam_whoami", who=me)
    src = home / "plan.md"
    src.write_text("# 计划\n先改登录页", encoding="utf-8")
    Chat().send(db.user_id(), "附件给你", ["claude@Def"], [str(src)])

    out = call("kopitiam_read", who=me)
    paths = re.findall(r"📎 (.+) \(", out)
    assert len(paths) == 1, out
    shared = Path(paths[0])
    assert shared.parent == bridge.bridge_dir() / "files" and shared.name.startswith("000001_0_plan")
    assert shared.read_text(encoding="utf-8") == "# 计划\n先改登录页"
    # 再输出一次不重复复制；history 里也是副本的路径
    assert re.findall(r"📎 (.+) \(", call("kopitiam_history", who=me)) == [str(shared)]
    assert len(list((bridge.bridge_dir() / "files").iterdir())) == 1

    # 原生的 agent 照旧看到 FILES_DIR 里的路径
    native = db.claim("claude", cwd=str(home), name="N", pid=os.getpid())
    Chat().send(db.user_id(), "也给你", ["N"], [str(src)])
    assert str(home / "files") in Chat().read(native)

    # 桥接身份发出去的附件：按原来的逻辑复制进 FILES_DIR
    box = bridge.bridge_dir() / "outbox" / "aa11"
    box.mkdir()
    (box / "log.txt").write_text("日志", encoding="utf-8")
    assert call("kopitiam_send", {"text": "日志", "to": ["user"], "files": [str(box / "log.txt")]}, who=me).endswith(
        "（附件 1 个）")
    with closing(db.connect()) as c:
        path = c.execute("SELECT path FROM attachments ORDER BY id DESC").fetchone()[0]
    assert Path(path).parent == home / "files" and (box / "log.txt").is_file()


def test_bridge_attachments_only_accept_shared_file_areas(server, proj, home):
    root = bridge.bridge_dir()
    outside = home / "local-only.txt"
    outside.write_text("local", encoding="utf-8")
    args = {"text": "附件", "to": ["user"]}

    for who in (caller(A, proj), None):
        for path in (outside, root / "outbox" / ".." / "kopitiam.json", Path("local-only.txt")):
            out = call("kopitiam_send", args | {"files": [str(path)]}, who=who)
            assert out.startswith("错误：files 必须是 "), out
    with closing(db.connect()) as c:
        assert c.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0

    for folder in ("outbox", "files", "exports"):
        allowed = root / folder / "attachment.txt"
        allowed.write_text("shared", encoding="utf-8")
        assert call("kopitiam_send", args | {"files": [str(allowed)]}).endswith("（附件 1 个）")


def directory_link(link: Path, target: Path) -> None:
    if os.name == "nt":
        subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


def test_bridge_file_guard_rejects_links_out_of_shared_area(server, home):
    outside = home / "local-only"
    outside.mkdir()
    (outside / "note.txt").write_text("local", encoding="utf-8")
    link = bridge.bridge_dir() / "outbox" / "linked"
    directory_link(link, outside)
    with pytest.raises(ValueError, match="files 必须是"):
        bridge.input_file(str(link / "note.txt"), "files", *bridge.ATTACHMENT_DIRS)


@pytest.fixture
def relay_pair(server, home, monkeypatch):
    guest = home / "guest-state" / "relay"
    monkeypatch.setenv("KOPITIAM_BRIDGE_STATE", str(guest.parent))
    transport = Relay(lambda script: [sys.executable, "-I", "-u", "-c", script])
    monkeypatch.setattr(mcp_server, "_RELAY", transport)
    try:
        transport.sync()
        yield transport, guest
    finally:
        transport.close()


def test_relay_command_lookup_skips_plugin_working_directory(tmp_path, monkeypatch):
    plugin = tmp_path / "plugin"
    installed = tmp_path / "installed"
    name = "cage.exe" if os.name == "nt" else "cage"
    for folder in (plugin, installed):
        folder.mkdir()
        executable = folder / name
        executable.touch()
        executable.chmod(0o755)
    monkeypatch.chdir(plugin)
    monkeypatch.setenv("PATH", os.pathsep.join(("", ".", str(plugin), str(installed))))
    assert relay._cage_executable() == (installed / name).resolve()


def test_relay_oversized_frame_fails_without_waiting_for_a_complete_line(monkeypatch):
    monkeypatch.setattr(relay, "MAX_FRAME", 8)
    process = SimpleNamespace(stdin=io.BytesIO(), stdout=io.BytesIO(b"x" * 20 + b"\n"))
    incoming = queue.Queue()
    result = queue.Queue(maxsize=1)
    incoming.put((b"{}\n", result))
    relay._serve_pipe(process, incoming)
    assert result.get_nowait() is None


def test_relay_recovers_from_malformed_reply_in_background(server, home, monkeypatch):
    guest = home / "guest-state" / "relay"
    monkeypatch.setenv("KOPITIAM_BRIDGE_STATE", str(guest.parent))
    monkeypatch.setattr(relay, "INTERVAL", 0.02)
    monkeypatch.setattr(relay, "MAX_RETRY_INTERVAL", 0.05)
    heartbeat = guest / "sessions" / f"{A}.json"
    heartbeat.parent.mkdir(parents=True)
    heartbeat.write_text(json.dumps({"protocol": 1, "iid": A}), encoding="utf-8")
    malformed = (
        "import json,sys\n"
        "for line in sys.stdin:\n"
        "    reply = {'ok': True} if json.loads(line)['op'] == 'init' else {'sessions': [1], 'events': {}, 'wakes': []}\n"
        "    print(json.dumps(reply), flush=True)\n"
    )
    launches = []

    def command(script):
        launches.append(script)
        return [sys.executable, "-I", "-u", "-c", malformed if len(launches) == 1 else script]

    transport = Relay(command)
    try:
        transport.start()
        deadline = time.monotonic() + 5
        while A not in transport.iids and time.monotonic() < deadline:
            time.sleep(0.02)
        assert A in transport.iids
        assert len(launches) == 2
        assert transport.thread.is_alive()
    finally:
        transport.close()


def test_relay_skips_malformed_snapshot_records_and_linked_host_directory(home):
    root = home / "relay-host"
    records = {
        f"{A}.json": None,
        f"{B}.json": {"age": False, "payload": {"protocol": 1, "iid": B}},
        f"{C}.json": {"age": 0, "payload": {"protocol": 1, "iid": C}},
    }
    assert Relay._save_snapshot(root, "sessions", records) == [f"{C}.json"]
    outside = home / "outside"
    outside.mkdir()
    directory_link(root / "events", outside)
    events = {f"{A}-1.json": {"age": 0, "payload": {"protocol": 1}}}
    assert Relay._save_snapshot(root, "events", events) == []
    assert not list(outside.iterdir())


def test_relay_rejects_linked_session_and_wake_directories(home):
    root = home / "relay-guest"
    outside = home / "outside"
    outside.mkdir()
    root.mkdir()
    (outside / f"{A}.json").write_text(json.dumps({"protocol": 1, "iid": A}), encoding="utf-8")
    linked = root / "linked"
    directory_link(linked, outside)
    with pytest.raises(ValueError, match="links"):
        relay_guest.snapshot(root, "linked", now=time.time(), max_age=60)

    relay_guest.request(root, {"op": "init", "instructions": "", "meta": {"protocol": 1}})
    (root / "sessions" / f"{A}.json").write_text(json.dumps({"protocol": 1, "iid": A}), encoding="utf-8")
    directory_link(root / "wake" / A, outside)
    reply = relay_guest.sync(root, {"wakes": [[A, "test-wake", {"protocol": 1, "id": "test-wake"}]]})
    assert reply["wakes"] == []
    assert not (outside / "test-wake.json").exists()


def test_private_relay_registers_wakes_and_confirms_existing_receipt(relay_pair, proj):
    transport, guest = relay_pair
    me = caller(A, proj) | {"project_key": "project-key"}
    miss = call("kopitiam_whoami", who=me)
    assert miss.startswith("错误：当前会话尚未登记")
    heartbeat = guest / "sessions" / f"{A}.json"
    payload = {"protocol": 1, "iid": A, "wake_ready": True, "busy": False}
    heartbeat.write_text(json.dumps(payload), encoding="utf-8")
    who = call("kopitiam_whoami", who=me)
    assert who.startswith("你是 claude@Def") and "工作目录" not in who
    service.run_once()
    Chat().send(db.user_id(), "relay wake", ["claude@Def"])
    (wake, error), = service.run_once()
    assert error is None
    transport.sync()
    queued = guest / "wake" / A / f"{wake.wake_id}.json"
    assert json.loads(queued.read_text())["id"] == wake.wake_id
    assert wake_files(A) == []
    claude_bridge.remind()
    assert detector.states()[wake.agent_id]["note"].startswith(claude_bridge.PENDING_NOTE)
    payload["wake_taken"] = [wake.wake_id]
    heartbeat.write_text(json.dumps(payload), encoding="utf-8")
    transport.sync()
    claude_bridge.remind()
    assert detector.states()[wake.agent_id]["note"].startswith(claude_bridge.DELIVERED_NOTE)
    event = guest / "events" / f"{A}-1.json"
    event.write_text(json.dumps({"protocol": 1, "iid": A, "type": "user_prompt"}), encoding="utf-8")
    transport.sync()
    assert (bridge.bridge_dir() / "events" / event.name).exists()
    transport.sync()
    assert not event.exists()
    expired = time.time() - bridge.ONLINE_WINDOW - 2
    os.utime(heartbeat, (expired, expired))
    transport.sync()
    assert call("kopitiam_whoami", who=me).startswith("错误：当前会话尚未登记")


def test_private_relay_transfers_files_and_exports_without_host_paths(relay_pair, proj, home):
    _, guest = relay_pair
    me = caller(A, proj)
    (guest / "sessions" / f"{A}.json").write_text(json.dumps({"protocol": 1, "iid": A}), encoding="utf-8")
    call("kopitiam_whoami", who=me)
    outbox = guest / "outbox" / "sample"
    outbox.mkdir()
    (outbox / "note.txt").write_text("words", encoding="utf-8")
    out = call("kopitiam_send", {"text": "", "text_file": "bridge:outbox/sample/note.txt", "to": ["user"],
                                 "files": ["bridge:outbox/sample/note.txt"]}, who=me)
    assert out == "已发送 #1 → user（附件 1 个）"
    invalid = call("kopitiam_send", {"text": "check", "files": [str(home / "outside.txt")]}, who=me)
    assert invalid.startswith("错误：文件必须由当前会话")

    file = home / "attachment.md"
    file.write_text("# host content", encoding="utf-8")
    Chat().send(db.user_id(), "relay attachment", ["claude@Def"], [str(file)])
    out = call("kopitiam_read", who=me)
    (received,) = list((guest / "files").iterdir())
    assert str(received) in out and str(home / "files") not in out
    assert received.read_text() == "# host content"

    transcript = guest / "transcripts" / A / "sess-1.jsonl"
    transcript.parent.mkdir()
    transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "guest text"}}) + "\n")
    out = call("kopitiam_export_context", {"session_file": f"bridge:transcripts/{A}/sess-1.jsonl"}, who=me)
    (exported,) = list((guest / "exports").iterdir())
    assert out.startswith(f"已导出 → {exported}")
    content = exported.read_text(encoding="utf-8")
    assert "guest text" in content and "kopitiam-export-" not in content and str(proj) not in content


# ---- 验收 7：导出 ----


def test_7_export_from_transcript_copy(server, proj):
    me = caller(A, proj)
    call("kopitiam_whoami", who=me)
    transcript = bridge.bridge_dir() / "transcripts" / A / "sess-1.jsonl"
    transcript.parent.mkdir(parents=True)
    lines = [
        {"type": "file-history-snapshot"},
        {"type": "user", "cwd": "/c/Users/admin/Def", "timestamp": "2026-12-05T10:00:00Z",
         "message": {"role": "user", "content": "把登录页改成深色"}},
        {"type": "assistant", "timestamp": "2026-12-05T10:00:05Z",
         "message": {"role": "assistant", "content": [{"type": "text", "text": "好的，已经改成深色了。"}]}},
    ]
    transcript.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")

    out = call("kopitiam_export_context", {"session_file": str(transcript)}, who=me)
    m = re.match(r"已导出 → (.+)\n", out)
    assert m, out
    exported = Path(m.group(1))
    assert exported.parent == bridge.bridge_dir() / "exports" and exported.is_file()
    md = exported.read_text(encoding="utf-8")
    assert "# 上下文导出：claude@Def" in md and "- agent：claude" in md
    assert "把登录页改成深色" in md and "好的，已经改成深色了。" in md
    assert f"kopitiam_send(files=[{exported}])" in out
    assert call("kopitiam_send", {"text": "交接", "to": ["user"], "files": [str(exported)]}, who=me).endswith("（附件 1 个）")

    for path in (proj / "sess-1.jsonl", transcript.with_name("sess-2.jsonl"),
                 transcript.parent.parent / B / transcript.name):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(transcript.read_text(encoding="utf-8"), encoding="utf-8")
        assert call("kopitiam_export_context", {"session_file": str(path)}, who=me).startswith(
            "错误：session_file 必须是 ")

    out = call("kopitiam_export_context", {}, who=me)
    assert out.startswith("错误：没有拿到这次对话的记录文件") and "handoff.md" in out


# ---- 验收 8：兜底身份 ----


def test_8_fallback_identity(server, web):
    out = call("kopitiam_whoami")
    assert out.startswith("你是 claude-app（claude-bridge，") and out.endswith(
        "\n唤醒：不可用（这个客户端只能手动让它看聊天室）")
    assert call("kopitiam_whoami").startswith("你是 claude-app（")  # 一直是同一个
    row = _agent("claude-app")
    assert row["host"] is None and row["thread_id"] is None and db.is_online(row)  # 在线按进程判断
    w = web("/api/wake")["agents"]["claude-app"]
    assert w["reason"] == "这个客户端只能手动让它看聊天室"
    service.run_once()
    web("/api/send", {"text": "@claude-app 看一下"})
    assert service.run_once() == []
    assert call("kopitiam_export_context").startswith("错误：这个客户端没有带上会话信息")
    assert "看一下" in call("kopitiam_read")

    mcp_server.start("claude-bridge", "desk")  # --name 改兜底身份的名字
    assert call("kopitiam_whoami").startswith("你是 desk（claude-bridge，")


# ---- 验收 9：禁用词 ----


def test_9_no_forbidden_words(server, proj, home, web):
    texts: list[str] = [bridge.INSTRUCTIONS, mcp_server.bridge_mcp.instructions or ""]
    root = bridge.bridge_dir()
    texts += [(root / "instructions.md").read_text(encoding="utf-8"), (root / "kopitiam.json").read_text(encoding="utf-8")]

    async def listing():
        async with create_connected_server_and_client_session(mcp_server.bridge_mcp) as client:
            init = await client.initialize()
            return init, (await client.list_tools()).tools

    init, tools = anyio.run(listing)
    texts.append(init.instructions or "")
    for t in tools:
        texts += [t.name, t.description or "", json.dumps(t.inputSchema, ensure_ascii=False)]

    me, other = caller(A, proj), caller(B, proj)
    texts.append(call("kopitiam_whoami", who=me))                     # 没有心跳
    beat(A, wake_ready=False)
    texts.append(call("kopitiam_whoami", who=me))                     # 接收端未就绪
    beat(A, age=30)
    texts.append(call("kopitiam_whoami", who=me))                     # 心跳超时
    beat(A)
    beat(B)
    texts.append(call("kopitiam_whoami", who=me))                     # 可用（服务没在运行）
    texts.append(call("kopitiam_whoami", who=other))
    texts.append(call("kopitiam_who", who=me))
    texts.append(call("kopitiam_whoami", who=me | {"v": 3}))
    texts.append(call("kopitiam_whoami", who=me | {"iid": "坏的 iid"}))
    texts.append(call("kopitiam_whoami", who="不是对象"))  # type: ignore[arg-type]

    gid = Chat().create_group(db.user_id(), "设计", "登录页改版", ["claude@Def"])["id"]
    service.run_once()
    Chat().send(db.user_id(), "@claude@Def 看看这个", group=gid)
    src = home / "a.txt"
    src.write_text("a", encoding="utf-8")
    Chat().send(db.user_id(), "单聊附件", ["claude@Def"], [str(src)])
    Chat().send(db.user_id(), "第三条", ["claude@Def"])
    service.run_once()
    texts += [f.read_text(encoding="utf-8") for f in wake_files(A)]
    texts.append(web("/api/wake")["agents"]["claude@Def"]["note"])
    read = call("kopitiam_read", {"limit": 2}, who=me)
    assert f"kopitiam_history(group={gid})" in read and f"kopitiam_send(group={gid})" in read
    assert "再调用 kopitiam_read" in read
    texts += [read, call("kopitiam_read", who=me), call("kopitiam_read", who=me)]
    texts.append(call("kopitiam_history", {"group": gid}, who=me))
    texts.append(call("kopitiam_history", {"with_agent": "没有这个人"}, who=me))

    box = root / "outbox" / "u9"
    box.mkdir()
    (box / "text.txt").write_text("正文", encoding="utf-8")
    texts += [
        call("kopitiam_send", {"text": "@claude@Def-2 你好"}, who=me),
        call("kopitiam_send", {"text": "大家好", "to": ["all"]}, who=me),
        call("kopitiam_send", {"text": "x", "text_file": str(box / "text.txt")}, who=me),
        call("kopitiam_send", {"text": "", "text_file": str(src)}, who=me),
        call("kopitiam_send", {"text": "", "text_file": str(box / "none.txt")}, who=me),
        call("kopitiam_send", {"text": "x", "to": ["没有这个人"]}, who=me),
        call("kopitiam_send", {"text": "x", "files": [str(home / "none.bin")]}, who=me),
        call("kopitiam_send", {"text": "长" * 4001}, who=me),
        call("kopitiam_send", {"text": "x", "group": 99}, who=me),
        call("kopitiam_rename", {"new_name": "坏 名字"}, who=me),
        call("kopitiam_rename", {"new_name": "claude@Def-2"}, who=me),
        call("kopitiam_switch_identity", {}, who=me),
        call("kopitiam_switch_identity", {"name": "claude@Def-2"}, who=me),
        call("kopitiam_set_cwd", {"path": str(home / "none")}, who=me),
        call("kopitiam_set_cwd", {"path": str(proj)}, who=me),
        call("kopitiam_export_context", {}, who=me),
        call("kopitiam_export_context", {"session_file": str(home / "none.jsonl")}, who=me),
        call("kopitiam_export_context", {"mode": "bad", "session_file": str(src)}, who=me),
        call("kopitiam_whoami"),
        call("kopitiam_export_context"),
        call("kopitiam_rename", {"new_name": "claude@Def-9"}, who=me),
    ]
    agent = dict(_agent("claude@Def-9"))
    beat(A, busy=True, busy_since=datetime.now().astimezone().isoformat())
    texts += [claude_bridge.check({"host": None}), claude_bridge.defer(agent), claude_bridge.PENDING_NOTE,
              claude_bridge.DELIVERED_NOTE, bridge.NO_HEARTBEAT, bridge.NOT_READY, bridge.wake_status(C)]
    found = {t: bad_words(t) for t in texts if t and bad_words(t)}
    assert not found, found


# ---- 验收 10：工具列表 ----


def test_10_tool_list(server):
    async def listing(srv):
        async with create_connected_server_and_client_session(srv) as client:
            return (await client.list_tools()).tools

    tools = {t.name: t for t in anyio.run(listing, mcp_server.bridge_mcp)}
    assert sorted(tools) == sorted("kopitiam_" + n for n in TOOLS)
    for t in tools.values():
        props = t.inputSchema["properties"]
        assert "caller" in props and "caller" not in t.inputSchema.get("required", []), t.name
        assert props["caller"]["description"] == "由系统自动填写，调用时省略。"
        assert t.description
    send = tools["kopitiam_send"].inputSchema
    assert "text_file" in send["properties"] and "text_file" not in send.get("required", [])
    assert send["properties"]["text_file"]["anyOf"][0]["type"] == "string"

    # 原生模式的工具不变：不加前缀、没有 caller
    native = {t.name: t for t in anyio.run(listing, mcp_server.mcp)}
    assert sorted(native) == sorted(TOOLS)
    assert all("caller" not in t.inputSchema.get("properties", {}) for t in native.values())
    assert "text_file" not in native["send"].inputSchema["properties"]


# ---- 第 5 节：清理 ----


def test_cleanup_bridge_dir(server):
    root = bridge.bridge_dir()
    now = time.time()

    def put(path: Path, age: float) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
        os.utime(path, (now - age, now - age))
        return path

    stale_wake = put(root / "wake" / A / "000000000001-1.json", 11 * 60)
    fresh_wake = put(root / "wake" / A / "000000000002-1.json", 60)
    put(root / "sessions" / f"{A}.json", 5)
    gone_session = put(root / "sessions" / f"{B}.json", 25 * 3600)
    gone_wake = put(root / "wake" / B / "000000000003-2.json", 60)
    orphan = root / "wake" / C
    orphan.mkdir()
    os.utime(orphan, (now - 25 * 3600, now - 25 * 3600))
    old_file = put(root / "files" / "000001_0_a.txt", 31 * 86400)
    new_file = put(root / "files" / "000002_0_b.txt", 86400)
    old_export = put(root / "exports" / "export_old.md", 31 * 86400)
    stale_tmp = put(root / "events" / f".{A}-9.json.x.tmp", 2 * 86400)
    event = put(root / "events" / f"{A}-10.json", 2 * 86400)

    claude_bridge.cleanup()
    assert not stale_wake.exists() and fresh_wake.exists()
    assert not gone_session.exists() and not gone_wake.parent.exists() and not orphan.exists()
    assert (root / "sessions" / f"{A}.json").exists()
    assert not old_file.exists() and new_file.exists() and not old_export.exists()
    assert not stale_tmp.exists() and event.exists()
    assert (root / "outbox").is_dir() and (root / "transcripts").is_dir()  # 那边的目录不动


# ---- 命令行入口：kopitiam mcp --kind claude-bridge ----


def test_cli_starts_bridge_server_over_stdio(home, proj):
    import sys

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=sys.executable, args=["-m", "kopitiam.cli", "mcp", "--kind", "claude-bridge"],
                                   env=dict(os.environ), cwd=str(home))
    beat(A)

    async def go():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
            await client.initialize()
            names = sorted(t.name for t in (await client.list_tools()).tools)
            me = (await client.call_tool("kopitiam_whoami", {"caller": caller(A, proj)})).content[0].text
            fallback = (await client.call_tool("kopitiam_whoami", {})).content[0].text
            return names, me, fallback

    names, me, fallback = anyio.run(go)
    assert names == sorted("kopitiam_" + n for n in TOOLS)
    assert me.startswith("你是 claude@Def（claude-bridge，") and "\n唤醒：可用" in me
    assert fallback.startswith("你是 claude-app（claude-bridge，")
    assert (home / "bridge" / "kopitiam.json").is_file()
