"""Relay bridge files over a guest command without mounting the host data directory."""
from __future__ import annotations

import base64
import json
import os
import queue
import re
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

from . import bridge
from .config import FILE_MAX, safe
from .relay_guest import EVENT, MAX_FRAME, MAX_RECORD, TRANSCRIPT_LIMIT, checked_path, regular_file

INTERVAL = 1.0
MAX_RETRY_INTERVAL = 8.0
TIMEOUT = 12.0
REFERENCE = "bridge:"


class RelayError(RuntimeError):
    pass


def _cage_executable() -> Path:
    name = "cage.exe" if os.name == "nt" else "cage"
    cwd = Path.cwd().resolve()
    for entry in os.get_exec_path():
        directory = Path(entry.strip('"'))
        if not directory.is_absolute():
            continue
        try:
            directory = directory.resolve()
            candidate = (directory / name).resolve()
            if directory != cwd and candidate.parent != cwd and candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate
        except (OSError, RuntimeError, ValueError):
            continue
    raise RelayError("会话连接未就绪")


def _serve_pipe(process: subprocess.Popen, incoming: queue.Queue) -> None:
    with process.stdin, process.stdout:
        while job := incoming.get():
            payload, result = job
            try:
                process.stdin.write(payload)
                process.stdin.flush()
                reply = process.stdout.readline(MAX_FRAME + 1)
                if not reply or len(reply) > MAX_FRAME or not reply.endswith(b"\n"):
                    raise EOFError
                result.put(json.loads(reply))
            except (OSError, ValueError, EOFError, RecursionError):
                result.put(None)
                break


