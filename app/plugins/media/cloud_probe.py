from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import httpx

from app.plugins.media.ranker import is_unrelated_short_drama

logger = logging.getLogger(__name__)

_BAIDU_DEAD_TOKENS = ("不存在", "已失效", "已取消", "链接错误", "已被删除", "share-error", "提取码错误")
_UC_PWD_ID_RE = re.compile(r"/s/([A-Za-z0-9]+)")
_ALIYUN_ID_RE = re.compile(r"/s/([A-Za-z0-9]+)")
_115_CODE_RE = re.compile(r"/s/([A-Za-z0-9]+)")
_115_PWD_RE = re.compile(r"password=([A-Za-z0-9]+)", re.IGNORECASE)


def _normalize_other_cloud_items(
    ctype: str,
    items: list[dict[str, Any]],
    query: str,
) -> list[dict[str, Any]]:
    """按发布时间倒序整理候选网盘链接：去重、过滤有声书/短剧、优先保留带提取码的完整链接。"""
    cleaned: list[dict[str, Any]] = []
    seen_base: dict[str, dict[str, Any]] = {}
    for raw in items or []:
        if not isinstance(raw, dict):
            continue
        url = str(raw.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        title = str(raw.get("title") or raw.get("note") or "").strip()
        if query and is_unrelated_short_drama(query, title):
            continue
        dt = str(raw.get("datetime") or "").strip()
        if dt.startswith("0001-"):
            dt = ""
        has_pwd = ("pwd=" in url.lower()) or ("password=" in url.lower())
        base_url = url.split("?", 1)[0].rstrip("/")
        item = {
            "url": url,
            "title": title or query or ctype,
            "datetime": dt,
            "has_pwd": has_pwd,
            "source": str(raw.get("source") or "").strip(),
        }
        prev = seen_base.get(base_url)
        if prev is None or (item["has_pwd"], item["datetime"]) > (prev["has_pwd"], prev["datetime"]):
            seen_base[base_url] = item

    cleaned = list(seen_base.values())
    # 去掉被截断的前缀 URL（例如同前缀已有更长带 pwd 的链接）
    cleaned.sort(key=lambda x: (x["datetime"], x["has_pwd"], len(x["url"])), reverse=True)
    deduped: list[dict[str, Any]] = []
    for item in cleaned:
        base = item["url"].split("?", 1)[0]
        if any(
            existing["url"].split("?", 1)[0].startswith(base) and len(existing["url"]) > len(item["url"])
            for existing in deduped
        ):
            continue
        deduped.append(item)
    return deduped


async def _probe_baidu(client: httpx.AsyncClient, url: str) -> bool | None:
    try:
        resp = await client.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        )
        if resp.status_code >= 400:
            return False
        text = resp.text
        if any(tok in text for tok in _BAIDU_DEAD_TOKENS):
            return False
        return True
    except Exception:
        return None


async def _probe_uc(client: httpx.AsyncClient, url: str) -> bool | None:
    m = _UC_PWD_ID_RE.search(url)
    if not m:
        return None
    try:
        resp = await client.post(
            "https://pc-api.uc.cn/1/clouddrive/share/sharepage/token?pr=UCBrowser&fr=pc",
            json={"pwd_id": m.group(1), "passcode": ""},
        )
        if resp.status_code == 200:
            data = resp.json()
            return data.get("code") == 0
        if resp.status_code in {400, 404}:
            return False
        return None
    except Exception:
        return None


async def _probe_115(client: httpx.AsyncClient, url: str) -> bool | None:
    m = _115_CODE_RE.search(url)
    if not m:
        return None
    pm = _115_PWD_RE.search(url)
    try:
        resp = await client.get(
            "https://webapi.115.com/share/snap",
            params={
                "share_code": m.group(1),
                "receive_code": pm.group(1) if pm else "",
                "offset": 0,
                "limit": 3,
            },
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        return bool(data.get("state"))
    except Exception:
        return None


async def _probe_aliyun(client: httpx.AsyncClient, url: str) -> bool | None:
    m = _ALIYUN_ID_RE.search(url)
    if not m:
        return None
    try:
        resp = await client.post(
            "https://api.alipan.com/adrive/v3/share_link/get_share_by_anonymous",
            json={"share_id": m.group(1)},
        )
        if resp.status_code == 200:
            return True
        if resp.status_code in {400, 404}:
            return False
        return None
    except Exception:
        return None


_PROBERS = {
    "baidu": _probe_baidu,
    "uc": _probe_uc,
    "115": _probe_115,
    "aliyun": _probe_aliyun,
}


async def verify_other_cloud_links(
    other_clouds: dict[str, list[dict[str, Any]]],
    query: str,
    *,
    max_probe_per_cloud: int = 5,
    max_keep_per_cloud: int = 2,
    timeout: float = 8.0,
) -> dict[str, list[dict[str, Any]]]:
    """
    并发对其他网盘候选链接按时间倒序整理并实测验活：
    - 百度 / UC / 115 / 阿里云盘：自动剔除已失效链接，仅保留实测有效链接（verified=True）；
    - 迅雷云盘 / 天翼 / 123 等需验证码/登录态才能验活的网盘：按最新时间倒序保留带提取码的候选（verified=False）。
    """
    if not other_clouds:
        return {}

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, trust_env=False) as client:

        async def _process_cloud(ctype: str, raw_items: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
            candidates = _normalize_other_cloud_items(ctype, raw_items, query)
            if not candidates:
                return ctype, []

            prober = _PROBERS.get(ctype)
            if prober is None:
                kept = []
                for it in candidates[:max_keep_per_cloud]:
                    entry = dict(it)
                    entry["verified"] = False
                    entry["total_raw"] = len(raw_items)
                    kept.append(entry)
                return ctype, kept

            probe_batch = candidates[:max_probe_per_cloud]
            statuses = await asyncio.gather(*[prober(client, it["url"]) for it in probe_batch])
            alive: list[dict[str, Any]] = []
            for it, ok in zip(probe_batch, statuses):
                if ok is True:
                    entry = dict(it)
                    entry["verified"] = True
                    entry["total_raw"] = len(raw_items)
                    alive.append(entry)
                    if len(alive) >= max_keep_per_cloud:
                        break
            return ctype, alive

        results = await asyncio.gather(
            *[_process_cloud(ctype, items) for ctype, items in other_clouds.items() if items]
        )

    return {ctype: kept for ctype, kept in results if kept}
