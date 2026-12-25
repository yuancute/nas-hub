from __future__ import annotations

import asyncio
import stat
import tarfile
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.config import Settings
from app.core.models import IncomingMessage
from app.core.nas_tools import (
    append_note_daily,
    append_note_memo,
    collect_media_summary,
    delete_video_trash_item,
    lint_video_library,
    list_video_trash,
    mask_secrets,
    restore_video_trash_item,
    scan_video_du,
)
from app.core.ops_monitor import OpsMonitor
from app.main import create_app
from app.plugins.agent.plugin import AgentPlugin
from app.storage import HubStorage


class DummyFeishu:
    def __init__(self) -> None:
        self.sent_cards: list[tuple[str, dict[str, Any], str]] = []
        self.sent_texts: list[tuple[str, str]] = []
        self.is_configured = True
        self.ws_running = True

    async def send_card(
        self,
        chat_id: str,
        card: dict[str, Any],
        *,
        root_id: str = "",
        reply_to_message_id: str = "",
    ) -> str:
        self.sent_cards.append((chat_id, card, root_id))
        return f"om_card_{len(self.sent_cards)}"

    async def send_text(
        self,
        chat_id: str,
        text: str,
        *,
        root_id: str = "",
        reply_to_message_id: str = "",
    ) -> str:
        self.sent_texts.append((chat_id, text))
        return f"om_txt_{len(self.sent_texts)}"


def test_mask_secrets_and_note_capture(tmp_path: Path) -> None:
    raw = (
        "Authorization: Bearer sk-secret1234567890abcdef\n"
        "token=my_super_secret_token_999\n"
        "Cookie: session=abc123456789\n"
        "password: topsecretvalue\n"
    )
    masked = mask_secrets(raw)
    assert "sk-secret1234567890abcdef" not in masked
    assert "my_super_secret_token_999" not in masked
    assert "abc123456789" not in masked
    assert "topsecretvalue" not in masked

    note_root = tmp_path / "note"
    (note_root / "nas-vault").mkdir(parents=True)
    dt = datetime(2026, 12, 25, 10, 30, 0)

    r_memo = append_note_memo(note_root, "买 NAS 备用电源 UPS", now=dt, uid=-1, gid=-1)
    assert r_memo["rel_path"] == "nas-vault/Inbox/2026-12.md"
    memo_txt = (note_root / r_memo["rel_path"]).read_text(encoding="utf-8")
    assert "## 2026-12-25" in memo_txt
    assert "`10:30`" in memo_txt
    assert "买 NAS 备用电源 UPS" in memo_txt

    r_daily = append_note_daily(note_root, "完成 nas-hub 全面升级", now=dt, uid=-1, gid=-1)
    assert r_daily["rel_path"] == "nas-vault/日记/2026-12-25.md"
    daily_txt = (note_root / r_daily["rel_path"]).read_text(encoding="utf-8")
    assert "# 2026-12-25 日记" in daily_txt
    assert "完成 nas-hub 全面升级" in daily_txt

    append_note_daily(note_root, "系统一切正常", section="NAS 每日简报 (09:00)", now=dt, uid=-1, gid=-1)
    daily_txt2 = (note_root / r_daily["rel_path"]).read_text(encoding="utf-8")
    assert "## NAS 每日简报 (09:00)" in daily_txt2


