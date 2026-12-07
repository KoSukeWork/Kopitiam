"""感知模块：看有没有点名发给某个开着的 agent 的新消息，按规则决定叫醒谁。

只读写数据库，不管怎么叫醒——那是适配器的事（wake/<kind>.py）。规则：
1. 点名发给它的消息才叫醒；用户在群里发给全体也叫醒。agent 群发、群外广播和已归档的群不叫醒。
2. 用户发的（包括转发的）总是叫醒；agent 发给 agent 的，两个 agent 之间连续来回超过上限就不叫醒
   （消息照常送到）。用户对其中任何一个说话（在 kopitiam 里发消息，或者直接在它的窗口里打字，见 user_spoke）、
   或者两个 agent 之间 WAKE_CHAIN_IDLE 没说话，就重新计数。
3. 叫醒以后，它读到那一批之前，再来新消息不重复叫。但如果 agent 换了进程（重开过）、或者过了 WAKE_RETRY
   还没读，说明那次多半没送到，就从没读的地方再交一次（接收端按叫醒编号去重）。
4. 没开着的、用户归档了或者放进回收站的 agent 不管；暂停期间和刚开始感知时的旧消息不补叫。
5. 适配器可以在 agent 忙时暂缓叫醒，保留未读点名，下轮重新判断。
"""
from __future__ import annotations

import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

from .. import bridge, db
from ..config import WAKE_CHAIN_IDLE, WAKE_MAX_ROUNDS, WAKE_RETRY


@dataclass
class WakeCall:
    """这一轮要叫醒的一个 agent。"""
    agent_id: int
    name: str
    kind: str
    pid: int | None
    message_ids: list[int]
    senders: list[str]
    prev_woken_upto: int = 0  # 叫醒失败时恢复成这个值，下一条新消息还能再叫
    text: str = field(default="")
    thread_id: str | None = None  # 要叫醒的对话（只有 Codex 有，见 agents.thread_id）
    host: str | None = None  # 托管它的是哪一类进程（见 agents.host）
    manual_id: str | None = None

    @property
    def wake_id(self) -> str:
        """这一次叫醒的唯一编号，适配器那边用来去重（同一次叫醒只生效一次）。"""
        upto = max(self.message_ids)
        prefix = f"{upto:012d}-{self.agent_id}" if self.kind == bridge.KIND else f"{self.agent_id}-{upto}"
        return f"{prefix}-m{self.manual_id}" if self.manual_id else prefix


def paused() -> bool:
    return db.get_meta("wake_paused") == "1"


def set_paused(value: bool) -> None:
    db.set_meta("wake_paused", "1" if value else "0")


def max_rounds() -> int:
    try:
        return max(0, int(db.get_meta("wake_max_rounds") or WAKE_MAX_ROUNDS))
    except ValueError:
        return WAKE_MAX_ROUNDS


def set_max_rounds(n: int) -> None:
    if not 0 <= n <= 100:
        raise ValueError("来回上限要在 0～100 之间（0 = agent 之间不叫醒）")
    db.set_meta("wake_max_rounds", str(n))


WAKE_PREFIX = "kopitiam：你有 "
WAITING_NOTE_PREFIX = "等它忙完："


def wake_text(senders: list[str], count: int, rooms: dict[int | None, dict] | None = None,
              prefix: str | None = None) -> str:
    """prefix：工具名前缀（桥接模式是 kopitiam_，提示里写成 kopitiam_read）；不给就是「kopitiam 的 read」。"""
    who = "、".join(senders)
    read, send = (f"{prefix}read", f"{prefix}send") if prefix else ("kopitiam 的 read", "send")
    if rooms and any(g is not None for g in rooms):
        parts = []
        for g, room in rooms.items():
            label = f"群聊 {g}「{room['title']}」" if g is not None else "单聊"
            number = f" {room['count']} 条" if len(rooms) > 1 else ""
            parts.append(f"{label}{number}，来自 {'、'.join(room['senders'])}")
        replies = "、".join(f"{send}(group={g})" for g in rooms if g is not None)
        return (f"{WAKE_PREFIX}{count} 条新消息（{'；'.join(parts)}）。请调用 {read} 查看，按内容处理；"
                f"回复群聊用 {replies}，要谁动手就 @ 谁。" + (f"单聊照常用 {send} 发给对方。" if None in rooms else ""))
    return (f"{WAKE_PREFIX}{count} 条新消息（来自 {who}）。请调用 {read} 查看，"
            f"按内容处理；需要回复就用 {send} 发给对方。")


