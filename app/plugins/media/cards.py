from __future__ import annotations

from typing import Any

from app.core.cards import action_row, build_card, build_notify_card, button, hr_block, link_button, md_block, note_block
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
    total_candidates: int = 0,
    skipped_previous: int = 0,
    expanded_queries: list[str] | None = None,
    is_deep: bool = False,
) -> dict[str, Any]:
    """构建夸克搜源候选卡片：严格过滤失效与串台源，展示实测视频集数与集数匹配状态。"""
    elements: list[dict[str, Any]] = []
    deep_btn_payload: dict[str, Any] = {
        "action": "media.search",
        "query": query,
        "deep": True,
        "hint_category": hint_category,
        "expected_episodes": expected_episodes,
        "episodes_badge": episodes_badge,
    }
    if session_token:
        deep_btn_payload["prev_token"] = session_token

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
            pool_prefix = f"共检索 {total_candidates} 条候选，" if total_candidates > probed_total else ""
            skip_note = f"（已跳过上轮 {skipped_previous} 条）" if skipped_previous else ""
            reason_lines.append(
                f"• {pool_prefix}本轮探测 **{probed_total}** 条候选源{skip_note}，全部过滤（{'，'.join(detail_parts) or '均不可用'}）。"
            )
        if expanded_queries:
            reason_lines.append(f"• 已自动扩词补搜：`{'` / `'.join(expanded_queries)}`")
        reason_lines.append("• 建议：点击下方 **深度重搜** 继续向后翻池探测，换更简短的片名（如去掉季数/副标题），或直接把夸克分享链接转发给我。")

        elements.append(md_block("\n".join(reason_lines)))
        elements.append(
            action_row(
                [
                    button(
                        "🔎 继续深度重搜" if is_deep else "🔎 深度重搜",
                        deep_btn_payload,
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
    link_buttons: list[dict[str, Any]] = []
    for idx, src in enumerate(sources):
        display_name = (src.share_title or src.title)[:48]
        title_md = f"[{display_name}]({src.shareurl})" if src.shareurl else f"**{display_name}**"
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

        lines.append(f"\n**{idx + 1}.** {title_md}\n{' · '.join(extra_bits)}{sample_line}")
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
        if src.shareurl:
            link_buttons.append(link_button(f"🔗 夸克 {idx + 1}", src.shareurl))

    elements.append(md_block("\n".join(lines)))
    elements.append(action_row(pick_buttons))
    if link_buttons:
        elements.append(action_row(link_buttons))
    elements.append(hr_block())
    elements.append(
        action_row(
            [
                button(
                    "🔎 继续深度翻找更多源" if is_deep else "🔎 深度搜更多源",
                    deep_btn_payload,
                ),
            ]
        )
    )

    stats_bits: list[str] = []
    if total_candidates:
        stats_bits.append(f"共检索 {total_candidates} 条候选")
    if probed_total:
        probe_desc = f"本轮探测 {probed_total} 条"
        if skipped_previous:
            probe_desc += f"（跳过上轮 {skipped_previous} 条）"
        stats_bits.append(probe_desc)
        stats_bits.append(
            f"剔除 {filtered_dead} 条失效链"
            + (f"、{filtered_mismatch} 条串台/非视频源" if filtered_mismatch else "")
        )
    if expanded_queries:
        stats_bits.append(f"已扩词：{'/'.join(expanded_queries[:2])}")
    stats_note = "，".join(stats_bits) if stats_bits else "已验证可用"
    elements.append(
        note_block(f"{stats_note} · 点「🔗 夸克」先核验原资源，点「选源」看目录与文件预演后再确认入库")
    )
    title_prefix = "🔎 深度搜源：" if is_deep else "🎬 "
    return build_card(title=f"{title_prefix}《{query}》有效夸克源", elements=elements, template="blue")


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
    transfer_overview: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构建入库前预演确认卡片：展示即将新增的文件夹与文件概述、夸克外链核验按钮，确认分类后再入库。"""
    ov = transfer_overview or {}
    has_plan = bool(ov.get("available"))
    transfer_count = int(ov.get("transfer_count") or 0)
    skipped_count = int(ov.get("skipped_count") or 0)
    dir_skipped_count = int(ov.get("dir_skipped_count") or 0)
    conflict_count = int(ov.get("conflict_count") or 0)
    quark_base = str(ov.get("quark_base") or "")
    nas_base = str(ov.get("nas_base") or "")
    folder_counts: list[tuple[str, int]] = list(ov.get("folder_counts") or [])
    rename_samples: list[str] = list(ov.get("rename_samples") or [])
    skip_reasons: list[str] = list(ov.get("skip_reasons") or [])
    truncated = bool(ov.get("truncated"))

    plan_zero_warning = has_plan and transfer_count == 0
    lines: list[str] = [f"**片名**：`{taskname}`"]

    if has_plan:
        if quark_base:
            nas_tail = f" → NAS `{nas_base}`" if nas_base else ""
            lines.append(f"**预计目录**：夸克 `{quark_base}`{nas_tail}")
        if folder_counts:
            folder_summary = " · ".join(f"`{folder}`（{cnt}个）" for folder, cnt in folder_counts[:6])
            if len(folder_counts) > 6:
                folder_summary += f" 等共 {len(folder_counts)} 个目录"
            lines.append(f"**将建子目录**：{folder_summary}")

        if plan_zero_warning:
            lines.append(
                f"**⚠️ 预演告警**：按当前规则将转存 **0 个文件**"
                + (f"（跳过 {skipped_count} 个文件" + (f" / {dir_skipped_count} 个目录" if dir_skipped_count else "") + "）" if (skipped_count or dir_skipped_count) else "")
            )
            if skip_reasons:
                lines.append("**跳过原因**：" + "；".join(skip_reasons[:3]))
        else:
            count_note = f"预计转存 **{transfer_count}** 个文件"
            if skipped_count or dir_skipped_count:
                skip_bits = []
                if skipped_count:
                    skip_bits.append(f"{skipped_count} 文件")
                if dir_skipped_count:
                    skip_bits.append(f"{dir_skipped_count} 目录")
                count_note += f"（自动跳过 {'/'.join(skip_bits)}）"
            if conflict_count:
                count_note += f" · ⚠️ {conflict_count} 处重名冲突"
            if truncated:
                count_note += " · 文件较多仅预演前 300 项"
            lines.append(f"**转存概述**：{count_note}")
    else:
        lines.append(
            f"**内容**：{file_count} 个文件" + (f" / {dir_count} 个子目录" if dir_count else "")
        )

    lines.append(f"**命名规则**：`{regex_label}`")

    if rename_samples:
        preview_md = "\n".join(f"  • {item}" for item in rename_samples[:5])
        lines.append(f"**入库落盘预览（示例）**：\n{preview_md}")
    else:
        sample_md = "\n".join(f"  • `{name}`" for name in sample_names[:5]) or "  • （目录内文件）"
        lines.append(f"**源文件示例**：\n{sample_md}")

    mode_tip = (
        "⚠️ 检测到已有同名追更任务，确认后将**更新其分享链接并立即同步**。"
        if replace_existing
        else "确认分类后才会真正创建追更任务、转存夸克并同步到 NAS `/video`。"
    )
    if plan_zero_warning:
        mode_tip = "⚠️ **建议先点下方「打开夸克原链」核验是否为音频/文档/花絮，或点「重新搜源」换一个有效视频源。**"

    lines.append(f"\n{mode_tip}")
    lines.append(f"**确认入库并选择分类（推荐：{recommended_category}）：**")

    cat_buttons = [
        button(
            f"{CATEGORY_ICONS.get(cat, '📁')} {cat}",
            {
                "action": "media.confirm_save",
                "token": session_token,
                "category": cat,
            },
            btn_type=("default" if plan_zero_warning else ("primary" if cat == recommended_category else "default")),
        )
        for cat in categories[:5]
    ]

    utility_buttons: list[dict[str, Any]] = []
    if shareurl:
        utility_buttons.append(
            link_button(
                "🔗 打开夸克原链核验",
                shareurl,
                btn_type="primary" if plan_zero_warning else "default",
            )
        )
    utility_buttons.append(
        button(
            "🔄 换源重搜",
            {
                "action": "media.search",
                "query": taskname,
                "deep": True,
                "hint_category": recommended_category,
            },
        )
    )

    elements: list[dict[str, Any]] = [
        md_block("\n".join(lines)),
        action_row(cat_buttons),
        action_row(utility_buttons),
        note_block("以上为只读预演，尚未写入夸克网盘或创建追更任务"),
    ]
    card_title = (
        f"⚠️ 预演未匹配到视频：《{taskname}》"
        if plan_zero_warning
        else f"📥 确认入库追更：《{taskname}》"
    )
    return build_card(
        title=card_title,
        elements=elements,
        template="orange" if (plan_zero_warning or conflict_count > 0) else "turquoise",
    )


def build_task_saved_card(
    *,
    taskname: str,
    savepath: str,
    regex_label: str,
    summary_lines: list[str],
    local_sync_path: str = "",
    is_update: bool = False,
    error: str = "",
    warning: str = "",
    shareurl: str = "",
) -> dict[str, Any]:
    if error:
        err_actions: list[dict[str, Any]] = []
        if shareurl:
            err_actions.append(link_button("🔗 打开夸克原链", shareurl))
        err_actions.append(button("🔄 换源重搜", {"action": "media.search", "query": taskname, "deep": True}))
        return build_card(
            title=f"❌ 《{taskname}》执行异常",
            elements=[
                md_block(f"**保存路径**：`{savepath}`\n**错误信息**：{error}"),
                action_row(err_actions),
            ],
            template="red",
        )

    action_label = "已更新换源并执行" if is_update else "已创建追更并执行"
    highlights = (
        "\n".join(f"• {line}" for line in summary_lines[:8])
        if summary_lines
        else "• 已提交后台转存与本地同步，稍后可在 StationOS 影院查看。"
    )
    nas_path = local_sync_path or f"/video{savepath}"
    status_line = f"⚠️ {action_label}（{warning}）" if warning else f"✅ {action_label}"
    content = (
        f"**状态**：{status_line}\n"
        f"**夸克路径**：`{savepath}`（同步至 NAS `{nas_path}`）\n"
        f"**命名规则**：`{regex_label}`\n\n"
        f"**本次运行摘要**：\n{highlights}"
    )

    actions: list[dict[str, Any]] = []
    if warning:
        if shareurl:
            actions.append(link_button("🔗 打开夸克原链", shareurl))
        actions.append(
            button(
                "🔄 换源重搜",
                {"action": "media.search", "query": taskname, "deep": True},
                btn_type="primary",
            )
        )
    actions.append(button("📋 查看全部追更", {"action": "media.tasks"}))

    return build_card(
        title=f"⚠️ 《{taskname}》执行提醒" if warning else f"✅ 《{taskname}》入库完成",
        elements=[
            md_block(content),
            action_row(actions),
            note_block(
                "若该源为非视频资源或链接异常，建议点「换源重搜」替换有效视频源"
                if warning
                else "后续有新集更新时 Quark-Auto-Save 将自动转存、同步落盘并通知你"
            ),
        ],
        template="orange" if warning else "green",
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
