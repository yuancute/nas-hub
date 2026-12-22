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
            {
                "message_id": msg_id,
                "chat_id": chat_id,
                "text": text,
                "root_id": root_id,
                "reply_to_message_id": reply_to_message_id,
            }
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
            {
                "message_id": msg_id,
                "chat_id": chat_id,
                "card": card,
                "root_id": root_id,
                "reply_to_message_id": reply_to_message_id,
            }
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
        deep_catchup_delay=0.0,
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


def test_search_card_has_quark_link_buttons_and_filters_m4a_audiobook_dir(tmp_path: Path) -> None:
    async def _run() -> None:
        _, _, feishu, qas, router, plugin = _build_env(tmp_path)

        orig_search = qas.search_sources
        orig_detail = qas.get_share_detail

        async def _search_with_audiobook(query: str, deep: bool = False) -> list[dict[str, Any]]:
            base = await orig_search(query, deep=deep)
            base.insert(
                0,
                {
                    "taskname": f"{query} 4K 全集",
                    "shareurl": "https://pan.quark.cn/s/audio0001",
                    "datetime": "2026-12-18",
                },
            )
            return base

        async def _detail_with_audiobook(shareurl: str, task=None, stoken: str = "") -> dict[str, Any]:
            if "f_audio_dir" in shareurl:
                return {
                    "success": True,
                    "data": {
                        "stoken": "tk_au",
                        "list": [
                            {"dir": False, "fid": "a1", "file_name": "001-《云初令》001.m4a"},
                            {"dir": False, "fid": "a2", "file_name": "002-《云初令》002.m4a"},
                            {"dir": False, "fid": "a3", "file_name": "reader.txt"},
                        ],
                    },
                }
            if "audio0001" in shareurl:
                return {
                    "success": True,
                    "data": {
                        "stoken": "tk_au",
                        "share": {"title": "云初令"},
                        "list": [{"dir": True, "fid": "f_audio_dir", "file_name": "云初令"}],
                    },
                }
            return await orig_detail(shareurl, task=task, stoken=stoken)

        qas.search_sources = _search_with_audiobook  # type: ignore[method-assign]
        qas.get_share_detail = _detail_with_audiobook  # type: ignore[method-assign]

        await router.dispatch_card_action(
            CardActionEvent(
                action_id="media.search",
                operator_open_id="ou_owner",
                chat_id="oc_group_1",
                open_message_id="om_card_1",
                value={"action": "media.search", "query": "云初令"},
            )
        )
        await asyncio.gather(*list(plugin._bg_tasks))

        card = feishu.sent_cards[-1]["card"]
        card_text = str(card)
        # .m4a 有声书目录应被过滤掉
        assert "audio0001" not in card_text
        # 有效源必须带有夸克外链直达按钮
        link_rows = [
            el for el in card["elements"]
            if el.get("tag") == "action" and any(a.get("url") for a in el.get("actions", []))
        ]
        assert len(link_rows) == 1
        urls = [a["url"] for a in link_rows[0]["actions"]]
        assert "https://pan.quark.cn/s/valid4k01" in urls
        assert any("夸克 1" in a["text"]["content"] for a in link_rows[0]["actions"])

    asyncio.run(_run())


