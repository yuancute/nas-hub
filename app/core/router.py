from __future__ import annotations

import logging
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
                "tv": "新剧",
                "anime": "新番",
                "movie": "新电影",
                "variety": "新综艺",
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

    async def send_notification(self, payload: NotifyPayload) -> dict[str, Any]:
        targets = self.resolve_notify_targets(payload)
        card: dict[str, Any] | None = None
        for plugin in self.plugins:
            if plugin.channel == payload.channel:
                card = plugin.build_notify_card(payload)
                if card:
                    break
        if card is None:
            card = build_notify_card(payload)

        if not targets:
            logger.warning("频道 %s 未绑定任何飞书推送目标，通知未投递: %s", payload.channel, payload.title)
            return {"delivered": 0, "targets": [], "reason": "no_target_bound"}

        delivered = 0
        for chat_id, root_id in targets:
            msg_id = await self.feishu.send_card(chat_id=chat_id, card=card, root_id=root_id)
            if msg_id is not None or not self.feishu.is_configured:
                delivered += 1
        return {
            "delivered": delivered,
            "targets": [{"chat_id": c, "root_id": r} for c, r in targets],
        }
