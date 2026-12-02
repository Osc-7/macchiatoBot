"""
BashSecurity -- 命令安全校验模块。

三层校验架构：
  Layer 1 -- 规则快速路径：受限模式白名单 + 高危 shell 运算符禁止（子 agent 允许 ``|``/``;``/``&&``/``||`` 链）
  Layer 2 -- 危险模式检测：正则匹配破坏性命令（rm -rf、sudo 等）
  Layer 3 -- 交互审批：危险命令返回 ASK_USER，须经 request_permission 人类批准后方可执行

参考：
- Claude Code bashSecurity.ts (23 条校验)
- Codex approval/sandbox 分层
- 早期命令工具的白名单与危险模式检测思路
- 更强隔离可考虑 Linux bubblewrap（见 Claude/Codex 文档），本模块仍为启发式校验
"""

from __future__ import annotations

import codecs
import re
import shlex
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional

if TYPE_CHECKING:
    from agent_core.kernel_interface.profile import CoreProfile


class SecurityAction(Enum):
    ALLOW = "allow"
    DENY = "deny"
    ASK_USER = "ask_user"


@dataclass(frozen=True)
class SecurityVerdict:
    action: SecurityAction
    reason: str = ""
    error_code: str = ""
    risk_reasons: tuple[str, ...] = ()
    path_grants: tuple[dict[str, str], ...] = ()

    @property
    def allowed(self) -> bool:
        return self.action == SecurityAction.ALLOW

    @property
    def denied(self) -> bool:
        return self.action == SecurityAction.DENY

    @property
    def needs_confirmation(self) -> bool:
        return self.action == SecurityAction.ASK_USER


_VERDICT_ALLOW = SecurityVerdict(SecurityAction.ALLOW)

# ── Layer 2: 危险命令模式（从 command_tools.py 迁移并扩展）──────

_DANGEROUS_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\brm\s+(-[^ ]*r[^ ]*|-rf|-fr|-r\s+-f)\b", re.I), "rm -rf 递归删除"),
    (re.compile(r"\brm\s+-[^ ]*f[^ ]*\s+-r\b", re.I), "rm -fr 递归删除"),
    (re.compile(r"\bchmod\s+(-R|--recursive)\b", re.I), "chmod -R 递归权限变更"),
    (re.compile(r"\bchown\s+(-R|--recursive)\b", re.I), "chown -R 递归属主变更"),
    (re.compile(r"\bdd\s+", re.I), "dd 磁盘写入"),
    (re.compile(r"\bsudo\b", re.I), "sudo 提权"),
    (re.compile(r"\bmkfs\.", re.I), "mkfs 格式化"),
    (re.compile(r">\s*/dev/(sd|hd|nvme|vd)[a-z]", re.I), "写入块设备"),
    (re.compile(r"\bformat\s+", re.I), "format 命令"),
    # 扩展：参考 Claude Code bashSecurity 的部分模式
    (re.compile(r"\bcurl\b.*\|\s*(ba)?sh\b", re.I), "curl pipe to shell"),
    (re.compile(r"\bwget\b.*\|\s*(ba)?sh\b", re.I), "wget pipe to shell"),
    (
        re.compile(r"\|\s*(?:env\s+)?(?:ba|da|k|z)?sh(?:\s|$)", re.I),
        "pipe script to shell",
    ),
    (re.compile(r">\s*/etc/", re.I), "写入 /etc/ 系统目录"),
    (re.compile(r"\bkill\s+-9\s", re.I), "kill -9 强制终止"),
    (re.compile(r"\bshutdown\b", re.I), "shutdown 关机"),
    (re.compile(r"\breboot\b", re.I), "reboot 重启"),
    (re.compile(r"\binit\s+[0-6]\b", re.I), "init 运行级别变更"),
]

# shell 运算符分类：受限模式（sub）下禁止子命令/重定向等；允许 ``|`` / ``;`` / ``&&`` / ``||``
# 链式组合，便于子 agent 串联白名单内只读命令（仍逐段校验白名单与危险模式）。
_RESTRICTED_DENIED_SHELL_OPERATORS = ("`", "$(", ">", ">>", "<")

# 禁止 shell job control 的单独 ``&``（``&&`` / ``||`` 不受此条匹配）。
_RESTRICTED_JOB_CONTROL_AMPERSAND = re.compile(r"(?<![&|])&(?!&)")