def test_video_du_trash_restore_delete_and_lint(tmp_path: Path) -> None:
    video = tmp_path / "video"
    show_dir = video / "电视剧" / "三体"
    show_dir.mkdir(parents=True)
    (show_dir / "三体.S01E01.mkv").write_bytes(b"0" * 4096)
    (show_dir / "无集号测试.mp4").write_bytes(b"0" * 1024)
    (show_dir / "最新地址.url").write_text("http://spam.example", encoding="utf-8")
    (video / "电影").mkdir(parents=True)
    (video / "电影" / "散落影片.mp4").write_bytes(b"0" * 2048)

    # 构造回收站批次
    trash_item_dir = video / ".trash" / "20261201_120000" / "电视剧" / "旧剧"
    trash_item_dir.mkdir(parents=True)
    (trash_item_dir / "ep1.mkv").write_bytes(b"1" * 512)

    du = scan_video_du(video, limit=10)
    assert du[0]["path"] == "电视剧/三体"
    assert du[0]["size_bytes"] >= 5120

    lint = lint_video_library(video, limit=20)
    kinds = {it["kind"] for it in lint}
    assert "junk_file" in kinds
    assert "loose_video" in kinds
    assert "missing_episode" in kinds

    tr = list_video_trash(video)
    assert len(tr["items"]) == 1
    assert tr["items"][0]["trash_rel"] == "20261201_120000/电视剧/旧剧"
    assert tr["items"][0]["original_rel"] == "电视剧/旧剧"

    ok, msg = restore_video_trash_item(video, tr["items"][0]["trash_rel"], uid=-1, gid=-1)
    assert ok is True
    assert (video / "电视剧" / "旧剧" / "ep1.mkv").is_file()
    assert list_video_trash(video)["items"] == []

    # 测试删除单条与清空全部
    t2 = video / ".trash" / "20261202_090000" / "电影" / "废片.mkv"
    t2.parent.mkdir(parents=True)
    t2.write_bytes(b"x" * 256)
    ok_del, _ = delete_video_trash_item(video, "20261202_090000/电影/废片.mkv")
    assert ok_del is True
    assert not t2.exists()

    t3 = video / ".trash" / "20261203_090000" / "杂项.mp4"
    t3.parent.mkdir(parents=True)
    t3.write_bytes(b"y" * 1024)
    ok_empty, msg_empty = delete_video_trash_item(video, empty_all=True)
    assert ok_empty is True
    assert "清空" in msg_empty
    assert list_video_trash(video)["items"] == []


