from __future__ import annotations

from typing import Any

from app.core.cards import action_row, build_card, build_notify_card, button, hr_block, md_block, note_block
from app.core.models import NotifyPayload
from app.plugins.media.ranker import RankedSource
from app.plugins.media.trending import CATEGORY_META, TrendingItem

CATEGORY_ICONS = {
    "电视剧": "📺",
    "动漫": "🌸",
    "电影": "🎬",
    "综艺": "🎤",
    "儿童": "🧸",
}


def _short_btn_title(title: str, max_len: int = 8) -> str:
    t = (title or "").strip()
    return t if len(t) <= max_len else t[: max_len - 1] + "…"


def build_loading_card(title: str, message: str) -> dict[str, Any]:
    return build_card(
        title=f"⏳ {title}",
        elements=[md_block(message)],
        template="wathet",
    )


def build_trending_card(
    digest: dict[str, list[TrendingItem]],
    *,
    is_scheduled: bool = False,
    categories_requested: list[str] | None = None,
) -> dict[str, Any]:
    """
    构建紧凑高可读性的影视上新推荐卡片：
    每个分类采用「全宽 Markdown 片单」+「分类下方一排紧凑编号搜源按钮」，
    彻底避免按钮挤占片单正文行，同时清晰展示评分与最新集数。
    """
    elements: list[dict[str, Any]] = []
    total_count = sum(len(v) for v in digest.values())

    if total_count == 0:
        elements.append(md_block("暂时没有拉取到新的上新片单，可以稍后再试，或直接发 `搜 片名` 找资源。"))
    else:
        for cat_idx, (cat_key, items) in enumerate(digest.items()):
            meta = CATEGORY_META.get(cat_key, {"label": cat_key, "icon": "🎬", "nas_category": "电视剧"})
            if cat_idx > 0:
                elements.append(hr_block())

            lines = [f"**{meta['icon']} {meta['label']}**"]
            search_buttons: list[dict[str, Any]] = []

            for idx, item in enumerate(items, start=1):
                badges: list[str] = []
                if item.rating > 0:
                    badges.append(f"⭐ {item.rating:.1f}")
                ep_badge = item.episode_badge
                if ep_badge:
                    badges.append(f"`{ep_badge}`")
                elif item.year:
                    badges.append(f"`{item.year}`")

                badge_str = (" · " + " ".join(badges)) if badges else ""
                title_md = f"[{item.title}]({item.url})" if item.url else f"**{item.title}**"
                sub_str = f"\n<font color='grey'>{item.subtitle[:54]}</font>" if item.subtitle else ""
                lines.append(f"**{idx}.** {title_md}{badge_str}{sub_str}")

                search_buttons.append(
                    button(
                        f"🔍 {idx}.{_short_btn_title(item.title, 6)}",
                        {
                            "action": "media.search",
                            "query": item.title,
                            "hint_category": item.nas_category,
                            "expected_episodes": item.expected_episodes,
                            "episodes_badge": ep_badge,
                        },
                        btn_type="default",
                    )
                )

            elements.append(md_block("\n".join(lines)))
            # 每行最多 5 个紧凑按钮，正好对齐单分类 Top 5
            for start in range(0, len(search_buttons), 5):
                elements.append(action_row(search_buttons[start : start + 5]))

    elements.append(hr_block())
    elements.append(
        action_row(
            [
                button("📺 热播新剧", {"action": "media.trending", "category": "tv"}),
                button("🌸 热门新番", {"action": "media.trending", "category": "anime"}),
                button("🎬 热门新片", {"action": "media.trending", "category": "movie"}),
                button("📋 我的追更", {"action": "media.tasks"}),
            ]
        )
    )
    footer = "数据源：豆瓣全平台实时热播榜 · 点击片单下方按钮即可直接搜夸克源追更"
    if is_scheduled:
        footer = "每日精选上新（已自动过滤近期推过的片单） · 点击片单下方按钮一键追更"
    elements.append(note_block(footer))

    if is_scheduled:
        card_title = "🔥 今日影视上新推荐"
    elif categories_requested and len(categories_requested) == 1:
        only = categories_requested[0]
        meta = CATEGORY_META.get(only, {"label": "影视上新", "icon": "🔥"})
        card_title = f"{meta['icon']} 近期{meta['label']}推荐"
    else:
        card_title = "🔥 近期全平台影视上新推荐"

    return build_card(title=card_title, elements=elements, template="orange")