# 默认受限模式白名单（从 CommandToolsConfig.subagent_command_whitelist 迁移）
_DEFAULT_RESTRICTED_WHITELIST = frozenset(
    [
        "ls",
        "pwd",
        "cat",
        "head",
        "tail",
        "grep",
        "find",
        "echo",
        "which",
        "file",
        "stat",
        "wc",
        "date",
        "whoami",
        "id",
        "env",
        "printenv",
    ]
)

# 工作区隔离：阻止通过特殊 builtin 绕过覆盖后的 cd
_WORKSPACE_JAIL_BUILTIN_CD = re.compile(r"\bbuiltin\s+cd\b", re.I)
_WORKSPACE_JAIL_COMMAND_CD = re.compile(r"\bcommand\s+cd\b", re.I)
_WORKSPACE_WRITE_MUTATING_ALL_PATHS = frozenset(
    {"touch", "mkdir", "rmdir", "truncate", "rm", "unlink"}
)
_WORKSPACE_WRITE_MUTATING_LAST_PATH = frozenset({"mv", "cp", "install", "ln", "rsync"})
_WORKSPACE_SEGMENT_OPERATORS = frozenset({"&&", "||", ";", "|"})

# 重定向等「写」目标视为无害设备，不触发工作区外写入拒绝（对齐常见 shell 用法如 >/dev/null）
_WORKSPACE_WRITE_EXEMPT_POSIX_DEVS = frozenset(
    {
        "/dev/null",
        "/dev/stdout",
        "/dev/stderr",
    }
)

_SHELL_ESCAPE_PATTERN = re.compile(
    r"""
    \\(
        [0-7]{1,3} |
        x[0-9A-Fa-f]{2} |
        u[0-9A-Fa-f]{4} |
        U[0-9A-Fa-f]{8} |
        [abfnrtv'"\\]
    )
    """,
    re.VERBOSE,
)


def is_workspace_write_exempt_target(path_str: str) -> bool:
    """若为绝对路径且指向无害 POSIX 设备，则跳过工作区写范围检测。"""
    s = (path_str or "").strip()
    if not s.startswith("/"):
        return False
    try:
        resolved = Path(s).resolve()
    except OSError:
        return False
    key = str(resolved)
    if key in _WORKSPACE_WRITE_EXEMPT_POSIX_DEVS:
        return True
    # 兼容 /dev/null 等符号链接解析结果
    for dev in _WORKSPACE_WRITE_EXEMPT_POSIX_DEVS:
        try:
            if resolved == Path(dev).resolve():
                return True
        except OSError:
            continue
    return False


