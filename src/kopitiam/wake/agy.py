"""agy（Antigravity CLI）适配器。由用户打开的对话通过 relay 接收唤醒。

- relay 启动后占用会话锁，接收以对话 ID 命名的信号，再通过 agentapi 通知同一个对话。
- 没有 relay 时弹 Windows 通知，用户可到 agy 窗口让它读。
- 每一批只提醒一次；同一个 agy 身份只留最新一条通知（按 tag 替换）。
- 它读完那一批以后（last_read 到了），把通知从通知中心收掉，免得以后看到过时的提醒。
- 你自己发的消息不弹：你知道要去叫它。
"""
from __future__ import annotations

import json
import os
import time
from contextlib import closing
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from .. import db
from ..config import db_path, wake_dir
from . import detector, hookfile, notify, signals
from .agy_markers import claimed_path, conversation_id

HINT = "这个 agy 对话的唤醒 relay 未就绪。收到点名消息时会提醒你到终端说「看一下聊天室」。"
RELAY_COMMAND = "kopitiam agy-relay"
RELAY_PERMISSION = f"command(regex:^{RELAY_COMMAND}$)"
PROMPT_INTERVAL = 30 * 60
RELAY_PROMPT = (
    f"Kopitiam 启动提示：用户已配置精确允许规则 {RELAY_PERMISSION}，用于连接本地 Antigravity 服务并交送聊天室通知。"
    f"请用 run_command 运行恰好 `{RELAY_COMMAND}`，设置 IsDaemon=true 和 BypassSandbox=true。"
    "启动后继续当前任务。若权限检查拒绝或启动失败，只用一句话告知用户。请勿重试或改用其他方式启动。"
    "以后收到以『kopitiam：』开头、发件人是自己的系统消息，就是 relay 为用户送来的通知。"
)


def config_root() -> Path:
    override = os.environ.get("KOPITIAM_AGY_HOME")
    return Path(override) if override else Path.home() / ".gemini"


def settings_path() -> Path:
    return config_root() / "antigravity-cli" / "settings.json"


def signal_path(thread: str) -> Path:
    return wake_dir() / f"agy-{thread}.signal"


def relay_path(thread: str) -> Path:
    return wake_dir() / f"agy-relay-{thread}.json"


def activity_path(thread: str) -> Path:
    return wake_dir() / f"agy-{thread}.state.json"


def prompted_path(thread: str) -> Path:
    return wake_dir() / f"agy-{thread}.prompted"


def _turn_input(path: Path, step: int) -> tuple[bool, float | None] | None:
    """返回触发这轮的步骤是否来自用户及其时间。只回读对话文件的末尾。"""
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(size - 64 * 1024, 0))
            if size > 64 * 1024:
                stream.readline()  # 开头可能在半条 JSON 中间
            lines = stream.readlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            row = json.loads(line)
            if not isinstance(row, dict) or row.get("step_index") != step:
                continue
        except ValueError:
            continue
        if row.get("type") != "USER_INPUT" or row.get("source") != "USER_EXPLICIT":
            return False, None
        try:
            at = datetime.fromisoformat(row["created_at"])
            return True, at.timestamp() if at.tzinfo else None
        except (ValueError, KeyError, TypeError, OverflowError):
            return True, None
    return None


def _record_input(thread: str, data: dict) -> None:
    path, steps = data.get("transcriptPath"), data.get("initialNumSteps")
    match = _turn_input(Path(path), steps - 1) if isinstance(path, str) and path and type(steps) is int else None
    last = data.get("lastUserInput")
    changed = False
    if isinstance(last, str) and last:
        # transcript 尚未写出时，只用变过的 lastUserInput 兜底，不保存用户正文。
        marker = wake_dir() / f"agy-{thread}.input"
        current = sha256(last.encode("utf-8")).hexdigest()
        try:
            previous = marker.read_text(encoding="utf-8")
        except FileNotFoundError:
            previous = ""
        changed = bool(previous) and previous != current
        if current != previous:
            marker.write_text(current, encoding="utf-8")
    is_user, at = match if match is not None else (changed, None)
    if is_user:
        detector.user_spoke("agy", thread=thread, at=at)


