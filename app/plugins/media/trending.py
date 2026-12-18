from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# 豆瓣实时热播/上新榜单集合（聚合国内各大平台及海外热门新上线剧集/动漫/电影）
DOUBAN_COLLECTIONS: dict[str, list[str]] = {
    "tv": ["tv_domestic", "tv_hot"],
    "anime": ["tv_animation"],
    "movie": ["movie_hot_gaia", "movie_showing"],
    "variety": ["show_hot"],
}

CATEGORY_META: dict[str, dict[str, str]] = {
    "tv": {"label": "热播新剧", "icon": "📺", "nas_category": "电视剧"},
    "anime": {"label": "热门动漫/新番", "icon": "🌸", "nas_category": "动漫"},
    "movie": {"label": "热门新片", "icon": "🎬", "nas_category": "电影"},
    "variety": {"label": "热门综艺", "icon": "🎤", "nas_category": "综艺"},
}

DOUBAN_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
    ),
    "Accept": "application/json, text/plain, */*",
}


@dataclass
class TrendingItem:
    item_key: str
    category: str  # tv | anime | movie | variety
    title: str
    year: str = ""
    rating: float = 0.0
    rating_count: int = 0
    episodes_info: str = ""
    subtitle: str = ""
    url: str = ""
    nas_category: str = "电视剧"


def parse_douban_collection_items(
    raw_items: list[dict[str, Any]],
    category: str,
) -> list[TrendingItem]:
    """将豆瓣 Rexxar subject_collection_items 规范化为 TrendingItem 列表。"""
    nas_cat = CATEGORY_META.get(category, {}).get("nas_category", "电视剧")
    results: list[TrendingItem] = []
    seen_ids: set[str] = set()

    for raw in raw_items or []:
        if not isinstance(raw, dict):
            continue
        item_id = str(raw.get("id") or "").strip()
        title = str(raw.get("title") or "").strip()
        if not title:
            continue
        item_key = f"douban:{item_id}" if item_id else f"douban:{category}:{title}"
        if item_key in seen_ids:
            continue
        seen_ids.add(item_key)

        rating_obj = raw.get("rating") if isinstance(raw.get("rating"), dict) else {}
        try:
            rating_val = float(rating_obj.get("value") or 0.0)
        except (TypeError, ValueError):
            rating_val = 0.0
        try:
            rating_cnt = int(rating_obj.get("count") or 0)
        except (TypeError, ValueError):
            rating_cnt = 0

        url = str(raw.get("url") or "").strip()
        if not url and item_id:
            url = f"https://movie.douban.com/subject/{item_id}/"

        results.append(
            TrendingItem(
                item_key=item_key,
                category=category,
                title=title,
                year=str(raw.get("year") or "").strip(),
                rating=round(rating_val, 1),
                rating_count=rating_cnt,
                episodes_info=str(raw.get("episodes_info") or "").strip(),
                subtitle=str(raw.get("card_subtitle") or "").strip(),
                url=url,
                nas_category=nas_cat,
            )
        )
    return results


class TrendingService:
    """各大平台近期热门影视上新推荐抓取服务（直连豆瓣实时热播榜，免 Key 免代理）。"""

    BASE_URL = "https://m.douban.com/rexxar/api/v2/subject_collection"

    def __init__(self, timeout: float = 10.0) -> None:
        self.timeout = timeout

    async def fetch_collection(self, collection_id: str, count: int = 12) -> list[dict[str, Any]]:
        url = f"{self.BASE_URL}/{collection_id}/items"
        headers = {
            **DOUBAN_HEADERS,
            "Referer": f"https://m.douban.com/subject_collection/{collection_id}",
        }
        params = {"os": "ios", "start": 0, "count": count}
        try:
            async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
                resp = await client.get(url, headers=headers, params=params)
                resp.raise_for_status()
                data = resp.json()
                items = data.get("subject_collection_items")
                return items if isinstance(items, list) else []
        except Exception as exc:
            logger.warning("拉取豆瓣榜单 %s 失败: %s", collection_id, exc)
            return []

    async def fetch_category(self, category: str, limit: int = 6) -> list[TrendingItem]:
        cat = category.strip().lower()
        collection_ids = DOUBAN_COLLECTIONS.get(cat)
        if not collection_ids:
            return []

        merged: list[TrendingItem] = []
        seen_keys: set[str] = set()
        fetch_count = max(limit * 2, 12)

        for cid in collection_ids:
            raw_items = await self.fetch_collection(cid, count=fetch_count)
            parsed = parse_douban_collection_items(raw_items, category=cat)
            for item in parsed:
                if item.item_key not in seen_keys:
                    seen_keys.add(item.item_key)
                    merged.append(item)
            # movie 优先 movie_hot_gaia，有数据就不必强拉第二榜
            if cat == "movie" and len(merged) >= limit:
                break

        return merged[:limit] if limit > 0 else merged

    async def fetch_digest(
        self,
        categories: list[str],
        limit_per_category: int = 5,
        unseen_filter: set[str] | None = None,
    ) -> dict[str, list[TrendingItem]]:
        """
        拉取多个品类的上新推荐：
        - unseen_filter 为 None 时返回全量 Top N（手动查询）；
        - 若传入候选过滤函数或调用方二次过滤，可用于定时推送去重。
        """
        digest: dict[str, list[TrendingItem]] = {}
        fetch_n = max(limit_per_category * 3, 15) if unseen_filter is not None else limit_per_category
        for cat in categories:
            cat_key = cat.strip().lower()
            if cat_key not in DOUBAN_COLLECTIONS:
                continue
            items = await self.fetch_category(cat_key, limit=fetch_n)
            if unseen_filter is not None:
                items = [it for it in items if it.item_key in unseen_filter]
            items = items[:limit_per_category]
            if items:
                digest[cat_key] = items
        return digest
