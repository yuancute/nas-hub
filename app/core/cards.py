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


def button_grid_row(
    buttons: list[dict[str, Any]],
    *,
    columns: int | None = None,
    spacing: str = "small",
    size: str = "small",
) -> dict[str, Any]:
    """
    使用飞书 JSON 1.0 column_set 构造严格等宽对齐的按钮行：
    - flex_mode='none' + width='weighted' + button width='fill' 保证手机/PC 均边缘对齐不乱换行；
    - 当指定 columns 且按钮数量不足时自动补空占位列，确保尾行与上方网格左对齐。
    """
    col_items: list[dict[str, Any]] = []
    for btn in buttons:
        styled_btn = {**btn, "width": "fill"}
        if size:
            styled_btn["size"] = size
        col_items.append(
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "vertical_align": "center",
                "elements": [styled_btn],
            }
        )
    target_cols = max(columns or len(buttons), len(buttons))
    for _ in range(target_cols - len(buttons)):
        col_items.append(
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "vertical_align": "center",
                "elements": [],
            }
        )
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "background_style": "default",
        "horizontal_spacing": spacing,
        "columns": col_items,
    }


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
        "**🔥 影视上新推荐（爱优腾/芒果/B站优先 · 近 30 天 · 过滤 <6.0 分）**\n"
        "• `上新` / `热门`：默认展示 **国产剧 / 国漫 / 日番** 各 8 条，其余 5 类点底部 Tab 切换\n"
        "• `国产剧` / `国漫` / `日番` / `港剧` / `电影` / `综艺` / `美剧` / `韩剧`：单分类每页 8 条，支持秒切翻页\n\n"
        "**🎬 飞书影视追更**\n"
        "• `搜 片名`（或在已绑定影视群/话题直接发片名）：搜夸克源 → 卡片选源 → 一键入库追更\n"
        "• `磁力 片名` 或 **直接转发磁力/电驴链接**：搜 PanSou 磁力/BT 源 → 可选 **⚡ 迅雷高速（主）** 或 **🧲 qBittorrent（备）** 离线下载\n"
        "• **直接转发夸克分享链接**：自动解析目录 & 推荐命名正则 → 选分类一键转存并同步到 NAS\n"
        "• `追更` / `任务`：查看夸克追更任务 · `下载` / `下载进度`：查看迅雷 & qB 离线下载进度\n\n"
        "**🧠 NAS 双引擎 AI 助手（Codex CLI + Claude Code · 分级权限）**\n"
        "• `/ai`：查看/点按钮切换模型渠道（DeepSeek / GPT 中转 / Claude / 官方账号）与引擎状态\n"
        "• `/ai use <渠道>` · `/engine codex|claude` · `/new`（开新对话） · `/stop`（中止执行）\n"
        "• 私聊或 `/bind agent` 话题直聊，任意位置发 `/ops <问题>` 巡检 NAS / 影视盘 / 下载进度\n"
        "• `/memo <内容>`（或 `记一下 xxx`）：免确认归档随手记至 Obsidian `Inbox`\n"
        "• `/daily <内容>`（或 `日记 xxx`）：免确认追加至今日 Obsidian 日记\n"
        "• `/ops check` · `/ops brief` · `/ops backup`：立即触发容器与磁盘巡检 / 每日简报 / 跨盘备份\n\n"
        "**⚙️ 频道绑定**\n"
        "• `/bind media` / `/bind agent` / `/bind ops`：绑定影视、AI 运维或主动告警推送频道\n"
        "• `/unbind`：取消当前绑定 · `/routes`：查看所有绑定 · `/whoami`：查看我的 open_id\n"
        f"• 轻量 AI 兜底：{ai_desc}"
    )
    return build_card(title="🤖 NAS Hub 使用指南", elements=[md_block(content)], template="indigo")
