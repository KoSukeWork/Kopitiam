"""SQLite 存储层：建表、连接、身份认领、Chat 业务逻辑。

业务逻辑都放在 Chat 里（第一个业务参数是 me: int，即 agent id），MCP 工具和网页都是薄包装。
所有时间戳用本地时间 ISO 字符串（精确到秒）；消息里只存 sender_id，显示时再取当前名字。
写操作都放在 BEGIN IMMEDIATE ... COMMIT 里，方法失败返回以「错误：」开头的文本，不抛异常
（身份认领 claim 除外——它在进程启动时调用，失败要直接退出）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

import psutil

from . import bridge
from .config import (
    FILE_MAX,
    FILES_MAX,
    FORWARD_EXTRA,
    PEER_ONLINE_WINDOW,
    PURGE_AFTER,
    TEXT_MAX,
    TRASH_KEEP,
    WHO_WINDOW,
    data_dir,
    db_path,
    files_dir,
    norm,
    safe,
    valid_name,
)

# 12：曾用于 agy 托管（acp_sessions 表），已撤回；版本号不回退，免得 12 版做的备份恢复时被当成「更新版本」拒绝
SCHEMA_VERSION = "14"  # 14：记录实际发出的唤醒编号

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS agents(
  id         INTEGER PRIMARY KEY,
  name       TEXT NOT NULL UNIQUE COLLATE NOCASE,
  kind       TEXT NOT NULL,
  cwd        TEXT NOT NULL,
  launch_cwd TEXT NOT NULL,
  pid        INTEGER,
  pid_ctime  REAL,
  last_read  INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  last_seen  TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS messages(
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  sender_id  INTEGER NOT NULL REFERENCES agents(id),
  to_ids     TEXT NOT NULL,
  text       TEXT NOT NULL,
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS attachments(
  id         INTEGER PRIMARY KEY,
  message_id INTEGER NOT NULL REFERENCES messages(id),
  path       TEXT NOT NULL,
  orig_name  TEXT NOT NULL,
  size       INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS peers(
  id         INTEGER PRIMARY KEY,
  node_id    TEXT NOT NULL UNIQUE,
  name       TEXT NOT NULL,
  address    TEXT NOT NULL,
  secret     TEXT NOT NULL,
  agent_id   INTEGER NOT NULL REFERENCES agents(id),
  created_at TEXT NOT NULL,
  last_ok    REAL);
CREATE TABLE IF NOT EXISTS outbox(
  id         INTEGER PRIMARY KEY,
  message_id INTEGER NOT NULL REFERENCES messages(id),
  peer_id    INTEGER NOT NULL REFERENCES peers(id),
  status     TEXT NOT NULL DEFAULT 'pending',
  tries      INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  next_try   REAL NOT NULL DEFAULT 0,
  updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS wake_state(
  agent_id    INTEGER PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
  enabled     INTEGER NOT NULL DEFAULT 1,
  seen_upto   INTEGER NOT NULL DEFAULT 0,
  woken_upto  INTEGER NOT NULL DEFAULT 0,
  woken_at    REAL,
  note        TEXT);
CREATE TABLE IF NOT EXISTS groups(
  id INTEGER PRIMARY KEY,
  title TEXT NOT NULL,
  about TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  archived_at TEXT);
CREATE TABLE IF NOT EXISTS group_members(
  group_id INTEGER NOT NULL REFERENCES groups(id),
  agent_id INTEGER NOT NULL REFERENCES agents(id),
  added_at TEXT NOT NULL,
  added_by INTEGER REFERENCES agents(id),
  intro_at TEXT,
  PRIMARY KEY(group_id, agent_id));
CREATE TABLE IF NOT EXISTS group_events(
  id INTEGER PRIMARY KEY,
  group_id INTEGER NOT NULL REFERENCES groups(id),
  at TEXT NOT NULL,
  actor_id INTEGER REFERENCES agents(id),
  kind TEXT NOT NULL,
  agent_id INTEGER REFERENCES agents(id),
  detail TEXT);
CREATE TABLE IF NOT EXISTS group_seen(group_id INTEGER PRIMARY KEY REFERENCES groups(id), upto INTEGER NOT NULL);
"""
# peers：配对过的别人的电脑。name = 对方自报的名字；address = 对方团队端口 host:port；
#   secret = 配对时生成的共享密钥（HMAC 签名用）；agent_id = 本机为这个人建的身份（kind='remote'）。
# outbox：发给远端的人的消息，后台线程负责投递；status = pending / sent。
# messages.remote_uid：别人发来的消息的全局 id（「对方 node_id:对方消息 id」），用来去重。
# agents.thread_id：这个身份对应的对话 ID（Codex 每次调用工具都在 _meta.threadId 里带上；其他 agent 为空）。
#   Codex 一个对话一个身份（claim_thread），自动唤醒、导出记录都按它找对话；
#   配置里给了固定名字（--name）时所有对话共用一个身份，这里记的是最近一次调用 kopitiam 的对话。
# agents.title：对话标题（dsh 的插件每次调用都带上，见 wake/dsh_wake.mjs）。Codex 的不存，显示时从
#   ~/.codex/session_index.jsonl 现查（见 _titles）。
# agents.host：托管这个身份的是哪一类进程（Codex 的对话身份、dsh、桥接身份记）：
#   "codex-desktop" = 桌面版。桌面版开着，没加载的对话也叫得醒，所以它重开以后要把这些对话的身份重新接上（adopt）。
#   "dsh" = dsh。dsh 开着就能叫醒它的任何会话，重开以后和桌面版一样接上。
#   "codex-daemon" = 命令行用的共享 daemon。关了窗口它还会把对话留很久，所以 pid 记的是用户开着的命令行窗口
#   （找不到窗口时记那个对话自己的 MCP 进程）。
#   "bridge" = 桥接模式（kopitiam mcp --kind claude-bridge，见 bridge.py）按会话实例认领的身份：thread_id 存 iid，
#   pid 为空，在不在线只看桥接目录里的心跳文件（bridge.online），和进程无关。
# agents.archived_at：用户在网页上手动归档的时间（空 = 没归档）。归档的身份收进「已归档 / 隐藏」子页面，
#   不在 who 里列出、不叫醒、桌面版重开时不接上；消息照常保存。它自己再用 kopitiam（认领身份、调用工具）就自动恢复。
# agents.trashed_at：移进回收站的时间（空 = 不在回收站）。和归档一样不显示、不叫醒；过了 TRASH_KEEP 连同它的消息
#   一起删除（purge_stale）。这期间消息照常显示，可以恢复；它自己再用 kopitiam 也会自动恢复。
# wake_state：自动唤醒的进度（见 wake/detector.py）。seen_upto = 这个 id 及以前的消息
#   已经判断过要不要叫醒；woken_upto = 最近一次叫醒时包含的最大消息 id（agent 读到这里之前不重复叫）；
#   woken_pid = 那次叫醒交给的 agent 进程（agent 换了进程，说明那次多半没送到，可以再叫）；
#   note = 最近一次的结果，给网页显示；enabled = 用户在网页上关掉某个 agent 的自动唤醒时为 0；
#   user_at = 用户最近一次直接在这个 agent 的窗口里发消息的时间（是不是用户发的由适配器判断，见 detector.user_spoke）。
#   manual_id = 网页提交、感知线程消费的手动叫醒编号后缀；note_upto = 最近结果关联的消息 id。
#   woken_id = 最近一次唤醒的完整编号，用来确认同一批消息的哪一次唤醒被接收了。


class _Fail(Exception):
    """业务失败；str(e) 就是返回给调用者的文本（已带「错误：」前缀）。"""


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    """新连接。每个线程用自己的连接；调用方负责 close。"""
    data_dir().mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path(), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def _conn():
    c = connect()
    try:
        yield c
    finally:
        c.close()


def init_db() -> None:
    files_dir().mkdir(parents=True, exist_ok=True)
    with _conn() as c:
        c.executescript(SCHEMA)
        c.execute("BEGIN IMMEDIATE")
        try:
            # v1 → v2：messages 加 remote_uid 列；v3 → v4：agents 加 thread_id 列；v4 → v5：wake_state 加 woken_pid 列；
            # v5 → v6：agents 加 host 列；v6 → v7：agents 加 archived_at 列；v7 → v8：agents 加 trashed_at 列；
            # v8 → v9：agents 加 title 列；v9 → v10：wake_state 加 user_at 列
            # （几个进程可能同时启动，重复加列的错误忽略）
            for table, col, typ in (("messages", "remote_uid", "TEXT"), ("agents", "thread_id", "TEXT"),
                                    ("wake_state", "woken_pid", "INTEGER"), ("agents", "host", "TEXT"),
                                    ("agents", "archived_at", "TEXT"), ("agents", "trashed_at", "TEXT"),
                                    ("agents", "title", "TEXT"), ("wake_state", "user_at", "REAL"),
                                    ("messages", "group_id", "INTEGER"), ("messages", "to_all", "INTEGER"),
                                    ("agents", "last_group", "INTEGER"), ("wake_state", "manual_id", "TEXT"),
                                    ("wake_state", "note_upto", "INTEGER"), ("wake_state", "woken_id", "TEXT")):
                if col not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
                    try:
                        c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
                    except sqlite3.OperationalError as e:
                        if "duplicate column" not in str(e):
                            raise
                    if col == "woken_id":
                        # 旧版按名字认领可能只更新了进程，留下不再属于该身份的桥接会话绑定。
                        c.execute("UPDATE agents SET host=NULL, thread_id=NULL WHERE host=? AND (kind<>? OR pid IS NOT NULL)",
                                  (bridge.HOST, bridge.KIND))
            c.execute("CREATE UNIQUE INDEX IF NOT EXISTS messages_remote_uid ON messages(remote_uid)")
            # 撤回的 agy 托管留下的表：它的外键会挡住永久删除那些 agy 身份，里面也没有别的用处
            c.execute("DROP TABLE IF EXISTS acp_sessions")
            c.execute("CREATE INDEX IF NOT EXISTS messages_group ON messages(group_id, id)")
            c.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (SCHEMA_VERSION,),
            )
            c.execute(
                "INSERT OR IGNORE INTO agents(name, kind, cwd, launch_cwd, pid, pid_ctime,"
                " last_read, created_at, last_seen) VALUES('user', 'human', ?, '', NULL, NULL, 0, ?, ?)",
                (str(Path.home()), now_iso(), now_iso()),
            )
        except BaseException:
            c.execute("ROLLBACK")
            raise
        c.execute("COMMIT")


def get_meta(key: str, default: str | None = None) -> str | None:
    with _conn() as c:
        row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(key: str, value: str) -> None:
    with _conn() as c:
        c.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def node_id() -> str:
    """这台电脑的 kopitiam 的唯一 id（第一次用时生成，存在 meta 里）。"""
    nid = get_meta("node_id")
    if nid is None:
        with _conn() as c:
            c.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('node_id', ?)", (uuid.uuid4().hex,))
        nid = get_meta("node_id")
    return nid


def display_name() -> str:
    """团队里别人看到的我的名字；默认 Windows 用户名。"""
    return get_meta("display_name") or os.environ.get("USERNAME") or socket.gethostname() or "me"


