from __future__ import annotations

import hashlib

from app.config import Settings
from app.plugins.media.qas_client import QASClient, compute_qas_token


def test_compute_qas_token_matches_qas_formula() -> None:
    expected = hashlib.md5("tokenadminadmin123+-*/".encode("utf-8")).hexdigest()[8:24]
    assert compute_qas_token("admin", "admin123") == expected


def test_build_task_payload_enables_alist_sync_and_smart_tv_rules() -> None:
    client = QASClient(Settings(qas_username="admin", qas_password="secret"))
    task = client.build_task_payload(
        taskname="云初令",
        shareurl="https://pan.quark.cn/s/abc123",
        category="电视剧",
        default_plugins={
            "alist_strm_gen": {"auto_gen": True},
            "alist_sync": {"enable": False, "save_path": ""},
        },
    )
    assert task["savepath"] == "/NAS/电视剧/云初令"
    assert task["pattern"] == "$TV_AUTO"
    assert task["replace"] == ""
    assert task["organize_seasons"] is True
    assert task["recursive_rename"] is True
    assert task["exclude_extras"] is True
    assert task["addition"]["alist_sync"]["enable"] is True
    assert task["addition"]["alist_sync"]["save_path"] == "/电视剧/云初令"
    assert task["addition"]["alist_strm_gen"]["auto_gen"] is False
    assert task["runweek"] == [1, 2, 3, 4, 5, 6, 7]


def test_build_task_payload_movie_and_custom_prefix() -> None:
    client = QASClient(
        Settings(qas_username="admin", qas_password="secret", qas_quark_root_prefix="")
    )
    task = client.build_task_payload(
        taskname="流浪地球",
        shareurl="https://pan.quark.cn/s/movie1",
        category="电影",
    )
    assert task["savepath"] == "/电影/流浪地球"
    assert task["pattern"] == "$MOVIE_AUTO"
    assert task["organize_seasons"] is False
    assert task["recursive_rename"] is True
    assert task["exclude_extras"] is True
    assert task["addition"]["alist_sync"]["save_path"] == "/电影/流浪地球"


def test_build_task_payload_sanitizes_illegal_path_chars() -> None:
    client = QASClient(Settings(qas_username="admin", qas_password="secret"))
    task = client.build_task_payload(
        taskname='Re:从零开始的异世界生活? / 2026*',
        shareurl="https://pan.quark.cn/s/rezero",
        category="动漫",
    )
    assert task["taskname"] == "Re 从零开始的异世界生活 2026"
    assert task["savepath"] == "/NAS/动漫/Re 从零开始的异世界生活 2026"
    assert task["addition"]["alist_sync"]["save_path"] == "/动漫/Re 从零开始的异世界生活 2026"