class BashSecurity:
    """
    命令安全校验器。

    根据 CoreProfile.mode 和配置决定校验严格程度：
    - sub 模式：白名单 + 禁止子命令/重定向/单独后台 ``&``；允许 ``|`` / ``;`` / ``&&`` / ``||`` 串联白名单命令
    - full/background 模式：Layer 2 危险模式 → Layer 3 审批
    """

    def __init__(
        self,
        *,
        restricted_whitelist: Optional[List[str]] = None,
        allow_run_for_restricted: bool = False,
        workspace_jail_root: Optional[str] = None,
        workspace_tmp_root: Optional[str] = None,
        workspace_extra_write_roots: Optional[List[Path]] = None,
    ) -> None:
        self._restricted_whitelist = (
            frozenset(restricted_whitelist)
            if restricted_whitelist is not None
            else _DEFAULT_RESTRICTED_WHITELIST
        )
        self._allow_run_for_restricted = allow_run_for_restricted
        self._workspace_jail_root = workspace_jail_root
        self._workspace_tmp_root = workspace_tmp_root
        self._workspace_extra_write_roots: List[Path] = list(
            workspace_extra_write_roots or []
        )

    def refresh_write_roots_from_config(
        self,
        source: str,
        user_id: str,
        *,
        os_user: Optional[str] = None,
        memory_owner_dir: Optional[str] = None,
        owner_ref: Optional[str] = None,
    ) -> None:
        """从全局 Config 重新合并可写根（含 ACL 文件），供 request_permission 写入后下一轮 bash 生效。"""
        if not self._workspace_jail_root:
            return
        from agent_core.config import get_config
        from agent_core.agent.workspace_paths import merged_bash_write_root_paths

        cfg = get_config()
        merged = merged_bash_write_root_paths(
            cfg.command_tools,
            source,
            user_id,
            app_config=cfg,
            os_user=os_user,
            memory_owner_dir=memory_owner_dir,
            owner_ref=owner_ref,
        )
        jail = Path(self._workspace_jail_root).resolve()
        tmp_r = (
            Path(self._workspace_tmp_root).resolve()
            if self._workspace_tmp_root
            else None
        )
        self._workspace_extra_write_roots = []
        for p in merged:
            pr = p.resolve()
            if pr == jail:
                continue
            if tmp_r is not None and pr == tmp_r:
                continue
            self._workspace_extra_write_roots.append(pr)

    def check(
        self,
        command: str,
        *,
        profile: Optional["CoreProfile"] = None,
        confirmed: bool = False,
    ) -> SecurityVerdict:
        """
        校验命令是否允许执行。

        Args:
            command: shell 命令字符串
            profile: CoreProfile（None 则视为 full 模式）
            confirmed: 已通过 request_permission 登记的一次性批准（BashTool 内部传入，非 LLM 自设）
        """
        command = command.strip()
        if not command:
            return SecurityVerdict(
                SecurityAction.DENY,
                reason="命令为空",
                error_code="EMPTY_COMMAND",
            )

        if self._workspace_jail_root:
            jail = self._check_workspace_jail_bypass(command)
            if jail is not None:
                return jail

        mode = (profile.mode if profile else "full").lower()
        is_restricted = mode == "sub"

        # ── Layer 1: 受限模式白名单 ──────────────────────
        if is_restricted:
            if not self._allow_run_for_restricted:
                return SecurityVerdict(
                    SecurityAction.DENY,
                    reason="受限模式（sub）下 bash 未启用",
                    error_code="PERMISSION_DENIED",
                )
            return self._check_restricted(command, confirmed=confirmed)

        path_grants: list[dict[str, str]] = []
        if self._workspace_jail_root:
            path_grants = self._collect_workspace_write_grants(command)

        # ── Layer 2: 危险模式检测 ────────────────────────
        danger = self._check_dangerous(command)
        risk_reasons = [danger] if danger is not None else []
        if risk_reasons or path_grants:
            if confirmed and not path_grants:
                return _VERDICT_ALLOW
            # ── Layer 3: 交互审批 ────────────────────
            reasons = []
            if risk_reasons:
                reasons.append("、".join(risk_reasons))
            if path_grants:
                reasons.append("需要写入工作区外路径")
            reason_s = "；".join(reasons) if reasons else "需要人类批准"
            error_code = (
                "CONFIRMATION_REQUIRED" if risk_reasons else "WORKSPACE_WRITE_DENIED"
            )
            return SecurityVerdict(
                SecurityAction.ASK_USER,
                reason=(
                    f"该命令需要人类批准后才能执行（{reason_s}）。"
                    "bash 工具会自动发起权限申请；人类批准后将继续执行同一条命令。"
                ),
                error_code=error_code,
                risk_reasons=tuple(risk_reasons),
                path_grants=tuple(path_grants),
            )

        return _VERDICT_ALLOW

    def _check_workspace_jail_bypass(self, command: str) -> Optional[SecurityVerdict]:
        """工作区隔离已启用时，禁止显式调用 builtin/command cd 绕过函数式 cd。"""
        if _WORKSPACE_JAIL_BUILTIN_CD.search(command):
            return SecurityVerdict(
                SecurityAction.DENY,
                reason="工作区隔离模式下禁止使用 builtin cd 绕过目录防护",
                error_code="WORKSPACE_JAIL_DENIED",
            )
        if _WORKSPACE_JAIL_COMMAND_CD.search(command):
            return SecurityVerdict(
                SecurityAction.DENY,
                reason="工作区隔离模式下禁止使用 command cd 绕过目录防护",
                error_code="WORKSPACE_JAIL_DENIED",
            )
        return None

    def _check_workspace_write_scope(self, command: str) -> Optional[SecurityVerdict]:
        """
        工作区隔离已启用时，拒绝对工作区外显式写入/修改。

        目标：
        - 工作区内：允许读写
        - 工作区外：允许只读访问，但拒绝显式写路径（touch、cp 目标、重定向等）

        这是启发式规则，主要覆盖 shell / 常见文件工具的直接写路径。
        """
        grants = self._collect_workspace_write_grants(command)
        if grants:
            return SecurityVerdict(
                SecurityAction.DENY,
                reason=f"工作区隔离模式下禁止写入工作区外路径: {grants[0]['path_prefix']}",
                error_code="WORKSPACE_WRITE_DENIED",
                path_grants=tuple(grants),
            )
        return None

    def _collect_workspace_write_grants(self, command: str) -> list[dict[str, str]]:
        roots = [Path(self._workspace_jail_root or "").resolve()]
        if self._workspace_tmp_root:
            roots.append(Path(self._workspace_tmp_root).resolve())
        roots.extend(self._workspace_extra_write_roots)
        grants: list[dict[str, str]] = []
        seen: set[str] = set()
        for segment in self._split_command_segments(command):
            tokens = self._tokenize_segment(segment)
            if not tokens:
                continue
            for path_str in self._extract_write_targets(tokens):
                if is_workspace_write_exempt_target(path_str):
                    continue
                candidate = self._resolve_candidate_path(path_str, roots[0])
                if candidate is None:
                    continue
                if is_workspace_write_exempt_target(str(candidate)):
                    continue
                if not any(self._path_within_root(candidate, root) for root in roots):
                    pfx = self._path_grant_prefix(candidate)
                    key = str(pfx)
                    if key not in seen:
                        seen.add(key)
                        grants.append(
                            {
                                "path_prefix": key,
                                "access_mode": "write",
                                "reason": f"bash 写入目标: {candidate}",
                            }
                        )
        return grants

    @staticmethod
    def _path_grant_prefix(candidate: Path) -> Path:
        parent = candidate.parent
        return parent if str(parent) not in ("", ".") else candidate

    @staticmethod
    def _split_command_segments(command: str) -> List[str]:
        # 引号不配对时 shlex 会抛 ValueError。不要返回空列表，否则越界写入和 eval
        # 都检测不到；把原文留成一段，后续检查仍能看到这条命令。
        try:
            lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>")
            lexer.whitespace_split = True
            segments: list[list[str]] = [[]]
            for token in lexer:
                if token in _WORKSPACE_SEGMENT_OPERATORS:
                    if segments[-1]:
                        segments.append([])
                    continue
                segments[-1].append(token)
            return [" ".join(seg).strip() for seg in segments if seg]
        except ValueError:
            text = (command or "").strip()
            return [text] if text else []

    @staticmethod
    def _tokenize_segment(segment: str) -> List[str]:
        try:
            lexer = shlex.shlex(segment, posix=True, punctuation_chars="<>")
            lexer.whitespace_split = True
            return list(lexer)
        except ValueError:
            return []

    @staticmethod
    def _is_option(token: str) -> bool:
        return token.startswith("-") and token != "-"

    @staticmethod
    def _resolve_candidate_path(path_str: str, root: Path) -> Optional[Path]:
        s = (path_str or "").strip()
        if not s:
            return None
        if s.startswith("~/"):
            return (root / s[2:]).resolve()
        if s.startswith("/"):
            return Path(s).resolve()
        return None

    @staticmethod
    def _path_within_root(candidate: Path, root: Path) -> bool:
        try:
            candidate.resolve().relative_to(root.resolve())
            return True
        except ValueError:
            return False

    def _extract_write_targets(self, tokens: List[str]) -> List[str]:
        targets: list[str] = []
        targets.extend(self._extract_redirect_targets(tokens))
        if not tokens:
            return targets
        base_cmd = Path(tokens[0]).name.lower()
        args = tokens[1:]

        if base_cmd in _WORKSPACE_WRITE_MUTATING_ALL_PATHS:
            targets.extend(
                token for token in args if not self._is_option(token) and token != "--"
            )
            return targets

        if base_cmd in _WORKSPACE_WRITE_MUTATING_LAST_PATH:
            non_option = [
                token for token in args if not self._is_option(token) and token != "--"
            ]
            if non_option:
                targets.append(non_option[-1])
            return targets

        if base_cmd == "tee":
            targets.extend(
                token
                for token in args
                if not self._is_option(token) and token not in {"-", "/dev/stdout"}
            )
            return targets

        if base_cmd in {"chmod", "chown", "chgrp"}:
            non_option = [
                token for token in args if not self._is_option(token) and token != "--"
            ]
            if len(non_option) >= 2:
                targets.extend(non_option[1:])
            return targets

        if base_cmd == "sed" and any(
            token == "-i" or token.startswith("-i") for token in args
        ):
            non_option = [
                token for token in args if not self._is_option(token) and token != "--"
            ]
            if len(non_option) >= 2:
                targets.extend(non_option[1:])
            return targets

        if base_cmd == "dd":
            for token in args:
                if token.startswith("of="):
                    targets.append(token[3:])
            return targets

        return targets

    @staticmethod
    def _extract_redirect_targets(tokens: List[str]) -> List[str]:
        targets: list[str] = []
        i = 0
        while i < len(tokens):
            token = tokens[i]
            if token in {">", ">>", "1>", "1>>", "2>", "2>>"}:
                if i + 1 < len(tokens):
                    targets.append(tokens[i + 1])
                    i += 2
                    continue
            m = re.match(r"^(?:\d+)?(>>?)(.+)$", token)
            if m:
                targets.append(m.group(2))
            i += 1
        return targets

    # ── Layer 1 实现 ──────────────────────────────────────────

    def _check_restricted(self, command: str, *, confirmed: bool = False) -> SecurityVerdict:
        """受限模式：白名单 + 禁止高危 shell 运算符（子命令、重定向、单独后台 ``&`` 等）。

        允许 ``|`` / ``;`` / ``&&`` / ``||`` 串联命令；各段须落在白名单内，且整体仍过危险模式检测。
        """
        for op in _RESTRICTED_DENIED_SHELL_OPERATORS:
            if op in command:
                return SecurityVerdict(
                    SecurityAction.DENY,
                    reason=f"受限模式下禁止使用 shell 运算符（如 {op}），仅允许白名单只读命令链",
                    error_code="SHELL_OPERATOR_DENIED",
                )

        if _RESTRICTED_JOB_CONTROL_AMPERSAND.search(command):
            return SecurityVerdict(
                SecurityAction.DENY,
                reason="受限模式下禁止使用后台运行符 &（可使用 && / || 作逻辑链）",
                error_code="SHELL_OPERATOR_DENIED",
            )

        segments = self._split_command_segments(command)
        if not segments:
            return SecurityVerdict(
                SecurityAction.DENY,
                reason="命令为空",
                error_code="EMPTY_COMMAND",
            )
        for segment in segments:
            parts = segment.split()
            if not parts:
                continue
            base_cmd = Path(parts[0]).name.lower()
            if base_cmd not in self._restricted_whitelist:
                if confirmed:
                    continue
                allowed_preview = ", ".join(sorted(self._restricted_whitelist)[:10])
                return SecurityVerdict(
                    SecurityAction.ASK_USER,
                    reason=(
                        f"受限模式下命令 '{base_cmd}' 不在白名单内。"
                        f"允许的命令示例: {allowed_preview}。"
                        "可发起人工审批，批准后执行该命令。"
                    ),
                    error_code="CONFIRMATION_REQUIRED",
                    risk_reasons=("受限模式非白名单命令",),
                )

        danger = self._check_dangerous(command)
        if danger is not None:
            return SecurityVerdict(
                SecurityAction.DENY,
                reason=f"受限模式禁止执行危险命令（{danger}），仅允许只读白名单命令",
                error_code="COMMAND_DENIED",
            )

        return _VERDICT_ALLOW

    # ── Layer 2 实现 ──────────────────────────────────────────

    @staticmethod
    def _check_dangerous(command: str) -> Optional[str]:
        """检测危险命令模式，返回匹配的描述或 None。"""
        for candidate in BashSecurity._iter_danger_scan_variants(command):
            eval_hit = BashSecurity._check_eval_invocation(candidate)
            if eval_hit is not None:
                return eval_hit
            for pattern, description in _DANGEROUS_PATTERNS:
                if pattern.search(candidate):
                    return description
        return None

    @staticmethod
    def _check_eval_invocation(command: str) -> Optional[str]:
        """仅在 eval 作为 shell 内建/命令被调用时告警，忽略路径或文件名中的 eval 子串。"""
        for segment in BashSecurity._split_command_segments(command):
            tokens = BashSecurity._tokenize_segment(segment)
            if not tokens:
                continue
            if Path(tokens[0]).name.lower() == "eval":
                return "eval 动态执行"
        if re.search(r"\$\(\s*eval\b", command, re.I):
            return "eval 动态执行"
        return None

    @staticmethod
    def _iter_danger_scan_variants(command: str) -> List[str]:
        candidates: list[str] = []
        raw = str(command or "")
        if raw:
            candidates.append(raw)
        decoded = BashSecurity._decode_shell_escapes(raw)
        if decoded and decoded not in candidates:
            candidates.append(decoded)
        return candidates

    @staticmethod
    def _decode_shell_escapes(command: str) -> str:
        if "\\" not in command:
            return command

        def _replace(match: re.Match[str]) -> str:
            token = match.group(0)
            try:
                return codecs.decode(token, "unicode_escape")
            except Exception:
                return token

        return _SHELL_ESCAPE_PATTERN.sub(_replace, command)
