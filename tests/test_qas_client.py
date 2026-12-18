from __future__ import annotations

import hashlib

from app.config import Settings
from app.plugins.media.qas_client import QASClient, compute_qas_token


def test_compute_qas_token_matches_qas_formula() -> None:
    expected = hashlib.md5("tokenadminadmin123+-*/".encode("utf-8")).hexdigest()[8:24]
    assert compute_qas_token("admin", "admin123") == expected


def test_build_task_payload_enables_alist_sync() -> None:
    client = QASClient(Settings(qas_username="admin", qas_password="secret"))
    task = client.build_task_payload(
        taskname="云初令",
        shareurl="https://pan.quark.cn/s/abc123",
        category="电视剧",
        pattern=r".*E(\d+).*\.(mp4|mkv)",
        replace=r"云初令.S01E\1.\2",
        default_plugins={"alist_strm_gen": {"enable": False}, "alist_sync": {"enable": False, "save_path": ""}},
    )
    assert task["savepath"] == "/电视剧/云初令"
    assert task["addition"]["alist_sync"]["enable"] is True
    assert task["addition"]["alist_sync"]["save_path"] == ""
    assert task["addition"]["alist_strm_gen"]["enable"] is False
    assert task["runweek"] == [1, 2, 3, 4, 5, 6, 7]
