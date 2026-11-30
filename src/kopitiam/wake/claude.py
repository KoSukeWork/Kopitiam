"""Claude Code 适配器：靠 Claude Code 自己的 hooks 叫醒，不需要 claude.ai 账号。

- SessionStart hook（kopitiam hook claude-start）：建信号文件 wake/claude-<CLAUDE_PID>.signal，
  返回 watchPaths，让 Claude Code 监视它。
- 感知模块决定叫醒它时，wake() 把这次的提示写进信号文件。
- FileChanged hook（kopitiam hook claude-wake，asyncRewake）：把提示写到 stderr，退出码 2——
  Claude Code 收到后，会话空闲也会马上开始处理。
- CwdChanged hook（kopitiam hook claude-cwd）：再交一次同一个 watchPaths。Claude Code 换工作目录时，
  会用 CwdChanged hook 返回的 watchPaths 替换掉 SessionStart 给的（2.1.310 实测），没有这个 hook，
  会话里 cd 一次就再也叫不醒了。
- UserPromptSubmit hook（kopitiam hook claude-prompt，后台运行）：用户自己在这个会话里打了字，
  它和别的 agent 之间的来回重新计数（见 detector.user_spoke）。

CLAUDE_PID 是 Claude Code 给子进程设的环境变量，等于 MCP 进程认领身份时找到的 agent 进程（db.host_pid），
所以「agent 的 pid」就能对上「哪个信号文件」（见 signals.py）。hook 进程里只用标准库 + psutil，启动要快。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from ..config import norm, wake_dir
from . import hookfile, signals


def signal_path(pid: int) -> Path:
    return signals.path("claude", pid)


def _activity_path(pid: int) -> Path:
    return wake_dir() / f"claude-{pid}.state.json"


def activity(agent: dict) -> dict:
    from ..export.claude import find_session

    pid = agent.get("pid")
    state = signals.read_activity(_activity_path(pid) if pid else None)
    return state if state["busy"] is not None else signals.transcript_activity(find_session, agent.get("cwd"))


def defer(agent: dict) -> str | None:
    from ..export.claude import find_session

    return signals.defer_busy(activity(agent), find_session, agent.get("cwd"))


# ---- 适配器（感知模块那边调用） ----

def check(agent: dict) -> str | None:
    if signals.ready("claude", agent):
        return None
    return "Claude 没装唤醒 hook（运行 kopitiam setup claude，然后重开 Claude）"


def wake(call) -> None:
    signals.write("claude", call)


# ---- hook（Claude Code 那边调用） ----

def _claude_pid(env) -> int | None:
    v = env.get("CLAUDE_PID", "")
    if v.isdigit():
        return int(v)
    try:  # 老版本没有 CLAUDE_PID：往上找 claude 进程
        import psutil
        for p in psutil.Process().parents():
            if p.name().lower().startswith("claude"):
                return p.pid
    except Exception:
        pass
    return None


def _watch(event: str, env, *, cleanup: bool = False) -> str:
    """建信号文件，返回让 Claude Code 监视它的 JSON（stdout）。拿不到 pid 就什么都不做。"""
    pid = _claude_pid(env)
    if pid is None:
        return ""
    wake_dir().mkdir(parents=True, exist_ok=True)
    if cleanup:
        signals.cleanup()
    sig = signal_path(pid)
    if not sig.exists():
        sig.write_text("", encoding="utf-8")
    return json.dumps({"hookSpecificOutput": {"hookEventName": event, "watchPaths": [str(sig)]}})


def hook_start(env=os.environ) -> str:
    """SessionStart：顺便清掉已经关掉的 agent 留下的信号文件。"""
    return _watch("SessionStart", env, cleanup=True)


def hook_cwd(env=os.environ) -> str:
    """CwdChanged：换了工作目录，监视列表被换掉了，再交一次信号文件。"""
    return _watch("CwdChanged", env)


def hook_wake(stdin_text: str, env=os.environ) -> tuple[int, str]:
    """FileChanged：返回 (退出码, 给 Claude 看的文字)。2 = 叫醒；0 = 不是给我的 / 已经处理过。"""
    try:
        data = json.loads(stdin_text or "{}")
    except ValueError:
        return 0, ""
    if data.get("event") == "unlink":
        return 0, ""
    pid = _claude_pid(env)
    fp = data.get("file_path") or ""
    if pid is None or not fp or norm(fp) != norm(signal_path(pid)):
        return 0, ""  # 同一个会话里别的被监视的文件
    obj = signals.read(Path(fp))
    # 一次写入可能触发好几次 FileChanged：只交一次
    if not obj or not signals.take(obj["id"]):
        return 0, ""
    # asyncRewake 可能不经过 UserPromptSubmit。已经记为闲着的话，先转用记录文件判断。
    path = _activity_path(pid)
    if signals.read_activity(path)["busy"] is False:
        signals.write_activity(path, None)
    return 2, str(obj["text"])


def hook_prompt(stdin_text: str, env=os.environ) -> None:
    """UserPromptSubmit：用户自己打的字才交给感知模块。

    source：user = 用户在输入框里打的；system = 自动注入的（后台任务的通知、kopitiam 的唤醒等）。
    老版本的 Claude Code 没有这个字段，就只排除 kopitiam 的唤醒提示。
    """
    try:
        data = json.loads(stdin_text or "{}")
    except ValueError:
        return
    if not isinstance(data, dict):
        return
    pid = _claude_pid(env)
    if pid is None:
        return
    signals.write_activity(_activity_path(pid), True)
    from . import detector  # 要连数据库，用到时再导入，免得拖慢别的 hook
    prompt = data.get("prompt")
    if (data.get("source", "user") != "user" or not isinstance(prompt, str) or not prompt.strip()
            or prompt.lstrip().startswith(detector.WAKE_PREFIX)):
        return
    detector.user_spoke("claude", pid=pid)


def hook_stop(env=os.environ) -> None:
    """Stop：Claude Code 回完这一轮。"""
    pid = _claude_pid(env)
    if pid is not None:
        signals.write_activity(_activity_path(pid), False)


# ---- 安装：把 hook 写进 ~/.claude/settings.json ----

def settings_path() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base) if base else Path.home() / ".claude") / "settings.json"


def hook_entries(exe: str) -> dict:
    return {
        "SessionStart": {"hooks": [{"type": "command", "command": exe, "args": ["hook", "claude-start"]}]},
        "FileChanged": {"hooks": [{"type": "command", "command": exe, "args": ["hook", "claude-wake"],
                                   "asyncRewake": True}]},
        "CwdChanged": {"hooks": [{"type": "command", "command": exe, "args": ["hook", "claude-cwd"]}]},
        "UserPromptSubmit": {"hooks": [{"type": "command", "command": exe, "args": ["hook", "claude-prompt"],
                                        "async": True}]},
        "Stop": {"hooks": [{"type": "command", "command": exe, "args": ["hook", "claude-stop"], "async": True}]},
    }


def _is_ours(group) -> bool:
    try:
        return any(h.get("args", [])[:1] == ["hook"] and Path(h["command"]).stem.lower() == "kopitiam"
                   for h in group.get("hooks", []))
    except (AttributeError, KeyError, TypeError):
        return False


def install(settings: Path, exe: str, *, remove: bool = False) -> str:
    """只增删 kopitiam 自己的 hook，不动别的；改之前先备份成 settings.json.bak。"""
    return hookfile.merge(settings, hook_entries(exe), _is_ours, remove=remove)
