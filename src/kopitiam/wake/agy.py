"""agy（Antigravity CLI）适配器：只弹 Windows 通知提醒用户，绝不驱动 agy。

Google 不允许别的程序或 agent 把提示词交给用个人订阅登录的 agy（算「第三方 agent 包装」，会被自动封号）。
所以这里的「叫醒」只是告诉用户：有人点名发消息给 agy 了。由用户自己到 agy 的窗口里说「看一下聊天室」，
agy 再用 kopitiam 的 MCP 工具去读。不碰 agy 的进程、不写它的文件、不调用它的任何接口。

- 每一批只提醒一次；同一个 agy 身份只留最新一条通知（按 tag 替换）。
- 它读完那一批以后（last_read 到了），把通知从通知中心收掉，免得以后看到过时的提醒。
- 你自己发的消息不弹：你知道要去叫它。
"""
from __future__ import annotations

import json
import os
import re
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .. import db
from ..config import db_path, wake_dir
from . import detector, hookfile, notify, signals

NOTIFY_ONLY = True  # 网页据此显示铃铛、写「只提醒你」，不显示成「会被自动唤醒」
HINT = ("agy 不能自动唤醒（Google 不允许别的程序驱动个人订阅的 agy）：收到点名消息时弹通知提醒你，"
        "你在它的窗口里说「看一下聊天室」，它才去读")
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


def conversation_id(value: object) -> str | None:
    # 对话 ID 直接用作文件名，不把不同 ID 改写成同一个路径。
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value) else None


def signal_path(thread: str) -> Path:
    return wake_dir() / f"agy-{thread}.signal"


def relay_path(thread: str) -> Path:
    return wake_dir() / f"agy-relay-{thread}.json"


def activity_path(thread: str) -> Path:
    return wake_dir() / f"agy-{thread}.state.json"


def _user_input_time(path: Path) -> float | None:
    """读最近一条用户输入或 relay 通知的来源。只回读对话文件的末尾。"""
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
            if not isinstance(row, dict):
                continue
            content = row.get("content")
            if row.get("type") == "SYSTEM_MESSAGE" and isinstance(content, str) and content.startswith(detector.WAKE_PREFIX):
                return None
            if row.get("type") == "USER_INPUT" and row.get("source") == "USER_EXPLICIT":
                at = datetime.fromisoformat(row["created_at"])
                return at.timestamp() if at.tzinfo else None
        except (ValueError, KeyError, TypeError, OverflowError):
            continue
    return None


def hook(event: str, stdin: str) -> dict:
    from .agy_relay import agy_parent, live_lock

    data = json.loads(stdin)
    thread = conversation_id(data.get("conversationId")) if isinstance(data, dict) else None
    if not thread or not db_path().is_file() or agy_parent() is None:
        return {}
    with closing(db.connect()) as c:
        identity = c.execute("SELECT 1 FROM agents WHERE kind='agy' AND thread_id=? "
                             "AND archived_at IS NULL AND trashed_at IS NULL", (thread,)).fetchone()
    if identity is None:
        return {}

    # Stop 表示模型退出执行循环。后台 relay 仍在运行时，fullyIdle 可能是 false。
    busy = event == "agy-pre"
    signals.write_activity(activity_path(thread), busy)
    if not busy:
        return {}
    path = data.get("transcriptPath")
    if isinstance(path, str) and path:
        at = _user_input_time(Path(path))
        if at is not None:
            detector.user_spoke("agy", thread=thread, at=at)
    if live_lock(thread):
        return {}
    permissions = hookfile.read_object(settings_path()).get("permissions", {})
    allow = permissions.get("allow") if isinstance(permissions, dict) else None
    if not isinstance(allow, list) or RELAY_PERMISSION not in allow:
        return {}

    prompted = wake_dir() / f"agy-{thread}.prompted"
    try:
        if time.time() - prompted.stat().st_mtime < PROMPT_INTERVAL:
            return {}
    except FileNotFoundError:
        pass
    prompted.touch()
    return {"injectSteps": [{"systemMessage": {"systemMessage": RELAY_PROMPT}}]}


def _marker(agent_id: int) -> Path:
    return wake_dir() / "agy-toast" / f"{agent_id}.json"


def _tag(agent_id: int) -> str:
    return f"agy-{agent_id}"


def check(agent: dict) -> str | None:
    return None  # 能弹通知就行；感知模块只把开着的 agy 交过来


def hint(agent: dict) -> str | None:
    return HINT


def activity(agent: dict) -> dict:
    from ..export.agy import find_by_thread

    return signals.transcript_activity(find_by_thread, agent.get("thread_id"))


def wake(call) -> str:
    if call.senders == ["user"]:
        return "等你在 agy 窗口里让它读（你自己发的，不弹通知）"
    if not signals.take(f"agy-toast-{call.wake_id}"):
        return "已经弹过通知，等你在 agy 窗口里让它读"
    with closing(db.connect()) as c:
        row = c.execute("SELECT cwd FROM agents WHERE id=?", (call.agent_id,)).fetchone()
    where = f"（工作目录 {Path(row['cwd']).name}）" if row and row["cwd"] else ""
    who = "、".join(call.senders) or "有人"
    notify.toast(f"{call.name} 有新消息",
                 f"{who} 发来 {len(call.message_ids)} 条{where}。agy 不能自动唤醒，"
                 "请到它的窗口里说「看一下聊天室」。", tag=_tag(call.agent_id))
    marker = _marker(call.agent_id)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"upto": max(call.message_ids)}), encoding="utf-8")
    return "已弹通知提醒你"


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