def user_spoke(kind: str, *, pid: int | None = None, thread: str | None = None, at: float | None = None) -> None:
    """用户直接在 agent 自己的窗口里发了消息（是不是用户发的，由适配器判断）。

    记下时间 at（默认现在）：它和别的 agent 之间的来回从这里重新计数，和用户在 kopitiam 里对它说话一样。
    身份按对话 ID（thread）或者进程号（pid）找，用哪个由适配器给。
    """
    col, value = ("thread_id", thread) if thread else ("pid", pid)
    if not value:
        return
    now = time.time()
    at = min(float(at), now) if isinstance(at, (int, float)) else now
    with closing(db.connect()) as c:
        c.execute("UPDATE wake_state SET user_at=MAX(COALESCE(user_at, 0), ?)"
                  f" WHERE agent_id IN (SELECT id FROM agents WHERE kind=? AND {col}=?)", (at, kind, value))


def _targets(to_ids: str) -> list[int]:
    return db.Chat._targets(to_ids)


def unread_rows(c, start: int, *, include_broadcasts: bool = False):
    # 群外广播没有收件人。只查点名时跳过，不需要将历史广播带到 Python。
    broadcasts = "" if include_broadcasts else " AND m.to_ids <> '[]'"
    return c.execute(
        "SELECT m.id, m.sender_id, m.to_ids, m.created_at, m.group_id, m.to_all,"
        " g.title AS group_title, g.archived_at AS group_archived FROM messages m"
        f" LEFT JOIN groups g ON g.id=m.group_id WHERE m.id > ?{broadcasts} ORDER BY m.id", (start,),
    )


def mention_targets(message, user: int) -> list[int]:
    """感知和一览共用：只算点名、用户群发，排除已归档群及发给自己。"""
    if message["group_archived"] or (message["group_id"] is not None and message["to_all"]
                                    and message["sender_id"] != user):
        return []
    return [aid for aid in _targets(message["to_ids"]) if aid != message["sender_id"]]


def _ts(iso: str) -> float:
    try:
        return datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return 0.0


def chain_len(c, a: int, b: int, upto: int, user: int, idle: float = WAKE_CHAIN_IDLE, since: float = 0.0) -> int:
    """到 upto 为止，a 和 b 之间连续互发了几条（点名互发的才算）。

    往回数：遇到用户对 a 或 b 说话（含广播）就停；相邻两条隔了 idle 秒以上也停；
    数到 since（用户最近一次直接在 a 或 b 的窗口里打字）以前的也停。
    """
    rows = c.execute(
        "SELECT id, sender_id, to_ids, created_at, group_id, to_all FROM messages"
        " WHERE id <= ? AND sender_id IN (?, ?, ?) ORDER BY id DESC LIMIT 500",
        (upto, a, b, user),
    ).fetchall()
    n = 0
    prev: float | None = None
    for r in rows:
        t = _targets(r["to_ids"])
        if r["sender_id"] == user:
            if not t or a in t or b in t:
                break
            continue
        if r["group_id"] is not None and r["to_all"]:
            continue  # agent 的群发不计数，也不打断。
        other = b if r["sender_id"] == a else a
        if other not in t:
            continue  # a 或 b 发给别人、或者广播：不算，也不打断
        ts = _ts(r["created_at"])
        if ts < since or (prev is not None and prev - ts > idle):
            break
        n += 1
        prev = ts
    return n


