from __future__ import annotations

from typing import Any

from app.core.models import NotifyPayload

LEVEL_TEMPLATE = {
    "info": "blue",
    "success": "green",
    "warn": "orange",
    "error": "red",
}

LEVEL_ICON = {
    "info": "📢",
    "success": "✅",
    "warn": "⚠️",
    "error": "🚨",
}


def build_card(
    title: str,
    elements: list[dict[str, Any]],
    template: str = "blue",
    subtitle: str = "",
) -> dict[str, Any]:
    """构建飞书通用交互卡片（Schema 1.0 兼容长连接与全端渲染）。"""
    header: dict[str, Any] = {
        "template": template,
        "title": {"tag": "plain_text", "content": title},
    }
    if subtitle:
        header["subtitle"] = {"tag": "plain_text", "content": subtitle}
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": header,
        "elements": elements,
    }


def md_block(text: str) -> dict[str, Any]:
    return {"tag": "markdown", "content": text}


def hr_block() -> dict[str, Any]:
    return {"tag": "hr"}


def note_block(text: str) -> dict[str, Any]:
    return {
        "tag": "note",
        "elements": [{"tag": "plain_text", "content": text}],
    }


def button(
    text: str,
    value: dict[str, Any],
    btn_type: str = "default",
) -> dict[str, Any]:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": text},
        "type": btn_type,
        "value": value,
    }


def link_button(text: str, url: str, btn_type: str = "default") -> dict[str, Any]:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": text},
        "type": btn_type,
        "url": url,
    }


def action_row(buttons: list[dict[str, Any]], layout: str = "flow") -> dict[str, Any]:
    return {"tag": "action", "layout": layout, "actions": buttons}


def build_notify_card(payload: NotifyPayload, actions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    icon = LEVEL_ICON.get(payload.level, "📢")
    template = LEVEL_TEMPLATE.get(payload.level, "blue")
    elements: list[dict[str, Any]] = []
    if payload.content:
        elements.append(md_block(payload.content))
    if actions:
        elements.append(action_row(actions))
    elements.append(note_block(f"来源：{payload.source} · 事件：{payload.event}"))
    return build_card(title=f"{icon} {payload.title}", elements=elements, template=template)


def build_help_card(bound_channel: str | None = None, llm_enabled: bool = False) -> dict[str, Any]:
    bound_desc = f"当前会话已绑定频道：**`{bound_channel}`**" if bound_channel else "当前会话未绑定固定频道（可用 `/bind media` 绑定）"
    ai_desc = "已开启" if llm_enabled else "未配置（纯规则零费用模式）"
    content = (
        f"{bound_desc}\n\n"
        "**🔥 影视上新推荐**\n"
        "• `上新` / `热门`：查看近期各大平台热播新剧 + 新番 + 新片\n"
        "• `新剧` / `新番` / `新电影` / `新综艺`：按品类查看上新榜（自带「🔍 搜源追更」按钮）\n\n"
        "**🎬 飞书影视追更**\n"
        "• `搜 片名`（或在已绑定影视群/话题直接发片名）：搜夸克源 → 卡片选源 → 一键入库追更\n"
        "• `磁力 片名` 或 **直接转发磁力/电驴链接**：搜 PanSou 磁力/BT 源 → 可选 **⚡ 迅雷高速（主）** 或 **🧲 qBittorrent（备）** 离线下载\n"
        "• **直接转发夸克分享链接**：自动解析目录 & 推荐命名正则 → 选分类一键转存并同步到 NAS\n"
        "• `追更` / `任务`：查看夸克追更任务 · `下载` / `下载进度`：查看迅雷 & qB 离线下载进度\n\n"
        "**⚙️ 频道绑定**\n"
        "• `/bind media`：将当前群或话题绑定为影视频道（接收定时上新推荐 & 追更通知）\n"
        "• `/unbind`：取消当前绑定 · `/routes`：查看所有绑定 · `/whoami`：查看我的 open_id\n"
        f"• 轻量 AI 兜底：{ai_desc}"
    )
    return build_card(title="🤖 NAS Hub 使用指南", elements=[md_block(content)], template="indigo")
