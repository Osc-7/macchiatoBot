"""根据 Config + CoreProfile + source 计算 ToolWorkingSetManager 的 pinned 工具名。"""

from __future__ import annotations

from typing import Any, List, Optional

from agent_core.config import Config


def compute_pinned_tool_names_for_core(
    config: Config,
    core_profile: Optional[Any],
    source: str,
) -> List[str]:
    """
    按模板拼装常驻 pinned 列表：tools.core_tools（+ pinned_tools，当 exposure=pinned）+ 模板 extra。
    以 config.yaml 为准，不再在代码里硬塞额外工具；仅 switch_workspace 按会话权限动态增删。
    """
    tools_cfg = config.tools
    template_name = (
        getattr(core_profile, "tool_template", None)
        or ("shuiyuan" if (source or "").strip() == "shuiyuan" else "default")
    )
    template = tools_cfg.get_template(template_name)
    exposure_mode = getattr(
        core_profile, "tool_exposure_mode", template.exposure
    ) or template.exposure
    pinned_tools = list(tools_cfg.core_tools or [])
    if exposure_mode == "pinned":
        pinned_tools.extend(tools_cfg.pinned_tools or [])
    pinned_tools.extend(template.extra or [])
    deduped_pinned: List[str] = []
    for name in pinned_tools:
        norm = str(name).strip()
        if norm and norm not in deduped_pinned:
            deduped_pinned.append(norm)
    from agent_core.kernel_interface.profile import may_switch_workspace

    allow_ws_switch = may_switch_workspace(core_profile, source=source) and (
        core_profile is None
        or not hasattr(core_profile, "is_tool_allowed")
        or core_profile.is_tool_allowed("switch_workspace")
    )
    if exposure_mode == "pinned" and allow_ws_switch:
        if "switch_workspace" not in deduped_pinned:
            deduped_pinned.append("switch_workspace")
    elif not allow_ws_switch and "switch_workspace" in deduped_pinned:
        deduped_pinned.remove("switch_workspace")
    return deduped_pinned