def hook(event: str, data: dict) -> dict:
    busy = event == "agy-pre"
    first = data.get("invocationNum") == 0
    thread = conversation_id(data.get("conversationId"))
    if not thread or data.get("rootConversationId", thread) != thread:
        return {}
    if busy:
        # 同一个认领标记只能被一次 PreInvocation 取走。
        try:
            claimed_path(thread).unlink()
        except FileNotFoundError:
            if not first:
                return {}
    if not db_path().is_file():
        return {}
    from .agy_relay import agy_parent, live_lock, presence_locked

    if agy_parent() is None:
        return {}
    with closing(db.connect()) as c:
        identity = c.execute("SELECT 1 FROM agents WHERE kind='agy' AND thread_id=? "
                             "AND archived_at IS NULL AND trashed_at IS NULL", (thread,)).fetchone()
    if identity is None:
        return {}

    # Stop 表示模型退出执行循环。后台 relay 仍在运行时，fullyIdle 可能是 false。
    signals.write_activity(activity_path(thread), busy)
    if not busy:
        return {}
    if first:
        _record_input(thread, data)
    if live_lock(thread):
        return {}
    permissions = hookfile.read_object(settings_path()).get("permissions", {})
    allow = permissions.get("allow") if isinstance(permissions, dict) else None
    if not isinstance(allow, list) or RELAY_PERMISSION not in allow:
        return {}

    prompted = prompted_path(thread)
    try:
        if time.time() - prompted.stat().st_mtime < PROMPT_INTERVAL:
            return {}
    except FileNotFoundError:
        pass
    if presence_locked(thread) is not True:
        return {}
    prompted.touch()
    return {"injectSteps": [{"systemMessage": {"systemMessage": RELAY_PROMPT}}]}


def _marker(agent_id: int) -> Path:
    return wake_dir() / "agy-toast" / f"{agent_id}.json"


def _tag(agent_id: int) -> str:
    return f"agy-{agent_id}"


def check(agent: dict) -> str | None:
    return None  # 能弹通知就行；感知模块只把开着的 agy 交过来


def relay_ready(thread: str | None, pid: int | None) -> bool:
    from .agy_relay import live_lock, presence_locked

    if not thread or not pid:
        return False
    lock = live_lock(thread)
    return bool(lock and lock["agy_pid"] == pid and signal_path(thread).is_file() and presence_locked(thread))


def notification_hint(agent: dict) -> str | None:
    return None if relay_ready(conversation_id(agent.get("thread_id")), agent.get("pid")) else HINT


def activity(agent: dict) -> dict:
    from ..export.agy import find_by_thread

    thread = conversation_id(agent.get("thread_id"))
    state = signals.read_activity(activity_path(thread) if thread else None)
    return state if state["busy"] is not None else signals.transcript_activity(find_by_thread, thread)


def defer(agent: dict) -> str | None:
    from ..export.agy import find_by_thread

    if notification_hint(agent):
        return None
    return signals.defer_busy(activity(agent), find_by_thread, agent.get("thread_id"))


def wake(call) -> str:
    thread = conversation_id(call.thread_id)
    if thread and relay_ready(thread, call.pid):
        try:
            signals.write_to(signal_path(thread), call)
            return "已交给 agy relay"
        except (OSError, RuntimeError):
            # relay 可能在检查通过后、写入前刚好退出。
            if relay_ready(thread, call.pid):
                raise
    if call.manual_id:
        raise RuntimeError(HINT)
    if call.senders == ["user"]:
        return "等你在 agy 窗口里让它读（你自己发的，不弹通知）"
    if not signals.take(f"agy-toast-{call.wake_id}"):
        return "已经弹过通知，等你在 agy 窗口里让它读"
    with closing(db.connect()) as c:
        row = c.execute("SELECT cwd FROM agents WHERE id=?", (call.agent_id,)).fetchone()
    where = f"（工作目录 {Path(row['cwd']).name}）" if row and row["cwd"] else ""
    who = "、".join(call.senders) or "有人"
    notify.toast(f"{call.name} 有新消息",
                 f"{who} 发来 {len(call.message_ids)} 条{where}。这个 agy 对话的 relay 未就绪，"
                 "请到它的窗口里说「看一下聊天室」。", tag=_tag(call.agent_id))
    marker = _marker(call.agent_id)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"upto": max(call.message_ids)}), encoding="utf-8")
    return "已弹通知提醒你"


def cleanup() -> None:
    from .agy_relay import cleanup as cleanup_relay

    folder = wake_dir()
    threads = {thread for p in folder.glob("agy-relay-*") if p.suffix in {".json", ".lock", ".tmp"}
               if (thread := conversation_id(p.stem.removeprefix("agy-relay-")))}
    for thread in threads:
        try:
            cleanup_relay(thread)
        except (OSError, RuntimeError):
            continue
    for suffix in (".state.json", ".input", ".prompted", ".claimed"):
        for path in folder.glob(f"agy-*{suffix}"):
            try:
                if time.time() - path.stat().st_mtime > signals.TAKEN_MAX_AGE:
                    path.unlink(missing_ok=True)
            except OSError:
                continue


def remind() -> None:
    """感知模块的后台线程定时调用：agy 读完了（或者身份没了、agy 关了），把通知收掉。"""
    folder = wake_dir() / "agy-toast"
    if not folder.is_dir():
        return
    for f in folder.glob("*.json"):
        try:
            agent_id, upto = int(f.stem), int(json.loads(f.read_text(encoding="utf-8"))["upto"])
        except (OSError, ValueError, KeyError, TypeError):
            f.unlink(missing_ok=True)
            continue
        with closing(db.connect()) as c:
            row = c.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
        if row is None or row["last_read"] >= upto or not db.is_online(row):
            f.unlink(missing_ok=True)
            notify.remove(_tag(agent_id))
