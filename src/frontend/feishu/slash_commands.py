"""飞书斜杠指令处理。

与 CLI interactive.py 的 /clear、/usage、/session、/help 等指令保持一致，
在发送给 Agent 前拦截并执行 IPC 方法，将结果以文本形式返回。
"""

from __future__ import annotations

import inspect
import shlex
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from agent_core.config import get_config

if TYPE_CHECKING:
    from system.automation.ipc import AutomationIPCClient

logger = __import__("logging").getLogger(__name__)

_DEFAULT_SESSION_LIST_LIMIT = 30


def _string_attr(obj: Any, name: str, default: str = "") -> str:
    value = getattr(obj, name, default)
    return value.strip() if isinstance(value, str) else default


def _int_attr(obj: Any, name: str, default: int) -> int:
    value = getattr(obj, name, default)
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _infer_feishu_base_session_id(session_id: str) -> str:
    sid = (session_id or "").strip()
    if sid.startswith(("feishu:user:", "feishu:chat:")):
        parts = sid.split(":")
        if len(parts) >= 3:
            return ":".join(parts[:3])
    return ""


def _feishu_base_session_id(client: Any) -> str:
    explicit = _string_attr(client, "feishu_base_session_id")
    if explicit:
        return explicit
    return _infer_feishu_base_session_id(_string_attr(client, "active_session_id"))


def _new_session_id(client: Any) -> str:
    base = _feishu_base_session_id(client)
    if base:
        return f"{base}:{int(time.time())}"
    return f"feishu:{int(time.time())}"


def _session_in_scope(session_id: str, *, base_session_id: str, active: str) -> bool:
    sid = (session_id or "").strip()
    if not sid:
        return False
    if active and sid == active:
        return True
    if base_session_id:
        return sid == base_session_id or sid.startswith(f"{base_session_id}:")
    return sid.startswith("feishu:")


def _scoped_sessions_for_display(
    client: Any, sessions: List[str]
) -> tuple[List[str], int, bool]:
    active = _string_attr(client, "active_session_id")
    if getattr(client, "_thread_endpoint_ready", False) is True:
        # Thread 模式下 list_sessions() 已按当前 Principal/Space 隔离，无需再用旧 feishu: 前缀过滤。
        deduped_t: List[str] = []
        seen_t: set[str] = set()
        for sid in sessions:
            if sid and sid not in seen_t:
                seen_t.add(sid)
                deduped_t.append(sid)
        limit_t = _int_attr(client, "session_list_limit", _DEFAULT_SESSION_LIST_LIMIT)
        if len(deduped_t) <= limit_t:
            return deduped_t, 0, False
        shown_t = deduped_t[:limit_t]
        if active and active in deduped_t and active not in shown_t and shown_t:
            shown_t[-1] = active
        return shown_t, len(deduped_t) - len(shown_t), False

    base_session_id = _feishu_base_session_id(client)
    source = _string_attr(client, "source")
    should_scope = bool(base_session_id) or source == "feishu"

    if should_scope:
        scoped = [
            sid
            for sid in sessions
            if _session_in_scope(sid, base_session_id=base_session_id, active=active)
        ]
        if active and active not in scoped:
            scoped.insert(0, active)
    else:
        scoped = list(sessions)

    deduped: List[str] = []
    seen = set()
    for sid in scoped:
        if sid in seen:
            continue
        seen.add(sid)
        deduped.append(sid)

    limit = _int_attr(client, "session_list_limit", _DEFAULT_SESSION_LIST_LIMIT)
    if len(deduped) <= limit:
        return deduped, 0, should_scope

    shown = deduped[:limit]
    if active and active in deduped and active not in shown and shown:
        shown[-1] = active
    return shown, len(deduped) - len(shown), should_scope


async def _expire_active_session_before_new(
    client: "AutomationIPCClient", target_session_id: str
) -> Optional[str]:
    active = _string_attr(client, "active_session_id")
    target = (target_session_id or "").strip()
    if not active or active == target:
        return None
    expire = getattr(client, "expire_session", None)
    if not callable(expire) or not inspect.iscoroutinefunction(expire):
        return None
    try:
        await expire(active, reason="manual_new")
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "failed to expire active session before feishu /new (session_id=%s): %s",
            active,
            exc,
        )
        return str(exc) or type(exc).__name__
    return None


def _format_token_usage(u: Dict[str, Any]) -> str:
    """将 token 用量格式化为简短文本（适合飞书消息）。"""
    cost_str = ""
    if u.get("cost_yuan") is not None:
        try:
            cost_str = f"，约 ¥{float(u['cost_yuan']):.4f}"
        except (TypeError, ValueError):
            pass
    lines = [
        f"调用次数: {u.get('call_count', 0)}",
        f"输入 token: {u.get('prompt_tokens', 0):,}",
        f"输出 token: {u.get('completion_tokens', 0):,}",
        f"合计 token: {u.get('total_tokens', 0):,}{cost_str}",
    ]
    hit = int(u.get("prompt_cache_hit_tokens") or 0)
    miss = int(u.get("prompt_cache_miss_tokens") or 0)
    if hit > 0 or miss > 0:
        lines.append(f"输入缓存命中 token: {hit:,}")
        lines.append(f"输入缓存未命中 token: {miss:,}")
    ctx_max = u.get("context_window_max_tokens")
    ctx_cur = u.get("context_window_current_tokens")
    ctx_rem = u.get("context_window_remaining_tokens")
    if (
        isinstance(ctx_max, int)
        and ctx_max > 0
        and isinstance(ctx_cur, int)
        and isinstance(ctx_rem, int)
    ):
        lines.append(
            f"上下文窗口: 当前 {ctx_cur:,} / 最大 {ctx_max:,}，剩余 {ctx_rem:,} token"
        )
    return "\n".join(lines)


def _goal_help_text() -> str:
    return """Goal 指令（Agent 会话内工作目标）：
/goal                列出当前活跃目标（/goal list 相同）
/goal <instruction>  创建目标并开始执行（例：/goal 重构 auth 模块并补测试）
/goal help           显示此帮助

与用户待办 add_task 不同：goal 是 Agent 当前会话的工作计划。"""


def _format_goal_create_result(res: Dict[str, Any]) -> str:
    goal = res.get("goal") if isinstance(res.get("goal"), dict) else {}
    gid = str(goal.get("id") or "—")
    title = str(goal.get("title") or "—")
    lines = [f"已创建目标 {gid}", f"标题: {title}"]
    if res.get("autostart_queued"):
        lines.append("Agent 已开始执行此目标。")
    return "\n".join(lines)


