"""claude-bridge 适配器：叫醒桥接模式接入的 Claude Code（见 bridge.py），按会话实例 iid 工作。

那边每个 Claude Code 进程有一个轮询进程：每 5 秒刷新 bridge/sessions/<iid>.json（心跳、忙闲、已交付的唤醒），
每秒查一次 bridge/wake/<iid>/，读到唤醒文件就交给 Claude（闲着马上开始新的一轮，忙着就等这一轮结束），然后删掉文件。

- check：心跳新鲜（20 秒内）并且 wake_ready 才叫得醒。没带 caller 的兜底身份（host 不是 bridge）叫不醒。
- activity / defer：看心跳文件里的 busy / busy_since。busy 为 null 就是「不确定」（读不到对话记录，不做推测）；
  在跑超过 30 分钟按被打断了处理（和原生 Claude 一样，见 signals.STATE_STALE）。
- wake：原子写 wake/<iid>/<wake_id>.json。wake_id 按字典序递增（<12 位消息 id>-<agent id>[-m<手动编号>]），
  同一批消息重试时编号不变，那边按编号去重。
- 交付确认（remind）：wake_id 出现在心跳文件的 wake_taken 里，就把网页上的「等它接收」改成「已叫醒」。
- 用户发言（typed）：每轮拿走 events/ 里的事件，user_prompt 就让它和别的 agent 之间的来回重新计数。
"""
from __future__ import annotations

import json
import os
import time
from contextlib import closing
from datetime import datetime

from .. import bridge, db
from . import detector, signals

PENDING_NOTE = "已写进唤醒文件，等它接收"
DELIVERED_NOTE = "已叫醒"
BUSY_NOTE = "这一轮做完后，还有点名未读才叫醒"


def _iid(agent: dict) -> str | None:
    return agent.get("thread_id") if agent.get("host") == bridge.HOST else None


def check(agent: dict) -> str | None:
    iid = _iid(agent)
    if iid is None:
        return bridge.FALLBACK_REASON
    return bridge.wake_problem(iid)


def _timestamp(value) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def activity(agent: dict) -> dict:
    unknown = {"busy": None, "since": None, "source": "hook"}
    iid = _iid(agent)
    got = bridge.session(iid) if iid else None
    if got is None:
        return unknown
    busy = got[1].get("busy")
    if type(busy) is not bool:
        return unknown
    since = _timestamp(got[1].get("busy_since")) if busy else None
    if busy and since is not None and time.time() - since > signals.STATE_STALE:
        return unknown  # 在跑太久没有结束事件：多半是被 Esc 打断了
    return {"busy": busy, "since": since, "source": "hook"}


def defer(agent: dict) -> str | None:
    return BUSY_NOTE if activity(agent)["busy"] is True else None


def wake_id(call) -> str:
    base = f"{max(call.message_ids):012d}-{call.agent_id}"
    return f"{base}-m{call.manual_id}" if call.manual_id else base


def wake(call) -> str:
    iid = call.thread_id if call.host == bridge.HOST else None
    if not bridge.valid_iid(iid):
        raise RuntimeError("这个身份没有对应的会话")
    wid = wake_id(call)
    body = {"protocol": bridge.PROTOCOL, "id": wid, "text": call.text, "upto": max(call.message_ids),
            "name": call.name, "senders": call.senders, "count": len(call.message_ids)}
    bridge.atomic_write(bridge.bridge_dir() / "wake" / iid / f"{wid}.json", json.dumps(body, ensure_ascii=False))
    return PENDING_NOTE


def remind() -> None:
    """写出去的唤醒被那边接走了（wake_taken 里有它的编号）：网页上改成「已叫醒」。"""
    with closing(db.connect()) as c:
        rows = c.execute(
            "SELECT a.id, a.thread_id, w.woken_upto, w.note FROM agents a JOIN wake_state w ON w.agent_id=a.id"
            " WHERE a.kind=? AND a.host=? AND w.note LIKE ?", (bridge.KIND, bridge.HOST, PENDING_NOTE + "%")).fetchall()
        for r in rows:
            got = bridge.session(r["thread_id"])
            taken = got[1].get("wake_taken") if got else None
            if not isinstance(taken, list):
                continue
            base = f"{r['woken_upto']:012d}-{r['id']}"
            if any(isinstance(t, str) and (t == base or t.startswith(base + "-m")) for t in taken):
                c.execute("UPDATE wake_state SET note=? WHERE agent_id=? AND note=?",
                          (DELIVERED_NOTE + r["note"][len(PENDING_NOTE):], r["id"], r["note"]))


remind_manual = remind  # 暂停期间手动叫醒的也要确认


def typed() -> None:
    """拿走 events/ 里那边记下的事件（先改名再读，读完删除）。user_prompt = 用户自己在这个会话里打了字。"""
    folder = bridge.bridge_dir() / "events"
    try:
        names = [n for n in os.listdir(folder) if n.endswith(".json") and not n.startswith(".")]
    except OSError:
        return
    for name in sorted(names):
        f = folder / name
        tmp = folder / f".{name}.taking.tmp"
        try:
            os.replace(f, tmp)
        except OSError:
            continue  # 正被写着，下一轮再拿
        try:
            obj = json.loads(tmp.read_text(encoding="utf-8"))
            at = tmp.stat().st_mtime  # 改名不改修改时间：就是那边写下它的时间
        except (OSError, ValueError):
            obj, at = None, None
        tmp.unlink(missing_ok=True)
        if not isinstance(obj, dict) or obj.get("protocol", bridge.PROTOCOL) != bridge.PROTOCOL:
            continue
        if obj.get("type") == "user_prompt":  # 不认识的类型直接丢掉
            iid = obj.get("iid")
            if not bridge.valid_iid(iid):
                iid = name[:-len(".json")].rpartition("-")[0]
            if bridge.valid_iid(iid):
                detector.user_spoke(bridge.KIND, thread=iid, at=at)


def cleanup() -> None:
    try:
        bridge.cleanup()
    except Exception:
        pass