def test_confirm_card_shows_dry_run_overview_and_zero_transfer_warning(tmp_path: Path) -> None:
    async def _run() -> None:
        _, _, _, qas, _, plugin = _build_env(tmp_path)

        async def _preview_ok(task: dict[str, Any], magic_regex=None, shareurl: str = "", stoken: str = "") -> dict[str, Any]:
            return {
                "items": [
                    {
                        "type": "file",
                        "file_name": "01 4K.mkv",
                        "final_name": "云初令.S01E01.mkv",
                        "quark_dir": "/NAS/电视剧/云初令/Season 01",
                        "status": "transfer",
                    },
                    {
                        "type": "file",
                        "file_name": "02.mkv",
                        "final_name": "云初令.S01E02.mkv",
                        "quark_dir": "/NAS/电视剧/云初令/Season 01",
                        "status": "transfer",
                    },
                    {
                        "type": "file",
                        "file_name": "预告片.mp4",
                        "status": "skipped",
                        "reason": "花絮 / 广告",
                    },
                ],
                "summary": {
                    "total_files": 3,
                    "transfer_count": 2,
                    "skipped_count": 1,
                    "dir_skipped_count": 0,
                    "conflict_count": 0,
                    "quark_base": "/NAS/电视剧/云初令",
                    "nas_base": "/video/电视剧/云初令",
                    "truncated": False,
                },
            }

        qas.preview_transfer_plan = _preview_ok  # type: ignore[attr-defined]
        card = await plugin._build_confirm_card_for_url(
            share_url="https://pan.quark.cn/s/valid4k01",
            query_hint="云初令",
            hint_category="电视剧",
        )
        text = str(card)
        assert card["header"]["template"] == "turquoise"
        assert "Season 01" in text
        assert "预计转存 **2** 个文件" in text
        assert "`01 4K.mkv` → `Season 01/云初令.S01E01.mkv`" in text
        assert any(
            a.get("url") == "https://pan.quark.cn/s/valid4k01"
            for el in card["elements"]
            if el.get("tag") == "action"
            for a in el.get("actions", [])
        )

        # 模拟用户直接转发有声书链接：预演 transfer_count == 0，卡片应切为橙色告警并提示原因
        async def _preview_zero(task: dict[str, Any], magic_regex=None, shareurl: str = "", stoken: str = "") -> dict[str, Any]:
            return {
                "items": [
                    {"type": "file", "file_name": "001.m4a", "status": "skipped", "reason": "不匹配当前命名规则"},
                    {"type": "file", "file_name": "002.m4a", "status": "skipped", "reason": "不匹配当前命名规则"},
                ],
                "summary": {
                    "total_files": 2,
                    "transfer_count": 0,
                    "skipped_count": 2,
                    "dir_skipped_count": 0,
                    "conflict_count": 0,
                    "quark_base": "/NAS/电视剧/两京十五日",
                    "nas_base": "/video/电视剧/两京十五日",
                    "truncated": False,
                },
            }

        qas.preview_transfer_plan = _preview_zero  # type: ignore[attr-defined]
        warn_card = await plugin._build_confirm_card_for_url(
            share_url="https://pan.quark.cn/s/valid4k01",
            query_hint="两京十五日",
            hint_category="电视剧",
        )
        assert warn_card["header"]["template"] == "orange"
        assert "预演未匹配到视频" in warn_card["header"]["title"]["content"]
        assert "不匹配当前命名规则（2项）" in str(warn_card)

    asyncio.run(_run())


def test_execution_warning_card_when_zero_saved_and_alist_fails(tmp_path: Path) -> None:
    from app.plugins.media.cards import build_task_saved_card
    from app.plugins.media.plugin import detect_qas_execution_warning

    lines = [
        "转存账号: 魁梧的雪豹",
        "任务结束：没有新的转存任务",
        "Alist同步: 夸克无新增，检查本地缺失文件",
        "获取夸克文件列表失败，请检查网络或手动刷新alist中的夸克目录",
    ]
    warn = detect_qas_execution_warning(lines, is_update=False)
    assert "未匹配到可转存的视频文件" in warn
    card = build_task_saved_card(
        taskname="两京十五日",
        savepath="/NAS/电视剧/两京十五日",
        regex_label="$TV_AUTO",
        summary_lines=lines,
        warning=warn,
        shareurl="https://pan.quark.cn/s/512fb7f7456e",
    )
    assert card["header"]["template"] == "orange"
    assert "执行提醒" in card["header"]["title"]["content"]
    assert "https://pan.quark.cn/s/512fb7f7456e" in str(card)