def build_search_results_card(
    query: str,
    sources: list[RankedSource],
    session_token: str,
    *,
    hint_category: str = "",
    expected_episodes: int = 0,
    episodes_badge: str = "",
    probed_total: int = 0,
    filtered_dead: int = 0,
    filtered_mismatch: int = 0,
    probe_error: str = "",
) -> dict[str, Any]:
    """构建夸克搜源候选卡片：严格过滤失效与串台源，展示实测视频集数与集数匹配状态。"""
    elements: list[dict[str, Any]] = []

    if not sources:
        reason_lines = [f"没有找到 **《{query}》** 的可用有效夸克分享源。"]
        if probe_error:
            reason_lines.append(f"• 验活接口异常：{probe_error}")
        elif probed_total > 0:
            detail_parts = []
            if filtered_dead:
                detail_parts.append(f"{filtered_dead} 条已失效/违规")
            if filtered_mismatch:
                detail_parts.append(f"{filtered_mismatch} 条目录与片名不符或无视频")
            reason_lines.append(
                f"• 已自动探测前 **{probed_total}** 条候选源，全部过滤（{'，'.join(detail_parts) or '均不可用'}）。"
            )
        reason_lines.append("• 建议：点击下方 **深度重搜**，换更简短的片名（如去掉季数/副标题），或直接把夸克分享链接转发给我。")

        elements.append(md_block("\n".join(reason_lines)))
        elements.append(
            action_row(
                [
                    button(
                        "🔎 深度重搜",
                        {
                            "action": "media.search",
                            "query": query,
                            "deep": True,
                            "hint_category": hint_category,
                            "expected_episodes": expected_episodes,
                            "episodes_badge": episodes_badge,
                        },
                        btn_type="primary",
                    ),
                ]
            )
        )
        return build_card(title=f"🔍 未找到《{query}》有效夸克源", elements=elements, template="grey")

    header_parts = [f"已实测过滤失效与串台源，精选 **{len(sources)}** 个有效夸克源"]
    if episodes_badge:
        header_parts.append(f"（豆瓣参考：`{episodes_badge}`）")
    elif expected_episodes > 0:
        header_parts.append(f"（参考集数：`{expected_episodes}集`）")
    lines = ["".join(header_parts) + "："]

    pick_buttons: list[dict[str, Any]] = []
    for idx, src in enumerate(sources):
        display_name = (src.share_title or src.title)[:48]
        tag_str = " ".join(f"`{t}`" for t in src.tags[:4])
        ep_note = src.episode_match_note or (
            f"✅ 有效（{src.file_count} 文件 / {src.dir_count} 目录）" if src.verified else "🔗 待验证"
        )
        extra_bits: list[str] = [ep_note]
        if src.sub_dirs:
            extra_bits.append(f"目录：{' / '.join(src.sub_dirs[:3])}")
        if tag_str:
            extra_bits.append(tag_str)

        sample_line = ""
        if src.sample_names:
            sample_line = f"\n<font color='grey'>示例：{' · '.join(src.sample_names[:2])}</font>"

        lines.append(f"\n**{idx + 1}. {display_name}**\n{' · '.join(extra_bits)}{sample_line}")
        pick_buttons.append(
            button(
                f"选源 {idx + 1}",
                {
                    "action": "media.select_source",
                    "token": session_token,
                    "index": idx,
                },
                btn_type="primary" if idx == 0 else "default",
            )
        )

    elements.append(md_block("\n".join(lines)))
    elements.append(action_row(pick_buttons))
    elements.append(hr_block())
    elements.append(
        action_row(
            [
                button(
                    "🔎 深度搜更多源",
                    {
                        "action": "media.search",
                        "query": query,
                        "deep": True,
                        "hint_category": hint_category,
                        "expected_episodes": expected_episodes,
                        "episodes_badge": episodes_badge,
                    },
                ),
            ]
        )
    )

    stats_note = (
        f"本次共探测 {probed_total} 条，已剔除 {filtered_dead} 条失效链"
        + (f"、{filtered_mismatch} 条串台/非视频源" if filtered_mismatch else "")
        if probed_total
        else "已验证可用"
    )
    elements.append(note_block(f"{stats_note} · 点击「选源」预览并选择入库分类"))
    return build_card(title=f"🎬 《{query}》有效夸克源", elements=elements, template="blue")


def build_confirm_save_card(
    *,
    taskname: str,
    shareurl: str,
    file_count: int,
    dir_count: int,
    sample_names: list[str],
    regex_label: str,
    recommended_category: str,
    categories: list[str],
    session_token: str,
    replace_existing: bool = False,
) -> dict[str, Any]:
    """构建确认入库卡片：一排分类按钮直接触发建任务 + 同步落盘。"""
    sample_md = "\n".join(f"  • `{name}`" for name in sample_names[:5]) or "  • （目录内文件）"
    mode_tip = (
        "⚠️ 检测到已有同名追更任务，确认后将**更新其分享链接并立即同步**。"
        if replace_existing
        else "确认后将自动新建追更任务、开启 `alist_sync` 同步到 NAS `/video` 并立即运行。"
    )

    info_md = (
        f"**片名**：`{taskname}`\n"
        f"**内容**：{file_count} 个文件" + (f" / {dir_count} 个子目录" if dir_count else "") + "\n"
        f"**自动命名规则**：`{regex_label}`\n"
        f"**文件预览**：\n{sample_md}\n\n"
        f"{mode_tip}\n"
        f"**请选择入库分类（推荐：{recommended_category}）：**"
    )

    cat_buttons = [
        button(
            f"{CATEGORY_ICONS.get(cat, '📁')} {cat}",
            {
                "action": "media.confirm_save",
                "token": session_token,
                "category": cat,
            },
            btn_type="primary" if cat == recommended_category else "default",
        )
        for cat in categories[:5]
    ]

    elements = [
        md_block(info_md),
        action_row(cat_buttons),
        note_block(f"分享链接：{shareurl}"),
    ]
    return build_card(title=f"📥 确认入库追更：《{taskname}》", elements=elements, template="turquoise")


