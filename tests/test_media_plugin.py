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
    async def fetch_category(
        self,
        category: str,
        limit: int = 6,
        *,
        enrich_details: bool = True,
    ) -> list[TrendingItem]:
        data = {
            "tv": [
                TrendingItem(
                    item_key="douban:1",
                    category="tv",
                    title="云初令",
                    douban_id="1",
                    year="2026",
                    rating=8.3,
                    episodes_info="24集全",
                    updated_episodes=24,
                    total_episodes=24,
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
                    douban_id="2",
                    year="2026",
                    rating=7.4,
                    total_episodes=12,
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

    async def enrich_episode_details(self, items: list[TrendingItem]) -> None:
        return None

    async def lookup_expected_episodes(self, query: str) -> tuple[int, str]:
        if "云初令" in query:
            return 24, "24集全"
        return 0, ""


class FakeQAS:
    def __init__(self, all_dead: bool = False) -> None:
        self.tasks: list[dict[str, Any]] = []
        self.ran_tasks: list[str] = []
        self.all_dead = all_dead

    @staticmethod
    def build_subdir_shareurl(shareurl: str, dir_fid: str) -> str:
        return f"{shareurl.split('#', 1)[0]}#/list/share/{dir_fid}-dir"

    async def get_data(self) -> dict[str, Any]:
        return {
            "tasklist": list(self.tasks),
            "magic_regex": {},
            "task_plugins_config_default": {"alist_sync": {"enable": False, "save_path": ""}},
        }

    async def search_sources(self, query: str, deep: bool = False) -> list[dict[str, Any]]:
        if self.all_dead:
            return [
                {"taskname": f"{query} 4K 死链1", "shareurl": "https://pan.quark.cn/s/dead00001", "datetime": "2026-12-18"},
                {"taskname": f"{query} 4K 死链2", "shareurl": "https://pan.quark.cn/s/dead00002", "datetime": "2026-12-17"},
            ]
        return [
            {
                "taskname": f"{query} 4K 死链高分",
                "shareurl": "https://pan.quark.cn/s/dead00001",
                "datetime": "2026-12-18",
            },
            {
                "taskname": f"{query} 串台合集假源",
                "shareurl": "https://pan.quark.cn/s/mismatch01",
                "datetime": "2026-12-18",
            },
            {
                "taskname": f"{query} 仅2集残源",
                "shareurl": "https://pan.quark.cn/s/partial001",
                "datetime": "2026-12-18",
            },
            {
                "taskname": f"{query} 全24集4K",
                "shareurl": "https://pan.quark.cn/s/valid4k01",
                "datetime": "2026-12-17",
            },
        ]

    async def get_share_detail(
        self,
        shareurl: str,
        task: dict[str, Any] | None = None,
        stoken: str = "",
    ) -> dict[str, Any]:
        if "dead000" in shareurl:
            return {"success": False, "data": {"error": "分享链接已失效"}}
        if "mismatch01" in shareurl:
            return {
                "success": True,
                "data": {
                    "stoken": "tk_mis",
                    "share": {"title": "BBC纪录片合集78部"},
                    "list": [{"dir": True, "fid": "f_bbc", "file_name": "BBC纪录片"}],
                },
            }
        if "partial001" in shareurl:
            return {
                "success": True,
                "data": {
                    "stoken": "tk_part",
                    "share": {"title": "云初令 更新2集"},
                    "list": [
                        {"dir": False, "fid": "p1", "file_name": "云初令.E01.mp4"},
                        {"dir": False, "fid": "p2", "file_name": "云初令.E02.mp4"},
                    ],
                },
            }
        # valid4k01：根目录包裹 1 个子目录，下钻后可见全 24 集
        if "f_sub_24" in shareurl:
            return {
                "success": True,
                "data": {
                    "stoken": "tk_ok",
                    "list": [
                        {"dir": False, "fid": f"e{i}", "file_name": f"云初令.S01E{i:02d}.2160p.mp4"}
                        for i in range(1, 25)
                    ],
                },
            }
        return {
            "success": True,
            "data": {
                "stoken": "tk_ok",
                "share": {"title": "云初令 4K"},
                "list": [{"dir": True, "fid": "f_sub_24", "file_name": "云初令 4K全24集"}],
            },
        }

    async def recommend_regex(self, files: list[str], taskname: str, magic_regex=None, hint: str = "") -> dict[str, Any]:
        return {
            "key": "$TV_AUTO",
            "label": "剧集智能重命名（通用）",
            "definition": {
                "pattern": r".*E(\d+).*\.(mp4|mkv)",
                "replace": "{TASKNAME}.{SEASON}{EPISODE}.{EXT}",
            },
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
            "savepath": f"/NAS/{category}/{taskname}",
            "pattern": pattern or "$TV_AUTO",
            "replace": replace,
            "organize_seasons": category in {"电视剧", "动漫", "儿童"},
            "recursive_rename": True,
            "exclude_extras": True,
            "addition": {
                "alist_sync": {"enable": True, "save_path": f"/{category}/{taskname}"},
                "alist_strm_gen": {"auto_gen": False},
            },
        }

    async def add_task(self, task: dict[str, Any]) -> dict[str, Any]:
        self.tasks.append(task)
        return {"success": True, "data": task}

    async def update_tasklist(self, tasklist: list[dict[str, Any]]) -> dict[str, Any]:
        self.tasks = list(tasklist)
        return {"success": True}

    async def run_task_now(self, task: dict[str, Any], timeout: float = 120.0) -> list[str]:
        self.ran_tasks.append(task["taskname"])
        return [f"✅《{task['taskname']}》添加追更：24 个文件", "alist_sync 已同步 24 个文件到本地"]


def _build_env(tmp_path: Path, all_dead: bool = False):
    settings = Settings(
        data_dir=str(tmp_path),
        feishu_allowed_open_ids="ou_owner",
        media_trending_categories="tv,anime",
    )
    storage = HubStorage(settings.db_path)
    feishu = FakeFeishu()
    qas = FakeQAS(all_dead=all_dead)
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

        # 2. 定时推送上新推荐 → 全宽 markdown + 紧凑 action 按钮（无 div.extra 挤压正文）
        targets = router.resolve_notify_targets(NotifyPayload(channel="media", title="t"))
        res1 = await plugin.push_scheduled_trending(targets)
        assert res1 == {"pushed": 1, "items": 2}
        trending_card = feishu.sent_cards[0]["card"]
        assert all(el.get("tag") != "div" for el in trending_card["elements"])
        assert "24集全" in str(trending_card)
        assert "共12集" in str(trending_card)

        # 重复定时触发应去重静默
        res2 = await plugin.push_scheduled_trending(targets)
        assert res2["pushed"] == 0
        assert res2["reason"] == "all_seen"

        # 3. 从上新推荐卡片点击「🔍 1.云初令」按钮（携带豆瓣集数 24）
        card_res = await router.dispatch_card_action(
            CardActionEvent(
                action_id="media.search",
                operator_open_id="ou_owner",
                chat_id="oc_group_1",
                open_message_id="om_card_1",
                value={
                    "action": "media.search",
                    "query": "云初令",
                    "hint_category": "电视剧",
                    "expected_episodes": 24,
                    "episodes_badge": "24集全",
                },
            )
        )
        assert "搜索" in card_res.toast
        await asyncio.gather(*list(plugin._bg_tasks))

        # 应过滤死链与串台 BBC 源，并把下钻实测 24 集的源排在第 1 位（高于仅 2 集的残源）
        search_card = feishu.sent_cards[-1]["card"]
        search_text = str(search_card)
        assert "集数匹配" in search_text
        assert "BBC纪录片" not in search_text
        assert "死链" not in search_text

        pick_row = next(
            el for el in search_card["elements"]
            if el.get("tag") == "action" and el["actions"][0]["value"].get("action") == "media.select_source"
        )
        assert len(pick_row["actions"]) == 2  # valid4k01 + partial001
        session_token = pick_row["actions"][0]["value"]["token"]

        # 4. 点击「选源 1」（即 24 集全源）进入确认入库卡片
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
        assert "24 个文件" in str(confirm_card)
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
        assert qas.tasks[0]["savepath"] == "/NAS/电视剧/云初令"
        assert qas.tasks[0]["pattern"] == "$TV_AUTO"
        assert qas.tasks[0]["replace"] == ""
        assert qas.tasks[0]["organize_seasons"] is True
        assert qas.tasks[0]["recursive_rename"] is True
        assert qas.tasks[0]["exclude_extras"] is True
        assert qas.tasks[0]["addition"]["alist_sync"]["save_path"] == "/电视剧/云初令"
        assert qas.tasks[0]["shareurl"] == "https://pan.quark.cn/s/valid4k01"
        assert qas.ran_tasks == ["云初令"]
        saved_card = feishu.updated_cards[-1]["card"]
        assert "/video/电视剧/云初令" in str(saved_card)
        assert "$TV_AUTO" in str(saved_card)

    asyncio.run(_run())


def test_all_dead_links_are_never_returned(tmp_path: Path) -> None:
    async def _run() -> None:
        _, _, feishu, _, router, plugin = _build_env(tmp_path, all_dead=True)
        await router.dispatch_card_action(
            CardActionEvent(
                action_id="media.search",
                operator_open_id="ou_owner",
                chat_id="oc_group_1",
                open_message_id="om_card_1",
                value={"action": "media.search", "query": "绝版剧"},
            )
        )
        await asyncio.gather(*list(plugin._bg_tasks))
        card = feishu.sent_cards[-1]["card"]
        assert "未找到" in card["header"]["title"]["content"]
        assert "2 条已失效" in str(card)
        assert "选源 1" not in str(card)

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


def test_multi_season_share_strips_season_suffix_and_drills_past_ad_files(tmp_path: Path) -> None:
    async def _run() -> None:
        _, _, _, qas, _, plugin = _build_env(tmp_path)

        orig_detail = qas.get_share_detail

        async def _multi_season_detail(shareurl: str, task=None, stoken: str = "") -> dict[str, Any]:
            if "f_s1" in shareurl:
                return {
                    "success": True,
                    "data": {
                        "stoken": "tk_ms",
                        "list": [
                            {"dir": False, "fid": "v1", "file_name": "01 4K.mkv"},
                            {"dir": False, "fid": "v2", "file_name": "02(1).mp4"},
                        ],
                    },
                }
            if "f_s2" in shareurl:
                return {
                    "success": True,
                    "data": {
                        "stoken": "tk_ms",
                        "list": [
                            {"dir": False, "fid": "v3", "file_name": "S02E01.mp4"},
                        ],
                    },
                }
            if "multiseason01" in shareurl:
                return {
                    "success": True,
                    "data": {
                        "stoken": "tk_ms",
                        "share": {"title": "剑来 第二季 4K"},
                        "list": [
                            {"dir": False, "fid": "ad1", "file_name": "关注公众号.jpg"},
                            {"dir": True, "fid": "f_s1", "file_name": "S1"},
                            {"dir": True, "fid": "f_s2", "file_name": "S2"},
                        ],
                    },
                }
            return await orig_detail(shareurl, task=task, stoken=stoken)

        qas.get_share_detail = _multi_season_detail  # type: ignore[method-assign]
        card = await plugin._build_confirm_card_for_url(
            share_url="https://pan.quark.cn/s/multiseason01",
            query_hint="剑来 第二季",
            hint_category="动漫",
        )
        card_text = str(card)
        assert "确认入库追更：《剑来》" in card["header"]["title"]["content"]
        assert "剑来 第二季" not in card["header"]["title"]["content"]
        assert "3 个文件" in card_text

    asyncio.run(_run())