def test_deep_search_skips_previous_round_and_digs_beyond_24(tmp_path: Path) -> None:
    async def _run() -> None:
        _, _, feishu, qas, router, plugin = _build_env(tmp_path)

        # 构造 30 条候选：前 24 条高分最新但全部失效，后 6 条分数稍低但真实存活
        raw_pool: list[dict[str, Any]] = []
        for i in range(24):
            raw_pool.append(
                {
                    "taskname": f"两京十五日 4K 杜比视界 HDR 高码 全26集 #{i}",
                    "shareurl": f"https://pan.quark.cn/s/dead{i:03d}",
                    "datetime": f"2026-12-18 12:{i:02d}:00",
                }
            )
        for j in range(6):
            raw_pool.append(
                {
                    "taskname": f"两京十五日 1080P 第{j}版",
                    "shareurl": f"https://pan.quark.cn/s/live{j:03d}",
                    "datetime": f"2026-12-10 08:{j:02d}:00",
                }
            )

        async def _search_pool(query: str, deep: bool = False) -> list[dict[str, Any]]:
            return list(raw_pool) if query == "两京十五日" else []

        async def _detail_pool(shareurl: str, task=None, stoken: str = "") -> dict[str, Any]:
            if "/s/live" in shareurl:
                return {
                    "success": True,
                    "data": {
                        "stoken": "tk_live",
                        "share": {"title": "两京十五日 全26集"},
                        "list": [
                            {"dir": False, "fid": f"f{k}", "file_name": f"两京十五日.S01E{k:02d}.mkv"}
                            for k in range(1, 5)
                        ],
                    },
                }
            return {"success": False, "message": "分享已失效"}

        qas.search_sources = _search_pool  # type: ignore[method-assign]
        qas.get_share_detail = _detail_pool  # type: ignore[method-assign]

        # 第一轮普通搜索：只测前 24 条，全部失效
        await router.dispatch_card_action(
            CardActionEvent(
                action_id="media.search",
                operator_open_id="ou_owner",
                chat_id="oc_group_1",
                open_message_id="om_1",
                value={"action": "media.search", "query": "两京十五日"},
            )
        )
        await asyncio.gather(*list(plugin._bg_tasks))
        round1_card = feishu.sent_cards[-1]["card"]
        assert "未找到" in round1_card["header"]["title"]["content"]
        assert "共检索 30 条候选" in str(round1_card)
        deep_btn = next(
            a
            for el in round1_card["elements"]
            if el.get("tag") == "action"
            for a in el.get("actions", [])
            if a.get("value", {}).get("deep") is True
        )
        assert deep_btn["value"].get("prev_token")

        # 第二轮点击「深度重搜」：自动跳过上轮 24 条死链，直接挖出 25~30 位的存活源
        res2 = await router.dispatch_card_action(
            CardActionEvent(
                action_id="media.search",
                operator_open_id="ou_owner",
                chat_id="oc_group_1",
                open_message_id="om_2",
                value=deep_btn["value"],
            )
        )
        assert "深度翻找" in res2.toast
        await asyncio.gather(*list(plugin._bg_tasks))
        round2_card = feishu.sent_cards[-1]["card"]
        round2_text = str(round2_card)
        assert "深度搜源" in round2_card["header"]["title"]["content"]
        assert "跳过上轮 24 条" in round2_text
        assert "https://pan.quark.cn/s/live00" in round2_text

    asyncio.run(_run())