def set_display_name(name: str) -> str:
    name = (name or "").strip()
    if not valid_name(name) or name.lower() == "user":
        return f"错误：名字不合法：{name}（1-32 个字符，字母/数字/下划线/中文/./@/-）"
    set_meta("display_name", name)
    return f"已设置：别人会看到你叫 {name}"


def _field(row, key: str):
    try:
        return row[key]
    except (IndexError, KeyError):
        return None


def is_online(row) -> bool:
    """pid 在、进程活着、且 ctime 对得上才算在线；任何 psutil 错误都当离线。

    桥接身份（host = "bridge"）不看进程，看桥接目录里它的会话的心跳（bridge.online）。
    """
    if _field(row, "host") == bridge.HOST:
        return bridge.online(_field(row, "thread_id"))
    pid = row["pid"]
    if pid is None:
        return False
    try:
        if not psutil.pid_exists(pid):
            return False
        return abs(psutil.Process(pid).create_time() - (row["pid_ctime"] or 0.0)) < 1
    except psutil.Error:
        return False


def _pid_ctime(pid: int) -> float:
    try:
        return psutil.Process(pid).create_time()
    except psutil.Error:
        return 0.0  # 查不到的 pid，is_online 会当离线


def _insert_agent(c, *, name: str, kind: str, cwd: str, launch_cwd: str,
                  pid: int, pid_ctime: float, thread_id: str | None = None, host: str | None = None) -> int:
    # 新 agent 的 last_read = 当前最大消息 id：不会收到很久以前的旧消息
    last_read = c.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
    cur = c.execute(
        "INSERT INTO agents(name, kind, cwd, launch_cwd, pid, pid_ctime, last_read, created_at, last_seen,"
        " thread_id, host) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (name, kind, cwd, launch_cwd, pid, pid_ctime, last_read, now_iso(), now_iso(), thread_id, host),
    )
    return int(cur.lastrowid)


def _name_taken(c, name: str) -> bool:
    return c.execute("SELECT 1 FROM agents WHERE name = ?", (name,)).fetchone() is not None


def _all_names(c) -> str:
    """给错误提示用的现有名字列表（用户排在最后，和 who 的习惯一致）。"""
    rows = c.execute("SELECT name, kind FROM agents ORDER BY id").fetchall()
    names = [r["name"] for r in rows if r["kind"] != "human"]
    names += [r["name"] for r in rows if r["kind"] == "human"]
    return ", ".join(names)


def _check_name(name: str) -> None:
    if not valid_name(name):
        raise ValueError(
            f"错误：名字不合法：{name}（1-32 个字符，字母/数字/下划线/中文/./@/-，不能是 all 或 所有人）"
        )
    # NOTE: spec 只保留 all/所有人；'user' 是网页的固定身份，也必须保留，
    # 否则 agent 可以认领或改名成 user 抢走网页身份。
    if name.lower() == "user":
        raise ValueError("错误：user 是网页保留身份，不能使用")


_LAUNCHER_NAMES = {"kopitiam.exe", "kopitiam", "python.exe", "python", "pythonw.exe", "py.exe", "uv.exe", "uvx.exe"}


def host_pid() -> int:
    """这个 MCP 进程的「主人」：agent 本身的进程（claude.exe / codex.exe / node.exe…）。

    agent 启动 kopitiam.exe，它再经过 python 启动器才到这里，所以要往上跳过这一串。
    只跳过命令行里带 kopitiam 的 python，免得把用 Python 写的 agent 也跳过去。
    """
    try:
        me = psutil.Process(os.getpid())
        for p in me.parents():
            name = p.name().lower()
            if name in ("kopitiam.exe", "kopitiam"):
                continue
            if name in _LAUNCHER_NAMES:
                try:
                    if "kopitiam" in " ".join(p.cmdline()).lower():
                        continue
                except psutil.Error:
                    pass
            return p.pid
    except psutil.Error:
        pass
    return os.getpid()


def _same_host(row, pid: int) -> bool:
    """这一行正被同一个 agent 进程占着（它又开了一个 MCP 进程）：共用这个身份，不另起 -2。"""
    return pid is not None and row["pid"] == pid and is_online(row)


def _same_dir(a, b) -> bool:
    """两个身份是不是同一个文件夹的（按认领时的目录比，set_cwd 改过的不算）。"""
    return norm(a["launch_cwd"] or a["cwd"]) == norm(b["launch_cwd"] or b["cwd"])


def _usable(row, pid: int) -> bool:
    # 团队里别人的身份（kind=remote）不能被本机 agent 认领，当作名字已占用
    return row["kind"] != "remote" and (not is_online(row) or _same_host(row, pid))


def _drop_spare_names(c, name: str, keep: int, *, bridged: bool = False) -> None:
    """认领到 name 以后，删掉离线、没有消息的 name-2、name-3……（以前多开时留下的空身份）。"""
    counts = _message_counts(c)
    for r in c.execute("SELECT * FROM agents WHERE name LIKE ? AND id <> ?", (name + "-%", keep)).fetchall():
        if (r["host"] == bridge.HOST) != bridged:
            continue
        # LIKE 里的 _ 是通配符，所以再精确核对一遍前缀
        if not r["name"].lower().startswith(name.lower() + "-"):
            continue
        suffix = r["name"][len(name) + 1:]
        if suffix.isdigit() and r["kind"] != "remote" and not counts.get(r["id"]) and not _has_group_links(c, r["id"]) and not is_online(r):
            c.execute("DELETE FROM agents WHERE id=?", (r["id"],))


def claim(kind: str, cwd: str | None = None, *, name: str | None = None,
          pid: int | None = None, pid_ctime: float | None = None) -> int:
    """认领身份，返回 agent id。cwd 默认当前进程目录（MCP 启动时的 os.getcwd()）。

    pid 默认是 agent 本身的进程（见 host_pid）：同一个 agent 开好几个 MCP 进程时（Codex 桌面版
    会这样，dsh 也会先开一个探测进程）共用一个身份；agent 开着就算在线。
    """
    if cwd is None:
        cwd = os.getcwd()
    cwd = str(cwd)
    if pid is None:
        pid = host_pid()
    if pid_ctime is None:
        pid_ctime = _pid_ctime(pid)
    if name is not None:
        _check_name(name)
    init_db()
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            if name is not None:
                row = c.execute("SELECT * FROM agents WHERE name = ?", (name,)).fetchone()
                # 按会话绑定的桥接身份即使离线也保留给桥接认领。
                if row is not None and row["host"] != bridge.HOST and _usable(row, pid):
                    # 认领这一行：写 pid、pid_ctime、last_seen，kind 也更新
                    c.execute(
                        "UPDATE agents SET pid=?, pid_ctime=?, last_seen=?, kind=?, archived_at=NULL, trashed_at=NULL"
                        " WHERE id=?",
                        (pid, pid_ctime, now_iso(), kind, row["id"]),
                    )
                    _drop_spare_names(c, name, row["id"])
                    c.execute("COMMIT")
                    return int(row["id"])
                if row is not None:
                    # 名字被别的 agent 占着：依次看 名字-2、名字-3……
                    # 已存在但离线的就认领（否则每次重启都会多出一行），都在线才新建
                    i = 2
                    while True:
                        alt = c.execute("SELECT * FROM agents WHERE name = ?", (f"{name}-{i}",)).fetchone()
                        if alt is None:
                            break
                        if alt["host"] != bridge.HOST and _usable(alt, pid):
                            c.execute(
                                "UPDATE agents SET pid=?, pid_ctime=?, last_seen=?, kind=?, archived_at=NULL,"
                                " trashed_at=NULL WHERE id=?",
                                (pid, pid_ctime, now_iso(), kind, alt["id"]),
                            )
                            c.execute("COMMIT")
                            return int(alt["id"])
                        i += 1
                    name = f"{name}-{i}"
                agent_id = _insert_agent(c, name=name, kind=kind, cwd=cwd,
                                         launch_cwd=cwd, pid=pid, pid_ctime=pid_ctime)
                c.execute("COMMIT")
                return agent_id

            # 没给 name：找 kind 相同、launch_cwd 相同、能用的行（离线，或正被同一个 agent 占着）；
            # 绑了对话的是那个对话专用的（claim_thread），不拿。
            # 同一个 agent 正占着的优先，其次是最早建的：多开过一次留下的 claude@X-2 最近用过，
            # 但以后单独启动时应该认领回 claude@X
            candidates = c.execute(
                "SELECT * FROM agents WHERE kind=? AND thread_id IS NULL ORDER BY id", (kind,)
            ).fetchall()
            for cand in sorted(candidates, key=lambda r: not _same_host(r, pid)):
                if norm(cand["launch_cwd"]) == norm(cwd) and _usable(cand, pid):
                    c.execute(
                        "UPDATE agents SET pid=?, pid_ctime=?, last_seen=?, archived_at=NULL, trashed_at=NULL WHERE id=?",
                        (pid, pid_ctime, now_iso(), cand["id"]),
                    )
                    _drop_spare_names(c, cand["name"], cand["id"])
                    c.execute("COMMIT")
                    return int(cand["id"])
            # 找不到：新建，名字用 kind@目录名，重名加 -2、-3
            base = f"{kind}@{Path(cwd).name or 'root'}"
            nm = base
            i = 2
            while _name_taken(c, nm):
                nm = f"{base}-{i}"
                i += 1
            agent_id = _insert_agent(c, name=nm, kind=kind, cwd=cwd,
                                     launch_cwd=cwd, pid=pid, pid_ctime=pid_ctime)
            c.execute("COMMIT")
            return agent_id
        except BaseException:
            c.execute("ROLLBACK")
            raise


def _other_mcp_alive(host: int) -> bool:
    """同一个 agent 下面，除了我（和我的启动器）以外，还有没有别的 kopitiam MCP 进程。"""
    try:
        me = psutil.Process(os.getpid())
        mine = {me.pid} | {p.pid for p in me.parents()}
        for ch in psutil.Process(host).children(recursive=True):
            if ch.pid in mine:
                continue
            try:
                cmd = " ".join(ch.cmdline()).lower()
            except psutil.Error:
                continue
            if "kopitiam" in cmd and " mcp" in cmd:
                return True
    except psutil.Error:
        pass
    return False


def release(agent_id: int, host: int | None = None) -> None:
    """进程退出时把自己这一行标成离线（atexit 调；崩溃的进程靠 is_online 判断）。

    给了 host（agent 本身的进程）时：同一个 agent 还有别的 MCP 进程在跑就不动；
    并且只在这一行还归这个 agent 时才清（期间被别的 agent 认领了就不碰）。
    """
    try:
        if host is not None and _other_mcp_alive(host):
            return
        with _conn() as c:
            if host is None:
                c.execute("UPDATE agents SET pid=NULL, pid_ctime=NULL WHERE id=?", (agent_id,))
            else:
                c.execute("UPDATE agents SET pid=NULL, pid_ctime=NULL WHERE id=? AND pid=?", (agent_id, host))
    except Exception:
        pass  # 退出清理尽力而为


def set_thread(agent_id: int, thread_id: str) -> None:
    """记下这个 agent 最近一次调用 kopitiam 的对话 ID（共用一个身份时用，见 agents.thread_id）。"""
    with _conn() as c:
        c.execute("UPDATE agents SET thread_id=? WHERE id=?", (thread_id, agent_id))


