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

VIDEO_EXTS = {
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v", ".ts", ".m2ts", ".rmvb",
}
AUDIO_AND_BOOK_EXTS = {
    ".m4a", ".mp3", ".flac", ".wav", ".aac", ".ogg", ".wma", ".ape",
    ".epub", ".mobi", ".azw3", ".pdf", ".txt", ".doc", ".docx",
}
_ILLEGAL_PATH_CHARS_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
_COPY_SUFFIX_RE = re.compile(r"(?:\s*(?:\(\d+\)|（\d+）|\[副本\]|\s*-\s*副本))$")
_TECH_NOISE_RE = re.compile(
    r"(?i)(?:^|(?<=[\s._\-\[(【（]))"
    r"(?:2160p?|1080p?|720p?|480p?|4k|8k|h\.?26[45]|x26[45]|hevc|avc|"
    r"60fps|120fps|10bit|8bit|aac|ac3|ddp?5\.1|dts|atmos|hdr10\+?|hdr|dv|19\d\d|20\d\d)"
    r"(?=$|[\s._\-\])】）])"
)
EPISODE_PATTERNS = [
    re.compile(r"(?i)s0*\d{1,2}\s*e0*(\d{1,4})(?!\d)"),
    re.compile(r"(?i)(?:^|(?<=[\s._\-\[(【（]))(?:ep|e)0*(\d{1,4})(?!\d)"),
    re.compile(r"第\s*0*(\d{1,4})\s*[集话期]"),
]
_CN_EPISODE_RE = re.compile(r"第\s*([一二三四五六七八九十百零两]{1,6})\s*[集话期]")
_BARE_EPISODE_RE = re.compile(
    r"(?:^|[\s._\-【\[（(])(?<!\d\.)0*(\d{1,3})(?!\.\d)(?:[集话期]?)(?=$|[\s._\-】\]）)])"
)
SEASON_HINT_RE = re.compile(r"(?i)(?:第\s*([一二三四五六七八九十\d]+)\s*季|s0*(\d{1,2})\b|season\s*0*(\d{1,2}))")
_SEASON_RANGE_FOLDER_RE = re.compile(
    r"(?i)(?:s0*\d{1,2}\s*[-~至到]\s*s?0*\d{1,2}|season\s*0*\d{1,2}\s*[-~至到]\s*(?:season\s*)?0*\d{1,2}|第\s*[一二三四五六七八九十\d]+\s*[-~至到]\s*[一二三四五六七八九十\d]+\s*[季部])"
)
_EXPLICIT_SEASON_FOLDER_RE = re.compile(
    r"(?i)(?:(?:^|[\s._\-\[(【（])s0*(\d{1,2})(?=$|[\s._\-\])】）])|"
    r"(?:^|[\s._\-\[(【（])season\s*0*(\d{1,2})(?=$|[\s._\-\])】）])|"
    r"第\s*([一二三四五六七八九十\d]{1,3})\s*[季部])"
)
_TRAILING_SEASON_TAG_RE = re.compile(
    r"(?i)[\s._\-·:：]*?(?:第\s*[一二三四五六七八九十\d]{1,3}\s*[季部]|season\s*0*\d{1,2}|s0*\d{1,2})$"
)

_CN_NUM_MAP = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}


def _cn_to_int(text: str) -> int:
    s = (text or "").strip()
    if not s:
        return 0
    if s.isdigit():
        return int(s)
    total = 0
    current = 0
    for ch in s:
        if ch in _CN_NUM_MAP:
            current = _CN_NUM_MAP[ch]
        elif ch == "十":
            total += (current or 1) * 10
            current = 0
        elif ch == "百":
            total += (current or 1) * 100
            current = 0
        else:
            return 0
    return total + current


