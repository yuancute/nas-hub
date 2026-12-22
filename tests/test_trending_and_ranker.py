from __future__ import annotations

from app.plugins.media.ranker import (
    clean_media_title,
    extract_episode_number,
    extract_quark_link,
    extract_season_folder_number,
    guess_media_category,
    rank_search_results,
    sanitize_path_name,
    strip_trailing_season_tag,
)
from app.plugins.media.trending import parse_douban_collection_items


def test_parse_douban_collection_items() -> None:
    raw = [
        {
            "id": "37069655",
            "title": "云初令",
            "year": "2026",
            "card_subtitle": "2026 / 中国大陆 / 古装 / 虞书欣 张云龙",
            "episodes_info": "24集全",
            "rating": {"value": 8.4, "count": 12000},
            "url": None,
        },
        {
            "id": "37069655",  # duplicate id should be deduped
            "title": "云初令",
        },
        {
            "id": "36449466",
            "title": "此刻的生活",
            "year": "2026",
            "rating": {"value": 0, "count": 0},
        },
    ]
    items = parse_douban_collection_items(raw, category="tv")
    assert len(items) == 2
    assert items[0].item_key == "douban:37069655"
    assert items[0].rating == 8.4
    assert items[0].url == "https://movie.douban.com/subject/37069655/"
    assert items[0].nas_category == "电视剧"
    assert items[1].episodes_info == ""


def test_extract_quark_link_with_passcode() -> None:
    text = "我用夸克网盘分享了「庆余年2」，链接：https://pan.quark.cn/s/abc123DEF456 提取码：k9x2 速存！"
    url, pwd = extract_quark_link(text)
    assert url == "https://pan.quark.cn/s/abc123DEF456?pwd=k9x2"
    assert pwd == "k9x2"

    url2, pwd2 = extract_quark_link("https://pan.quark.cn/s/xyz999?pwd=1234")
    assert url2 == "https://pan.quark.cn/s/xyz999?pwd=1234"
    assert pwd2 == "1234"

    assert extract_quark_link("没有链接的普通文本") == ("", "")


def test_rank_search_results_prefers_4k_and_dedups() -> None:
    raw = [
        {
            "taskname": "庆余年2 1080P 抢先版 枪版",
            "shareurl": "https://pan.quark.cn/s/low111",
            "datetime": "2026-12-17",
        },
        {
            "taskname": "庆余年2 4K 杜比视界 HDR 高码 全集国语",
            "shareurl": "https://pan.quark.cn/s/best4k",
            "datetime": "2026-12-16",
        },
        {
            "taskname": "庆余年2 4K 同链接低分副本",
            "shareurl": "https://pan.quark.cn/s/best4k?entry=other",
            "datetime": "2026-12-15",
        },
        {
            "taskname": "非夸克百度源应被过滤",
            "shareurl": "https://pan.baidu.com/s/ignoreme",
            "datetime": "2026-12-18",
        },
    ]
    ranked = rank_search_results(raw, query="庆余年2", limit=5)
    assert len(ranked) == 2
    assert ranked[0].pwd_id == "best4k"
    assert "4K" in ranked[0].tags
    assert "杜比" in ranked[0].tags
    assert ranked[0].score > ranked[1].score


def test_clean_title_and_category_guess() -> None:
    assert clean_media_title("【4K杜比】《庆余年2》全36集国语中字") == "庆余年2"
    assert clean_media_title("小猪佩奇 1080P 国语全10季") == "小猪佩奇"
    assert guess_media_category("小猪佩奇 第1-10季") == "儿童"
    assert guess_media_category("愚者之夜 2026 新番动画") == "动漫"
    assert guess_media_category("沙丘2 4K原盘 REMUX 电影") == "电影"
    assert guess_media_category("庆余年 第二季 全36集") == "电视剧"


def test_extract_episode_number_edge_cases() -> None:
    assert extract_episode_number("01 4K.mkv") == 1
    assert extract_episode_number("02(1).mp4") == 2
    assert extract_episode_number("05. 4K(1).mp4") == 5
    assert extract_episode_number("13.4k.mp4") == 13
    assert extract_episode_number("20.mkv") == 20
    assert extract_episode_number("S01E20 4K.mp4") == 20
    assert extract_episode_number("剑来.2024.01.1080p.mkv") == 1
    assert extract_episode_number("第一集.mp4") == 1
    assert extract_episode_number("第二十三话.mkv") == 23
    assert extract_episode_number("剑来.12.5.mkv") == 0
    assert extract_episode_number("庆余年2 宣传片.mp4") == 0