def scan(check: Callable[[dict], str | None],
         manual_check: Callable[[dict], str | None] | None = None, *,
         defer: Callable[[dict], str | None] | None = None) -> list[WakeCall]:
    """一轮感知。返回这一轮要叫醒的 agent，并在库里记下（同一批不会再叫第二次）。

    check(agent) 由适配器提供：能叫醒返回 None，叫不醒返回原因（记在 note 里给网页显示）。
    defer(agent) 返回等待原因时保留进度和未读，下一轮重新确认。手动叫醒跳过等待。
    """
    db.init_db()
    user = db.user_id()
    limit = max_rounds()
    stop = paused()
    calls: list[WakeCall] = []
    with closing(db.connect()) as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            top = c.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
            names = {r["id"]: r["name"] for r in c.execute("SELECT id, name FROM agents")}
            agents = c.execute(
                "SELECT a.*, w.agent_id AS w_id, w.enabled, w.seen_upto, w.woken_upto, w.woken_pid, w.woken_at,"
                " w.user_at, w.manual_id, w.note, w.note_upto FROM agents a LEFT JOIN wake_state w ON w.agent_id = a.id"
                " WHERE a.kind NOT IN ('human', 'remote')"
            ).fetchall()
            spoke = {a["id"]: a["user_at"] or 0.0 for a in agents}
            for a in agents:
                if a["w_id"] is None:
                    # 第一次见到：从现在开始算，以前的消息不补叫
                    c.execute("INSERT INTO wake_state(agent_id, seen_upto) VALUES(?, ?)", (a["id"], top))
                    continue
                manual = a["manual_id"]
                if manual:
                    c.execute("UPDATE wake_state SET manual_id=NULL WHERE agent_id=?", (a["id"],))
                unread = a["woken_upto"] > a["last_read"]  # 上次叫醒的那一批还没读
                # 那次多半没送到：agent 换了进程（重开过），或者过了 WAKE_RETRY 还没读。
                # 从没读的地方重新交一次；接收端按叫醒编号去重，真送到过的不会重复。
                redo = unread and (a["woken_pid"] != a["pid"]
                                   or time.time() - (a["woken_at"] or time.time()) >= WAKE_RETRY)
                start = a["last_read"] if manual or redo else max(a["seen_upto"], a["last_read"])
                was_deferred = (a["note"] or "").startswith(WAITING_NOTE_PREFIX)
                if start >= top:
                    if was_deferred:
                        c.execute("UPDATE wake_state SET note=NULL, note_upto=NULL WHERE agent_id=?", (a["id"],))
                    continue
                available = (not a["archived_at"] and not a["trashed_at"] and db.is_online(a)
                             and (manual or not stop and a["enabled"]))
                pending = [r for r in unread_rows(c, start) if a["id"] in mention_targets(r, user)] if available else []
                ok = [r for r in pending
                      if manual or r["sender_id"] == user
                      or chain_len(c, a["id"], r["sender_id"], r["id"], user,
                                   since=max(spoke[a["id"]], spoke.get(r["sender_id"], 0.0))) <= 2 * limit]
                waiting_for_read = bool(ok) and unread and not (manual or redo)
                why = None
                if ok:
                    agent = dict(a)
                    why = (manual_check or check)(agent) if manual else check(agent)
                    waiting = defer(agent) if defer and not manual and not why else None
                    if waiting:
                        note = WAITING_NOTE_PREFIX + waiting
                        if note != a["note"] or ok[-1]["id"] != a["note_upto"]:
                            c.execute("UPDATE wake_state SET note=?, note_upto=? WHERE agent_id=?",
                                      (note, ok[-1]["id"], a["id"]))
                        continue  # 不推进 seen_upto，也不记录叫醒
                if was_deferred:
                    c.execute("UPDATE wake_state SET note=NULL, note_upto=NULL WHERE agent_id=?", (a["id"],))
                if waiting_for_read and not why:
                    continue  # 上一批没读，新点名留到读完或重试时再判断
                c.execute("UPDATE wake_state SET seen_upto=MAX(seen_upto, ?) WHERE agent_id=?", (top, a["id"]))
                if not pending:
                    continue  # 暂停、离线等期间照旧只扫过，不补叫
                if not ok:
                    who = "、".join(dict.fromkeys(names.get(r["sender_id"], "?") for r in pending))
                    note = (f"和 {who} 连续来回超过 {limit} 次，没有叫醒（你说一句话就重新计数）" if limit
                            else f"{who} 发来的没有叫醒（来回上限是 0：只有你发的消息才叫醒 agent）")
                    c.execute("UPDATE wake_state SET note=?, note_upto=? WHERE agent_id=?",
                              (note, pending[-1]["id"], a["id"]))
                    continue
                if why:
                    c.execute("UPDATE wake_state SET note=?, note_upto=? WHERE agent_id=?",
                              (why, ok[-1]["id"], a["id"]))
                    continue
                senders = list(dict.fromkeys(names.get(r["sender_id"], "?") for r in ok))
                call = WakeCall(a["id"], a["name"], a["kind"], a["pid"], [r["id"] for r in ok], senders,
                                prev_woken_upto=a["woken_upto"], thread_id=a["thread_id"], host=a["host"], manual_id=manual)
                rooms = {}
                for r in ok:
                    gid = r["group_id"]
                    room = rooms.setdefault(gid, {"title": r["group_title"] or "", "count": 0, "senders": []})
                    room["count"] += 1
                    sender = names.get(r["sender_id"], "?")
                    if sender not in room["senders"]:
                        room["senders"].append(sender)
                call.text = wake_text(senders, len(ok), rooms,
                                      prefix=bridge.TOOL_PREFIX if a["kind"] == bridge.KIND else None)
                c.execute("UPDATE wake_state SET woken_upto=?, woken_pid=?, woken_at=?, woken_id=?, note=NULL, note_upto=NULL"
                          " WHERE agent_id=?", (max(call.message_ids), a["pid"], time.time(), call.wake_id, a["id"]))
                calls.append(call)
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
    return calls


