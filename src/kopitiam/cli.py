"""命令行入口：kopitiam mcp / web / export。"""
from __future__ import annotations

import argparse
import sys

from .config import PEER_PORT, WEB_PORT

# claude-bridge：桥接模式，接入只能通过插件宿主调用本机 MCP、通过共享文件夹交换文件的 Claude Code（见 bridge.py）
KINDS = ["claude", "codex", "pi", "dsh", "nextchat", "agy", "agent", "claude-bridge"]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="kopitiam", description="本地聊天室：多个 coding agent 和用户互发消息、文件"
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    pm = sub.add_parser("mcp", help="启动 stdio MCP server（给 agent 用）")
    pm.add_argument("--kind", required=True, choices=KINDS, help="自己是哪种 agent")
    pm.add_argument("--name", default=None, help="固定名字（可选；claude-bridge 只用于没带会话信息的调用，默认 claude-app）")
    pm.add_argument("--bridge-transport", choices=("shared", "cage"), default="shared",
                    help="claude-bridge 的传输方式")

    pw = sub.add_parser("web", help="启动本地网页")
    pw.add_argument("--port", type=int, default=WEB_PORT, help=f"网页端口（默认 {WEB_PORT}）")
    pw.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    share = pw.add_mutually_exclusive_group()
    share.add_argument("--share", dest="share", action="store_const", const=True, default=None,
                       help="这次启动就打开团队连接（默认按上次在网页上的设置）")
    share.add_argument("--no-share", dest="share", action="store_const", const=False,
                       help="这次不打开团队连接")
    pw.add_argument("--peer-port", type=int, default=PEER_PORT, help=f"团队端口（默认 {PEER_PORT}）")
    pw.add_argument("--peer-host", default="0.0.0.0",
                    help="团队端口绑定的地址（默认所有网卡；只想走 Tailscale 就填 Tailscale 的 IP）")
    pw.add_argument("--no-wake", action="store_true", help="这次不运行自动唤醒")

    sub.add_parser("wake", help="单独运行自动唤醒（不开网页时用；开着 kopitiam web 就不需要）")
    sub.add_parser("agy-relay", help="在 agy 对话内接收自动唤醒（由 agy 启动）")

    ps = sub.add_parser("setup", help="给 agent 安装自动唤醒需要的配置")
    ps.add_argument("agent", nargs="?", choices=["claude", "codex", "dsh", "pi", "agy"],
                    help="可指定一个 agent，默认自动检查并安装所有已接入的 agent")
    ps.add_argument("--check", action="store_true", help="只检查各 agent 的接入和唤醒配置，不改文件")
    ps.add_argument("--print", dest="print_only", action="store_true", help="只打印要加的配置，不改文件")
    ps.add_argument("--remove", action="store_true", help="删掉 kopitiam 加的配置")
    ps.add_argument("--profile", action="append", default=None,
                    help="dsh：装进哪个 profile（可以写多次；默认是已经配了 kopitiam MCP 的那些）")

    ph = sub.add_parser("hook", help="给 agent 的 hook 调用（不用手动运行）")
    ph.add_argument("event", choices=["claude-start", "claude-cwd", "claude-wake", "claude-prompt", "claude-stop",
                                      "codex-start", "codex-busy", "codex-stop", "agy-pre", "agy-stop"])

    pe = sub.add_parser("export", help="调试用：导出某个 agent 的对话记录")
    pe.add_argument("--agent", required=True, choices=["claude", "codex", "pi", "dsh", "agy"])
    pe.add_argument("--cwd", required=True)
    pe.add_argument("--mode", default="clean", choices=["clean", "full"])
    pe.add_argument("--session-file", default=None)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd == "mcp":
        if args.bridge_transport != "shared" and args.kind != "claude-bridge":
            parser.error("--bridge-transport 只用于 --kind claude-bridge")
        from .mcp_server import run
        run(args.kind, args.name, transport=args.bridge_transport)
    if args.cmd == "web":
        from .web import run
        run(args.port, open_browser=not args.no_open,
            peer_host=args.peer_host, peer_port=args.peer_port, share=args.share, wake=not args.no_wake)
    if args.cmd == "export":
        return _run_export(args)
    if args.cmd == "wake":
        return _run_wake()
    if args.cmd == "agy-relay":
        from .wake.agy_relay import run
        return run()
    if args.cmd == "setup":
        if args.check and (args.agent not in (None, "agy") or args.remove or args.print_only or args.profile):
            parser.error("请用 setup --check 或 setup agy --check")
        if args.agent == "agy" and args.print_only and args.remove:
            parser.error("setup agy 的 --print 和 --remove 不能同时使用")
        if args.agent == "agy" and args.profile:
            parser.error("--profile 要和 setup dsh 一起用")
        if args.agent is None:
            if args.print_only:
                parser.error("setup --print 要指定 agent，检查全部请用 setup --check")
            if args.profile:
                parser.error("--profile 要和 setup dsh 一起用")
            from .wake.setup import run
            return run(check=args.check, remove=args.remove)
        return _run_setup(args)
    if args.cmd == "hook":
        return _run_hook(args.event)
    return 0


def _run_wake() -> int:
    from .wake.service import WakeService

    def show(call, err) -> None:
        print(f"{'叫醒失败' if err else '已叫醒'} {call.name}：{err or call.text}", flush=True)

    from . import bridge
    try:
        bridge.ensure()  # 桥接模式的唤醒要用桥接目录
    except OSError as e:
        print(f"警告：建不了桥接目录 {bridge.bridge_dir()}：{e}", flush=True)

    print("自动唤醒已启动（Ctrl+C 退出）", flush=True)
    try:
        WakeService(on_event=show).run_forever()
    except KeyboardInterrupt:
        pass
    return 0


