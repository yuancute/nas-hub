from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from app.config import Settings
from app.core.feishu import FeishuGateway
from app.core.models import CardActionEvent, CardActionResult, IncomingMessage, NotifyPayload
from app.plugins.media.cards import (
    build_confirm_save_card,
    build_loading_card,
    build_media_notify_card,
    build_search_results_card,
    build_task_saved_card,
    build_tasks_card,
    build_trending_card,
)
from app.plugins.media.qas_client import QASClient
from app.plugins.media.ranker import (
    RankedSource,
    clean_media_title,
    extract_quark_link,
    guess_media_category,
    rank_search_results,
)
from app.plugins.media.trending import TrendingItem, TrendingService
from app.storage import HubStorage

logger = logging.getLogger(__name__)

SEARCH_PREFIX_RE = re.compile(r"^(?:/?搜(?:索|片)?|/?找(?:片)?|/?追(?:剧|番|更)?|/?search)\s+(.+)$", re.IGNORECASE)

TRENDING_KEYWORDS: dict[str, list[str]] = {
    "上新": [],
    "/上新": [],
    "热门": [],
    "热播": [],
    "推荐": [],
    "新片推荐": [],
    "影视上新": [],
    "/trending": [],
    "新剧": ["tv"],
    "热剧": ["tv"],
    "电视剧": ["tv"],
    "新番": ["anime"],
    "动漫": ["anime"],
    "新动漫": ["anime"],
    "新电影": ["movie"],
    "热映": ["movie"],
    "电影": ["movie"],
    "新综艺": ["variety"],
    "综艺": ["variety"],
}

TASK_LIST_KEYWORDS = {"追更", "追更列表", "任务", "任务列表", "/tasks", "查看追更"}


def summarize_qas_output(lines: list[str]) -> list[str]:
    """从 quark-auto-save 运行日志中提取用户关心的关键进展行。"""
    important_tokens = ("✅", "❌", "📢", "同步", "转存", "重命名", "新增", "跳过", "失败", "alist_sync")
    picked = [line for line in lines if any(tok in line for tok in important_tokens)]
    if picked:
        return picked[-8:]
    return lines[-5:]


