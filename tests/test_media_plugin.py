from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from app.config import Settings
from app.core.models import CardActionEvent, IncomingMessage, NotifyPayload
from app.core.router import HubRouter
from app.plugins.media.plugin import MediaPlugin
from app.plugins.media.trending import TrendingItem
from app.storage import HubStorage


class FakeFeishu:
    is_configured = True
    ws_running = True

    def __init__(self) -> None:
        self.sent_texts: list[dict[str, Any]] = []
        self.sent_cards: list[dict[str, Any]] = []
        self.updated_cards: list[dict[str, Any]] = []

    async def send_text(
        self,
        chat_id: str,
        text: str,
        root_id: str = "",
        reply_to_message_id: str = "",
    ) -> str:
        msg_id = f"om_txt_{len(self.sent_texts) + 1}"
        self.sent_texts.append(
            {"message_id": msg_id, "chat_id": chat_id, "text": text, "root_id": root_id}
        )
        return msg_id

    async def send_card(
        self,
        chat_id: str,
        card: dict[str, Any],
        root_id: str = "",
        reply_to_message_id: str = "",
    ) -> str:
        msg_id = f"om_card_{len(self.sent_cards) + 1}"
        self.sent_cards.append(
            {"message_id": msg_id, "chat_id": chat_id, "card": card, "root_id": root_id}
        )
        return msg_id

    async def update_card(self, message_id: str, card: dict[str, Any]) -> bool:
        self.updated_cards.append({"message_id": message_id, "card": card})
        return True


class FakeTrending:
    async def fetch_category(self, category: str, limit: int = 6) -> list[TrendingItem]:
        data = {
            "tv": [
                TrendingItem(
                    item_key="douban:1",
                    category="tv",
                    title="云初令",
                    year="2026",
                    rating=8.3,
                    episodes_info="24集全",
                    subtitle="2026 / 中国大陆 / 古装",
                    url="https://movie.douban.com/subject/1/",
                    nas_category="电视剧",
                )
            ],
            "anime": [
                TrendingItem(
                    item_key="douban:2",
                    category="anime",
                    title="愚者之夜",
                    year="2026",
                    rating=7.4,
                    subtitle="2026 / 日本 / 动画",
                    url="https://movie.douban.com/subject/2/",
                    nas_category="动漫",
                )
            ],
        }
        return data.get(category, [])[:limit]

    async def fetch_digest(
        self,
        categories: list[str],
        limit_per_category: int = 5,
        unseen_filter: set[str] | None = None,
    ) -> dict[str, list[TrendingItem]]:
        out: dict[str, list[TrendingItem]] = {}
        for c in categories:
            items = await self.fetch_category(c, limit=limit_per_category)
            if items:
                out[c] = items
        return out


class FakeQAS:
    def __init__(self) -> None:
        self.tasks: list[dict[str, Any]] = []
        self.ran_tasks: list[str] = []

    async def get_data(self) -> dict[str, Any]:
        return {
            "tasklist": list(self.tasks),
            "magic_regex": {},
            "task_plugins_config_default": {"alist_sync": {"enable": False, "save_path": ""}},
        }

    async def search_sources(self, query: str, deep: bool = False) -> list[dict[str, Any]]:
        return [
            {
                "taskname": f"{query} 4K 高码 全集",
                "shareurl": "https://pan.quark.cn/s/valid4k01",
                "datetime": "2026-12-18",
            },
            {
                "taskname": f"{query} 已失效源",
                "shareurl": "https://pan.quark.cn/s/dead00001",
                "datetime": "2026-12-17",
            },
        ]

    async def get_share_detail(self, shareurl: str, task: dict[str, Any] | None = None) -> dict[str, Any]:
        if "dead00001" in shareurl:
            return {"success": False, "data": {"error": "分享链接已失效"}}
        return {
            "success": True,
            "data": {
                "share": {"title": "云初令 4K"},
                "list": [
                    {"dir": False, "file_name": "云初令.E01.2160p.mp4"},
                    {"dir": False, "file_name": "云初令.E02.2160p.mp4"},
                ],
            },
        }

    async def recommend_regex(self, files: list[str], taskname: str, magic_regex=None, hint: str = "") -> dict[str, Any]:
        return {
            "pattern": r".*E(\d+).*\.(mp4|mkv)",
            "replace": rf"{taskname}.S01E\1.\2",
            "label": "通用剧集 S01Exx",
        }

    def build_task_payload(
        self,
        taskname: str,
        shareurl: str,
        category: str,
        pattern: str = "",
        replace: str = "",
        default_plugins=None,
    ) -> dict[str, Any]:
        return {
            "taskname": taskname,
            "shareurl": shareurl,
            "savepath": f"/{category}/{taskname}",
            "pattern": pattern,
            "replace": replace,
            "addition": {"alist_sync": {"enable": True, "save_path": ""}},
        }

    async def add_task(self, task: dict[str, Any]) -> dict[str, Any]:
        self.tasks.append(task)
        return {"success": True, "data": task}

    async def update_tasklist(self, tasklist: list[dict[str, Any]]) -> dict[str, Any]:
        self.tasks = list(tasklist)
        return {"success": True}

    async def run_task_now(self, task: dict[str, Any], timeout: float = 120.0) -> list[str]:
        self.ran_tasks.append(task["taskname"])
        return [f"✅《{task['taskname']}》添加追更：2 个文件", "alist_sync 已同步 2 个文件到本地"]