def test_ops_monitor_watchdog_brief_backup_and_cards(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    docker_dir = tmp_path / "docker"
    video_dir = tmp_path / "video"
    note_dir = tmp_path / "note"
    backup_dir = tmp_path / "backup" / "nas-hub"

    (docker_dir / "demo").mkdir(parents=True)
    (docker_dir / "demo" / "docker-compose.yaml").write_text("services:\n  demo:\n    image: alpine\n", encoding="utf-8")
    (note_dir / "nas-vault").mkdir(parents=True)
    (note_dir / "nas-vault" / "00-首页.md").write_text("# 首页\n", encoding="utf-8")
    video_dir.mkdir(parents=True)

    settings = Settings(
        data_dir=str(data_dir),
        agent_docker_root=str(docker_dir),
        agent_video_root=str(video_dir),
        agent_note_root=str(note_dir),
        agent_backup_root=str(backup_dir),
        agent_file_uid=-1,
        agent_file_gid=-1,
    )
    storage = HubStorage(settings.db_path)
    storage.bind_route("media", "oc_group_1", "om_root_media")
    feishu = DummyFeishu()

    ps_state: list[dict[str, str]] = [
        {"name": "jellyfin", "state": "exited", "status": "Exited (137) 2 minutes ago", "image": "jellyfin:latest"},
        {"name": "nas-hub", "state": "running", "status": "Up 1 hour", "image": "nas-hub:latest"},
    ]
    restarted: list[str] = []

    async def fake_ps() -> list[dict[str, str]]:
        return list(ps_state)

    async def fake_logs(name: str, lines: int) -> str:
        return f"[{name}] token=secret_abc_999 OOM killed"

    async def fake_restart(name: str) -> tuple[bool, str]:
        restarted.append(name)
        return True, f"restarted {name}"

    config_updates: list[dict[str, Any]] = []
    monitor = OpsMonitor(
        settings=settings,
        storage=storage,
        feishu=feishu,  # type: ignore[arg-type]
        docker_ps_fn=fake_ps,
        docker_logs_fn=fake_logs,
        docker_restart_fn=fake_restart,
        on_config_updated=lambda c: config_updates.append(c),
    )

    # 1. 热配置持久化与回调
    updated = monitor.update_config({"check_interval_minutes": 5, "disk_warn_percent": 82})
    assert updated["check_interval_minutes"] == 5
    assert updated["disk_warn_percent"] == 82
    assert len(config_updates) == 1

    # 未单独绑定 ops 时应自动复用群主消息（不污染 media 话题）
    assert monitor.resolve_targets() == [("oc_group_1", "")]

    # 2. 异常容器触发告警卡片，并附带一键重启 token
    r1 = asyncio.run(monitor.check_containers_once())
    assert r1["abnormal"] == ["jellyfin"]
    assert r1["alerts_sent"] == 1
    assert len(feishu.sent_cards) == 1
    alert_card = feishu.sent_cards[0][1]
    assert "jellyfin" in alert_card["header"]["title"]["content"]

    # 冷却期内不重复发卡片
    r2 = asyncio.run(monitor.check_containers_once())
    assert r2["alerts_sent"] == 0

    # 点击卡片「一键重启」按钮
    action_btn = next(
        el["actions"][0] for el in alert_card["elements"] if el.get("tag") == "action"
    )
    from app.core.models import CardActionEvent

    ev_act = CardActionEvent(
        action_id="act_1",
        operator_open_id="ou_u1",
        chat_id="oc_group_1",
        open_message_id="om_1",
        value=action_btn["value"],
    )
    resp = asyncio.run(monitor.handle_card_action(ev_act))
    assert resp.updated_card is not None
    assert restarted == ["jellyfin"]

    # 恢复正常后自动发恢复通知
    ps_state[0]["state"] = "running"
    ps_state[0]["status"] = "Up 10 seconds"
    r3 = asyncio.run(monitor.check_containers_once())
    assert r3["recoveries_sent"] == 1

    # 3. 每日简报（飞书 + Obsidian 日记写入）
    brief = asyncio.run(monitor.run_daily_brief(manual=True))
    assert brief["sent"] == 1
    assert brief["note_path"].startswith("nas-vault/日记/")
    assert (note_dir / brief["note_path"]).is_file()

    # 4. 跨盘备份归档（包含 SQLite 热备、docker compose 与 notes）
    bkp = asyncio.run(monitor.run_backup_once(manual=True, notify=True))
    assert bkp.get("error") is None
    archive = Path(bkp["path"])
    assert archive.is_file()
    with tarfile.open(archive, "r:gz") as tf:
        names = set(tf.getnames())
    assert "nas-hub-data/nas_hub.db" in names
    assert "docker-configs/demo/docker-compose.yaml" in names
    assert "notes/00-首页.md" in names
    assert len(monitor.list_backups()) == 1


def test_agent_plugin_zero_token_note_commands(tmp_path: Path) -> None:
    note_dir = tmp_path / "note"
    (note_dir / "nas-vault").mkdir(parents=True)
    settings = Settings(
        data_dir=str(tmp_path / "data"),
        agent_cli_dir=str(tmp_path / "cli"),
        agent_docker_root=str(tmp_path / "docker"),
        agent_video_root=str(tmp_path / "video"),
        agent_note_root=str(note_dir),
        agent_file_uid=-1,
        agent_file_gid=-1,
    )
    storage = HubStorage(settings.db_path)
    feishu = DummyFeishu()
    plugin = AgentPlugin(settings=settings, storage=storage, feishu=feishu)  # type: ignore[arg-type]

    ev_memo = IncomingMessage(
        message_id="om_m1",
        chat_id="oc_1",
        chat_type="group",
        sender_open_id="ou_user1",
        text="记一下 周末检查一下软路由规则",
    )
    assert asyncio.run(plugin.handle_message(ev_memo, None)) is True
    assert len(feishu.sent_texts) == 1
    assert "随手记" in feishu.sent_texts[0][1]

    ev_daily = IncomingMessage(
        message_id="om_m2",
        chat_id="oc_1",
        chat_type="group",
        sender_open_id="ou_user1",
        text="/daily 今天折腾好了自动跨盘备份",
    )
    assert asyncio.run(plugin.handle_message(ev_daily, None)) is True
    assert len(feishu.sent_texts) == 2
    assert "日记" in feishu.sent_texts[1][1]

    # 审计表应记录两条 feishu_note 流水
    logs = storage.list_audit_logs(limit=10, source="feishu_note")
    assert len(logs) == 2


def test_web_storage_ops_backup_media_and_audit_routes(tmp_path: Path) -> None:
    cli_bin = tmp_path / "cli" / "bin"
    cli_bin.mkdir(parents=True, exist_ok=True)
    for name in ("claude", "codex"):
        p = cli_bin / name
        p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IEXEC)

    video = tmp_path / "video"
    (video / "电影" / "流浪地球").mkdir(parents=True)
    (video / "电影" / "流浪地球" / "movie.mkv").write_bytes(b"1" * 2048)
    trash_f = video / ".trash" / "20261210_100000" / "电影" / "旧片"
    trash_f.mkdir(parents=True)
    (trash_f / "old.mkv").write_bytes(b"2" * 512)

    note = tmp_path / "note"
    (note / "nas-vault").mkdir(parents=True)
    (note / "nas-vault" / "test.md").write_text("# hello", encoding="utf-8")

    cfg = Settings(
        data_dir=str(tmp_path / "data"),
        agent_cli_dir=str(tmp_path / "cli"),
        agent_docker_root=str(tmp_path / "docker"),
        agent_video_root=str(video),
        agent_note_root=str(note),
        agent_backup_root=str(tmp_path / "backup" / "nas-hub"),
        agent_file_uid=-1,
        agent_file_gid=-1,
        web_admin_password="pw123",
    )
    app = create_app(settings=cfg, start_background=False)
    client = TestClient(app)

    # 未登录拦截
    assert client.get("/api/web/storage/video").status_code == 401
    assert client.get("/api/web/ops/config").status_code == 401
    assert client.get("/api/web/audit").status_code == 401

    assert client.post("/api/web/auth/login", json={"password": "pw123"}).status_code == 200

    # 存储与回收站 API
    r_st = client.get("/api/web/storage/video")
    assert r_st.status_code == 200
    st_data = r_st.json()["data"]
    assert st_data["disk"]["mounted"] is True
    assert len(st_data["trash"]["items"]) == 1
    rel = st_data["trash"]["items"][0]["trash_rel"]

    r_res = client.post("/api/web/storage/trash/restore", json={"trash_rel": rel})
    assert r_res.status_code == 200
    assert (video / "电影" / "旧片" / "old.mkv").is_file()

    # 运维配置与手动备份
    r_ops = client.get("/api/web/ops/config")
    assert r_ops.status_code == 200
    r_put = client.put("/api/web/ops/config", json={"check_interval_minutes": 4, "backup_keep_days": 10})
    assert r_put.status_code == 200
    assert r_put.json()["data"]["config"]["check_interval_minutes"] == 4

    r_bkp = client.post("/api/web/ops/backup-now")
    assert r_bkp.status_code == 200
    assert r_bkp.json()["data"]["name"].startswith("nas-backup-")
    assert len(r_bkp.json()["data"]["backups"]) == 1

    # 媒体汇总（含本地回环 internal 接口）
    r_media = client.get("/api/web/media/summary")
    assert r_media.status_code == 200
    assert "qas" in r_media.json()["data"]
    r_int = client.get("/api/internal/media-summary")
    assert r_int.status_code == 200

    # 审计流水
    r_aud = client.get("/api/web/audit?limit=20")
    assert r_aud.status_code == 200
    actions = [x["action"] for x in r_aud.json()["data"]["logs"]]
    assert "trash_restore" in actions
    assert "ops_config_update" in actions
    assert "backup_create" in actions


