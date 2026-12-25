from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from fastapi import FastAPI, HTTPException

from app.config import Settings
from app.core.feishu import FeishuGateway
from app.core.llm import LLMClient
from app.core.models import NotifyPayload
from app.core.ops_monitor import OpsMonitor
from app.core.router import HubRouter
from app.plugins.agent.plugin import AgentPlugin
from app.plugins.media.plugin import MediaPlugin
from app.storage import HubStorage
from app.web.routes import register_web_routes


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="[%(asctime)s][%(levelname)s][%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def create_app(
    settings: Settings | None = None,
    *,
    start_background: bool = True,
) -> FastAPI:
    cfg = settings or Settings()
    _configure_logging(cfg.log_level)
    logger = logging.getLogger("nas-hub")

    storage = HubStorage(cfg.db_path)
    feishu = FeishuGateway(cfg)
    llm = LLMClient(cfg)
    router = HubRouter(settings=cfg, storage=storage, feishu=feishu, llm=llm)
    media_plugin = MediaPlugin(settings=cfg, storage=storage, feishu=feishu)
    router.register_plugin(media_plugin)

    scheduler = AsyncIOScheduler(timezone=cfg.tz)

    def _sync_ops_jobs(ops_cfg: dict[str, Any]) -> None:
        if not start_background:
            return
        # 1. 容器与磁盘主动巡检
        if ops_cfg.get("alerts_enabled"):
            mins = max(1, min(int(ops_cfg.get("check_interval_minutes") or 2), 60))
            scheduler.add_job(
                ops_monitor.run_watchdog_tick,
                trigger=IntervalTrigger(minutes=mins, timezone=cfg.tz),
                id="ops_watchdog",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        elif scheduler.get_job("ops_watchdog"):
            scheduler.remove_job("ops_watchdog")

        # 2. 每日简报
        if ops_cfg.get("daily_brief_enabled"):
            h = max(0, min(int(ops_cfg.get("daily_brief_hour") or 8), 23))
            m = max(0, min(int(ops_cfg.get("daily_brief_minute") or 30), 59))
            scheduler.add_job(
                ops_monitor.run_daily_brief,
                trigger=CronTrigger(hour=h, minute=m, timezone=cfg.tz),
                id="ops_daily_brief",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        elif scheduler.get_job("ops_daily_brief"):
            scheduler.remove_job("ops_daily_brief")

        # 3. 跨盘定时备份
        if ops_cfg.get("backup_enabled"):
            bh = max(0, min(int(ops_cfg.get("backup_hour") or 3), 23))
            bm = max(0, min(int(ops_cfg.get("backup_minute") or 30), 59))
            scheduler.add_job(
                ops_monitor.run_backup_once,
                trigger=CronTrigger(hour=bh, minute=bm, timezone=cfg.tz),
                id="ops_backup_daily",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        elif scheduler.get_job("ops_backup_daily"):
            scheduler.remove_job("ops_backup_daily")

    ops_monitor = OpsMonitor(
        settings=cfg,
        storage=storage,
        feishu=feishu,
        media_plugin=media_plugin,
        on_config_updated=_sync_ops_jobs,
    )
    agent_plugin = AgentPlugin(
        settings=cfg,
        storage=storage,
        feishu=feishu,
        ops_monitor=ops_monitor,
    )
    router.register_plugin(agent_plugin)

    async def _scheduled_trending_job() -> dict[str, Any]:
        targets = router.resolve_notify_targets(
            NotifyPayload(channel="media", title="scheduled_trending")
        )
        return await media_plugin.push_scheduled_trending(targets)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if start_background:
            loop = asyncio.get_running_loop()
            feishu.start_ws(
                loop=loop,
                on_message=router.dispatch_message,
                on_card_action=router.dispatch_card_action,
            )
            if cfg.media_trending_enabled and cfg.media_trending_cron.strip():
                try:
                    trigger = CronTrigger.from_crontab(cfg.media_trending_cron, timezone=cfg.tz)
                    scheduler.add_job(
                        _scheduled_trending_job,
                        trigger=trigger,
                        id="media_trending_daily",
                        replace_existing=True,
                    )
                    logger.info("已启动影视上新定时推送任务: cron='%s' (%s)", cfg.media_trending_cron, cfg.tz)
                except Exception as exc:
                    logger.error("解析 MEDIA_TRENDING_CRON 失败 (%s): %s", cfg.media_trending_cron, exc)
            _sync_ops_jobs(ops_monitor.get_config())
            scheduler.start()
            logger.info("已启动 nas-hub 后台调度器（巡检 / 每日简报 / 跨盘备份 / 影视上新）")
        yield
        if scheduler.running:
            scheduler.shutdown(wait=False)

    app = FastAPI(title="nas-hub", version="0.2.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.storage = storage
    app.state.feishu = feishu
    app.state.router = router
    app.state.media_plugin = media_plugin
    app.state.agent_plugin = agent_plugin
    app.state.ops_monitor = ops_monitor

    @app.get("/health")
    async def health() -> dict[str, Any]:
        active_prof = agent_plugin.profiles.get_active_profile()
        return {
            "status": "ok",
            "feishu_configured": feishu.is_configured,
            "feishu_ws_running": feishu.ws_running,
            "llm_enabled": llm.enabled,
            "agent_enabled": cfg.agent_enabled,
            "agent_binaries": agent_plugin.runner.check_binaries(),
            "agent_active_profile": active_prof.name if active_prof else "",
            "plugins": [p.name for p in router.plugins],
            "routes_count": len(storage.list_routes()),
        }

    @app.post("/api/notify")
    async def api_notify(payload: NotifyPayload) -> dict[str, Any]:
        result = await router.send_notification(payload)
        return {"success": True, "data": result}

    @app.post("/api/media/trending/push")
    async def api_push_trending(force: bool = False) -> dict[str, Any]:
        """手动触发一次影视上新推荐推送（供运维测试或外部定时脚本调用）。"""
        targets = router.resolve_notify_targets(
            NotifyPayload(channel="media", title="manual_trending")
        )
        if not targets:
            raise HTTPException(
                status_code=400,
                detail="影视频道未绑定飞书群或话题，请先在飞书内发送 /bind media 或配置 FEISHU_DEFAULT_MEDIA_CHAT_ID",
            )
        if force:
            card = await media_plugin.build_trending_card_for_request(
                categories=cfg.trending_category_list,
                is_scheduled=False,
            )
            delivered = 0
            for chat_id, root_id in targets:
                msg_id = await feishu.send_card(chat_id=chat_id, card=card, root_id=root_id)
                if msg_id is not None or not feishu.is_configured:
                    delivered += 1
            return {"success": True, "data": {"pushed": delivered, "force": True}}
        result = await media_plugin.push_scheduled_trending(targets)
        return {"success": True, "data": result}

    @app.get("/api/routes")
    async def api_routes() -> dict[str, Any]:
        routes = storage.list_routes()
        return {
            "success": True,
            "data": [
                {"channel": r.channel, "chat_id": r.chat_id, "root_id": r.root_id}
                for r in routes
            ],
        }

    register_web_routes(
        app,
        settings=cfg,
        storage=storage,
        feishu=feishu,
        agent_plugin=agent_plugin,
        media_plugin=media_plugin,
        ops_monitor=ops_monitor,
    )

    return app


app = create_app()
