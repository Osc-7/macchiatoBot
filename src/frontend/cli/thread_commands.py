"""CLI slash commands for login and active Thread selection."""

from __future__ import annotations

from typing import Any, Awaitable, Callable


def _sync_active_thread(agent: Any, thread_id: str) -> None:
    tid = (thread_id or "").strip()
    if tid and hasattr(agent, "active_session_id"):
        setattr(agent, "active_session_id", tid)


def _extract_thread_id(payload: Any) -> str:
    if isinstance(payload, dict):
        return str(payload.get("thread_id") or "").strip()
    return str(payload or "").strip()


async def handle_thread_command(
    agent: Any,
    raw: str,
    emit,
    call: Callable[..., Awaitable[Any]],
) -> bool:
    parts = raw.strip().split()
    if not parts:
        return False
    head = parts[0].lower()
    if head == "login":
        try:
            result = await call("thread_login")
        except Exception as exc:  # noqa: BLE001
            emit(f"  登录失败: {exc}")
            return True
        emit(
            f"  登录: {result if result is not None else '当前 daemon 未启用 Endpoint 登录'}"
        )
        return True
    if head == "bind":
        target = parts[1].lower() if len(parts) == 2 else ""
        if target not in ("feishu", "dsh"):
            emit("  用法: /bind feishu  |  /bind dsh")
            return True
        try:
            result = (
                await call("thread_bind_feishu")
                if target == "feishu"
                else await call("thread_bind_issue", {"channel_id": "dsh"})
            )
        except Exception as exc:  # noqa: BLE001
            emit(f"  绑定失败: {exc}")
            return True
        code = (
            result.get("code")
            if isinstance(result, dict) and result.get("code")
            else result
        )
        if target == "feishu":
            emit(
                f"  飞书绑定码: {code}（请在飞书私聊发送 /bind {code}）"
                if code
                else "  飞书绑定码: 不可用"
            )
        else:
            emit(
                f"  DSH 绑定码: {code}（请在 DSH 对话框发送 /login {code}）"
                if code
                else "  DSH 绑定码: 不可用"
            )
        return True
    if head != "thread":
        return False
    sub = parts[1].lower() if len(parts) > 1 else "list"
    try:
        if sub in ("list", "ls"):
            payload = await call("thread_list")
            threads = (
                (payload or {}).get("threads", [])
                if isinstance(payload, dict)
                else []
            )
            if not threads:
                emit("  当前没有 Thread。")
            else:
                for item in threads:
                    mark = "*" if item.get("current") else "-"
                    emit(
                        f"    {mark} {item.get('thread_id')} {item.get('title') or ''}"
                    )
            return True
        if sub == "switch" and len(parts) > 2:
            target = parts[2].strip()
            payload = await call("thread_switch", target)
            tid = _extract_thread_id(payload) or target
            _sync_active_thread(agent, tid)
            emit(f"  已切换 Thread: {tid}")
            return True
        if sub == "new":
            title = " ".join(parts[2:]).strip() if len(parts) > 2 else None
            payload = await call("thread_new", title or None)
            tid = _extract_thread_id(payload)
            _sync_active_thread(agent, tid)
            emit(f"  已创建 Thread: {tid or payload}")
            return True
        if sub == "follow":
            payload = await call("thread_follow")
            tid = _extract_thread_id(payload)
            if tid:
                _sync_active_thread(agent, tid)
                emit(f"  已显式跟随 Principal 最近使用的 Thread: {tid}")
            else:
                emit("  当前没有可跟随的 Thread。")
            return True
        if sub in ("delete", "archive") and len(parts) > 2:
            target = parts[2].strip()
            payload = await call("thread_delete", target)
            deleted = (
                bool(payload.get("deleted"))
                if isinstance(payload, dict)
                else bool(payload)
            )
            emit(
                f"  已归档 Thread: {target}"
                if deleted
                else f"  无法归档 Thread: {target}（可能是当前活跃 Thread 或不存在）"
            )
            return True
    except Exception as exc:  # noqa: BLE001
        emit(f"  Thread 命令失败: {exc}")
        return True
    emit(
        "  用法: thread list | thread switch <id> | thread new [title] | "
        "thread follow | thread delete <id>"
    )
    return True