def test_deep_search_auto_expands_queries_when_alive_sources_insufficient(tmp_path: Path) -> None:
    async def _run() -> None:
        _, _, feishu, qas, router, plugin = _build_env(tmp_path)
        queried: list[str] = []

        async def _search_expand(query: str, deep: bool = False) -> list[dict[str, Any]]:
            queried.append(query)
            if query == "剑来 第二季":
                return [
                    {
                        "taskname": "剑来 第二季 4K 死链",
                        "shareurl": "https://pan.quark.cn/s/deadmain1",
                        "datetime": "2026-12-18",
                    }
                ]
            if query == "剑来":
                return [
                    {
                        "taskname": "剑来 4K 全集",
                        "shareurl": "https://pan.quark.cn/s/expandlive1",
                        "datetime": "2026-12-18",
                    }
                ]
            return []

        async def _detail_expand(shareurl: str, task=None, stoken: str = "") -> dict[str, Any]:
            if "expandlive1" in shareurl:
                return {
                    "success": True,
                    "data": {
                        "stoken": "tk_exp",
                        "share": {"title": "剑来 4K 全集"},
                        "list": [
                            {"dir": False, "fid": "v1", "file_name": "剑来.S02E01.4K.mp4"},
                            {"dir": False, "fid": "v2", "file_name": "剑来.S02E02.4K.mp4"},
                        ],
                    },
                }
            return {"success": False, "message": "已失效"}

        qas.search_sources = _search_expand  # type: ignore[method-assign]
        qas.get_share_detail = _detail_expand  # type: ignore[method-assign]

        await router.dispatch_card_action(
            CardActionEvent(
                action_id="media.search",
                operator_open_id="ou_owner",
                chat_id="oc_group_1",
                open_message_id="om_exp",
                value={"action": "media.search", "query": "剑来 第二季", "deep": True},
            )
        )
        await asyncio.gather(*list(plugin._bg_tasks))

        assert "剑来" in queried
        card = feishu.sent_cards[-1]["card"]
        text = str(card)
        assert "https://pan.quark.cn/s/expandlive1" in text
        assert "已扩词" in text

    asyncio.run(_run())


def test_trending_mobile_compact_buttons_and_card_actions_stay_in_topic(tmp_path: Path) -> None:
    async def _run() -> None:
        _, storage, feishu, _, router, plugin = _build_env(tmp_path)

        # 绑定固定话题
        storage.bind_route("media", "oc_group_1", "om_topic_fixed")

        # 推送上新卡片 → 检查手机端按钮为等宽 column_set 网格 + 超短纯数字「1」
        targets = router.resolve_notify_targets(NotifyPayload(channel="media", title="t"))
        await plugin.push_scheduled_trending(targets)
        trending_card = feishu.sent_cards[0]["card"]
        grid_blocks = [el for el in trending_card["elements"] if el.get("tag") == "column_set"]
        assert grid_blocks
        assert all(el.get("flex_mode") == "none" for el in grid_blocks)
        first_search_btn = grid_blocks[0]["columns"][0]["elements"][0]
        assert first_search_btn["text"]["content"] == "1"
        assert first_search_btn["width"] == "fill"

        # 在固定话题内点击卡片上的搜源按钮 → 新卡片必须回复到原话题（带 root_id 和 reply_to_message_id）
        await router.dispatch_card_action(
            CardActionEvent(
                action_id="media.search",
                operator_open_id="ou_owner",
                chat_id="oc_group_1",
                open_message_id="om_trending_msg",
                value=first_search_btn["value"],
            )
        )
        await asyncio.gather(*list(plugin._bg_tasks))
        sent = feishu.sent_cards[-1]
        assert sent["root_id"] == "om_topic_fixed"
        assert sent["reply_to_message_id"] == "om_trending_msg"

    asyncio.run(_run())