def _build_env(tmp_path: Path):
    settings = Settings(
        data_dir=str(tmp_path),
        feishu_allowed_open_ids="ou_owner",
        media_trending_categories="tv,anime",
    )
    storage = HubStorage(settings.db_path)
    feishu = FakeFeishu()
    qas = FakeQAS()
    trending = FakeTrending()
    router = HubRouter(settings=settings, storage=storage, feishu=feishu)  # type: ignore[arg-type]
    plugin = MediaPlugin(
        settings=settings,
        storage=storage,
        feishu=feishu,  # type: ignore[arg-type]
        qas=qas,  # type: ignore[arg-type]
        trending=trending,  # type: ignore[arg-type]
    )
    router.register_plugin(plugin)
    return settings, storage, feishu, qas, router, plugin


def test_bind_trending_search_select_confirm_full_flow(tmp_path: Path) -> None:
    async def _run() -> None:
        _, storage, feishu, qas, router, plugin = _build_env(tmp_path)

        # 1. /bind media 绑定话题
        await router.dispatch_message(
            IncomingMessage(
                message_id="m_bind",
                chat_id="oc_group_1",
                chat_type="group",
                sender_open_id="ou_owner",
                text="/bind media",
                root_id="om_topic_media",
            )
        )
        assert storage.resolve_channel("oc_group_1", "om_topic_media") == "media"

        # 2. 定时推送上新推荐 → 首次推送成功，第二次同日静默去重
        targets = router.resolve_notify_targets(NotifyPayload(channel="media", title="t"))
        res1 = await plugin.push_scheduled_trending(targets)
        assert res1 == {"pushed": 1, "items": 2}
        assert len(feishu.sent_cards) == 1
        assert "云初令" in str(feishu.sent_cards[0]["card"])

        res2 = await plugin.push_scheduled_trending(targets)
        assert res2["pushed"] == 0
        assert res2["reason"] == "all_seen"

        # 3. 从上新推荐卡片点击「🔍 搜源」按钮
        card_res = await router.dispatch_card_action(
            CardActionEvent(
                action_id="media.search",
                operator_open_id="ou_owner",
                chat_id="oc_group_1",
                open_message_id="om_card_1",
                value={"action": "media.search", "query": "云初令", "hint_category": "电视剧"},
            )
        )
        assert "搜索" in card_res.toast
        await asyncio.gather(*list(plugin._bg_tasks))

        # 搜源结果卡片应过滤掉 dead00001，仅保留 valid4k01
        search_card = feishu.sent_cards[-1]["card"]
        assert "云初令" in search_card["header"]["title"]["content"]
        select_btn = next(
            el["extra"] for el in search_card["elements"] if el.get("tag") == "div" and "extra" in el
        )
        session_token = select_btn["value"]["token"]

        # 4. 点击「选此源」进入确认入库卡片
        sel_res = await router.dispatch_card_action(
            CardActionEvent(
                action_id="media.select_source",
                operator_open_id="ou_owner",
                chat_id="oc_group_1",
                open_message_id="om_card_2",
                value={"action": "media.select_source", "token": session_token, "index": 0},
            )
        )
        assert sel_res.updated_card is not None
        await asyncio.gather(*list(plugin._bg_tasks))

        confirm_card = feishu.updated_cards[-1]["card"]
        assert "确认入库追更" in confirm_card["header"]["title"]["content"]
        action_el = next(el for el in confirm_card["elements"] if el.get("tag") == "action")
        confirm_token = action_el["actions"][0]["value"]["token"]

        # 5. 点击「电视剧」分类确认入库并执行同步
        save_res = await router.dispatch_card_action(
            CardActionEvent(
                action_id="media.confirm_save",
                operator_open_id="ou_owner",
                chat_id="oc_group_1",
                open_message_id="om_card_2",
                value={"action": "media.confirm_save", "token": confirm_token, "category": "电视剧"},
            )
        )
        assert save_res.updated_card is not None
        await asyncio.gather(*list(plugin._bg_tasks))

        assert len(qas.tasks) == 1
        assert qas.tasks[0]["savepath"] == "/电视剧/云初令"
        assert qas.tasks[0]["addition"]["alist_sync"]["enable"] is True
        assert qas.ran_tasks == ["云初令"]
        final_card = feishu.updated_cards[-1]["card"]
        assert "入库完成" in final_card["header"]["title"]["content"]

    asyncio.run(_run())


def test_unauthorized_user_rejected(tmp_path: Path) -> None:
    async def _run() -> None:
        _, _, feishu, _, router, _ = _build_env(tmp_path)
        await router.dispatch_message(
            IncomingMessage(
                message_id="m_unauth",
                chat_id="oc_p2p",
                chat_type="p2p",
                sender_open_id="ou_stranger",
                text="上新",
            )
        )
        assert len(feishu.sent_texts) == 1
        assert "白名单" in feishu.sent_texts[0]["text"]
        assert len(feishu.sent_cards) == 0

    asyncio.run(_run())


def test_share_link_direct_forward(tmp_path: Path) -> None:
    async def _run() -> None:
        _, _, feishu, _, router, _ = _build_env(tmp_path)
        await router.dispatch_message(
            IncomingMessage(
                message_id="m_link",
                chat_id="oc_p2p",
                chat_type="p2p",
                sender_open_id="ou_owner",
                text="刚看到的 4K 好剧 https://pan.quark.cn/s/valid4k01 提取码：ab12",
            )
        )
        assert len(feishu.sent_cards) == 1
        assert "确认入库追更" in feishu.sent_cards[0]["card"]["header"]["title"]["content"]

    asyncio.run(_run())