def claim_thread(kind: str, thread_id: str, cwd: str, *, pid: int | None = None,
                 host: str | None = None) -> int:
    """按对话认领身份（Codex：一个对话一个身份），返回 agent id。

    这个对话以前用过 kopitiam：认领回它的身份（改过的名字、已读位置都还在）。没用过：新建，
    名字按对话的项目文件夹取 kind@目录名，被占了就加 -2、-3。以前按文件夹认领、没绑对话的旧身份
    （离线的）让给它：没有消息的删掉重建，有消息的接着用。
    pid 和 claim 一样是 agent 本身的进程：同一个 Codex 托管的几个对话，Codex 开着就都算在线。
    """
    if pid is None:
        pid = host_pid()
    pid_ctime = _pid_ctime(pid)
    init_db()
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            row = c.execute("SELECT * FROM agents WHERE kind=? AND thread_id=? ORDER BY last_seen DESC",
                            (kind, thread_id)).fetchone()
            if row is not None:
                # 工作目录跟着对话（以前共用一个身份时记的是别的对话的目录）
                c.execute("UPDATE agents SET cwd=?, pid=?, pid_ctime=?, last_seen=?, host=?, archived_at=NULL,"
                          " trashed_at=NULL WHERE id=?",
                          (cwd, pid, pid_ctime, now_iso(), host, row["id"]))
                c.execute("COMMIT")
                return int(row["id"])
            base = f"{kind}@{Path(cwd).name or 'root'}"
            counts = _message_counts(c)
            i = 1
            while True:
                nm = base if i == 1 else f"{base}-{i}"
                old = c.execute("SELECT * FROM agents WHERE name = ?", (nm,)).fetchone()
                if old is not None and old["kind"] == kind and old["thread_id"] is None and not is_online(old):
                    if counts.get(old["id"]) or _has_group_links(c, old["id"]):
                        c.execute(
                            "UPDATE agents SET thread_id=?, cwd=?, pid=?, pid_ctime=?, last_seen=?, host=?, archived_at=NULL,"
                            " trashed_at=NULL"
                            " WHERE id=?", (thread_id, cwd, pid, pid_ctime, now_iso(), host, old["id"]))
                        c.execute("COMMIT")
                        return int(old["id"])
                    c.execute("DELETE FROM agents WHERE id=?", (old["id"],))
                    old = None
                if old is None:
                    agent_id = _insert_agent(c, name=nm, kind=kind, cwd=cwd, launch_cwd=cwd, pid=pid,
                                             pid_ctime=pid_ctime, thread_id=thread_id, host=host)
                    c.execute("COMMIT")
                    return agent_id
                i += 1
        except BaseException:
            c.execute("ROLLBACK")
            raise


def claim_bridge(iid: str, launch_cwd: str, cwd: str, project: str) -> int:
    """桥接模式按会话实例 iid 认领身份，返回 agent id（规则和原生 Claude Code 按文件夹认领一样，只是把
    「agent 进程」换成了 iid；见 bridge.py）。

    1. 这个 iid 已经绑定了某个身份：直接用（/clear 以后会话 ID 变了也一样）。
    2. 没绑定：在同一个文件夹（launch_cwd）的桥接身份里，取离线的、最早建的那个，把 iid 写进去——
       原来绑着别的 iid 也可以接走，这样重开 Claude Code 以后会认领回 claude@X。没有就新建 claude@<project>，
       被占用了依次加 -2、-3。
    在不在线看心跳（is_online），所以别的会话正用着的不会被接走。绑定存在库里，MCP 进程重启以后还在。
    """
    init_db()
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            row = c.execute("SELECT * FROM agents WHERE kind=? AND host=? AND thread_id=? ORDER BY id",
                            (bridge.KIND, bridge.HOST, iid)).fetchone()
            if row is not None:
                c.execute("COMMIT")
                return int(row["id"])
            for cand in c.execute("SELECT * FROM agents WHERE kind=? AND host=? ORDER BY id",
                                  (bridge.KIND, bridge.HOST)).fetchall():
                if norm(cand["launch_cwd"]) == norm(launch_cwd) and not is_online(cand):
                    c.execute("UPDATE agents SET thread_id=?, cwd=?, last_seen=?, archived_at=NULL, trashed_at=NULL"
                              " WHERE id=?", (iid, cwd, now_iso(), cand["id"]))
                    # 上次叫醒交给的是原来的会话：当成接收端换了，没读的那一批交给新会话（见 detector 的 redo）
                    c.execute("UPDATE wake_state SET woken_pid=-1, woken_id=NULL WHERE agent_id=?", (cand["id"],))
                    _drop_spare_names(c, cand["name"], cand["id"], bridged=True)
                    c.execute("COMMIT")
                    return int(cand["id"])
            base = f"claude@{project or 'root'}"
            nm, i = base, 2
            while _name_taken(c, nm):
                nm, i = f"{base}-{i}", i + 1
            agent_id = _insert_agent(c, name=nm, kind=bridge.KIND, cwd=cwd, launch_cwd=launch_cwd, pid=None,
                                     pid_ctime=None, thread_id=iid, host=bridge.HOST)
            c.execute("COMMIT")
            return agent_id
        except BaseException:
            c.execute("ROLLBACK")
            raise


def adopt(kind: str, host: str, pid: int | None = None) -> int:
    """把 host 这一类进程托管过、最近用过 kopitiam 的对话身份重新接到 pid 上，返回接上的个数。

    Codex 桌面版重开以后，对话要等加载了、再调用一次 kopitiam 才会重新认领身份；可桌面版开着，
    没加载的对话也叫得醒。所以桌面版一启动 MCP 进程，就先把 WHO_WINDOW 内用过的对话身份标成在线
    （只改 pid，不算活动，不改 last_seen）。用户归档了的、放进回收站的不接。
    """
    if pid is None:
        pid = host_pid()
    pid_ctime = _pid_ctime(pid)
    cutoff = _ago_cutoff(WHO_WINDOW)
    n = 0
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            for r in c.execute("SELECT * FROM agents WHERE kind=? AND host=? AND thread_id IS NOT NULL"
                               " AND last_seen >= ? AND archived_at IS NULL AND trashed_at IS NULL",
                               (kind, host, cutoff)).fetchall():
                if not is_online(r):
                    c.execute("UPDATE agents SET pid=?, pid_ctime=? WHERE id=?", (pid, pid_ctime, r["id"]))
                    n += 1
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
    return n


def set_title(agent_id: int, title: str) -> None:
    """记下对话标题（dsh 的会话标题，见 agents.title）。"""
    with _conn() as c:
        c.execute("UPDATE agents SET title=? WHERE id=?", (title, agent_id))


def _titles(rows) -> dict[int, str]:
    """对话标题（agent id → 标题），给 who 和网页区分同一个文件夹里的几个对话。

    Codex 的从 ~/.codex/session_index.jsonl 现查（改名了也跟得上）；其他的（dsh）用记下的。
    """
    out = {r["id"]: r["title"] for r in rows if r["title"] and r["kind"] != "codex"}
    if any(r["kind"] == "codex" and r["thread_id"] for r in rows):
        from .export.codex import thread_titles
        titles = thread_titles()
        out |= {r["id"]: titles[r["thread_id"]] for r in rows if r["kind"] == "codex" and r["thread_id"] in titles}
    return out


