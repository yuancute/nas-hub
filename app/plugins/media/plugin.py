from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

from app.config import Settings
from app.core.feishu import FeishuGateway
from app.core.models import CardActionEvent, CardActionResult, IncomingMessage, NotifyPayload
from app.plugins.media.cards import (
    build_bt_tasks_card,
    build_confirm_magnet_card,
    build_confirm_save_card,
    build_loading_card,
    build_magnet_pushed_card,
    build_magnet_results_card,
    build_media_notify_card,
    build_search_results_card,
    build_task_saved_card,
    build_tasks_card,
    build_trending_card,
)
from app.plugins.media.qb_client import QBittorrentClient
from app.plugins.media.qas_client import (
    BUILTIN_AUTO_PRESETS,
    EPISODIC_CATEGORIES,
    QASClient,
    default_preset_for_category,
)
from app.plugins.media.ranker import (
    RankedSource,
    analyze_video_files,
    clean_media_title,
    expand_search_queries,
    extract_ed2k_link,
    extract_magnet_hash,
    extract_magnet_link,
    extract_quark_link,
    extract_season_folder_number,
    guess_media_category,
    is_audio_or_book_filename,
    is_literal_query_match,
    is_unrelated_short_drama,
    is_video_filename,
    matches_query_content,
    rank_magnet_results,
    rank_search_results,
    rescore_verified_source,
    strip_trailing_season_tag,
)
from app.plugins.media.cloud_probe import verify_other_cloud_links
from app.plugins.media.trending import (
    TrendingItem,
    TrendingService,
    get_category_meta,
    normalize_title_key,
)
from app.plugins.media.xunlei_client import XunleiClient, XunleiClientError
from app.storage import HubStorage

logger = logging.getLogger(__name__)

SEARCH_PREFIX_RE = re.compile(r"^(?:/?搜(?:索|片)?|/?找(?:片)?|/?追(?:剧|番|更)?|/?search)\s+(.+)$", re.IGNORECASE)
MAGNET_SEARCH_PREFIX_RE = re.compile(r"^(?:/?磁力|/?种子|/?bt|/?magnet)\s+(.+)$", re.IGNORECASE)

TRENDING_KEYWORDS: dict[str, list[str]] = {
    "上新": [],
    "/上新": [],
    "热门": [],
    "热播": [],
    "推荐": [],
    "总览": [],
    "精选总览": [],
    "8类总览": [],
    "新片推荐": [],
    "影视上新": [],
    "/trending": [],
    "国产剧": ["cn_tv"],
    "国剧": ["cn_tv"],
    "新剧": ["cn_tv"],
    "热剧": ["cn_tv"],
    "电视剧": ["cn_tv"],
    "港剧": ["hk_tv"],
    "香港剧": ["hk_tv"],
    "tvb": ["hk_tv"],
    "美剧": ["us_tv"],
    "英美剧": ["us_tv"],
    "欧美剧": ["us_tv"],
    "韩剧": ["kr_tv"],
    "国漫": ["cn_anime"],
    "国产动漫": ["cn_anime"],
    "动漫": ["cn_anime"],
    "新动漫": ["cn_anime"],
    "日番": ["jp_anime"],
    "日漫": ["jp_anime"],
    "新番": ["jp_anime"],
    "日本动漫": ["jp_anime"],
    "新电影": ["movie"],
    "新片": ["movie"],
    "热映": ["movie"],
    "电影": ["movie"],
    "新综艺": ["variety"],
    "综艺": ["variety"],
}

TASK_LIST_KEYWORDS = {"追更", "追更列表", "任务", "任务列表", "/tasks", "查看追更"}
BT_TASK_LIST_KEYWORDS = {"下载", "下载进度", "下载列表", "磁力任务", "bt", "/bt", "/downloads"}


@dataclass
class ProbeSummary:
    alive_sources: list[RankedSource]
    probed_total: int = 0
    filtered_dead: int = 0
    filtered_mismatch: int = 0
    probe_error: str = ""
    probed_pwd_ids: list[str] = field(default_factory=list)


@dataclass
class ShareScanResult:
    videos: list[str]
    sub_dirs: list[str]
    non_video_files: list[str]
    audio_book_count: int = 0
    has_unscanned_dirs: bool = False


def summarize_qas_output(lines: list[str]) -> list[str]:
    """从 quark-auto-save 运行日志中提取用户关心的关键进展行。"""
    important_tokens = ("✅", "❌", "📢", "同步", "转存", "重命名", "新增", "跳过", "失败", "alist_sync")
    picked = [line for line in lines if any(tok in line for tok in important_tokens)]
    if picked:
        return picked[-8:]
    return lines[-5:]


def detect_qas_execution_warning(lines: list[str], *, is_update: bool = False) -> str:
    """分析 QAS 运行输出，若出现同步失败或新建任务 0 转存则返回可读告警，否则返回空字符串。"""
    joined = "\n".join(lines)
    if "获取夸克文件列表失败" in joined:
        if "没有新的转存任务" in joined:
            return "未匹配到可转存的视频文件，夸克目录为空导致同步列表读取失败"
        return "Alist 获取夸克目录列表失败（可稍后刷新或重试同步）"
    if any(tok in joined for tok in ("❌", "转存失败", "同步失败", "分享已失效", "链接已失效")):
        return "执行过程中出现异常，请核对下方日志摘要"
    has_saved = any(tok in joined for tok in ("添加追更", "重命名：", "Alist创建任务成功", "新增"))
    if not is_update and "没有新的转存任务" in joined and not has_saved:
        return "本次未匹配到任何可转存的新文件，建议检查原链接内容"
    return ""


