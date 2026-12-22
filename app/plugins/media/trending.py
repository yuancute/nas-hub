from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# 8 大细分频道标准顺序（优先关注：国产剧 / 国漫 / 日番排在最前，其余 5 类放后通过 Tab 切换）
TRENDING_CATEGORIES_ORDER: list[str] = [
    "cn_tv",
    "cn_anime",
    "jp_anime",
    "hk_tv",
    "movie",
    "variety",
    "us_tv",
    "kr_tv",
]

# 兼容旧分类 key 或简写别名
CATEGORY_ALIASES: dict[str, str] = {
    "tv": "cn_tv",
    "domestic": "cn_tv",
    "cn": "cn_tv",
    "hk": "hk_tv",
    "hongkong": "hk_tv",
    "us": "us_tv",
    "american": "us_tv",
    "kr": "kr_tv",
    "korean": "kr_tv",
    "anime": "cn_anime",
    "jp": "jp_anime",
    "show": "variety",
}

CATEGORY_META: dict[str, dict[str, str]] = {
    "cn_tv": {"label": "国产剧", "short": "国产剧", "icon": "🇨🇳", "nas_category": "电视剧", "detail_kind": "tv"},
    "hk_tv": {"label": "港剧", "short": "港剧", "icon": "🇭🇰", "nas_category": "电视剧", "detail_kind": "tv"},
    "us_tv": {"label": "美剧", "short": "美剧", "icon": "🇺🇸", "nas_category": "电视剧", "detail_kind": "tv"},
    "kr_tv": {"label": "韩剧", "short": "韩剧", "icon": "🇰🇷", "nas_category": "电视剧", "detail_kind": "tv"},
    "cn_anime": {"label": "国漫", "short": "国漫", "icon": "🐉", "nas_category": "动漫", "detail_kind": "tv"},
    "jp_anime": {"label": "日番", "short": "日番", "icon": "🌸", "nas_category": "动漫", "detail_kind": "tv"},
    "movie": {"label": "电影", "short": "电影", "icon": "🎬", "nas_category": "电影", "detail_kind": "movie"},
    "variety": {"label": "综艺", "short": "综艺", "icon": "🎤", "nas_category": "综艺", "detail_kind": "tv"},
    # 兼容旧测试/旧配置 key
    "tv": {"label": "国产剧", "short": "国产剧", "icon": "🇨🇳", "nas_category": "电视剧", "detail_kind": "tv"},
    "anime": {"label": "动漫/新番", "short": "动漫", "icon": "🌸", "nas_category": "动漫", "detail_kind": "tv"},
}

