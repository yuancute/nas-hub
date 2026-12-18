from __future__ import annotations

import asyncio
import logging
import re
import time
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

_UPDATED_EP_RE = re.compile(r"(?:更新至|更至|连载至|已更新)\s*(\d+)\s*[集话期]")
_FULL_EP_RE = re.compile(r"(?:全\s*(\d+)\s*[集话期]|(\d+)\s*[集话期]全)")
_TOTAL_EP_RE = re.compile(r"共\s*(\d+)\s*[集话期]")


@dataclass
class TrendingItem:
    item_key: str
    category: str  # tv | anime | movie | variety
    title: str
    douban_id: str = ""
    year: str = ""
    rating: float = 0.0
    rating_count: int = 0
    episodes_info: str = ""
    total_episodes: int = 0
    updated_episodes: int = 0
    subtitle: str = ""
    url: str = ""
    nas_category: str = "电视剧"

    @property
    def expected_episodes(self) -> int:
        """用于夸克搜源集数匹配的目标集数（优先已更新集数，其次完结总集数）。"""
        if self.updated_episodes > 0:
            return self.updated_episodes
        if self.total_episodes > 0 and self.category != "movie":
            return self.total_episodes
        return 0

    @property
    def episode_badge(self) -> str:
        """面向用户的紧凑集数显示标签，如：更新至4集/共30集、24集全、共12集。"""
        info = self.episodes_info.strip()
        if info:
            if self.total_episodes > 0 and "全" not in info and "共" not in info:
                return f"{info}/共{self.total_episodes}集"
            return info
        if self.total_episodes > 0 and self.category != "movie":
            return f"共{self.total_episodes}集"
        return ""


def parse_episode_numbers(episodes_info: str, total_episodes: int = 0) -> tuple[int, int]:
    """从 episodes_info 解析 (updated_episodes, total_episodes)。"""
    text = (episodes_info or "").strip()
    updated = 0
    total = max(int(total_episodes or 0), 0)

    m_upd = _UPDATED_EP_RE.search(text)
    if m_upd:
        updated = int(m_upd.group(1))
    else:
        m_full = _FULL_EP_RE.search(text)
        if m_full:
            num = int(m_full.group(1) or m_full.group(2))
            updated = num
            if total == 0:
                total = num

    m_tot = _TOTAL_EP_RE.search(text)
    if m_tot and total == 0:
        total = int(m_tot.group(1))

    return updated, total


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

        ep_info = str(raw.get("episodes_info") or "").strip()
        updated_ep, total_ep = parse_episode_numbers(ep_info, int(raw.get("episodes_count") or 0))

        results.append(
            TrendingItem(
                item_key=item_key,
                category=category,
                title=title,
                douban_id=item_id,
                year=str(raw.get("year") or "").strip(),
                rating=round(rating_val, 1),
                rating_count=rating_cnt,
                episodes_info=ep_info,
                total_episodes=total_ep,
                updated_episodes=updated_ep,
                subtitle=str(raw.get("card_subtitle") or "").strip(),
                url=url,
                nas_category=nas_cat,
            )
        )
    return results


