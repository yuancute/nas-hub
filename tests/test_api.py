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
