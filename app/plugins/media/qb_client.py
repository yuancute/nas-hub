from __future__ import annotations

import logging
from typing import Any

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)

QB_STATE_LABELS: dict[str, str] = {
    "downloading": "⬇️ 下载中",
    "forcedDL": "⬇️ 强制下载",
    "metaDL": "🔎 解析元数据",
    "stalledDL": "⏳ 等待做种/连接",
    "queuedDL": "🕒 排队下载",
    "pausedDL": "⏸️ 已暂停",
    "stoppedDL": "⏸️ 已停止",
    "checkingDL": "🔍 校验中",
    "allocating": "💾 分配空间",
    "uploading": "✅ 已完成(做种)",
    "forcedUP": "✅ 已完成(做种)",
    "stalledUP": "✅ 已完成",
    "queuedUP": "✅ 已完成",
    "pausedUP": "✅ 已完成",
    "stoppedUP": "✅ 已完成",
    "checkingUP": "🔍 校验中",
    "error": "❌ 出错",
    "missingFiles": "❌ 文件缺失",
}


def format_bytes(size: int | float) -> str:
    val = float(size or 0)
    if val <= 0:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024
    return f"{val:.1f} TB"


def format_eta(seconds: int) -> str:
    if seconds is None or seconds < 0 or seconds >= 8640000:
        return "∞"
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    hours = seconds // 3600
    mins = (seconds % 3600) // 60
    return f"{hours}h{mins:02d}m"


class QBittorrentClient:
    """qBittorrent Web API v2 轻量异步客户端（支持 Docker 内网白名单免密或账密登录）。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.base_url = settings.qbittorrent_url.rstrip("/")
        self.username = settings.qbittorrent_username.strip()
        self.password = settings.qbittorrent_password
        self.save_root = (settings.qbittorrent_save_root or "/video").rstrip("/")

    @property
    def is_configured(self) -> bool:
        return bool(self.base_url)

    def build_save_path(self, category: str, media_name: str) -> str:
        cat = (category or "电视剧").strip().strip("/")
        name = (media_name or "未命名").strip().strip("/")
        return f"{self.save_root}/{cat}/{name}"

    async def _ensure_auth(self, client: httpx.AsyncClient) -> None:
        if not self.username or not self.password:
            return
        resp = await client.post(
            f"{self.base_url}/api/v2/auth/login",
            data={"username": self.username, "password": self.password},
        )
        if resp.status_code != 200 or "Ok." not in resp.text:
            raise RuntimeError(f"qBittorrent 登录失败: HTTP {resp.status_code} {resp.text[:80]}")

    async def health_check(self) -> bool:
        if not self.is_configured:
            return False
        try:
            async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
                await self._ensure_auth(client)
                resp = await client.get(f"{self.base_url}/api/v2/app/version")
                return resp.status_code == 200 and bool(resp.text.strip())
        except Exception as exc:
            logger.debug("qBittorrent 健康检查失败: %s", exc)
            return False

    async def add_magnet(
        self,
        magnet_url: str,
        *,
        save_path: str,
        category: str = "",
        tags: str = "nas-hub",
    ) -> dict[str, Any]:
        if not self.is_configured:
            return {"success": False, "message": "未配置 qBittorrent 服务地址"}
        if not magnet_url or not magnet_url.strip().lower().startswith(("magnet:?", "http://", "https://")):
            return {"success": False, "message": "无效的磁力/种子链接"}

        form: dict[str, str] = {
            "urls": magnet_url.strip(),
            "savepath": save_path,
            "autoTMM": "false",
            "tags": tags,
        }
        if category:
            form["category"] = category

        try:
            async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
                await self._ensure_auth(client)
                resp = await client.post(f"{self.base_url}/api/v2/torrents/add", data=form)
                if resp.status_code == 403 and self.username:
                    await self._ensure_auth(client)
                    resp = await client.post(f"{self.base_url}/api/v2/torrents/add", data=form)
                if resp.status_code == 200:
                    body_text = resp.text.strip()
                    if "ok" in body_text.lower():
                        return {"success": True, "save_path": save_path, "message": "已提交到 qBittorrent"}
                    # qBittorrent 5.x+ 返回 JSON：{"added_torrent_ids":[...],"failure_count":0}
                    try:
                        payload = resp.json()
                    except Exception:
                        payload = None
                    if isinstance(payload, dict):
                        added_ids = payload.get("added_torrent_ids") or []
                        failure_count = int(payload.get("failure_count") or 0)
                        if added_ids or ("failure_count" in payload and failure_count == 0):
                            return {
                                "success": True,
                                "save_path": save_path,
                                "message": "已提交到 qBittorrent",
                            }
                return {
                    "success": False,
                    "message": f"qBittorrent 拒绝任务（HTTP {resp.status_code}：{resp.text.strip()[:80]}）",
                }
        except Exception as exc:
            logger.warning("推送磁力到 qBittorrent 失败: %s", exc)
            return {"success": False, "message": f"连接 qBittorrent 失败：{exc}"}

    async def list_torrents(self, limit: int = 12) -> list[dict[str, Any]]:
        if not self.is_configured:
            return []
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            await self._ensure_auth(client)
            resp = await client.get(
                f"{self.base_url}/api/v2/torrents/info",
                params={"sort": "added_on", "reverse": "true", "limit": str(limit)},
            )
            resp.raise_for_status()
            raw = resp.json()
            if not isinstance(raw, list):
                return []
            result: list[dict[str, Any]] = []
            for item in raw[:limit]:
                if not isinstance(item, dict):
                    continue
                state = str(item.get("state") or "")
                progress = float(item.get("progress") or 0.0)
                result.append(
                    {
                        "hash": str(item.get("hash") or ""),
                        "name": str(item.get("name") or "解析元数据中…"),
                        "state": state,
                        "state_label": QB_STATE_LABELS.get(state, state or "未知"),
                        "progress_pct": round(progress * 100, 1),
                        "size": int(item.get("total_size") or item.get("size") or 0),
                        "size_str": format_bytes(item.get("total_size") or item.get("size") or 0),
                        "dlspeed": int(item.get("dlspeed") or 0),
                        "dlspeed_str": f"{format_bytes(item.get('dlspeed') or 0)}/s",
                        "eta": int(item.get("eta") or -1),
                        "eta_str": format_eta(int(item.get("eta") or -1)),
                        "save_path": str(item.get("save_path") or ""),
                        "category": str(item.get("category") or ""),
                    }
                )
            return result
