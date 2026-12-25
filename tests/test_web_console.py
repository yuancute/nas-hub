from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.plugins.agent.cards import build_agent_status_card
from app.plugins.agent.probe import ProbeResult


def _make_app(tmp_path: Path, *, password: str = "secret123") -> tuple[TestClient, Settings]:
    cli_bin = tmp_path / "cli" / "bin"
    cli_bin.mkdir(parents=True, exist_ok=True)
    for name in ("claude", "codex"):
        p = cli_bin / name
        p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IEXEC)

    cfg = Settings(
        data_dir=str(tmp_path / "data"),
        agent_cli_dir=str(tmp_path / "cli"),
        agent_docker_root=str(tmp_path / "docker"),
        web_admin_password=password,
    )
    app = create_app(settings=cfg, start_background=False)
    return TestClient(app), cfg


def test_web_auth_login_and_protection(tmp_path: Path) -> None:
    client, _ = _make_app(tmp_path, password="my-pass-123")

    # 首页 HTML 始终可访问（由前端引导输入密码）
    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "Station NAS" in r_home.text
    assert "tab-settings" in r_home.text

    # 未登录时状态为 false，业务接口返回 401
    r_st = client.get("/api/web/auth/status")
    assert r_st.status_code == 200
    assert r_st.json() == {"auth_required": True, "authenticated": False}
    assert client.get("/api/web/overview").status_code == 401
    assert client.get("/api/web/profiles").status_code == 401
    assert client.get("/api/web/containers").status_code == 401

    # 错密码拒绝
    r_bad = client.post("/api/web/auth/login", json={"password": "wrong"})
    assert r_bad.status_code == 401

    # 正确密码登录并写 HttpOnly Cookie
    r_ok = client.post("/api/web/auth/login", json={"password": "my-pass-123"})
    assert r_ok.status_code == 200
    assert r_ok.json()["authenticated"] is True
    assert client.get("/api/web/auth/status").json()["authenticated"] is True

    # 登录后可正常访问 overview、containers 和 profiles
    r_ov = client.get("/api/web/overview")
    assert r_ov.status_code == 200
    ov_data = r_ov.json()["data"]
    assert ov_data["agent_binaries"] == {"codex": True, "claude": True}
    assert "system" in ov_data and ov_data["system"]["cpu_cores"] >= 1
    assert client.get("/api/web/containers").status_code == 200

    # 退出后再次被拦截
    assert client.post("/api/web/auth/logout").status_code == 200
    assert client.get("/api/web/overview").status_code == 401


def test_web_profiles_crud_feishu_visibility_and_probe(tmp_path: Path, monkeypatch: Any) -> None:
    client, cfg = _make_app(tmp_path, password="pw")
    assert client.post("/api/web/auth/login", json={"password": "pw"}).status_code == 200

    # 初始模板全是占位 Key，飞书可见数应为 0
    r_list = client.get("/api/web/profiles")
    assert r_list.status_code == 200
    profiles = r_list.json()["data"]["profiles"]
    assert all(not p["feishu_visible"] for p in profiles)

    # 新增一个带真实 Key 的 DeepSeek 渠道
    r_create = client.post(
        "/api/web/profiles",
        json={
            "name": "ds-main",
            "engine": "claude",
            "auth_mode": "api_key",
            "protocol": "anthropic",
            "base_url": "https://api.deepseek.com/anthropic",
            "api_key": "sk-real-deepseek-99887766",
            "model": "deepseek-chat",
            "use_proxy": False,
            "enabled": True,
            "description": "DeepSeek 主力",
        },
    )
    assert r_create.status_code == 200
    prof = r_create.json()["data"]["profile"]
    # 永不回显明文 Key
    assert "99887766" not in json.dumps(r_create.json())
    assert prof["masked_key"] == "sk-r...7766"
    assert prof["feishu_visible"] is True
    assert prof["test_badge"] == "⚠️ 待测通"

    # 编辑模型名时留空 api_key，应自动保留原 Key
    r_edit = client.put(
        "/api/web/profiles/ds-main",
        json={
            "name": "ds-main",
            "engine": "claude",
            "auth_mode": "api_key",
            "protocol": "anthropic",
            "base_url": "https://api.deepseek.com/anthropic",
            "api_key": "",
            "model": "deepseek-v4-pro",
            "use_proxy": False,
            "enabled": True,
            "description": "DeepSeek 强推理",
        },
    )
    assert r_edit.status_code == 200
    assert r_edit.json()["data"]["profile"]["masked_key"] == "sk-r...7766"
    assert r_edit.json()["data"]["profile"]["model"] == "deepseek-v4-pro"

    # Mock 探测连通成功
    async def _fake_probe(profile: Any, settings: Any, runner: Any, timeout: float = 20.0) -> ProbeResult:
        return ProbeResult(ok=True, ms=188, message="连通正常（deepseek-v4-pro）", http_status=200)

    monkeypatch.setattr("app.web.routes.probe_profile", _fake_probe)
    r_test = client.post("/api/web/profiles/ds-main/test")
    assert r_test.status_code == 200
    assert r_test.json()["data"]["result"]["ok"] is True

    # 设为当前激活并检查飞书 /ai 卡片只展示启用且有 Key 的渠道，并带 ✅ 徽章
    assert client.post("/api/web/profiles/ds-main/activate").status_code == 200

    agent_plugin = client.app.state.agent_plugin
    visible = agent_plugin.profiles.list_feishu_profiles()
    assert [p.name for p in visible] == ["ds-main"]
    assert visible[0].test_status_badge == "✅ 188ms"

    card = build_agent_status_card(
        active=visible[0],
        profiles=visible,
        binaries={"codex": True, "claude": True},
        session_info=None,
        config_path=str(cfg.agent_profiles_path),
        total_profiles_count=len(agent_plugin.profiles.list_profiles()),
    )
    card_str = json.dumps(card, ensure_ascii=False)
    assert "ds-main ✅" in card_str
    assert "gpt-relay" not in card_str
    assert "已自动隐藏" in card_str

    # 停用后从飞书可见列表消失
    assert client.post("/api/web/profiles/ds-main/toggle", json={"enabled": False}).status_code == 200
    assert agent_plugin.profiles.list_feishu_profiles() == []

    # 删除渠道
    assert client.delete("/api/web/profiles/ds-main").status_code == 200
    assert agent_plugin.profiles.get_profile("ds-main") is None