def test_magnet_fallback_search_confirm_and_bt_progress_flow(tmp_path: Path) -> None:
    async def _run() -> None:
        from app.plugins.media.xunlei_client import XunleiNotLoggedInError

        _, storage, feishu, qas, router, plugin = _build_env(tmp_path)
        storage.bind_route("media", "oc_group_1", "om_topic_fixed")

        added_magnets: list[dict[str, Any]] = []
        added_xunlei: list[dict[str, Any]] = []
        xl_logged_in = {"ok": False}

        class FakeQB:
            is_configured = True

            def build_save_path(self, category: str, media_name: str) -> str:
                return f"/video/{category}/{media_name}"

            async def add_magnet(self, magnet_url: str, *, save_path: str, category: str = "", tags: str = "nas-hub") -> dict[str, Any]:
                added_magnets.append({"magnet": magnet_url, "save_path": save_path, "category": category})
                return {"success": True, "save_path": save_path, "message": "ok"}

            async def list_torrents(self, limit: int = 12) -> list[dict[str, Any]]:
                return [
                    {
                        "hash": "abc123",
                        "name": "两京十五日.S01.4K.WEB-DL",
                        "state": "downloading",
                        "state_label": "⬇️ 下载中",
                        "progress_pct": 42.5,
                        "size_str": "18.2 GB",
                        "dlspeed": 12_500_000,
                        "dlspeed_str": "11.9 MB/s",
                        "eta_str": "14m20s",
                        "save_path": "/video/电视剧/两京十五日",
                    }
                ]

        class FakeXunlei:
            def build_save_path(self, category: str, title: str) -> str:
                return f"/video/{category}/{title}"

            async def add_url_task(self, url: str, *, category: str, title: str) -> dict[str, Any]:
                if not xl_logged_in["ok"]:
                    raise XunleiNotLoggedInError("NAS 迅雷尚未扫码登录，请先打开 http://192.168.31.24:2345")
                save_path = self.build_save_path(category, title)
                added_xunlei.append({"url": url, "save_path": save_path, "category": category, "title": title})
                return {"name": title, "save_path": save_path, "task_id": "xl_1"}

            async def list_tasks(self, limit: int = 10) -> tuple[list[dict[str, Any]], dict[str, Any]]:
                return (
                    [
                        {
                            "engine": "xunlei",
                            "id": "xl_1",
                            "name": "沙丘2.4K.HDR.mkv",
                            "progress_pct": 88.0,
                            "state_label": "⚡ 迅雷下载中",
                            "size_str": "24.0 GB",
                            "dlspeed_str": "38.5 MB/s",
                            "eta_str": "",
                            "save_path": "/video/电影/沙丘2",
                        }
                    ],
                    {
                        "logged_in": True,
                        "username": "yuancute",
                        "is_vip": True,
                        "vip_level": 7,
                        "webui_hint": "http://192.168.31.24:2345",
                    },
                )

        async def _fake_pansou_types(query: str, *, cloud_types=None, refresh: bool = False) -> dict[str, list[dict[str, Any]]]:
            return {
                "magnet": [
                    {
                        "title": f"{query} 4K 全26集 36.5GB",
                        "url": "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
                        "datetime": "2026-12-18",
                        "source": "clmao",
                    }
                ],
                "baidu": [
                    {
                        "title": f"{query} 百度4K备份",
                        "url": "https://pan.baidu.com/s/1abc?pwd=1234",
                        "datetime": "2026-12-18",
                        "source": "pansou",
                    }
                ],
            }

        async def _fake_cloud_prober(other_clouds: dict[str, list[dict[str, Any]]], query: str) -> dict[str, list[dict[str, Any]]]:
            out: dict[str, list[dict[str, Any]]] = {}
            for k, items in other_clouds.items():
                out[k] = [{**it, "verified": k in {"baidu", "uc", "115", "aliyun"}} for it in items]
            return out

        plugin.qb = FakeQB()  # type: ignore[assignment]
        plugin.xunlei = FakeXunlei()  # type: ignore[assignment]
        plugin.cloud_prober = _fake_cloud_prober
        qas.search_pansou_by_types = _fake_pansou_types  # type: ignore[attr-defined]

        # 1. 点击「🧲 磁力下载」按钮 → 留在固定话题内返回磁力 + 其他网盘参考卡片
        await router.dispatch_card_action(
            CardActionEvent(
                action_id="media.search_magnet",
                operator_open_id="ou_owner",
                chat_id="oc_group_1",
                open_message_id="om_quark_empty",
                value={"action": "media.search_magnet", "query": "两京十五日", "hint_category": "电视剧"},
            )
        )
        await asyncio.gather(*list(plugin._bg_tasks))
        mag_sent = feishu.sent_cards[-1]
        assert mag_sent["root_id"] == "om_topic_fixed"
        assert mag_sent["reply_to_message_id"] == "om_quark_empty"
        mag_card = mag_sent["card"]
        assert "两京十五日 4K 全26集 36.5GB" in str(mag_card)
        assert "百度网盘" in str(mag_card)

        pick_btn = next(
            a
            for el in mag_card["elements"]
            if el.get("tag") == "action"
            for a in el.get("actions", [])
            if a.get("value", {}).get("action") == "media.select_magnet"
        )

        # 2. 点击「下载 1」 → 原地更新为双引擎确认卡片（⚡ 迅雷主 + 🧲 qB 备）
        sel_res = await router.dispatch_card_action(
            CardActionEvent(
                action_id="media.select_magnet",
                operator_open_id="ou_owner",
                chat_id="oc_group_1",
                open_message_id="om_mag_card",
                value=pick_btn["value"],
            )
        )
        assert sel_res.updated_card is not None
        assert "/video/电视剧/两京十五日" in str(sel_res.updated_card)

        xl_confirm_btn = next(
            a
            for el in sel_res.updated_card["elements"]
            if el.get("tag") == "action"
            for a in el.get("actions", [])
            if a.get("value", {}).get("action") == "media.confirm_magnet"
            and a.get("value", {}).get("engine") == "xunlei"
            and a.get("value", {}).get("category") == "电视剧"
        )
        qb_confirm_btn = next(
            a
            for el in sel_res.updated_card["elements"]
            if el.get("tag") == "action"
            for a in el.get("actions", [])
            if a.get("value", {}).get("action") == "media.confirm_magnet"
            and a.get("value", {}).get("engine") == "qb"
            and a.get("value", {}).get("category") == "电视剧"
        )
        assert xl_confirm_btn["type"] == "primary"

        # 3a. 迅雷尚未扫码时点击 ⚡ 迅雷 → 返回友好提示并提供一键「🧲 改用 qBittorrent 下载」按钮
        await router.dispatch_card_action(
            CardActionEvent(
                action_id="media.confirm_magnet",
                operator_open_id="ou_owner",
                chat_id="oc_group_1",
                open_message_id="om_mag_card",
                value=xl_confirm_btn["value"],
            )
        )
        await asyncio.gather(*list(plugin._bg_tasks))
        err_card = feishu.updated_cards[-1]["card"]
        assert "尚未扫码登录" in str(err_card)
        assert "改用 qBittorrent 下载" in str(err_card)

        # 3b. 点击 🧲 qB 备用按钮 → 推送到 qBittorrent
        await router.dispatch_card_action(
            CardActionEvent(
                action_id="media.confirm_magnet",
                operator_open_id="ou_owner",
                chat_id="oc_group_1",
                open_message_id="om_mag_card",
                value=qb_confirm_btn["value"],
            )
        )
        await asyncio.gather(*list(plugin._bg_tasks))
        assert len(added_magnets) == 1
        assert added_magnets[0]["save_path"] == "/video/电视剧/两京十五日"
        assert "已开始下载" in feishu.updated_cards[-1]["card"]["header"]["title"]["content"]

        # 3c. 迅雷扫码登录后点击 ⚡ 迅雷 → 推送到迅雷
        xl_logged_in["ok"] = True
        await router.dispatch_card_action(
            CardActionEvent(
                action_id="media.confirm_magnet",
                operator_open_id="ou_owner",
                chat_id="oc_group_1",
                open_message_id="om_mag_card",
                value=xl_confirm_btn["value"],
            )
        )
        await asyncio.gather(*list(plugin._bg_tasks))
        assert len(added_xunlei) == 1
        assert added_xunlei[0]["save_path"] == "/video/电视剧/两京十五日"
        assert "NAS 迅雷" in str(feishu.updated_cards[-1]["card"])

        # 4. 直接发送磁力链 & 电驴 ed2k 链 & 发送「下载」查双引擎统一进度
        await router.dispatch_message(
            IncomingMessage(
                message_id="m_mag_direct",
                chat_id="oc_group_1",
                chat_type="group",
                sender_open_id="ou_owner",
                text="沙丘2 magnet:?xt=urn:btih:fedcba9876543210fedcba9876543210fedcba98",
                root_id="om_topic_fixed",
            )
        )
        assert "确认下载：《沙丘2》" in feishu.sent_cards[-1]["card"]["header"]["title"]["content"]

        await router.dispatch_message(
            IncomingMessage(
                message_id="m_ed2k_direct",
                chat_id="oc_group_1",
                chat_type="group",
                sender_open_id="ou_owner",
                text="ed2k://|file|流浪地球2.4K.mp4|1234567890|ABCDEF0123456789ABCDEF0123456789|/",
                root_id="om_topic_fixed",
            )
        )
        ed2k_card = feishu.sent_cards[-1]["card"]
        assert "电驴 ed2k" in str(ed2k_card)
        assert "qBittorrent 备用" not in str(ed2k_card)

        await router.dispatch_message(
            IncomingMessage(
                message_id="m_dl_status",
                chat_id="oc_group_1",
                chat_type="group",
                sender_open_id="ou_owner",
                text="下载",
                root_id="om_topic_fixed",
            )
        )
        status_str = str(feishu.sent_cards[-1]["card"])
        assert "VIP7" in status_str
        assert "88.0%" in status_str
        assert "42.5%" in status_str
        assert "11.9 MB/s" in status_str

    asyncio.run(_run())


