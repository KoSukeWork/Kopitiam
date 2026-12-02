"""在 agy 对话内运行的 relay，把本地信号交给 agentapi。"""
from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path
from time import sleep
from typing import BinaryIO

import psutil

from . import agy, signals

POLL_INTERVAL = 0.5
SEND_TIMEOUT = 10


def agy_parent() -> psutil.Process | None:
    try:
        return next((p for p in psutil.Process().parents() if p.name().lower().startswith("agy")), None)
    except psutil.Error:
        return None


def _read_lock(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def live_lock(thread: str) -> dict | None:
    lock = _read_lock(agy.relay_path(thread))
    if not lock or type(lock.get("pid")) is not int or type(lock.get("agy_pid")) is not int:
        return None
    try:
        process = psutil.Process(lock["pid"])
        if process.create_time() != lock.get("started") or not process.is_running():
            return None
        args = process.cmdline()
        if args[-1:] == ["agy-relay"] and (Path(args[-2]).stem.lower() == "kopitiam" or
                                             args[-3:-1] == ["-m", "kopitiam.cli"]):
            return lock
    except (psutil.Error, ValueError, IndexError):
        pass
    return None


def _try_lock(handle: BinaryIO) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        if e.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise
    return True


def _unlock(handle: BinaryIO) -> None:
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def presence_locked(thread: str) -> bool | None:
    """agy 打开的对话会锁住 presence 文件。无法确定时返回 None。"""
    path = agy.config_root() / "antigravity-cli" / "presence" / f"{thread}.lock"
    try:
        with path.open("rb") as handle:
            if not _try_lock(handle):
                return True
            _unlock(handle)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    return False


@contextmanager
def _registry_lock(folder: Path):
    # 开启 relay 和清理旧文件共用。Windows 要先关掉会话锁的句柄才能删除它。
    with (folder / "agy-relays.lock").open("a+b") as handle:
        for _ in range(20):
            handle.seek(0)
            if _try_lock(handle):
                try:
                    yield
                finally:
                    _unlock(handle)
                return
            sleep(0.05)
        raise RuntimeError("agy relay 注册锁正在使用")


def cleanup(thread: str) -> None:
    path = agy.relay_path(thread)
    guard = path.with_suffix(".lock")
    with _registry_lock(path.parent):
        if live_lock(thread):
            return
        with guard.open("a+b") as handle:
            if not _try_lock(handle):
                return
            path.unlink(missing_ok=True)
            path.with_suffix(".tmp").unlink(missing_ok=True)
            agy.signal_path(thread).unlink(missing_ok=True)
        guard.unlink(missing_ok=True)


def _send(exe: Path, thread: str, text: str) -> None:
    # agentapi 从父进程继承连接环境。输出可能含连接信息，只记录退出码。
    try:
        result = subprocess.run([str(exe), "agentapi", "send-message", thread, text],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=SEND_TIMEOUT)
        if result.returncode:
            print(f"agy relay：agentapi 发送失败（退出码 {result.returncode}）", file=sys.stderr, flush=True)
    except subprocess.TimeoutExpired:
        print("agy relay：agentapi 发送超时", file=sys.stderr, flush=True)
    except OSError:
        print("agy relay：无法启动 agentapi", file=sys.stderr, flush=True)


def _listen(exe: Path, thread: str, parent: psutil.Process, lock_path: Path) -> None:
    lock = {"pid": os.getpid(), "agy_pid": parent.pid, "started": psutil.Process().create_time()}
    signal = agy.signal_path(thread)
    signal.write_text("", encoding="utf-8")
    # 只有信号文件准备好以后才公布 relay。读者要么读到旧记录，要么读到完整的新记录。
    tmp = lock_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(lock), encoding="utf-8")
    os.replace(tmp, lock_path)
    print("agy relay 已启动。", flush=True)
    try:
        try:
            agy.prompted_path(thread).unlink(missing_ok=True)
        except OSError:
            pass  # 清不掉时仍可接收唤醒，冷却会自行过期。
        while parent.is_running() and _read_lock(lock_path) == lock:
            present = presence_locked(thread)
            if present is False:
                break
            body = signals.read(signal) if present else None
            if (body and isinstance(body["text"], str) and parent.is_running() and _read_lock(lock_path) == lock
                    and presence_locked(thread) and signals.take(body["id"])):
                _send(exe, thread, body["text"])
            sleep(POLL_INTERVAL)
    finally:
        if _read_lock(lock_path) == lock:
            lock_path.unlink(missing_ok=True)
            signal.unlink(missing_ok=True)


def run() -> int:
    thread = agy.conversation_id(os.environ.get("ANTIGRAVITY_CONVERSATION_ID"))
    exe = Path(os.environ.get("ANTIGRAVITY_AGENTAPI_EXE", ""))
    if not thread or not exe.is_absolute() or not os.environ.get("ANTIGRAVITY_LS_ADDRESS"):
        print("请从 agy 对话的 run_command 启动 kopitiam agy-relay。", file=sys.stderr)
        return 1
    if os.name == "nt" and exe.suffix.lower() != ".exe":
        print("agy relay：agentapi 路径应指向可执行文件。", file=sys.stderr)
        return 1
    parent = agy_parent()
    if parent is None or not parent.is_running():
        print("agy relay：找不到所属的 agy 进程。", file=sys.stderr)
        return 1
    lock_path = agy.relay_path(thread)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        # 系统锁防止两个启动进程一起认领过期 JSON。进程退出时系统会释放它。
        with ExitStack() as stack:
            with _registry_lock(lock_path.parent):
                handle = stack.enter_context(lock_path.with_suffix(".lock").open("a+b"))
                handle.seek(0)
                if not _try_lock(handle) or live_lock(thread):
                    print("agy relay 已在运行。", flush=True)
                    return 0
            if presence_locked(thread) is False:
                print("agy relay：当前对话没有打开。", file=sys.stderr)
                return 1
            _listen(exe, thread, parent, lock_path)
    except KeyboardInterrupt:
        return 0
    except RuntimeError as e:
        print(f"agy relay：{e}", file=sys.stderr)
        return 1
    except (OSError, psutil.Error):
        print("agy relay：无法使用本地唤醒文件。", file=sys.stderr)
        return 1
    return 0
