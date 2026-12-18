from __future__ import annotations

import time
from pathlib import Path

from app.storage import HubStorage


def test_route_binding_precedence(tmp_path: Path) -> None:
    store = HubStorage(tmp_path / "hub.db")

    # 群绑定与话题绑定共存时，优先匹配话题 root_id
    store.bind_route("ops", "oc_chat_1", "")
    store.bind_route("media", "oc_chat_1", "om_root_media")

    assert store.resolve_channel("oc_chat_1", "om_root_media") == "media"
    assert store.resolve_channel("oc_chat_1", "om_other_root") == "ops"
    assert store.resolve_channel("oc_chat_1", "") == "ops"
    assert store.resolve_channel("oc_unknown", "") is None

    targets = store.get_targets_for_channel("media")
    assert len(targets) == 1
    assert targets[0].chat_id == "oc_chat_1"
    assert targets[0].root_id == "om_root_media"

    assert store.unbind_route("oc_chat_1", "om_root_media") is True
    assert store.resolve_channel("oc_chat_1", "om_root_media") == "ops"


def test_trending_dedup_window(tmp_path: Path) -> None:
    store = HubStorage(tmp_path / "hub.db")
    now = 1_700_000_000.0

    store.mark_trending_pushed([("douban:100", "tv", "剧A"), ("douban:200", "anime", "番B")], now=now)

    # 3 天内去重
    unseen = store.filter_unseen_trending(
        ["douban:100", "douban:200", "douban:300"],
        dedup_days=14,
        now=now + 3 * 86400,
    )
    assert unseen == {"douban:300"}

    # 超过 14 天允许重新推荐
    unseen_after = store.filter_unseen_trending(
        ["douban:100", "douban:300"],
        dedup_days=14,
        now=now + 15 * 86400,
    )
    assert unseen_after == {"douban:100", "douban:300"}


def test_card_session_and_message_dedup(tmp_path: Path) -> None:
    store = HubStorage(tmp_path / "hub.db")

    assert store.mark_message_seen("om_1") is True
    assert store.mark_message_seen("om_1") is False
    assert store.mark_message_seen("om_2") is True

    token = store.create_session("media", {"query": "庆余年", "idx": 0}, ttl_seconds=60)
    assert store.get_session(token) == {"query": "庆余年", "idx": 0}

    expired = store.create_session("media", {"a": 1}, ttl_seconds=-1)
    time.sleep(0.01)
    assert store.get_session(expired) is None
