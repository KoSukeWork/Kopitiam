"""所有测试共用：把数据目录指到临时目录，绝不碰真实的 ~/.kopitiam。

# NOTE: 不用 pytest 自带的 tmp_path fixture——本机 DSH 沙箱下子进程的目录 scandir/
# mkdir 行为不可靠，pytest 的 tmp_path 工厂会因此挂掉；这里直接在系统临时目录里建
# 唯一子目录，行为等价且稳定。
"""
from __future__ import annotations

import os
import shutil
import tempfile
import uuid
from pathlib import Path

import pytest


@pytest.fixture
def dav(home):
    from fake_webdav import FakeDAV
    server = FakeDAV(home / "fake-dav")
    yield server
    server.close()


@pytest.fixture(autouse=True)
def toasts(monkeypatch):
    """测试绝不弹真的 Windows 通知、不改注册表：记下来给测试检查。"""
    from kopitiam.wake import notify

    shown: list[tuple] = []
    monkeypatch.setattr(notify, "toast", lambda *a, **k: shown.append(a))
    monkeypatch.setattr(notify, "remove", lambda tag: shown.append(("removed", tag)))
    monkeypatch.setattr(notify, "register", lambda: None)
    monkeypatch.setattr(notify, "unregister", lambda: None)
    return shown


@pytest.fixture(autouse=True)
def home(monkeypatch):
    """每个测试用独立的数据目录和 agent 配置目录。"""
    root = Path(tempfile.gettempdir()) / f"kopitiam-test-{uuid.uuid4().hex[:10]}"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("KOPITIAM_HOME", str(root))
    user_home = root / "user"
    user_home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(user_home))
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(user_home / "claude-config"))
    monkeypatch.setenv("CODEX_HOME", str(user_home / "codex-config"))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(user_home / "pi-config"))
    monkeypatch.setenv("KOPITIAM_AGY_HOME", str(user_home / "agy-config"))
    from kopitiam.export import agy, claude, codex, dsh, pi
    for adapter in (agy, claude, codex, dsh, pi):
        monkeypatch.setattr(adapter, "ROOT", root / "agent-logs" / adapter.__name__.rsplit(".", 1)[-1] / "sessions")
    yield root
    monkeypatch.delenv("KOPITIAM_HOME", raising=False)
    # monkeypatch.chdir(home) 要等这里删完才还原；Windows 删不掉当前目录，会留下空目录
    if Path.cwd().is_relative_to(root):
        os.chdir(tempfile.gettempdir())
    shutil.rmtree(root, ignore_errors=True)
