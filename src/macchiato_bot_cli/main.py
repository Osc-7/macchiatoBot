#!/usr/bin/env python3
"""
macchiatoBot CLI 入口

通过 UNIX socket 连接长驻 automation daemon，提供命令行交互界面。
若 daemon 未运行则报错退出。
"""

import argparse
import asyncio
import os
import sys
from typing import Any, Awaitable, Callable, List, Optional, cast

from agent_core.config import get_config, Config
from agent_core.interfaces import AgentHooks, AgentRunInput
from system.automation import AutomationIPCClient, default_socket_path
from frontend.cli import run_interactive_loop


def _load_config() -> Config:
    """加载配置文件，失败时退出进程。"""
    try:
        return get_config()
    except FileNotFoundError as e:
        print(f"错误: {str(e)}")
        print("可运行 `macchiato init` 快速生成配置，或检查 config/config.yaml。")
        sys.exit(1)
    except Exception as e:
        print(f"加载配置失败: {str(e)}")
        sys.exit(1)


def _parse_args(argv: List[str]) -> tuple[List[str], bool]:
    """
    解析命令行参数。

    Returns:
        remaining_args: [script_name, ...] 形式
        use_kernel_shell: 若首参为 shell/terminal 则为 True，表示进入 Kernel 系统控制台
    """
    parser = argparse.ArgumentParser(
        prog="macchiato",
        description=(
            "macchiatoBot CLI — connect to automation daemon, chat, or manage setup.\n\n"
            "Subcommands:\n"
            "  init        Generate starter config/config.yaml and .env\n"
            "  doctor      Check config, credentials, dependencies, and daemon IPC\n"
            "  principal   Offline principal/thread administration\n"
            "  shell       Open interactive Kernel terminal"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "command",
        nargs="*",
        help="Subcommand (init|doctor|principal|shell) or single prompt message (omit for interactive chat)",
    )
    parsed, unknown = parser.parse_known_args(argv[1:] if len(argv) > 1 else [])
    rest = getattr(parsed, "command", []) or []
    use_shell = len(rest) >= 1 and rest[0].lower() in ("shell", "terminal")
    return [argv[0]] + rest + unknown, use_shell


async def run_single_command(agent: Any, command: str) -> str:
    """执行单条命令并返回响应文本。斜杠命令优先走命令分发，其余要求 agent 实现 run_turn。"""
    stripped = (command or "").strip()
    if stripped.startswith("/"):
        from frontend.cli.thread_commands import handle_thread_command
        from frontend.feishu.slash_commands import try_handle_slash_command

        async def _call(method: str, *args: Any, **kwargs: Any) -> Any:
            fn = getattr(agent, method, None)
            if callable(fn):
                return await fn(*args, **kwargs)
            return None

        outputs: List[str] = []
        if await handle_thread_command(
            agent, stripped.lstrip("/"), outputs.append, _call
        ):
            return "\n".join(outputs)
        handled, reply = await try_handle_slash_command(agent, stripped)
        if handled:
            return reply or ""
    result = await agent.run_turn(AgentRunInput(text=command), hooks=AgentHooks())
    return result.output_text


async def _dispatch(
    agent: Any, args: List[str], use_kernel_shell: bool = False
) -> None:
    """根据命令行参数决定：系统控制台 Shell / 单条命令 / 对话交互。"""
    if use_kernel_shell:
        from system.kernel.shell import run_kernel_shell

        await run_kernel_shell(agent)
        return
    if args and len(args) > 1:
        command = " ".join(args[1:])
        response = await run_single_command(agent, command)
        print(response)
    else:
        await run_interactive_loop(agent)


async def main_async(args: Optional[List[str]] = None):
    """异步主函数：连接 daemon 并运行 CLI。"""
    raw_args = args if args is not None else sys.argv
    if not raw_args:
        raw_args = ["main.py"]
    if len(raw_args) > 1 and raw_args[1] in ("--version", "-V"):
        from macchiato_bot_cli.setup_cli import get_package_version

        print(f"macchiato-bot {get_package_version()}")
        return
    if len(raw_args) > 1 and raw_args[1] == "init":
        from macchiato_bot_cli.setup_cli import run_init

        raise SystemExit(run_init(raw_args[2:]))
    if len(raw_args) > 1 and raw_args[1] == "doctor":
        from macchiato_bot_cli.setup_cli import run_doctor_async

        raise SystemExit(await run_doctor_async(raw_args[2:]))
    if len(raw_args) > 1 and raw_args[1] == "principal":
        from macchiato_bot_cli.thread_admin import main_thread_admin

        raise SystemExit(main_thread_admin(raw_args[1:]))

    remaining, use_kernel_shell = _parse_args(raw_args)

    _load_config()

    user_id = os.getenv("SCHEDULE_USER_ID", "root").strip() or "root"
    ipc_socket = (
        os.getenv("SCHEDULE_AUTOMATION_SOCKET", "").strip() or default_socket_path()
    )

    ipc_client = AutomationIPCClient(
        owner_id=user_id,
        source="cli",
        socket_path=ipc_socket,
    )
    if not await ipc_client.ping():
        print(f"错误: 未连接到 automation daemon ({ipc_socket})")
        print(
            "请先确认 systemd 服务: sudo systemctl status macchiato-automation.service"
        )
        print("若使用自定义 socket，请检查环境变量 SCHEDULE_AUTOMATION_SOCKET。")
        print("本地前台运行可用: uv run automation_daemon.py")
        sys.exit(1)

    await ipc_client.connect()
    try:
        await _dispatch(ipc_client, remaining, use_kernel_shell=use_kernel_shell)
    finally:
        await ipc_client.close()


def main():
    """CLI 入口点"""
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(main_async(sys.argv))
    except (KeyboardInterrupt, asyncio.CancelledError):
        return
    finally:
        try:
            pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            loop.run_until_complete(loop.shutdown_asyncgens())
            shutdown_default_executor = getattr(loop, "shutdown_default_executor", None)
            if shutdown_default_executor is not None:
                shutdown_executor_fn = cast(
                    Callable[[], Awaitable[None]], shutdown_default_executor
                )
                loop.run_until_complete(shutdown_executor_fn())
        except Exception:
            pass
        finally:
            asyncio.set_event_loop(None)
            loop.close()


if __name__ == "__main__":
    main()
