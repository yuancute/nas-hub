from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def test_health_and_notify_api(tmp_path: Path) -> None:
    cfg = Settings(
        data_dir=str(tmp_path),
        feishu_default_media_chat_id="oc_media_default",
    )
    app = create_app(settings=cfg, start_background=False)

    with TestClient(app) as client:
        r_health = client.get("/health")
        assert r_health.status_code == 200
        body = r_health.json()
        assert body["status"] == "ok"
        assert "media" in body["plugins"]

        # 模拟 quark-auto-save 发出的 share_invalid Webhook 事件
        r_notify = client.post(
            "/api/notify",
            json={
                "channel": "media",
                "source": "quark-auto-save",
                "event": "media.share_invalid",
                "level": "warn",
                "title": "分享链接失效：云初令",
                "content": "该分享已被取消",
                "extra": {"taskname": "云初令"},
            },
        )
        assert r_notify.status_code == 200
        data = r_notify.json()
        assert data["success"] is True
        assert data["data"]["delivered"] == 1
        assert data["data"]["targets"] == [{"chat_id": "oc_media_default", "root_id": ""}]

        # 绑定路由后 /api/routes 可查询
        app.state.storage.bind_route("media", "oc_group_99", "om_root_1")
        r_routes = client.get("/api/routes")
        assert r_routes.status_code == 200
        assert r_routes.json()["data"][0]["chat_id"] == "oc_group_99"


def test_notify_coalesces_media_saved_and_synced_into_single_card(tmp_path: Path) -> None:
    cfg = Settings(
        data_dir=str(tmp_path),
        feishu_default_media_chat_id="oc_media_default",
    )
    app = create_app(settings=cfg, start_background=False)

    sent_cards: list[tuple[str, str, dict]] = []
    updated_cards: list[tuple[str, dict]] = []

    async def fake_send_card(chat_id: str, card: dict, root_id: str = "", reply_to_message_id: str = "") -> str:
        msg_id = f"om_msg_{len(sent_cards) + 1}"
        sent_cards.append((chat_id, root_id, card))
        return msg_id

    async def fake_update_card(message_id: str, card: dict) -> bool:
        updated_cards.append((message_id, card))
        return True

    app.state.feishu._client = object()  # 模拟已配置飞书客户端
    app.state.feishu.send_card = fake_send_card
    app.state.feishu.update_card = fake_update_card

    with TestClient(app) as client:
        # 1. QAS 先发 media.saved
        r1 = client.post(
            "/api/notify",
            json={
                "channel": "media",
                "source": "quark-auto-save",
                "event": "media.saved",
                "level": "info",
                "title": "《警是个大佬》新增追更 1 个文件",
                "content": "警是个大佬.S01E06.mkv",
                "extra": {
                    "taskname": "警是个大佬",
                    "files": ["警是个大佬.S01E06.mkv"],
                    "count": 1,
                },
            },
        )
        assert r1.status_code == 200
        assert r1.json()["data"]["delivered"] == 1
        assert len(sent_cards) == 1
        assert len(updated_cards) == 0

        # 2. 1 秒后 alist_sync 发同一集的 media.synced（带 Season 01/ 前缀）→ 应原地更新原卡片，不发第二条
        r2 = client.post(
            "/api/notify",
            json={
                "channel": "media",
                "source": "quark-auto-save",
                "event": "media.synced",
                "level": "info",
                "title": "《警是个大佬》已同步 1 个文件到本地",
                "content": "Season 01/警是个大佬.S01E06.mkv",
                "extra": {
                    "taskname": "警是个大佬",
                    "files": ["Season 01/警是个大佬.S01E06.mkv"],
                    "count": 1,
                },
            },
        )
        assert r2.status_code == 200
        d2 = r2.json()["data"]
        assert d2["updated"] == 1
        assert len(sent_cards) == 1  # 仍然只发过 1 条消息
        assert len(updated_cards) == 1
        msg_id, merged_card = updated_cards[0]
        assert msg_id == "om_msg_1"
        assert merged_card["header"]["template"] == "green"
        assert "警是个大佬" in merged_card["header"]["title"]["content"]
        body_md = merged_card["elements"][0]["content"]
        assert "夸克转存 ✅ · 本地同步 ✅" in body_md
        assert "Season 01/警是个大佬.S01E06.mkv" in body_md
        assert body_md.count("S01E06.mkv") == 1

        # 3. 同一集的重复 media.synced 再次到达 → 直接去重跳过
        r3 = client.post(
            "/api/notify",
            json={
                "channel": "media",
                "source": "quark-auto-save",
                "event": "media.synced",
                "level": "info",
                "title": "《警是个大佬》已同步 1 个文件到本地",
                "content": "Season 01/警是个大佬.S01E06.mkv",
                "extra": {
                    "taskname": "警是个大佬",
                    "files": ["Season 01/警是个大佬.S01E06.mkv"],
                    "count": 1,
                },
            },
        )
        assert r3.status_code == 200
        assert r3.json()["data"]["deduped"] == 1
        assert len(sent_cards) == 1
        assert len(updated_cards) == 1

        # 4. 新一集 E07 的 media.saved → 正常发新卡片
        r4 = client.post(
            "/api/notify",
            json={
                "channel": "media",
                "source": "quark-auto-save",
                "event": "media.saved",
                "level": "info",
                "title": "《警是个大佬》新增追更 1 个文件",
                "content": "警是个大佬.S01E07.mkv",
                "extra": {
                    "taskname": "警是个大佬",
                    "files": ["警是个大佬.S01E07.mkv"],
                    "count": 1,
                },
            },
        )
        assert r4.status_code == 200
        assert len(sent_cards) == 2

        # 5. 单独的本地补齐 media.synced（无前置 media.saved）→ 正常发送
        r5 = client.post(
            "/api/notify",
            json={
                "channel": "media",
                "source": "quark-auto-save",
                "event": "media.synced",
                "level": "info",
                "title": "《剑来》已同步 1 个文件到本地",
                "content": "S2/剑来.S02E10.mkv",
                "extra": {
                    "taskname": "剑来",
                    "files": ["S2/剑来.S02E10.mkv"],
                    "count": 1,
                },
            },
        )
        assert r5.status_code == 200
        assert len(sent_cards) == 3

        # 6. QAS 发送 level="warning" 的链接失效告警 → 兼容转换为 warn 并正常投递
        r6 = client.post(
            "/api/notify",
            json={
                "channel": "media",
                "source": "quark-auto-save",
                "event": "media.share_invalid",
                "level": "warning",
                "title": "分享链接失效：警是个大佬",
                "content": "分享已失效",
                "extra": {"taskname": "警是个大佬"},
            },
        )
        assert r6.status_code == 200
        assert len(sent_cards) == 4


