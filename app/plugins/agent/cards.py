from __future__ import annotations

from typing import Any

from app.core.cards import build_card, button, button_grid_row, hr_block, md_block, note_block
from app.plugins.agent.profiles import AgentProfile
from app.plugins.agent.safety import NasActionProposal


def _trim_md(text: str, limit: int = 3400) -> str:
    clean = (text or "").strip()
    if len(clean) <= limit:
        return clean
    return clean[: limit - 24].rstrip() + "\n\n...（内容过长已截断）"


def build_agent_status_card(
    *,
    active: AgentProfile | None,
    profiles: list[AgentProfile],
    binaries: dict[str, bool],
    session_info: dict[str, str] | None,
    config_path: str,
    total_profiles_count: int | None = None,
) -> dict[str, Any]:
    codex_ok = "✅ 就绪" if binaries.get("codex") else "❌ 未安装"
    claude_ok = "✅ 就绪" if binaries.get("claude") else "❌ 未安装"

    if active:
        active_desc = (
            f"**当前渠道**：`{active.name}`（引擎 **`{active.engine}`** · "
            f"模型 `{active.model or '默认'}` · "
            f"{'走 Clash 7890' if active.use_proxy else '直连'} · {active.test_status_badge}）"
        )
    else:
        active_desc = "**当前渠道**：暂无可用渠道（请在 Web 控制台启用并填写 Key）"

    sess_desc = (
        f"**当前会话**：`{session_info['session_id'][:12]}...`（`{session_info['engine']}` / `{session_info['profile']}`）"
        if session_info
        else "**当前会话**：新对话（发送消息自动建立多轮记忆）"
    )

    lines = [
        active_desc,
        sess_desc,
        f"**引擎状态**：Codex CLI {codex_ok} ｜ Claude Code {claude_ok}",
        "**安全模式**：分级安全（`/note` 直写 · `/video` 回收站确认 · 底座允许高危重启禁停服）",
        "",
    ]

    if profiles:
        hidden_note = ""
        if total_profiles_count is not None and total_profiles_count > len(profiles):
            hidden_note = f"（已自动隐藏 {total_profiles_count - len(profiles)} 个未启用或未填 Key 的渠道）"
        lines.append(f"**可用模型渠道：**{hidden_note}")
        for p in profiles:
            mark = "👉 " if active and p.name == active.name else "• "
            proxy_tag = "代理" if p.use_proxy else "直连"
            lines.append(
                f"{mark}`{p.name}` · `{p.engine}` · `{p.model or '默认'}` · {proxy_tag} · {p.test_status_badge}"
            )
    else:
        lines.append("**可用模型渠道**：暂无（请打开 NAS Hub 控制台配置并启用至少一个渠道）")

    elements: list[dict[str, Any]] = [md_block("\n".join(lines))]

    if profiles:
        elements.append(hr_block())
        btns = []
        for p in profiles[:8]:
            status_icon = "✅" if p.last_test_ok is True else "⚠️"
            prefix = "✓ " if active and p.name == active.name else ""
            btns.append(
                button(
                    f"{prefix}{p.name} {status_icon}",
                    {"action": "agent_switch_profile", "profile": p.name},
                    btn_type="primary" if active and p.name == active.name else "default",
                )
            )
        for idx in range(0, len(btns), 4):
            chunk = btns[idx : idx + 4]
            elements.append(button_grid_row(chunk, columns=min(4, max(2, len(chunk)))))

    elements.append(
        button_grid_row(
            [
                button("🔄 开启新对话", {"action": "agent_new_session"}, btn_type="default"),
            ],
            columns=2,
        )
    )
    elements.append(
        note_block(
            "渠道管理与测通：打开 NAS Hub 控制台（:18000） ｜ 快捷指令：/ai use <渠道> · /engine codex|claude · /new · /stop"
        )
    )
    return build_card(title="🧠 NAS 双引擎 AI 助手", elements=elements, template="indigo")


