from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

QUARK_SHARE_URL_RE = re.compile(
    r"(https?://pan\.quark\.cn/s/[A-Za-z0-9]+(?:\?[^\s\"'<>）)】\]]*)?)",
    re.IGNORECASE,
)
PASSCODE_RE = re.compile(r"(?:提取码|密码|pwd)\s*[:：=]?\s*([A-Za-z0-9]{4})", re.IGNORECASE)
PWD_ID_RE = re.compile(r"pan\.quark\.cn/s/([A-Za-z0-9]+)", re.IGNORECASE)


@dataclass
class RankedSource:
    title: str
    shareurl: str
    pwd_id: str
    source_from: str = ""
    datetime: str = ""
    score: int = 0
    tags: list[str] = field(default_factory=list)
    verified: bool = False
    file_count: int = 0
    dir_count: int = 0
    sample_names: list[str] = field(default_factory=list)


def extract_quark_link(text: str) -> tuple[str, str]:
    """从任意转发文本中提取夸克分享链接与提取码，返回 (normalized_url, passcode)。"""
    if not text:
        return "", ""
    m = QUARK_SHARE_URL_RE.search(text)
    if not m:
        return "", ""
    url = m.group(1).rstrip(".,;!?，。；！？")
    passcode = ""
    if "pwd=" not in url.lower():
        pm = PASSCODE_RE.search(text)
        if pm:
            passcode = pm.group(1)
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}pwd={passcode}"
    else:
        pm = re.search(r"pwd=([A-Za-z0-9]{4})", url, re.IGNORECASE)
        if pm:
            passcode = pm.group(1)
    return url, passcode


def extract_pwd_id(shareurl: str) -> str:
    m = PWD_ID_RE.search(shareurl or "")
    return m.group(1) if m else ""


def guess_media_category(title: str, default: str = "电视剧") -> str:
    """根据标题关键词猜测默认 NAS 分类。"""
    t = (title or "").lower()
    if any(k in t for k in ("小猪佩奇", "宝宝巴士", "汪汪队", "儿童", "早教", "绘本", "动画片")):
        return "儿童"
    if any(k in t for k in ("动漫", "国漫", "日漫", "新番", "番剧", "动画", "ova", "剧场版")):
        return "动漫"
    if any(k in t for k in ("综艺", "真人秀", "脱口秀", "晚会", "演唱会", "歌手", "浪姐", "披荆斩棘")):
        return "综艺"
    if any(k in t for k in ("电影", "4k原盘", "蓝光原盘", "remux")) and not re.search(r"第?\d+季|全\d+集|s0?\d|更新至", t):
        return "电影"
    return default


def clean_media_title(raw_title: str, fallback: str = "") -> str:
    """清理网盘分享标题里的画质/平台噪声，提取干净片名用于保存目录。"""
    title = (raw_title or "").strip()
    if not title:
        return fallback
    # 优先取书名号中的名称
    book = re.search(r"《([^》]{1,40})》", title)
    if book:
        return book.group(1).strip()
    # 去掉中括号/圆括号里的标签
    cleaned = re.sub(r"[\[\【(（][^\]\】)）]{1,40}[\]\】)）]", " ", title)
    # 去掉常见画质与营销后缀
    cleaned = re.sub(
        r"(?i)\b(?:4k|2160p|1080p|720p|hdr10\+?|hdr|dv|dolby|web-?dl|remux|hevc|x265|x264|60fps|aac|flac|h\.?265)\b.*",
        "",
        cleaned,
    )
    cleaned = re.sub(r"(?:更新至|更至|全\d+[集话]|完结|国语|粤语|中字|双语|高码|臻彩|夸克).*$", "", cleaned)
    cleaned = re.sub(r"[\s._\-|/]+", " ", cleaned).strip()
    return cleaned[:40] if cleaned else (fallback or raw_title[:40])


def score_source(title: str, query: str = "") -> tuple[int, list[str]]:
    """确定性画质与完整度打分（0 Token、稳定可测）。"""
    t = (title or "").lower()
    score = 0
    tags: list[str] = []

    if query and query.strip().lower() in t:
        score += 25

    if any(k in t for k in ("4k", "2160p", "uhd")):
        score += 30
        tags.append("4K")
    elif "1080p" in t or "1080" in t:
        score += 18
        tags.append("1080P")
    elif "720p" in t:
        score += 5
        tags.append("720P")

    if any(k in t for k in ("杜比", "dolby", "dv", "视界")):
        score += 12
        tags.append("杜比")
    if "hdr" in t:
        score += 8
        tags.append("HDR")
    if any(k in t for k in ("高码", "remux", "原盘", "臻彩", "60fps")):
        score += 10
        tags.append("高码")
    if any(k in t for k in ("全集", "完结", "全", "合集", "持续更新", "更至", "更新至")):
        score += 10
        tags.append("完整/连载")
    if any(k in t for k in ("国语", "中字", "中英", "简繁", "字幕")):
        score += 6
        tags.append("中字/国语")

    # 劣质/无关资源惩罚
    if any(k in t for k in ("枪版", "tc版", "ts版", "抢先版", "cam", "预告", "花絮", "解说")):
        score -= 40
        tags.append("疑似非正片")
    if any(k in t for k in ("小说", "原著", "epub", "pdf", "有声书", "mp3", "原声带", "ost")):
        score -= 50
        tags.append("非视频")

    return score, tags


def rank_search_results(
    items: list[dict[str, Any]],
    query: str = "",
    limit: int = 10,
) -> list[RankedSource]:
    """过滤非夸克链接、按 pwd_id 去重并按确定性分数降序排列。"""
    dedup: dict[str, RankedSource] = {}

    for item in items or []:
        if not isinstance(item, dict):
            continue
        raw_url = str(item.get("shareurl") or item.get("url") or "").strip()
        if "pan.quark.cn/s/" not in raw_url.lower():
            continue
        pwd_id = extract_pwd_id(raw_url)
        if not pwd_id:
            continue

        title = str(item.get("taskname") or item.get("title") or item.get("note") or query or "未命名资源").strip()
        source_from = str(item.get("source") or item.get("from") or "").strip()
        dt = str(item.get("datetime") or "").strip()
        score, tags = score_source(title, query=query)

        candidate = RankedSource(
            title=title,
            shareurl=raw_url,
            pwd_id=pwd_id,
            source_from=source_from,
            datetime=dt,
            score=score,
            tags=tags,
        )
        prev = dedup.get(pwd_id)
        if prev is None or (candidate.score, candidate.datetime) > (prev.score, prev.datetime):
            dedup[pwd_id] = candidate

    ranked = sorted(
        dedup.values(),
        key=lambda x: (x.score, x.datetime),
        reverse=True,
    )
    return ranked[:limit]
