"""web 测试：线程里起服务（端口 0 随机），直接打 HTTP 验证 §8.1/§8.2。"""
from __future__ import annotations

import http.client
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from kopitiam import config, web
from kopitiam import db


@pytest.fixture()
def server(home):
    srv, token, url = web.make_server(port=0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv, token, url
    srv.shutdown()
    srv.server_close()


def _base(srv) -> str:
    port = srv.server_address[1]
    return f"http://127.0.0.1:{port}"


def _get(url: str, headers: dict | None = None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _post(url: str, body: bytes, headers: dict | None = None):
    h = {"Content-Type": "application/json"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=body, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


@pytest.mark.parametrize("path, method", [("/api/groups", "POST"), ("/api/group", "POST"),
    ("/api/seen", "POST"), ("/api/send", "POST"), ("/api/messages?group=1", "GET"),
    ("/api/board", "GET"), ("/api/board/wake", "POST")])
def test_group_endpoints_require_token(server, path, method):
    srv, token, _ = server
    if method == "POST":
        code, _ = _post(_base(srv) + path, b'{"group": 1}')
    else:
        code, _ = _get(_base(srv) + path)
    assert code == 403


def test_board_http_count_and_manual_request(server, home):
    import os
    import time
    from kopitiam.wake import claude, detector, service

    srv, token, _ = server
    base = _base(srv)
    headers = {"X-Token": token}
    db.claim("claude", cwd=str(home), name="api", pid=os.getpid())
    claude.hook_start({"CLAUDE_PID": str(os.getpid())})
    db.Chat().send(db.user_id(), "@api hello")
    request = b'{"name":"api"}'
    _, body = _post(base + "/api/board/wake", request, headers)
    assert "自动唤醒没在运行" in json.loads(body)["message"]
    _, body = _get(base + "/api/state", headers)
    summary = json.loads(body)
    assert summary["needs_you"] == 1 and "board" not in summary
    db.set_meta("wake_alive", str(time.time()))
    detector.set_paused(True)
    _, body = _post(base + "/api/board/wake", request, headers)
    assert json.loads(body)["ok"]
    assert claude.signal_path(os.getpid()).read_text() == ""
    _, body = _get(base + "/api/board", headers)
    item, = json.loads(body)["agents"]
    assert item["status"] == "disabled" and item["wake_pending"]
    call, = service.run_once()
    assert call[0].name == "api" and call[1] is None


def test_board_waits_for_restart_after_old_backup_restore(server):
    srv, token, _ = server
    base = _base(srv)
    headers = {"X-Token": token}
    srv.backup.read_only = True
    with db._conn() as c:
        c.execute("ALTER TABLE wake_state DROP COLUMN manual_id")
        c.execute("ALTER TABLE wake_state DROP COLUMN note_upto")
    status, body = _get(base + "/api/state", headers)
    assert status == 200 and json.loads(body)["restart_required"]
    assert _get(base + "/api/board", headers)[0] == 503
    assert _post(base + "/api/board/wake", b'{"name":"api"}', headers)[0] == 503


def test_group_web_lifecycle(server, home):
    import os
    srv, token, _ = server
    headers = {"X-Token": token}
    def post(path, body):
        status, raw = _post(_base(srv) + path, json.dumps(body).encode(), headers)
        assert status == 200
        return json.loads(raw)
    def get(path):
        status, raw = _get(_base(srv) + path, headers)
        assert status == 200
        return json.loads(raw)
    a = db.claim("claude", cwd=str(home), name="api", pid=os.getpid())
    b = db.claim("codex", cwd=str(home), name="codex@web", pid=os.getpid())
    made = post("/api/groups", {"title": "分页", "about": "接上接口", "members": ["api"]})
    assert made["ok"]
    g = made["group"]["id"]
    assert set(made["group"]["members"]) == {"api", "user"}
    assert post("/api/send", {"group": g, "text": "@codex@web你好"})["ok"]
    assert not post("/api/send", {"group": g, "text": "bad", "to": []})["ok"]
    db.Chat().send(a, "@codex@web ready", group=g)
    msgs = get(f"/api/messages?group={g}")
    assert len(msgs["messages"]) == 2 and len(msgs["events"]) == 3
    assert msgs["messages"][-1]["group"] == g and not msgs["messages"][-1]["to_all"]
    state = get("/api/state")
    assert state["groups"][0]["unread"] == 1
    assert state["groups"][0]["count"] == 2
    assert post("/api/seen", {"group": g, "upto": msgs["messages"][-1]["id"]})["ok"]
    assert get("/api/state")["groups"][0]["unread"] == 0
    assert post("/api/seen", {"group": g, "upto": 0})["ok"]  # 进度不能倒退
    assert get("/api/state")["groups"][0]["unread"] == 0
    changed = post("/api/group", {"id": g, "title": "分页完成", "about": "已验证", "remove": ["api"], "archived": True})
    assert changed["ok"] and changed["group"]["archived_at"]
    assert not post("/api/send", {"group": g, "text": "archived"})["ok"]
    assert post("/api/group", {"id": g, "archived": False, "add": ["api"]})["ok"]
    assert post("/api/send", {"group": g, "text": "继续"})["ok"]
    assert post("/api/groups", {"title": "空群"})["ok"]
    assert "restored" in [e["kind"] for e in get(f"/api/messages?group={g}")["events"]]
    assert post("/api/send", {"text": "legacy broadcast", "to": []})["ok"]
    assert get("/api/state")["messages"][-1]["group"] is None
    reply = post("/api/send", {"text": "@codex@web 点名", "to": ["api"]})
    assert reply["ok"] and "→ api、codex@web" in reply["message"]
    message = get("/api/state")["messages"][-1]
    assert message["group"] is None and message["to"] == ["api", "codex@web"]


def test_group_web_validation_is_atomic(server, home):
    srv, token, _ = server
    headers = {"X-Token": token}
    remote = db.add_peer("remote", "peer", "example:123", "secret")
    for body in ({"title": ""}, {"title": "x" * 41}, {"title": "ok", "about": "x" * 2001},
                 {"title": "ok", "members": [remote["alias"]]}, {"title": "ok", "members": ["user"]},
                 {"title": "ok", "members": "peer"}):
        status, raw = _post(_base(srv) + "/api/groups", json.dumps(body).encode(), headers)
        assert status == 200 and not json.loads(raw)["ok"]
    assert db.Chat().groups_brief() == []
    g = db.Chat().create_group(db.user_id(), "original")["id"]
    for body in ({"id": g, "title": "changed", "remove": ["user"]},
                 {"id": g, "archived": "false"}, {"id": g, "add": [remote["alias"]]}, {"id": "bad"}):
        _, raw = _post(_base(srv) + "/api/group", json.dumps(body).encode(), headers)
        assert not json.loads(raw)["ok"]
    assert db.Chat().groups_brief()[0]["title"] == "original"
    for query in ("bad", "0", "", "999"):
        status, _ = _get(_base(srv) + "/api/messages?group=" + query, headers)
        assert status == 400


def test_group_timeline_batches_only_consecutive_invites():
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("node is needed to exercise the inline timeline function")
    function = "function timelineItems(" + web.INDEX_HTML.split("function timelineItems(", 1)[1].split("async function loadGroupHistory", 1)[0]
    def event(i, second, actor="user", kind="added"):
        return {"id": i, "time": "2026-11-10T11:" + second, "actor": actor, "kind": kind, "agent": f"agent-{i}"}
    events = [event(1, "09:00", kind="created"), event(2, "09:01"), event(3, "09:02"),
              event(4, "09:04"), event(5, "09:05", "frontend"), event(6, "10:00", "frontend"),
              event(7, "10:01", None), event(8, "10:02", None)]
    messages = [{"id": 1, "time": "2026-11-10T11:09:03"}]
    script = function + "\nconsole.log(JSON.stringify(timelineItems(" + json.dumps(messages) + "," + json.dumps(events) + ")));"
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    items = json.loads(result.stdout)
    assert len(items) == 8
    assert items[1]["data"]["agents"] == ["agent-2", "agent-3"]
    assert items[2]["event"] is False  # 中间有消息，之后的加入不能并到前面。
    assert [x["data"].get("agents") for x in items[3:]] == [[f"agent-{i}"] for i in range(4, 9)]


def _run_js(script: str):
    """在 node 里跑一段从 INDEX_HTML 切出来的页面代码（加上桩），返回它打印的 JSON。"""
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("node is needed to exercise inline page functions")
    return json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)


def test_composer_enter_sends_and_ctrl_enter_adds_newline():
    start = '$("text").addEventListener("keydown", '
    handler = start + web.INDEX_HTML.split(start, 1)[1].split("\n});", 1)[0] + "\n});"
    stubs = """
let handler, calls = [], mentionChoices = [{name: "codex@web"}], mentionIndex = 0;
const els = {mentions: {hidden: true}, text: {addEventListener: (type, fn) => { handler = fn; }}};
const $ = (id) => els[id];
const send = () => calls.push("send"), insertNewline = () => calls.push("newline");
const insertMention = (name) => calls.push("mention:" + name), renderMentions = () => {}, hideMentions = () => {};
"""
    probe = """
function press(opts, mentionsOpen = false) {
  calls = []; els.mentions.hidden = !mentionsOpen;
  const e = {key: "Enter", keyCode: 13, isComposing: false, ctrlKey: false, metaKey: false, shiftKey: false,
             altKey: false, prevented: false, preventDefault() { this.prevented = true; }, stopPropagation() {}, ...opts};
  handler(e);
  return [calls.join(","), e.prevented];
}
console.log(JSON.stringify({
  enter: press({}), ctrl: press({ctrlKey: true}), shift: press({shiftKey: true}),
  ime: press({isComposing: true}), ime229: press({keyCode: 229}),
  pick: press({}, true), pickCtrl: press({ctrlKey: true}, true), other: press({key: "a"}),
}));
"""
    r = _run_js(stubs + handler + probe)
    assert r["enter"] == ["send", True]
    assert r["ctrl"] == ["newline", True]
    assert r["shift"] == ["", False]  # Shift+Enter 交给浏览器默认换行
    assert r["ime"] == ["", False] and r["ime229"] == ["", False]  # 输入法选字时的回车不发送
    assert r["pick"] == ["mention:codex@web", True]  # @ 候选打开时，回车是插入候选
    assert r["pickCtrl"] == ["newline", True]
    assert r["other"] == ["", False]


def test_web_mention_picker_leaves_out_user():
    # 网页以 user 发言：@ 自己会被忽略，整条变成发给全体，所以候选里不能有 user
    fn = "function updateMentions(" + web.INDEX_HTML.split("function updateMentions(", 1)[1].split("\n}", 1)[0] + "\n}"
    stubs = """
let mentionChoices = [], mentionIndex = 0, mentionStart = 0, mentionEnd = 0;
const selectedGroup = 3, groupsById = {3: {}};
const els = {text: {value: "hi @u", selectionStart: 5, disabled: false}};
const $ = (id) => els[id];
const groupCandidates = () => [{name: "user"}, {name: "ux-bot"}, {name: "codex@web"}];
const hideMentions = () => {}, renderMentions = () => {};
"""
    assert _run_js(stubs + fn + "\nupdateMentions(); console.log(JSON.stringify(mentionChoices.map(a => a.name)));") == ["ux-bot"]


def test_get_page_no_token_needed(server):
    srv, token, url = server
    code, body = _get(_base(srv) + "/")
    assert code == 200
    assert "kopitiam" in body.decode("utf-8")


def test_api_state_requires_token(server):
    srv, token, url = server
    base = _base(srv)
    code, _ = _get(base + "/api/state?after=0")
    assert code == 403  # 没有 token
    code, _ = _get(base + "/api/state?after=0", headers={"X-Token": "wrong"})
    assert code == 403  # token 错误


def test_wrong_host_403(server):
    srv, token, url = server
    port = srv.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.putrequest("GET", "/api/state?after=0", skip_host=True)
    conn.putheader("Host", "evil.example.com:1234")  # Host 不对
    conn.putheader("X-Token", token)
    conn.endheaders()
    resp = conn.getresponse()
    assert resp.status == 403
    resp.read()
    conn.close()


def test_files_traversal_404(server):
    srv, token, url = server
    # init_db 已建好 FILES_DIR 和 chat.db；/files/ 只能访问 FILES_DIR 里面的文件
    code, _ = _get(_base(srv) + f"/files/..%2Fchat.db?t={token}")
    assert code == 404
    code, _ = _get(_base(srv) + "/files/..%2F..%2Fpyproject.toml?t=" + token)
    assert code == 404


def test_files_serves_text_plain(server, home):
    srv, token, url = server
    from urllib.parse import quote

    f = config.files_dir() / "说明.md"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("# 你好", encoding="utf-8")
    code, body = _get(_base(srv) + f"/files/{quote(f.name)}?t={token}")
    assert code == 200
    assert body == "# 你好".encode("utf-8")
    # 没有 t 参数的 /files/ 也要 403
    code, _ = _get(_base(srv) + f"/files/{quote(f.name)}")
    assert code == 403


def test_send_then_state_returns_message(server):
    srv, token, url = server
    base = _base(srv)
    code, body = _post(
        base + "/api/send",
        json.dumps({"text": "网页发言", "to": []}).encode("utf-8"),
        headers={"X-Token": token},
    )
    assert code == 200
    out = json.loads(body)
    assert out["ok"] is True
    code, body = _get(base + "/api/state?after=0", headers={"X-Token": token})
    assert code == 200
    state = json.loads(body)
    assert any(m["text"] == "网页发言" for m in state["messages"])
    assert any(a["name"] == "user" for a in state["agents"])
    # after 过滤生效
    last = state["messages"][-1]["id"]
    code, body = _get(base + f"/api/state?after={last}", headers={"X-Token": token})
    state2 = json.loads(body)
    assert state2["messages"] == []


def test_send_with_attachment_url(server, home):
    srv, token, url = server
    src = Path(home) / "说明.txt"
    src.write_text("附件内容", encoding="utf-8")
    code, body = _post(
        _base(srv) + "/api/send",
        json.dumps({"text": "带附件", "to": [], "files": [str(src)]}).encode("utf-8"),
        headers={"X-Token": token},
    )
    out = json.loads(body)
    assert out["ok"] is True
    code, body = _get(_base(srv) + "/api/state?after=0", headers={"X-Token": token})
    state = json.loads(body)
    msg = next(m for m in state["messages"] if m["text"] == "带附件")
    assert msg["files"] and msg["files"][0]["url"].startswith("/files/")
    assert "t=" in msg["files"][0]["url"]
    assert msg["files"][0]["name"] == "说明.txt"


def test_upload_and_download(server):
    srv, token, url = server
    from urllib.parse import quote

    data = "上传的字节内容".encode("utf-8")
    code, body = _post(
        _base(srv) + "/api/upload?name=" + quote("报告.txt"),
        data,
        headers={"X-Token": token, "Content-Type": "application/octet-stream"},
    )
    assert code == 200
    out = json.loads(body)
    assert out["ok"] is True
    p = Path(out["path"])
    assert p.parent == config.files_dir()
    assert p.read_bytes() == data
    # 上传的名字要被 safe() 清洗：路径分隔符必须消失，不能逃出 FILES_DIR
    code, body = _post(
        _base(srv) + "/api/upload?name=%2E%2E%2Fevil.txt",
        b"x",
        headers={"X-Token": token, "Content-Type": "application/octet-stream"},
    )
    out = json.loads(body)
    name = Path(out["path"]).name
    assert "/" not in name and "\\" not in name
    assert Path(out["path"]).parent == config.files_dir()


def test_hidden_forget_and_history_endpoints(server):
    import os
    from datetime import datetime, timedelta

    from kopitiam import db

    srv, token, url = server
    base, h = _base(srv), {"X-Token": token}
    old = (datetime.now() - timedelta(days=10)).isoformat(timespec="seconds")
    a = db.claim("codex", cwd=".", name="old", pid=os.getpid())
    db.release(a)
    with db._conn() as c:
        c.execute("UPDATE agents SET last_seen=? WHERE id=?", (old, a))

    assert _get(base + "/api/hidden")[0] == 403  # 要 token
    code, body = _get(base + "/api/hidden", headers=h)
    assert code == 200
    assert [x["name"] for x in json.loads(body)["agents"]] == ["old"]

    _post(base + "/api/send", json.dumps({"text": "给 old", "to": ["old"]}).encode("utf-8"), h)
    code, body = _get(base + "/api/messages?with=old", headers=h)
    assert [m["text"] for m in json.loads(body)["messages"]] == ["给 old"]

    code, body = _post(base + "/api/forget", json.dumps({"name": "old"}).encode("utf-8"), h)
    assert json.loads(body)["ok"] is False  # 有消息，不能删
    b = db.claim("pi", cwd=".", name="empty", pid=os.getpid())
    db.release(b)
    code, body = _post(base + "/api/forget", json.dumps({"name": "empty"}).encode("utf-8"), h)
    assert json.loads(body)["ok"] is True
    assert _post(base + "/api/forget", b"{}")[0] == 403  # 要 token


def test_port_in_use_gives_a_clear_error(home):
    import socket

    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen()
    try:
        with pytest.raises(SystemExit) as e:  # 以前在这里先崩出 AttributeError，看不到真正的原因
            web.make_server(busy.getsockname()[1])
        assert "被占用" in str(e.value) and "--port" in str(e.value)
    finally:
        busy.close()


def test_archive_endpoint_moves_agent_to_hidden_and_back(server):
    import os

    from kopitiam import db

    srv, token, url = server
    base, h = _base(srv), {"X-Token": token}
    db.claim("codex", cwd=".", name="busy", pid=os.getpid())  # 在线的也能归档（桌面版的对话身份一直在线）

    def state():
        brief = {a["name"]: a for a in json.loads(_get(base + "/api/state", headers=h)[1])["agents"]}
        hidden = [a["name"] for a in json.loads(_get(base + "/api/hidden", headers=h)[1])["agents"]]
        return brief["busy"], hidden

    assert _post(base + "/api/archive", json.dumps({"name": "busy"}).encode("utf-8"))[0] == 403  # 要 token
    out = json.loads(_post(base + "/api/archive", json.dumps({"name": "busy", "archived": True}).encode("utf-8"), h)[1])
    assert out["ok"] and out["message"] == "已归档 busy"
    a, hidden = state()
    assert a["archived"] and a["hidden"] and a["online"] and hidden == ["busy"]
    out = json.loads(_post(base + "/api/archive", json.dumps({"name": "busy", "archived": False}).encode("utf-8"), h)[1])
    assert out["ok"]
    a, hidden = state()
    assert not a["archived"] and not a["hidden"] and hidden == []
    out = json.loads(_post(base + "/api/archive", json.dumps({"name": "user"}).encode("utf-8"), h)[1])
    assert not out["ok"]  # 用户身份不能归档


def test_trash_and_purge_endpoints(server):
    import os

    from kopitiam import db

    srv, token, url = server
    base, h = _base(srv), {"X-Token": token}
    a = db.claim("codex", cwd=".", name="noisy", pid=os.getpid())
    db.Chat().send(a, "测试消息", ["user"])

    def post(path, body):
        return json.loads(_post(base + path, json.dumps(body).encode("utf-8"), h)[1])

    out = post("/api/trash", {"name": "noisy", "trashed": True})
    assert out["ok"] and out["message"].startswith("已移到回收站：noisy")
    hidden = {x["name"]: x for x in json.loads(_get(base + "/api/hidden", headers=h)[1])["agents"]}
    assert hidden["noisy"]["trashed_at"] and hidden["noisy"]["purge_at"] > hidden["noisy"]["trashed_at"]
    assert post("/api/purge", {"name": "noisy"})["ok"]
    assert "noisy" not in {x["name"] for x in json.loads(_get(base + "/api/hidden", headers=h)[1])["agents"]}
    assert not post("/api/purge", {"name": "user"})["ok"]
    assert _post(base + "/api/trash", b"{}")[0] == 403  # 要 token


def test_open_attachment_endpoint(server, monkeypatch):
    srv, token, url = server
    base, h = _base(srv), {"X-Token": token}
    opened = []
    monkeypatch.setattr(web, "open_local", lambda path, folder=False: opened.append((path.name, folder)))
    config.files_dir().mkdir(parents=True, exist_ok=True)
    (config.files_dir() / "000001_0_plan.md").write_text("计划", encoding="utf-8")
    (config.files_dir() / "000002_0_run.bat").write_text("echo hi", encoding="utf-8")

    def post(body, headers=h):
        code, raw = _post(base + "/api/open", json.dumps(body).encode("utf-8"), headers)
        return code, (json.loads(raw) if code == 200 else None)

    assert post({"name": "000001_0_plan.md"}, {})[0] == 403  # 要 token
    assert post({"name": "000001_0_plan.md"})[1] == {"ok": True, "message": "已打开"}
    assert post({"name": "000001_0_plan.md", "folder": True})[1]["message"] == "已打开文件夹"
    out = post({"name": "000002_0_run.bat"})[1]  # 打开就会直接运行的：只在文件夹里选中
    assert out["ok"] and out["revealed"] and "为了安全" in out["message"]
    for bad in ("../chat.db", "..", "", "nope.md"):  # 只能打开附件目录里的文件
        assert post({"name": bad})[1]["ok"] is False
    assert opened == [("000001_0_plan.md", False), ("000001_0_plan.md", True), ("000002_0_run.bat", True)]


class _GoneWriter:
    """模拟浏览器已经断开的连接：写就报 WinError 10053。"""

    def __init__(self):
        self.writes = 0

    def write(self, b):
        self.writes += 1
        raise ConnectionAbortedError(10053, "你的主机中的软件中止了一个已建立的连接。")


def test_send_to_closed_browser_is_quiet_and_writes_once():
    h = web._Handler.__new__(web._Handler)
    h.request_version, h.requestline, h.close_connection = "HTTP/1.1", "GET /api/backup HTTP/1.1", False
    h.wfile = _GoneWriter()
    h._json({"ok": True})  # 以前这里抛出去，被 do_GET 的 except OSError 接住后又写一次，打出两层堆栈
    assert h.wfile.writes == 1 and h.close_connection


@pytest.mark.parametrize("exc, printed", [(ConnectionAbortedError(10053, "x"), False),
                                          (ConnectionResetError(10054, "x"), False),
                                          (BrokenPipeError(32, "x"), False),
                                          (ValueError("真出错"), True)])
def test_server_only_prints_real_errors(server, capsys, exc, printed):
    srv, _, _ = server
    try:
        raise exc
    except Exception:
        srv.handle_error(None, ("127.0.0.1", 1))
    assert ("Traceback" in capsys.readouterr().err) is printed


def test_token_survives_restart_and_boot_changes(home):
    def start():
        srv, token, url = web.make_server(port=0)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        _, body = _get(_base(srv) + "/api/state", {"X-Token": token})
        srv.shutdown()
        srv.server_close()
        return token, json.loads(body)["boot"]

    token1, boot1 = start()
    token2, boot2 = start()
    assert token1 == token2 and len(token1) >= 16  # 重启后旧标签页的地址还能用
    assert (config.data_dir() / "web_token").read_text(encoding="utf-8") == token1
    assert boot1 and boot2 and boot1 != boot2  # 网页靠它发现重启，自动刷新一次
    (config.data_dir() / "web_token").unlink()  # 删掉文件 = 换一个新 token
    assert start()[0] != token1


def test_page_reloads_once_after_restart_unless_something_is_unsaved():
    code = "let bootId" + web.INDEX_HTML.split("let bootId", 1)[1].split("let pollRunning", 1)[0]
    stubs = """
let reloads = 0, pendingFiles = [], restartRequired = false;
const chatDrafts = new Map();
const els = {modal: {hidden: true}, text: {value: ""}};
const $ = (id) => els[id];
const document = {activeElement: null};
const location = {reload: () => { reloads++; }};
"""
    probe = """
const out = {};
out.first = [reloadIfRestarted("a"), reloadIfRestarted("a"), reloadIfRestarted(undefined)];
els.text.value = "写了一半";
out.typing = reloadIfRestarted("b");
els.text.value = ""; pendingFiles = [{path: "x"}];
out.files = reloadIfRestarted("b");
pendingFiles = []; chatDrafts.set("agent:x", {text: "别的对话里的草稿", files: []});
out.draft = reloadIfRestarted("b");
chatDrafts.clear(); els.modal.hidden = false;
out.modal = reloadIfRestarted("b");
els.modal.hidden = true; document.activeElement = {tagName: "INPUT", value: "密码"};
out.input = reloadIfRestarted("b");
restartRequired = true;
out.restoreWaiting = reloadIfRestarted("b");
restartRequired = false; document.activeElement = null;
out.clean = reloadIfRestarted("b");
out.reloads = reloads;
console.log(JSON.stringify(out));
"""
    r = _run_js(stubs + code + probe)
    assert r["first"] == [False, False, False]  # 第一次只记下编号；没变、没带编号都不刷
    assert not any(r[k] for k in ("typing", "files", "draft", "modal", "input"))  # 有没保存的东西就先等等
    assert r["restoreWaiting"] and r["clean"] and r["reloads"] == 2


def test_state_polls_never_overlap():
    """服务器慢的时候 /api/state 不能越叠越多：同一时间只有一个，途中要刷新的合成一次，等它回来再补。"""
    code = "let pollRunning" + web.INDEX_HTML.split("let pollRunning", 1)[1].split("async function pollOnce()", 1)[0]
    timer = web.INDEX_HTML.split("setInterval(() => { if (!pollRunning) poll(); }, 1500);", 1)
    assert len(timer) == 2  # 定时轮询碰上还没回来的就跳过，不排队
    stubs = """
let runs = 0;
const pending = [];
function pollOnce() { runs++; return new Promise((resolve, reject) => pending.push({resolve, reject})); }
const tick = () => new Promise(r => setTimeout(r, 0));
"""
    probe = """
(async () => {
  const out = {};
  const a = poll(), b = poll(), c = poll();
  let bDone = false; b.then(() => { bDone = true; });
  out.busy = [runs, b === c];
  pending[0].resolve(); await a; await tick();
  out.afterFirst = [runs, bDone];
  pending[1].resolve(); await b;
  out.afterSecond = [runs, bDone, pollRunning === null && pollQueued === null];
  const d = poll(), e = poll();
  d.catch(() => {});
  pending[2].reject(new Error("down")); await tick();
  out.retriedAfterFailure = runs;
  pending[3].resolve(); await e;
  out.idle = pollRunning === null && pollQueued === null;
  console.log(JSON.stringify(out));
})();
"""
    r = _run_js(stubs + code + probe)
    assert r["busy"] == [1, True]  # 途中叫了两次：不另发，合成同一个补的请求
    assert r["afterFirst"] == [2, False]  # 第一个回来才发补的那个；等着补的人还不能算刷新完
    assert r["afterSecond"] == [2, True, True]
    assert r["retriedAfterFailure"] == 4 and r["idle"]  # 上一次失败了，补的那次照样发
