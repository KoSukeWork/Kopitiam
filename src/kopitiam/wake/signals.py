"""信号文件：适配器和 agent 那边的接收端（Claude 的 hook、pi 的扩展）之间的约定。

感知模块决定叫醒某个 agent 时，适配器把 {"id": 这次叫醒的编号, "text": 给 agent 的提示} 写进
wake/<kind>-<agent 进程号>.signal；接收端监视这个文件，读到新的 id 就把 text 交给 agent。
文件由接收端在 agent 启动时创建：文件在，就说明这个 agent 装好了接收端、能被叫醒。
「agent 进程号」和 MCP 进程认领身份时找到的 agent 进程（db.host_pid）是同一个，所以能对上。
"""
from __future__ import annotations

import json
import math
import os
import time
from functools import lru_cache
from pathlib import Path

from ..config import WAKE_BUSY_QUIET, safe, wake_dir

TAKEN_MAX_AGE = 24 * 3600  # 去重标记留一天
STATE_STALE = 30 * 60      # 「在跑」太久没有结束事件，可能是中断了
TRANSCRIPT_ACTIVE = 20    # 记录近 20 秒有写入，只能猜它可能在跑


def path(kind: str, pid: int) -> Path:
    return wake_dir() / f"{kind}-{pid}.signal"


def ready(kind: str, agent: dict) -> bool:
    return bool(agent.get("pid")) and path(kind, agent["pid"]).exists()


def write(kind: str, call, **extra) -> None:
    write_to(path(kind, call.pid), call, **extra)


def write_to(p: Path, call, **extra) -> None:
    if not p.exists():
        raise RuntimeError("信号文件不见了（agent 可能已经关掉）")
    body = {"id": call.wake_id, "text": call.text, "upto": max(call.message_ids),
            "name": call.name, "senders": call.senders, "count": len(call.message_ids)} | extra
    p.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")


def read(p: Path) -> dict | None:
    """读信号文件；赶上正在写的半截内容就稍等再读。空文件 = 没有要交的提示。"""
    for _ in range(10):
        try:
            raw = p.read_text(encoding="utf-8").strip()
            if not raw:
                return None
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) and obj.get("id") and obj.get("text") else None
        except ValueError:
            time.sleep(0.05)
        except OSError:
            return None
    return None


def take(wake_id: str) -> bool:
    """同一次叫醒只交一次：接收端可能被触发好几次，谁先建出标记谁算数。"""
    taken = wake_dir() / "taken"
    taken.mkdir(parents=True, exist_ok=True)
    try:
        os.close(os.open(taken / safe(str(wake_id)), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return False
    return True


def taken(wake_id: str) -> bool:
    return (wake_dir() / "taken" / safe(str(wake_id))).exists()


def take_typed(pattern: str) -> list[tuple[Path, dict]]:
    """接收端记下的「用户在 agent 自己的窗口里打了字」（pi 的扩展、dsh 的插件写的 JSON 文件）：拿走，读完就删。

    先改名再读：接收端这时候再记一次，会写出一个新文件，不会丢。正被写着改不了名的，下一轮再拿。
    """
    out = []
    for f in wake_dir().glob(pattern):
        tmp = f.with_name(f".{f.name}.taking")
        try:
            os.replace(f, tmp)
        except OSError:
            continue
        try:
            obj = json.loads(tmp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            obj = None
        tmp.unlink(missing_ok=True)
        if isinstance(obj, dict):
            out.append((f, obj))
    return out


def write_activity(path: Path, busy: bool | None) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"busy": busy, "at": time.time()}), encoding="utf-8")
    except OSError:
        pass  # 写状态失败不能影响 agent 正常工作


def read_activity(path: Path | None) -> dict:
    unknown = {"busy": None, "since": None, "source": "hook"}
    if path is None:
        return unknown
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        busy, at = state["busy"], float(state["at"])
        age = time.time() - at
        if type(busy) is bool and math.isfinite(at) and age >= -1 and (not busy or age <= STATE_STALE):
            return {"busy": busy, "since": at, "source": "hook"}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return unknown


@lru_cache(maxsize=512)
def _transcript_path(finder, key: str, bucket: int) -> Path | None:
    # 网页频繁轮询，短时复用查找结果。每次仍查看文件的最新修改时间。
    return finder(key)


def transcript_mtime(finder, key: str | None) -> float | None:
    try:
        path = _transcript_path(finder, key, int(time.monotonic() // 5)) if key else None
        return path.stat().st_mtime if path else None
    except OSError:
        return None


def transcript_activity(finder, key: str | None) -> dict:
    at = transcript_mtime(finder, key)
    if at is not None and 0 <= time.time() - at < TRANSCRIPT_ACTIVE:
        return {"busy": True, "since": at, "source": "transcript"}
    return {"busy": None, "since": None, "source": "transcript"}


def defer_busy(state: dict, finder, key: str | None) -> str | None:
    """只有接收端记录的忙碌能暂缓叫醒，超过无动静上限就按通常方式交付。"""
    if state["source"] != "hook" or state["busy"] is not True:
        return None
    at = transcript_mtime(finder, key)
    # 还没有记录文件时，从 hook 记下的回合开始时间算，最多也只等两分钟。
    at = at if at is not None else state["since"]
    if at is not None and -1 <= time.time() - at < WAKE_BUSY_QUIET:
        return "这一轮做完后，还有点名未读才叫醒"
    return None


def cleanup() -> None:
    """删掉已经关掉的 agent 留下的信号文件、一天以前的去重标记。尽力而为。"""
    try:
        import psutil
        from . import agy

        agy.cleanup()
        d = wake_dir()
        for f in d.glob("*-*.signal"):
            if f.name.startswith("agy-"):  # agy 按对话 ID 命名，末段数字也不是进程号
                continue
            pid = f.stem.rpartition("-")[2]
            if pid.isdigit() and not psutil.pid_exists(int(pid)):
                f.unlink(missing_ok=True)
        # dsh 插件的文件：dsh-<进程号>.calling.json、dsh-<进程号>.wake-<叫醒编号>.json（dsh 关了就没人处理了）
        for f in list(d.glob("dsh-*.calling.json")) + list(d.glob("dsh-*.wake-*.json")):
            pid = f.name[len("dsh-"):].partition(".")[0]
            if pid.isdigit() and not psutil.pid_exists(int(pid)):
                f.unlink(missing_ok=True)
        for pattern in ("claude-*.state.json", "pi-*.state.json", "dsh-*.state-*.json"):
            for f in d.glob(pattern):
                pid = f.name.partition(".")[0].rpartition("-")[2]
                if pid.isdigit() and not psutil.pid_exists(int(pid)):
                    f.unlink(missing_ok=True)
        for f in (d / "codex-state").glob("*.json"):
            if time.time() - f.stat().st_mtime > TAKEN_MAX_AGE:
                f.unlink(missing_ok=True)
        (d / "dsh-session.txt").unlink(missing_ok=True)  # 以前的 dsh 插件记的会话，现在不用了
        for f in (d / "taken").glob("*"):
            if time.time() - f.stat().st_mtime > TAKEN_MAX_AGE:
                f.unlink(missing_ok=True)
    except Exception:
        pass