def _ago_cutoff(seconds: int) -> str:
    return (datetime.now() - timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _is_hidden(row, cutoff: str, peer_agents: set[int] = frozenset()) -> bool:
    """离线超过 WHO_WINDOW 的 agent、用户手动归档的：不在 who / 网页主列表里显示（用户永远显示）。

    团队里的人（kind=remote）：还在配对就不隐藏；解除配对以后马上隐藏。
    """
    if row["kind"] == "human":
        return False
    if row["archived_at"] or row["trashed_at"]:
        return True
    if row["kind"] == "remote":
        return row["id"] not in peer_agents
    return row["last_seen"] < cutoff and not is_online(row)


def _peer_agent_ids(c) -> set[int]:
    return {r[0] for r in c.execute("SELECT agent_id FROM peers")}


def _message_counts(c) -> dict[int, int]:
    """每个 agent 关联的消息数：它发的 + 单独发给它的（广播不算）。"""
    counts: dict[int, int] = {}
    for sid, n in c.execute("SELECT sender_id, COUNT(*) FROM messages GROUP BY sender_id"):
        counts[sid] = counts.get(sid, 0) + n
    for (t,) in c.execute("SELECT to_ids FROM messages WHERE to_ids <> '[]'"):
        for i in set(Chat._targets(t)):
            counts[i] = counts.get(i, 0) + 1
    return counts


def _purge_at(trashed_at: str) -> str:
    """回收站里的身份什么时候删除。"""
    try:
        when = datetime.fromisoformat(trashed_at) + timedelta(seconds=TRASH_KEEP)
    except ValueError:
        when = datetime.now()
    return when.isoformat(timespec="seconds")


def _has_group_links(c, agent_id: int) -> bool:
    # NOTE: 没有消息但已经入群的身份也有历史，不按空闲的多余身份自动清理。
    return bool(c.execute("SELECT 1 FROM group_members WHERE agent_id=? OR added_by=?", (agent_id, agent_id)).fetchone()
                or c.execute("SELECT 1 FROM group_events WHERE agent_id=? OR actor_id=?", (agent_id, agent_id)).fetchone())


def _delete_identity(c, agent_id: int) -> None:
    c.execute("DELETE FROM group_members WHERE agent_id=?", (agent_id,))
    c.execute("UPDATE group_members SET added_by=NULL WHERE added_by=?", (agent_id,))
    # NOTE: 保留群事件的时间线，把永久删除的身份引用置空；网页显示为「已删除的成员」。
    c.execute("UPDATE group_events SET actor_id=NULL WHERE actor_id=?", (agent_id,))
    c.execute("UPDATE group_events SET agent_id=NULL WHERE agent_id=?", (agent_id,))
    c.execute("DELETE FROM agents WHERE id=?", (agent_id,))


def _delete_agent(c, agent_id: int) -> list[str]:
    """连同消息一起删掉一个身份（回收站到期、或者用户在回收站里点「永久删除」），返回要删的附件文件。

    它发的消息、只发给它的消息整条删掉；同时发给别人的只把它从收件人里去掉
    （不能留下空的收件人列表：[] 表示发给所有人）。附件文件要等提交以后再删，
    而且转发会和原消息共用同一个文件，还有别的消息在用的不删。
    """
    gone = [r[0] for r in c.execute("SELECT id FROM messages WHERE sender_id=?", (agent_id,))]
    for r in c.execute("SELECT id, to_ids, group_id FROM messages WHERE to_ids <> '[]' AND sender_id <> ?",
                       (agent_id,)).fetchall():  # 先读完再改，别边读边改同一张表
        targets = Chat._targets(r["to_ids"])
        if agent_id in targets:
            rest = [i for i in targets if i != agent_id]
            if not rest and r["group_id"] is not None:
                rest = [c.execute("SELECT id FROM agents WHERE name='user'").fetchone()[0]]
            if rest:
                c.execute("UPDATE messages SET to_ids=? WHERE id=?", (json.dumps(rest), r["id"]))
            else:
                gone.append(r["id"])
    paths: list[str] = []
    for mid in gone:
        paths += [r[0] for r in c.execute("SELECT path FROM attachments WHERE message_id=?", (mid,))]
        c.execute("DELETE FROM attachments WHERE message_id=?", (mid,))
        c.execute("DELETE FROM outbox WHERE message_id=?", (mid,))
        c.execute("DELETE FROM messages WHERE id=?", (mid,))
    _delete_identity(c, agent_id)
    return [p for p in set(paths)
            if c.execute("SELECT 1 FROM attachments WHERE path=?", (p,)).fetchone() is None]


def _remove_files(paths: list[str]) -> None:
    for p in paths:
        try:
            Path(p).unlink(missing_ok=True)
        except OSError:
            pass  # 文件正被打开之类：留着也不影响聊天记录


def purge_stale() -> int:
    """删掉离线超过 PURGE_AFTER、而且没有任何消息关联的身份，以及在回收站里放满 TRASH_KEEP 的身份
    （连同它的消息），返回删掉的个数。

    有消息关联的身份只隐藏不删：历史消息要靠它显示发送者名字（外键也不允许删）；要删得先放进回收站。
    改过名的身份一定发过改名广播，所以自定义名字不会被清理掉。
    """
    cutoff = _ago_cutoff(PURGE_AFTER)
    trash_cutoff = _ago_cutoff(TRASH_KEEP)
    files: list[str] = []
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            counts = _message_counts(c)
            paired = _peer_agent_ids(c)  # 还在配对的同事不清理
            rows = c.execute(
                "SELECT * FROM agents WHERE kind <> 'human' AND last_seen < ?", (cutoff,)
            ).fetchall()
            gone = [r["id"] for r in rows
                    if not counts.get(r["id"]) and not _has_group_links(c, r["id"]) and r["id"] not in paired and not is_online(r)]
            for i in gone:
                c.execute("DELETE FROM agents WHERE id=?", (i,))
            # 回收站到期：在线也删（还在用的话，它一调用工具就已经自己恢复了）
            trashed = [r[0] for r in c.execute(
                "SELECT id FROM agents WHERE trashed_at IS NOT NULL AND trashed_at < ?"
                " AND kind NOT IN ('human', 'remote')", (trash_cutoff,)).fetchall()]
            for i in trashed:
                if i not in gone:
                    files += _delete_agent(c, i)
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
    _remove_files(files)
    return len(set(gone) | set(trashed))


# ---- 团队：配对过的别人的电脑（人和人之间互发消息，agent 不直接参与） ----
# 远端的人在本机是一个 kind='remote' 的身份：cwd 存对方地址，launch_cwd 存对方 node_id
# （解除配对后再配对，靠它找回原来的身份和历史消息）。

def _alias_for(c, name: str) -> str:
    """给远端的人在本机取一个不冲突的名字：用对方自报的名字，重名就加 -2、-3。"""
    base = name if valid_name(name) and name.lower() != "user" else "peer"
    nm, i = base, 2
    while _name_taken(c, nm):
        nm, i = f"{base}-{i}", i + 1
    return nm


def add_peer(peer_node: str, name: str, address: str, secret: str) -> dict:
    """配对成功后保存对方；同一台电脑重新配对时只更新密钥/地址/名字，沿用原来的本机身份。"""
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            row = c.execute("SELECT * FROM peers WHERE node_id=?", (peer_node,)).fetchone()
            if row is not None:
                c.execute("UPDATE peers SET name=?, address=?, secret=?, last_ok=? WHERE id=?",
                          (name, address, secret, time.time(), row["id"]))
                agent_id = row["agent_id"]
            else:
                old = c.execute("SELECT id FROM agents WHERE kind='remote' AND launch_cwd=?",
                                (peer_node,)).fetchone()
                agent_id = old["id"] if old else _insert_agent(
                    c, name=_alias_for(c, name), kind="remote", cwd=address,
                    launch_cwd=peer_node, pid=None, pid_ctime=None)
                c.execute(
                    "INSERT INTO peers(node_id, name, address, secret, agent_id, created_at, last_ok)"
                    " VALUES(?, ?, ?, ?, ?, ?, ?)",
                    (peer_node, name, address, secret, agent_id, now_iso(), time.time()),
                )
            c.execute("UPDATE agents SET cwd=?, last_seen=? WHERE id=?", (address, now_iso(), agent_id))
            alias = c.execute("SELECT name FROM agents WHERE id=?", (agent_id,)).fetchone()["name"]
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
    return {"alias": alias, "agent_id": agent_id}


_PEER_SELECT = "SELECT p.*, a.name AS alias FROM peers p JOIN agents a ON a.id = p.agent_id"


def list_peers() -> list[sqlite3.Row]:
    with _conn() as c:
        return c.execute(_PEER_SELECT + " ORDER BY p.id").fetchall()


def peer_by_node(peer_node: str):
    with _conn() as c:
        return c.execute(_PEER_SELECT + " WHERE p.node_id=?", (peer_node,)).fetchone()


def peer_by_alias(alias: str):
    with _conn() as c:
        return c.execute(_PEER_SELECT + " WHERE a.name=?", (alias,)).fetchone()


def peer_online(row) -> bool:
    return (row["last_ok"] or 0) >= time.time() - PEER_ONLINE_WINDOW


def peer_seen(peer_id: int, *, address: str | None = None, name: str | None = None) -> None:
    """成功联系到对方：记下时间（和对方的新地址/新名字）；对方刚上线时，让排队的消息马上重发。"""
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            row = c.execute("SELECT * FROM peers WHERE id=?", (peer_id,)).fetchone()
            if row is not None:
                # 对方刚上线，或者地址变了（比如刚打开团队连接，端口从 0 变成真的）：排队的消息马上重发
                if not peer_online(row) or (address is not None and address != row["address"]):
                    c.execute("UPDATE outbox SET next_try=0 WHERE peer_id=? AND status='pending'", (peer_id,))
                c.execute("UPDATE peers SET last_ok=?, address=COALESCE(?, address), name=COALESCE(?, name)"
                          " WHERE id=?", (time.time(), address, name, peer_id))
                c.execute("UPDATE agents SET last_seen=?, cwd=COALESCE(?, cwd) WHERE id=?",
                          (now_iso(), address, row["agent_id"]))
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise


def remove_peer(peer_id: int) -> None:
    """解除配对：删掉配对信息和还没送出的消息。本机身份保留（历史消息要显示名字），收进「已隐藏」。"""
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            c.execute("DELETE FROM outbox WHERE peer_id=?", (peer_id,))
            c.execute("DELETE FROM peers WHERE id=?", (peer_id,))
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise


def due_outbox(limit: int = 20) -> list[dict]:
    """到时间该投递（或重试）的发件箱条目，带上消息正文和附件。"""
    with _conn() as c:
        rows = c.execute(
            "SELECT o.id AS ob_id, o.tries, o.message_id, p.id AS peer_id, p.address, p.secret, m.text"
            " FROM outbox o JOIN peers p ON p.id = o.peer_id JOIN messages m ON m.id = o.message_id"
            " WHERE o.status='pending' AND o.next_try <= ? ORDER BY o.id LIMIT ?",
            (time.time(), limit),
        ).fetchall()
        out = []
        for r in rows:
            atts = c.execute("SELECT path, orig_name, size FROM attachments WHERE message_id=? ORDER BY id",
                             (r["message_id"],)).fetchall()
            out.append(dict(r) | {"files": [dict(a) for a in atts]})
    return out


def outbox_done(ob_id: int) -> None:
    with _conn() as c:
        c.execute("UPDATE outbox SET status='sent', last_error=NULL, updated_at=? WHERE id=?",
                  (time.time(), ob_id))


def outbox_retry(ob_id: int, tries: int, error: str) -> None:
    """投递失败：记下原因，按 3s、6s、12s……最长 60s 的间隔重试。"""
    wait = min(60, 3 * 2 ** min(tries, 5))
    with _conn() as c:
        c.execute("UPDATE outbox SET tries=tries+1, last_error=?, next_try=?, updated_at=? WHERE id=?",
                  (error[:300], time.time() + wait, time.time(), ob_id))


def receive_remote(peer_node: str, uid: str, text: str, files: list[tuple[Path, str]]) -> int | None:
    """存一条别人发来的消息（只发给本机 user，agent 看不到）。uid 重复（对方重发）就忽略，返回 None。

    files：已经在 staging 里校验过大小和哈希的 (临时文件, 原文件名)，成功后移进 FILES_DIR。
    """
    moved: list[Path] = []
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            peer = c.execute("SELECT * FROM peers WHERE node_id=?", (peer_node,)).fetchone()
            if peer is None:
                raise LookupError("unknown peer")
            if c.execute("SELECT 1 FROM messages WHERE remote_uid=?", (uid,)).fetchone():
                c.execute("ROLLBACK")
                for tmp, _ in files:
                    tmp.unlink(missing_ok=True)
                return None
            me = c.execute("SELECT id FROM agents WHERE name='user'").fetchone()["id"]
            cur = c.execute(
                "INSERT INTO messages(sender_id, to_ids, text, created_at, remote_uid) VALUES(?, ?, ?, ?, ?)",
                (peer["agent_id"], json.dumps([me]), text, now_iso(), uid),
            )
            mid = int(cur.lastrowid)
            files_dir().mkdir(parents=True, exist_ok=True)
            for i, (tmp, name) in enumerate(files):
                dest = files_dir() / f"remote_{mid:06d}_{i}_{safe(name)}"
                shutil.move(tmp, dest)
                moved.append(dest)
                c.execute("INSERT INTO attachments(message_id, path, orig_name, size) VALUES(?, ?, ?, ?)",
                          (mid, str(dest), name, dest.stat().st_size))
            c.execute("UPDATE agents SET last_seen=? WHERE id=?", (now_iso(), peer["agent_id"]))
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            for d in moved:
                d.unlink(missing_ok=True)
            raise
    return mid


def _delivery(c, where: str, params) -> dict[int, dict]:
    """每条消息的投递状态：全部送达 = sent，否则 pending（带最近一次失败原因）。"""
    out: dict[int, dict] = {}
    for r in c.execute(f"SELECT message_id, status, last_error FROM outbox WHERE {where}", params):
        d = out.setdefault(r["message_id"], {"state": "sent", "error": None})
        if r["status"] != "sent":
            d["state"] = "pending"
            d["error"] = d["error"] or r["last_error"]
    return out


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def user_id() -> int:
    init_db()
    with _conn() as c:
        row = c.execute("SELECT id FROM agents WHERE name='user'").fetchone()
    if row is None:
        raise RuntimeError("user 身份不存在")
    return int(row["id"])


def _ago(iso: str) -> str:
    try:
        t = datetime.fromisoformat(iso)
    except ValueError:
        return "未知时间"
    s = max(0, int((datetime.now() - t).total_seconds()))
    if s < 60:
        return "刚刚"
    if s < 3600:
        return f"{s // 60} 分钟前"
    if s < 86400:
        return f"{s // 3600} 小时前"
    return f"{s // 86400} 天前"


def _fmt_time(iso: str) -> str:
    try:
        t = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    if t.date() == datetime.now().date():
        return t.strftime("%H:%M")
    return t.strftime("%m-%d %H:%M")


def _fmt_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{f'{n / 1024:.1f}'.rstrip('0').rstrip('.')} KB"
    return f"{f'{n / 1024 / 1024:.1f}'.rstrip('0').rstrip('.')} MB"


def parse_mentions(text: str, candidates, sender: int) -> list[int]:
    """名字可以包含 @；只在名字外寻找起点，并优先匹配最长的名字。"""
    names = sorted(candidates, key=lambda r: len(r["name"]), reverse=True)
    found = []
    for match in re.finditer(r"(?<![\w.@\-])@", text):
        tail = text[match.end():].lower()
        for row in names:
            if tail.startswith(row["name"].lower()):
                end = len(row["name"])
                boundary = not re.match(r"[a-z0-9_@-]|\.[a-z0-9_@-]", tail[end:])
                if boundary and row["id"] != sender and row["id"] not in found:
                    found.append(row["id"])
                break
    return found


def _group_member(c, group: int, me: int) -> bool:
    return c.execute("SELECT 1 FROM group_members WHERE group_id=? AND agent_id=?", (group, me)).fetchone() is not None


def _group_event(c, group: int, actor: int, kind: str, agent=None, detail=None) -> None:
    c.execute("INSERT INTO group_events(group_id, at, actor_id, kind, agent_id, detail) VALUES(?, ?, ?, ?, ?, ?)",
              (group, now_iso(), actor, kind, agent, detail))


def _add_member(c, group: int, agent: int, actor: int) -> bool:
    if _group_member(c, group, agent):
        return False
    c.execute("INSERT INTO group_members(group_id, agent_id, added_at, added_by) VALUES(?, ?, ?, ?)",
              (group, agent, now_iso(), actor))
    _group_event(c, group, actor, "added", agent)
    return True


def _my_groups(c, me: int):
    return c.execute("SELECT g.*, (SELECT COUNT(*) + 1 FROM group_members WHERE group_id=g.id) AS size"
                     " FROM groups g JOIN group_members m ON m.group_id=g.id"
                     " WHERE m.agent_id=? AND g.archived_at IS NULL ORDER BY g.id", (me,)).fetchall()


def _check_group(c, group: int, me: int, *, history=False):
    g = c.execute("SELECT * FROM groups WHERE id=?", (group,)).fetchone()
    if g is None:
        mine = "、".join(f"{r['id']}「{r['title']}」" for r in _my_groups(c, me)) or "无"
        raise _Fail(f"错误：没有群聊 {group}。你所在的群聊：{mine}")
    human = c.execute("SELECT kind FROM agents WHERE id=?", (me,)).fetchone()[0] == "human"
    former = history and c.execute("SELECT 1 FROM group_events WHERE group_id=? AND agent_id=?"
                                   " AND kind='added'", (group, me)).fetchone()
    if not human and not _group_member(c, group, me) and not former:
        raise _Fail(f"错误：你不在群聊 {group} 里。")
    if g["archived_at"] and not history:
        raise _Fail(f"错误：群聊 {group}「{g['title']}」已归档，不能再发消息。")
    return g


class Chat:
    """全部业务逻辑；方法的第一个业务参数是 me（agent id）。

    tool_prefix：输出里提到工具时加的前缀（桥接模式的工具名是 kopitiam_read 这样的）。
    share：把输出里的附件路径换成别处的副本（桥接模式：桥接目录 files/ 里的，见 bridge.share_file）。
    """

    def __init__(self, tool_prefix: str = "", share=None, *, private_paths: bool = False):
        self.tool_prefix = tool_prefix
        self.share = share
        self.private_paths = private_paths

    def _t(self, name: str) -> str:
        return self.tool_prefix + name

    # ---- 内部工具 ----

    @staticmethod
    def _me(c, me: int) -> sqlite3.Row:
        row = c.execute("SELECT * FROM agents WHERE id=?", (me,)).fetchone()
        if row is None:
            raise LookupError(f"agent id {me} 不存在")
        return row

    @staticmethod
    def _touch(c, me: int) -> None:
        # 自己又在用 kopitiam 了：归档的、在回收站里的都自动恢复
        c.execute("UPDATE agents SET last_seen=?, archived_at=NULL, trashed_at=NULL WHERE id=?", (now_iso(), me))

    @staticmethod
    def _targets(to_ids_json: str) -> list[int]:
        try:
            v = json.loads(to_ids_json)
            return v if isinstance(v, list) else []
        except (TypeError, ValueError):
            return []

    @staticmethod
    def _visible(to_ids_json: str, me: int) -> bool:
        t = Chat._targets(to_ids_json)
        return t == [] or me in t

    # ---- 6.1 whoami ----

    def whoami(self, me: int) -> str:
        with _conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                me_row = self._me(c, me)
                self._touch(c, me)
                last_read = me_row["last_read"]
                rows = c.execute(
                    "SELECT id, to_ids FROM messages WHERE id > ? AND sender_id <> ?",
                    (last_read, me),
                ).fetchall()
                groups = _my_groups(c, me)
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise
        unread = sum(1 for r in rows if self._visible(r["to_ids"], me))
        cwd = "" if self.private_paths else f"，工作目录 {me_row['cwd']}"
        out = (
            f"你是 {me_row['name']}（{me_row['kind']}{cwd}）。"
            f"未读消息 {unread} 条。"
        )
        if groups:
            out += f"\n你在 {len(groups)} 个群聊里：" + "、".join(
                f"{g['id']}「{g['title']}」（{g['size']} 人）" for g in groups) + "。"
        return out

    # ---- 6.2 who ----

    def who(self) -> str:
        with _conn() as c:
            rows = c.execute("SELECT * FROM agents").fetchall()
        cutoff = _ago_cutoff(WHO_WINDOW)
        # 在线的永远显示（哪怕很久没调用工具，last_seen 很旧）；团队里别人电脑上的人不列出：
        # agent 不能直接发给他们，只能由用户在网页上转发
        shown = [r for r in rows if r["kind"] != "remote" and not _is_hidden(r, cutoff)]
        shown.sort(key=lambda r: r["last_seen"], reverse=True)
        shown.sort(key=lambda r: 0 if (r["name"] == "user" or is_online(r)) else 1)
        if not shown:
            return "（还没有其他 agent）"
        w_name = max(len(r["name"]) for r in shown)
        w_kind = max(len(r["kind"]) for r in shown)
        titles = _titles(shown)
        lines = []
        for r in shown:
            where = "" if self.private_paths else r["cwd"] + (
                f"（对话：{titles[r['id']]}）" if r["id"] in titles else "")
            if r["name"] == "user":
                lines.append(f"● {r['name']:<{w_name}}  {r['kind']:<{w_kind}}  —  （用户，网页）")
            elif is_online(r):
                lines.append(f"● {r['name']:<{w_name}}  {r['kind']:<{w_kind}}  {where}  在线")
            else:
                lines.append(
                    f"○ {r['name']:<{w_name}}  {r['kind']:<{w_kind}}  {where}  离线（{_ago(r['last_seen'])}）"
                )
        return "\n".join(lines)

    # ---- 6.3 send ----

    def send(self, me: int, text: str, to: list[str] | None = None,
             files: list[str] | None = None, group: int | None = None, *, orig_names: list[str] | None = None,
             text_max: int = TEXT_MAX, keep_original_mentions: bool = False) -> str:
        """转发时保留附件原名和正文里的点名文字，正文多留出「转发自…」那一行。"""
        with _conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                me_row = self._me(c, me)
                self._touch(c, me)

                # 1. 解析收件人；有一个名字不存在就整个失败
                if group is not None and to is not None:
                    raise _Fail("错误：群聊里用 @名字 点名，不用 to。")
                if group is None and to is None:
                    groups = _my_groups(c, me)
                    if me_row["last_group"] in {g["id"] for g in groups}:
                        group = me_row["last_group"]
                    elif len(groups) == 1:
                        group = groups[0]["id"]
                group_row = _check_group(c, group, me) if group is not None else None
                to = to or []
                to_ids: list[int] = []
                added = []
                to_all = None
                remote_peers: list[int] = []  # 收件人里别人电脑上的人 → 进发件箱，由网页进程投递
                archived: list[str] = []  # 收件人里已归档的（照常保存，只是不叫醒；告诉发送者一声）
                broadcast = any(t.strip().lower() == "all" or t.strip() == "所有人" for t in to)
                if group_row is not None:
                    candidates = c.execute(
                        "SELECT * FROM agents WHERE kind <> 'remote' AND (kind='human'"
                        " OR id IN (SELECT agent_id FROM group_members WHERE group_id=?)"
                        " OR (archived_at IS NULL AND trashed_at IS NULL)) ORDER BY id", (group,)).fetchall()
                    to_ids = parse_mentions(text or "", candidates, me)
                    to_all = int(not to_ids)
                    for row in candidates:
                        if row["id"] in to_ids and row["kind"] != "human":
                            if _add_member(c, group, row["id"], me):
                                added.append(row["name"])
                    uid = c.execute("SELECT id FROM agents WHERE name='user'").fetchone()[0]
                    if to_all:
                        to_ids = [r[0] for r in c.execute("SELECT agent_id FROM group_members WHERE group_id=?"
                                                         " AND agent_id<>? ORDER BY agent_id", (group, me))]
                    if not to_ids:
                        to_ids = [uid]  # 旧 MCP 用 [] 表示广播，群里永远不能写 []。
                elif not broadcast:
                    for t in to:
                        t = t.strip()
                        if not t:
                            continue
                        row = c.execute("SELECT id, name, kind, archived_at, trashed_at FROM agents WHERE name=?",
                                        (t,)).fetchone()
                        if row is None:
                            raise _Fail(
                                f'错误：找不到 "{t}"。现有：{_all_names(c)}'
                            )
                        if row["kind"] == "remote":
                            # 只有用户本人能发给别的电脑上的人；agent 不能把内容直接发出去
                            if me_row["kind"] != "human":
                                raise _Fail(
                                    f"错误：{row['name']} 在另一台电脑上，agent 不能直接发给他。"
                                    "需要的话请用户在网页上转发。"
                                )
                            peer = c.execute("SELECT id FROM peers WHERE agent_id=?", (row["id"],)).fetchone()
                            if peer is None:
                                raise _Fail(f"错误：{row['name']} 已经解除配对，发不出去。")
                            remote_peers.append(int(peer["id"]))
                        if row["id"] not in to_ids:
                            to_ids.append(int(row["id"]))
                            if row["trashed_at"]:
                                archived.append(f"{row['name']} 在回收站")
                            elif row["archived_at"]:
                                archived.append(f"{row['name']} 已归档")
                    if not keep_original_mentions and "@" in (text or ""):
                        candidates = {r["id"]: r for r in c.execute(
                            "SELECT id, name, archived_at FROM agents WHERE kind <> 'remote' AND trashed_at IS NULL"
                        )}
                        for aid in parse_mentions(text, candidates.values(), me):
                            if aid not in to_ids:
                                to_ids.append(aid)
                                if candidates[aid]["archived_at"]:
                                    archived.append(f"{candidates[aid]['name']} 已归档")

                # 6. 正文长度（放在写库之前，任何失败都不能有半截数据）
                text = text or ""
                if len(text) > text_max:
                    raise _Fail(
                        f"错误：消息太长（{len(text)} 字 > {text_max}）。长内容请写成文件用 files 发送。"
                    )

                # 2. 附件校验：必须是已存在的文件、单个 ≤20MB、最多 10 个
                resolved: list[Path] = []
                for f in files or []:
                    p = Path(f)
                    if not p.is_absolute():
                        p = Path(me_row["cwd"]) / p
                    p = Path(os.path.abspath(p))
                    if not p.exists():
                        raise _Fail(f"错误：找不到文件：{p}")
                    if not p.is_file():
                        raise _Fail(f"错误：不是文件（可能是文件夹）：{p}")
                    if p.stat().st_size > FILE_MAX:
                        raise _Fail(f"错误：文件超过 20 MB：{p}")
                    resolved.append(p)
                if len(resolved) > FILES_MAX:
                    raise _Fail(f"错误：附件最多 {FILES_MAX} 个。")
                if not text.strip() and not resolved:
                    raise _Fail("错误：消息不能为空。")

                # 3. 写 message 行
                cur = c.execute(
                    "INSERT INTO messages(sender_id, to_ids, text, created_at, group_id, to_all) VALUES(?, ?, ?, ?, ?, ?)",
                    (me, json.dumps(to_ids), text, now_iso(), group, to_all),
                )
                msg_id = int(cur.lastrowid)

                # 4. 复制附件（3～5 步在同一个事务里，失败回滚并删除已复制的文件）
                files_dir().mkdir(parents=True, exist_ok=True)
                froot = norm(files_dir())
                atts: list[tuple[str, str, int]] = []
                copied: list[Path] = []
                try:
                    for i, p in enumerate(resolved):
                        size = p.stat().st_size
                        np = norm(p)
                        if np == froot or np.startswith(froot + os.sep):
                            dest = p  # 源文件已在 FILES_DIR 里（如 export_context 生成的），不复制
                        else:
                            dest = files_dir() / f"{msg_id:06d}_{i}_{safe(p.name)}"
                            shutil.copy2(p, dest)
                            copied.append(dest)
                        orig = orig_names[i] if orig_names and i < len(orig_names) else p.name
                        atts.append((str(dest), orig, size))
                except OSError as e:
                    for tmp in copied:
                        try:
                            tmp.unlink()
                        except OSError:
                            pass
                    raise _Fail(f"错误：复制附件失败：{e}")

                # 5. 写 attachments 行
                for path_s, orig, size in atts:
                    c.execute(
                        "INSERT INTO attachments(message_id, path, orig_name, size) VALUES(?, ?, ?, ?)",
                        (msg_id, path_s, orig, size),
                    )
                for pid in remote_peers:
                    c.execute("INSERT INTO outbox(message_id, peer_id, status, updated_at) VALUES(?, ?, 'pending', ?)",
                              (msg_id, pid, time.time()))
                names = {r["id"]: r["name"] for r in c.execute("SELECT id, name FROM agents")}
                c.execute("COMMIT")
            except _Fail as e:
                c.execute("ROLLBACK")
                return str(e)
            except BaseException:
                c.execute("ROLLBACK")
                raise

        disp = "所有人" if (broadcast or not to_ids) else "、".join(names[i] for i in to_ids)
        out = f"已发送 #{msg_id} → {disp}"
        if group_row is not None:
            disp = "全体" if to_all else "、".join("@" + names[i] for i in to_ids)
            out = f"已发送 #{msg_id} → 群聊 {group}「{group_row['title']}」· {disp}"
            if added:
                out += f"（已把 {'、'.join(added)} 拉进群聊）"
        if atts:
            out += f"（附件 {len(atts)} 个）"
        if remote_peers:
            out += "（发往别的电脑的部分会在后台投递）"
        if archived:
            out += f"（{'、'.join(archived)}：消息会保存，但不会叫醒它）"
        if group_row is None and not to_ids:
            out += "\n群外广播：不会叫醒任何人；要谁处理就 @ 他，或者用 to=[名字]"
        return out

    # ---- 转发（网页用）：把一条消息转给别人，标明原发送者和来源 ----

    def forward(self, me: int, msg_id: int, to: list[str]) -> str:
        with _conn() as c:
            m = c.execute(
                "SELECT m.*, a.name AS sender, a.kind AS sender_kind FROM messages m"
                " JOIN agents a ON a.id = m.sender_id WHERE m.id=?", (msg_id,)
            ).fetchone()
            atts = c.execute("SELECT path, orig_name FROM attachments WHERE message_id=? ORDER BY id",
                             (msg_id,)).fetchall()
        if m is None:
            return f"错误：找不到消息 #{msg_id}"
        if not [t for t in to if t.strip()]:
            return "错误：请选择要转发给谁。"
        where = "另一台电脑" if m["sender_kind"] == "remote" else "本机"
        who = "用户" if m["sender_kind"] == "human" else m["sender"]
        head = f"（转发自 {who} · {where} · {_fmt_time(m['created_at'])} · #{msg_id}）"
        body = m["text"]
        room = TEXT_MAX + FORWARD_EXTRA - len(head) - 1
        if len(body) > room:
            body = body[: room - 20] + "\n…（原文过长，已截断）"
        files = [a["path"] for a in atts if Path(a["path"]).is_file()]
        names = [a["orig_name"] for a in atts if Path(a["path"]).is_file()]
        return self.send(me, head + "\n" + body if body else head, to, files,
                         orig_names=names, text_max=TEXT_MAX + FORWARD_EXTRA, keep_original_mentions=True)

    # ---- 6.4 read ----

    def read(self, me: int, limit: int = 30) -> str:
        limit = max(1, int(limit))
        with _conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                me_row = self._me(c, me)
                self._touch(c, me)
                rows = c.execute(
                    "SELECT * FROM messages WHERE id > ? AND sender_id <> ? ORDER BY id ASC",
                    (me_row["last_read"], me),
                ).fetchall()
                visible = [r for r in rows if self._visible(r["to_ids"], me)]
                take = visible[:limit]
                intros = []
                if take:
                    c.execute("UPDATE agents SET last_read=?, last_group=? WHERE id=?",
                              (take[-1]["id"], take[-1]["group_id"], me))
                    for gid in dict.fromkeys(m["group_id"] for m in take if m["group_id"] is not None):
                        member = c.execute("SELECT m.*, a.name AS actor, g.title, g.about FROM group_members m"
                                           " JOIN groups g ON g.id=m.group_id LEFT JOIN agents a ON a.id=m.added_by"
                                           " WHERE m.group_id=? AND m.agent_id=?", (gid, me)).fetchone()
                        if member is None or member["intro_at"]:
                            continue
                        names = [r[0] for r in c.execute("SELECT a.name FROM group_members m JOIN agents a ON a.id=m.agent_id"
                                                        " WHERE m.group_id=? AND a.id<>? ORDER BY a.id", (gid, me))]
                        lines = [f"【群聊 {gid}「{member['title']}」】你在这个群里（{member['actor'] or '已删除的成员'}"
                                 f" 在 {_fmt_time(member['added_at'])} 拉你进来的）。"]
                        if member["about"]:
                            lines.append(f"说明：{member['about']}")
                        lines += ["成员：" + "、".join(["你", *names, "user（用户）"]),
                                  f"群里只推 @ 你的和发给全体的消息；要看全部，用 {self._t('history')}(group={gid})。"
                                  f"回复用 {self._t('send')}(group={gid})，用 @名字 点名。"]
                        intros.append("\n".join(lines))
                        c.execute("UPDATE group_members SET intro_at=? WHERE group_id=? AND agent_id=?", (now_iso(), gid, me))
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise
        if not take:
            return "没有新消息。"
        remaining = len(visible) - len(take)
        text = "\n\n".join([*intros, self._format(take)])
        if remaining:
            text += f"\n（还有 {remaining} 条未读，再调用 {self._t('read')}）"
        return text

    # ---- 6.5 history ----

    def history(self, me: int, n: int = 20, with_agent: str | None = None, group: int | None = None) -> str:
        n = max(1, min(int(n), 100))
        with _conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                self._me(c, me)
                self._touch(c, me)
                if group is not None:
                    _check_group(c, group, me, history=True)
                other_id: int | None = None
                if with_agent is not None:
                    row = c.execute("SELECT id FROM agents WHERE name=?", (with_agent,)).fetchone()
                    if row is None:
                        raise _Fail(f'错误：找不到 "{with_agent}"。现有：{_all_names(c)}')
                    other_id = int(row["id"])
                rows = c.execute("SELECT * FROM messages WHERE group_id=? ORDER BY id ASC", (group,)).fetchall() if group is not None else c.execute("SELECT * FROM messages ORDER BY id ASC").fetchall()
                c.execute("COMMIT")
            except _Fail as e:
                c.execute("ROLLBACK")
                return str(e)
            except BaseException:
                c.execute("ROLLBACK")
                raise
        visible = rows if group is not None else [m for m in rows if self._between(m, me, other_id)]
        take = visible[-n:]
        if not take:
            return "没有历史消息。"
        return self._format(take)  # 不改变 last_read

    def _between(self, m, me: int, other_id: int | None) -> bool:
        t = self._targets(m["to_ids"])
        broadcast = t == []
        if other_id is None:
            # 我能看到的 = 我发的 + 广播 + 发给我的
            return m["sender_id"] == me or broadcast or me in t
        # 我和对方之间的消息；广播算所有双方
        if m["sender_id"] == other_id:
            return broadcast or me in t
        if m["sender_id"] == me:
            return broadcast or other_id in t
        return False

    # ---- 6.6 rename ----

    def rename(self, me: int, new_name: str) -> str:
        with _conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                me_row = self._me(c, me)
                self._touch(c, me)
                try:
                    _check_name(new_name)
                except ValueError as e:
                    raise _Fail(str(e))
                other = c.execute(
                    "SELECT id FROM agents WHERE name=? AND id<>?", (new_name, me)
                ).fetchone()
                if other is not None:
                    raise _Fail(f"错误：名字已被占用：{new_name}")
                old = me_row["name"]
                c.execute("UPDATE agents SET name=? WHERE id=?", (new_name, me))
                c.execute(
                    "INSERT INTO messages(sender_id, to_ids, text, created_at) VALUES(?, '[]', ?, ?)",
                    (me, f"（{old} 改名为 {new_name}）", now_iso()),
                )
                c.execute("COMMIT")
            except _Fail as e:
                c.execute("ROLLBACK")
                return str(e)
            except sqlite3.IntegrityError:
                c.execute("ROLLBACK")
                return f"错误：名字已被占用：{new_name}"
            except BaseException:
                c.execute("ROLLBACK")
                raise
        return f"已改名：{old} → {new_name}"

    # ---- 换身份：同一个文件夹里同类的几个身份（多开留下的 claude@X-2 等）里挑一个 ----

    _SWAP = ("pid", "pid_ctime", "host", "thread_id", "title")  # 「谁在用、哪个对话」：换身份时两边交换

    def switch_options(self, me: int) -> str:
        with _conn() as c:
            me_row = self._me(c, me)
            rows = [r for r in c.execute("SELECT * FROM agents WHERE kind=? AND id<>? ORDER BY id",
                                         (me_row["kind"], me)) if _same_dir(r, me_row)]
            counts = _message_counts(c)
        if not rows:
            return f"你是 {me_row['name']}。同一个文件夹里没有别的 {me_row['kind']} 身份。"
        titles = _titles(rows)
        lines = [f"你是 {me_row['name']}。同一个文件夹里还有这些 {me_row['kind']} 身份："]
        for r in rows:
            notes = [f"对话：{titles[r['id']]}"] if r["id"] in titles else []
            notes.append(f"{counts.get(r['id'], 0)} 条消息")
            if r["trashed_at"]:
                notes.append("在回收站里")
            elif r["archived_at"]:
                notes.append("已归档")
            if not _usable(r, me_row["pid"]):
                state = "在线，正被别的 agent 用着，不能换"
            else:
                state = "在线" if is_online(r) else f"离线（{_ago(r['last_seen'])}）"
            lines.append(f"- {r['name']}  {state}；{'，'.join(notes)}")
        lines.append(f'用 {self._t("switch_identity")}(name="…") 换过去。')
        return "\n".join(lines)

    def switch(self, me: int, name: str) -> tuple[int, str]:
        """换成 name：两个身份交换「谁在用、哪个对话」（_SWAP），返回 (换完以后的 id, 给 agent 的文本)。

        原来的身份换给了 name 原来的状态：name 本来离线、没绑对话的（多开留下的空身份就是这样），
        原来的身份就变成离线；它没有消息的话直接删掉。Codex、dsh 的对话身份是交换绑定的对话。
        """
        with _conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                me_row = self._me(c, me)
                t = c.execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()
                if t is None:
                    raise _Fail(f'错误：找不到 "{name}"')
                if t["id"] == me:
                    raise _Fail(f"错误：你已经是 {name} 了")
                if t["kind"] != me_row["kind"]:
                    raise _Fail(f"错误：只能换成 {me_row['kind']} 类的身份，{name} 是 {t['kind']}")
                if not _same_dir(t, me_row):
                    detail = "" if self.private_paths else f"，{name} 在 {t['launch_cwd']}"
                    raise _Fail(f"错误：只能换成同一个文件夹里的身份{detail}")
                if not _usable(t, me_row["pid"]):
                    raise _Fail(f"错误：{name} 正被别的 agent 用着，不能换")
                sets = ", ".join(f"{k}=?" for k in self._SWAP)
                c.execute(f"UPDATE agents SET {sets}, last_seen=?, archived_at=NULL, trashed_at=NULL WHERE id=?",
                          (*[me_row[k] for k in self._SWAP], now_iso(), t["id"]))
                c.execute(f"UPDATE agents SET {sets} WHERE id=?", (*[t[k] for k in self._SWAP], me))
                left = c.execute("SELECT * FROM agents WHERE id=?", (me,)).fetchone()
                dropped = left["thread_id"] is None and not is_online(left) and not _message_counts(c).get(me) and not _has_group_links(c, me)
                if dropped:
                    c.execute("DELETE FROM agents WHERE id=?", (me,))
                c.execute("COMMIT")
            except _Fail as e:
                c.execute("ROLLBACK")
                return me, str(e)
            except BaseException:
                c.execute("ROLLBACK")
                raise
        old = me_row["name"]
        tail = (f"原来的 {old} 没有消息，已删掉" if dropped
                else f"原来的 {old} 还在，想换回去再用 {self._t('switch_identity')}")
        return int(t["id"]), f"已换成 {name}（{tail}）。"

    # ---- 6.7 set_cwd ----

    def set_cwd(self, me: int, path: str) -> str:
        p = Path(path)
        if not p.is_dir():
            return f"错误：不是已存在的文件夹：{path}"
        stored = str(p.resolve())
        with _conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                self._me(c, me)
                self._touch(c, me)
                c.execute("UPDATE agents SET cwd=? WHERE id=?", (stored, me))
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise
        return f"已设置工作目录：{stored}"

    # ---- 6.8 export_context（渲染在 export 包里，这里只做包装） ----

    def export_context(self, me: int, mode: str = "clean",
                       session_file: str | None = None, *, out_dir: Path | None = None, present=None) -> str:
        """out_dir：导出文件放哪里（默认 FILES_DIR；桥接模式放桥接目录 exports/）。"""
        from .export import ExportError, export_context as run_export

        with _conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                me_row = self._me(c, me)
                self._touch(c, me)
                kind, cwd, name = me_row["kind"], me_row["cwd"], me_row["name"]
                thread = me_row["thread_id"]
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise
        if kind == "agy" and thread and not session_file:
            # agy 的记录按对话 ID 找（brain/<ID>/.system_generated/logs/transcript.jsonl），记录里没有工作目录
            from .export import agy as found_in
            found = found_in.find_by_thread(thread)
            if found:
                session_file = str(found)
        elif kind in ("codex", "dsh") and thread and not session_file:
            # 记下了正在用 kopitiam 的对话：直接用它的记录文件，不用按工作目录猜（也就不用先 set_cwd）
            if kind == "codex":
                from .export import codex as found_in
            else:
                from .export import dsh as found_in
            found = found_in.find_by_thread(thread)
            if found:
                session_file, cwd = str(found), found_in.header_cwd(found) or cwd
        try:
            out, stats = run_export(kind, cwd, name, mode=mode, session_file=session_file, out_dir=out_dir,
                                    private_paths=self.private_paths)
        except ExportError as e:
            return f"错误：{e}"
        verify = ("请先打开开头确认是当前对话。" if kind == bridge.KIND else
                  "请先打开开头确认是不是当前对话；如果不是，用 session_file 参数指定。")
        shown = present(out) if present else out
        return (
            f"已导出 → {shown}\n"
            f"（{kind} 记录：{stats['source']}，{stats['turns']} 轮，{_fmt_size(stats['bytes'])}，模式 {mode}）\n"
            f"{verify}\n"
            f"用 {self._t('send')}(files=[{shown}]) 发给对方。"
        )

    # ---- 网页用的读取接口（不改变任何人的 last_read） ----

    def agents_brief(self) -> list[dict]:
        """所有身份；hidden = 离线超过 7 天（网页主列表不显示，收进「已隐藏」子页面）。"""
        cutoff = _ago_cutoff(WHO_WINDOW)
        with _conn() as c:
            rows = c.execute("SELECT * FROM agents ORDER BY id").fetchall()
            peers = {r["agent_id"]: r for r in c.execute("SELECT * FROM peers")}
        titles = _titles(rows)
        out = []
        for r in rows:
            peer = peers.get(r["id"])
            if r["kind"] == "remote":
                online = peer is not None and peer_online(peer)  # 最近 90 秒内联系上过
            else:
                online = r["kind"] == "human" or is_online(r)
            out.append({
                "id": r["id"],
                "name": r["name"],
                "kind": r["kind"],
                "cwd": r["cwd"],
                "title": titles.get(r["id"]),  # Codex：对应的对话标题
                "online": online,
                "last_seen": r["last_seen"],
                "archived": bool(r["archived_at"]),
                "trashed": bool(r["trashed_at"]),
                "hidden": bool(r["archived_at"] or r["trashed_at"]) or (not online and _is_hidden(r, cutoff, set(peers))),
                "peer_name": peer["name"] if peer is not None else None,
            })
        return out

    def hidden_agents(self) -> list[dict]:
        """「已归档 / 隐藏」子页面：手动归档的、离线超过 7 天的身份，最近出现的排前面，带关联消息数。"""
        cutoff = _ago_cutoff(WHO_WINDOW)
        with _conn() as c:
            rows = c.execute(
                "SELECT * FROM agents WHERE kind <> 'human' ORDER BY last_seen DESC"
            ).fetchall()
            counts = _message_counts(c)
            paired = _peer_agent_ids(c)
        rows = [r for r in rows if _is_hidden(r, cutoff, paired)]
        titles = _titles(rows)
        return [
            {
                "name": r["name"],
                "kind": r["kind"],
                "cwd": r["cwd"],
                "title": titles.get(r["id"]),
                "last_seen": r["last_seen"],
                "ago": _ago(r["last_seen"]),
                "messages": counts.get(r["id"], 0),
                "archived_at": r["archived_at"],
                "trashed_at": r["trashed_at"],
                # 回收站里的到这个时间删除（启动 MCP 或网页时清理）
                "purge_at": _purge_at(r["trashed_at"]) if r["trashed_at"] else None,
                "online": r["kind"] != "remote" and is_online(r),
            }
            for r in rows
        ]

    def forget(self, name: str) -> str:
        """网页手动删除一个身份：只允许离线、而且没有任何消息关联的（否则历史消息会丢名字）。"""
        with _conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                row = c.execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()
                if row is None:
                    raise _Fail(f'错误：找不到 "{name}"')
                if row["kind"] == "human":
                    raise _Fail("错误：不能删除用户身份")
                if is_online(row):
                    raise _Fail(f"错误：{row['name']} 还在线，不能删除")
                if c.execute("SELECT 1 FROM peers WHERE agent_id=?", (row["id"],)).fetchone():
                    raise _Fail(f"错误：{row['name']} 还在团队里，请先解除配对")
                n = _message_counts(c).get(row["id"], 0)
                if n:
                    raise _Fail(f"错误：{row['name']} 有 {n} 条相关消息，只能隐藏、不能删除")
                _delete_identity(c, row["id"])
                c.execute("COMMIT")
            except _Fail as e:
                c.execute("ROLLBACK")
                return str(e)
            except BaseException:
                c.execute("ROLLBACK")
                raise
        return f"已删除 {row['name']}"

    def archive(self, name: str, value: bool = True) -> str:
        """网页手动归档 / 恢复一个 agent（见 agents.archived_at）。在线的也能归档。"""
        with _conn() as c:
            row = c.execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()
            if row is None:
                return f'错误：找不到 "{name}"'
            if row["kind"] in ("human", "remote"):
                return "错误：只能归档 agent（团队里的同事请解除配对）"
            c.execute("UPDATE agents SET archived_at=? WHERE id=?", (now_iso() if value else None, row["id"]))
        return f"已归档 {row['name']}" if value else f"已恢复 {row['name']}"

    def trash(self, name: str, value: bool = True) -> str:
        """网页上把 agent 放进回收站 / 从回收站拿出来（放回原来的地方：归档的还是归档）。"""
        with _conn() as c:
            row = c.execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()
            if row is None:
                return f'错误：找不到 "{name}"'
            if row["kind"] in ("human", "remote"):
                return "错误：只能删除 agent（团队里的同事请解除配对）"
            c.execute("UPDATE agents SET trashed_at=? WHERE id=?", (now_iso() if value else None, row["id"]))
        if value:
            return f"已移到回收站：{row['name']}，{_fmt_time(_purge_at(now_iso()))} 以后连同它的消息一起删除"
        return f"已从回收站恢复 {row['name']}"

    def purge(self, name: str) -> str:
        """回收站里点「永久删除」：现在就连同它的消息一起删掉。只删回收站里的。"""
        with _conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                row = c.execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()
                if row is None or not row["trashed_at"]:
                    raise _Fail(f"错误：{name} 不在回收站里")
                files = _delete_agent(c, row["id"])
                c.execute("COMMIT")
            except _Fail as e:
                c.execute("ROLLBACK")
                return str(e)
            except BaseException:
                c.execute("ROLLBACK")
                raise
        _remove_files(files)
        return f"已永久删除 {row['name']}"

    def messages_after(self, after: int, limit: int = 200) -> list[dict]:
        """user 能看到所有消息（包括 agent 之间互发的）。"""
        # 首次加载（after=0）取最新的 limit 条；之后按升序取，超过 limit 的下次轮询再补，不会漏
        order = "DESC" if after <= 0 else "ASC"
        with _conn() as c:
            rows = c.execute(
                f"SELECT * FROM messages WHERE id > ? ORDER BY id {order} LIMIT ?",
                (after, limit),
            ).fetchall()
            if order == "DESC":
                rows.reverse()
            return self._to_json(c, rows)

    # ---- 群聊管理：只有网页用户建群 / 编辑；agent 通过 send 的 @ 邀请 ----

    @staticmethod
    def _group_fields(title, about):
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 40:
            raise ValueError("群聊标题要在 1～40 个字符之间")
        if not isinstance(about, str) or len(about) > 2000:
            raise ValueError("群聊说明最多 2000 字")
        return title.strip(), about

    @staticmethod
    def _member_names(c, names, *, adding=True):
        if not isinstance(names, list) or any(not isinstance(n, str) for n in names):
            raise ValueError("成员要填名字列表")
        rows = []
        for name in dict.fromkeys(names):
            row = c.execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()
            if row is None:
                raise ValueError(f"找不到成员：{name}")
            if row["kind"] in ("human", "remote"):
                raise ValueError("只能添加或移除本机 agent；user 始终在群里，同事不能加入群聊")
            if adding and (row["archived_at"] or row["trashed_at"]):
                raise ValueError(f"{name} 已归档或在回收站，不能加入群聊")
            rows.append(row)
        return rows

    def create_group(self, me: int, title: str, about: str = "", members: list[str] | None = None) -> dict:
        title, about = self._group_fields(title, about)
        with _conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                if self._me(c, me)["kind"] != "human":
                    raise ValueError("只有用户能在网页上建群")
                rows = self._member_names(c, members if members is not None else [])
                gid = c.execute("INSERT INTO groups(title, about, created_at) VALUES(?, ?, ?)",
                                (title, about, now_iso())).lastrowid
                _group_event(c, gid, me, "created")
                for row in rows:
                    _add_member(c, gid, row["id"], me)
                result = self._group_json(c, c.execute("SELECT * FROM groups WHERE id=?", (gid,)).fetchone())
                c.execute("COMMIT")
                return result
            except BaseException:
                c.execute("ROLLBACK")
                raise

    def update_group(self, me: int, group: int, **changes) -> dict:
        with _conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                if self._me(c, me)["kind"] != "human":
                    raise ValueError("只有用户能在网页上编辑群聊")
                g = c.execute("SELECT * FROM groups WHERE id=?", (group,)).fetchone()
                if g is None:
                    raise ValueError(f"没有群聊 {group}")
                title, about = self._group_fields(changes.get("title", g["title"]), changes.get("about", g["about"]))
                add = self._member_names(c, changes.get("add", []))
                remove = self._member_names(c, changes.get("remove", []), adding=False)
                if {r["id"] for r in add} & {r["id"] for r in remove}:
                    raise ValueError("不能同时添加和移除同一个成员")
                if "archived" in changes and not isinstance(changes["archived"], bool):
                    raise ValueError("archived 要填 true 或 false")
                if title != g["title"]:
                    c.execute("UPDATE groups SET title=? WHERE id=?", (title, group))
                    _group_event(c, group, me, "renamed", detail=title)
                if about != g["about"]:
                    c.execute("UPDATE groups SET about=? WHERE id=?", (about, group))
                    # NOTE: 说明的修改也记入时间线；用 updated 事件，detail 存新的说明。
                    _group_event(c, group, me, "updated", detail=about)
                for r in add:
                    _add_member(c, group, r["id"], me)
                for r in remove:
                    if _group_member(c, group, r["id"]):
                        c.execute("DELETE FROM group_members WHERE group_id=? AND agent_id=?", (group, r["id"]))
                        _group_event(c, group, me, "removed", r["id"])
                if "archived" in changes and changes["archived"] != bool(g["archived_at"]):
                    c.execute("UPDATE groups SET archived_at=? WHERE id=?", (now_iso() if changes["archived"] else None, group))
                    _group_event(c, group, me, "archived" if changes["archived"] else "restored")
                result = self._group_json(c, c.execute("SELECT * FROM groups WHERE id=?", (group,)).fetchone())
                c.execute("COMMIT")
                return result
            except BaseException:
                c.execute("ROLLBACK")
                raise

    @staticmethod
    def _group_json(c, g) -> dict:
        members = [r[0] for r in c.execute("SELECT a.name FROM group_members m JOIN agents a ON a.id=m.agent_id"
                                         " WHERE m.group_id=? ORDER BY a.id", (g["id"],))]
        last = c.execute("SELECT m.id, m.created_at AS time, a.name AS sender, SUBSTR(m.text, 1, 100) AS preview"
                         " FROM messages m JOIN agents a ON a.id=m.sender_id WHERE m.group_id=? ORDER BY m.id DESC LIMIT 1",
                         (g["id"],)).fetchone()
        count, unread = c.execute("SELECT COUNT(*), COALESCE(SUM(id>COALESCE((SELECT upto FROM group_seen WHERE group_id=?), 0)"
                                  " AND sender_id<>(SELECT id FROM agents WHERE name='user')), 0) FROM messages WHERE group_id=?",
                                  (g["id"], g["id"])).fetchone()
        event_id = c.execute("SELECT COALESCE(MAX(id), 0) FROM group_events WHERE group_id=?", (g["id"],)).fetchone()[0]
        return dict(g) | {"members": [*members, "user"], "last": dict(last) if last else None,
                          "count": count, "unread": unread, "event_id": event_id}

    def groups_brief(self) -> list[dict]:
        with _conn() as c:
            groups = [self._group_json(c, g) for g in c.execute("SELECT * FROM groups")]
        return sorted(groups, key=lambda g: ((g["last"] or {}).get("time", g["created_at"]),
                                             (g["last"] or {}).get("id", 0), g["id"]), reverse=True)

    def group_messages(self, me: int, group: int, limit: int = 200) -> dict:
        with _conn() as c:
            try:
                _check_group(c, group, me, history=True)
            except _Fail as e:
                raise ValueError(str(e).removeprefix("错误：")) from None
            rows = list(reversed(c.execute("SELECT * FROM messages WHERE group_id=? ORDER BY id DESC LIMIT ?",
                                          (group, max(1, min(limit, 200)))).fetchall()))
            since = rows[0]["created_at"] if len(rows) == limit else ""
            events = c.execute("SELECT e.id, e.at AS time, e.kind, e.detail, a.name AS actor, b.name AS agent"
                               " FROM group_events e LEFT JOIN agents a ON a.id=e.actor_id LEFT JOIN agents b ON b.id=e.agent_id"
                               " WHERE e.group_id=? AND e.at>=? ORDER BY e.at, e.id", (group, since)).fetchall()
            return {"messages": self._to_json(c, rows), "events": [dict(e) for e in events]}

    def seen_group(self, group: int, upto: int) -> None:
        with _conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                if c.execute("SELECT 1 FROM groups WHERE id=?", (group,)).fetchone() is None:
                    raise ValueError(f"没有群聊 {group}")
                top = c.execute("SELECT COALESCE(MAX(id), 0) FROM messages WHERE group_id=?", (group,)).fetchone()[0]
                c.execute("INSERT INTO group_seen(group_id, upto) VALUES(?, ?)"
                          " ON CONFLICT(group_id) DO UPDATE SET upto=MAX(upto, excluded.upto)",
                          (group, min(max(0, upto), top)))
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise

    def messages_with(self, name: str, limit: int = 200) -> list[dict]:
        """某个 agent 发的、和单独发给它的最近 limit 条（id 升序）。网页进入对话时用来补全历史。"""
        with _conn() as c:
            row = c.execute("SELECT id FROM agents WHERE name=?", (name,)).fetchone()
            if row is None:
                return []
            aid = row["id"]
            rows = []
            for m in c.execute("SELECT * FROM messages ORDER BY id DESC"):
                if m["sender_id"] == aid or aid in self._targets(m["to_ids"]):
                    rows.append(m)
                    if len(rows) >= limit:
                        break
            rows.reverse()
            return self._to_json(c, rows)

    def _to_json(self, c, rows) -> list[dict]:
        names = {r["id"]: r["name"] for r in c.execute("SELECT id, name FROM agents")}
        kinds = {r["id"]: r["kind"] for r in c.execute("SELECT id, kind FROM agents")}
        atts: dict[int, list[sqlite3.Row]] = {}
        ids = [m["id"] for m in rows]
        delivery: dict[int, dict] = {}
        if ids:
            marks = ",".join("?" * len(ids))
            for r in c.execute(f"SELECT * FROM attachments WHERE message_id IN ({marks}) ORDER BY id", ids):
                atts.setdefault(r["message_id"], []).append(r)
            delivery = _delivery(c, f"message_id IN ({marks})", ids)
        out = []
        for m in rows:
            item = {
                "id": m["id"],
                "time": m["created_at"],
                "sender": names.get(m["sender_id"], "?"),
                "sender_kind": kinds.get(m["sender_id"], "?"),
                "to": [names.get(i, "?") for i in self._targets(m["to_ids"])],
                "text": m["text"],
                "group": m["group_id"],
                "to_all": bool(m["to_all"]) if m["to_all"] is not None else None,
                "files": [
                    {"name": a["orig_name"], "path": a["path"], "size": a["size"]}
                    for a in atts.get(m["id"], [])
                ],
            }
            if m["id"] in delivery:
                item["delivery"] = delivery[m["id"]]
            out.append(item)
        return out

    def delivery_updates(self) -> dict[str, dict]:
        """发往别的电脑的消息里，还没送达的、和最近 10 分钟内状态变过的；网页用来刷新「已送达」。"""
        with _conn() as c:
            return {str(k): v for k, v in _delivery(
                c, "message_id IN (SELECT message_id FROM outbox WHERE status='pending' OR updated_at > ?)",
                [time.time() - 600]).items()}

    # ---- 格式化 ----

    def _format(self, rows) -> str:
        with _conn() as c:
            names = {r["id"]: r["name"] for r in c.execute("SELECT id, name FROM agents")}
            groups = {r["id"]: r["title"] for r in c.execute("SELECT id, title FROM groups")}
            atts: dict[int, list[sqlite3.Row]] = {}
            for r in c.execute("SELECT * FROM attachments ORDER BY id"):
                atts.setdefault(r["message_id"], []).append(r)
        blocks = []
        for m in rows:
            sender = names.get(m["sender_id"], "?")
            targets = self._targets(m["to_ids"])
            to_disp = "所有人" if not targets else "、".join(names.get(i, "?") for i in targets)
            label = ""
            if m["group_id"] is not None:
                label = f"[群聊 {m['group_id']}·{groups.get(m['group_id'], '?')}] "
                to_disp = "全体" if m["to_all"] else "、".join("@" + names.get(i, "?") for i in targets)
            lines = [f"#{m['id']} {_fmt_time(m['created_at'])} {label}{sender} → {to_disp}", m["text"]]
            for a in atts.get(m["id"], []):
                path = self.share(a["path"]) if self.share else a["path"]
                lines.append(f"  📎 {path} ({_fmt_size(a['size'])})")
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)