def build_agent_thinking_card(
    *,
    profile: AgentProfile,
    stage: str = "正在拉起 CLI 思考中...",
    cmd_count: int = 0,
    elapsed_seconds: float = 0.0,
) -> dict[str, Any]:
    meta = f"渠道 `{profile.name}` · 引擎 `{profile.engine}`"
    if cmd_count > 0:
        meta += f" · 已执行 {cmd_count} 条命令"
    if elapsed_seconds >= 1.0:
        meta += f" · 已耗时 {int(elapsed_seconds)}s"
    return build_card(
        title="⏳ NAS AI 正在处理...",
        elements=[
            md_block(f"**当前阶段**：{stage}\n\n{meta}"),
            note_block("可随时发送 /stop 中止本轮执行"),
        ],
        template="blue",
    )


def build_agent_reply_card(
    *,
    reply_text: str,
    engine: str,
    profile: str,
    model_used: str = "",
    elapsed_seconds: float = 0.0,
    cmd_count: int = 0,
    success: bool = True,
    proposal: NasActionProposal | None = None,
    proposal_preview: str = "",
    proposal_error: str = "",
    confirm_token: str = "",
    high_risk_warning: str = "",
) -> dict[str, Any]:
    elements: list[dict[str, Any]] = [md_block(_trim_md(reply_text))]

    if proposal is not None:
        elements.append(hr_block())
        if proposal_error:
            elements.append(
                md_block(f"🛡️ **安全拦截**\n{proposal_error}")
            )
        else:
            summary = proposal.summary or proposal.action_type
            warn_prefix = f"{high_risk_warning}\n\n" if high_risk_warning else ""
            header_label = "🚨 **高危写操作待确认**" if high_risk_warning else "⚠️ **待确认的 NAS 写操作**"
            elements.append(
                md_block(
                    f"{warn_prefix}{header_label}\n"
                    f"• 说明：{summary}\n"
                    f"• 执行：`{proposal_preview}`"
                )
            )
            elements.append(
                button_grid_row(
                    [
                        button(
                            "⚠️ 确认执行高危操作" if high_risk_warning else "✅ 确认执行",
                            {"action": "agent_confirm_action", "token": confirm_token},
                            btn_type="danger" if high_risk_warning else "primary",
                        ),
                        button(
                            "❌ 取消",
                            {"action": "agent_cancel_action", "token": confirm_token},
                            btn_type="default" if high_risk_warning else "danger",
                        ),
                    ],
                    columns=2,
                )
            )

    footer_parts = [f"引擎：{engine}", f"渠道：{profile}"]
    if model_used:
        footer_parts.append(f"模型：{model_used}")
    if cmd_count:
        footer_parts.append(f"命令：{cmd_count}")
    if elapsed_seconds > 0:
        footer_parts.append(f"耗时：{elapsed_seconds:.1f}s")
    elements.append(note_block(" · ".join(footer_parts)))

    if not success:
        title, tpl = "⚠️ NAS AI 执行异常", "orange"
    elif proposal is not None and not proposal_error:
        if high_risk_warning:
            title, tpl = "🚨 NAS 高危操作确认", "red"
        else:
            title, tpl = "🛡️ NAS AI 诊断与操作确认", "orange"
    else:
        title, tpl = "🧠 NAS AI 回复", "indigo"

    return build_card(title=title, elements=elements, template=tpl)


def build_action_result_card(
    *,
    summary: str,
    command_preview: str,
    success: bool,
    output: str,
    cancelled: bool = False,
) -> dict[str, Any]:
    if cancelled:
        return build_card(
            title="已取消 NAS 操作",
            elements=[
                md_block(f"已取消执行：**{summary}**\n\n原计划命令：`{command_preview}`"),
            ],
            template="grey",
        )
    icon = "✅" if success else "❌"
    tpl = "green" if success else "red"
    title = f"{icon} NAS 操作{'执行成功' if success else '执行失败'}"
    out_block = _trim_md(output, limit=2200)
    return build_card(
        title=title,
        elements=[
            md_block(
                f"**操作**：{summary}\n"
                f"**命令**：`{command_preview}`\n\n"
                f"```\n{out_block}\n```"
            ),
        ],
        template=tpl,
    )