def _format_goal_list_result(res: Dict[str, Any]) -> str:
    if not res.get("session_loaded", True):
        return "当前会话尚未加载，请先发送任意消息或执行 /goal <instruction>。"
    goals_raw = res.get("goals")
    goals = list(goals_raw) if isinstance(goals_raw, list) else []
    if not goals:
        return "当前没有活跃的 Agent 目标。"
    lines = ["当前 Agent 目标："]
    for g in goals:
        if not isinstance(g, dict):
            continue
        gid = str(g.get("id") or "—")
        title = str(g.get("title") or "—")
        status = str(g.get("status") or "active")
        lines.append(f"- {gid} [{status}] {title}")
        steps = g.get("steps") or []
        if isinstance(steps, list):
            for step in steps[:5]:
                if isinstance(step, dict):
                    lines.append(
                        f"    · [{step.get('status', '?')}] {step.get('description', '')}"
                    )
    return "\n".join(lines)


def _skill_help_text() -> str:
    return """技能：
/skill 或 /skill list  列出当前工作区可用技能
/skill <name>          强制加载技能（等同 load_skill）"""


def _schedule_help_text() -> str:
    return """日程与定时：
/schedule            列出当前会话的定时唤醒，以及全部定时任务
/schedule wakes      只看 schedule_wake（/wake 相同）
/schedule jobs       只看定时任务（/jobs、/cron 相同）
/schedule help       显示此帮助

定时唤醒属于当前会话；定时任务是 daemon 上的周期/定点任务。"""


def _help_text() -> str:
    return """可用指令：
/clear - 清空对话历史
/goal - 列出当前 Agent 工作目标（/goal list 相同）
/goal <instruction> - 创建目标并开始执行
/interrupt 或 /cancel 或 /stop - 中断当前正在执行的内核任务（等同 CLI 中 Ctrl+C 正在处理时）
/retry 或 /continue - 暂停之后让模型从中断处接着做（/stop、重启 daemon 或资源就绪后）
/status - 会话、模型、审批模式，以及是否仍在执行
/context - 当前上下文占用了多少窗口
/tasks - 列出待办（/tasks all|completed|overdue）
/compact [N] - 主动折叠上下文为摘要（/compress 仍可用；可选 N 指定保留最近几轮）
/usage 或 /stats - 本会话 token 用量
/model 或 /model list - 列出可用 LLM（★ 为当前主对话）
/model <备注名或配置名> - 切换主对话模型（与配置里 label 一致即可，可含空格）
/model add <name> --base-url … --model … [--switch] - 运行时注册新 provider（/model add help 看选项）
/model reload - 让 daemon 重新读取磁盘上的模型目录
/session - 显示当前会话
/session list - 列出已加载会话
/session switch <id> - 切换到指定会话
/session new [id] - 创建并切换到新会话
/session delete <id> - 删除会话记录
/thread - 列出当前身份的 Thread（/thread switch <id> | /thread new [title] | /thread follow | /thread delete <id>）
/bind <6位绑定码> - 在飞书私聊中绑定 CLI 签发的 Principal 身份
/new [id] - 快速新开对话（等价 /thread new [title]）
/schedule - 列出当前会话定时唤醒和全部定时任务
/wake - 只列出当前会话的 schedule_wake
/jobs 或 /cron - 只列出定时任务
/remote-use <login> [path] [--profile dev] - 将当前会话切换到远程工作区模式
/remote-status - 查看当前会话远程工作区状态
/remote-release 或 /cloud-use - 释放远程工作区，恢复云端工作区
/mcp 或 /mcp list - 列出已声明的 MCP（location / attach_on / 是否已挂）
/mcp attach <name> - 将配置中的 MCP 挂到当前会话
/mcp detach <name> - 从当前会话卸下 MCP
/mcp reload <name> - 重新加载 MCP
/skill 或 /skill list - 列出当前工作区可用技能（远程模式下列远程）
/skill <name> - 强制加载技能（等同 load_skill）
/ask - 越界动作改回等待人工批准，并关闭 yolo
/auto - 越界动作交给 deepseek_flash 审查，并关闭 yolo
/yolo on|off|status - 跳过审批直接执行（/dangerously 仍可用，仅授权用户）
/mode ask|auto|yolo|status - 查看或切换上面三种审批模式
/help - 显示此帮助"""


def _format_permission_mode(status: Dict[str, Any]) -> str:
    effective = str(status.get("effective_mode") or "")
    reviewer = str(status.get("approvals_reviewer") or "user")
    sid = str(status.get("session_id") or "")
    labels = {
        "ask": "ask：越界动作等待人工批准",
        "auto": "auto：越界动作由 deepseek_flash 审查",
        "yolo": "yolo：跳过审批，直接执行",
    }
    line = labels.get(effective, f"审批者 {reviewer}")
    if status.get("dangerous_mode_enabled") and effective != "yolo":
        line += "（yolo 仍开启，会盖过审查）"
    return f"当前审批模式: {line}\n会话: {sid}"


async def _handle_permission_mode_command(
    client: "AutomationIPCClient",
    cmd_lower: str,
    parts: List[str],
) -> Tuple[bool, str]:
    """/ask、/auto、/yolo、/mode。yolo 与旧的 /dangerously 是同一开关。"""
    if cmd_lower == "ask":
        target = "ask"
    elif cmd_lower == "auto":
        target = "auto"
    elif cmd_lower in ("yolo", "dangerously", "danger", "dangerous"):
        action = (
            parts[1].strip().lower()
            if len(parts) > 1
            else "on" if cmd_lower == "yolo" else "status"
        )
        if action not in {"on", "off", "status"}:
            return True, "用法: /yolo on|off|status"
        target = (
            "status" if action == "status" else ("yolo" if action == "on" else "ask")
        )
        if action == "off":
            target = "keep-reviewer"
    elif cmd_lower == "mode":
        action = parts[1].strip().lower() if len(parts) > 1 else "status"
        if action not in {"ask", "auto", "yolo", "status"}:
            return True, "用法: /mode ask|auto|yolo|status"
        target = action
    else:
        return True, "用法: /mode ask|auto|yolo|status"

    if target == "status":
        try:
            status = await client.get_review_mode()
        except Exception as exc:
            return True, f"读取审批模式失败: {exc}"
        return True, _format_permission_mode(status or {})

    wants_yolo = target == "yolo"
    disable_yolo = target in {"ask", "auto", "keep-reviewer"}
    if (wants_yolo or disable_yolo) and target != "keep-reviewer":
        if wants_yolo and not _can_toggle_dangerous_mode(client):
            return True, "没有权限开启 yolo。越界动作仍按当前审查模式处理。"
    if wants_yolo or (disable_yolo and _can_toggle_dangerous_mode(client)):
        try:
            await client.set_dangerous_mode(enabled=wants_yolo)
        except Exception as exc:
            return True, f"切换 yolo 失败: {exc}"
    elif disable_yolo:
        # 不能关 yolo 时仍允许改审查者，但要告诉用户 yolo 仍会盖过它。
        pass

    if target == "keep-reviewer":
        try:
            status = await client.get_review_mode()
        except Exception as exc:
            return True, f"读取审批模式失败: {exc}"
        return True, "已关闭 yolo。\n" + _format_permission_mode(status or {})

    reviewer = "auto_review" if target == "auto" else "user"
    if target == "yolo":
        try:
            status = await client.get_review_mode()
        except Exception as exc:
            return True, f"读取审批模式失败: {exc}"
        return True, _format_permission_mode(status or {})
    try:
        status = await client.set_review_mode(mode=reviewer)
    except Exception as exc:
        return True, f"切换审批模式失败: {exc}"
    return True, _format_permission_mode(status or {})