# 仍保留给单测/旧调用方参考的纯榜单映射
DOUBAN_COLLECTIONS: dict[str, list[str]] = {
    "cn_tv": ["tv_domestic"],
    "us_tv": ["tv_american"],
    "kr_tv": ["tv_korean"],
    "movie": ["movie_latest", "movie_hot_gaia"],
    "variety": ["show_hot"],
    "tv": ["tv_domestic", "tv_hot"],
    "anime": ["tv_animation"],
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
_PUBDATE_FULL_RE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
_PUBDATE_YM_RE = re.compile(r"(\d{4})-(\d{1,2})(?!-\d)")
_DONGMAN_SPAM_SEASON_RE = re.compile(r"第(?:[七八九十百两\d]{2,}|[七八九])季")

# 6 大国内主流视频平台优先类（爱优腾 / 芒果TV / B站）；美剧/韩剧保持按国内热播榜推荐
DOMESTIC_PLATFORM_CATEGORIES: set[str] = {
    "cn_tv",
    "hk_tv",
    "cn_anime",
    "jp_anime",
    "movie",
    "variety",
}

PLATFORM_SHORT_NAMES: dict[str, str] = {
    "腾讯视频": "腾讯",
    "腾讯": "腾讯",
    "爱奇艺": "爱奇艺",
    "爱奇艺视频": "爱奇艺",
    "优酷视频": "优酷",
    "优酷": "优酷",
    "芒果TV": "芒果",
    "芒果tv": "芒果",
    "哔哩哔哩": "B站",
    "bilibili": "B站",
    "咪咕视频": "咪咕",
    "搜狐视频": "搜狐",
    "埋堆堆": "埋堆堆",
    "央视频": "央视频",
    "CCTV": "央视",
}

_PLATFORM_ORDER = ("腾讯", "爱奇艺", "优酷", "芒果", "B站", "埋堆堆", "咪咕", "搜狐", "央视频", "央视")


def normalize_platform_name(name: str) -> str:
    raw = (name or "").strip()
    if not raw:
        return ""
    if raw in PLATFORM_SHORT_NAMES:
        return PLATFORM_SHORT_NAMES[raw]
    low = raw.lower()
    for key, short in PLATFORM_SHORT_NAMES.items():
        if key.lower() in low:
            return short
    return raw


def extract_platforms_from_detail(detail: dict[str, Any]) -> list[str]:
    """从豆瓣详情 JSON 的 vendors / linewatches 提取国内播放平台（去重保序）。"""
    found: list[str] = []
    seen: set[str] = set()

    def _add(raw_name: Any) -> None:
        short = normalize_platform_name(str(raw_name or ""))
        if short and short not in seen:
            seen.add(short)
            found.append(short)

    for v in detail.get("vendors") or []:
        if isinstance(v, dict):
            _add(v.get("title") or v.get("name"))
    for lw in detail.get("linewatches") or []:
        if isinstance(lw, dict):
            src = lw.get("source")
            if isinstance(src, dict):
                _add(src.get("name"))
    # 按主流平台习惯排序（腾讯/爱奇艺/优酷/芒果/B站 靠前）
    rank_map = {name: idx for idx, name in enumerate(_PLATFORM_ORDER)}
    found.sort(key=lambda p: rank_map.get(p, 99))
    return found


def format_platform_badge(platforms: list[str]) -> str:
    """将平台列表格式化为适配手机窄屏的紧凑徽章，例如：腾讯、腾讯/爱奇艺、爱优腾、爱优腾/B站。"""
    clean = [p for p in platforms if p]
    if not clean:
        return ""
    if len(clean) == 1:
        return clean[0]
    if len(clean) == 2:
        return f"{clean[0]}/{clean[1]}"
    ayt = {"腾讯", "爱奇艺", "优酷"}
    if len(ayt & set(clean)) >= 2:
        extras = [p for p in clean if p in {"芒果", "B站"}]
        if extras:
            return f"爱优腾/{extras[0]}"
        return "爱优腾"
    return f"{clean[0]}/{clean[1]}等"


def normalize_category(category: str) -> str:
    key = (category or "").strip().lower()
    return CATEGORY_ALIASES.get(key, key)


def get_category_meta(category: str) -> dict[str, str]:
    key = (category or "").strip().lower()
    if key in CATEGORY_META:
        return CATEGORY_META[key]
    norm = normalize_category(key)
    return CATEGORY_META.get(
        norm,
        {"label": category or "影视", "short": category or "影视", "icon": "🎬", "nas_category": "电视剧", "detail_kind": "tv"},
    )


def normalize_title_key(title: str) -> str:
    """将剧名标准化以便和 QAS 追更任务名做轻量去重匹配。"""
    t = re.sub(r"[《》【】\[\]（）()·：:\-\s]+", "", (title or "").strip().lower())
    return t


@dataclass
class TrendingItem:
    item_key: str
    category: str  # cn_tv | hk_tv | us_tv | kr_tv | cn_anime | jp_anime | movie | variety
    title: str
    douban_id: str = ""
    year: str = ""
    pubdate: str = ""  # YYYY-MM-DD
    rating: float = 0.0
    rating_count: int = 0
    episodes_info: str = ""
    total_episodes: int = 0
    updated_episodes: int = 0
    subtitle: str = ""
    url: str = ""
    nas_category: str = "电视剧"
    is_tracked: bool = False
    platforms: list[str] = field(default_factory=list)

    @property
    def has_domestic_platform(self) -> bool:
        return bool(self.platforms)

    @property
    def platform_badge(self) -> str:
        return format_platform_badge(self.platforms)

    @property
    def expected_episodes(self) -> int:
        """用于夸克搜源集数匹配的目标集数（优先已更新集数，其次完结总集数）。"""
        if self.updated_episodes > 0:
            return self.updated_episodes
        if self.total_episodes > 0 and self.category != "movie":
            return self.total_episodes
        return 0

    @property
    def is_ongoing(self) -> bool:
        return bool(_UPDATED_EP_RE.search(self.episodes_info or ""))

    @property
    def pubdate_short(self) -> str:
        """面向卡片的紧凑首播/上映日期，如 12-09 或 25-11-20。"""
        m = _PUBDATE_FULL_RE.match((self.pubdate or "").strip())
        if not m:
            return ""
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        today = date.today()
        if y == today.year or (today - date(y, mo, d)).days <= 180:
            return f"{mo:02d}-{d:02d}"
        return f"{y % 100:02d}-{mo:02d}"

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

    @property
    def compact_subtitle(self) -> str:
        """将豆瓣 card_subtitle 压缩成「题材 · 主演/地区」避免重复年份占行。"""
        raw = (self.subtitle or "").strip()
        if not raw:
            return ""
        parts = [p.strip() for p in raw.split("/") if p.strip()]
        if parts and re.fullmatch(r"\d{4}", parts[0]):
            parts = parts[1:]
        if not parts:
            return ""
        # 豆瓣格式通常为: 地区 / 题材 / 导演 / 主演
        region = parts[0] if len(parts) >= 1 else ""
        genre = parts[1] if len(parts) >= 2 else ""
        cast = parts[3] if len(parts) >= 4 else (parts[2] if len(parts) >= 3 else "")
        picked: list[str] = []
        if genre:
            picked.append(genre)
        if region and region not in ("中国大陆", "中国香港", "日本", "韩国", "美国") or not genre:
            if region:
                picked.insert(0, region)
        if cast:
            cast_tokens = [c for c in cast.split() if c][:3]
            if cast_tokens:
                picked.append(" ".join(cast_tokens))
        text = " · ".join(picked) if picked else " / ".join(parts[:2])
        return text[:46]


@dataclass
class TrendingPage:
    category: str
    items: list[TrendingItem] = field(default_factory=list)
    page: int = 1
    page_size: int = 10
    total: int = 0
    recent_days: int = 30
    recent_count: int = 0

    @property
    def total_pages(self) -> int:
        if self.total <= 0 or self.page_size <= 0:
            return 1
        return max(1, (self.total + self.page_size - 1) // self.page_size)

    @property
    def has_prev(self) -> bool:
        return self.page > 1

    @property
    def has_next(self) -> bool:
        return self.page < self.total_pages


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


def parse_pubdate(pubdates: list[str] | str | None, *, today: date | None = None) -> str:
    """从豆瓣详情 pubdate 列表提取最具代表性的上线日期 (YYYY-MM-DD)。"""
    if not pubdates:
        return ""
    if isinstance(pubdates, str):
        raw_list = [pubdates]
    else:
        raw_list = [str(p) for p in pubdates if p]

    ref_today = today or date.today()
    upper_bound = ref_today + timedelta(days=7)
    parsed: list[date] = []
    for entry in raw_list:
        m = _PUBDATE_FULL_RE.search(entry)
        if m:
            try:
                parsed.append(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
            except ValueError:
                continue
        else:
            m2 = _PUBDATE_YM_RE.search(entry)
            if m2:
                try:
                    parsed.append(date(int(m2.group(1)), int(m2.group(2)), 15))
                except ValueError:
                    continue

    if not parsed:
        return ""
    # 优先选 <= today+7d 中最近的一个日期（比如电影节 5 月首映、12 月院线/流媒体公映）
    already_or_soon = [dt for dt in parsed if dt <= upper_bound]
    chosen = max(already_or_soon) if already_or_soon else min(parsed)
    return chosen.strftime("%Y-%m-%d")


def _pubdate_age_days(pubdate_str: str, today: date) -> int | None:
    m = _PUBDATE_FULL_RE.match((pubdate_str or "").strip())
    if not m:
        return None
    try:
        dt = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    return (today - dt).days


def _is_low_quality_dongman_filler(raw: dict[str, Any], rating_val: float, ep_info: str) -> bool:
    """过滤豆瓣国漫 recommend 中混入的 3 分钟无评分网文动态漫（保留热门番剧）。"""
    subtitle = str(raw.get("card_subtitle") or "")
    title = str(raw.get("title") or "")
    if "短片" in subtitle:
        return True
    if rating_val > 0 or ep_info:
        return False
    # 无评分且无更新集数时，若无演职员分段（仅 3 段：年份/地区/类型）或高季数网文动态漫，视为低质填充
    parts = [p.strip() for p in subtitle.split("/") if p.strip()]
    if len(parts) <= 3:
        return True
    if _DONGMAN_SPAM_SEASON_RE.search(title):
        return True
    return False


def parse_douban_collection_items(
    raw_items: list[dict[str, Any]],
    category: str,
) -> list[TrendingItem]:
    """将豆瓣 Rexxar subject_collection_items / recommend items 规范化为 TrendingItem 列表。"""
    nas_cat = get_category_meta(category).get("nas_category", "电视剧")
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
        pubdate_str = parse_pubdate(raw.get("pubdate"))

        results.append(
            TrendingItem(
                item_key=item_key,
                category=category,
                title=title,
                douban_id=item_id,
                year=str(raw.get("year") or "").strip(),
                pubdate=pubdate_str,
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


def filter_and_rank_recent_items(
    items: list[TrendingItem],
    *,
    recent_days: int = 30,
    min_rating: float = 6.0,
    today: date | None = None,
) -> tuple[list[TrendingItem], int]:
    """
    按「评分门槛 + 国内主流视频平台优先 + 最近 30 天优先（自动顺延）」对片单过滤并排序。
    返回 (排序后的片单, 命中近 recent_days 天或连载更新中的条目数)。
    """
    ref_today = today or date.today()
    kept: list[tuple[int, int, int, TrendingItem]] = []
    recent_count = 0

    for idx, item in enumerate(items):
        # 1) 过滤已出分且低于门槛的烂片（刚开播暂无评分 rating==0 保留）
        if min_rating > 0 and item.rating > 0 and item.rating < min_rating:
            continue

        age = _pubdate_age_days(item.pubdate, ref_today)
        # 跳过太遥远的未来未开播条目（超过 14 天后的待播剧）
        if age is not None and age < -14:
            continue

        is_recent_hit = False
        if age is not None and age <= recent_days:
            tier = 0
            is_recent_hit = True
        elif item.is_ongoing and (age is None or age <= 180):
            tier = 0
            is_recent_hit = True
        elif age is not None and age <= 60:
            tier = 1
        elif age is not None and age <= 90:
            tier = 2
        elif age is None or age <= 180:
            tier = 3
        else:
            tier = 4

        if is_recent_hit:
            recent_count += 1

        # 电影院线公映通常早于爱优腾流媒体上线 2~6 个月：
        # 已在国内平台可播且近半年/当年公映的热门电影优先保留国内流媒体热度排序，不被冷门外网流媒体片挤下去
        if item.category == "movie":
            if item.has_domestic_platform:
                if age is None or age <= 180:
                    tier = 0
                elif age <= 365:
                    tier = 1
                else:
                    tier = 2
                kept.append((0, tier, idx, item))
            else:
                kept.append((1, tier, idx, item))
            continue

        # 其余 5 大国内平台类（国产剧/港剧/国漫/日番/综艺）：同时间梯队内，国内平台可播优先排前面
        if item.category in DOMESTIC_PLATFORM_CATEGORIES:
            plat_rank = 0 if item.has_domestic_platform else 1
            kept.append((tier, plat_rank, idx, item))
        else:
            # 美剧/韩剧保持按国内热播榜热度排序
            kept.append((tier, 0, idx, item))

    kept.sort(key=lambda row: (row[0], row[1], row[2]))
    return [row[3] for row in kept], recent_count


class TrendingService:
    """8 大细分频道近期热门上新抓取服务（6 类国内爱优腾/芒果/B站优先 + 美韩剧国内热播 + 30天优先 + 评分过滤）。"""

    BASE_URL = "https://m.douban.com/rexxar/api/v2/subject_collection"
    RECOMMEND_URL = "https://m.douban.com/rexxar/api/v2"
    DETAIL_URL = "https://m.douban.com/rexxar/api/v2"

    def __init__(
        self,
        timeout: float = 10.0,
        detail_cache_ttl: int = 3600,
        pool_cache_ttl: int = 900,
        default_recent_days: int = 30,
        default_min_rating: float = 6.0,
    ) -> None:
        self.timeout = timeout
        self.detail_cache_ttl = detail_cache_ttl
        self.pool_cache_ttl = pool_cache_ttl
        self.default_recent_days = default_recent_days
        self.default_min_rating = default_min_rating
        self._detail_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._pool_cache: dict[tuple[str, int, float], tuple[float, list[TrendingItem], int]] = {}
        self._title_ep_cache: dict[str, tuple[float, tuple[int, str]]] = {}

    def has_cached_pool(
        self,
        category: str,
        *,
        recent_days: int | None = None,
        min_rating: float | None = None,
    ) -> bool:
        """检查某分类缓存池是否处于有效期内，供翻页/切换分类走同步秒切通道。"""
        cat = normalize_category(category)
        r_days = self.default_recent_days if recent_days is None else recent_days
        m_rating = self.default_min_rating if min_rating is None else min_rating
        cached = self._pool_cache.get((cat, r_days, m_rating))
        return bool(cached and (time.time() - cached[0] < self.pool_cache_ttl))

    async def fetch_collection(self, collection_id: str, count: int = 24) -> list[dict[str, Any]]:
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

    async def fetch_recommend(
        self,
        endpoint: str,
        *,
        selected_categories: dict[str, str],
        tags: str,
        sort: str = "U",
        count: int = 25,
        playable: bool | None = None,
    ) -> list[dict[str, Any]]:
        url = f"{self.RECOMMEND_URL}/{endpoint}/recommend"
        headers = {
            **DOUBAN_HEADERS,
            "Referer": f"https://m.douban.com/{endpoint}/",
        }
        params = {
            "refresh": "0",
            "start": "0",
            "count": str(count),
            "selected_categories": json.dumps(selected_categories, ensure_ascii=False),
            "uncollect": "false",
            "tags": tags,
            "sort": sort,
        }
        if playable is not None:
            params["playable"] = "true" if playable else "false"
        try:
            async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
                resp = await client.get(url, headers=headers, params=params)
                resp.raise_for_status()
                data = resp.json()
                items = data.get("items")
                if not isinstance(items, list):
                    return []
                return [x for x in items if isinstance(x, dict) and x.get("type") in ("tv", "movie")]
        except Exception as exc:
            logger.warning("拉取豆瓣推荐 %s(%s) 失败: %s", endpoint, tags, exc)
            return []

    async def _fetch_subject_detail(
        self,
        client: httpx.AsyncClient,
        sem: asyncio.Semaphore,
        douban_id: str,
        detail_kind: str = "tv",
    ) -> dict[str, Any]:
        if not douban_id:
            return {}
        cache_key = f"{detail_kind}:{douban_id}"
        now = time.time()
        cached = self._detail_cache.get(cache_key)
        if cached and now - cached[0] < self.detail_cache_ttl:
            return cached[1]
        url = f"{self.DETAIL_URL}/{detail_kind}/{douban_id}"
        headers = {
            **DOUBAN_HEADERS,
            "Referer": f"https://m.douban.com/movie/subject/{douban_id}/",
        }
        async with sem:
            try:
                resp = await client.get(url, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict):
                        self._detail_cache[cache_key] = (now, data)
                        return data
            except Exception as exc:
                logger.debug("拉取豆瓣详情失败 kind=%s id=%s: %s", detail_kind, douban_id, exc)
        return {}

    async def enrich_episode_details(self, items: list[TrendingItem]) -> None:
        """并发补全豆瓣精确首播/上映日期、国内播放平台、总集数与实时更新集数（带 1 小时内存缓存）。"""
        targets = [
            it
            for it in items
            if it.douban_id
            and (
                not it.pubdate
                or not it.platforms
                or (
                    it.category != "movie"
                    and (it.total_episodes == 0 or not it.episodes_info)
                )
            )
        ]
        if not targets:
            return

        sem = asyncio.Semaphore(8)
        async with httpx.AsyncClient(timeout=min(self.timeout, 6.0), trust_env=False) as client:
            details = await asyncio.gather(
                *[
                    self._fetch_subject_detail(
                        client,
                        sem,
                        it.douban_id,
                        detail_kind=get_category_meta(it.category).get("detail_kind", "tv"),
                    )
                    for it in targets
                ],
                return_exceptions=True,
            )

        now = time.time()
        for it, detail in zip(targets, details):
            if not isinstance(detail, dict) or not detail:
                continue
            pub_str = parse_pubdate(detail.get("pubdate"))
            if pub_str:
                it.pubdate = pub_str
            platforms = extract_platforms_from_detail(detail)
            if platforms:
                it.platforms = platforms
            if it.category != "movie":
                detail_ep_info = str(detail.get("episodes_info") or "").strip()
                detail_total = int(detail.get("episodes_count") or 0)
                if detail_ep_info and not it.episodes_info:
                    it.episodes_info = detail_ep_info
                updated_ep, total_ep = parse_episode_numbers(
                    it.episodes_info, detail_total or it.total_episodes
                )
                it.updated_episodes = updated_ep
                it.total_episodes = total_ep
                if it.expected_episodes > 0:
                    self._title_ep_cache[it.title.lower()] = (
                        now,
                        (it.expected_episodes, it.episode_badge),
                    )

    def remember_items(self, items: list[TrendingItem]) -> None:
        now = time.time()
        for it in items:
            if it.expected_episodes > 0:
                self._title_ep_cache[it.title.lower()] = (
                    now,
                    (it.expected_episodes, it.episode_badge),
                )

    async def lookup_expected_episodes(self, query: str) -> tuple[int, str]:
        """按片名快速查豆瓣已知集数（先读缓存，未命中则快速查豆瓣建议接口，最多 3.5 秒）。"""
        q = (query or "").strip()
        if not q:
            return 0, ""
        now = time.time()
        cached = self._title_ep_cache.get(q.lower())
        if cached and now - cached[0] < self.detail_cache_ttl:
            return cached[1]

        try:
            sem = asyncio.Semaphore(2)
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

                detail = await self._fetch_subject_detail(client, sem, picked_id, detail_kind="tv")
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

    async def _fetch_raw_pool(self, cat: str) -> list[dict[str, Any]]:
        """
        按 8 大细分频道拉取候选池：
        - 国产剧/港剧/国漫/日番/电影/综艺：优先拉取国内视频平台可播（爱优腾/芒果/B站 playable=true）+ 热播补齐；
        - 美剧/韩剧：保持按豆瓣国内热门榜（国内最火的美韩剧）。
        """
        today = date.today()
        years = [str(today.year)]
        if today.month <= 3:
            years.append(str(today.year - 1))

        if cat == "cn_tv":
            tasks = [
                self.fetch_collection("tv_domestic", count=35),
                *[
                    self.fetch_recommend(
                        "tv",
                        selected_categories={"类型": "电视剧", "形式": "电视剧", "地区": "中国大陆"},
                        tags=f"中国大陆,电视剧,{yr}",
                        sort="U",
                        count=25,
                        playable=True,
                    )
                    for yr in years
                ],
            ]
            batches = await asyncio.gather(*tasks)
            return [item for batch in batches for item in batch]

        if cat == "us_tv":
            return await self.fetch_collection("tv_american", count=35)

        if cat == "kr_tv":
            return await self.fetch_collection("tv_korean", count=30)

        if cat == "variety":
            tasks = [
                self.fetch_collection("show_hot", count=35),
                *[
                    self.fetch_recommend(
                        "tv",
                        selected_categories={"类型": "电视剧", "形式": "综艺"},
                        tags=f"综艺,{yr}",
                        sort="U",
                        count=25,
                        playable=True,
                    )
                    for yr in years
                ],
            ]
            batches = await asyncio.gather(*tasks)
            return [item for batch in batches for item in batch]

        if cat == "movie":
            # 电影全面优先爱优腾/B站/芒果等国内视频平台已上线的热门新片（不再推冷门海外流媒体片）
            tasks = []
            for yr in years:
                tasks.append(
                    self.fetch_recommend(
                        "movie",
                        selected_categories={"类型": "电影"},
                        tags=yr,
                        sort="U",
                        count=25,
                        playable=True,
                    )
                )
                tasks.append(
                    self.fetch_recommend(
                        "movie",
                        selected_categories={"类型": "电影"},
                        tags=yr,
                        sort="T",
                        count=20,
                        playable=True,
                    )
                )
            batches = await asyncio.gather(*tasks)
            merged = [item for batch in batches for item in batch]
            if len(merged) < 15:
                merged.extend(await self.fetch_collection("movie_hot_gaia", count=20))
            return merged

        if cat == "hk_tv":
            # 优先国内平台（优酷/腾讯/埋堆堆等）可播新港剧 + 热门港剧补齐，过滤港综真人秀与短片
            tasks = []
            for yr in years:
                tasks.append(
                    self.fetch_recommend(
                        "tv",
                        selected_categories={"类型": "电视剧", "形式": "电视剧", "地区": "中国香港"},
                        tags=f"中国香港,电视剧,{yr}",
                        sort="U",
                        count=20,
                        playable=True,
                    )
                )
                tasks.append(
                    self.fetch_recommend(
                        "tv",
                        selected_categories={"类型": "电视剧", "形式": "电视剧", "地区": "中国香港"},
                        tags=f"中国香港,电视剧,{yr}",
                        sort="R",
                        count=15,
                        playable=True,
                    )
                )
            tasks.append(
                self.fetch_recommend(
                    "tv",
                    selected_categories={"类型": "电视剧", "形式": "电视剧", "地区": "中国香港"},
                    tags="中国香港,电视剧",
                    sort="R",
                    count=15,
                )
            )
            for yr in years:
                tasks.append(
                    self.fetch_recommend(
                        "tv",
                        selected_categories={"类型": "电视剧", "形式": "电视剧", "地区": "中国香港"},
                        tags=f"中国香港,电视剧,{yr}",
                        sort="U",
                        count=20,
                    )
                )
            batches = await asyncio.gather(*tasks)
            merged = [item for batch in batches for item in batch]
            return [
                x
                for x in merged
                if "真人秀" not in str(x.get("card_subtitle") or "")
                and "短片" not in str(x.get("card_subtitle") or "")
            ]

        if cat == "cn_anime":
            # 优先爱优腾/B站可播头部国漫 + 热门动画榜（彻底过滤低质网文动态漫）
            tasks = [
                *[
                    self.fetch_recommend(
                        "tv",
                        selected_categories={"类型": "电视剧", "形式": "动画", "地区": "中国大陆"},
                        tags=f"中国大陆,动画,{yr}",
                        sort="U",
                        count=25,
                        playable=True,
                    )
                    for yr in years
                ],
                *[
                    self.fetch_recommend(
                        "tv",
                        selected_categories={"类型": "电视剧", "形式": "动画", "地区": "中国大陆"},
                        tags=f"中国大陆,动画,{yr}",
                        sort="R",
                        count=15,
                        playable=True,
                    )
                    for yr in years
                ],
                self.fetch_collection("tv_animation", count=34),
            ]
            batches = await asyncio.gather(*tasks)
            playable_batches = batches[:-1]
            hot_anim = [
                x for x in batches[-1] if "中国大陆" in str(x.get("card_subtitle") or "")
            ]
            rec_anim: list[dict[str, Any]] = []
            for batch in playable_batches:
                for x in batch:
                    r_val = float(((x.get("rating") or {}).get("value") or 0.0))
                    ep_info = str(x.get("episodes_info") or "").strip()
                    if not _is_low_quality_dongman_filler(x, r_val, ep_info):
                        rec_anim.append(x)
            return rec_anim + hot_anim

        if cat == "jp_anime":
            # 优先 B站/爱优腾已引进的当季日番，不足再用国内高热当季新番补齐
            tasks = [
                *[
                    self.fetch_recommend(
                        "tv",
                        selected_categories={"类型": "电视剧", "形式": "动画", "地区": "日本"},
                        tags=f"日本,动画,{yr}",
                        sort="U",
                        count=20,
                        playable=True,
                    )
                    for yr in years
                ],
                self.fetch_collection("tv_animation", count=34),
                *[
                    self.fetch_recommend(
                        "tv",
                        selected_categories={"类型": "电视剧", "形式": "动画", "地区": "日本"},
                        tags=f"日本,动画,{yr}",
                        sort="U",
                        count=25,
                    )
                    for yr in years
                ],
            ]
            batches = await asyncio.gather(*tasks)
            n_yr = len(years)
            playable_jp = [item for batch in batches[:n_yr] for item in batch]
            hot_anim = [
                x for x in batches[n_yr] if "日本" in str(x.get("card_subtitle") or "")
            ]
            rec_anim = [
                x
                for batch in batches[n_yr + 1 :]
                for x in batch
                if "短片" not in str(x.get("card_subtitle") or "")
            ]
            return playable_jp + hot_anim + rec_anim

        # 兜底支持旧 key
        cids = DOUBAN_COLLECTIONS.get(cat, [])
        if not cids:
            return []
        batches = await asyncio.gather(*[self.fetch_collection(cid, count=24) for cid in cids])
        return [item for batch in batches for item in batch]

    async def fetch_category_pool(
        self,
        category: str,
        *,
        recent_days: int | None = None,
        min_rating: float | None = None,
        force_refresh: bool = False,
    ) -> tuple[list[TrendingItem], int]:
        """拉取并缓存某分类的完整过滤排序池（近 30 天优先 + 评分过滤），供分页和定时推送复用。"""
        cat = normalize_category(category)
        r_days = self.default_recent_days if recent_days is None else recent_days
        m_rating = self.default_min_rating if min_rating is None else min_rating
        cache_key = (cat, r_days, m_rating)
        now = time.time()

        if not force_refresh:
            cached = self._pool_cache.get(cache_key)
            if cached and now - cached[0] < self.pool_cache_ttl:
                return list(cached[1]), cached[2]

        raw_items = await self._fetch_raw_pool(cat)
        parsed = parse_douban_collection_items(raw_items, category=cat)
        # 评分先做一次预过滤，减少详情请求数量
        pre_filtered = [
            it
            for it in parsed
            if not (m_rating > 0 and it.rating > 0 and it.rating < m_rating)
        ][:30]
        if pre_filtered:
            await self.enrich_episode_details(pre_filtered)

        ranked, recent_count = filter_and_rank_recent_items(
            pre_filtered,
            recent_days=r_days,
            min_rating=m_rating,
        )
        self.remember_items(ranked)
        self._pool_cache[cache_key] = (now, ranked, recent_count)
        return list(ranked), recent_count

    async def fetch_category_page(
        self,
        category: str,
        *,
        page: int = 1,
        page_size: int = 10,
        recent_days: int | None = None,
        min_rating: float | None = None,
        tracked_titles: set[str] | None = None,
        force_refresh: bool = False,
    ) -> TrendingPage:
        """获取单分类分页视图（默认每页 10 条，支持翻页并标记已在追更）。"""
        cat = normalize_category(category)
        r_days = self.default_recent_days if recent_days is None else recent_days
        pool, recent_count = await self.fetch_category_pool(
            cat,
            recent_days=r_days,
            min_rating=min_rating,
            force_refresh=force_refresh,
        )
        total = len(pool)
        safe_size = max(1, page_size)
        total_pages = max(1, (total + safe_size - 1) // safe_size) if total > 0 else 1
        safe_page = min(max(1, page), total_pages)
        start = (safe_page - 1) * safe_size
        slice_items = pool[start : start + safe_size]

        if tracked_titles:
            norm_tracked = {normalize_title_key(t) for t in tracked_titles if t}
            marked: list[TrendingItem] = []
            for it in slice_items:
                it_copy = TrendingItem(**it.__dict__)
                it_copy.is_tracked = normalize_title_key(it.title) in norm_tracked
                marked.append(it_copy)
            slice_items = marked

        return TrendingPage(
            category=cat,
            items=slice_items,
            page=safe_page,
            page_size=safe_size,
            total=total,
            recent_days=r_days,
            recent_count=recent_count,
        )

    async def fetch_category(
        self,
        category: str,
        limit: int = 10,
        *,
        enrich_details: bool = True,
        recent_days: int | None = None,
        min_rating: float | None = None,
    ) -> list[TrendingItem]:
        pool, _ = await self.fetch_category_pool(
            category,
            recent_days=recent_days,
            min_rating=min_rating,
        )
        return pool[:limit] if limit > 0 else pool

    async def fetch_digest(
        self,
        categories: list[str],
        limit_per_category: int = 3,
        unseen_filter: set[str] | None = None,
        *,
        recent_days: int | None = None,
        min_rating: float | None = None,
        exclude_titles: set[str] | None = None,
        tracked_titles: set[str] | None = None,
    ) -> dict[str, list[TrendingItem]]:
        """并发拉取多个品类的上新精选总览（方案 A：总览各挑 Top N，支持去重与排除已在追剧）。"""
        norm_cats: list[str] = []
        seen_c: set[str] = set()
        for raw_c in categories:
            c = normalize_category(raw_c)
            if c in CATEGORY_META and c not in seen_c:
                seen_c.add(c)
                norm_cats.append(c)

        pools = await asyncio.gather(
            *[
                self.fetch_category_pool(
                    cat,
                    recent_days=recent_days,
                    min_rating=min_rating,
                )
                for cat in norm_cats
            ],
            return_exceptions=True,
        )

        norm_exclude = {normalize_title_key(t) for t in (exclude_titles or set()) if t}
        norm_tracked = {normalize_title_key(t) for t in (tracked_titles or set()) if t}

        digest: dict[str, list[TrendingItem]] = {}
        for cat, res in zip(norm_cats, pools):
            if isinstance(res, Exception):
                logger.warning("拉取上新分类 %s 异常: %s", cat, res)
                continue
            pool, _ = res
            picked: list[TrendingItem] = []
            for it in pool:
                if unseen_filter is not None and it.item_key not in unseen_filter:
                    continue
                if norm_exclude and normalize_title_key(it.title) in norm_exclude:
                    continue
                item_out = TrendingItem(**it.__dict__)
                if norm_tracked:
                    item_out.is_tracked = normalize_title_key(it.title) in norm_tracked
                picked.append(item_out)
                if len(picked) >= limit_per_category:
                    break
            if picked:
                digest[cat] = picked
        return digest