class TrendingService:
    """各大平台近期热门影视上新推荐抓取服务（直连豆瓣实时热播榜 + 详情集数补全）。"""

    BASE_URL = "https://m.douban.com/rexxar/api/v2/subject_collection"
    DETAIL_URL = "https://m.douban.com/rexxar/api/v2/tv"

    def __init__(self, timeout: float = 10.0, detail_cache_ttl: int = 3600) -> None:
        self.timeout = timeout
        self.detail_cache_ttl = detail_cache_ttl
        self._detail_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._title_ep_cache: dict[str, tuple[float, tuple[int, str]]] = {}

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

    async def _fetch_tv_detail(self, client: httpx.AsyncClient, douban_id: str) -> dict[str, Any]:
        if not douban_id:
            return {}
        now = time.time()
        cached = self._detail_cache.get(douban_id)
        if cached and now - cached[0] < self.detail_cache_ttl:
            return cached[1]
        url = f"{self.DETAIL_URL}/{douban_id}"
        headers = {
            **DOUBAN_HEADERS,
            "Referer": f"https://m.douban.com/movie/subject/{douban_id}/",
        }
        try:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    self._detail_cache[douban_id] = (now, data)
                    return data
        except Exception as exc:
            logger.debug("拉取豆瓣剧集详情失败 id=%s: %s", douban_id, exc)
        return {}

    async def enrich_episode_details(self, items: list[TrendingItem]) -> None:
        """为剧集/动漫/综艺并发补全豆瓣总集数与实时更新集数（带 1 小时内存缓存）。"""
        targets = [
            it for it in items
            if it.douban_id and it.category in {"tv", "anime", "variety"} and (it.total_episodes == 0 or not it.episodes_info)
        ]
        if not targets:
            return

        async with httpx.AsyncClient(timeout=min(self.timeout, 6.0), trust_env=False) as client:
            details = await asyncio.gather(
                *[self._fetch_tv_detail(client, it.douban_id) for it in targets],
                return_exceptions=True,
            )

        now = time.time()
        for it, detail in zip(targets, details):
            if not isinstance(detail, dict) or not detail:
                continue
            detail_ep_info = str(detail.get("episodes_info") or "").strip()
            detail_total = int(detail.get("episodes_count") or 0)
            if detail_ep_info and not it.episodes_info:
                it.episodes_info = detail_ep_info
            updated_ep, total_ep = parse_episode_numbers(it.episodes_info, detail_total or it.total_episodes)
            it.updated_episodes = updated_ep
            it.total_episodes = total_ep
            if it.expected_episodes > 0:
                self._title_ep_cache[it.title.lower()] = (now, (it.expected_episodes, it.episode_badge))

    def remember_items(self, items: list[TrendingItem]) -> None:
        now = time.time()
        for it in items:
            if it.expected_episodes > 0:
                self._title_ep_cache[it.title.lower()] = (now, (it.expected_episodes, it.episode_badge))

    async def lookup_expected_episodes(self, query: str) -> tuple[int, str]:
        """按片名快速查豆瓣已知集数（先读缓存，未命中则快速查豆瓣建议接口，最多 3 秒）。"""
        q = (query or "").strip()
        if not q:
            return 0, ""
        now = time.time()
        cached = self._title_ep_cache.get(q.lower())
        if cached and now - cached[0] < self.detail_cache_ttl:
            return cached[1]

        try:
            async with httpx.AsyncClient(timeout=3.5, trust_env=False) as client:
                resp = await client.get(
                    "https://movie.douban.com/j/subject_suggest",
                    params={"q": q},
                    headers={**DOUBAN_HEADERS, "Referer": "https://movie.douban.com/"},
                )
                if resp.status_code != 200:
                    return 0, ""
                suggestions = resp.json()
                if not isinstance(suggestions, list):
                    return 0, ""
                # 优先选精确或最接近的剧集条目
                picked_id = ""
                for s in suggestions[:5]:
                    if not isinstance(s, dict):
                        continue
                    title = str(s.get("title") or "").strip()
                    sid = str(s.get("id") or "").strip()
                    if not sid:
                        continue
                    if title.lower() == q.lower() or q.lower() in title.lower():
                        picked_id = sid
                        break
                if not picked_id:
                    return 0, ""

                detail = await self._fetch_tv_detail(client, picked_id)
                if not detail:
                    return 0, ""
                ep_info = str(detail.get("episodes_info") or "").strip()
                total_cnt = int(detail.get("episodes_count") or 0)
                updated_ep, total_ep = parse_episode_numbers(ep_info, total_cnt)
                expected = updated_ep if updated_ep > 0 else total_ep
                if ep_info and total_ep > 0 and "全" not in ep_info and "共" not in ep_info:
                    badge = f"{ep_info}/共{total_ep}集"
                elif ep_info:
                    badge = ep_info
                elif total_ep > 0:
                    badge = f"共{total_ep}集"
                else:
                    badge = ""
                if expected > 0:
                    self._title_ep_cache[q.lower()] = (now, (expected, badge))
                return expected, badge
        except Exception as exc:
            logger.debug("按片名查豆瓣集数跳过 query=%s: %s", q, exc)
            return 0, ""

    async def fetch_category(
        self,
        category: str,
        limit: int = 6,
        *,
        enrich_details: bool = True,
    ) -> list[TrendingItem]:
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
            if cat == "movie" and len(merged) >= limit:
                break

        picked = merged[:limit] if limit > 0 else merged
        if enrich_details and picked:
            await self.enrich_episode_details(picked)
        self.remember_items(picked)
        return picked

    async def fetch_digest(
        self,
        categories: list[str],
        limit_per_category: int = 5,
        unseen_filter: set[str] | None = None,
    ) -> dict[str, list[TrendingItem]]:
        """拉取多个品类的上新推荐并补全集数详情。"""
        digest: dict[str, list[TrendingItem]] = {}
        fetch_n = max(limit_per_category * 3, 15) if unseen_filter is not None else limit_per_category
        for cat in categories:
            cat_key = cat.strip().lower()
            if cat_key not in DOUBAN_COLLECTIONS:
                continue
            items = await self.fetch_category(cat_key, limit=fetch_n, enrich_details=False)
            if unseen_filter is not None:
                items = [it for it in items if it.item_key in unseen_filter]
            items = items[:limit_per_category]
            if items:
                digest[cat_key] = items

        all_picked = [it for items in digest.values() for it in items]
        if all_picked:
            await self.enrich_episode_details(all_picked)
            self.remember_items(all_picked)
        return digest