def _can_toggle_dangerous_mode(client: Any) -> bool:
    if getattr(client, "allow_dangerous_toggle", False) is True:
        return True
    if _string_attr(client, "_auth_role") == "admin":
        return True
    cfg = get_config().feishu

    # 统一用户名检查（dashboard / 未来多端共用）
    username = _string_attr(client, "username")
    if username:
        allow_usernames = {
            str(v).strip()
            for v in getattr(cfg, "dangerous_mode_allowed_usernames", []) or []
            if str(v).strip()
        }
        if username in allow_usernames:
            return True

    # 飞书特有 ID 检查（向后兼容，未来统一用户名后废弃）
    allow_open_ids = {
        str(v).strip()
        for v in getattr(cfg, "dangerous_mode_allowed_open_ids", []) or []
        if str(v).strip()
    }
    allow_user_ids = {
        str(v).strip()
        for v in getattr(cfg, "dangerous_mode_allowed_user_ids", []) or []
        if str(v).strip()
    }
    open_id = _string_attr(client, "feishu_open_id")
    user_id = _string_attr(client, "feishu_user_id")
    if open_id and open_id in allow_open_ids:
        return True
    if user_id and user_id in allow_user_ids:
        return True
    return False


def _parse_ttl_seconds(value: str) -> Optional[int]:
    raw = (value or "").strip().lower()
    if not raw:
        return None
    unit = raw[-1]
    number = raw[:-1] if unit in {"s", "m", "h"} else raw
    try:
        n = int(number)
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    if unit == "h":
        return n * 3600
    if unit == "m":
        return n * 60
    return n


def _parse_remote_use_args(
    cmd_text: str,
) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
    try:
        tokens = shlex.split(cmd_text)
    except ValueError as exc:
        return None, f"解析失败: {exc}"
    if len(tokens) < 2:
        return (
            None,
            "用法: /remote-use <login> [path] [--profile strict|dev|host-user|host-admin] [--ttl 30m]",
        )
    login = tokens[1].strip()
    path = "~"
    profile = "dev"
    ttl_seconds: Optional[int] = None
    i = 2
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--profile":
            if i + 1 >= len(tokens):
                return None, "缺少 --profile 的值"
            profile = tokens[i + 1].strip()
            i += 2
            continue
        if tok.startswith("--profile="):
            profile = tok.split("=", 1)[1].strip()
            i += 1
            continue
        if tok == "--ttl":
            if i + 1 >= len(tokens):
                return None, "缺少 --ttl 的值"
            ttl_seconds = _parse_ttl_seconds(tokens[i + 1])
            if ttl_seconds is None:
                return None, "ttl 格式应为正整数秒，或 30m / 2h"
            i += 2
            continue
        if tok.startswith("--ttl="):
            ttl_seconds = _parse_ttl_seconds(tok.split("=", 1)[1])
            if ttl_seconds is None:
                return None, "ttl 格式应为正整数秒，或 30m / 2h"
            i += 1
            continue
        if tok.startswith("--"):
            return None, f"未知参数: {tok}"
        path = tok
        i += 1
    if profile not in {"strict", "dev", "host-user", "host-admin"}:
        return None, "profile 必须是 strict、dev、host-user 或 host-admin"
    return {
        "login": login,
        "path": path,
        "profile": profile,
        "ttl_seconds": ttl_seconds,
    }, None


def _format_remote_state(state: Dict[str, Any]) -> str:
    if not state:
        return "远程工作区未启用。"
    path = state.get("resolved_path") or state.get("requested_path") or "—"
    mount = state.get("workspace_mount") or "/workspace"
    login = state.get("login") or "—"
    profile = state.get("profile") or "—"
    online = state.get("worker_online")
    worker_line = ""
    if online is False:
        worker_line = (
            "worker: 离线（绑定已保留；请在远端启动 macchiato-remote，"
            "或 /remote-release 回到云端）\n"
        )
    elif online is True:
        worker_line = "worker: 在线\n"
    headline = str(state.get("frontend_message") or "").strip()
    title = headline or "远程工作区已启用"
    return (
        f"{title}\n"
        f"登录: {login}\n"
        f"权限档位: {profile}\n"
        f"工作区: {mount} -> {path}\n"
        f"{worker_line}"
        "提示: 已写入对话历史的 [工作区切换] 通知；Available Skills 索引来自远程工作区。"
    )


def _format_compress_result(res: Dict[str, Any]) -> str:
    """把 ``/compress`` 返回的结构化结果格式化为飞书可读纯文本。"""
    if not res.get("session_loaded", True):
        return (
            "上下文压缩：当前会话尚未在 daemon 内驻留，无法压缩。\n"
            "请先发送任意消息触发加载，再执行 /compact。"
        )

    before = int(res.get("messages_before", 0) or 0)
    after = int(res.get("messages_after", 0) or 0)
    kept = int(res.get("kept", after) or after)
    cur = int(res.get("current_tokens", 0) or 0)
    th = int(res.get("threshold_tokens", 0) or 0)
    chars = int(res.get("summary_chars", 0) or 0)
    rounds = int(res.get("compression_round", 0) or 0)
    model = str(res.get("model") or "—")
    status = "已压缩" if res.get("compressed") else "未触发压缩（消息数不足以折叠）"

    return (
        "上下文压缩\n"
        f"状态: {status}\n"
        f"消息数: {before} → {after}（保留 {kept} 条）\n"
        f"摘要长度: {chars} 字符\n"
        f"触发时上下文: {cur:,} token  /  阈值 {th:,} token\n"
        f"当前模型: {model}\n"
        f"累计压缩轮次: {rounds}"
    )


