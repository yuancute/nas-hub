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
