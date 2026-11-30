"""批量检查、安装或删除各 agent 的唤醒接收端。"""
from __future__ import annotations

import os
import shutil
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import claude, codex, dsh, hookfile, pi

LABELS = {"claude": "Claude Code", "codex": "Codex", "pi": "pi", "dsh": "dsh"}
ERRORS = (OSError, ValueError, RuntimeError)


@dataclass
class Result:
    status: str
    changed: bool = False
    failed: bool = False


def _skipped(agent: str, *paths: Path) -> Result:
    if any(path.exists() for path in paths) or shutil.which(agent):
        return Result(f"没接 kopitiam，跳过（见 README「各 agent 接入」的 {LABELS[agent]} 配置）")
    return Result("没装这个 agent，跳过")


def _apply(present: bool, current: bool, install: Callable[[], object], *, check: bool, remove: bool) -> Result:
    if remove:
        if not present:
            return Result("没有 kopitiam 唤醒配置，跳过")
        install()
        return Result("已删除", changed=True)
    if current:
        return Result("已是最新")
    if check:
        return Result("需要更新" if present else "需要安装")
    install()
    return Result("已更新" if present else "已安装", changed=True)


def _has_mcp(data: dict, key: str = "mcpServers") -> bool:
    servers = data.get(key)
    return isinstance(servers, dict) and "kopitiam" in servers


def _claude_connected(path: Path) -> bool:
    data = hookfile.read_object(path)
    projects = data.get("projects", {})
    return _has_mcp(data) or (isinstance(projects, dict) and any(
        _has_mcp(project) for project in projects.values() if isinstance(project, dict)
    ))


def _codex_connected(path: Path) -> bool:
    try:
        return _has_mcp(tomllib.loads(path.read_text(encoding="utf-8-sig")), "mcp_servers")
    except FileNotFoundError:
        return False
    except ValueError as e:
        raise ValueError(f"{path}：{e}") from e


def _setup_hooks(agent: str, *, check: bool, remove: bool) -> Result:
    if agent == "claude":
        adapter, path = claude, claude.settings_path()
        base = path.parent if os.environ.get("CLAUDE_CONFIG_DIR") else Path.home()
        mcp_path, connected = base / ".claude.json", _claude_connected
    else:
        adapter, path = codex, codex.hooks_path()
        mcp_path, connected = path.parent / "config.toml", _codex_connected
    if not remove and not connected(mcp_path):
        return _skipped(agent, mcp_path, path.parent)

    owned = hookfile.owned_groups(path, adapter.owns_hook)
    exe = "" if remove else hookfile.exe_path()
    expected = {} if remove else {event: [group] for event, group in adapter.hook_entries(exe).items()}
    return _apply(bool(owned), owned == expected, lambda: adapter.install(path, exe, remove=remove),
                  check=check, remove=remove)


def _setup_pi(*, check: bool, remove: bool) -> Result:
    config = pi.config_dir()
    if not remove and not _has_mcp(hookfile.read_object(config / "mcp.json")):
        return _skipped("pi", config)
    dest = pi.extensions_dir() / pi.INSTALLED_NAME
    present = dest.exists()
    current = not remove and present and dest.read_bytes() == pi.EXTENSION.read_bytes()
    return _apply(present, current, lambda: pi.install(dest.parent, remove=remove, backup=True),
                  check=check, remove=remove)


def _setup_dsh(*, check: bool, remove: bool) -> Result:
    base = dsh.profiles_dir()
    profiles = sorted(path for path in base.glob("*") if path.is_dir()) if remove else dsh.target_profiles(base)
    if not profiles and not remove:
        return _skipped("dsh", base.parent)

    results = []
    for profile in profiles:
        try:
            present, current = dsh.plugin_status(profile)
            if remove and not present:
                continue
            result = _apply(present, current, lambda: dsh.install(profile, remove=remove), check=check, remove=remove)
        except ERRORS as e:
            result = Result(f"错误：{e}", failed=True)
        results.append((profile.name, result))
    status = "，".join(f"{name} {result.status}" for name, result in results)
    return Result(status or "没有 kopitiam 唤醒配置，跳过",
                  changed=any(r.changed for _, r in results), failed=any(r.failed for _, r in results))


def run(*, check: bool = False, remove: bool = False) -> int:
    changed = []
    failed = False
    for agent, label in LABELS.items():
        try:
            if agent == "dsh":
                result = _setup_dsh(check=check, remove=remove)
            elif agent == "pi":
                result = _setup_pi(check=check, remove=remove)
            else:
                result = _setup_hooks(agent, check=check, remove=remove)
        except ERRORS as e:
            result = Result(f"错误：{e}", failed=True)
        print(f"{label}：{result.status}")
        if result.changed:
            changed.append(label)
        failed |= result.failed

    if not check:
        if not remove and LABELS["codex"] in changed:
            print("请先在 Codex 确认信任新 hook（命令行版用 /hooks 查看）。")
        print(f"重开 {'、'.join(changed)} 后生效。" if changed else "无需重开程序。")
    print("agy 只弹通知，NextChat 无法自动唤醒，两者都不需要 setup。")
    return int(failed)
