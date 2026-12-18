from __future__ import annotations

from typing import Any

from app.core.cards import action_row, build_card, build_notify_card, button, hr_block, link_button, md_block, note_block
from app.core.models import NotifyPayload
from app.plugins.media.ranker import RankedMagnet, RankedSource
from app.plugins.media.trending import CATEGORY_META, TrendingItem

CATEGORY_ICONS = {
    "电视剧": "📺",
    "动漫": "🌸",
    "电影": "🎬",
    "综艺": "🎤",
    "儿童": "🧸",
}

CLOUD_TYPE_LABELS = {
    "uc": "UC网盘",
    "baidu": "百度网盘",
    "115": "115网盘",
    "tianyi": "天翼云盘",
    "xunlei": "迅雷云盘",
    "123": "123云盘",
    "aliyun": "阿里云盘",
    "mobile": "移动云盘",
    "pikpak": "PikPak",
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
    每个分类采用「全宽 Markdown 片单」+「单行超短序号搜源按钮（搜 1 ~ 搜 5）」，
    配合 action layout=flow，确保手机端窄屏 5 个按钮横向排在一行内不折成 5 行。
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
                        f"搜 {idx}",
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
            # 超短按钮 + flow 布局：手机端 5 个按钮横排在一行，不再堆叠成 5 行
            for start in range(0, len(search_buttons), 5):
                elements.append(action_row(search_buttons[start : start + 5], layout="flow"))

    elements.append(hr_block())
    elements.append(
        action_row(
            [
                button("📺 新剧", {"action": "media.trending", "category": "tv"}),
                button("🌸 新番", {"action": "media.trending", "category": "anime"}),
                button("🎬 新片", {"action": "media.trending", "category": "movie"}),
                button("📋 追更", {"action": "media.tasks"}),
                button("📥 下载", {"action": "media.bt_tasks"}),
            ],
            layout="flow",
        )
    )
    footer = "数据源：豆瓣全平台实时热播榜 · 点下方序号按钮直接搜源（都在当前话题内回复）"
    if is_scheduled:
        footer = "每日精选上新（已自动过滤近期推过的片单） · 点下方序号按钮一键搜源"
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
    magnet_btn_payload: dict[str, Any] = {
        "action": "media.search_magnet",
        "query": query,
        "hint_category": hint_category,
    }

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
        reason_lines.append("• 建议：点 **🧲 磁力下载** 用 NAS 迅雷 / qBittorrent 离线直下（不惧网盘和谐），或点 **深度重搜** 继续向后翻池，也可以直接把夸克/磁力链接发给我。")

        elements.append(md_block("\n".join(reason_lines)))
        elements.append(
            action_row(
                [
                    button(
                        "🧲 磁力下载",
                        magnet_btn_payload,
                        btn_type="primary",
                    ),
                    button(
                        "🔎 继续深度重搜" if is_deep else "🔎 深度重搜",
                        deep_btn_payload,
                        btn_type="default",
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
        is_obfuscated = "防和谐目录" in src.tags
        if is_obfuscated and src.title:
            display_name = src.title[:48]
        else:
            display_name = (src.share_title or src.title)[:48]
        title_md = f"[{display_name}]({src.shareurl})" if src.shareurl else f"**{display_name}**"
        tag_str = " ".join(f"`{t}`" for t in src.tags[:4])
        ep_note = src.episode_match_note or (
            f"✅ 有效（{src.file_count} 文件 / {src.dir_count} 目录）" if src.verified else "🔗 待验证"
        )
        extra_bits: list[str] = [ep_note]
        if is_obfuscated and src.share_title:
            extra_bits.append(f"防和谐名：{src.share_title[:24]}")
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
                    "🔎 继续深度翻找" if is_deep else "🔎 深度搜更多源",
                    deep_btn_payload,
                ),
                button(
                    "🧲 搜磁力下载",
                    magnet_btn_payload,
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


def build_magnet_results_card(
    query: str,
    magnets: list[RankedMagnet],
    session_token: str,
    *,
    other_clouds: dict[str, list[dict[str, Any]]] | None = None,
    hint_category: str = "",
) -> dict[str, Any]:
    """构建磁力/BT 候选卡片（夸克无源时的兜底下载，同时附带其他网盘参考链接）。"""
    elements: list[dict[str, Any]] = []
    verified_cloud_lines: list[str] = []
    unverified_cloud_lines: list[str] = []
    if other_clouds:
        for ctype in ("baidu", "uc", "115", "aliyun", "xunlei", "tianyi", "123", "mobile", "pikpak"):
            items = other_clouds.get(ctype) or []
            if not items:
                continue
            label = CLOUD_TYPE_LABELS.get(ctype, ctype)
            for top_item in items[:2]:
                top_url = str(top_item.get("url") or "").strip()
                top_title = str(top_item.get("title") or top_item.get("note") or label)[:30]
                dt_raw = str(top_item.get("datetime") or "").strip()
                date_badge = f" `{dt_raw[5:10]}`" if len(dt_raw) >= 10 and not dt_raw.startswith("0001-") else ""
                is_verified = bool(top_item.get("verified"))
                status_tag = "✅ 有效" if is_verified else "未验活"
                if top_url.startswith(("http://", "https://")):
                    line = f"• **{label}**（{status_tag}{date_badge}）：[{top_title}]({top_url})"
                else:
                    line = f"• **{label}**（{status_tag}{date_badge}）"
                if is_verified:
                    verified_cloud_lines.append(line)
                else:
                    unverified_cloud_lines.append(line)
                    break  # 未验活网盘仅展示最新 1 条，避免干扰
    cloud_lines = verified_cloud_lines + unverified_cloud_lines

    if not magnets:
        lines = [f"暂未在 PanSou 检索到 **《{query}》** 的可用磁力/BT 种子（新热版权剧常仅首发在网盘，磁力相对滞后）。"]
        if cloud_lines:
            lines.append("\n**☁️ 其他网盘兜底候选（按最新时间倒序，百度/UC/115/阿里已实测验活）**：")
            lines.extend(cloud_lines[:6])
        lines.append("\n• 也可以直接把外面找到的 `magnet:?xt=...` / `ed2k://...` 或夸克链接发给我，我直接帮你推送 NAS 下载。")
        elements.append(md_block("\n".join(lines)))
        elements.append(
            action_row(
                [
                    button(
                        "🔎 回到夸克深度搜",
                        {"action": "media.search", "query": query, "deep": True, "hint_category": hint_category},
                    ),
                    button("📥 查看下载进度", {"action": "media.bt_tasks"}),
                ],
                layout="flow",
            )
        )
        return build_card(title=f"🧲 未找到《{query}》磁力源", elements=elements, template="grey")

    lines = [f"已从 PanSou 检索到 **{len(magnets)}** 个磁力/BT 源（支持 **⚡ 迅雷会员高速下载** 或 **🧲 qBittorrent 备用**，直落 `/video`）："]
    pick_buttons: list[dict[str, Any]] = []
    for idx, mag in enumerate(magnets):
        display_name = mag.title[:58]
        bits: list[str] = []
        if mag.size_hint:
            bits.append(f"💾 `{mag.size_hint}`")
        if mag.tags:
            bits.append(" ".join(f"`{t}`" for t in mag.tags[:4]))
        if mag.source_from:
            bits.append(mag.source_from)
        if mag.datetime:
            bits.append(mag.datetime[:10])
        meta_line = " · ".join(bits) if bits else f"hash `{mag.info_hash[:8]}`"
        lines.append(f"\n**{idx + 1}.** **{display_name}**\n<font color='grey'>{meta_line}</font>")
        pick_buttons.append(
            button(
                f"下载 {idx + 1}",
                {
                    "action": "media.select_magnet",
                    "token": session_token,
                    "index": idx,
                },
                btn_type="primary" if idx == 0 else "default",
            )
        )

    if cloud_lines:
        lines.append("\n**☁️ 其他网盘参考**：")
        lines.extend(cloud_lines[:4])

    elements.append(md_block("\n".join(lines)))
    elements.append(action_row(pick_buttons, layout="flow"))
    elements.append(hr_block())
    elements.append(
        action_row(
            [
                button("📥 查看下载进度", {"action": "media.bt_tasks"}),
                button(
                    "🔎 切回夸克搜源",
                    {"action": "media.search", "query": query, "deep": True, "hint_category": hint_category},
                ),
            ],
            layout="flow",
        )
    )
    elements.append(note_block("点击「下载 1~5」后可选 ⚡ 迅雷（主）或 🧲 qB（备）及分类目录，直接落盘 NAS /video"))
    return build_card(title=f"🧲 《{query}》磁力/BT 源", elements=elements, template="purple")


def build_confirm_magnet_card(
    *,
    taskname: str,
    magnet_title: str,
    info_hash: str,
    recommended_category: str,
    categories: list[str],
    session_token: str,
    save_root: str = "/video",
    is_ed2k: bool = False,
) -> dict[str, Any]:
    """构建确认离线下载卡片：默认 ⚡ 迅雷高速下载（主）+ 🧲 qBittorrent（备）双引擎可选。"""
    target_path = f"{save_root.rstrip('/')}/{recommended_category}/{taskname}"
    if is_ed2k:
        source_line = "**链接类型**：电驴 ed2k（仅支持 NAS 迅雷加速下载）"
    elif info_hash:
        source_line = f"**磁力特征**：`btih:{info_hash[:16]}…`"
    else:
        source_line = "**磁力来源**：直接磁力链接"

    lines = [
        f"**资源名称**：{magnet_title[:90]}",
        f"**推荐归档目录**：`{target_path}`",
        source_line,
        f"\n**⚡ 方式一：迅雷高速下载（主推 · 吃会员加速，推荐分类：{recommended_category}）**",
    ]
    xunlei_buttons = [
        button(
            f"⚡ {cat}",
            {
                "action": "media.confirm_magnet",
                "token": session_token,
                "category": cat,
                "engine": "xunlei",
            },
            btn_type="primary" if cat == recommended_category else "default",
        )
        for cat in categories[:5]
    ]

    elements: list[dict[str, Any]] = [
        md_block("\n".join(lines)),
        action_row(xunlei_buttons, layout="flow"),
    ]

    if not is_ed2k:
        qb_buttons = [
            button(
                f"🧲 {cat}",
                {
                    "action": "media.confirm_magnet",
                    "token": session_token,
                    "category": cat,
                    "engine": "qb",
                },
                btn_type="default",
            )
            for cat in categories[:5]
        ]
        elements.append(md_block("**🧲 方式二：qBittorrent 备用（纯 P2P 免会员）**"))
        elements.append(action_row(qb_buttons, layout="flow"))

    elements.append(
        note_block("下载完成后文件直接落盘到 NAS /video 对应分类目录，StationOS 影院自动刮削可见")
    )
    return build_card(title=f"⚡ 确认下载：《{taskname}》", elements=elements, template="purple")


def build_magnet_pushed_card(
    *,
    taskname: str,
    save_path: str,
    magnet_title: str,
    engine: str = "xunlei",
    error: str = "",
    fallback_token: str = "",
    fallback_category: str = "",
    allow_qb_fallback: bool = True,
) -> dict[str, Any]:
    engine_label = "NAS 迅雷（会员高速）" if engine == "xunlei" else "NAS qBittorrent"
    engine_icon = "⚡" if engine == "xunlei" else "🧲"
    if error:
        actions: list[dict[str, Any]] = []
        if engine == "xunlei" and fallback_token and allow_qb_fallback:
            actions.append(
                button(
                    "🧲 改用 qBittorrent 下载",
                    {
                        "action": "media.confirm_magnet",
                        "token": fallback_token,
                        "category": fallback_category or "电视剧",
                        "engine": "qb",
                    },
                    btn_type="primary",
                )
            )
        elif engine == "qb" and fallback_token:
            actions.append(
                button(
                    "⚡ 改用迅雷下载",
                    {
                        "action": "media.confirm_magnet",
                        "token": fallback_token,
                        "category": fallback_category or "电视剧",
                        "engine": "xunlei",
                    },
                    btn_type="primary",
                )
            )
        actions.append(button("📥 查看下载列表", {"action": "media.bt_tasks"}))
        return build_card(
            title=f"❌ 《{taskname}》{engine_label}推送失败",
            elements=[
                md_block(f"**目标目录**：`{save_path}`\n**错误信息**：{error}"),
                action_row(actions, layout="flow"),
            ],
            template="red",
        )
    content = (
        f"**引擎**：{engine_icon} {engine_label}\n"
        f"**状态**：✅ 已提交离线下载\n"
        f"**资源**：{magnet_title[:80]}\n"
        f"**落盘目录**：`{save_path}`"
    )
    return build_card(
        title=f"{engine_icon} 《{taskname}》已开始下载",
        elements=[
            md_block(content),
            action_row(
                [
                    button("📥 查看下载进度", {"action": "media.bt_tasks"}, btn_type="primary"),
                    button("📋 我的夸克追更", {"action": "media.tasks"}),
                ],
                layout="flow",
            ),
            note_block("可随时发送「下载」或点上方按钮查看迅雷 & qB 实时进度"),
        ],
        template="green",
    )


def build_bt_tasks_card(
    torrents: list[dict[str, Any]],
    *,
    xunlei_tasks: list[dict[str, Any]] | None = None,
    xunlei_meta: dict[str, Any] | None = None,
    xunlei_error: str = "",
    error: str = "",
) -> dict[str, Any]:
    """构建统一离线下载进度卡片（同时展示 ⚡ NAS 迅雷 与 🧲 qBittorrent 任务）。"""
    xl_list = list(xunlei_tasks or [])
    qb_list = list(torrents or [])
    meta = xunlei_meta or {}
    total = len(xl_list) + len(qb_list)

    if error and xunlei_error and total == 0:
        return build_card(
            title="📥 NAS 离线下载进度",
            elements=[
                md_block(f"❌ 迅雷读取失败：{xunlei_error}\n❌ qBittorrent 读取失败：{error}"),
                action_row([button("🔄 重试刷新", {"action": "media.bt_tasks"})], layout="flow"),
            ],
            template="red",
        )

    sections: list[str] = []

    # 1. 迅雷区域
    xl_header = "**⚡ NAS 迅雷**"
    if meta.get("logged_in"):
        vip_badge = f" · 👑 VIP{meta.get('vip_level', '')}" if meta.get("is_vip") else ""
        xl_header = f"**⚡ NAS 迅雷**（{meta.get('username') or '已登录'}{vip_badge}）"
    if xunlei_error:
        sections.append(f"{xl_header}\n<font color='grey'>⚠️ {xunlei_error}</font>")
    elif meta and not meta.get("logged_in"):
        hint = meta.get("webui_hint") or "http://192.168.31.24:2345"
        sections.append(
            f"{xl_header}\n<font color='grey'>未扫码登录，浏览器打开 {hint} 用手机迅雷扫码即可启用会员高速下载</font>"
        )
    elif xl_list:
        xl_lines = [xl_header]
        for idx, t in enumerate(xl_list[:8], start=1):
            name = str(t.get("name") or "未命名任务")[:44]
            pct = float(t.get("progress_pct", 0.0))
            state_label = str(t.get("state_label") or "")
            size_str = str(t.get("size_str") or "0 B")
            speed_str = str(t.get("dlspeed_str") or "")
            speed_part = f" · {speed_str}" if speed_str and pct < 100 else ""
            xl_lines.append(f"**{idx}. {name}**\n{state_label} · **{pct:.1f}%** · {size_str}{speed_part}")
        sections.append("\n".join(xl_lines))
    else:
        sections.append(f"{xl_header}\n<font color='grey'>暂无下载任务</font>")

    # 2. qBittorrent 区域
    qb_header = "**🧲 qBittorrent（备用）**"
    if error:
        sections.append(f"{qb_header}\n<font color='grey'>⚠️ {error}</font>")
    elif qb_list:
        qb_lines = [qb_header]
        for idx, t in enumerate(qb_list[:8], start=1):
            name = str(t.get("name") or "解析中…")[:44]
            pct = float(t.get("progress_pct", 0.0))
            state_label = str(t.get("state_label") or "")
            size_str = str(t.get("size_str") or "0 B")
            speed_str = str(t.get("dlspeed_str") or "0 B/s")
            eta_str = str(t.get("eta_str") or "∞")
            save_path = str(t.get("save_path") or "")
            speed_part = f" · ⚡ {speed_str} · 剩余 {eta_str}" if pct < 100 and t.get("dlspeed", 0) > 0 else ""
            qb_lines.append(
                f"**{idx}. {name}**\n"
                f"{state_label} · **{pct:.1f}%** · {size_str}{speed_part}\n"
                f"<font color='grey'>目录：`{save_path}`</font>"
            )
        sections.append("\n".join(qb_lines))
    else:
        sections.append(f"{qb_header}\n<font color='grey'>暂无下载任务</font>")

    if total == 0:
        sections.append("搜片无夸克源时点「🧲 磁力下载」，或直接发送 `磁力 片名` / `magnet:?xt=...` / `ed2k://...` 即可推送下载。")

    return build_card(
        title=f"📥 NAS 离线下载进度（{total}）",
        elements=[
            md_block("\n\n".join(sections)),
            action_row(
                [
                    button("🔄 刷新进度", {"action": "media.bt_tasks"}, btn_type="primary"),
                    button("📋 夸克追更", {"action": "media.tasks"}),
                ],
                layout="flow",
            ),
            note_block("迅雷面板：http://192.168.31.24:2345 · qB 面板：http://192.168.31.24:8085"),
        ],
        template="purple" if total > 0 else "blue",
    )

