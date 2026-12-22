from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from app.config import Settings
from app.core.cards import build_help_card, build_notify_card
from app.core.feishu import FeishuGateway
from app.core.llm import LLMClient
from app.core.models import (
    CardActionEvent,
    CardActionResult,
    IncomingMessage,
    NotifyPayload,
    PluginProtocol,
)
from app.storage import HubStorage

logger = logging.getLogger(__name__)

NOTIFY_COALESCE_WINDOW_SECONDS = 600.0


def _file_basename(path: str) -> str:
    return path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].strip().lower()


def _extract_notify_files(payload: NotifyPayload) -> list[str]:
    extra_files = (payload.extra or {}).get("files")
    if isinstance(extra_files, list):
        cleaned = [str(item).strip() for item in extra_files if str(item).strip()]
        if cleaned:
            return cleaned
    lines: list[str] = []
    for raw in (payload.content or "").splitlines():
        line = raw.strip().lstrip("•·-└├│─🎞️ ").strip()
        if line:
            lines.append(line)
    return lines


def _merge_notify_files(primary: list[str], secondary: list[str]) -> list[str]:
    """合并转存与本地同步文件列表：按文件名去重，优先保留带相对目录的路径（如 Season 01/xxx.mkv）。"""
    order: list[str] = []
    by_base: dict[str, str] = {}
    for item in [*primary, *secondary]:
        clean = item.strip()
        if not clean:
            continue
        base = _file_basename(clean)
        if not base:
            continue
        if base not in by_base:
            order.append(base)
            by_base[base] = clean
        else:
            existing = by_base[base]
            if ("/" in clean or "\\" in clean) and ("/" not in existing and "\\" not in existing):
                by_base[base] = clean
    return [by_base[b] for b in order]


