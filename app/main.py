from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI, HTTPException

from app.config import Settings
from app.core.feishu import FeishuGateway
from app.core.llm import LLMClient
from app.core.models import NotifyPayload
from app.core.router import HubRouter
from app.plugins.media.plugin import MediaPlugin
from app.storage import HubStorage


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
                    scheduler.start()
                    logger.info("已启动影视上新定时推送任务: cron='%s' (%s)", cfg.media_trending_cron, cfg.tz)
                except Exception as exc:
                    logger.error("解析 MEDIA_TRENDING_CRON 失败 (%s): %s", cfg.media_trending_cron, exc)
        yield
        if scheduler.running:
            scheduler.shutdown(wait=False)

    app = FastAPI(title="nas-hub", version="0.1.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.storage = storage
    app.state.feishu = feishu
    app.state.router = router
    app.state.media_plugin = media_plugin

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "feishu_configured": feishu.is_configured,
            "feishu_ws_running": feishu.ws_running,
            "llm_enabled": llm.enabled,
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
            digest = await media_plugin.trending.fetch_digest(
                categories=cfg.trending_category_list,
                limit_per_category=cfg.media_trending_limit_per_category,
            )
            from app.plugins.media.cards import build_trending_card

            card = build_trending_card(digest, is_scheduled=False)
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

    return app


app = create_app()
