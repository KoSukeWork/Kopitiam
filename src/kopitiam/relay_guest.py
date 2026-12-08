"""The remote half of the private bridge. Run over a local process transport."""
from __future__ import annotations

import base64
import json
import os
import re
import stat
import sys
import tempfile
import time
from pathlib import Path

ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
EVENT = re.compile(r"[A-Za-z0-9_-]{1,64}-[0-9]{1,24}\.json")
FILE_LIMIT = 20 * 1024 * 1024
TRANSCRIPT_LIMIT = 64 * 1024 * 1024
ONLINE = 20
MAX_RECORD = 64 * 1024
MAX_FRAME = 4 * ((TRANSCRIPT_LIMIT + 2) // 3) + 1024 * 1024
DIRECTORIES = ("sessions", "events", "wake", "outbox", "transcripts", "files", "exports")


def spool() -> Path:
    if state := os.environ.get("KOPITIAM_BRIDGE_STATE"):
        return checked_path(Path(state).expanduser().resolve(), "relay")
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return checked_path(Path(base).expanduser().resolve(), "kopitiam-bridge", "relay")


def checked_path(root: Path, *parts: str) -> Path:
    if any(not isinstance(part, str) or not part or part in (".", "..")
           or "/" in part or "\\" in part or Path(part).anchor for part in parts):
        raise ValueError("invalid bridge path")
    paths = [root]
    for part in parts:
        paths.append(paths[-1] / part)
    for path in paths:
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("bridge paths must not contain links")
    target = paths[-1]
    if target.resolve() != root.resolve().joinpath(*parts):
        raise ValueError("invalid bridge path")
    return target


def regular_file(path: Path, limit: int) -> os.stat_result:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_size > limit
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("invalid bridge file")
    return info


def write(root: Path, parts: tuple[str, ...], contents: bytes) -> None:
    path = checked_path(root, *parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path = checked_path(root, *parts)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".", suffix=".tmp", delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(contents)
            stream.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def snapshot(root: Path, folder: str, *, now: float, max_age: float) -> dict:
    result = {}
    for path in checked_path(root, folder).glob("*.json"):
        if not (ID.fullmatch(path.stem) if folder == "sessions" else EVENT.fullmatch(path.name)):
            continue
        try:
            path = checked_path(root, folder, path.name)
            info = regular_file(path, MAX_RECORD)
            age = max(0, now - info.st_mtime)
            if age >= max_age:
                continue
            with path.open("rb") as stream:
                raw = stream.read(MAX_RECORD + 1)
            if len(raw) > MAX_RECORD:
                continue
            payload = json.loads(raw)
        except (OSError, ValueError, RecursionError):
            continue
        if isinstance(payload, dict) and payload.get("protocol") == 1:
            result[path.name] = {"age": age, "payload": payload}
    return result


def sync(root: Path, request: dict) -> dict:
    now = time.time()
    sessions = snapshot(root, "sessions", now=now, max_age=ONLINE)
    ack_events = request.get("ack_events", [])
    wakes = request.get("wakes", [])
    if not isinstance(ack_events, list) or not isinstance(wakes, list):
        raise ValueError("invalid sync request")
    for name in ack_events:
        if isinstance(name, str) and EVENT.fullmatch(name):
            try:
                checked_path(root, "events", name).unlink(missing_ok=True)
            except (ValueError, OSError):
                continue
    accepted = []
    for item in wakes:
        if not isinstance(item, list) or len(item) != 3:
            continue
        iid, wid, body = item
        if (not isinstance(iid, str) or not isinstance(wid, str) or not isinstance(body, dict)
                or f"{iid}.json" not in sessions or not ID.fullmatch(iid) or not ID.fullmatch(wid)):
            continue
        if body.get("protocol") != 1 or body.get("id") != wid:
            continue
        try:
            write(root, ("wake", iid, f"{wid}.json"), json.dumps(body).encode())
        except (OSError, ValueError, RecursionError):
            continue
        accepted.append([iid, wid])
    checked_path(root, "kopitiam.json").touch()
    events = snapshot(root, "events", now=now, max_age=86400)
    return {"sessions": sessions, "events": events, "wakes": accepted}


def file_path(root: Path, parts: list[str], *, download: bool) -> Path:
    allowed = {"outbox", "transcripts"} if download else {"files", "exports"}
    if (not isinstance(parts, list) or len(parts) != (3 if download else 2)
            or not isinstance(parts[0], str) or parts[0] not in allowed):
        raise ValueError("invalid file reference")
    return checked_path(root, *parts)


def request(root: Path, message: dict) -> dict:
    match message["op"]:
        case "init":
            for folder in DIRECTORIES:
                checked_path(root, folder).mkdir(parents=True, exist_ok=True)
            write(root, ("instructions.md",), message["instructions"].encode())
            write(root, ("kopitiam.json",), json.dumps(message["meta"]).encode())
            return {"ok": True}
        case "sync":
            return sync(root, message)
        case "download":
            parts = message["parts"]
            path = file_path(root, parts, download=True)
            limit = TRANSCRIPT_LIMIT if parts[0] == "transcripts" else FILE_LIMIT
            regular_file(path, limit)
            with path.open("rb") as stream:
                data = stream.read(limit + 1)
            if len(data) > limit:
                raise ValueError("file too large")
            return {"data": base64.b64encode(data).decode()}
        case "upload":
            path = file_path(root, message["parts"], download=False)
            data = base64.b64decode(message["data"], validate=True)
            if len(data) > FILE_LIMIT:
                raise ValueError("file too large")
            write(root, tuple(message["parts"]), data)
            home = Path.home().resolve()
            path = path.absolute()
            shown = f"~/{path.relative_to(home).as_posix()}" if path.is_relative_to(home) else str(path)
            return {"path": shown}
        case _:
            raise ValueError("unknown bridge operation")


def main() -> None:
    try:
        root = spool()
    except (OSError, ValueError):
        return
    source = sys.stdin.buffer
    while line := source.readline(MAX_FRAME + 1):
        if len(line) > MAX_FRAME or not line.endswith(b"\n"):
            return
        try:
            message = json.loads(line)
            if not isinstance(message, dict):
                raise ValueError("invalid bridge request")
            response = request(root, message)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            response = {"error": True}
        print(json.dumps(response), flush=True)


if __name__ == "__main__":
    main()
