"""一览：汇总点名积压，把手动叫醒请求留给感知线程。"""
from __future__ import annotations

import time
import uuid
from collections import Counter, defaultdict

from .. import db
from ..config import WAKE_NEEDS_YOU, WHO_WINDOW
from . import claude_bridge, detector, service


def _status(row, pending, *, online, running, paused, reason, busy, now):
    if not pending:
        return "clear", False
    if not online:
        return "offline", True
    if reason:
        return "manual", True
    if not running or paused or row["enabled"] == 0:
        return "disabled", True
    oldest = pending[0]["id"]
    note_upto = row["note_upto"]
    # 升级前的结果没记消息编号，用已感知的位置判断它是否还可能相关。
    relevant_note = (oldest <= (row["seen_upto"] or 0) if note_upto is None
                     else any(msg["id"] == note_upto for msg in pending))
    note = (row["note"] or "") if relevant_note else ""
    if note:
        if "连续来回超过" in note or "来回上限是 0" in note:
            return "limited", True
        if note.startswith("叫醒失败："):
            return "failed", True
        if note.startswith(detector.WAITING_NOTE_PREFIX):
            return "waiting", False
    if oldest <= (row["woken_upto"] or 0):
        overdue = busy is not True and row["woken_at"] is not None and now - row["woken_at"] >= WAKE_NEEDS_YOU
        if note.startswith(claude_bridge.PENDING_NOTE):
            return "receiving", overdue
        if overdue:
            return "unread", True
        return "delivered", False
    if oldest <= (row["seen_upto"] or 0):
        return "missed", True
    return "new", False


def snapshot(*, include_agents: bool = True, wake: dict | None = None) -> dict:
    running, paused = (wake["running"], wake["paused"]) if wake is not None else (service.is_running(), detector.paused())
    cutoff = db._ago_cutoff(WHO_WINDOW)
    now = time.time()
    with db._conn() as c:
        c.execute("BEGIN")
        rows = c.execute(
            "SELECT a.*, w.enabled, w.seen_upto, w.woken_upto, w.woken_at, w.note, w.note_upto, w.manual_id"
            " FROM agents a LEFT JOIN wake_state w ON w.agent_id=a.id"
            " WHERE a.kind NOT IN ('human', 'remote') AND a.archived_at IS NULL AND a.trashed_at IS NULL"
            " ORDER BY a.id"
        ).fetchall()
        online = {row["id"]: db.is_online(row) for row in rows}
        candidates = {row["id"]: row for row in rows if online[row["id"]] or row["last_seen"] >= cutoff}
        names = {r["id"]: r["name"] for r in c.execute("SELECT id, name FROM agents")}
        user = next(aid for aid, name in names.items() if name == "user")
        backlog = defaultdict(list)
        broadcasts = Counter()
        if candidates:
            start = min(row["last_read"] for row in candidates.values())
            for msg in detector.unread_rows(c, start, include_broadcasts=include_agents):
                for aid in detector.mention_targets(msg, user):
                    if aid in candidates and msg["id"] > candidates[aid]["last_read"]:
                        backlog[aid].append(msg)
                if include_agents:
                    targets = db.Chat._targets(msg["to_ids"])
                    group_broadcast = msg["group_id"] is not None and msg["to_all"] and msg["sender_id"] != user
                    if not targets or group_broadcast:
                        for aid in candidates if not targets else targets:
                            if aid in candidates and aid != msg["sender_id"] and msg["id"] > candidates[aid]["last_read"]:
                                broadcasts[aid] += 1
    shown = [row for aid, row in candidates.items() if online[aid] or backlog[aid]]
    titles = db._titles(shown) if include_agents else {}
    agents = []
    needs_you = 0
    for row in shown:
        aid = row["id"]
        pending = backlog[aid]
        if not include_agents and not pending:
            continue
        agent = dict(row)
        is_online = online[aid]
        adapter = service.ADAPTERS.get(row["kind"])
        overdue = row["woken_at"] is not None and now - row["woken_at"] >= WAKE_NEEDS_YOU
        read_activity = include_agents or (pending and (overdue or hasattr(adapter, "manual_block")))
        activity = service.activity(agent) if is_online and read_activity else None
        wake_info = (wake["agents"].get(row["name"]) if wake is not None else None)
        reason = service.manual_reason(agent, wake=wake_info, activity_state=activity) if is_online and pending else None
        status, needs = _status(row, pending, online=is_online, running=running, paused=paused,
                                reason=reason, busy=activity["busy"] if activity else None, now=now)
        needs_you += int(needs)
        if include_agents:
            open_link = getattr(adapter, "open_link", None)
            groups = {msg["group_id"]: msg["group_title"] for msg in pending if msg["group_id"] is not None}
            agents.append({
                "name": row["name"], "kind": row["kind"], "title": titles.get(aid), "cwd": row["cwd"],
                "online": is_online, "activity": activity, "status": status, "needs_you": needs, "reason": reason,
                "open_url": open_link(agent) if open_link and status == "manual" else None,
                "note": (row["note"] or "") if status in ("failed", "limited") else "",
                "can_wake": needs and status not in ("offline", "manual"),
                "wake_pending": bool(row["manual_id"]),
                "unread_count": len(pending), "broadcast_count": broadcasts[aid],
                "oldest_at": pending[0]["created_at"] if pending else None,
                "oldest_group": pending[0]["group_id"] if pending else None,
                "senders": list(dict.fromkeys(names.get(msg["sender_id"], "?") for msg in pending)),
                "groups": [{"id": gid, "title": title} for gid, title in groups.items()],
            })
    return {"running": running, "paused": paused, "needs_you": needs_you, "agents": agents}


def request_wake(name: str, user: int) -> None:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("请选择要叫醒的 agent")
    if not service.is_running():
        raise ValueError("自动唤醒没在运行")
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT * FROM agents WHERE name=? AND kind NOT IN ('human', 'remote')"
                        " AND archived_at IS NULL AND trashed_at IS NULL", (name,)).fetchone()
        if row is None or not db.is_online(row):
            raise ValueError("这个 agent 没开，打开后在它的对话里说「看一下聊天室」")
        reason = service.manual_reason(dict(row))
        if reason:
            raise ValueError(reason)
        if not any(row["id"] in detector.mention_targets(msg, user) for msg in detector.unread_rows(c, row["last_read"])):
            raise ValueError("已经没有点名未读消息")
        c.execute("INSERT INTO wake_state(agent_id, manual_id, user_at) VALUES(?, ?, ?)"
                  " ON CONFLICT(agent_id) DO UPDATE SET manual_id=COALESCE(wake_state.manual_id, excluded.manual_id),"
                  " user_at=MAX(COALESCE(wake_state.user_at, 0), excluded.user_at)",
                  (row["id"], uuid.uuid4().hex, time.time()))
        c.execute("COMMIT")