def test_season_folder_and_path_sanitization() -> None:
    assert sanitize_path_name('Re:从零 / 异世界?* "test".') == "Re 从零 异世界 test"
    assert clean_media_title("《Re:从零开始的异世界生活》") == "Re 从零开始的异世界生活"
    assert extract_season_folder_number("S1") == 1
    assert extract_season_folder_number("Season 02") == 2
    assert extract_season_folder_number("第二季") == 2
    assert extract_season_folder_number("S01-S02") is None
    assert extract_season_folder_number("第1-2季") is None
    assert strip_trailing_season_tag("剑来 第二季") == "剑来"
    assert strip_trailing_season_tag("剑来 S02") == "剑来"
    assert strip_trailing_season_tag("剑来") == "剑来"


def test_expand_search_queries_and_exclude_pwd_ids() -> None:
    from app.plugins.media.ranker import expand_search_queries

    qs = expand_search_queries("剑来 第二季", hint_category="动漫")
    assert qs[0] == "剑来"
    assert "剑来 4K" in qs
    assert "剑来 全集" in qs

    movie_qs = expand_search_queries("沙丘：第二部", hint_category="电影")
    assert "沙丘" in movie_qs
    assert all("全集" not in q for q in movie_qs)

    raw = [
        {"taskname": "两京十五日 4K 全26集", "shareurl": f"https://pan.quark.cn/s/p{i:03d}", "datetime": f"2026-12-{(i % 28) + 1:02d}"}
        for i in range(1, 11)
    ]
    first_page = rank_search_results(raw, query="两京十五日", limit=4)
    first_ids = {c.pwd_id for c in first_page}
    assert len(first_ids) == 4
    second_page = rank_search_results(raw, query="两京十五日", limit=4, exclude_pwd_ids=first_ids)
    assert len(second_page) == 4
    assert first_ids.isdisjoint({c.pwd_id for c in second_page})


def test_magnet_extract_and_rank() -> None:
    from app.plugins.media.ranker import extract_magnet_hash, extract_magnet_link, rank_magnet_results

    raw_text = "两京十五日 4K magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=test 速下"
    mag = extract_magnet_link(raw_text)
    assert mag.startswith("magnet:?xt=urn:btih:0123456789abcdef")
    assert extract_magnet_hash(mag) == "0123456789abcdef0123456789abcdef01234567"

    items = [
        {
            "title": "两京十五日 1080P 全26集 18.5GB",
            "url": "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "datetime": "2026-12-17",
            "source": "clmao",
        },
        {
            "title": "两京十五日 4K 杜比视界 全26集 52.3GB",
            "url": "magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "datetime": "2026-12-18",
            "source": "cldi",
        },
        {
            "title": "两京十五日 同hash重复项",
            "url": "magnet:?xt=urn:btih:BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB&dn=dup",
            "datetime": "2026-12-16",
            "source": "dup",
        },
        {
            "title": "完全无关的电影 4K",
            "url": "magnet:?xt=urn:btih:cccccccccccccccccccccccccccccccccccccccc",
            "datetime": "2026-12-18",
            "source": "other",
        },
    ]
    ranked = rank_magnet_results(items, query="两京十五日", limit=5)
    assert len(ranked) == 2
    assert ranked[0].info_hash == "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    assert ranked[0].size_hint == "52.3GB"
    assert "4K" in ranked[0].tags


