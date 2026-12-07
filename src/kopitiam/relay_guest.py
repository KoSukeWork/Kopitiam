"""The remote half of the private bridge. Run over a local process transport."""
from __future__ import annotations

import base64
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
EVENT = re.compile(r"[A-Za-z0-9_-]{1,64}-[0-9]{1,24}\.json")
FILE_LIMIT = 20 * 1024 * 1024
TRANSCRIPT_LIMIT = 64 * 1024 * 1024
ONLINE = 20


def spool() -> Path:
    if state := os.environ.get("KOPITIAM_BRIDGE_STATE"):
        return Path(state) / "relay"
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "kopitiam-bridge" / "relay"


def write(path: Path, contents: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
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
    for path in (root / folder).glob("*.json"):
        if not path.is_file():
            continue
        if not (ID.fullmatch(path.stem) if folder == "sessions" else EVENT.fullmatch(path.name)):
            continue
        try:
            age = max(0, now - path.stat().st_mtime)
            if age >= max_age or path.stat().st_size > 64 * 1024:
                continue
            payload = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        if isinstance(payload, dict) and payload.get("protocol") == 1:
            result[path.name] = {"age": age, "payload": payload}
    return result


def sync(root: Path, request: dict) -> dict:
    now = time.time()
    sessions = snapshot(root, "sessions", now=now, max_age=ONLINE)
    for name in request.get("ack_events", []):
        if EVENT.fullmatch(name):
            (root / "events" / name).unlink(missing_ok=True)
    accepted = []
    for iid, wid, body in request.get("wakes", []):
        if f"{iid}.json" not in sessions or not ID.fullmatch(iid) or not ID.fullmatch(wid):
            continue
        if body.get("protocol") != 1 or body.get("id") != wid:
            continue
        write(root / "wake" / iid / f"{wid}.json", json.dumps(body).encode())
        accepted.append([iid, wid])
    (root / "kopitiam.json").touch()
    events = snapshot(root, "events", now=now, max_age=86400)
    return {"sessions": sessions, "events": events, "wakes": accepted}


def file_path(root: Path, parts: list[str], *, download: bool) -> Path:
    allowed = {"outbox", "transcripts"} if download else {"files", "exports"}
    if (len(parts) != (3 if download else 2) or parts[0] not in allowed
            or any(not item or item in (".", "..") or "/" in item or "\\" in item for item in parts)):
        raise ValueError("invalid file reference")
    area = root.resolve() / parts[0]
    path = root.joinpath(*parts).resolve()
    if path == area or not path.is_relative_to(area):
        raise ValueError("invalid file location")
    return path


def request(root: Path, message: dict) -> dict:
    match message["op"]:
        case "init":
            for folder in ("sessions", "events", "wake", "outbox", "transcripts", "files", "exports"):
                (root / folder).mkdir(parents=True, exist_ok=True)
            write(root / "instructions.md", message["instructions"].encode())
            write(root / "kopitiam.json", json.dumps(message["meta"]).encode())
            return {"ok": True}
        case "sync":
            return sync(root, message)
        case "download":
            parts = message["parts"]
            path = file_path(root, parts, download=True)
            limit = TRANSCRIPT_LIMIT if parts[0] == "transcripts" else FILE_LIMIT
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
            write(path, data)
            home = Path.home().resolve()
            shown = f"~/{path.relative_to(home).as_posix()}" if path.is_relative_to(home) else str(path)
            return {"path": shown}
        case _:
            raise ValueError("unknown bridge operation")


def main() -> None:
    root = spool()
    for line in sys.stdin:
        try:
            response = request(root, json.loads(line))
        except (OSError, ValueError, TypeError, KeyError):
            response = {"error": True}
        print(json.dumps(response), flush=True)


if __name__ == "__main__":
    main()