def test_notify_skips_duplicate_when_update_card_fails(tmp_path: Path) -> None:
    cfg = Settings(
        data_dir=str(tmp_path),
        feishu_default_media_chat_id="oc_media_default",
    )
    app = create_app(settings=cfg, start_background=False)

    sent_cards: list[dict] = []

    async def fake_send_card(chat_id: str, card: dict, root_id: str = "", reply_to_message_id: str = "") -> str:
        sent_cards.append(card)
        return "om_msg_1"

    async def failing_update_card(message_id: str, card: dict) -> bool:
        return False

    app.state.feishu._client = object()
    app.state.feishu.send_card = fake_send_card
    app.state.feishu.update_card = failing_update_card

    with TestClient(app) as client:
        client.post(
            "/api/notify",
            json={
                "channel": "media",
                "source": "quark-auto-save",
                "event": "media.saved",
                "level": "info",
                "title": "《警是个大佬》新增追更 1 个文件",
                "content": "警是个大佬.S01E06.mkv",
                "extra": {"taskname": "警是个大佬", "files": ["警是个大佬.S01E06.mkv"]},
            },
        )
        r2 = client.post(
            "/api/notify",
            json={
                "channel": "media",
                "source": "quark-auto-save",
                "event": "media.synced",
                "level": "info",
                "title": "《警是个大佬》已同步 1 个文件到本地",
                "content": "Season 01/警是个大佬.S01E06.mkv",
                "extra": {"taskname": "警是个大佬", "files": ["Season 01/警是个大佬.S01E06.mkv"]},
            },
        )
        assert r2.status_code == 200
        assert r2.json()["data"]["deduped"] == 1
        assert len(sent_cards) == 1


def test_qb_add_magnet_supports_v4_and_v5_responses(monkeypatch) -> None:
    import asyncio
    import httpx
    from app.plugins.media.qb_client import QBittorrentClient

    responses: list[httpx.Response] = [
        httpx.Response(200, text="Ok."),
        httpx.Response(200, json={"added_torrent_ids": ["abc123"], "failure_count": 0}),
        httpx.Response(200, json={"added_torrent_ids": [], "failure_count": 1}),
    ]

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url: str, data=None):
            return responses.pop(0)

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    qb = QBittorrentClient(Settings(qbittorrent_url="http://qbittorrent:8080"))
    magnet = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"

    async def _run() -> None:
        r_v4 = await qb.add_magnet(magnet, save_path="/video/动漫/剑来")
        r_v5_ok = await qb.add_magnet(magnet, save_path="/video/动漫/剑来")
        r_v5_fail = await qb.add_magnet(magnet, save_path="/video/动漫/剑来")
        assert r_v4["success"] is True
        assert r_v5_ok["success"] is True
        assert r_v5_fail["success"] is False

    asyncio.run(_run())