def test_anti_censorship_obfuscated_folder_matching() -> None:
    from app.plugins.media.cards import build_search_results_card
    from app.plugins.media.ranker import (
        RankedSource,
        is_literal_query_match,
        is_unrelated_short_drama,
        matches_query_content,
        strip_invisible_chars,
    )

    q = "两京十五日"
    # 1) 真实夸克防和谐目录名应全部命中
    assert matches_query_content(q, "L 兩亰·十伍·曰", ["L 兩亰·十伍·曰"]) is True
    assert matches_query_content(q, "liangjingshiwuriiii", ["liangjingshiwuriiii"]) is True
    assert matches_query_content(q, "L 梁.静.食.物.日（2026）", ["L 梁.静.食.物.日（2026）"]) is True
    assert matches_query_content(q, "L-俩-斤-15-日", ["L-俩-斤-15-日"]) is True
    assert matches_query_content(q, "L 两@京@十@五@日", ["L 两@京@十@五@日"]) is True
    assert matches_query_content(q, "LJSWR 4K", ["LJSWR 4K"]) is True
    assert matches_query_content("庆余年", "青鱼念 4K", ["青鱼念 4K"]) is True

    # 符号隔开属于字面命中，谐音/拼音/繁体属于防和谐命中
    assert is_literal_query_match(q, "L 两@京@十@五@日", ["L 两@京@十@五@日"]) is True
    assert is_literal_query_match(q, "L 兩亰·十伍·曰", ["L 兩亰·十伍·曰"]) is False
    assert is_literal_query_match(q, "liangjingshiwuriiii", ["liangjingshiwuriiii"]) is False

    # 2) 单剧正名帖 + 通用画质目录放行，合集帖 + 通用目录严格拦截
    assert (
        matches_query_content(
            q,
            "4K",
            ["4K"],
            source_title="两京十五日\u200e (2026) 全26集 4K HDR",
        )
        is True
    )
    assert (
        matches_query_content(
            q,
            "4K",
            ["4K"],
            source_title="今日影视更新",
        )
        is False
    )

    # 3) 合集帖里的串台剧集必须继续拦截
    assert matches_query_content(q, "F-峰-生-谁-起", ["F-峰-生-谁-起"]) is False
    assert matches_query_content(q, "B-不-为-R-矢口-的-古攵-事", ["B-不-为-R-矢口-的-古攵-事"]) is False
    assert matches_query_content(q, "狂飙 4K", ["狂飙 4K"]) is False
    assert matches_query_content("庆余年", "狂飙 4K", ["狂飙 4K"]) is False

    # 4) 零宽字符清理与 【有声】 过滤
    assert strip_invisible_chars("两京十五日\u200e (2026)") == "两京十五日 (2026)"
    assert is_unrelated_short_drama(q, "【有声】两京十五日") is True
    assert is_unrelated_short_drama(q, "[有声] 两京十五日 全集") is True
    assert is_unrelated_short_drama("有声有色", "有声有色 (2026) 4K") is False

    # 5) 零宽字符在 rank_search_results 中不丢失片名匹配分
    ranked = rank_search_results(
        [
            {
                "note": "两京十五日\u200e (2026) 4K HDR 全26集",
                "url": "https://pan.quark.cn/s/218c30918285",
                "datetime": "2026-12-15T06:42:44Z",
            },
            {
                "note": "【有声】两京十五日",
                "url": "https://pan.quark.cn/s/audio1234567",
                "datetime": "2026-12-17T06:42:44Z",
            },
        ],
        query=q,
    )
    assert len(ranked) == 1
    assert ranked[0].pwd_id == "218c30918285"
    assert "\u200e" not in ranked[0].title

    # 6) 卡片展示防和谐源时优先显示可读正名并附带防和谐目录名
    src = RankedSource(
        title="两京十五日 (2026) 4K HDR DV杜比视界 高码率 全26集",
        shareurl="https://pan.quark.cn/s/218c30918285",
        pwd_id="218c30918285",
        tags=["4K", "HDR", "防和谐目录"],
        verified=True,
        share_title="L 兩亰·十伍·曰",
        video_count=26,
        max_episode=26,
    )
    card = build_search_results_card(query=q, sources=[src], session_token="tok1")
    card_json = str(card)
    assert "两京十五日 (2026) 4K HDR" in card_json
    assert "防和谐名：L 兩亰·十伍·曰" in card_json