class MediaPlugin:
    """影视上新推荐 + 飞书影视追更插件。"""

    name = "media"
    channel = "media"

    def __init__(
        self,
        settings: Settings,
        storage: HubStorage,
        feishu: FeishuGateway,
        qas: QASClient | None = None,
        trending: TrendingService | None = None,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.feishu = feishu
        self.qas = qas or QASClient(settings)
        self.trending = trending or TrendingService()
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    # ---------- 消息匹配与路由 ----------

    def can_handle_message(self, msg: IncomingMessage, bound_channel: str | None) -> bool:
        text = msg.text.strip()
        if not text:
            return False
        low = text.lower()
        if extract_quark_link(text)[0]:
            return True
        if low in TRENDING_KEYWORDS or low in TASK_LIST_KEYWORDS:
            return True
        if SEARCH_PREFIX_RE.match(text):
            return True
        # 在已绑定 media 频道的群或话题内，直接发片名（非斜杠命令且长度适中）即可搜源
        if bound_channel == self.channel and not text.startswith("/") and 1 <= len(text) <= 32:
            return True
        return False

    async def handle_message(self, msg: IncomingMessage, bound_channel: str | None) -> bool:
        text = msg.text.strip()
        low = text.lower()
        reply_mid = msg.message_id if msg.chat_type == "group" else ""

        # 1. 转发夸克分享链接 → 自动解析 + 推荐正则 + 选分类卡片
        share_url, _ = extract_quark_link(text)
        if share_url:
            await self._handle_share_link(
                chat_id=msg.chat_id,
                root_id=msg.root_id,
                reply_to_message_id=reply_mid,
                share_url=share_url,
                raw_text=text,
            )
            return True

        # 2. 影视上新推荐
        if low in TRENDING_KEYWORDS:
            cats = TRENDING_KEYWORDS[low] or self.settings.trending_category_list
            await self._send_trending(
                chat_id=msg.chat_id,
                root_id=msg.root_id,
                reply_to_message_id=reply_mid,
                categories=cats,
                is_scheduled=False,
            )
            return True

        # 3. 查看追更任务列表
        if low in TASK_LIST_KEYWORDS:
            await self._send_task_list(
                chat_id=msg.chat_id,
                root_id=msg.root_id,
                reply_to_message_id=reply_mid,
            )
            return True

        # 4. 显式搜片命令
        m = SEARCH_PREFIX_RE.match(text)
        if m:
            query = m.group(1).strip()
            await self._handle_search_command(
                chat_id=msg.chat_id,
                root_id=msg.root_id,
                reply_to_message_id=reply_mid,
                query=query,
            )
            return True

        # 5. 已绑定影视频道内直接发片名
        if bound_channel == self.channel and not text.startswith("/") and 1 <= len(text) <= 32:
            await self._handle_search_command(
                chat_id=msg.chat_id,
                root_id=msg.root_id,
                reply_to_message_id=reply_mid,
                query=text,
            )
            return True

        return False

    # ---------- 卡片按钮回调（3 秒快返，耗时操作放后台更新） ----------

    def can_handle_card_action(self, event: CardActionEvent) -> bool:
        return event.action_id.startswith("media.")

    async def handle_card_action(self, event: CardActionEvent) -> CardActionResult:
        action = event.action_id
        val = event.value

        if action == "media.trending":
            cat = str(val.get("category") or "").strip().lower()
            cats = [cat] if cat else self.settings.trending_category_list
            self._spawn(
                self._bg_update_trending(
                    chat_id=event.chat_id,
                    message_id=event.open_message_id,
                    categories=cats,
                )
            )
            return CardActionResult(toast="正在拉取最新热播上新榜…", toast_type="info")

        if action == "media.tasks":
            self._spawn(
                self._bg_send_or_update_tasks(
                    chat_id=event.chat_id,
                    message_id=event.open_message_id,
                )
            )
            return CardActionResult(toast="正在加载追更任务列表…", toast_type="info")

        if action == "media.search":
            query = str(val.get("query") or "").strip()
            deep = bool(val.get("deep", False))
            hint_category = str(val.get("hint_category") or "").strip()
            if not query:
                return CardActionResult(toast="缺少搜索片名", toast_type="error")
            self._spawn(
                self._bg_search_and_send(
                    chat_id=event.chat_id,
                    query=query,
                    deep=deep,
                    hint_category=hint_category,
                )
            )
            return CardActionResult(
                toast=f"正在为《{query}》搜索并验活夸克源…",
                toast_type="info",
            )

        if action == "media.select_source":
            token = str(val.get("token") or "")
            idx = int(val.get("index", 0))
            session = self.storage.get_session(token)
            if not session:
                return CardActionResult(toast="该搜源结果已过期，请重新搜索", toast_type="warning")
            sources = session.get("sources") or []
            if idx < 0 or idx >= len(sources):
                return CardActionResult(toast="无效的源序号", toast_type="error")
            selected = sources[idx]
            self._spawn(
                self._bg_prepare_confirm_card(
                    chat_id=event.chat_id,
                    message_id=event.open_message_id,
                    query=str(session.get("query") or ""),
                    source=selected,
                    hint_category=str(session.get("hint_category") or ""),
                )
            )
            return CardActionResult(
                toast="正在读取分享目录并匹配最佳命名规则…",
                toast_type="info",
                updated_card=build_loading_card(
                    "正在解析分享源",
                    f"正在读取 **{selected.get('title', '')}** 的文件清单并自动匹配正则…",
                ),
            )

        if action == "media.confirm_save":
            token = str(val.get("token") or "")
            category = str(val.get("category") or "电视剧").strip()
            session = self.storage.get_session(token)
            if not session:
                return CardActionResult(toast="确认卡片已过期，请重新选源", toast_type="warning")
            taskname = str(session.get("taskname") or "未命名")
            self._spawn(
                self._bg_create_and_run_task(
                    chat_id=event.chat_id,
                    message_id=event.open_message_id,
                    session=session,
                    category=category,
                )
            )
            return CardActionResult(
                toast=f"正在将《{taskname}》入库到「{category}」并启动同步…",
                toast_type="info",
                updated_card=build_loading_card(
                    f"正在入库《{taskname}》",
                    f"目标分类：**{category}** · 正在创建任务、转存夸克并提交同步到本地 `/video`…",
                ),
            )

        if action == "media.run_task":
            idx = int(val.get("index", -1))
            taskname = str(val.get("taskname") or "")
            self._spawn(
                self._bg_run_existing_task(
                    chat_id=event.chat_id,
                    index=idx,
                    taskname=taskname,
                )
            )
            return CardActionResult(
                toast=f"已触发《{taskname or '任务'}》立即同步，完成后汇报结果…",
                toast_type="info",
            )

        return CardActionResult(toast=f"未知影视按钮：{action}", toast_type="warning")

    # ---------- Webhook 通知卡片定制 ----------

    def build_notify_card(self, payload: NotifyPayload) -> dict[str, Any] | None:
        if payload.channel != self.channel:
            return None
        return build_media_notify_card(payload)

    # ---------- 定时任务：每日影视上新推荐 ----------

    async def push_scheduled_trending(self, targets: list[tuple[str, str]]) -> dict[str, Any]:
        """定时推送各大平台热播上新推荐（自动过滤近期已推过的片单）。"""
        if not targets:
            logger.info("影视频道暂无绑定推送目标，跳过本次定时上新推荐")
            return {"pushed": 0, "reason": "no_target_bound"}

        categories = self.settings.trending_category_list
        limit = self.settings.media_trending_limit_per_category
        dedup_days = self.settings.media_trending_dedup_days

        # 先拉取候选池
        raw_digest: dict[str, list[TrendingItem]] = {}
        all_keys: list[str] = []
        for cat in categories:
            items = await self.trending.fetch_category(cat, limit=max(limit * 3, 15))
            if items:
                raw_digest[cat] = items
                all_keys.extend(it.item_key for it in items)

        unseen_keys = self.storage.filter_unseen_trending(all_keys, dedup_days=dedup_days)
        filtered_digest: dict[str, list[TrendingItem]] = {}
        to_mark: list[tuple[str, str, str]] = []
        for cat, items in raw_digest.items():
            picked = [it for it in items if it.item_key in unseen_keys][:limit]
            if picked:
                filtered_digest[cat] = picked
                to_mark.extend((it.item_key, it.category, it.title) for it in picked)

        if not filtered_digest:
            logger.info("本次上新榜全部命中近期去重记录，静默跳过不打扰")
            return {"pushed": 0, "reason": "all_seen"}

        card = build_trending_card(filtered_digest, is_scheduled=True)
        delivered = 0
        for chat_id, root_id in targets:
            msg_id = await self.feishu.send_card(chat_id=chat_id, card=card, root_id=root_id)
            if msg_id is not None or not self.feishu.is_configured:
                delivered += 1

        if delivered > 0:
            self.storage.mark_trending_pushed(to_mark)

        return {"pushed": delivered, "items": len(to_mark)}

    # ---------- 内部执行流 ----------

    async def _send_trending(
        self,
        chat_id: str,
        root_id: str,
        reply_to_message_id: str,
        categories: list[str],
        is_scheduled: bool = False,
    ) -> None:
        digest = await self.trending.fetch_digest(
            categories=categories,
            limit_per_category=self.settings.media_trending_limit_per_category,
        )
        card = build_trending_card(
            digest,
            is_scheduled=is_scheduled,
            categories_requested=categories,
        )
        await self.feishu.send_card(
            chat_id=chat_id,
            card=card,
            root_id=root_id,
            reply_to_message_id=reply_to_message_id,
        )

    async def _bg_update_trending(
        self,
        chat_id: str,
        message_id: str,
        categories: list[str],
    ) -> None:
        digest = await self.trending.fetch_digest(
            categories=categories,
            limit_per_category=self.settings.media_trending_limit_per_category,
        )
        card = build_trending_card(digest, is_scheduled=False, categories_requested=categories)
        if not await self.feishu.update_card(message_id, card):
            await self.feishu.send_card(chat_id=chat_id, card=card)

    async def _send_task_list(
        self,
        chat_id: str,
        root_id: str = "",
        reply_to_message_id: str = "",
    ) -> None:
        try:
            data = await self.qas.get_data()
            tasklist = data.get("tasklist") or []
            card = build_tasks_card(tasklist)
        except Exception as exc:
            card = build_task_saved_card(
                taskname="追更列表",
                savepath="",
                regex_label="",
                summary_lines=[],
                error=f"读取 Quark-Auto-Save 任务列表失败：{exc}",
            )
        await self.feishu.send_card(
            chat_id=chat_id,
            card=card,
            root_id=root_id,
            reply_to_message_id=reply_to_message_id,
        )

    async def _bg_send_or_update_tasks(self, chat_id: str, message_id: str) -> None:
        try:
            data = await self.qas.get_data()
            card = build_tasks_card(data.get("tasklist") or [])
        except Exception as exc:
            card = build_task_saved_card(
                taskname="追更列表",
                savepath="",
                regex_label="",
                summary_lines=[],
                error=f"读取任务失败：{exc}",
            )
        await self.feishu.send_card(chat_id=chat_id, card=card)

    async def _handle_search_command(
        self,
        chat_id: str,
        root_id: str,
        reply_to_message_id: str,
        query: str,
        deep: bool = False,
        hint_category: str = "",
    ) -> None:
        placeholder_id = await self.feishu.send_card(
            chat_id=chat_id,
            card=build_loading_card(
                f"正在搜索《{query}》",
                "正在调 PanSou 聚合搜索夸克源并验证链接存活，请稍候几秒…",
            ),
            root_id=root_id,
            reply_to_message_id=reply_to_message_id,
        )
        card = await self._search_and_build_card(query=query, deep=deep, hint_category=hint_category)
        if placeholder_id and await self.feishu.update_card(placeholder_id, card):
            return
        await self.feishu.send_card(
            chat_id=chat_id,
            card=card,
            root_id=root_id,
            reply_to_message_id=reply_to_message_id,
        )

    async def _bg_search_and_send(
        self,
        chat_id: str,
        query: str,
        deep: bool = False,
        hint_category: str = "",
    ) -> None:
        card = await self._search_and_build_card(query=query, deep=deep, hint_category=hint_category)
        await self.feishu.send_card(chat_id=chat_id, card=card)

    async def _search_and_build_card(
        self,
        query: str,
        deep: bool = False,
        hint_category: str = "",
    ) -> dict[str, Any]:
        raw_items = await self.qas.search_sources(query=query, deep=deep)
        ranked = rank_search_results(raw_items, query=query, limit=8)
        verified_top = await self._verify_top_sources(ranked, max_return=5)
        token = self.storage.create_session(
            plugin=self.name,
            payload={
                "query": query,
                "hint_category": hint_category,
                "sources": [
                    {
                        "title": s.title,
                        "shareurl": s.shareurl,
                        "pwd_id": s.pwd_id,
                        "file_count": s.file_count,
                        "dir_count": s.dir_count,
                        "sample_names": s.sample_names,
                    }
                    for s in verified_top
                ],
            },
        )
        return build_search_results_card(
            query=query,
            sources=verified_top,
            session_token=token,
            hint_category=hint_category,
        )

    async def _verify_top_sources(
        self,
        candidates: list[RankedSource],
        max_return: int = 5,
    ) -> list[RankedSource]:
        """并发验活前 8 条夸克链接，过滤失效链并提取真实文件数与样本名。"""
        if not candidates:
            return []

        async def _probe(src: RankedSource) -> RankedSource | None:
            try:
                detail = await self.qas.get_share_detail(src.shareurl)
                if not detail.get("success"):
                    return None
                items = (detail.get("data") or {}).get("list") or []
                if not items:
                    return None
                src.verified = True
                src.dir_count = sum(1 for f in items if f.get("dir"))
                src.file_count = sum(1 for f in items if not f.get("dir"))
                src.sample_names = [
                    str(f.get("file_name") or "")
                    for f in items[:3]
                    if f.get("file_name")
                ]
                return src
            except Exception as exc:
                logger.debug("验活夸克链接失败 %s: %s", src.pwd_id, exc)
                return None

        probed = await asyncio.gather(*[_probe(c) for c in candidates], return_exceptions=False)
        alive = [item for item in probed if item is not None]
        if alive:
            return alive[:max_return]
        # 若 QAS 暂时不可达，退化返回未验活的候选列表，避免完全空白
        return candidates[:max_return]

    async def _handle_share_link(
        self,
        chat_id: str,
        root_id: str,
        reply_to_message_id: str,
        share_url: str,
        raw_text: str,
    ) -> None:
        fallback_name = clean_media_title(raw_text.replace(share_url, "").strip(), fallback="")
        card = await self._build_confirm_card_for_url(
            share_url=share_url,
            query_hint=fallback_name,
            hint_category="",
        )
        await self.feishu.send_card(
            chat_id=chat_id,
            card=card,
            root_id=root_id,
            reply_to_message_id=reply_to_message_id,
        )

    async def _bg_prepare_confirm_card(
        self,
        chat_id: str,
        message_id: str,
        query: str,
        source: dict[str, Any],
        hint_category: str = "",
    ) -> None:
        card = await self._build_confirm_card_for_url(
            share_url=str(source.get("shareurl") or ""),
            query_hint=query or str(source.get("title") or ""),
            hint_category=hint_category,
        )
        if not await self.feishu.update_card(message_id, card):
            await self.feishu.send_card(chat_id=chat_id, card=card)

    async def _build_confirm_card_for_url(
        self,
        share_url: str,
        query_hint: str = "",
        hint_category: str = "",
    ) -> dict[str, Any]:
        try:
            detail = await self.qas.get_share_detail(share_url)
        except Exception as exc:
            return build_task_saved_card(
                taskname=query_hint or "分享链接",
                savepath="",
                regex_label="",
                summary_lines=[],
                error=f"无法连接 Quark-Auto-Save 解析链接：{exc}",
            )

        if not detail.get("success"):
            err = ((detail.get("data") or {}).get("error")) or detail.get("message") or "分享链接无效或已过期"
            return build_task_saved_card(
                taskname=query_hint or "分享链接",
                savepath="",
                regex_label="",
                summary_lines=[],
                error=str(err),
            )

        data = detail.get("data") or {}
        items = data.get("list") or []
        share_title = str((data.get("share") or {}).get("title") or "")
        first_dir_name = next((str(f.get("file_name") or "") for f in items if f.get("dir")), "")
        taskname = clean_media_title(query_hint or share_title or first_dir_name, fallback="未命名影视")

        file_names = [str(f.get("file_name") or "") for f in items if f.get("file_name")]
        dir_count = sum(1 for f in items if f.get("dir"))
        file_count = sum(1 for f in items if not f.get("dir"))

        # 读取 QAS 配置检查是否已有同名任务 & 获取正则推荐
        qas_data: dict[str, Any] = {}
        try:
            qas_data = await self.qas.get_data()
        except Exception:
            qas_data = {}

        magic_regex = qas_data.get("magic_regex") or {}
        existing_tasks = qas_data.get("tasklist") or []
        replace_existing = any(
            str(t.get("taskname") or "").strip().lower() == taskname.lower()
            for t in existing_tasks
        )

        pattern, replace, regex_label = "", "", "保持原文件名"
        try:
            rec = await self.qas.recommend_regex(
                files=file_names,
                taskname=taskname,
                magic_regex=magic_regex,
            )
            if rec:
                pattern = str(rec.get("pattern") or "")
                replace = str(rec.get("replace") or "")
                regex_label = str(rec.get("label") or rec.get("preset_name") or ("自动匹配规则" if pattern else "保持原文件名"))
        except Exception as exc:
            logger.debug("正则推荐失败（使用默认）: %s", exc)

        recommended_category = hint_category or guess_media_category(f"{taskname} {share_title}")
        if recommended_category not in self.settings.category_list:
            recommended_category = self.settings.category_list[0]

        token = self.storage.create_session(
            plugin=self.name,
            payload={
                "taskname": taskname,
                "shareurl": share_url,
                "pattern": pattern,
                "replace": replace,
                "regex_label": regex_label,
                "replace_existing": replace_existing,
            },
        )
        return build_confirm_save_card(
            taskname=taskname,
            shareurl=share_url,
            file_count=file_count,
            dir_count=dir_count,
            sample_names=file_names[:5],
            regex_label=regex_label,
            recommended_category=recommended_category,
            categories=self.settings.category_list,
            session_token=token,
            replace_existing=replace_existing,
        )

    async def _bg_create_and_run_task(
        self,
        chat_id: str,
        message_id: str,
        session: dict[str, Any],
        category: str,
    ) -> None:
        taskname = str(session.get("taskname") or "未命名影视")
        shareurl = str(session.get("shareurl") or "")
        pattern = str(session.get("pattern") or "")
        replace = str(session.get("replace") or "")
        regex_label = str(session.get("regex_label") or "保持原文件名")

        try:
            qas_data = await self.qas.get_data()
            default_plugins = qas_data.get("task_plugins_config_default") or {}
            tasklist = list(qas_data.get("tasklist") or [])

            existing_idx = next(
                (i for i, t in enumerate(tasklist) if str(t.get("taskname") or "").strip().lower() == taskname.lower()),
                -1,
            )
            task = self.qas.build_task_payload(
                taskname=taskname,
                shareurl=shareurl,
                category=category,
                pattern=pattern,
                replace=replace,
                default_plugins=default_plugins,
            )

            is_update = False
            if existing_idx >= 0:
                # 已有同名任务 → 原地换源并清掉失效标记
                merged = dict(tasklist[existing_idx])
                merged["shareurl"] = shareurl
                merged["savepath"] = task["savepath"]
                merged.pop("shareurl_ban", None)
                if pattern:
                    merged["pattern"] = pattern
                    merged["replace"] = replace
                merged_add = dict(merged.get("addition") or {})
                alist_cfg = dict(merged_add.get("alist_sync") or {})
                alist_cfg["enable"] = True
                merged_add["alist_sync"] = alist_cfg
                merged["addition"] = merged_add
                tasklist[existing_idx] = merged
                res = await self.qas.update_tasklist(tasklist)
                if not res.get("success"):
                    raise RuntimeError(res.get("message") or "更新任务失败")
                task = merged
                is_update = True
            else:
                res = await self.qas.add_task(task)
                if not res.get("success"):
                    raise RuntimeError(res.get("message") or "创建任务失败")

            output_lines = await self.qas.run_task_now(task)
            summary = summarize_qas_output(output_lines)
            card = build_task_saved_card(
                taskname=taskname,
                savepath=task["savepath"],
                regex_label=regex_label,
                summary_lines=summary,
                is_update=is_update,
            )
        except Exception as exc:
            logger.exception("创建/执行影视追更任务失败: %s", exc)
            card = build_task_saved_card(
                taskname=taskname,
                savepath=f"/{category}/{taskname}",
                regex_label=regex_label,
                summary_lines=[],
                error=str(exc),
            )

        if not await self.feishu.update_card(message_id, card):
            await self.feishu.send_card(chat_id=chat_id, card=card)

    async def _bg_run_existing_task(
        self,
        chat_id: str,
        index: int,
        taskname: str,
    ) -> None:
        try:
            qas_data = await self.qas.get_data()
            tasklist = qas_data.get("tasklist") or []
            target = None
            if 0 <= index < len(tasklist) and (not taskname or tasklist[index].get("taskname") == taskname):
                target = tasklist[index]
            else:
                target = next((t for t in tasklist if t.get("taskname") == taskname), None)
            if not target:
                await self.feishu.send_text(chat_id, f"❌ 未找到追更任务：{taskname}")
                return
            lines = await self.qas.run_task_now(target)
            summary = summarize_qas_output(lines)
            card = build_task_saved_card(
                taskname=str(target.get("taskname") or taskname),
                savepath=str(target.get("savepath") or ""),
                regex_label="沿用任务配置",
                summary_lines=summary,
                is_update=True,
            )
            await self.feishu.send_card(chat_id=chat_id, card=card)
        except Exception as exc:
            await self.feishu.send_text(chat_id, f"❌ 运行任务《{taskname}》失败：{exc}")
