"""往 agent 的 hooks 配置（Claude 的 settings.json、Codex 的 hooks.json）里加 / 删 kopitiam 的 hook。

两边格式一样：{"hooks": {事件名: [{"matcher"?, "hooks": [{"type": "command", …}]}]}}。
只增删 kopitiam 自己的那几组，别的内容原样保留；改之前先备份成 <文件名>.bak。
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Callable


def exe_path() -> str:
    """kopitiam 可执行文件的绝对路径（hook 里要写绝对路径）。"""
    me = Path(sys.argv[0])
    if me.stem.lower() == "kopitiam" and me.exists():
        return str(me.resolve())
    found = shutil.which("kopitiam")
    if found:
        return str(Path(found).resolve())
    raise RuntimeError("找不到 kopitiam 可执行文件，请先用 uv tool install 安装")


def read_object(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError as e:
        raise ValueError(f"{path}：{e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"{path} 的顶层应是 JSON 对象")
    return data


def _events(data: dict, path: Path) -> dict:
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict) or any(
            not isinstance(groups, list) or any(
                not isinstance(group, dict) or not isinstance(group.get("hooks"), list) for group in groups
            ) for groups in hooks.values()):
        raise ValueError(f"{path} 的 hooks 格式不正确")
    return hooks


def owned_groups(path: Path, owns_hook: Callable[[dict], bool]) -> dict:
    owned = {}
    for event, groups in _events(read_object(path), path).items():
        for group in groups:
            ours = [h for h in group["hooks"] if owns_hook(h)]
            if ours:
                owned.setdefault(event, []).append(group | {"hooks": ours})
    return owned


def merge(path: Path, entries: dict, owns_hook: Callable[[dict], bool], *, remove: bool = False) -> str:
    data = read_object(path)
    hooks = _events(data, path)
    data["hooks"] = hooks
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".bak"))
    for event in dict.fromkeys([*hooks, *entries]):
        groups = []
        for group in hooks.get(event, []):
            # 同组里也可能有用户的 hook，只删 kopitiam 自己的命令。
            others = [h for h in group["hooks"] if not owns_hook(h)]
            if others or not group["hooks"]:
                groups.append(group | {"hooks": others})
        if not remove and event in entries:
            groups.append(entries[event])
        if groups:
            hooks[event] = groups
        else:
            hooks.pop(event, None)
    if not hooks:
        data.pop("hooks")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return "已删除" if remove else "已安装"
