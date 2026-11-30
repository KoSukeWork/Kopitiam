"""dsh 适配器：靠 dsh 的 cordis 插件叫醒（sessionController.prompt，和在网页上发消息一样），闲着也能叫醒。

- 插件 dsh_wake.mjs 由 kopitiam setup dsh 复制到 ~/.dsh/profiles/<profile>/kopitiam-wake-<哈希>.mjs，
  并在那个 profile 的 cordis.patch.yml 末尾加一段 insert（用标记行包起来，--remove 时整段删掉）。
  web profile 默认 patchReload: live，改完不用重开 dsh。
- 一个 dsh 进程管着好几个会话，只有一个 kopitiam MCP 进程，调用工具时 dsh 也不带会话信息：
  插件在每次调用 kopitiam 的工具之前，把是哪个会话写进 wake/dsh-<dsh 进程号>.calling.json（calling 读它），
  于是一个会话一个身份（会话 ID 记在 agents.thread_id）。
- 叫醒某个会话：写 wake/dsh-<dsh 进程号>.wake-<叫醒编号>.json，插件读到就发进那个会话、删掉文件。
- 插件一加载就建 wake/dsh-<dsh 进程号>.signal（kopitiam 的 MCP 进程也是 dsh 进程启动的，进程号对得上），
  所以它在 = 装好了插件。
- 用户自己在某个会话里发了消息，插件写 wake/dsh-<dsh 进程号>.typed-<会话>（{"session", "at"}）；
  typed() 拿走它，这个会话和别的 agent 之间的来回重新计数（见 detector.user_spoke）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from pathlib import Path
from urllib.parse import quote

from ..config import safe, wake_dir
from . import detector, signals

PLUGIN = Path(__file__).with_name("dsh_wake.mjs")
BEGIN = "# >>> kopitiam 自动唤醒（kopitiam setup dsh 加的；kopitiam setup dsh --remove 会删掉这一段）"
END = "# <<< kopitiam 自动唤醒"
PLUGIN_NAME = re.compile(r"kopitiam-wake(?:-[0-9a-f]{8})?\.mjs")


def calling(host: int) -> tuple[str, str | None, str | None] | None:
    """插件写下的「现在是哪个会话在调用 kopitiam」：(会话 ID, 工作目录, 标题)；没装新插件就是 None。"""
    try:
        obj = json.loads((wake_dir() / f"dsh-{host}.calling.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    sid = obj.get("session") if isinstance(obj, dict) else None
    if not sid:
        return None
    return str(sid), str(obj.get("cwd") or "") or None, str(obj.get("title") or "") or None


def check(agent: dict) -> str | None:
    if not signals.ready("dsh", agent):
        return "dsh 还叫不醒：没装唤醒插件（运行 kopitiam setup dsh）"
    if not agent.get("thread_id"):
        return "还不知道该发给哪个会话：先让要接收消息的那个会话调用一次 kopitiam（比如 whoami）"
    return None


def activity(agent: dict) -> dict:
    from ..export.dsh import find_by_thread

    pid, thread = agent.get("pid"), agent.get("thread_id")
    path = None
    if pid and thread:
        session = quote(thread, safe="!'()*")  # 和插件的 encodeURIComponent 一致
        path = wake_dir() / f"dsh-{pid}.state-{session}.json"
    state = signals.read_activity(path)
    return state if state["busy"] is not None else signals.transcript_activity(find_by_thread, thread)


def defer(agent: dict) -> str | None:
    from ..export.dsh import find_by_thread

    return signals.defer_busy(activity(agent), find_by_thread, agent.get("thread_id"))


def wake(call) -> None:
    if not signals.path("dsh", call.pid).exists():
        raise RuntimeError("信号文件不见了（dsh 可能已经关掉）")
    target = wake_dir() / f"dsh-{call.pid}.wake-{safe(call.wake_id)}.json"
    tmp = target.with_name(f".{target.name}.tmp")  # 写完再改名：插件只认最终的名字，不会读到半截
    tmp.write_text(json.dumps({"id": call.wake_id, "text": call.text, "session": call.thread_id},
                              ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, target)


def typed() -> None:
    for _, obj in signals.take_typed("dsh-*.typed-*"):
        if obj.get("session"):
            detector.user_spoke("dsh", thread=str(obj["session"]), at=obj.get("at"))


# ---- 安装：复制插件，在 cordis.patch.yml 末尾加一段 insert ----

def profiles_dir() -> Path:
    return Path.home() / ".dsh" / "profiles"


def target_profiles(base: Path) -> list[Path]:
    """默认装进已经配了 kopitiam MCP 的 profile（cordis.patch.yml 里有 serverName: kopitiam）。"""
    server = re.compile(r"""^\s*serverName:\s*(['"]?)kopitiam\1\s*(?:#.*)?$""", re.MULTILINE)
    return [p.parent for p in sorted(base.glob("*/cordis.patch.yml"))
            if server.search(p.read_text(encoding="utf-8-sig"))]


def patch_block(plugin: Path) -> str:
    path = str(plugin).replace("'", "''")  # YAML 单引号字符串：反斜杠原样保留，单引号要写两遍
    return f"{BEGIN}\n- insert:\n    - id: kopitiam-wake\n      name: '{path}'\n{END}\n"


def _strip(text: str) -> str:
    """去掉以前加的那一段（标记行之间，含标记行）。"""
    out, inside = [], False
    for line in text.splitlines(keepends=True):
        if line.rstrip("\r\n") == BEGIN:
            if inside:
                raise ValueError("唤醒插件配置缺少结束标记")
            inside = True
        elif inside and line.rstrip("\r\n") == END:
            inside = False
        elif not inside:
            out.append(line)
    if inside:
        raise ValueError("唤醒插件配置缺少结束标记")
    return "".join(out)


def installed_name() -> str:
    """装进 profile 的插件文件名带上内容的哈希。dsh 用 import() 加载插件，同一个路径拿到的是缓存里的旧模块，
    换了路径才不会用到旧版本。不过实测（dsh 0.2）web profile 热加载只换 MCP 配置，不会重新加载插件，
    所以更新插件以后还是要重开 dsh。"""
    return f"kopitiam-wake-{hashlib.sha256(PLUGIN.read_bytes()).hexdigest()[:8]}.mjs"


def installed_plugins(profile: Path) -> set[Path]:
    return {path for path in profile.glob("kopitiam-wake*.mjs") if PLUGIN_NAME.fullmatch(path.name)}


def plugin_status(profile: Path) -> tuple[bool, bool]:
    """返回是否装过以及配置和插件文件是否都已是最新。"""
    path = profile / "cordis.patch.yml"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    plugins = installed_plugins(profile)
    has_block = _strip(text) != text
    plugin = profile / installed_name()
    current = (has_block and text.splitlines().count(BEGIN) == 1 and patch_block(plugin).rstrip() in text
               and plugins == {plugin} and plugin.is_file() and plugin.read_bytes() == PLUGIN.read_bytes())
    return has_block or bool(plugins), current


def install(profile: Path, *, remove: bool = False) -> Path:
    """装进（或删掉）一个 profile；返回插件文件的位置。改之前先备份成 cordis.patch.yml.bak-kopitiam。"""
    patch = profile / "cordis.patch.yml"
    text = ""
    had_patch = patch.exists()
    if had_patch:
        text = patch.read_text(encoding="utf-8")
    text = _strip(text)
    if had_patch:
        shutil.copy2(patch, patch.with_name(patch.name + ".bak-kopitiam"))
    plugin = profile / installed_name()
    if not remove:
        shutil.copyfile(PLUGIN, plugin)  # 先放插件再改 patch：web profile 一改 patch 就会热加载
        text = (text.rstrip("\n") + "\n\n" if text.strip() else "") + patch_block(plugin)
    if not remove or had_patch:
        patch.write_text(text, encoding="utf-8")
    for old in installed_plugins(profile):  # 以前装的版本（dsh 已经加载的留在内存里，删文件不影响）
        if remove or old != plugin:
            old.unlink(missing_ok=True)
    return plugin