def test_trending_8cat_pagination_and_tracked_skip(tmp_path: Path) -> None:
    from app.plugins.media.trending import TrendingPage

    class FakePaginatedTrending:
        def __init__(self) -> None:
            self.warm = False
            self.hk_items = [
                TrendingItem(
                    item_key=f"douban:hk:{i}",
                    category="hk_tv",
                    title="警是个大佬" if i == 1 else f"港剧新片{i}",
                    pubdate="2026-12-15",
                    rating=7.6 if i > 1 else 0.0,
                    nas_category="电视剧",
                    platforms=["优酷"] if i % 2 == 1 else ["腾讯"],
                )
                for i in range(1, 16)
            ]

        def has_cached_pool(self, category: str, **kwargs: Any) -> bool:
            return self.warm and category == "hk_tv"

        async def fetch_category_pool(self, category: str, **kwargs: Any):
            if category == "hk_tv":
                self.warm = True
                return list(self.hk_items), 15
            return [], 0

        async def fetch_category_page(
            self,
            category: str,
            *,
            page: int = 1,
            page_size: int = 10,
            tracked_titles: set[str] | None = None,
            **kwargs: Any,
        ) -> TrendingPage:
            self.warm = True
            start = (page - 1) * page_size
            items = []
            for it in self.hk_items[start : start + page_size]:
                copy = TrendingItem(**it.__dict__)
                if tracked_titles and it.title in tracked_titles:
                    copy.is_tracked = True
                items.append(copy)
            return TrendingPage(
                category=category,
                items=items,
                page=page,
                page_size=page_size,
                total=len(self.hk_items),
                recent_days=30,
                recent_count=15,
            )

        async def fetch_digest(self, categories: list[str], limit_per_category: int = 3, **kwargs: Any):
            return {"hk_tv": self.hk_items[:limit_per_category]}

    async def _run() -> None:
        settings = Settings(
            data_dir=str(tmp_path),
            feishu_allowed_open_ids="ou_owner",
            media_trending_categories="hk_tv",
            media_trending_limit_per_category=10,
            media_trending_digest_per_category=3,
        )
        storage = HubStorage(settings.db_path)
        feishu = FakeFeishu()
        qas = FakeQAS()
        qas.tasks.append({"taskname": "警是个大佬"})
        router = HubRouter(settings=settings, storage=storage, feishu=feishu)  # type: ignore[arg-type]
        fake_trending = FakePaginatedTrending()
        plugin = MediaPlugin(
            settings=settings,
            storage=storage,
            feishu=feishu,  # type: ignore[arg-type]
            qas=qas,  # type: ignore[arg-type]
            trending=fake_trending,  # type: ignore[arg-type]
        )
        router.register_plugin(plugin)

        # 1) 定时推送应自动跳过已在 QAS 追更的《警是个大佬》
        res = await plugin.push_scheduled_trending([("oc_g1", "om_root")])
        assert res == {"pushed": 1, "items": 3}
        sched_text = str(feishu.sent_cards[-1]["card"])
        assert "警是个大佬" not in sched_text
        assert "港剧新片2" in sched_text and "港剧新片4" in sched_text

        # 2) 手动发「港剧」展示第 1 页 10 条，标记《警是个大佬》为 📌在追，按钮为纯数字 1~10
        await router.dispatch_message(
            IncomingMessage(
                message_id="m_hk_1",
                chat_id="oc_g1",
                chat_type="group",
                sender_open_id="ou_owner",
                text="港剧",
                root_id="om_root",
            )
        )
        def _extract_buttons(card: dict[str, Any]) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for el in card.get("elements", []):
                if el.get("tag") == "action":
                    out.extend(el.get("actions", []))
                elif el.get("tag") == "column_set":
                    for col in el.get("columns", []):
                        for sub in col.get("elements", []):
                            if sub.get("tag") == "button":
                                out.append(sub)
            return out

        p1_card = feishu.sent_cards[-1]["card"]
        p1_text = str(p1_card)
        assert "第 1/2 页" in p1_card["header"]["title"]["content"]
        assert "警是个大佬" in p1_text and "<text_tag color='orange'>在追</text_tag>" in p1_text
        assert "<text_tag color='blue'>优酷</text_tag>" in p1_text
        p1_btns = _extract_buttons(p1_card)
        p1_btn_labels = [a["text"]["content"] for a in p1_btns]
        assert "1" in p1_btn_labels and "10" in p1_btn_labels
        assert "搜 10" not in p1_text
        assert "下一页 ➡️" in p1_btn_labels
        assert "下一页 (2/2)" not in p1_text

        # 3) 热缓存点击「下一页」直接同步返回 updated_card（第 2 页 11~15 条），彻底避免回调竞态
        next_btn = next(
            a
            for a in p1_btns
            if a.get("value", {}).get("action") == "media.trending"
            and a.get("value", {}).get("page") == "2"
        )
        warm_res = await router.dispatch_card_action(
            CardActionEvent(
                action_id="media.trending",
                operator_open_id="ou_owner",
                chat_id="oc_g1",
                open_message_id="om_card_hk",
                value=next_btn["value"],
            )
        )
        assert warm_res.updated_card is not None
        p2_card = warm_res.updated_card
        p2_text = str(p2_card)
        assert "第 2/2 页" in p2_card["header"]["title"]["content"]
        assert "港剧新片11" in p2_text and "港剧新片15" in p2_text
        assert "上一页" in p2_text

        # 4) 冷缓存点击「上一页」走后台 update_card 补齐
        fake_trending.warm = False
        prev_btn = next(
            a
            for a in _extract_buttons(p2_card)
            if a.get("value", {}).get("action") == "media.trending"
            and a.get("value", {}).get("page") == "1"
        )
        cold_res = await router.dispatch_card_action(
            CardActionEvent(
                action_id="media.trending",
                operator_open_id="ou_owner",
                chat_id="oc_g1",
                open_message_id="om_card_hk",
                value=prev_btn["value"],
            )
        )
        assert cold_res.updated_card is None
        await asyncio.gather(*list(plugin._bg_tasks))
        back_p1 = feishu.updated_cards[-1]["card"]
        assert "第 1/2 页" in back_p1["header"]["title"]["content"]

    asyncio.run(_run())