def test_collect_media_summary_graceful_degradation() -> None:
    class FakeQB:
        is_configured = True

        async def list_torrents(self, limit: int = 8) -> list[dict[str, Any]]:
            return [{"name": "Ubuntu.iso", "progress": 0.5, "dlspeed": 2048000, "state": "downloading"}]

    class FakeXL:
        async def list_tasks(self, limit: int = 8) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            return (
                [{"name": "Movie.mkv", "progress": 80, "speed": 1024000, "phase": "PHASE_TYPE_RUNNING"}],
                {"logged_in": True, "username": "tester", "is_vip": False, "vip_level": 0},
            )

    class FakeQAS:
        async def get_data(self) -> dict[str, Any]:
            return {
                "tasklist": [
                    {"taskname": "凡人修仙传", "savepath": "/video/动漫/凡人修仙传", "disabled": False, "state": True, "enddate": "2026-12-31"},
                    {"taskname": "已完结剧", "savepath": "/video/电视剧/旧", "disabled": True, "state": True, "enddate": ""},
                ]
            }

    class FakeMediaPlugin:
        qb = FakeQB()
        xunlei = FakeXL()
        qas = FakeQAS()

    summary = asyncio.run(collect_media_summary(FakeMediaPlugin()))
    assert summary["qb"]["online"] is True
    assert summary["qb"]["active_count"] == 1
    assert summary["xunlei"]["online"] is True
    assert summary["xunlei"]["active_count"] == 1
    assert summary["qas"]["enabled_tasks"] == 1
    assert summary["qas"]["total_tasks"] == 2
    assert summary["active_downloads"] == 2
    assert summary["total_download_speed"] == 3072000