def record(call: WakeCall, error: str | None, note: str | None = None) -> None:
    """适配器叫完以后记结果；失败时恢复 woken_upto，下一条新消息还能再叫。

    note：适配器自己的说法（比如 Codex 桌面版只是「交给它，这一轮做完再读」），不给就是「已叫醒」。
    """
    upto = max(call.message_ids)
    with closing(db.connect()) as c:
        if error:
            c.execute("UPDATE wake_state SET woken_upto=?, woken_id=NULL, note=?, note_upto=?"
                      " WHERE agent_id=? AND woken_id=?",
                      (call.prev_woken_upto, f"叫醒失败：{error}", upto, call.agent_id, call.wake_id))
        else:
            what = f"{'、'.join(call.senders)} 的 {len(call.message_ids)} 条"
            c.execute("UPDATE wake_state SET woken_at=?, note=?, note_upto=? WHERE agent_id=? AND woken_id=?",
                      (time.time(), f"{note}（{what}）" if note else f"已叫醒（{what}）", upto,
                       call.agent_id, call.wake_id))


def set_enabled(agent_id: int, value: bool) -> None:
    with closing(db.connect()) as c:
        c.execute("INSERT INTO wake_state(agent_id, enabled, seen_upto)"
                  " VALUES(?, ?, (SELECT COALESCE(MAX(id), 0) FROM messages))"
                  " ON CONFLICT(agent_id) DO UPDATE SET enabled=excluded.enabled",
                  (agent_id, 1 if value else 0))


def states() -> dict[int, dict]:
    """agent id → {enabled, note, note_upto, woken_at}，给网页显示。"""
    with closing(db.connect()) as c:
        return {r["agent_id"]: {"enabled": bool(r["enabled"]), "note": r["note"] or "", "note_upto": r["note_upto"],
                                "woken_at": r["woken_at"]}
                for r in c.execute("SELECT * FROM wake_state")}