class Relay:
    def __init__(self, command: Callable[[str], list[str]] | None = None):
        self.process = None
        self.incoming = None
        self.lock = threading.RLock()
        self.stopping = threading.Event()
        self.thread = None
        self.iids: set[str] = set()
        self.ack_events: list[str] = []
        self.command = command

    def start(self) -> None:
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.stopping.set()
        with self.lock:
            self._disconnect()

    def _disconnect(self) -> None:
        if self.incoming is not None:
            self.incoming.put(None)
        if self.process is not None:
            try:
                if self.process.poll() is None:
                    self.process.terminate()
                    self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            except OSError:
                pass
        self.process = self.incoming = None

    def _connect(self) -> None:
        script = Path(__file__).with_name("relay_guest.py").read_text(encoding="utf-8")
        if self.command:
            command = self.command(script)
        else:
            command = [str(_cage_executable()), "run", "--workdir", "/", "python3", "-I", "-u", "-c", script]
        try:
            self.process = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            raise RelayError("会话连接未就绪") from None
        self.incoming = queue.Queue()
        threading.Thread(target=_serve_pipe, args=(self.process, self.incoming), daemon=True).start()
        self._send({"op": "init", "meta": bridge.meta(), "instructions": bridge.INSTRUCTIONS})

    def _send(self, message: dict) -> dict:
        payload = json.dumps(message).encode() + b"\n"
        if len(payload) > MAX_FRAME:
            raise RelayError("会话连接的传输内容太大")
        result = queue.Queue(maxsize=1)
        self.incoming.put((payload, result))
        try:
            reply = result.get(timeout=TIMEOUT)
        except queue.Empty:
            reply = None
        if not isinstance(reply, dict):
            self._disconnect()
            raise RelayError("会话连接中断，请稍后重试")
        if reply.get("error"):
            raise RelayError("会话连接无法完成这次传输")
        expected = {
            "sync": {"sessions": dict, "events": dict, "wakes": list},
            "download": {"data": str},
            "upload": {"path": str},
        }
        operation = message["op"]
        if ((operation == "init" and reply.get("ok") is not True)
                or not all(isinstance(reply.get(key), kind) for key, kind in expected.get(operation, {}).items())):
            self._disconnect()
            raise RelayError("会话连接的返回格式无效，请稍后重试")
        return reply

    def _request(self, message: dict) -> dict:
        with self.lock:
            if self.stopping.is_set():
                raise RelayError("会话连接已关闭")
            if self.process is None or self.process.poll() is not None:
                self._disconnect()
                try:
                    self._connect()
                except (OSError, RelayError):
                    self._disconnect()
                    raise
            return self._send(message)

    def _loop(self) -> None:
        delay = INTERVAL
        while not self.stopping.is_set():
            try:
                self.sync()
            except (OSError, RelayError):
                delay = min(delay * 2, MAX_RETRY_INTERVAL)
            else:
                delay = INTERVAL
            self.stopping.wait(delay)

    def sync(self) -> None:
        with self.lock:
            root = bridge.bridge_dir()
            wakes = {}
            for iid in self.iids:
                try:
                    folder = checked_path(root, "wake", iid)
                except ValueError:
                    continue
                for f in folder.glob("*.json"):
                    if not bridge.valid_iid(f.stem):
                        continue
                    try:
                        f = checked_path(root, "wake", iid, f.name)
                        regular_file(f, MAX_RECORD)
                        with f.open("rb") as stream:
                            raw = stream.read(MAX_RECORD + 1)
                        if len(raw) > MAX_RECORD:
                            continue
                        body = json.loads(raw)
                    except (ValueError, OSError, RecursionError):
                        continue
                    if isinstance(body, dict):
                        wakes[iid, f.stem] = body
            reply = self._request({"op": "sync", "ack_events": self.ack_events,
                                   "wakes": [[*key, body] for key, body in wakes.items()]})
            self.iids = {name[:-5] for name in self._save_snapshot(root, "sessions", reply["sessions"])}
            self.ack_events = self._save_snapshot(root, "events", reply["events"])
            for item in reply["wakes"]:
                if not isinstance(item, list) or len(item) != 2 or not all(isinstance(value, str) for value in item):
                    continue
                iid, wid = item
                if (iid, wid) in wakes:
                    try:
                        checked_path(root, "wake", iid, f"{wid}.json").unlink(missing_ok=True)
                    except ValueError:
                        continue

    @staticmethod
    def _save_snapshot(root: Path, folder: str, records: dict) -> list[str]:
        saved = []
        now = time.time()
        for name, item in records.items():
            if not isinstance(item, dict):
                continue
            if folder == "sessions":
                if not name.endswith(".json") or not bridge.valid_iid(name[:-5]):
                    continue
            elif not EVENT.fullmatch(name):
                continue
            age, body = item.get("age"), item.get("payload")
            if (type(age) not in (int, float) or not 0 <= age < 86400
                    or not isinstance(body, dict) or body.get("protocol") != bridge.PROTOCOL):
                continue
            if folder == "sessions" and body.get("iid") != name[:-5]:
                continue
            try:
                path = checked_path(root, folder, name)
                text = json.dumps(body, ensure_ascii=False, allow_nan=False)
                if len(text.encode("utf-8")) > MAX_RECORD:
                    continue
            except (ValueError, RecursionError):
                continue
            bridge.atomic_write(path, text)
            os.utime(path, (now, now - age))
            saved.append(name)
        return saved

    def require_session(self, iid: str) -> None:
        if iid not in self.iids or not bridge.online(iid):
            self.sync()
        if iid not in self.iids or not bridge.online(iid):
            raise RelayError("当前会话尚未登记，请检查插件后重试")

    def read(self, reference: str, folder: str, limit: int, *, expected: str | None = None) -> tuple[str, bytes]:
        parts = reference.removeprefix(REFERENCE).split("/")
        if (not reference.startswith(REFERENCE) or len(parts) != 3 or parts[0] != folder
                or not bridge.valid_iid(parts[1]) or parts[2] in ("", ".", "..") or "\\" in parts[2]
                or (expected is not None and "/".join(parts[1:]) != expected)):
            raise RelayError("文件必须由当前会话通过桥接提交")
        response = self._request({"op": "download", "parts": parts})
        encoded = response["data"]
        if len(encoded) > 4 * ((limit + 2) // 3):
            raise RelayError("文件超过允许的大小")
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError:
            raise RelayError("会话连接无法完成这次传输") from None
        if len(data) > limit:
            raise RelayError("文件超过允许的大小")
        return safe(parts[2]).strip(". ") or "attachment", data

    def transcript(self, reference: str, iid: str, session_id: str) -> tuple[str, bytes]:
        name = re.sub(r"[^A-Za-z0-9_-]", "_", session_id)[:64]
        return self.read(reference, "transcripts", TRANSCRIPT_LIMIT, expected=f"{iid}/{name}.jsonl")

    def publish(self, source: str | Path, folder: str) -> str:
        path = Path(source)
        try:
            with path.open("rb") as stream:
                data = stream.read(FILE_MAX + 1)
            if len(data) > FILE_MAX:
                raise RelayError("文件超过允许的大小")
            result = self._request({"op": "upload", "parts": [folder, path.name],
                                    "data": base64.b64encode(data).decode()})
            return result["path"]
        except OSError:
            raise RelayError("文件暂时无法传送") from None
