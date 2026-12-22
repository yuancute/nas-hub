from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from typing import Any, Awaitable, Callable

from app.config import Settings
from app.core.models import CardActionEvent, CardActionResult, IncomingMessage

logger = logging.getLogger(__name__)

_MENTION_TAG_RE = re.compile(r"@_user_\d+\s*")


def extract_plain_text(raw_content: str) -> str:
    """从飞书消息 JSON content 中提取纯文本并清理 @_user_N 占位符。"""
    if not raw_content:
        return ""
    try:
        parsed = json.loads(raw_content)
        if isinstance(parsed, dict):
            text = str(parsed.get("text") or "")
            if not text and isinstance(parsed.get("content"), list):
                # 兼容富文本 post 消息，提取其中的文字与链接
                parts: list[str] = []
                for line in parsed["content"]:
                    if not isinstance(line, list):
                        continue
                    for node in line:
                        if not isinstance(node, dict):
                            continue
                        if node.get("text"):
                            parts.append(str(node["text"]))
                        if node.get("href"):
                            parts.append(str(node["href"]))
                text = " ".join(parts)
            return _MENTION_TAG_RE.sub("", text).strip()
    except Exception:
        pass
    return _MENTION_TAG_RE.sub("", raw_content).strip()


class FeishuGateway:
    """飞书开放平台 API 封装 + WebSocket 长连接网关（零公网端口）。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._client: Any = None
        self._ws_thread: threading.Thread | None = None
        self._ws_running = False
        self._main_loop: asyncio.AbstractEventLoop | None = None
        self._on_message: Callable[[IncomingMessage], Awaitable[None]] | None = None
        self._on_card_action: Callable[[CardActionEvent], Awaitable[CardActionResult]] | None = None

        if self.settings.feishu_configured:
            import lark_oapi as lark

            self._client = (
                lark.Client.builder()
                .app_id(self.settings.feishu_app_id)
                .app_secret(self.settings.feishu_app_secret)
                .log_level(lark.LogLevel.WARNING)
                .build()
            )

    @property
    def is_configured(self) -> bool:
        return self._client is not None

    @property
    def ws_running(self) -> bool:
        return self._ws_running

    def start_ws(
        self,
        loop: asyncio.AbstractEventLoop,
        on_message: Callable[[IncomingMessage], Awaitable[None]],
        on_card_action: Callable[[CardActionEvent], Awaitable[CardActionResult]],
    ) -> None:
        if not self.settings.feishu_configured:
            logger.warning("未配置 FEISHU_APP_ID / FEISHU_APP_SECRET，跳过飞书长连接启动（API 服务仍正常运行）")
            return
        if self._ws_thread and self._ws_thread.is_alive():
            return

        self._main_loop = loop
        self._on_message = on_message
        self._on_card_action = on_card_action
        self._ws_thread = threading.Thread(
            target=self._run_ws_forever,
            name="feishu-ws-gateway",
            daemon=True,
        )
        self._ws_thread.start()
        logger.info("飞书 WebSocket 长连接网关线程已启动")

    def _run_ws_forever(self) -> None:
        import lark_oapi as lark
        import lark_oapi.ws.client as lark_ws_client
        from lark_oapi.event.callback.model.p2_card_action_trigger import (
            CallBackCard,
            CallBackToast,
            P2CardActionTrigger,
            P2CardActionTriggerResponse,
        )

        # 为长连接线程准备独立 asyncio loop，并覆盖 lark_oapi.ws.client 顶层缓存的 loop，
        # 避免与 uvicorn 主事件循环冲突导致 "This event loop is already running"
        ws_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(ws_loop)
        lark_ws_client.loop = ws_loop

        def _handle_message_event(data: Any) -> None:
            try:
                event = data.event
                msg = event.message
                sender = event.sender
                sender_id = getattr(sender, "sender_id", None)
                open_id = getattr(sender_id, "open_id", "") or ""
                mentions = getattr(msg, "mentions", None) or []
                text = extract_plain_text(getattr(msg, "content", "") or "")
                incoming = IncomingMessage(
                    message_id=getattr(msg, "message_id", "") or "",
                    chat_id=getattr(msg, "chat_id", "") or "",
                    chat_type=getattr(msg, "chat_type", "") or "p2p",
                    sender_open_id=open_id,
                    text=text,
                    root_id=getattr(msg, "root_id", "") or "",
                    parent_id=getattr(msg, "parent_id", "") or "",
                    is_at_bot=bool(mentions),
                )
                if self._main_loop and self._on_message:
                    asyncio.run_coroutine_threadsafe(self._on_message(incoming), self._main_loop)
            except Exception as exc:
                logger.exception("解析飞书消息事件失败: %s", exc)

        def _handle_card_action(data: P2CardActionTrigger) -> P2CardActionTriggerResponse:
            resp = P2CardActionTriggerResponse()
            try:
                event = data.event
                action = getattr(event, "action", None)
                ctx = getattr(event, "context", None)
                operator = getattr(event, "operator", None)
                raw_value = getattr(action, "value", None) or {}
                if isinstance(raw_value, str):
                    try:
                        raw_value = json.loads(raw_value)
                    except Exception:
                        raw_value = {"raw": raw_value}

                card_event = CardActionEvent(
                    action_id=str(raw_value.get("action") or ""),
                    operator_open_id=getattr(operator, "open_id", "") or "",
                    chat_id=getattr(ctx, "open_chat_id", "") or "",
                    open_message_id=getattr(ctx, "open_message_id", "") or "",
                    value=raw_value if isinstance(raw_value, dict) else {},
                )
                logger.info(
                    "收到飞书卡片回调 action=%s value=%s msg=%s",
                    card_event.action_id,
                    card_event.value,
                    card_event.open_message_id,
                )

                if self._main_loop and self._on_card_action:
                    fut = asyncio.run_coroutine_threadsafe(self._on_card_action(card_event), self._main_loop)
                    # 飞书要求卡片回调 3 秒内返回，留安全余量 2.5 秒
                    result: CardActionResult = fut.result(timeout=2.5)
                    if result.toast:
                        toast = CallBackToast()
                        toast.type = result.toast_type
                        toast.content = result.toast
                        resp.toast = toast
                    if result.updated_card:
                        card = CallBackCard()
                        card.type = "raw"
                        card.data = result.updated_card
                        resp.card = card
            except TimeoutError:
                toast = CallBackToast()
                toast.type = "info"
                toast.content = "处理中，结果将稍后更新…"
                resp.toast = toast
            except Exception as exc:
                logger.exception("处理飞书卡片回调失败: %s", exc)
                toast = CallBackToast()
                toast.type = "error"
                toast.content = f"操作失败：{exc}"
                resp.toast = toast
            return resp

        dispatcher = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(_handle_message_event)
            .register_p2_card_action_trigger(_handle_card_action)
            .build()
        )

        ws_client = lark.ws.Client(
            self.settings.feishu_app_id,
            self.settings.feishu_app_secret,
            event_handler=dispatcher,
            log_level=lark.LogLevel.INFO,
        )
        try:
            self._ws_running = True
            ws_client.start()
        except Exception as exc:
            logger.exception("飞书长连接异常退出: %s", exc)
        finally:
            self._ws_running = False

    # ---------- 同步调用包装为 async，防止阻塞 FastAPI 事件循环 ----------

    async def send_text(
        self,
        chat_id: str,
        text: str,
        root_id: str = "",
        reply_to_message_id: str = "",
    ) -> str | None:
        content = json.dumps({"text": text}, ensure_ascii=False)
        return await self._send_raw(
            chat_id=chat_id,
            msg_type="text",
            content=content,
            root_id=root_id,
            reply_to_message_id=reply_to_message_id,
        )

    async def send_card(
        self,
        chat_id: str,
        card: dict[str, Any],
        root_id: str = "",
        reply_to_message_id: str = "",
    ) -> str | None:
        content = json.dumps(card, ensure_ascii=False)
        return await self._send_raw(
            chat_id=chat_id,
            msg_type="interactive",
            content=content,
            root_id=root_id,
            reply_to_message_id=reply_to_message_id,
        )

    async def update_card(self, message_id: str, card: dict[str, Any]) -> bool:
        if not self._client or not message_id:
            return False

        def _patch() -> bool:
            from lark_oapi.api.im.v1 import PatchMessageRequest, PatchMessageRequestBody

            req = (
                PatchMessageRequest.builder()
                .message_id(message_id)
                .request_body(
                    PatchMessageRequestBody.builder()
                    .content(json.dumps(card, ensure_ascii=False))
                    .build()
                )
                .build()
            )
            res = self._client.im.v1.message.patch(req)
            if not res.success():
                logger.error("更新飞书卡片失败 code=%s msg=%s", res.code, res.msg)
                return False
            return True

        return await asyncio.to_thread(_patch)

    async def _send_raw(
        self,
        chat_id: str,
        msg_type: str,
        content: str,
        root_id: str = "",
        reply_to_message_id: str = "",
    ) -> str | None:
        if not self._client:
            logger.info("[DryRun Feishu] chat=%s root=%s type=%s", chat_id, root_id, msg_type)
            return None

        target_reply_id = reply_to_message_id or root_id

        def _do_send() -> str | None:
            from lark_oapi.api.im.v1 import (
                CreateMessageRequest,
                CreateMessageRequestBody,
                ReplyMessageRequest,
                ReplyMessageRequestBody,
            )

            if target_reply_id:
                use_thread = bool(root_id)
                req = (
                    ReplyMessageRequest.builder()
                    .message_id(target_reply_id)
                    .request_body(
                        ReplyMessageRequestBody.builder()
                        .msg_type(msg_type)
                        .content(content)
                        .reply_in_thread(use_thread)
                        .build()
                    )
                    .build()
                )
                res = self._client.im.v1.message.reply(req)
                # 单聊(P2P)不支持 reply_in_thread=True（常见错误码 230071/230072），自动降级为普通回复
                if not res.success() and use_thread and getattr(res, "code", None) in (230071, 230072):
                    req = (
                        ReplyMessageRequest.builder()
                        .message_id(target_reply_id)
                        .request_body(
                            ReplyMessageRequestBody.builder()
                            .msg_type(msg_type)
                            .content(content)
                            .reply_in_thread(False)
                            .build()
                        )
                        .build()
                    )
                    res = self._client.im.v1.message.reply(req)
            else:
                req = (
                    CreateMessageRequest.builder()
                    .receive_id_type("chat_id")
                    .request_body(
                        CreateMessageRequestBody.builder()
                        .receive_id(chat_id)
                        .msg_type(msg_type)
                        .content(content)
                        .build()
                    )
                    .build()
                )
                res = self._client.im.v1.message.create(req)

            if not res.success():
                logger.error("发送飞书消息失败 code=%s msg=%s", res.code, res.msg)
                return None
            return getattr(res.data, "message_id", None)

        return await asyncio.to_thread(_do_send)