SETUP_DONE = {
    "claude": "重开 Claude Code 后生效。",
    "codex": "Codex 会让你确认信任这几个新 hook（命令行版用 /hooks 查看），确认后重开 Codex。\n"
             "另外，每个对话要先用一次 kopitiam（比如让它调用 whoami）才有自己的身份，才叫得醒。",
}


def _run_setup(args) -> int:
    if args.agent == "agy":
        from .wake.setup import run
        return run(agent="agy", check=args.check, remove=args.remove, print_only=args.print_only)
    if args.agent == "pi":
        return _run_setup_pi(args)
    if args.agent == "dsh":
        return _run_setup_dsh(args)

    import json

    from .wake import claude, codex, hookfile

    mod, path = (claude, claude.settings_path()) if args.agent == "claude" else (codex, codex.hooks_path())
    try:
        exe = hookfile.exe_path()
        if args.print_only:
            print(json.dumps({"hooks": {k: [v] for k, v in mod.hook_entries(exe).items()}},
                             ensure_ascii=False, indent=2))
            return 0
        done = mod.install(path, exe, remove=args.remove)
    except (RuntimeError, OSError, ValueError) as e:
        print(f"错误：{e}", file=sys.stderr)
        return 1
    print(f"{done}：{path}（原文件已备份成 {path.name}.bak）")
    if not args.remove:
        print(SETUP_DONE[args.agent])
    return 0


def _run_setup_pi(args) -> int:
    from .wake import pi

    dest = pi.extensions_dir() / pi.INSTALLED_NAME
    if args.print_only:
        print(f"会把 {pi.EXTENSION} 复制到 {dest}")
        return 0
    try:
        pi.install(dest.parent, remove=args.remove)
    except OSError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 1
    print(f"{'已删除' if args.remove else '已安装'}：{dest}")
    if not args.remove:
        print("重开 pi 后生效。")
    return 0


def _run_setup_dsh(args) -> int:
    from .wake import dsh

    base = dsh.profiles_dir()
    profiles = [base / name for name in args.profile] if args.profile else dsh.target_profiles(base)
    if not profiles:
        print(f"错误：{base} 下没有配了 kopitiam MCP 的 dsh profile。先按 README 把 kopitiam 接进 dsh，"
              "或者用 --profile 指定。", file=sys.stderr)
        return 1
    updated = False  # 换掉了以前装的另一个版本：dsh 要重开才会用新插件
    for profile in profiles:
        if args.print_only:
            print(f"会把插件复制到 {profile / dsh.installed_name()}，并在 {profile / 'cordis.patch.yml'} 末尾加：\n"
                  + dsh.patch_block(profile / dsh.installed_name()))
            continue
        before = dsh.installed_plugins(profile)
        updated |= bool(before) and profile / dsh.installed_name() not in before
        try:
            dsh.install(profile, remove=args.remove)
        except (OSError, ValueError) as e:
            print(f"错误：{profile.name}：{e}", file=sys.stderr)
            return 1
        print(f"{'已删除' if args.remove else '已安装'}：{profile.name} profile"
              f"（{profile / 'cordis.patch.yml'}，原文件备份成 cordis.patch.yml.bak-kopitiam）")
    if not args.remove and not args.print_only:
        print("插件换成了新版本，要重开 dsh 才生效（热加载换不掉已经加载的插件）。\n" if updated else
              "web profile 会自动重新加载；别的 profile 要重开 dsh。\n",
              end="")
        print("然后每个会话先用一次 kopitiam（比如让它调用 whoami），就有了自己的身份。")
    return 0


def _run_hook(event: str) -> int:
    """hook 入口：stdin 是 agent 给的 JSON。任何意外都静默退出 0，不能打扰 agent。"""
    try:
        stdin = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        if event.startswith("agy-"):
            import json

            response = {}
            try:
                data = json.loads(stdin)
                if isinstance(data, dict):
                    run_hook = event == "agy-stop" or data.get("invocationNum") == 0
                    if not run_hook:
                        from .wake.agy_markers import claim_pending
                        run_hook = claim_pending(data.get("conversationId"))
                    if run_hook:
                        from .wake import agy
                        response = agy.hook(event, data)
            except Exception:
                pass  # hook 出错时保持 agy 正常工作
            sys.stdout.write(json.dumps(response) + "\n")
            return 0
        if event.startswith("codex-"):
            from .wake import codex
            if event == "codex-start":
                codex.hook_start()
            elif event == "codex-busy":
                codex.hook_busy(stdin)
            else:
                out = codex.hook_stop(stdin)
                if out:
                    sys.stdout.write(out + "\n")
            return 0

        from .wake import claude
        if event in ("claude-start", "claude-cwd"):
            out = claude.hook_start() if event == "claude-start" else claude.hook_cwd()
            if out:
                sys.stdout.write(out + "\n")
            return 0
        if event == "claude-prompt":
            claude.hook_prompt(stdin)
            return 0
        if event == "claude-stop":
            claude.hook_stop()
            return 0
        code, text = claude.hook_wake(stdin)
        if text:
            sys.stderr.buffer.write((text + "\n").encode("utf-8"))  # Windows 管道默认不是 UTF-8
        return code
    except Exception:
        return 0


def _run_export(args) -> int:
    from .export import ExportError, export_context

    try:
        out, stats = export_context(
            args.agent, args.cwd, args.agent,
            mode=args.mode, session_file=args.session_file,
        )
    except ExportError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 1
    print(f"已导出 → {out}")
    print(f"（来源 {stats['source']}，{stats['turns']} 轮，{stats['bytes']} 字节，模式 {args.mode}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