def build_task_saved_card(
    *,
    taskname: str,
    savepath: str,
    regex_label: str,
    summary_lines: list[str],
    local_sync_path: str = "",
    is_update: bool = False,
    error: str = "",
) -> dict[str, Any]:
    if error:
        return build_card(
            title=f"❌ 《{taskname}》执行异常",
            elements=[md_block(f"**保存路径**：`{savepath}`\n**错误信息**：{error}")],
            template="red",
        )

    action_label = "已更新换源并执行" if is_update else "已创建追更并执行"
    highlights = (
        "\n".join(f"• {line}" for line in summary_lines[:8])
        if summary_lines
        else "• 已提交后台转存与本地同步，稍后可在 StationOS 影院查看。"
    )
    nas_path = local_sync_path or f"/video{savepath}"
    content = (
        f"**状态**：✅ {action_label}\n"
        f"**夸克路径**：`{savepath}`（同步至 NAS `{nas_path}`）\n"
        f"**命名规则**：`{regex_label}`\n\n"
        f"**本次运行摘要**：\n{highlights}"
    )
    return build_card(
        title=f"✅ 《{taskname}》入库完成",
        elements=[
            md_block(content),
            action_row([button("📋 查看全部追更", {"action": "media.tasks"})]),
            note_block("后续有新集更新时 Quark-Auto-Save 将自动转存、同步落盘并通知你"),
        ],
        template="green",
    )


def build_tasks_card(tasklist: list[dict[str, Any]]) -> dict[str, Any]:
    """构建当前追更任务列表卡片，支持一键立即同步或失效换源。"""
    elements: list[dict[str, Any]] = []
    if not tasklist:
        elements.append(md_block("当前还没有追更任务。\n发 `上新` 逛热门新剧，或直接发 `搜 片名` / 转发夸克链接即可添加！"))
        return build_card(title="📋 追更任务列表（0）", elements=elements, template="blue")

    for idx, task in enumerate(tasklist[:15]):
        name = str(task.get("taskname") or f"任务{idx + 1}")
        savepath = str(task.get("savepath") or "")
        ban = str(task.get("shareurl_ban") or "").strip()
        alist_on = bool(((task.get("addition") or {}).get("alist_sync") or {}).get("enable"))
        status_tag = (
            f"🚨 链接失效（{ban[:20]}）"
            if ban
            else ("✅ 追更中 · 同步本地" if alist_on else "✅ 追更中 · 仅网盘")
        )

        extra_btn = (
            button("🔄 换源", {"action": "media.search", "query": name}, btn_type="danger")
            if ban
            else button("▶ 同步", {"action": "media.run_task", "index": idx, "taskname": name})
        )
        elements.append(
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": f"**{idx + 1}. {name}**\n{status_tag} · `{savepath}`"},
                "extra": extra_btn,
            }
        )

    if len(tasklist) > 15:
        elements.append(note_block(f"共 {len(tasklist)} 个任务，当前展示前 15 个"))
    else:
        elements.append(note_block(f"共 {len(tasklist)} 个追更任务 · 点击右侧按钮可立即同步或一键换源"))

    return build_card(title=f"📋 我的影视追更（{len(tasklist)}）", elements=elements, template="indigo")


def build_media_notify_card(payload: NotifyPayload) -> dict[str, Any]:
    """美化来自 quark-auto-save 的媒体 Webhook 通知（失效时自动附带一键换源按钮）。"""
    actions: list[dict[str, Any]] = []
    extra = payload.extra or {}
    taskname = str(extra.get("taskname") or "").strip()

    if payload.event == "media.share_invalid" and taskname:
        actions.append(
            button(
                f"🔄 一键为《{taskname}》换源",
                {"action": "media.search", "query": taskname},
                btn_type="primary",
            )
        )
    elif payload.event in {"media.saved", "media.synced"}:
        actions.append(button("📋 查看追更列表", {"action": "media.tasks"}))

    return build_notify_card(payload, actions=actions or None)
