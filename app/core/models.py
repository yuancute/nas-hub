from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol
from pydantic import BaseModel, Field, field_validator


@dataclass
class IncomingMessage:
    message_id: str
    chat_id: str
    chat_type: str  # "p2p" | "group"
    sender_open_id: str
    text: str
    root_id: str = ""
    parent_id: str = ""
    is_at_bot: bool = False


@dataclass
class CardActionEvent:
    action_id: str
    operator_open_id: str
    chat_id: str
    open_message_id: str
    value: dict[str, Any] = field(default_factory=dict)
    root_id: str = ""


@dataclass
class CardActionResult:
    toast: str = ""
    toast_type: Literal["info", "success", "warning", "error"] = "info"
    updated_card: dict[str, Any] | None = None


class NotifyPayload(BaseModel):
    channel: str = Field(default="media", description="目标频道，例如 media / ops / backup")
    source: str = Field(default="external", description="事件来源服务名")
    event: str = Field(default="generic.info", description="事件标识，如 media.saved")
    level: Literal["info", "success", "warn", "error"] = "info"
    title: str
    content: str = ""
    extra: dict[str, Any] = Field(default_factory=dict)
    chat_id: str | None = None
    root_id: str | None = None

    @field_validator("level", mode="before")
    @classmethod
    def _normalize_level(cls, value: Any) -> str:
        raw = str(value or "info").strip().lower()
        if raw == "warning":
            return "warn"
        if raw in {"critical", "fatal"}:
            return "error"
        return raw


class PluginProtocol(Protocol):
    name: str
    channel: str

    def can_handle_message(self, msg: IncomingMessage, bound_channel: str | None) -> bool: ...

    async def handle_message(self, msg: IncomingMessage, bound_channel: str | None) -> bool: ...

    def can_handle_card_action(self, event: CardActionEvent) -> bool: ...

    async def handle_card_action(self, event: CardActionEvent) -> CardActionResult: ...

    def build_notify_card(self, payload: NotifyPayload) -> dict[str, Any] | None: ...