def sanitize_path_name(name: str, fallback: str = "") -> str:
    """清理文件系统/SMB/夸克目录名中的非法字符与首尾异常点号。"""
    cleaned = _ILLEGAL_PATH_CHARS_RE.sub(" ", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned or fallback


def extract_season_folder_number(dirname: str) -> int | None:
    """从目录名识别明确单季编号（如 S1 / Season 02 / 第二季），合集区间目录（S01-S02 / 第1-2季）返回 None。"""
    name = (dirname or "").strip()
    if not name or _SEASON_RANGE_FOLDER_RE.search(name):
        return None
    m = _EXPLICIT_SEASON_FOLDER_RE.search(name)
    if not m:
        return None
    raw = m.group(1) or m.group(2) or m.group(3) or ""
    num = _cn_to_int(raw)
    return num if 1 <= num <= 50 else None


def strip_trailing_season_tag(title: str) -> str:
    """当分享包含多季目录时，剥离片名末尾的「第X季 / S02 / Season 2」避免重复套娃。"""
    raw = (title or "").strip()
    if not raw:
        return raw
    stripped = _TRAILING_SEASON_TAG_RE.sub("", raw).strip()
    return stripped if len(stripped) >= 2 else raw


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
    share_title: str = ""
    file_count: int = 0
    dir_count: int = 0
    video_count: int = 0
    max_episode: int = 0
    episode_match_note: str = ""
    sub_dirs: list[str] = field(default_factory=list)
    sample_names: list[str] = field(default_factory=list)


def is_video_filename(filename: str) -> bool:
    name = (filename or "").strip().lower()
    return any(name.endswith(ext) for ext in VIDEO_EXTS)


def is_audio_or_book_filename(filename: str) -> bool:
    name = (filename or "").strip().lower()
    return any(name.endswith(ext) for ext in AUDIO_AND_BOOK_EXTS)


def extract_episode_number(filename: str) -> int:
    """从单个视频文件名中提取集数编号，无法识别返回 0。"""
    name = (filename or "").strip()
    if not name:
        return 0
    # 剥离扩展名与末尾网盘副本标记 (1)/(2)/- 副本，避免 02(1).mp4 误识别成第 1 集
    stem = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", name)
    stem = _COPY_SUFFIX_RE.sub("", stem).strip()
    # 去掉 2160p/1080p/720p/4K/年份/h265/x264/ddp5.1 等干扰数字
    cleaned = _TECH_NOISE_RE.sub(" ", stem).strip()
    for pat in EPISODE_PATTERNS:
        m = pat.search(cleaned)
        if m:
            num = int(m.group(1))
            if 1 <= num <= 2000:
                return num
    cn_m = _CN_EPISODE_RE.search(cleaned)
    if cn_m:
        num = _cn_to_int(cn_m.group(1))
        if 1 <= num <= 2000:
            return num
    bare_m = _BARE_EPISODE_RE.search(cleaned)
    if bare_m:
        num = int(bare_m.group(1))
        if 1 <= num <= 2000:
            return num
    return 0


def analyze_video_files(filenames: list[str]) -> tuple[int, int]:
    """统计视频文件数量与解析出的最大集数 (video_count, max_episode)。"""
    videos = [f for f in filenames if is_video_filename(f)]
    if not videos:
        return 0, 0
    eps = [extract_episode_number(f) for f in videos]
    max_ep = max(eps) if eps else 0
    return len(videos), max_ep


def _normalize_match_text(text: str) -> str:
    return re.sub(r"[\s·:：\-_—《》【】\[\]()（）'\"!！?？,，.。/]+", "", (text or "").lower())


def matches_query_content(query: str, share_title: str, names: list[str]) -> bool:
    """
    校验分享真实内容是否与搜索片名相关，剔除合集帖里串台的其他剧/纪录片。
    """
    q_norm = _normalize_match_text(query)
    if not q_norm:
        return True
    # 剥离“第X季 / 第二季 / S02”得到核心主剧名
    core_q = re.sub(r"(?:第?[一二三四五六七八九十\d]+季|s0?\d+|season\d+)$", "", q_norm)
    core_q = core_q if len(core_q) >= 2 else q_norm

    haystack = _normalize_match_text(" ".join([share_title, *names[:12]]))
    if not haystack:
        return False
    if core_q in haystack:
        return True
    # 针对多词片名（如英文/空格分隔），至少命中核心词
    tokens = [t for t in re.split(r"[\s·:：\-_]+", query.lower()) if len(t) >= 2]
    if tokens and all(_normalize_match_text(tok) in haystack for tok in tokens[:2]):
        return True
    return False


def is_unrelated_short_drama(query: str, text: str) -> bool:
    """过滤非用户主动搜索的 AI 短剧 / 小说 / 有声书干扰项。"""
    q = (query or "").lower()
    t = (text or "").lower()
    if "短剧" not in q and any(k in t for k in ("ai短剧", "短剧更新", "微短剧", "爽剧", "女频", "男频")):
        return True
    want_audio = any(k in q for k in ("有声", "听书", "广播剧", "音频", "小说", "原声"))
    if not want_audio and any(
        k in t
        for k in (
            "小说", "原著", "epub", "mobi", "txt全本", "有声书", "有声小说",
            "有声剧", "多人剧", "喜马拉雅", "听书", "评书", "广播剧", "原声带", "ost",
        )
    ):
        return True
    return False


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
        return sanitize_path_name(fallback)
    book = re.search(r"《([^》]{1,40})》", title)
    if book:
        return sanitize_path_name(book.group(1), fallback=fallback)[:40]
    bracket = re.search(r"「([^」]{1,40})」", title)
    if bracket:
        return sanitize_path_name(bracket.group(1), fallback=fallback)[:40]
    cleaned = re.sub(r"[\[【(（][^\]】)）]{1,40}[\]】)）]", " ", title)
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    cleaned = re.sub(
        r"(?i)\b(?:4k|2160p|1080p|720p|hdr10\+?|hdr|dv|dolby|web-?dl|remux|hevc|x265|x264|60fps|aac|flac|h\.?265)\b.*",
        "",
        cleaned,
    )
    cleaned = re.sub(r"(?:链接|提取码|更新至|更至|全\d+[集话]|完结|国语|粤语|中字|双语|高码|臻彩|夸克).*$", "", cleaned)
    cleaned = sanitize_path_name(re.sub(r"[\s._\-|/]+", " ", cleaned))
    return cleaned[:40] if cleaned else sanitize_path_name(fallback or raw_title[:40])


def score_source(title: str, query: str = "") -> tuple[int, list[str]]:
    """确定性画质与相关度初筛打分（0 Token、稳定可测）。"""
    t = (title or "").lower()
    score = 0
    tags: list[str] = []

    if query and _normalize_match_text(query) in _normalize_match_text(t):
        score += 25

    if any(k in t for k in ("4k", "2160p", "uhd")):
        score += 22
        tags.append("4K")
    elif "1080p" in t or "1080" in t:
        score += 14
        tags.append("1080P")
    elif "720p" in t:
        score += 5
        tags.append("720P")

    if any(k in t for k in ("杜比", "dolby", "dv", "视界")):
        score += 8
        tags.append("杜比")
    if "hdr" in t:
        score += 6
        tags.append("HDR")
    if any(k in t for k in ("高码", "remux", "原盘", "臻彩", "60fps")):
        score += 8
        tags.append("高码")
    if any(k in t for k in ("全集", "完结", "合集", "持续更新", "更至", "更新至")):
        score += 8
        tags.append("完整/连载")
    if any(k in t for k in ("国语", "中字", "中英", "简繁", "字幕")):
        score += 5
        tags.append("中字/国语")

    if any(k in t for k in ("枪版", "tc版", "ts版", "抢先版", "cam", "预告", "花絮", "解说")):
        score -= 40
        tags.append("疑似非正片")
    if is_unrelated_short_drama(query, t):
        score -= 80
        tags.append("非目标正片")

    return score, tags


def rescore_verified_source(
    src: RankedSource,
    *,
    expected_episodes: int = 0,
    expected_badge: str = "",
) -> RankedSource:
    """
    验活并统计真实视频集数后的二次精准打分：
    结合真实文件数、最高集数和豆瓣已知集数，确保集数完整/最新的真源排在最前。
    """
    real_eps = max(src.video_count, src.max_episode)
    bonus = 0

    # 有真实视频文件本身就是重要信号
    if src.video_count > 0:
        bonus += min(src.video_count, 30)
    elif src.dir_count > 0:
        bonus += 5

    # 根据豆瓣已知集数做匹配评分
    if expected_episodes > 0 and real_eps > 0:
        if real_eps >= expected_episodes:
            bonus += 40
            src.episode_match_note = f"✅ 集数匹配（{src.video_count} 集" + (f" / 最高E{src.max_episode:02d}" if src.max_episode else "") + "）"
        elif real_eps >= max(expected_episodes - 2, int(expected_episodes * 0.8)):
            bonus += 20
            src.episode_match_note = f"⚡ 接近最新（{src.video_count} 集，豆瓣 {expected_badge or f'{expected_episodes}集'}）"
        else:
            bonus -= 25
            src.episode_match_note = f"⚠️ 仅 {src.video_count} 集（豆瓣已更至 {expected_badge or f'{expected_episodes}集'}）"
    elif src.video_count > 0:
        ep_tail = f" / 最高E{src.max_episode:02d}" if src.max_episode else ""
        src.episode_match_note = f"🎞️ 实测 {src.video_count} 个视频{ep_tail}"
    elif src.dir_count > 0:
        src.episode_match_note = f"📁 {src.dir_count} 个子目录"

    src.score += bonus
    return src


def expand_search_queries(query: str, hint_category: str = "") -> list[str]:
    """深度搜源命中不足时生成补充关键词（剥离季号/副标题、补 4K / 全集），用于合并去重扩池。"""
    q = (query or "").strip()
    if not q:
        return []
    variants: list[str] = []
    seen: set[str] = {q.lower()}

    def _add(cand: str) -> None:
        c = re.sub(r"\s+", " ", (cand or "").strip())
        if len(c) >= 2 and c.lower() not in seen:
            seen.add(c.lower())
            variants.append(c)

    # 1. 去掉末尾季号或冒号副标题得到核心主片名
    core = strip_trailing_season_tag(q)
    _add(core)
    if any(sep in core for sep in ("：", ":", " - ", "·")):
        main_part = re.split(r"[：:]|\s+-\s+|·", core, maxsplit=1)[0].strip()
        _add(main_part)

    base = core if len(core) >= 2 else q
    low = base.lower()
    if "4k" not in low and "2160" not in low:
        _add(f"{base} 4K")
    if hint_category != "电影" and "全集" not in low:
        _add(f"{base} 全集")
    return variants[:3]


def rank_search_results(
    items: list[dict[str, Any]],
    query: str = "",
    limit: int = 24,
    *,
    exclude_pwd_ids: set[str] | None = None,
) -> list[RankedSource]:
    """
    过滤非夸克链接、剔除明显非目标短剧/小说、按 pwd_id 去重。
    支持通过 exclude_pwd_ids 跳过上一轮已探测过的链接，实现深度重搜向后翻池。
    返回时交替混合「按时间最新」与「按画质高分」，防止老旧高分死链霸占前排。
    """
    dedup: dict[str, RankedSource] = {}
    excluded = exclude_pwd_ids or set()

    for item in items or []:
        if not isinstance(item, dict):
            continue
        raw_url = str(item.get("shareurl") or item.get("url") or "").strip()
        if "pan.quark.cn/s/" not in raw_url.lower():
            continue
        pwd_id = extract_pwd_id(raw_url)
        if not pwd_id or pwd_id in excluded:
            continue

        title = str(item.get("taskname") or item.get("title") or item.get("note") or query or "未命名资源").strip()
        if is_unrelated_short_drama(query, title):
            continue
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

    good = [c for c in dedup.values() if c.score >= 0]
    poor = sorted([c for c in dedup.values() if c.score < 0], key=lambda x: (x.score, x.datetime), reverse=True)

    by_score = sorted(good, key=lambda x: (x.score, x.datetime), reverse=True)
    by_recent = sorted(good, key=lambda x: (x.datetime, x.score), reverse=True)

    # 交替混排正常候选：高画质优先 + 最新存活源紧随，避免老旧高分死链霸占前排，同时劣质枪版垫底
    mixed: list[RankedSource] = []
    seen_ids: set[str] = set()
    i = j = 0
    while len(mixed) < limit and (i < len(by_score) or j < len(by_recent)):
        if i < len(by_score):
            c = by_score[i]
            i += 1
            if c.pwd_id not in seen_ids:
                seen_ids.add(c.pwd_id)
                mixed.append(c)
        if len(mixed) >= limit:
            break
        if j < len(by_recent):
            c = by_recent[j]
            j += 1
            if c.pwd_id not in seen_ids:
                seen_ids.add(c.pwd_id)
                mixed.append(c)

    for c in poor:
        if len(mixed) >= limit:
            break
        if c.pwd_id not in seen_ids:
            seen_ids.add(c.pwd_id)
            mixed.append(c)

    return mixed


MAGNET_LINK_RE = re.compile(r"(magnet:\?xt=urn:btih:[A-Za-z0-9]{32,40}[^\s\"'<>）)】\]]*)", re.IGNORECASE)
ED2K_LINK_RE = re.compile(r"(ed2k://\|file\|[^\s\"'<>]+)", re.IGNORECASE)
MAGNET_HASH_RE = re.compile(r"btih:([A-Za-z0-9]{32,40})", re.IGNORECASE)
_SIZE_HINT_RE = re.compile(r"(?i)(\d+(?:\.\d+)?\s*(?:gb|gib|mb|mib|tb))")


@dataclass
class RankedMagnet:
    title: str
    magnet: str
    info_hash: str
    source_from: str = ""
    datetime: str = ""
    score: int = 0
    tags: list[str] = field(default_factory=list)
    size_hint: str = ""


def extract_magnet_link(text: str) -> str:
    """从任意转发文本中提取磁力链接。"""
    if not text:
        return ""
    m = MAGNET_LINK_RE.search(text)
    return m.group(1).rstrip(".,;!?，。；！？") if m else ""


def extract_ed2k_link(text: str) -> str:
    """从任意转发文本中提取电驴 ed2k 链接（供 NAS 迅雷下载）。"""
    if not text:
        return ""
    m = ED2K_LINK_RE.search(text)
    return m.group(1).rstrip(".,;!?，。；！？") if m else ""


def extract_magnet_hash(magnet_url: str) -> str:
    m = MAGNET_HASH_RE.search(magnet_url or "")
    return m.group(1).lower() if m else ""


def rank_magnet_results(
    items: list[dict[str, Any]],
    query: str = "",
    limit: int = 6,
) -> list[RankedMagnet]:
    """过滤非磁力链接与无关短剧/有声书，按 info_hash 去重并结合片名匹配与画质评分排序。"""
    dedup: dict[str, RankedMagnet] = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or item.get("magnet") or "").strip()
        if not url.lower().startswith("magnet:?"):
            continue
        info_hash = extract_magnet_hash(url)
        if not info_hash:
            continue
        title = str(item.get("title") or item.get("note") or query or "未命名磁力").strip()
        if is_unrelated_short_drama(query, title):
            continue
        if query and not matches_query_content(query, title, [title]):
            continue
        score, tags = score_source(title, query=query)
        dt = str(item.get("datetime") or "").strip()
        size_m = _SIZE_HINT_RE.search(title)
        size_hint = size_m.group(1).upper().replace(" ", "") if size_m else ""
        cand = RankedMagnet(
            title=title,
            magnet=url,
            info_hash=info_hash,
            source_from=str(item.get("source") or "").strip(),
            datetime=dt,
            score=score,
            tags=tags,
            size_hint=size_hint,
        )
        prev = dedup.get(info_hash)
        if prev is None or (cand.score, cand.datetime) > (prev.score, prev.datetime):
            dedup[info_hash] = cand

    ranked = sorted(
        dedup.values(),
        key=lambda x: (x.score, x.datetime),
        reverse=True,
    )
    return ranked[:limit]