def _short_when(value: Any) -> str:
    text = str(value or "").strip().replace("T", " ")
    if len(text) >= 16:
        return text[:16]
    return text


def _format_eta(seconds: Any) -> str:
    try:
        sec = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        return ""
    if sec < 60:
        return f"{sec} 秒后"
    if sec < 3600:
        return f"{sec // 60} 分钟后"
    if sec < 86400:
        hours, minutes = divmod(sec // 60, 60)
        if minutes:
            return f"{hours} 小时 {minutes} 分钟后"
        return f"{hours} 小时后"
    days, hours = divmod(sec // 3600, 24)
    if hours:
        return f"{days} 天 {hours} 小时后"
    return f"{days} 天后"


def _format_wake_lines(res: Dict[str, Any]) -> List[str]:
    wakes_raw = res.get("wakes")
    wakes = (
        [w for w in wakes_raw if isinstance(w, dict)]
        if isinstance(wakes_raw, list)
        else []
    )
    if not wakes:
        return ["当前会话没有待触发的定时唤醒。"]
    lines = [f"当前会话定时唤醒（{len(wakes)}）："]
    for wake in wakes:
        when = _short_when(wake.get("fire_at_iso") or wake.get("fire_at"))
        eta = _format_eta(wake.get("seconds_until"))
        when_bits = "  ".join(bit for bit in (when, eta) if bit)
        label = str(wake.get("label") or "").strip()
        if label == "goal-check":
            label = "系统续跑"
        title = str(wake.get("wake_id") or "—")
        if label:
            title = f"{title}  [{label}]"
        lines.append(f"- {title}" + (f"  {when_bits}" if when_bits else ""))
        message = " ".join(str(wake.get("message") or "").split())
        if len(message) > 80:
            message = message[:77] + "…"
        if message:
            lines.append(f"    {message}")
    return lines


def _format_job_lines(res: Dict[str, Any]) -> List[str]:
    jobs_raw = res.get("jobs")
    jobs = (
        [j for j in jobs_raw if isinstance(j, dict)]
        if isinstance(jobs_raw, list)
        else []
    )
    if not jobs:
        return ["没有定时任务。"]
    lines = [f"定时任务（{len(jobs)}）："]
    for job in jobs:
        name = str(job.get("job_name") or "—")
        state = "on" if job.get("enabled", True) else "off"
        schedule = str(job.get("schedule_desc") or "unknown")
        nxt = _short_when(job.get("next_run_at"))
        extra = f"  下次 {nxt}" if nxt else ""
        lines.append(f"- {name}  [{state}]  {schedule}{extra}")
        preview = str(job.get("instruction_preview") or "").strip()
        if preview:
            lines.append(f"    {preview}")
    return lines


def _schedule_view(raw: str, parts: List[str]) -> Optional[str]:
    """返回 both / wakes / jobs / help；不是日程命令时返回 None。

    没有前导 / 时，只接受完整的列出命令，避免把「schedule a meeting」当成指令。
    """
    if not parts:
        return None
    cmd = parts[0].lower()
    rest = parts[1:]
    slashed = raw.startswith("/")
    if cmd in {"wake", "wakes"}:
        if rest and (not slashed or rest[0].lower() not in {"list", "ls"}):
            return "help" if slashed else None
        return "wakes"
    if cmd in {"jobs", "cron"}:
        if rest and (not slashed or rest[0].lower() not in {"list", "ls"}):
            return "help" if slashed else None
        return "jobs"
    if cmd != "schedule":
        return None
    if not rest:
        return "both"
    sub = rest[0].lower()
    if sub in {"list", "ls"}:
        return "both"
    if sub in {"wakes", "wake"}:
        return "wakes"
    if sub in {"jobs", "job", "cron"}:
        return "jobs"
    if sub in {"help", "-h", "?"}:
        return "help"
    return "help" if slashed else None


async def _render_schedule(client: Any, view: str) -> str:
    if view == "help":
        return _schedule_help_text()
    errors: List[str] = []
    sections: List[str] = []
    if view in {"both", "wakes"}:
        try:
            wakes = await client.list_scheduled_wakes()
        except Exception as exc:
            errors.append(f"读取定时唤醒失败: {exc}")
        else:
            sections.extend(
                _format_wake_lines(wakes if isinstance(wakes, dict) else {})
            )
    if view in {"both", "jobs"}:
        try:
            jobs = await client.list_scheduled_jobs()
        except Exception as exc:
            errors.append(f"读取定时任务失败: {exc}")
        else:
            sections.extend(_format_job_lines(jobs if isinstance(jobs, dict) else {}))
    if errors:
        sections.extend(errors)
    return "\n".join(sections) or "没有可显示的日程。"


def _simple_command(raw: str, parts: List[str], names: set[str]) -> Optional[str]:
    """精确命令返回 run；带 / 但参数不对返回 help；普通句子返回 None。"""
    if not parts or parts[0].lower() not in names:
        return None
    if len(parts) == 1:
        return "run"
    if not raw.startswith("/"):
        return None
    return "help"


def _tasks_query(raw: str, parts: List[str]) -> Optional[str]:
    if not parts or parts[0].lower() not in {"tasks", "todos", "todo"}:
        return None
    if len(parts) == 1:
        return "todo"
    sub = parts[1].lower()
    aliases = {
        "list": "todo",
        "ls": "todo",
        "todo": "todo",
        "done": "completed",
        "all": "all",
        "completed": "completed",
        "overdue": "overdue",
        "help": "help",
        "-h": "help",
        "?": "help",
    }
    if sub in aliases:
        return aliases[sub]
    return "help" if raw.startswith("/") else None


def _tasks_help_text() -> str:
    return """待办：
/tasks                 列出未完成待办
/tasks all             全部（不含已取消）
/tasks completed       已完成
/tasks overdue         已过期

这是用户待办，不是 /goal 的 Agent 工作目标。"""


def _active_model_label(models: Any) -> str:
    rows = models if isinstance(models, list) else []
    for row in rows:
        if isinstance(row, dict) and row.get("is_active"):
            label = row.get("label")
            if label not in (None, ""):
                return str(label).strip()
            return str(row.get("name") or "—")
    return "—"


def _context_line(usage: Dict[str, Any]) -> str:
    max_tokens = usage.get("context_window_max_tokens")
    current = usage.get("context_window_current_tokens")
    remaining = usage.get("context_window_remaining_tokens")
    if not (
        isinstance(max_tokens, int)
        and max_tokens > 0
        and isinstance(current, int)
        and isinstance(remaining, int)
    ):
        return ""
    percent = min(100, round(100 * current / max_tokens))
    return f"上下文: {current:,} / {max_tokens:,}（{percent}%），剩余 {remaining:,}"


async def _render_status(client: Any) -> str:
    sid = str(getattr(client, "active_session_id", "") or "—")
    lines = [f"会话: {sid}"]
    try:
        lines.append(f"模型: {_active_model_label(await client.list_models())}")
    except Exception as exc:
        lines.append(f"模型: 读取失败 ({exc})")
    try:
        review = await client.get_review_mode()
        lines.append(
            _format_permission_mode(review if isinstance(review, dict) else {})
        )
    except Exception as exc:
        lines.append(f"审批: 读取失败 ({exc})")
    usage: Dict[str, Any] = {}
    try:
        raw_usage = await client.get_token_usage()
        if isinstance(raw_usage, dict):
            usage = raw_usage
    except Exception as exc:
        lines.append(f"用量: 读取失败 ({exc})")
    else:
        calls = usage.get("call_count", 0)
        total = usage.get("total_tokens", 0)
        cost = ""
        if usage.get("cost_yuan") is not None:
            try:
                cost = f"，约 ¥{float(usage['cost_yuan']):.4f}"
            except (TypeError, ValueError):
                cost = ""
        lines.append(f"用量: {calls} 次调用，合计 {total} token{cost}")
        ctx = _context_line(usage)
        if ctx:
            lines.append(ctx)
    try:
        turns = await client.get_turn_count()
        lines.append(f"轮次: {int(turns)}")
    except Exception:
        pass
    try:
        queue = await client.terminal_queue()
        inflight = queue.get("inflight_sessions") if isinstance(queue, dict) else {}
        running = session_is_inflight(inflight, sid)
        lines.append("执行: 进行中，/stop 可中断" if running else "执行: 空闲")
    except Exception as exc:
        lines.append(f"执行: 读取失败 ({exc})")
    try:
        remote = await client.remote_workspace_status()
        state = remote.get("state") if isinstance(remote, dict) else None
        if isinstance(state, dict) and (
            state.get("login")
            or state.get("resolved_path")
            or state.get("requested_path")
        ):
            login = state.get("login") or "—"
            path = state.get("resolved_path") or state.get("requested_path") or "—"
            lines.append(f"远程: {login} {path}")
        else:
            lines.append("远程: 未启用")
    except Exception:
        pass
    return "\n".join(lines)


async def _render_context(client: Any) -> str:
    try:
        raw_usage = await client.get_token_usage()
    except Exception as exc:
        return f"读取上下文失败: {exc}"
    usage = raw_usage if isinstance(raw_usage, dict) else {}
    ctx = _context_line(usage)
    if not ctx:
        return "当前会话还没有上下文窗口数据。先发送一条消息，或换一个声明了窗口大小的模型。"
    lines = [ctx]
    last_prompt = usage.get("context_window_last_prompt_tokens")
    if isinstance(last_prompt, int) and last_prompt > 0:
        lines.append(f"上一轮实际输入: {last_prompt:,} token")
    sid = str(getattr(client, "active_session_id", "") or "").strip()
    if sid:
        try:
            detail = await client.terminal_inspect(sid)
        except Exception:
            detail = None
        if isinstance(detail, dict) and detail.get("context_message_count") is not None:
            lines.append(f"上下文消息: {detail.get('context_message_count')} 条")
    max_tokens = usage.get("context_window_max_tokens")
    current = usage.get("context_window_current_tokens")
    if (
        isinstance(max_tokens, int)
        and max_tokens > 0
        and isinstance(current, int)
        and current / max_tokens >= 0.8
    ):
        lines.append("窗口已经比较满，可以用 /compact 折叠。")
    return "\n".join(lines)


def _format_task_lines(res: Dict[str, Any]) -> str:
    tasks_raw = res.get("tasks")
    tasks = (
        [t for t in tasks_raw if isinstance(t, dict)]
        if isinstance(tasks_raw, list)
        else []
    )
    query = str(res.get("query_type") or "todo")
    labels = {
        "todo": "待办",
        "all": "全部任务",
        "completed": "已完成",
        "overdue": "已过期",
    }
    title = labels.get(query, "任务")
    if not tasks:
        return f"没有{title}。"
    lines = [f"{title}（{len(tasks)}）："]
    for task in tasks[:30]:
        name = str(task.get("title") or "—")
        priority = str(task.get("priority") or "")
        status = str(task.get("status") or "")
        due = str(task.get("due_date") or "").strip()
        bits = [bit for bit in (priority, status, due) if bit]
        suffix = f"  [{' · '.join(bits)}]" if bits else ""
        mark = "过期 " if task.get("overdue") and query != "overdue" else ""
        lines.append(f"- {mark}{name}{suffix}")
    if len(tasks) > 30:
        lines.append(f"... 还有 {len(tasks) - 30} 条")
    return "\n".join(lines)


async def _render_tasks(client: Any, query: str) -> str:
    if query == "help":
        return _tasks_help_text()
    try:
        res = await client.list_user_tasks(query_type=query)
    except Exception as exc:
        return f"列出待办失败: {exc}"
    return _format_task_lines(res if isinstance(res, dict) else {})


CONTINUE_AFTER_PAUSE_TEXT = (
    "刚才的工作被暂停了，可能是手动 /stop、daemon 重启，或在等资源。"
    "请从中断的地方继续，不要重头开始，也不要重复已经完成的部分。"
)


def session_is_inflight(inflight: Any, sid: str) -> bool:
    """裸 thread id 和 thread:{owner}:{id} 都算当前会话还在跑。"""
    if not sid or not isinstance(inflight, dict):
        return False
    if int(inflight.get(sid, 0) or 0) > 0:
        return True
    suffix = f":{sid}"
    return any(
        str(key).endswith(suffix) and int(count or 0) > 0
        for key, count in inflight.items()
    )


async def _session_is_running(client: Any) -> bool:
    sid = str(getattr(client, "active_session_id", "") or "").strip()
    if not sid:
        return False
    try:
        queue = await client.terminal_queue()
    except Exception:
        return False
    inflight = queue.get("inflight_sessions") if isinstance(queue, dict) else {}
    return session_is_inflight(inflight, sid)


async def prepare_resume_input(client: Any, text: str) -> Tuple[str, Optional[str]]:
    """把续跑命令转成聊天输入，由前端原有 hooks / 附件交付链路执行。"""
    raw = text.strip()
    parts = raw.removeprefix("/").split()
    if _simple_command(raw, parts, {"retry", "continue"}) != "run":
        return text, None
    if await _session_is_running(client):
        return text, "当前会话还在执行。先 /stop，再 /retry。"
    return CONTINUE_AFTER_PAUSE_TEXT, None


async def try_handle_slash_command(
    client: "AutomationIPCClient",
    text: str,
) -> Tuple[bool, Optional[str]]:
    """
    尝试处理斜杠指令。

    Args:
        client: 已 switch_session 到目标会话的 IPC 客户端
        text: 用户输入文本

    Returns:
        (handled, reply_text)
        - handled=True 时 reply_text 为返回给飞书的消息
        - handled=False 时 reply_text 为 None，调用方应继续走 send_message
    """
    raw = (text or "").strip()
    if not raw:
        return False, None

    # 支持 / 前缀或直接命令（与 CLI 对齐）
    cmd_text = raw[1:].strip() if raw.startswith("/") else raw
    if not cmd_text:
        return False, None

    parts = cmd_text.split()
    cmd_lower = parts[0].lower()

    if cmd_lower == "bind":
        if len(parts) != 2 or not parts[1].isdigit() or len(parts[1]) != 6:
            return True, "用法: /bind <6位绑定码>"
        try:
            await client.thread_redeem_feishu(
                parts[1],
                external_id=str(getattr(client, "feishu_open_id", "") or ""),
            )
        except Exception as exc:
            return True, f"飞书绑定失败: {exc}"
        return True, "飞书绑定成功。现在可以继续发送普通消息。"

    if cmd_lower == "thread":
        sub_t = parts[1].lower() if len(parts) > 1 else "list"
        try:
            if sub_t in ("list", "ls"):
                payload = await client.thread_list()
                threads = (
                    (payload or {}).get("threads", [])
                    if isinstance(payload, dict)
                    else []
                )
                if not threads:
                    return True, "当前没有 Thread。"
                lines = ["当前身份的 Thread："]
                for item in threads:
                    mark = "★" if item.get("current") else " "
                    tid = str(item.get("thread_id") or "")
                    title = str(item.get("title") or "").strip()
                    lines.append(f"  {mark} {tid}" + (f"  {title}" if title else ""))
                return True, "\n".join(lines)
            if sub_t == "switch":
                if len(parts) < 3 or not parts[2].strip():
                    return True, "用法: /thread switch <id>"
                target_t = parts[2].strip()
                await client.thread_switch(target_t)
                client.active_session_id = target_t
                return True, f"已切换到 Thread: {target_t}"
            if sub_t == "new":
                title_t = " ".join(parts[2:]).strip() if len(parts) > 2 else None
                created_t = await client.thread_new(title_t or None)
                tid = str((created_t or {}).get("thread_id") or "")
                if tid:
                    client.active_session_id = tid
                return True, f"已创建并切换到新 Thread: {tid}"
            if sub_t == "follow":
                followed = await client.thread_follow()
                tid = (
                    str(followed.get("thread_id") or "").strip()
                    if isinstance(followed, dict)
                    else str(followed or "").strip()
                )
                if not tid:
                    return True, "当前没有可跟随的 Thread。"
                client.active_session_id = tid
                return True, f"已跟随 Principal 最近使用的 Thread: {tid}"
            if sub_t in ("delete", "archive"):
                if len(parts) < 3 or not parts[2].strip():
                    return True, "用法: /thread delete <id>"
                target_t = parts[2].strip()
                res_del = await client.thread_delete(target_t)
                ok = bool((res_del or {}).get("deleted", False))
                if ok:
                    return True, f"已归档 Thread: {target_t}"
                return True, f"无法归档 Thread: {target_t}（可能是当前活跃 Thread 或不存在）"
        except Exception as exc:
            return True, f"Thread 命令失败: {exc}"
        return (
            True,
            "用法: /thread | /thread list | /thread switch <id> | /thread new [title] | /thread follow | /thread delete <id>",
        )

    # /clear
    if cmd_lower == "clear":
        await client.clear_context()
        return True, "对话历史已清空。"

    # /interrupt | /cancel | /stop — 对齐 CLI 在处理中按 Ctrl+C：取消内核 inflight，不销毁会话
    if cmd_lower in ("interrupt", "cancel", "stop"):
        sid = str(getattr(client, "active_session_id", "") or "").strip()
        if not sid:
            return True, "无法解析当前会话 ID，请先发一条普通消息再试。"
        try:
            cancelled = await client.terminal_cancel(sid)
        except Exception as exc:
            return True, f"中断失败: {exc}"
        if cancelled:
            return (
                True,
                "已中断当前会话。",
            )
        return (
            True,
            "No active chat session.",
        )

    # /compact [N]（/compress 仍可用）
    if cmd_lower in ("compact", "compress"):
        keep_arg: Optional[int] = None
        if len(parts) >= 2:
            try:
                keep_arg = max(1, int(parts[1]))
            except (TypeError, ValueError):
                return True, "用法: /compact [N]   N 为保留最近几轮（正整数）"
        try:
            res = await client.compress_context(keep_arg)
        except Exception as exc:
            return True, f"压缩失败: {exc}"
        return True, _format_compress_result(res or {})

    if cmd_lower in (
        "mode",
        "ask",
        "auto",
        "yolo",
        "dangerously",
        "danger",
        "dangerous",
    ):
        return await _handle_permission_mode_command(client, cmd_lower, parts)

    # /goal — 直接创建 Agent 工作目标
    if cmd_lower == "goal" or (parts and parts[0].lower() == "goal"):
        sub = cmd_text.split(maxsplit=1)[1].strip() if len(parts) > 1 else ""
        sub_l = sub.lower()
        if sub_l in ("help", "-h", "?"):
            return True, _goal_help_text()
        if not sub or sub_l in ("list", "ls"):
            try:
                res = await client.list_goals()
            except Exception as exc:
                return True, f"列出目标失败: {exc}"
            return True, _format_goal_list_result(res or {})
        raw_chat = getattr(client, "feishu_chat_id", "")
        chat_id = raw_chat.strip() if isinstance(raw_chat, str) else ""
        try:
            res = await client.create_goal(
                sub,
                autostart=True,
                feishu_chat_id=chat_id or None,
            )
        except Exception as exc:
            return True, f"创建目标失败: {exc}"
        return True, _format_goal_create_result(res or {})

    # /help
    if cmd_lower == "help":
        return True, _help_text()

    # /usage, /stats, /tokens
    if cmd_lower in ("usage", "stats", "tokens"):
        u = await client.get_token_usage()
        if not isinstance(u, dict):
            u = {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "call_count": 0,
            }
        return True, "本会话 Token 用量：\n" + _format_token_usage(u)

    if cmd_lower in ("remote-status", "remote status"):
        try:
            res = await client.remote_workspace_status()
        except Exception as exc:
            return True, f"远程工作区状态读取失败: {exc}"
        state = res.get("state") if isinstance(res, dict) else None
        return True, _format_remote_state(state if isinstance(state, dict) else {})

    if cmd_lower in ("remote-release", "cloud-use", "remote release"):
        try:
            res = await client.remote_workspace_release()
        except Exception as exc:
            return True, f"释放远程工作区失败: {exc}"
        released = bool(res.get("released")) if isinstance(res, dict) else False
        if released:
            note = ""
            if isinstance(res, dict):
                note = str(res.get("frontend_message") or "").strip()
            return True, note or "macchiatoBot 已将工作区切换回 daemon。"
        return True, "当前会话未启用远程工作区。"

    if cmd_lower == "mcp" or cmd_lower.startswith("mcp "):
        parts = cmd_text.split()
        # cmd_text is without leading slash; first token may be "mcp"
        tokens = parts[1:] if parts and parts[0].lower() == "mcp" else parts
        sub = (tokens[0].lower() if tokens else "list").strip()
        name = " ".join(tokens[1:]).strip() if len(tokens) > 1 else ""
        try:
            if sub in ("list", "ls", ""):
                res = await client.mcp_list()
                servers = res.get("servers") if isinstance(res, dict) else None
                if not servers:
                    return True, "未配置任何 MCP server（或 mcp.enabled=false）。"
                lines = ["MCP servers:"]
                for s in servers:
                    if not isinstance(s, dict):
                        continue
                    mark = "ON" if s.get("attached") else "off"
                    lines.append(
                        f"- {s.get('name')} [{mark}] location={s.get('location')} "
                        f"attach_on={s.get('attach_on')} tools={s.get('tool_count', 0)}"
                    )
                    if s.get("error"):
                        lines.append(f"    error: {s.get('error')}")
                return True, "\n".join(lines)
            if sub == "attach":
                if not name:
                    return True, "用法: /mcp attach <server_name>"
                res = await client.mcp_attach(server_name=name)
                if res.get("ok"):
                    tools = res.get("attached_tools") or []
                    return True, f"已挂载 {name}，工具数 {len(tools)}。"
                return True, f"挂载失败: {res.get('error') or 'unknown'}"
            if sub == "detach":
                if not name:
                    return True, "用法: /mcp detach <server_name>"
                res = await client.mcp_detach(server_name=name)
                if res.get("ok"):
                    return True, f"已卸载 {name}。"
                return True, f"卸载失败: {res.get('error') or 'unknown'}"
            if sub == "reload":
                if not name:
                    return True, "用法: /mcp reload <server_name>"
                res = await client.mcp_reload(server_name=name)
                if res.get("ok"):
                    tools = res.get("attached_tools") or []
                    return True, f"已重载 {name}，工具数 {len(tools)}。"
                return True, f"重载失败: {res.get('error') or 'unknown'}"
            return True, "用法: /mcp list|attach|detach|reload"
        except Exception as exc:
            return True, f"MCP 命令失败: {exc}"

    if cmd_lower == "skill" or cmd_lower.startswith("skill "):
        name = cmd_text.split(maxsplit=1)[1].strip() if len(parts) > 1 else ""
        name_l = name.lower()
        if name_l in ("help", "-h", "?"):
            return True, _skill_help_text()
        if not name or name_l in ("list", "ls"):
            try:
                res = await client.list_skills()
            except Exception as exc:
                return True, f"列出技能失败: {exc}"
            if not isinstance(res, dict) or not res.get("ok"):
                return True, "列出技能失败: 无效响应"
            backend = str(res.get("backend") or "local")
            where = "远程工作区" if backend == "remote" else "本地工作区"
            index = str(res.get("index") or "").strip()
            return True, f"可用技能（{where}）：\n\n{index}"
        try:
            res = await client.load_skill(skill_name=name)
        except Exception as exc:
            return True, f"加载技能失败: {exc}"
        if not isinstance(res, dict):
            return True, "加载技能失败: 无效响应"
        if not res.get("ok"):
            err = res.get("error") or "unknown"
            msg = (res.get("message") or "").strip()
            detail = f"{err}" + (f" — {msg}" if msg else "")
            return True, f"加载技能 `{name}` 失败: {detail}"
        backend = str(res.get("backend") or "local")
        injected = bool(res.get("injected"))
        where = "远程工作区" if backend == "remote" else "本地工作区"
        suffix = "，已写入会话上下文" if injected else ""
        return True, f"已强制加载技能 `{name}`（{where}）{suffix}。"

    schedule_view = _schedule_view(raw, parts)
    if schedule_view is not None:
        return True, await _render_schedule(client, schedule_view)

    status_view = _simple_command(raw, parts, {"status"})
    if status_view == "help":
        return True, "用法: /status"
    if status_view == "run":
        return True, await _render_status(client)

    context_view = _simple_command(raw, parts, {"context"})
    if context_view == "help":
        return True, "用法: /context"
    if context_view == "run":
        return True, await _render_context(client)

    tasks_query = _tasks_query(raw, parts)
    if tasks_query is not None:
        return True, await _render_tasks(client, tasks_query)

    retry_view = _simple_command(raw, parts, {"retry", "continue"})
    if retry_view == "help":
        return (
            True,
            "用法: /retry\n暂停之后让模型从中断处继续。正在执行时请先 /stop。",
        )
    if retry_view == "run":
        _, reply = await prepare_resume_input(client, raw)
        return (True, reply) if reply else (False, None)

    if cmd_lower.startswith("remote-use"):
        parsed, err = _parse_remote_use_args(cmd_text)
        if err:
            return True, err
        assert parsed is not None
        try:
            state = await client.remote_workspace_use(**parsed)
        except Exception as exc:
            return True, f"切换远程工作区失败: {exc}"
        return True, _format_remote_state(state)

    # /model — 与 CLI 一致：list 或按 label/配置名切换（走 IPC model_list / model_switch）
    if cmd_lower == "model":
        rest = cmd_text.split(maxsplit=1)
        sub = rest[1].strip() if len(rest) > 1 else ""
        sub_tokens = sub.split()
        if sub_tokens and sub_tokens[0].lower() == "switch":
            sub = " ".join(sub_tokens[1:]).strip()
        sub_l = sub.lower()
        # /model add ... → daemon 解析并注册（目录权威在 daemon）
        if sub_tokens and sub_tokens[0].lower() == "add":
            try:
                res = await client.add_model(sub)
            except Exception as exc:
                return True, f"注册模型失败: {exc}"
            if isinstance(res, dict) and res.get("help"):
                return True, str(res["help"])
            lines = []
            for row in (res or {}).get("registered", []) or []:
                lines.append(
                    f"已注册 provider: {row.get('name')}  |  API 模型 ID: {row.get('api_model')}"
                    f"  |  {'已持久化' if row.get('persisted') else '仅内存'}"
                )
            sw = (res or {}).get("switched")
            if isinstance(sw, dict) and sw.get("name"):
                lines.append(f"已切换主对话 provider: {sw.get('name')}")
            return True, "\n".join(lines) or "未注册任何 provider。"
        # /model reload → daemon 重新读取磁盘目录
        if sub_l in ("reload", "refresh"):
            try:
                res = await client.reload_models()
            except Exception as exc:
                return True, f"重载模型目录失败: {exc}"
            res = res if isinstance(res, dict) else {}
            return True, (
                f"模型目录已重载 (generation={res.get('generation')}, total={res.get('total')})\n"
                f"新增: {res.get('added') or []}\n"
                f"移除: {res.get('removed') or []}\n"
                f"变更: {res.get('changed') or []}"
            )
        if not sub or sub_l in ("list", "ls"):
            try:
                models = await client.list_models()
            except Exception as exc:
                return True, f"列出模型失败: {exc}"
            if not models:
                return True, "当前没有可用的 LLM provider 配置。"
            # 勿用 ASCII * 作行首标记：飞书会把 * 解析成 Markdown 列表，当前行前会多出空行。
            lines = [
                "Available models ( ★ = current active model, V = vision provider ); switch: /model <model name>",
                "Example: /model Qwen3.5 Plus",
            ]
            for m in models:
                mark = "★" if m.get("is_active") else " "
                vp = "V" if m.get("is_vision_provider") else " "
                raw_label = m.get("label")
                display = (
                    str(raw_label).strip()
                    if raw_label not in (None, "")
                    else str(m.get("name") or "—")
                )
                display = " ".join(display.split())
                caps_bits = []
                if m.get("vision"):
                    caps_bits.append("vision")
                if m.get("function_calling"):
                    caps_bits.append("tools")
                cap_s = ",".join(caps_bits) if caps_bits else "—"
                lines.append(f"  {mark}{vp}  {display:<40}  {cap_s}")
            lines.append("示例: /model Kimi K2.5")
            return True, "\n".join(lines)
        try:
            info = await client.switch_model(sub)
        except Exception as exc:
            return True, f"切换模型失败: {exc}"
        if isinstance(info, dict) and info.get("name"):
            api_id = info.get("api_model") or info.get("model")
            vf = "支持视觉" if info.get("vision") else "无视觉"
            vp = info.get("vision_provider") or "—"
            return True, (
                f"已切换主对话 provider: {info.get('name')}\n"
                f"API 模型 ID: {api_id}\n{vf}  |  vision_provider={vp}"
            )
        return True, f"已请求切换: {sub}"

    # /new [id] -> /session new [id]
    if cmd_lower == "new":
        if getattr(client, "_thread_endpoint_ready", False) is True:
            title = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
            created = await client.thread_new(title)
            thread_id = str(created.get("thread_id") or "")
            client.active_session_id = thread_id
            return True, f"已创建并切换到新 Thread: {thread_id}"
        session_id = (
            parts[1].strip()
            if len(parts) > 1 and parts[1].strip()
            else _new_session_id(client)
        )
        cut_error = await _expire_active_session_before_new(client, session_id)
        if cut_error:
            return True, f"新建会话前保存当前会话记忆失败: {cut_error}"
        created = await client.switch_session(session_id, create_if_missing=True)
        if created:
            return True, f"已创建并切换到新会话: {session_id}"
        return True, f"会话已存在，已切换: {session_id}"

    # /session 系列
    if cmd_lower != "session":
        if raw.startswith("/"):
            return True, f"未知命令: /{cmd_lower}\n输入 /help 查看可用命令。"
        return False, None

    sub = parts[1].lower() if len(parts) > 1 else "show"

    if sub in ("show", "current"):
        active = getattr(client, "active_session_id", "unknown")
        return True, f"当前会话: {active}"

    if sub == "whoami":
        owner = getattr(client, "owner_id", "root")
        source = getattr(client, "source", "feishu")
        active = getattr(client, "active_session_id", "unknown")
        return True, f"user={owner} source={source} session={active}"

    if sub in ("list", "ls"):
        sessions: List[str] = await client.list_sessions()
        active = getattr(client, "active_session_id", "")
        sessions, omitted, scoped = _scoped_sessions_for_display(client, sessions)
        if not sessions:
            return True, "当前没有会话。"
        lines = ["已加载会话（当前飞书窗口）:" if scoped else "已加载会话:"]
        for sid in sessions:
            marker = " *" if sid == active else ""
            lines.append(f"  - {sid}{marker}")
        if omitted > 0:
            lines.append(f"  ... 还有 {omitted} 个会话未显示")
        return True, "\n".join(lines)

    if sub == "switch":
        if len(parts) < 3 or not parts[2].strip():
            return True, "用法: /session switch <id>"
        target = parts[2].strip()
        if getattr(client, "_thread_endpoint_ready", False) is True:
            await client.thread_switch(target)
            client.active_session_id = target
            return True, f"已切换到 Thread: {target}"
        sessions = await client.list_sessions()
        if target not in sessions:
            return (
                True,
                f"会话不存在: {target}\n可用 /session list 查看，或 /session new <id> 创建。",
            )
        await client.switch_session(target, create_if_missing=False)
        return True, f"已切换到会话: {target}"

    if sub == "new":
        if getattr(client, "_thread_endpoint_ready", False) is True:
            title = parts[2].strip() if len(parts) > 2 and parts[2].strip() else None
            created = await client.thread_new(title)
            thread_id = str(created.get("thread_id") or "")
            client.active_session_id = thread_id
            return True, f"已创建并切换到新 Thread: {thread_id}"
        session_id = (
            parts[2].strip()
            if len(parts) > 2 and parts[2].strip()
            else _new_session_id(client)
        )
        cut_error = await _expire_active_session_before_new(client, session_id)
        if cut_error:
            return True, f"新建会话前保存当前会话记忆失败: {cut_error}"
        created = await client.switch_session(session_id, create_if_missing=True)
        if created:
            return True, f"已创建并切换到新会话: {session_id}"
        return True, f"会话已存在，已切换: {session_id}"

    if sub == "delete":
        if len(parts) < 3 or not parts[2].strip():
            return True, "用法: /session delete <id>"
        target = parts[2].strip()
        ok = await client.delete_session(target)
        if ok:
            return True, f"已删除会话记录: {target}"
        return True, f"无法删除会话: {target}（可能是当前活跃会话或不存在）"

    return (
        True,
        "用法: /session | /session list | /session switch <id> | /session new [id] | /session delete <id> | /new [id]",
    )