def test_parse_pubdate_and_recent_30d_filter_and_rating() -> None:
    from datetime import date

    from app.plugins.media.trending import (
        TrendingItem,
        filter_and_rank_recent_items,
        parse_pubdate,
    )

    ref_today = date(2026, 12, 21)

    # 电影节 5 月首映 + 12 月公映，应取 <= today+7d 最近的 12 月日期
    assert parse_pubdate(["2026-05-18(戛纳电影节)", "2026-12-11(法国)"], today=ref_today) == "2026-12-11"
    # 仅年月时补 15 日
    assert parse_pubdate(["2026-12(中国大陆)"], today=ref_today) == "2026-12-15"

    items = [
        # 1) 45 天前开播但已完结，8.0 分 -> Tier 1
        TrendingItem(
            item_key="douban:old45",
            category="hk_tv",
            title="玫瑰战争",
            pubdate="2026-11-06",
            rating=7.0,
        ),
        # 2) 近 7 天开播但评分 5.4 < 6.0 -> 应被过滤
        TrendingItem(
            item_key="douban:low54",
            category="hk_tv",
            title="低分烂剧",
            pubdate="2026-12-14",
            rating=5.4,
        ),
        # 3) 近 7 天新剧，暂无评分 (0.0) -> 保留且 Tier 0
        TrendingItem(
            item_key="douban:new7",
            category="hk_tv",
            title="警是个大佬",
            pubdate="2026-12-14",
            rating=0.0,
        ),
        # 4) 80 天前开播的日番，正在连载更新中 -> 视作近 30 天活跃 Tier 0
        TrendingItem(
            item_key="douban:ongoing",
            category="jp_anime",
            title="药屋少女3",
            pubdate="2026-10-02",
            rating=8.0,
            episodes_info="更新至12集",
            updated_episodes=12,
        ),
        # 5) 200 天前老剧，非连载 -> 排在最后 Tier 4
        TrendingItem(
            item_key="douban:old200",
            category="hk_tv",
            title="上半年旧剧",
            pubdate="2026-05-01",
            rating=8.6,
        ),
    ]

    ranked, recent_count = filter_and_rank_recent_items(
        items,
        recent_days=30,
        min_rating=6.0,
        today=ref_today,
    )
    titles = [it.title for it in ranked]
    assert "低分烂剧" not in titles
    assert titles == ["警是个大佬", "药屋少女3", "玫瑰战争", "上半年旧剧"]
    assert recent_count == 2


def test_trending_card_overview_and_single_category_pagination() -> None:
    from app.config import Settings
    from app.plugins.media.cards import build_trending_card
    from app.plugins.media.trending import TRENDING_CATEGORIES_ORDER, TrendingItem, TrendingPage

    def _card_buttons(card: dict) -> list[dict]:
        out: list[dict] = []
        for el in card["elements"]:
            if el.get("tag") == "action":
                out.extend(el.get("actions", []))
            elif el.get("tag") == "column_set":
                for col in el.get("columns", []):
                    for sub in col.get("elements", []):
                        if sub.get("tag") == "button":
                            out.append(sub)
        return out

    # 默认顺序：国产剧 / 国漫 / 日番排最前；默认总览只展示这 3 类各 8 条
    assert TRENDING_CATEGORIES_ORDER[:3] == ["cn_tv", "cn_anime", "jp_anime"]
    default_settings = Settings()
    assert default_settings.trending_category_list == ["cn_tv", "cn_anime", "jp_anime"]
    assert default_settings.media_trending_digest_per_category == 8
    assert default_settings.media_trending_limit_per_category == 8

    # 1) 默认重点关注总览卡片（国产剧 / 国漫 / 日番各 8 条）：严格 column_set 等宽对齐，按钮总数在飞书限额内
    focus_digest = {
        cat: [
            TrendingItem(
                item_key=f"douban:{cat}:{i}",
                category=cat,
                title=f"{cat}剧{i}",
                pubdate="2026-12-18",
                rating=7.5 if i == 1 else 0.0,
                episodes_info="更新至4集",
                platforms=["腾讯", "爱奇艺", "优酷", "B站"] if i == 1 else ["腾讯"],
                is_tracked=(cat == "cn_tv" and i == 1),
            )
            for i in range(1, 9)
        ]
        for cat in ["cn_tv", "cn_anime", "jp_anime"]
    }
    overview_card = build_trending_card(focus_digest, is_scheduled=False, recent_days=30, min_rating=6.0)
    overview_text = str(overview_card)
    assert "国产剧/国漫/日番" in overview_card["header"]["title"]["content"]
    assert "更多国产剧 (9~16) ➡️" in overview_text
    assert "<text_tag color='orange'>在追</text_tag>" in overview_text
    assert "<text_tag color='turquoise'>腾</text_tag><text_tag color='green'>爱</text_tag><text_tag color='blue'>优</text_tag><text_tag color='carmine'>B</text_tag>" in overview_text
    assert "<text_tag color='turquoise'>腾讯</text_tag>" in overview_text
    assert "`12-18`" not in overview_text  # JSON 1.0 不渲染反引号，不得输出裸反引号
    all_buttons = _card_buttons(overview_card)
    assert len(all_buttons) <= 45  # 37 个按钮，远低于飞书单卡 50 按钮上限
    grid_rows = [el for el in overview_card["elements"] if el.get("tag") == "column_set"]
    assert grid_rows
    assert all(row.get("flex_mode") == "none" for row in grid_rows)
    assert all(len(row.get("columns", [])) <= 4 for row in grid_rows)

    # 2) 单分类第 2 页（每页 8 条）：展示编号 9~16、2 排 × 4 列等宽按钮、清晰的上一页/下一页与 2×4 等宽 Tab
    page2_items = [
        TrendingItem(
            item_key=f"douban:hk:{i}",
            category="hk_tv",
            title=f"港剧{i}",
            pubdate="2026-12-10",
            rating=7.8,
            platforms=["优酷"],
        )
        for i in range(9, 17)
    ]
    page_info = TrendingPage(
        category="hk_tv",
        items=page2_items,
        page=2,
        page_size=8,
        total=20,
        recent_days=30,
        recent_count=6,
    )
    cat_card = build_trending_card(
        {"hk_tv": page2_items},
        categories_requested=["hk_tv"],
        page_info=page_info,
        recent_days=30,
        min_rating=6.0,
    )
    cat_text = str(cat_card)
    assert "第 2/3 页" in cat_card["header"]["title"]["content"]
    cat_buttons = _card_buttons(cat_card)
    btn_labels = [a["text"]["content"] for a in cat_buttons]
    assert "9" in btn_labels and "16" in btn_labels
    assert "搜 9" not in cat_text and "搜 16" not in cat_text
    assert "⬅️ 上一页" in btn_labels and "下一页 ➡️" in btn_labels
    assert "下一页 (3/3)" not in cat_text
    assert "🔥 总览" in btn_labels
    assert "港剧" in btn_labels and "日番" in btn_labels
    next_btn = next(
        a
        for a in cat_buttons
        if a.get("value", {}).get("action") == "media.trending"
        and a["text"]["content"] == "下一页 ➡️"
    )
    assert next_btn["value"]["page"] == "3"