class HubRouter:
    """公共路由与权限中心：负责白名单、/bind 频道管理、插件分派与统一通知推送。"""

    def __init__(
        self,
        settings: Settings,
        storage: HubStorage,
        feishu: FeishuGateway,
        llm: LLMClient | None = None,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.feishu = feishu
        self.llm = llm or LLMClient(settings)
        self.plugins: list[PluginProtocol] = []
        self._notify_lock = asyncio.Lock()
        self._recent_media_cards: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        self._recent_notify_dedup: dict[tuple[str, str, str, str, str, tuple[str, ...]], float] = {}

    def register_plugin(self, plugin: PluginProtocol) -> None:
        self.plugins.append(plugin)
        logger.info("已注册插件: %s (channel=%s)", plugin.name, plugin.channel)

    def is_authorized(self, open_id: str) -> bool:
        allowed = self.settings.allowed_open_id_set
        if not allowed:
            return True
        return open_id in allowed

    async def dispatch_message(self, msg: IncomingMessage) -> None:
        if not self.storage.mark_message_seen(msg.message_id):
            logger.debug("跳过重复消息: %s", msg.message_id)
            return

        text = msg.text.strip()
        if not text:
            return

        if not self.is_authorized(msg.sender_open_id):
            logger.warning("拒绝未授权用户消息 open_id=%s chat=%s", msg.sender_open_id, msg.chat_id)
            await self.feishu.send_text(
                msg.chat_id,
                f"当前账号未在白名单内（你的 open_id：`{msg.sender_open_id}`），请将其加入 `FEISHU_ALLOWED_OPEN_IDS`。",
                root_id=msg.root_id,
                reply_to_message_id=msg.message_id if msg.chat_type == "group" else "",
            )
            return

        bound_channel = self.storage.resolve_channel(msg.chat_id, msg.root_id)

        # 1. 内置系统命令（最高优先级，0 Token）
        if await self._handle_system_command(msg, text, bound_channel):
            return

        # 2. 确定性插件路由
        for plugin in self.plugins:
            if plugin.can_handle_message(msg, bound_channel):
                handled = await plugin.handle_message(msg, bound_channel)
                if handled:
                    return

        # 3. 轻量 AI 兜底（仅当配了 LLM_API_KEY 且在私聊、@机器人或已绑定频道时触发）
        if self.llm.enabled and (msg.chat_type == "p2p" or msg.is_at_bot or bound_channel):
            intent = await self.llm.route_media_intent(text)
            if intent and intent.get("action") != "none":
                mapped_text = self._intent_to_command(intent)
                if mapped_text:
                    routed_msg = IncomingMessage(
                        message_id=msg.message_id,
                        chat_id=msg.chat_id,
                        chat_type=msg.chat_type,
                        sender_open_id=msg.sender_open_id,
                        text=mapped_text,
                        root_id=msg.root_id,
                        parent_id=msg.parent_id,
                        is_at_bot=msg.is_at_bot,
                    )
                    for plugin in self.plugins:
                        if plugin.can_handle_message(routed_msg, bound_channel):
                            if await plugin.handle_message(routed_msg, bound_channel):
                                return

        # 4. 私聊或明确 @机器人 时给出简明帮助
        if msg.chat_type == "p2p" or msg.is_at_bot:
            await self.feishu.send_card(
                msg.chat_id,
                build_help_card(bound_channel=bound_channel, llm_enabled=self.llm.enabled),
                root_id=msg.root_id,
                reply_to_message_id=msg.message_id if msg.chat_type == "group" else "",
            )

    @staticmethod
    def _intent_to_command(intent: dict[str, Any]) -> str:
        action = intent.get("action")
        if action == "search" and intent.get("query"):
            return f"搜 {intent['query']}"
        if action == "trending":
            cat = str(intent.get("category") or "all").lower()
            mapping = {
                "cn_tv": "国产剧",
                "hk_tv": "港剧",
                "us_tv": "美剧",
                "kr_tv": "韩剧",
                "cn_anime": "国漫",
                "jp_anime": "日番",
                "tv": "国产剧",
                "anime": "日番",
                "movie": "电影",
                "variety": "综艺",
            }
            return mapping.get(cat, "上新")
        if action == "tasks":
            return "追更"
        return ""

    async def _handle_system_command(
        self,
        msg: IncomingMessage,
        text: str,
        bound_channel: str | None,
    ) -> bool:
        low = text.lower()
        reply_mid = msg.message_id if msg.chat_type == "group" else ""

        if low in {"/help", "help", "帮助", "菜单", "/menu"}:
            await self.feishu.send_card(
                msg.chat_id,
                build_help_card(bound_channel=bound_channel, llm_enabled=self.llm.enabled),
                root_id=msg.root_id,
                reply_to_message_id=reply_mid,
            )
            return True

        if low in {"/whoami", "whoami", "我的id"}:
            await self.feishu.send_text(
                msg.chat_id,
                (
                    f"你的 open_id：`{msg.sender_open_id}`\n"
                    f"当前 chat_id：`{msg.chat_id}`\n"
                    f"当前 root_id：`{msg.root_id or '(非话题)'}`"
                ),
                root_id=msg.root_id,
                reply_to_message_id=reply_mid,
            )
            return True

        if low.startswith("/bind "):
            channel = text.split(None, 1)[1].strip().lower()
            if not channel:
                await self.feishu.send_text(
                    msg.chat_id,
                    "用法：`/bind media`（支持在专属群或话题内执行）",
                    root_id=msg.root_id,
                    reply_to_message_id=reply_mid,
                )
                return True
            binding = self.storage.bind_route(channel=channel, chat_id=msg.chat_id, root_id=msg.root_id)
            scope = f"话题（root_id=`{binding.root_id}`）" if binding.root_id else f"会话（chat_id=`{binding.chat_id}`）"
            await self.feishu.send_text(
                msg.chat_id,
                f"✅ 已将当前{scope}绑定到频道 **`{binding.channel}`**。\n后续该频道的定时推荐与通知都会推送到这里。",
                root_id=msg.root_id,
                reply_to_message_id=reply_mid,
            )
            return True

        if low in {"/unbind", "解绑"}:
            removed = self.storage.unbind_route(chat_id=msg.chat_id, root_id=msg.root_id)
            tip = "✅ 已取消当前群/话题的频道绑定。" if removed else "当前群/话题尚未绑定任何频道。"
            await self.feishu.send_text(msg.chat_id, tip, root_id=msg.root_id, reply_to_message_id=reply_mid)
            return True

        if low in {"/routes", "绑定列表"}:
            routes = self.storage.list_routes()
            if not routes:
                tip = "暂无绑定记录。在目标群或话题内发送 `/bind media` 即可绑定。"
            else:
                lines = [
                    f"- `{r.channel}` → chat=`{r.chat_id}`" + (f" (话题 `{r.root_id}`)" if r.root_id else "")
                    for r in routes
                ]
                tip = "当前频道路由绑定：\n" + "\n".join(lines)
            await self.feishu.send_text(msg.chat_id, tip, root_id=msg.root_id, reply_to_message_id=reply_mid)
            return True

        return False

    async def dispatch_card_action(self, event: CardActionEvent) -> CardActionResult:
        if not self.is_authorized(event.operator_open_id):
            return CardActionResult(toast="无权操作：账号未在白名单内", toast_type="error")

        for plugin in self.plugins:
            if plugin.can_handle_card_action(event):
                return await plugin.handle_card_action(event)

        return CardActionResult(toast="未找到对应的按钮处理器", toast_type="warning")

    def resolve_notify_targets(self, payload: NotifyPayload) -> list[tuple[str, str]]:
        """解析频道对应的所有飞书推送目标 [(chat_id, root_id), ...]。"""
        if payload.chat_id:
            return [(payload.chat_id, payload.root_id or "")]
        bindings = self.storage.get_targets_for_channel(payload.channel)
        if bindings:
            return [(b.chat_id, b.root_id) for b in bindings]
        if payload.channel == "media" and self.settings.feishu_default_media_chat_id.strip():
            return [(self.settings.feishu_default_media_chat_id.strip(), "")]
        return []

    def _build_notify_card(self, payload: NotifyPayload) -> dict[str, Any]:
        for plugin in self.plugins:
            if plugin.channel == payload.channel:
                card = plugin.build_notify_card(payload)
                if card:
                    return card
        return build_notify_card(payload)

    def _prune_notify_cache(self, now: float) -> None:
        expired_cards = [
            key
            for key, rec in self._recent_media_cards.items()
            if now - float(rec.get("ts") or 0.0) > NOTIFY_COALESCE_WINDOW_SECONDS
        ]
        for key in expired_cards:
            self._recent_media_cards.pop(key, None)

        expired_dedup = [
            key
            for key, ts in self._recent_notify_dedup.items()
            if now - ts > NOTIFY_COALESCE_WINDOW_SECONDS
        ]
        for key in expired_dedup:
            self._recent_notify_dedup.pop(key, None)

    async def send_notification(self, payload: NotifyPayload) -> dict[str, Any]:
        targets = self.resolve_notify_targets(payload)
        if not targets:
            logger.warning("频道 %s 未绑定任何飞书推送目标，通知未投递: %s", payload.channel, payload.title)
            return {"delivered": 0, "updated": 0, "deduped": 0, "targets": [], "reason": "no_target_bound"}

        card = self._build_notify_card(payload)
        extra = payload.extra or {}
        taskname = str(extra.get("taskname") or "").strip()
        task_key = taskname.lower()
        files = _extract_notify_files(payload)
        basenames = tuple(sorted({_file_basename(f) for f in files if _file_basename(f)}))
        is_media_progress_event = (
            payload.channel == "media"
            and payload.event in {"media.saved", "media.synced"}
            and bool(task_key)
        )

        delivered = 0
        updated = 0
        deduped = 0

        async with self._notify_lock:
            now = time.monotonic()
            self._prune_notify_cache(now)

            for chat_id, root_id in targets:
                if is_media_progress_event and basenames:
                    dedup_key = (
                        payload.channel,
                        payload.event,
                        task_key,
                        chat_id,
                        root_id,
                        basenames,
                    )
                    if dedup_key in self._recent_notify_dedup:
                        logger.info(
                            "跳过重复影视通知: event=%s task=%s files=%s chat=%s",
                            payload.event,
                            taskname,
                            files,
                            chat_id,
                        )
                        deduped += 1
                        continue

                card_key = (payload.channel, task_key, chat_id, root_id)
                if payload.channel == "media" and payload.event == "media.synced" and task_key:
                    recent = self._recent_media_cards.get(card_key)
                    if recent is not None:
                        recent_event = str(recent.get("event") or "")
                        recent_basenames = set(recent.get("basenames") or ())
                        incoming_basenames = set(basenames)
                        can_coalesce = recent_event == "media.saved" or (
                            recent_event == "media.updated"
                            and (not incoming_basenames or bool(incoming_basenames & recent_basenames))
                        )
                        if can_coalesce:
                            merged_files = _merge_notify_files(list(recent.get("files") or []), files)
                            merged_basenames = tuple(
                                sorted({_file_basename(f) for f in merged_files if _file_basename(f)})
                            )
                            merged_title = (
                                f"《{taskname}》追更已入库（{len(merged_files)} 个文件）"
                                if merged_files
                                else f"《{taskname}》追更已转存并同步本地"
                            )
                            merged_content = (
                                "夸克转存 ✅ · 本地同步 ✅\n"
                                + "\n".join(f"• {item}" for item in merged_files)
                                if merged_files
                                else (payload.content or "夸克转存 ✅ · 本地同步 ✅")
                            )
                            merged_payload = NotifyPayload(
                                channel=payload.channel,
                                source=payload.source,
                                event="media.updated",
                                level="success",
                                title=merged_title,
                                content=merged_content,
                                extra={
                                    **(recent.get("extra") or {}),
                                    **extra,
                                    "taskname": taskname,
                                    "files": merged_files,
                                    "count": len(merged_files),
                                    "saved": True,
                                    "synced": True,
                                },
                                chat_id=chat_id,
                                root_id=root_id,
                            )
                            merged_card = self._build_notify_card(merged_payload)
                            prev_msg_id = str(recent.get("message_id") or "")
                            patched = False
                            if prev_msg_id:
                                patched = await self.feishu.update_card(prev_msg_id, merged_card)

                            if patched or not self.feishu.is_configured:
                                recent["event"] = "media.updated"
                                recent["files"] = merged_files
                                recent["basenames"] = merged_basenames
                                recent["extra"] = merged_payload.extra
                                recent["ts"] = now
                                if basenames:
                                    self._recent_notify_dedup[
                                        (payload.channel, payload.event, task_key, chat_id, root_id, basenames)
                                    ] = now
                                updated += 1
                                delivered += 1
                                logger.info(
                                    "已将 media.synced 合并更新至原卡片: task=%s msg_id=%s files=%s",
                                    taskname,
                                    prev_msg_id or "(dry-run)",
                                    merged_files,
                                )
                                continue

                            if incoming_basenames and incoming_basenames.issubset(recent_basenames):
                                logger.warning(
                                    "原地更新卡片失败，但为相同剧集已跳过重复推送: task=%s msg_id=%s files=%s",
                                    taskname,
                                    prev_msg_id,
                                    files,
                                )
                                if basenames:
                                    self._recent_notify_dedup[
                                        (payload.channel, payload.event, task_key, chat_id, root_id, basenames)
                                    ] = now
                                deduped += 1
                                continue

                msg_id = await self.feishu.send_card(chat_id=chat_id, card=card, root_id=root_id)
                if msg_id is not None or not self.feishu.is_configured:
                    delivered += 1
                    if is_media_progress_event:
                        self._recent_media_cards[card_key] = {
                            "event": payload.event,
                            "message_id": msg_id or "",
                            "files": files,
                            "basenames": basenames,
                            "extra": dict(extra),
                            "ts": now,
                        }
                        if basenames:
                            self._recent_notify_dedup[
                                (payload.channel, payload.event, task_key, chat_id, root_id, basenames)
                            ] = now

        return {
            "delivered": delivered,
            "updated": updated,
            "deduped": deduped,
            "targets": [{"chat_id": c, "root_id": r} for c, r in targets],
        }