def summarize_transfer_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """将 QAS /preview_transfer_plan 的只读预演结果压缩为飞书卡片可读的目录/文件概述。"""
    if not isinstance(plan, dict) or not isinstance(plan.get("summary"), dict):
        return {"available": False}

    summary = plan["summary"]
    items = plan.get("items") or []
    quark_base = str(summary.get("quark_base") or "").rstrip("/")
    nas_base = str(summary.get("nas_base") or "").rstrip("/")

    folder_counter: dict[str, int] = {}
    rename_samples: list[str] = []
    skip_reason_counter: dict[str, int] = {}

    for it in items:
        if not isinstance(it, dict):
            continue
        status = str(it.get("status") or "")
        if status == "transfer":
            qdir = str(it.get("quark_dir") or "").rstrip("/")
            if quark_base and qdir.startswith(quark_base):
                rel_dir = qdir[len(quark_base):].lstrip("/") or "根目录"
            else:
                rel_dir = qdir.rsplit("/", 1)[-1] if qdir else "根目录"
            folder_counter[rel_dir] = folder_counter.get(rel_dir, 0) + 1

            if len(rename_samples) < 5:
                src_name = str(it.get("file_name") or it.get("source_path") or "").strip()
                dst_name = str(it.get("final_name") or src_name).strip()
                dst_rel = f"{rel_dir}/{dst_name}" if rel_dir != "根目录" else dst_name
                if src_name and dst_name and src_name != dst_name:
                    rename_samples.append(f"`{src_name}` → `{dst_rel}`")
                else:
                    rename_samples.append(f"`{dst_rel}`")
        elif status == "skipped":
            reason = str(it.get("reason") or "已跳过").strip()
            skip_reason_counter[reason] = skip_reason_counter.get(reason, 0) + 1

    folder_counts = sorted(folder_counter.items(), key=lambda x: x[0])
    skip_reasons = [
        f"{reason}（{cnt}项）"
        for reason, cnt in sorted(skip_reason_counter.items(), key=lambda x: -x[1])[:3]
    ]

    return {
        "available": True,
        "transfer_count": int(summary.get("transfer_count") or 0),
        "skipped_count": int(summary.get("skipped_count") or 0),
        "dir_skipped_count": int(summary.get("dir_skipped_count") or 0),
        "conflict_count": int(summary.get("conflict_count") or 0),
        "quark_base": quark_base,
        "nas_base": nas_base,
        "folder_counts": folder_counts,
        "rename_samples": rename_samples,
        "skip_reasons": skip_reasons,
        "truncated": bool(summary.get("truncated")),
    }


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
        qb: QBittorrentClient | None = None,
        xunlei: XunleiClient | None = None,
        cloud_prober: Any = None,
        deep_catchup_delay: float = 2.5,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.feishu = feishu
        self.qas = qas or QASClient(settings)
        self.trending = trending or TrendingService(
            default_recent_days=settings.media_trending_recent_days,
            default_min_rating=settings.media_trending_min_rating,
        )
        self.qb = qb or QBittorrentClient(settings)
        self.xunlei = xunlei or XunleiClient(settings)
        self.cloud_prober = cloud_prober or verify_other_cloud_links
        self.deep_catchup_delay = deep_catchup_delay
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                logger.exception("后台影视任务执行异常: %s", exc, exc_info=exc)

        task.add_done_callback(_done)
        return task

    def _reply_context_for_action(self, event: CardActionEvent) -> tuple[str, str]:
        """
        为卡片按钮回调计算回复上下文 (root_id, reply_to_message_id)：
        在飞书话题群中，直接回复被点击卡片的 open_message_id 并开启 reply_in_thread，
        可以让新推送的搜源/任务卡片严格留在当前固定话题内，不再在群外新建独立话题；
        单聊场景下 FeishuGateway 会自动降级为普通回复。
        """
        reply_to = (event.open_message_id or "").strip()
        bound_root = ""
        for route in self.storage.get_targets_for_channel(self.channel):
            if route.chat_id == event.chat_id and route.root_id:
                bound_root = route.root_id
                break
        root_id = bound_root or reply_to
        return root_id, reply_to

    # ---------- 消息匹配与路由 ----------

    def can_handle_message(self, msg: IncomingMessage, bound_channel: str | None) -> bool:
        text = msg.text.strip()
        if not text:
            return False
        low = text.lower()
        if extract_quark_link(text)[0] or extract_magnet_link(text) or extract_ed2k_link(text):
            return True
        if low in TRENDING_KEYWORDS or low in TASK_LIST_KEYWORDS or low in BT_TASK_LIST_KEYWORDS:
            return True
        if SEARCH_PREFIX_RE.match(text) or MAGNET_SEARCH_PREFIX_RE.match(text):
            return True
        if bound_channel == self.channel and not text.startswith("/") and 1 <= len(text) <= 32:
            return True
        return False

    async def handle_message(self, msg: IncomingMessage, bound_channel: str | None) -> bool:
        text = msg.text.strip()
        low = text.lower()
        reply_mid = msg.message_id if msg.chat_type == "group" else ""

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

        magnet_url = extract_magnet_link(text) or extract_ed2k_link(text)
        if magnet_url:
            await self._handle_magnet_link(
                chat_id=msg.chat_id,
                root_id=msg.root_id,
                reply_to_message_id=reply_mid,
                magnet_url=magnet_url,
                raw_text=text,
            )
            return True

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

        if low in TASK_LIST_KEYWORDS:
            await self._send_task_list(
                chat_id=msg.chat_id,
                root_id=msg.root_id,
                reply_to_message_id=reply_mid,
            )
            return True

        if low in BT_TASK_LIST_KEYWORDS:
            await self._send_bt_tasks(
                chat_id=msg.chat_id,
                root_id=msg.root_id,
                reply_to_message_id=reply_mid,
            )
            return True

        mm = MAGNET_SEARCH_PREFIX_RE.match(text)
        if mm:
            query = mm.group(1).strip()
            await self._handle_magnet_search_command(
                chat_id=msg.chat_id,
                root_id=msg.root_id,
                reply_to_message_id=reply_mid,
                query=query,
            )
            return True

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
        root_id, reply_mid = self._reply_context_for_action(event)

        if action == "media.trending":
            cat = str(val.get("category") or "").strip().lower()
            try:
                page = max(1, int(str(val.get("page") or "1").strip()))
            except (TypeError, ValueError):
                page = 1
            cats = [cat] if cat else self.settings.trending_category_list

            # 翻页或切回已缓存分类时，池数据已在内存（<30ms），直接通过回调响应同步返回 updated_card，
            # 彻底避免后台 patch 与飞书卡片回调响应竞态导致翻页无响应。
            is_warm = hasattr(self.trending, "has_cached_pool") and all(
                self.trending.has_cached_pool(
                    c,
                    recent_days=self.settings.media_trending_recent_days,
                    min_rating=self.settings.media_trending_min_rating,
                )
                for c in cats
            )
            if is_warm:
                try:
                    card = await asyncio.wait_for(
                        self.build_trending_card_for_request(
                            categories=cats,
                            page=page,
                            is_scheduled=False,
                        ),
                        timeout=1.8,
                    )
                    if cat:
                        meta = get_category_meta(cat)
                        done_toast = f"{meta['label']} · 第 {page} 页" if page > 1 else f"已切换到 {meta['label']}（第 1 页）"
                    else:
                        done_toast = "已切换到精选总览"
                    return CardActionResult(toast=done_toast, toast_type="info", updated_card=card)
                except Exception as exc:
                    logger.warning("同步构建已缓存上新卡片失败，降级后台更新: %s", exc)

            self._spawn(
                self._bg_update_trending(
                    chat_id=event.chat_id,
                    message_id=event.open_message_id,
                    categories=cats,
                    page=page,
                    root_id=root_id,
                    reply_to_message_id=reply_mid,
                )
            )
            toast_msg = f"正在加载第 {page} 页…" if cat and page > 1 else "正在拉取最新国内平台热播榜…"
            return CardActionResult(toast=toast_msg, toast_type="info")

        if action == "media.tasks":
            self._spawn(
                self._bg_send_or_update_tasks(
                    chat_id=event.chat_id,
                    message_id=event.open_message_id,
                    root_id=root_id,
                    reply_to_message_id=reply_mid,
                )
            )
            return CardActionResult(toast="正在加载追更任务列表…", toast_type="info")

        if action == "media.bt_tasks":
            self._spawn(
                self._bg_send_or_update_bt_tasks(
                    chat_id=event.chat_id,
                    message_id=event.open_message_id,
                    root_id=root_id,
                    reply_to_message_id=reply_mid,
                )
            )
            return CardActionResult(toast="正在查询 NAS 迅雷 & qBittorrent 下载进度…", toast_type="info")

        if action == "media.search":
            query = str(val.get("query") or "").strip()
            deep = bool(val.get("deep", False))
            hint_category = str(val.get("hint_category") or "").strip()
            expected_episodes = int(val.get("expected_episodes") or 0)
            episodes_badge = str(val.get("episodes_badge") or "").strip()
            prev_token = str(val.get("prev_token") or "").strip()
            if not query:
                return CardActionResult(toast="缺少搜索片名", toast_type="error")
            exclude_pwd_ids: set[str] = set()
            if deep and prev_token:
                prev_session = self.storage.get_session(prev_token)
                if prev_session:
                    exclude_pwd_ids = {
                        str(pid) for pid in (prev_session.get("seen_pwd_ids") or []) if pid
                    }
            self._spawn(
                self._bg_search_and_send(
                    chat_id=event.chat_id,
                    query=query,
                    deep=deep,
                    hint_category=hint_category,
                    expected_episodes=expected_episodes,
                    episodes_badge=episodes_badge,
                    exclude_pwd_ids=exclude_pwd_ids or None,
                    root_id=root_id,
                    reply_to_message_id=reply_mid,
                )
            )
            toast_msg = (
                f"正在深度翻找《{query}》更多有效夸克源（跳过上轮已探测并按需扩词）…"
                if deep
                else f"正在为《{query}》搜索并实测有效夸克源…"
            )
            return CardActionResult(
                toast=toast_msg,
                toast_type="info",
            )

        if action == "media.search_magnet":
            query = str(val.get("query") or "").strip()
            hint_category = str(val.get("hint_category") or "").strip()
            if not query:
                return CardActionResult(toast="缺少搜索片名", toast_type="error")
            self._spawn(
                self._bg_search_magnet_and_send(
                    chat_id=event.chat_id,
                    query=query,
                    hint_category=hint_category,
                    root_id=root_id,
                    reply_to_message_id=reply_mid,
                )
            )
            return CardActionResult(
                toast=f"正在为《{query}》搜索磁力/BT 与其他网盘兜底源…",
                toast_type="info",
            )

        if action == "media.select_magnet":
            token = str(val.get("token") or "")
            idx = int(val.get("index", 0))
            session = self.storage.get_session(token)
            if not session:
                return CardActionResult(toast="该磁力搜索结果已过期，请重新搜索", toast_type="warning")
            magnets = session.get("magnets") or []
            if idx < 0 or idx >= len(magnets):
                return CardActionResult(toast="无效的磁力序号", toast_type="error")
            selected = magnets[idx]
            card = self._build_confirm_magnet_card_for_item(
                query=str(session.get("query") or ""),
                magnet=str(selected.get("magnet") or ""),
                magnet_title=str(selected.get("title") or ""),
                info_hash=str(selected.get("info_hash") or ""),
                hint_category=str(session.get("hint_category") or ""),
            )
            return CardActionResult(
                toast="请选择下载引擎（迅雷主推 / qB 备用）与分类目录",
                toast_type="info",
                updated_card=card,
            )

        if action == "media.confirm_magnet":
            token = str(val.get("token") or "")
            category = str(val.get("category") or "电视剧").strip()
            engine = str(val.get("engine") or "xunlei").strip().lower()
            if engine not in {"xunlei", "qb"}:
                engine = "xunlei"
            session = self.storage.get_session(token)
            if not session:
                return CardActionResult(toast="确认卡片已过期，请重新选择磁力源", toast_type="warning")
            taskname = str(session.get("taskname") or "未命名")
            engine_name = "NAS 迅雷" if engine == "xunlei" else "NAS qBittorrent"
            self._spawn(
                self._bg_confirm_magnet_download(
                    chat_id=event.chat_id,
                    message_id=event.open_message_id,
                    session=session,
                    session_token=token,
                    category=category,
                    engine=engine,
                    root_id=root_id,
                    reply_to_message_id=reply_mid,
                )
            )
            return CardActionResult(
                toast=f"正在推送《{taskname}》到 {engine_name}…",
                toast_type="info",
                updated_card=build_loading_card(
                    f"正在推送《{taskname}》",
                    f"引擎：**{engine_name}** · 分类：**{category}** · 正在提交下载任务…",
                ),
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
                    root_id=root_id,
                    reply_to_message_id=reply_mid,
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
                    root_id=root_id,
                    reply_to_message_id=reply_mid,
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
                    root_id=root_id,
                    reply_to_message_id=reply_mid,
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

    async def _get_tracked_task_titles(self) -> set[str]:
        """读取 QAS 当前追更任务名，用于在推荐卡片中标记/跳过已在追的剧集。"""
        try:
            data = await self.qas.get_data()
            tasks = data.get("tasklist") or []
            return {
                str(t.get("taskname") or "").strip()
                for t in tasks
                if isinstance(t, dict) and str(t.get("taskname") or "").strip()
            }
        except Exception as exc:
            logger.debug("读取 QAS 追更列表用于上新去重跳过失败（忽略）: %s", exc)
            return set()

    async def push_scheduled_trending(self, targets: list[tuple[str, str]]) -> dict[str, Any]:
        """定时推送方案 A：8 大品类近 30 天精选总览（过滤低分、已在追与近期已推，点按钮展开每类 10 条）。"""
        if not targets:
            logger.info("影视频道暂无绑定推送目标，跳过本次定时上新推荐")
            return {"pushed": 0, "reason": "no_target_bound"}

        categories = self.settings.trending_category_list
        per_cat_limit = self.settings.media_trending_digest_per_category
        dedup_days = self.settings.media_trending_dedup_days
        recent_days = self.settings.media_trending_recent_days
        min_rating = self.settings.media_trending_min_rating

        tracked_titles = await self._get_tracked_task_titles()
        norm_tracked = {normalize_title_key(t) for t in tracked_titles if t}

        raw_digest: dict[str, list[TrendingItem]] = {}
        all_keys: list[str] = []
        if hasattr(self.trending, "fetch_category_pool"):
            pools = await asyncio.gather(
                *[
                    self.trending.fetch_category_pool(
                        cat,
                        recent_days=recent_days,
                        min_rating=min_rating,
                    )
                    for cat in categories
                ],
                return_exceptions=True,
            )
            for cat, res in zip(categories, pools):
                if isinstance(res, Exception):
                    logger.warning("定时拉取分类 %s 失败: %s", cat, res)
                    continue
                items, _ = res
                if items:
                    raw_digest[cat] = items
                    all_keys.extend(it.item_key for it in items)
        else:
            for cat in categories:
                items = await self.trending.fetch_category(
                    cat, limit=max(per_cat_limit * 4, 15), enrich_details=False
                )
                if items:
                    raw_digest[cat] = items
                    all_keys.extend(it.item_key for it in items)

        unseen_keys = self.storage.filter_unseen_trending(all_keys, dedup_days=dedup_days)
        filtered_digest: dict[str, list[TrendingItem]] = {}
        to_mark: list[tuple[str, str, str]] = []
        picked_all: list[TrendingItem] = []
        for cat, items in raw_digest.items():
            picked: list[TrendingItem] = []
            for it in items:
                if it.item_key not in unseen_keys:
                    continue
                if norm_tracked and normalize_title_key(it.title) in norm_tracked:
                    continue
                picked.append(it)
                if len(picked) >= per_cat_limit:
                    break
            if picked:
                filtered_digest[cat] = picked
                picked_all.extend(picked)
                to_mark.extend((it.item_key, it.category, it.title) for it in picked)

        if not filtered_digest:
            logger.info("本次上新榜全部命中近期去重记录，静默跳过不打扰")
            return {"pushed": 0, "reason": "all_seen"}

        if hasattr(self.trending, "enrich_episode_details"):
            await self.trending.enrich_episode_details(picked_all)

        card = build_trending_card(
            filtered_digest,
            is_scheduled=True,
            recent_days=recent_days,
            min_rating=min_rating,
        )
        delivered = 0
        for chat_id, root_id in targets:
            msg_id = await self.feishu.send_card(chat_id=chat_id, card=card, root_id=root_id)
            if msg_id is not None or not self.feishu.is_configured:
                delivered += 1

        if delivered > 0:
            self.storage.mark_trending_pushed(to_mark)

        return {"pushed": delivered, "items": len(to_mark)}

    # ---------- 内部执行流 ----------

    async def build_trending_card_for_request(
        self,
        categories: list[str],
        *,
        page: int = 1,
        is_scheduled: bool = False,
    ) -> dict[str, Any]:
        """根据单分类（每页 10 条 + 翻页）或多分类总览（8 类精选）构建推荐卡片。"""
        recent_days = self.settings.media_trending_recent_days
        min_rating = self.settings.media_trending_min_rating
        tracked_titles = await self._get_tracked_task_titles()

        if len(categories) == 1 and hasattr(self.trending, "fetch_category_page"):
            cat = categories[0]
            page_info = await self.trending.fetch_category_page(
                cat,
                page=page,
                page_size=self.settings.media_trending_limit_per_category,
                recent_days=recent_days,
                min_rating=min_rating,
                tracked_titles=tracked_titles,
            )
            digest = {page_info.category: page_info.items} if page_info.items else {}
            return build_trending_card(
                digest,
                is_scheduled=is_scheduled,
                categories_requested=[page_info.category],
                page_info=page_info,
                recent_days=recent_days,
                min_rating=min_rating,
            )

        per_cat = (
            self.settings.media_trending_limit_per_category
            if len(categories) == 1
            else self.settings.media_trending_digest_per_category
        )
        try:
            digest = await self.trending.fetch_digest(
                categories=categories,
                limit_per_category=per_cat,
                recent_days=recent_days,
                min_rating=min_rating,
                tracked_titles=tracked_titles,
            )
        except TypeError:
            digest = await self.trending.fetch_digest(
                categories=categories,
                limit_per_category=per_cat,
            )
        return build_trending_card(
            digest,
            is_scheduled=is_scheduled,
            categories_requested=categories,
            recent_days=recent_days,
            min_rating=min_rating,
        )

    async def _send_trending(
        self,
        chat_id: str,
        root_id: str,
        reply_to_message_id: str,
        categories: list[str],
        is_scheduled: bool = False,
        page: int = 1,
    ) -> None:
        card = await self.build_trending_card_for_request(
            categories=categories,
            page=page,
            is_scheduled=is_scheduled,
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
        page: int = 1,
        root_id: str = "",
        reply_to_message_id: str = "",
    ) -> None:
        started = time.monotonic()
        card = await self.build_trending_card_for_request(
            categories=categories,
            page=page,
            is_scheduled=False,
        )
        # 避免冷启动极快返回时 patch 早于飞书回调响应到达导致卡片不刷新
        elapsed = time.monotonic() - started
        if elapsed < 0.35:
            await asyncio.sleep(0.35 - elapsed)
        if not await self.feishu.update_card(message_id, card):
            await self.feishu.send_card(
                chat_id=chat_id,
                card=card,
                root_id=root_id,
                reply_to_message_id=reply_to_message_id,
            )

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

    async def _bg_send_or_update_tasks(
        self,
        chat_id: str,
        message_id: str,
        root_id: str = "",
        reply_to_message_id: str = "",
    ) -> None:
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
        await self.feishu.send_card(
            chat_id=chat_id,
            card=card,
            root_id=root_id,
            reply_to_message_id=reply_to_message_id,
        )

    async def _build_download_tasks_card(self) -> dict[str, Any]:
        async def _fetch_xl() -> tuple[list[dict[str, Any]], dict[str, Any], str]:
            try:
                tasks, meta = await self.xunlei.list_tasks(limit=10)
                return tasks, meta, ""
            except Exception as exc:
                return [], {}, str(exc)

        async def _fetch_qb() -> tuple[list[dict[str, Any]], str]:
            try:
                torrents = await self.qb.list_torrents(limit=10)
                return torrents, ""
            except Exception as exc:
                return [], str(exc)

        (xl_tasks, xl_meta, xl_err), (qb_torrents, qb_err) = await asyncio.gather(
            _fetch_xl(),
            _fetch_qb(),
        )
        return build_bt_tasks_card(
            qb_torrents,
            xunlei_tasks=xl_tasks,
            xunlei_meta=xl_meta,
            xunlei_error=xl_err,
            error=qb_err,
        )

    async def _send_bt_tasks(
        self,
        chat_id: str,
        root_id: str = "",
        reply_to_message_id: str = "",
    ) -> None:
        card = await self._build_download_tasks_card()
        await self.feishu.send_card(
            chat_id=chat_id,
            card=card,
            root_id=root_id,
            reply_to_message_id=reply_to_message_id,
        )

    async def _bg_send_or_update_bt_tasks(
        self,
        chat_id: str,
        message_id: str,
        root_id: str = "",
        reply_to_message_id: str = "",
    ) -> None:
        card = await self._build_download_tasks_card()
        await self.feishu.send_card(
            chat_id=chat_id,
            card=card,
            root_id=root_id,
            reply_to_message_id=reply_to_message_id,
        )

    async def _handle_search_command(
        self,
        chat_id: str,
        root_id: str,
        reply_to_message_id: str,
        query: str,
        deep: bool = False,
        hint_category: str = "",
        expected_episodes: int = 0,
        episodes_badge: str = "",
    ) -> None:
        placeholder_id = await self.feishu.send_card(
            chat_id=chat_id,
            card=build_loading_card(
                f"正在搜索《{query}》",
                "正在聚合搜夸克源、过滤失效与串台链接并核对真实集数，请稍候…",
            ),
            root_id=root_id,
            reply_to_message_id=reply_to_message_id,
        )
        card = await self._search_and_build_card(
            query=query,
            deep=deep,
            hint_category=hint_category,
            expected_episodes=expected_episodes,
            episodes_badge=episodes_badge,
        )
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
        expected_episodes: int = 0,
        episodes_badge: str = "",
        exclude_pwd_ids: set[str] | None = None,
        root_id: str = "",
        reply_to_message_id: str = "",
    ) -> None:
        card = await self._search_and_build_card(
            query=query,
            deep=deep,
            hint_category=hint_category,
            expected_episodes=expected_episodes,
            episodes_badge=episodes_badge,
            exclude_pwd_ids=exclude_pwd_ids,
        )
        await self.feishu.send_card(
            chat_id=chat_id,
            card=card,
            root_id=root_id,
            reply_to_message_id=reply_to_message_id,
        )

    async def _handle_magnet_search_command(
        self,
        chat_id: str,
        root_id: str,
        reply_to_message_id: str,
        query: str,
        hint_category: str = "",
    ) -> None:
        placeholder_id = await self.feishu.send_card(
            chat_id=chat_id,
            card=build_loading_card(
                f"正在搜《{query}》磁力源",
                "正在通过 PanSou 检索磁力/BT 与其他网盘兜底源，请稍候…",
            ),
            root_id=root_id,
            reply_to_message_id=reply_to_message_id,
        )
        card = await self._search_magnet_and_build_card(query=query, hint_category=hint_category)
        if placeholder_id and await self.feishu.update_card(placeholder_id, card):
            return
        await self.feishu.send_card(
            chat_id=chat_id,
            card=card,
            root_id=root_id,
            reply_to_message_id=reply_to_message_id,
        )

    async def _bg_search_magnet_and_send(
        self,
        chat_id: str,
        query: str,
        hint_category: str = "",
        root_id: str = "",
        reply_to_message_id: str = "",
    ) -> None:
        card = await self._search_magnet_and_build_card(query=query, hint_category=hint_category)
        await self.feishu.send_card(
            chat_id=chat_id,
            card=card,
            root_id=root_id,
            reply_to_message_id=reply_to_message_id,
        )

    async def _search_magnet_and_build_card(
        self,
        query: str,
        hint_category: str = "",
    ) -> dict[str, Any]:
        target_types = ["magnet", "uc", "baidu", "115", "tianyi", "xunlei", "123", "aliyun"]
        merged = await self.qas.search_pansou_by_types(query, cloud_types=target_types, refresh=False)
        raw_magnets = list(merged.get("magnet") or [])
        magnets = rank_magnet_results(raw_magnets, query=query, limit=5)

        # 若缓存中无磁力，强制触发一次 PanSou 实时刷新 + 扩词兜底
        if not magnets:
            refreshed = await self.qas.search_pansou_by_types(query, cloud_types=target_types, refresh=True)
            for k, items in refreshed.items():
                if items:
                    merged.setdefault(k, []).extend(items)
            raw_magnets.extend(refreshed.get("magnet") or [])
            magnets = rank_magnet_results(raw_magnets, query=query, limit=5)

        if not magnets:
            for eq in expand_search_queries(query, hint_category=hint_category)[:2]:
                extra = await self.qas.search_pansou_by_types(eq, cloud_types=["magnet"], refresh=False)
                raw_magnets.extend(extra.get("magnet") or [])
            magnets = rank_magnet_results(raw_magnets, query=query, limit=5)

        raw_other_clouds = {k: v for k, v in merged.items() if k != "magnet" and v}
        other_clouds = await self.cloud_prober(raw_other_clouds, query)
        token = self.storage.create_session(
            plugin=self.name,
            payload={
                "query": query,
                "hint_category": hint_category,
                "magnets": [
                    {
                        "title": m.title,
                        "magnet": m.magnet,
                        "info_hash": m.info_hash,
                        "size_hint": m.size_hint,
                    }
                    for m in magnets
                ],
            },
        )
        return build_magnet_results_card(
            query=query,
            magnets=magnets,
            session_token=token,
            other_clouds=other_clouds,
            hint_category=hint_category,
        )

    def _build_confirm_magnet_card_for_item(
        self,
        *,
        query: str,
        magnet: str,
        magnet_title: str,
        info_hash: str,
        hint_category: str = "",
    ) -> dict[str, Any]:
        is_ed2k = magnet.lower().startswith("ed2k://")
        taskname = clean_media_title(query or magnet_title, fallback="未命名影视")
        rec_cat = hint_category or guess_media_category(f"{taskname} {magnet_title}")
        if rec_cat not in self.settings.category_list:
            rec_cat = self.settings.category_list[0]
        token = self.storage.create_session(
            plugin=self.name,
            payload={
                "taskname": taskname,
                "magnet": magnet,
                "magnet_title": magnet_title or taskname,
                "info_hash": info_hash or extract_magnet_hash(magnet),
                "recommended_category": rec_cat,
                "is_ed2k": is_ed2k,
            },
        )
        return build_confirm_magnet_card(
            taskname=taskname,
            magnet_title=magnet_title or taskname,
            info_hash=info_hash or extract_magnet_hash(magnet),
            recommended_category=rec_cat,
            categories=self.settings.category_list,
            session_token=token,
            save_root=self.settings.qbittorrent_save_root,
            is_ed2k=is_ed2k,
        )

    async def _handle_magnet_link(
        self,
        chat_id: str,
        root_id: str,
        reply_to_message_id: str,
        magnet_url: str,
        raw_text: str,
    ) -> None:
        hint_title = clean_media_title(raw_text.replace(magnet_url, "").strip(), fallback="")
        is_ed2k = magnet_url.lower().startswith("ed2k://")
        if not hint_title and is_ed2k:
            parts = magnet_url.split("|")
            if len(parts) >= 3 and parts[2]:
                hint_title = clean_media_title(parts[2], fallback="")
        fallback_label = "电驴资源" if is_ed2k else f"磁力资源 {extract_magnet_hash(magnet_url)[:8]}"
        card = self._build_confirm_magnet_card_for_item(
            query=hint_title,
            magnet=magnet_url,
            magnet_title=hint_title or fallback_label,
            info_hash=extract_magnet_hash(magnet_url),
        )
        await self.feishu.send_card(
            chat_id=chat_id,
            card=card,
            root_id=root_id,
            reply_to_message_id=reply_to_message_id,
        )

    async def _bg_confirm_magnet_download(
        self,
        chat_id: str,
        message_id: str,
        session: dict[str, Any],
        category: str,
        engine: str = "xunlei",
        session_token: str = "",
        root_id: str = "",
        reply_to_message_id: str = "",
    ) -> None:
        taskname = str(session.get("taskname") or "未命名影视")
        magnet = str(session.get("magnet") or "")
        magnet_title = str(session.get("magnet_title") or taskname)
        is_ed2k = bool(session.get("is_ed2k")) or magnet.lower().startswith("ed2k://")
        if is_ed2k:
            engine = "xunlei"

        if engine == "xunlei":
            save_path = self.xunlei.build_save_path(category, taskname)
            try:
                xl_res = await self.xunlei.add_url_task(magnet, category=category, title=taskname)
                save_path = str(xl_res.get("save_path") or save_path)
                display_title = str(xl_res.get("name") or magnet_title)
                error = ""
            except XunleiClientError as exc:
                display_title = magnet_title
                error = str(exc)
            except Exception as exc:
                display_title = magnet_title
                error = f"连接 NAS 迅雷失败：{exc}"
        else:
            save_path = self.qb.build_save_path(category, taskname)
            display_title = magnet_title
            res = await self.qb.add_magnet(
                magnet,
                save_path=save_path,
                category=category,
            )
            error = "" if res.get("success") else str(res.get("message") or "推送失败")

        card = build_magnet_pushed_card(
            taskname=taskname,
            save_path=save_path,
            magnet_title=display_title,
            engine=engine,
            error=error,
            fallback_token=session_token,
            fallback_category=category,
            allow_qb_fallback=not is_ed2k,
        )
        if not await self.feishu.update_card(message_id, card):
            await self.feishu.send_card(
                chat_id=chat_id,
                card=card,
                root_id=root_id,
                reply_to_message_id=reply_to_message_id,
            )

    async def _search_and_build_card(
        self,
        query: str,
        deep: bool = False,
        hint_category: str = "",
        expected_episodes: int = 0,
        episodes_badge: str = "",
        exclude_pwd_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        # 若未传入豆瓣参考集数，并发查一次豆瓣集数（不影响搜盘主流程速度）
        if expected_episodes <= 0 and hasattr(self.trending, "lookup_expected_episodes"):
            raw_items, (looked_ep, looked_badge) = await asyncio.gather(
                self.qas.search_sources(query=query, deep=deep),
                self.trending.lookup_expected_episodes(query),
            )
            if looked_ep > 0:
                expected_episodes = looked_ep
                episodes_badge = episodes_badge or looked_badge
        else:
            raw_items = await self.qas.search_sources(query=query, deep=deep)

        raw_pool: list[dict[str, Any]] = list(raw_items or [])

        # 深度搜索时，PanSou 的 refresh=true 会触发慢速异步插件在后台补写入缓存；
        # 稍等片刻再读一次非 refresh 缓存，能把慢速插件刚落库的晚到结果一并捞回。
        if deep and self.deep_catchup_delay > 0:
            await asyncio.sleep(self.deep_catchup_delay)
            try:
                catchup_items = await self.qas.search_sources(query=query, deep=False)
                if catchup_items:
                    raw_pool.extend(catchup_items)
            except Exception as exc:
                logger.warning("深度搜源 PanSou 补捞缓存失败: %s", exc)

        excluded = set(exclude_pwd_ids or set())
        full_ranked = rank_search_results(raw_pool, query=query, limit=500)
        total_pwd_ids = {c.pwd_id for c in full_ranked}
        skipped_previous = sum(1 for pid in total_pwd_ids if pid in excluded) if excluded else 0

        probe_limit = 72 if deep else 24
        batch_size = 10 if deep else 8
        candidates = rank_search_results(
            raw_pool,
            query=query,
            limit=probe_limit,
            exclude_pwd_ids=excluded,
        )
        probe = await self._verify_top_sources(
            candidates,
            query=query,
            max_return=5,
            expected_episodes=expected_episodes,
            episodes_badge=episodes_badge,
            batch_size=batch_size,
        )

        alive_sources = list(probe.alive_sources)
        probed_total = probe.probed_total
        filtered_dead = probe.filtered_dead
        filtered_mismatch = probe.filtered_mismatch
        probe_error = probe.probe_error
        probed_pwd_ids = list(probe.probed_pwd_ids)
        expanded_queries: list[str] = []

        # 深度搜索若首轮有效源不足 3 条，自动扩词（去季号/去副标题/补 4K 或 全集）合并补搜
        if deep and len(alive_sources) < 3:
            extra_queries = expand_search_queries(query, hint_category=hint_category)[:2]
            if extra_queries:
                extra_results = await asyncio.gather(
                    *[self.qas.search_sources(query=eq, deep=False) for eq in extra_queries],
                    return_exceptions=True,
                )
                extra_raw: list[dict[str, Any]] = []
                for eq, res in zip(extra_queries, extra_results):
                    if isinstance(res, list):
                        expanded_queries.append(eq)
                        extra_raw.extend(res)
                if extra_raw:
                    extra_full = rank_search_results(extra_raw, query=query, limit=500)
                    total_pwd_ids.update(c.pwd_id for c in extra_full)
                    already_seen = excluded | set(probed_pwd_ids)
                    extra_candidates = rank_search_results(
                        extra_raw,
                        query=query,
                        limit=32,
                        exclude_pwd_ids=already_seen,
                    )
                    if extra_candidates:
                        extra_probe = await self._verify_top_sources(
                            extra_candidates,
                            query=query,
                            max_return=max(5 - len(alive_sources), 3),
                            expected_episodes=expected_episodes,
                            episodes_badge=episodes_badge,
                            batch_size=10,
                        )
                        probed_total += extra_probe.probed_total
                        filtered_dead += extra_probe.filtered_dead
                        filtered_mismatch += extra_probe.filtered_mismatch
                        probed_pwd_ids.extend(extra_probe.probed_pwd_ids)
                        if not alive_sources and not probe_error:
                            probe_error = extra_probe.probe_error

                        merged_alive: dict[str, RankedSource] = {s.pwd_id: s for s in alive_sources}
                        for s in extra_probe.alive_sources:
                            prev = merged_alive.get(s.pwd_id)
                            if prev is None or s.score > prev.score:
                                merged_alive[s.pwd_id] = s
                        alive_sources = sorted(
                            merged_alive.values(),
                            key=lambda x: (x.score, max(x.video_count, x.max_episode), x.datetime),
                            reverse=True,
                        )[:5]

        # 若整池已翻尽（本轮 0 条新候选可测），则清空历史跳过集，方便下次点击重头刷新
        if probed_total == 0 and skipped_previous > 0:
            next_seen_pwd_ids: list[str] = []
        else:
            seen_ordered: list[str] = list(excluded)
            seen_set = set(seen_ordered)
            for pid in probed_pwd_ids:
                if pid and pid not in seen_set:
                    seen_set.add(pid)
                    seen_ordered.append(pid)
            next_seen_pwd_ids = seen_ordered[-200:]

        token = self.storage.create_session(
            plugin=self.name,
            payload={
                "query": query,
                "hint_category": hint_category,
                "seen_pwd_ids": next_seen_pwd_ids,
                "sources": [
                    {
                        "title": s.share_title or s.title,
                        "shareurl": s.shareurl,
                        "pwd_id": s.pwd_id,
                        "file_count": s.file_count,
                        "dir_count": s.dir_count,
                        "video_count": s.video_count,
                        "max_episode": s.max_episode,
                        "sample_names": s.sample_names,
                    }
                    for s in alive_sources
                ],
            },
        )
        return build_search_results_card(
            query=query,
            sources=alive_sources,
            session_token=token,
            hint_category=hint_category,
            expected_episodes=expected_episodes,
            episodes_badge=episodes_badge,
            probed_total=probed_total,
            filtered_dead=filtered_dead,
            filtered_mismatch=filtered_mismatch,
            probe_error=probe_error if not alive_sources else "",
            total_candidates=len(total_pwd_ids),
            skipped_previous=skipped_previous,
            expanded_queries=expanded_queries,
            is_deep=deep,
        )

    async def _collect_video_files(
        self,
        shareurl: str,
        stoken: str,
        root_items: list[dict[str, Any]],
        max_depth: int = 2,
    ) -> ShareScanResult:
        """
        统计分享链接内真实视频文件名、非视频文件名与子目录名：
        如果根目录没有直接视频而包裹在子文件夹里（极常见），自动下钻最多 2 层读取真实文件清单，
        以便准确识别有效剧集并过滤掉伪装在子目录里的有声书（.m4a/.mp3）或文档合集。
        """
        videos: list[str] = [
            str(f.get("file_name") or "")
            for f in root_items
            if not f.get("dir") and is_video_filename(str(f.get("file_name") or ""))
        ]
        non_videos: list[str] = [
            str(f.get("file_name") or "")
            for f in root_items
            if not f.get("dir") and f.get("file_name") and not is_video_filename(str(f.get("file_name") or ""))
        ]
        sub_dirs = [
            (str(f.get("fid") or ""), str(f.get("file_name") or ""))
            for f in root_items
            if f.get("dir") and f.get("fid")
        ]
        sub_dir_names = [name for _, name in sub_dirs if name]

        if videos or not sub_dirs or max_depth <= 0 or not hasattr(self.qas, "build_subdir_shareurl"):
            audio_count = sum(1 for n in non_videos if is_audio_or_book_filename(n))
            return ShareScanResult(
                videos=videos,
                sub_dirs=sub_dir_names,
                non_video_files=non_videos,
                audio_book_count=audio_count,
                has_unscanned_dirs=bool(sub_dirs and not videos),
            )

        # 下钻检查最多前 4 个子目录（例如：主目录 / Season 01 / Season 02）
        async def _scan_dir(fid: str, depth: int) -> tuple[list[str], list[str], list[str], bool]:
            try:
                sub_url = self.qas.build_subdir_shareurl(shareurl, fid)
                detail = await self.qas.get_share_detail(sub_url, stoken=stoken)
                if not detail.get("success"):
                    return [], [], [], True
                lst = (detail.get("data") or {}).get("list") or []
                vids = [
                    str(item.get("file_name") or "")
                    for item in lst
                    if not item.get("dir") and is_video_filename(str(item.get("file_name") or ""))
                ]
                other_files = [
                    str(item.get("file_name") or "")
                    for item in lst
                    if not item.get("dir") and item.get("file_name") and not is_video_filename(str(item.get("file_name") or ""))
                ]
                child_dirs = [
                    (str(item.get("fid") or ""), str(item.get("file_name") or ""))
                    for item in lst
                    if item.get("dir") and item.get("fid")
                ]
                child_names = [n for _, n in child_dirs if n]
                unscanned = False
                if not vids and child_dirs:
                    if depth > 1:
                        nested = await asyncio.gather(
                            *[_scan_dir(cfid, depth - 1) for cfid, _ in child_dirs[:3]],
                            return_exceptions=True,
                        )
                        if len(child_dirs) > 3:
                            unscanned = True
                        for res in nested:
                            if isinstance(res, tuple):
                                vids.extend(res[0])
                                other_files.extend(res[2])
                                unscanned = unscanned or res[3]
                    else:
                        unscanned = True
                return vids, child_names, other_files, unscanned
            except Exception:
                return [], [], [], True

        nested_results = await asyncio.gather(
            *[_scan_dir(fid, max_depth) for fid, _ in sub_dirs[:4]],
            return_exceptions=True,
        )
        discovered_subdirs: list[str] = []
        has_unscanned = len(sub_dirs) > 4
        for res in nested_results:
            if isinstance(res, tuple):
                videos.extend(res[0])
                discovered_subdirs.extend(res[1])
                non_videos.extend(res[2])
                has_unscanned = has_unscanned or res[3]

        audio_count = sum(1 for n in non_videos if is_audio_or_book_filename(n))
        return ShareScanResult(
            videos=videos,
            sub_dirs=discovered_subdirs or sub_dir_names,
            non_video_files=non_videos,
            audio_book_count=audio_count,
            has_unscanned_dirs=has_unscanned,
        )

    async def _verify_top_sources(
        self,
        candidates: list[RankedSource],
        *,
        query: str,
        max_return: int = 5,
        expected_episodes: int = 0,
        episodes_badge: str = "",
        batch_size: int = 8,
    ) -> ProbeSummary:
        """
        分批并发验活候选源（普通搜最多 24 条、深度搜最多 72 条）：
        - 严格剔除已失效/违规链接，绝不把死链退化返回给用户；
        - 校验真实分享目录是否包含目标片名，剔除合集帖串台链接；
        - 下钻统计真实视频文件数与最高集数，严格剔除仅含有声书(.m4a/.mp3)/文档/广告图的非视频源；
        - 结合豆瓣参考集数二次重排。
        """
        if not candidates:
            return ProbeSummary(alive_sources=[])

        alive: list[RankedSource] = []
        probed_total = 0
        filtered_dead = 0
        filtered_mismatch = 0
        errors: list[str] = []
        probed_pwd_ids: list[str] = []

        async def _probe_one(src: RankedSource) -> tuple[str, RankedSource | None, str]:
            try:
                detail = await self.qas.get_share_detail(src.shareurl)
            except Exception as exc:
                return "error", None, str(exc)

            if not detail.get("success"):
                return "dead", None, ""

            data = detail.get("data") or {}
            items = data.get("list") or []
            if not items:
                return "dead", None, ""

            share_title = str((data.get("share") or {}).get("title") or "").strip()
            root_names = [str(f.get("file_name") or "") for f in items if f.get("file_name")]

            # 过滤合集串台或 AI 短剧/有声书（兼容热门版权剧防和谐目录名）
            if is_unrelated_short_drama(query, " ".join([share_title, *root_names[:3]])):
                return "mismatch", None, ""
            if not matches_query_content(query, share_title, root_names, source_title=src.title):
                return "mismatch", None, ""
            matched_obfuscated = not is_literal_query_match(query, share_title, root_names)

            stoken = str(data.get("stoken") or "")
            scan = await self._collect_video_files(
                src.shareurl, stoken, items, max_depth=2
            )
            videos = scan.videos
            sub_dir_names = scan.sub_dirs
            video_count, max_ep = analyze_video_files(videos)

            # 下钻后如果发现了音频/电子书/纯非视频文件（例如喜马拉雅 .m4a 有声书）且没有视频，直接剔除
            dir_count = sum(1 for f in items if f.get("dir"))
            file_count = sum(1 for f in items if not f.get("dir"))
            if video_count == 0:
                if scan.audio_book_count > 0 or not scan.has_unscanned_dirs or dir_count == 0:
                    return "mismatch", None, ""
                if is_unrelated_short_drama(query, " ".join(scan.non_video_files[:5])):
                    return "mismatch", None, ""

            src.verified = True
            src.share_title = share_title or (root_names[0] if root_names else src.title)
            if matched_obfuscated and "防和谐目录" not in src.tags:
                src.tags.append("防和谐目录")
            src.dir_count = dir_count
            src.file_count = file_count
            src.video_count = video_count
            src.max_episode = max_ep
            src.sub_dirs = sub_dir_names[:4]
            src.sample_names = (videos[:2] if videos else root_names[:2])
            rescore_verified_source(
                src,
                expected_episodes=expected_episodes,
                expected_badge=episodes_badge,
            )
            return "alive", src, ""

        step = max(1, batch_size)
        for start in range(0, len(candidates), step):
            batch = candidates[start : start + step]
            results = await asyncio.gather(*[_probe_one(c) for c in batch])
            for cand, (status, src_obj, err) in zip(batch, results):
                probed_total += 1
                if cand.pwd_id:
                    probed_pwd_ids.append(cand.pwd_id)
                if status == "alive" and src_obj is not None:
                    alive.append(src_obj)
                elif status == "dead":
                    filtered_dead += 1
                elif status == "mismatch":
                    filtered_mismatch += 1
                elif status == "error" and err:
                    errors.append(err)

            # 凑够足够多的高质量存活源即可提前结束，降低等待时间
            if len(alive) >= max_return + 2:
                break

        alive.sort(
            key=lambda x: (x.score, max(x.video_count, x.max_episode), x.datetime),
            reverse=True,
        )
        return ProbeSummary(
            alive_sources=alive[:max_return],
            probed_total=probed_total,
            filtered_dead=filtered_dead,
            filtered_mismatch=filtered_mismatch,
            probe_error=errors[0] if (not alive and errors and filtered_dead == 0) else "",
            probed_pwd_ids=probed_pwd_ids,
        )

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
        root_id: str = "",
        reply_to_message_id: str = "",
    ) -> None:
        card = await self._build_confirm_card_for_url(
            share_url=str(source.get("shareurl") or ""),
            query_hint=query or str(source.get("title") or ""),
            hint_category=hint_category,
        )
        if not await self.feishu.update_card(message_id, card):
            await self.feishu.send_card(
                chat_id=chat_id,
                card=card,
                root_id=root_id,
                reply_to_message_id=reply_to_message_id,
            )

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
        dir_names = [str(f.get("file_name") or "") for f in items if f.get("dir") and f.get("file_name")]
        dir_count = len(dir_names)
        root_videos = [
            str(f.get("file_name") or "")
            for f in items
            if not f.get("dir") and is_video_filename(str(f.get("file_name") or ""))
        ]
        file_count = len(root_videos) if root_videos else sum(1 for f in items if not f.get("dir"))

        # 若根目录没有直接视频文件但存在子目录（即使根目录有广告图/文本），下钻取真实文件清单用于更准的正则推荐和预览
        stoken = str(data.get("stoken") or "")
        preview_files = list(root_videos or file_names)
        discovered_dirs = list(dir_names)
        if not root_videos and dir_count > 0:
            scan = await self._collect_video_files(share_url, stoken, items, max_depth=2)
            if scan.videos:
                preview_files = scan.videos
                file_count = len(scan.videos)
            elif scan.non_video_files:
                preview_files = scan.non_video_files
                file_count = len(scan.non_video_files)
            if scan.sub_dirs:
                discovered_dirs.extend(scan.sub_dirs)

        # 若分享目录包含多个明确分季子目录（如 S1+S2 / 第一季+第二季），剥离片名末尾的「第X季 / S02」避免重复套娃
        distinct_seasons = {
            s for d in discovered_dirs if (s := extract_season_folder_number(d)) is not None
        }
        if len(distinct_seasons) >= 2:
            taskname = strip_trailing_season_tag(taskname)

        qas_data: dict[str, Any] = {}
        try:
            qas_data = await self.qas.get_data()
        except Exception:
            qas_data = {}

        magic_regex = qas_data.get("magic_regex") or {}
        default_plugins = qas_data.get("task_plugins_config_default") or {}
        existing_tasks = qas_data.get("tasklist") or []
        replace_existing = any(
            str(t.get("taskname") or "").strip().lower() == taskname.lower()
            for t in existing_tasks
        )

        recommended_category = hint_category or guess_media_category(f"{taskname} {share_title}")
        if recommended_category not in self.settings.category_list:
            recommended_category = self.settings.category_list[0]

        default_pat, default_rep, default_lbl = default_preset_for_category(recommended_category)
        pattern, replace, regex_label = default_pat, default_rep, default_lbl
        try:
            rec = await self.qas.recommend_regex(
                files=preview_files,
                taskname=taskname,
                magic_regex=magic_regex,
                hint=recommended_category,
            )
            if isinstance(rec, dict) and rec:
                rec_key = str(rec.get("key") or "").strip()
                if rec_key and rec_key not in {"$MEDIA_KEEP", "$VIDEO_FILES"}:
                    pattern = rec_key
                    replace = ""
                    rec_lbl = str(rec.get("label") or "").strip()
                    regex_label = (
                        f"{rec_lbl} ({rec_key})"
                        if rec_lbl and rec_key not in rec_lbl
                        else (rec_lbl or rec_key)
                    )
                elif not rec_key and rec.get("pattern"):
                    pattern = str(rec.get("pattern") or "")
                    replace = str(rec.get("replace") or "")
                    regex_label = str(
                        rec.get("label")
                        or rec.get("preset_name")
                        or "自动匹配规则"
                    )
        except Exception as exc:
            logger.debug("正则推荐失败（使用分类默认预设）: %s", exc)

        # 只读调用 QAS /preview_transfer_plan，向用户展示将创建的目录与文件重命名概述，确认后再新增
        transfer_overview: dict[str, Any] = {"available": False}
        if hasattr(self.qas, "preview_transfer_plan"):
            try:
                preview_task = self.qas.build_task_payload(
                    taskname=taskname,
                    shareurl=share_url,
                    category=recommended_category,
                    pattern=pattern,
                    replace=replace,
                    default_plugins=default_plugins,
                )
                plan = await self.qas.preview_transfer_plan(
                    task=preview_task,
                    magic_regex=magic_regex,
                    shareurl=share_url,
                    stoken=stoken,
                )
                transfer_overview = summarize_transfer_plan(plan)
            except Exception as exc:
                logger.debug("只读预演 /preview_transfer_plan 失败（降级展示文件示例）: %s", exc)

        smart_suffix = (
            " · 自动分季/递归改名/过滤花絮"
            if recommended_category in EPISODIC_CATEGORIES
            else " · 递归改名/过滤花絮"
        )
        display_regex_label = f"{regex_label}{smart_suffix}"

        token = self.storage.create_session(
            plugin=self.name,
            payload={
                "taskname": taskname,
                "shareurl": share_url,
                "pattern": pattern,
                "replace": replace,
                "regex_label": regex_label,
                "recommended_category": recommended_category,
                "replace_existing": replace_existing,
            },
        )
        return build_confirm_save_card(
            taskname=taskname,
            shareurl=share_url,
            file_count=file_count,
            dir_count=dir_count,
            sample_names=preview_files[:5],
            regex_label=display_regex_label,
            recommended_category=recommended_category,
            categories=self.settings.category_list,
            session_token=token,
            replace_existing=replace_existing,
            transfer_overview=transfer_overview,
        )

    async def _bg_create_and_run_task(
        self,
        chat_id: str,
        message_id: str,
        session: dict[str, Any],
        category: str,
        root_id: str = "",
        reply_to_message_id: str = "",
    ) -> None:
        taskname = str(session.get("taskname") or "未命名影视")
        shareurl = str(session.get("shareurl") or "")
        pattern = str(session.get("pattern") or "")
        replace = str(session.get("replace") or "")
        regex_label = str(session.get("regex_label") or "")
        recommended_category = str(session.get("recommended_category") or "")

        # 若用户最终点了与初始推荐不同的分类，且规则为自动预设，则同步切换对应分类预设
        if not pattern or (
            recommended_category
            and category != recommended_category
            and pattern in BUILTIN_AUTO_PRESETS
        ):
            pattern, replace, regex_label = default_preset_for_category(category)

        smart_suffix = (
            " · 自动分季/递归改名/过滤花絮"
            if category in EPISODIC_CATEGORIES
            else " · 递归改名/过滤花絮"
        )
        display_regex_label = f"{regex_label or pattern}{smart_suffix}"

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
                merged = dict(tasklist[existing_idx])
                merged["shareurl"] = shareurl
                merged["savepath"] = task["savepath"]
                merged.pop("shareurl_ban", None)
                merged["pattern"] = task["pattern"]
                merged["replace"] = task["replace"]
                merged["organize_seasons"] = task.get("organize_seasons", False)
                merged["recursive_rename"] = task.get("recursive_rename", True)
                merged["exclude_extras"] = task.get("exclude_extras", True)
                merged_add = dict(merged.get("addition") or {})
                alist_cfg = dict(merged_add.get("alist_sync") or {})
                alist_cfg.update((task.get("addition") or {}).get("alist_sync") or {})
                alist_cfg["enable"] = True
                merged_add["alist_sync"] = alist_cfg
                strm_cfg = dict(merged_add.get("alist_strm_gen") or {})
                strm_cfg["auto_gen"] = False
                merged_add["alist_strm_gen"] = strm_cfg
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
            warning_msg = detect_qas_execution_warning(output_lines, is_update=is_update)
            alist_rel = str(((task.get("addition") or {}).get("alist_sync") or {}).get("save_path") or "").strip()
            local_sync_path = f"/video{alist_rel}" if alist_rel else f"/video/{category.strip('/')}/{taskname}"
            card = build_task_saved_card(
                taskname=taskname,
                savepath=task["savepath"],
                local_sync_path=local_sync_path,
                regex_label=display_regex_label,
                summary_lines=summary,
                is_update=is_update,
                warning=warning_msg,
                shareurl=shareurl,
            )
        except Exception as exc:
            logger.exception("创建/执行影视追更任务失败: %s", exc)
            card = build_task_saved_card(
                taskname=taskname,
                savepath=f"/{category}/{taskname}",
                regex_label=display_regex_label,
                summary_lines=[],
                error=str(exc),
                shareurl=shareurl,
            )

        if not await self.feishu.update_card(message_id, card):
            await self.feishu.send_card(
                chat_id=chat_id,
                card=card,
                root_id=root_id,
                reply_to_message_id=reply_to_message_id,
            )

    async def _bg_run_existing_task(
        self,
        chat_id: str,
        index: int,
        taskname: str,
        root_id: str = "",
        reply_to_message_id: str = "",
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
                await self.feishu.send_text(
                    chat_id,
                    f"❌ 未找到追更任务：{taskname}",
                    root_id=root_id,
                    reply_to_message_id=reply_to_message_id,
                )
                return
            lines = await self.qas.run_task_now(target)
            summary = summarize_qas_output(lines)
            warning_msg = detect_qas_execution_warning(lines, is_update=True)
            card = build_task_saved_card(
                taskname=str(target.get("taskname") or taskname),
                savepath=str(target.get("savepath") or ""),
                regex_label="沿用任务配置",
                summary_lines=summary,
                is_update=True,
                warning=warning_msg,
                shareurl=str(target.get("shareurl") or ""),
            )
            await self.feishu.send_card(
                chat_id=chat_id,
                card=card,
                root_id=root_id,
                reply_to_message_id=reply_to_message_id,
            )
        except Exception as exc:
            await self.feishu.send_text(
                chat_id,
                f"❌ 运行任务《{taskname}》失败：{exc}",
                root_id=root_id,
                reply_to_message_id=reply_to_message_id,
            )