def test_domestic_platform_extraction_badges_and_ranking() -> None:
    from datetime import date

    from app.plugins.media.trending import (
        TrendingItem,
        extract_platforms_from_detail,
        filter_and_rank_recent_items,
        format_platform_badge,
    )

    detail = {
        "vendors": [
            {"title": "腾讯视频", "is_ad": False},
            {"title": "爱奇艺视频", "is_ad": False},
            {"title": "优酷视频", "is_ad": False},
            {"title": "哔哩哔哩", "is_ad": False},
        ]
    }
    platforms = extract_platforms_from_detail(detail)
    assert platforms == ["腾讯", "爱奇艺", "优酷", "B站"]
    assert format_platform_badge(platforms) == "爱优腾/B站"
    assert format_platform_badge(["腾讯", "爱奇艺", "优酷"]) == "爱优腾"
    assert format_platform_badge(["腾讯", "芒果"]) == "腾讯/芒果"

    ref_today = date(2026, 12, 22)
    # 电影：国内平台可播（即使90天前院线上映）应排在海外未引进新片之前
    movie_items = [
        TrendingItem(
            item_key="douban:m_foreign",
            category="movie",
            title="冷门海外片",
            pubdate="2026-12-18",
            rating=7.0,
            platforms=[],
        ),
        TrendingItem(
            item_key="douban:m_domestic",
            category="movie",
            title="国产热播院线片",
            pubdate="2026-10-01",
            rating=7.6,
            platforms=["腾讯", "爱奇艺"],
        ),
    ]
    ranked_movies, _ = filter_and_rank_recent_items(
        movie_items,
        recent_days=30,
        min_rating=6.0,
        today=ref_today,
    )
    assert [m.title for m in ranked_movies] == ["国产热播院线片", "冷门海外片"]

    # 港剧：同在近30天梯度内，国内平台可播优先
    hk_items = [
        TrendingItem(
            item_key="douban:hk_noplat",
            category="hk_tv",
            title="无国内平台港剧",
            pubdate="2026-12-18",
            rating=7.5,
            platforms=[],
        ),
        TrendingItem(
            item_key="douban:hk_youku",
            category="hk_tv",
            title="优酷同步港剧",
            pubdate="2026-12-16",
            rating=7.4,
            platforms=["优酷"],
        ),
    ]
    ranked_hk, _ = filter_and_rank_recent_items(
        hk_items,
        recent_days=30,
        min_rating=6.0,
        today=ref_today,
    )
    assert [h.title for h in ranked_hk] == ["优酷同步港剧", "无国内平台港剧"]



