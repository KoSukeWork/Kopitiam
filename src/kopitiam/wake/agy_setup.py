"""读写 agy 的全局 hook 组和 CLI relay 允许规则。"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

from . import agy, hookfile


def hooks_path() -> Path:
    return agy.config_root() / "config" / "hooks.json"


def mcp_path() -> Path:
    return agy.config_root() / "config" / "mcp_config.json"


def hook_group(exe: str) -> dict:
    command = f'"{exe}"' if any(c.isspace() for c in exe) else exe
    return {event: [{"type": "command", "command": f"{command} hook {hook}", "timeout": 10}]
            for event, hook in (("PreInvocation", "agy-pre"), ("Stop", "agy-stop"))}


def changes(*, remove: bool) -> tuple[bool, list[tuple[Path, dict, dict]]]:
    """返回是否已有配置，以及需要修改的文件和新旧内容。"""
    hooks_file, settings_file = hooks_path(), agy.settings_path()
    hooks = hookfile.read_object(hooks_file)
    settings = hookfile.read_object(settings_file)
    permissions = settings.get("permissions", {})
    if not isinstance(permissions, dict):
        raise ValueError(f"{settings_file} 的 permissions 应是 JSON 对象")
    allow = permissions.get("allow", [])
    if not isinstance(allow, list):
        raise ValueError(f"{settings_file} 的 permissions.allow 应是数组")
    has_rule = agy.RELAY_PERMISSION in allow
    present = "kopitiam" in hooks or has_rule
    if remove:
        after_hooks = {key: value for key, value in hooks.items() if key != "kopitiam"}
        after_allow = [rule for rule in allow if rule != agy.RELAY_PERMISSION]
    else:
        if not shutil.which("kopitiam"):
            raise RuntimeError("找不到 PATH 里的 kopitiam，请把它加入 PATH，agy 才能启动 relay")
        after_hooks = hooks | {"kopitiam": hook_group(hookfile.exe_path())}
        after_allow = allow if has_rule else [*allow, agy.RELAY_PERMISSION]
    after_settings = settings
    if after_allow != allow:
        after_settings = settings | {"permissions": permissions | {"allow": after_allow}}
    files = [(hooks_file, hooks, after_hooks), (settings_file, settings, after_settings)]
    if remove:
        files.reverse()  # 先撤掉权限，再卸载 hook
    return present, [(path, before, after) for path, before, after in files if before != after]


def describe(files: list[tuple[Path, dict, dict]]) -> None:
    for path, _, after in files:
        if path == hooks_path():
            print(f"  {path} 的 kopitiam 组")
            print(json.dumps({"kopitiam": after["kopitiam"]}, ensure_ascii=False, indent=2))
        else:
            print(f"  {path} 的 permissions.allow 加入 {agy.RELAY_PERMISSION}")


def apply(files: list[tuple[Path, dict, dict]]) -> None:
    for path, before, after in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        if hookfile.read_object(path) != before:
            raise RuntimeError(f"{path} 已变化，请重新运行 setup")
        original = path.read_bytes() if path.exists() else b""
        newline = "\r\n" if b"\r\n" in original else "\n"
        temp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline=newline,
                                             dir=path.parent, delete=False) as stream:
                temp = Path(stream.name)
                stream.write(json.dumps(after, ensure_ascii=False, indent=2) + "\n")
            if path.exists():
                shutil.copy2(path, path.with_name(path.name + ".bak"))
                shutil.copymode(path, temp)
            os.replace(temp, path)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
