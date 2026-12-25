from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from app.config import Settings
from app.core.models import CardActionEvent, IncomingMessage
from app.plugins.agent.plugin import AgentPlugin
from app.plugins.agent.profiles import AgentProfile, ProfileStore
from app.plugins.agent.runner import DualCLIRunner, _parse_claude_event, _parse_codex_event
from app.plugins.agent.safety import (
    NasActionProposal,
    execute_confirmed_action,
    extract_action_proposals,
    get_high_risk_warning,
    is_protected_target,
    validate_action,
)
from app.storage import HubStorage


class FakeFeishu:
    def __init__(self) -> None:
        self.texts: list[tuple[str, str, str]] = []
        self.cards: list[tuple[str, dict[str, Any], str]] = []
        self.updated: list[tuple[str, dict[str, Any]]] = []
        self._counter = 0

    async def send_text(
        self,
        chat_id: str,
        text: str,
        *,
        root_id: str = "",
        reply_to_message_id: str = "",
    ) -> str:
        self._counter += 1
        self.texts.append((chat_id, text, root_id))
        return f"om_text_{self._counter}"

    async def send_card(
        self,
        chat_id: str,
        card: dict[str, Any],
        *,
        root_id: str = "",
        reply_to_message_id: str = "",
    ) -> str:
        self._counter += 1
        self.cards.append((chat_id, card, root_id))
        return f"om_card_{self._counter}"

    async def update_card(self, message_id: str, card: dict[str, Any]) -> bool:
        self.updated.append((message_id, card))
        return True


def test_profile_store_template_and_switching(tmp_path: Path) -> None:
    storage = HubStorage(tmp_path / "hub.db")
    store = ProfileStore(tmp_path / "agent_profiles.json", storage)

    assert (tmp_path / "agent_profiles.json").is_file()
    profiles = store.list_profiles()
    names = {p.name for p in profiles}
    assert {"deepseek", "gpt-relay", "claude-relay", "chatgpt-account", "claude-account"} <= names

    ds = store.get_profile("deepseek")
    gpt = store.get_profile("gpt-relay")
    assert ds is not None and ds.engine == "claude" and ds.use_proxy is False and ds.is_ready is False
    assert gpt is not None and gpt.engine == "codex" and gpt.use_proxy is True

    switched = store.set_active_profile("gpt-relay")
    assert switched is not None and switched.name == "gpt-relay"
    assert store.get_active_profile() is not None
    assert store.get_active_profile().name == "gpt-relay"


def test_safety_extract_and_validate_plan_a(tmp_path: Path) -> None:
    docker_root = tmp_path / "docker"
    (docker_root / "media-stack").mkdir(parents=True)
    (docker_root / "media-stack" / "docker-compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (docker_root / "clash").mkdir(parents=True)
    (docker_root / "clash" / "docker-compose.yaml").write_text("services: {}\n", encoding="utf-8")

    raw_reply = (
        "检查完毕，`quark-auto-save` 有新镜像可用。\n\n"
        "```nas-action\n"
        '{"type": "compose_pull_up", "project": "media-stack", "service": "quark-auto-save", "summary": "拉取最新镜像并重建"}\n'
        "```"
    )
    cleaned, proposals = extract_action_proposals(raw_reply)
    assert "nas-action" not in cleaned
    assert len(proposals) == 1

    ok, preview, argv, cwd = validate_action(proposals[0], docker_root=docker_root)
    assert ok is True
    assert "docker compose pull quark-auto-save" in preview
    assert argv == ["__COMPOSE_PULL_UP__", "quark-auto-save"]
    assert cwd == (docker_root / "media-stack").resolve()

    # 核心网络底座：禁止 stop，但允许 restart 且带高危红色警告
    for svc in ("clash", "tailscale", "cloudflared", "mihomo"):
        assert is_protected_target(svc)
        ok_stop, err_stop, _, _ = validate_action(
            NasActionProposal(action_type="docker_stop", container=svc, summary="stop"),
            docker_root=docker_root,
        )
        assert ok_stop is False
        assert "安全拦截" in err_stop

        restart_prop = NasActionProposal(action_type="docker_restart", container=svc, summary="restart")
        ok_rst, preview_rst, argv_rst, _ = validate_action(restart_prop, docker_root=docker_root)
        assert ok_rst is True
        assert argv_rst == ["docker", "restart", svc]
        assert f"docker restart {svc}" in preview_rst
        assert "高危" in get_high_risk_warning(restart_prop)

    # 路径穿越必须拦截
    ok_t, _, _, _ = validate_action(
        NasActionProposal(action_type="compose_up", project="../etc", summary="bad"),
        docker_root=docker_root,
    )
    assert ok_t is False


def test_video_and_note_actions_and_nas_ops(tmp_path: Path) -> None:
    docker_root = tmp_path / "docker"
    docker_root.mkdir()
    video_root = tmp_path / "video"
    (video_root / "电视剧" / "旧剧").mkdir(parents=True)
    ep = video_root / "电视剧" / "旧剧" / "E01.mkv"
    ep.write_bytes(b"x" * 2048)
    note_root = tmp_path / "note"
    note_root.mkdir()

    # 1. nas-ops note-write / note-append / note-read / note-search 直写免确认
    nas_ops = Path(__file__).resolve().parent.parent / "scripts" / "nas-ops"
    env = {
        **os.environ,
        "AGENT_DOCKER_ROOT": str(docker_root),
        "AGENT_VIDEO_ROOT": str(video_root),
        "AGENT_NOTE_ROOT": str(note_root),
    }
    r1 = subprocess.run([sys.executable, str(nas_ops), "note-write", "inbox/todo.md", "买牛奶"], env=env, capture_output=True, text=True, check=True)
    assert "已写入" in r1.stdout
    r2 = subprocess.run([sys.executable, str(nas_ops), "note-append", "inbox/todo.md", "修电视"], env=env, capture_output=True, text=True, check=True)
    assert "已追加" in r2.stdout
    r3 = subprocess.run([sys.executable, str(nas_ops), "note-read", "inbox/todo.md"], env=env, capture_output=True, text=True, check=True)
    assert "买牛奶" in r3.stdout and "修电视" in r3.stdout
    r4 = subprocess.run([sys.executable, str(nas_ops), "video-du"], env=env, capture_output=True, text=True, check=True)
    assert "电视剧/旧剧" in r4.stdout

    # 2. video_move + video_trash + video_empty_trash 确认执行流
    async def _run_actions() -> None:
        mv_prop = NasActionProposal(
            action_type="video_move",
            src="电视剧/旧剧/E01.mkv",
            dst="电视剧/旧剧/S01E01.mkv",
            summary="重命名剧集",
        )
        ok_mv, out_mv = await execute_confirmed_action(
            mv_prop, docker_root=docker_root, video_root=video_root, note_root=note_root
        )
        assert ok_mv is True and "S01E01.mkv" in out_mv
        assert (video_root / "电视剧" / "旧剧" / "S01E01.mkv").is_file()

        # 路径越界必须拦截
        bad_prop = NasActionProposal(action_type="video_trash", paths=["../note/inbox/todo.md"], summary="bad")
        ok_bad, _, _, _ = validate_action(bad_prop, docker_root=docker_root, video_root=video_root)
        assert ok_bad is False

        # 正常移入回收站
        tr_prop = NasActionProposal(action_type="video_trash", paths=["电视剧/旧剧"], summary="清理旧剧")
        ok_tr, out_tr = await execute_confirmed_action(
            tr_prop, docker_root=docker_root, video_root=video_root, note_root=note_root
        )
        assert ok_tr is True and "回收站" in out_tr
        assert not (video_root / "电视剧" / "旧剧").exists()
        assert any((video_root / ".trash").iterdir())

        # 清空回收站（带高危警告）
        emp_prop = NasActionProposal(action_type="video_empty_trash", summary="清空回收站")
        assert "高危" in get_high_risk_warning(emp_prop)
        ok_emp, out_emp = await execute_confirmed_action(
            emp_prop, docker_root=docker_root, video_root=video_root, note_root=note_root
        )
        assert ok_emp is True and "永久清空" in out_emp
        assert not any((video_root / ".trash").iterdir())

    asyncio.run(_run_actions())


def test_runner_command_builders_and_proxy_isolation(tmp_path: Path) -> None:
    cfg = Settings(
        data_dir=str(tmp_path / "data"),
        agent_cli_dir=str(tmp_path / "cli"),
        agent_docker_root=str(tmp_path / "docker"),
        agent_proxy_url="http://192.168.31.24:7890",
    )
    runner = DualCLIRunner(cfg)

    # 1. DeepSeek via Claude (直连，不注入代理)
    ds = AgentProfile(
        name="deepseek",
        engine="claude",
        auth_mode="api_key",
        base_url="https://api.deepseek.com/anthropic",
        api_key="sk-ds-1234567890",
        model="deepseek-chat",
        use_proxy=False,
    )
    argv, env, stdin_text = runner._build_claude_command(
        ds, "查看容器", session_id="sess-1", workdir=tmp_path, system_prompt="SYS"
    )
    assert "--permission-mode" in argv and "dontAsk" in argv
    assert "--disallowedTools" in argv
    assert "--resume" in argv and "sess-1" in argv
    assert env["ANTHROPIC_BASE_URL"] == "https://api.deepseek.com/anthropic"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "sk-ds-1234567890"
    assert "HTTP_PROXY" not in env
    assert stdin_text == "查看容器"

    # 2. GPT relay via Codex (走代理 + 生成 responses config.toml)
    gpt = AgentProfile(
        name="gpt-relay",
        engine="codex",
        auth_mode="api_key",
        base_url="https://relay.example.com/v1",
        api_key="sk-gpt-1234567890",
        model="gpt-5.3-codex",
        use_proxy=True,
    )
    argv2, env2, stdin2 = runner._build_codex_command(
        gpt, "查内存", session_id="", workdir=tmp_path, system_prompt="SYS"
    )
    assert "-s" in argv2 and "read-only" in argv2
    assert env2["HTTP_PROXY"] == "http://192.168.31.24:7890"
    assert env2["NAS_HUB_CODEX_API_KEY"] == "sk-gpt-1234567890"
    toml_content = (Path(env2["CODEX_HOME"]) / "config.toml").read_text(encoding="utf-8")
    assert 'wire_api = "responses"' in toml_content
    assert 'sandbox_mode = "read-only"' in toml_content
    assert "查内存" in stdin2


def test_event_parsers() -> None:
    sid, stage, txt, err, is_cmd = _parse_codex_event({"type": "thread.started", "thread_id": "th_123"})
    assert sid == "th_123" and not is_cmd

    _, stage2, _, _, is_cmd2 = _parse_codex_event(
        {"type": "item.started", "item": {"type": "command_execution", "command": "nas-ops status"}}
    )
    assert is_cmd2 and "nas-ops status" in stage2

    _, _, reply, _, _ = _parse_codex_event(
        {"type": "item.completed", "item": {"type": "agent_message", "text": "一切正常"}}
    )
    assert reply == "一切正常"

    csid, _, creply, cerr, _, _ = _parse_claude_event(
        {"type": "result", "session_id": "cl_999", "is_error": False, "result": "容器都在线"}
    )
    assert csid == "cl_999" and creply == "容器都在线" and not cerr


def test_agent_plugin_end_to_end_with_mock_cli_and_confirmation(tmp_path: Path) -> None:
    async def _run() -> None:
        cli_bin = tmp_path / "cli" / "bin"
        cli_bin.mkdir(parents=True)
        docker_root = tmp_path / "docker"
        (docker_root / "media-stack").mkdir(parents=True)
        (docker_root / "media-stack" / "docker-compose.yaml").write_text("services: {}\n", encoding="utf-8")

        # 写一个伪造的 claude CLI，输出 stream-json 并带 nas-action 提案
        fake_claude = cli_bin / "claude"
        fake_claude.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "_ = sys.stdin.read()\n"
            "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'sess_mock_1', 'model': 'deepseek-chat'}), flush=True)\n"
            "reply = '发现 quark-auto-save 需要重启。\\n```nas-action\\n{\"type\": \"docker_restart\", \"container\": \"quark-auto-save\", \"summary\": \"重启 quark-auto-save\"}\\n```'\n"
            "print(json.dumps({'type': 'result', 'session_id': 'sess_mock_1', 'is_error': False, 'result': reply}), flush=True)\n",
            encoding="utf-8",
        )
        fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IEXEC)

        cfg = Settings(
            data_dir=str(tmp_path / "data"),
            agent_cli_dir=str(tmp_path / "cli"),
            agent_docker_root=str(docker_root),
        )
        storage = HubStorage(cfg.db_path)
        profiles_file = cfg.agent_profiles_path
        profiles_file.write_text(
            json.dumps(
                {
                    "default_profile": "deepseek",
                    "profiles": {
                        "deepseek": {
                            "engine": "claude",
                            "auth_mode": "api_key",
                            "base_url": "https://api.deepseek.com/anthropic",
                            "api_key": "sk-real-test-key-123456",
                            "model": "deepseek-chat",
                            "use_proxy": False,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        feishu = FakeFeishu()
        plugin = AgentPlugin(settings=cfg, storage=storage, feishu=feishu)

        # 在 media 频道下普通消息不应被 AgentPlugin 拦截
        media_msg = IncomingMessage("m1", "c1", "group", "ou_1", "庆余年", root_id="r_media")
        assert plugin.can_handle_message(media_msg, "media") is False

        # 显式 /ops 命令在任何频道都应被接管
        ops_msg = IncomingMessage("m2", "c1", "group", "ou_1", "/ops 重启 quark-auto-save", root_id="r_ops")
        assert plugin.can_handle_message(ops_msg, "media") is True
        handled = await plugin.handle_message(ops_msg, "media")
        assert handled is True

        # 等待后台 CLI 任务跑完
        if plugin._bg_tasks:
            await asyncio.gather(*list(plugin._bg_tasks))

        # 验证会话已持久化 + 卡片已原地更新且包含方案 A 确认按钮
        saved = storage.get_agent_session("c1::r_ops")
        assert saved is not None and saved["session_id"] == "sess_mock_1"
        assert len(feishu.updated) >= 1
        final_card = feishu.updated[-1][1]
        card_json = json.dumps(final_card, ensure_ascii=False)
        assert "agent_confirm_action" in card_json
        assert "docker restart quark-auto-save" in card_json

        # 提取 token 并测试点击「取消」
        token = ""
        for el in final_card["elements"]:
            if el.get("tag") == "column_set":
                for col in el["columns"]:
                    for b in col["elements"]:
                        if b.get("value", {}).get("action") == "agent_cancel_action":
                            token = b["value"]["token"]
        assert token

        cancel_res = await plugin.handle_card_action(
            CardActionEvent(
                action_id="a1",
                operator_open_id="ou_1",
                chat_id="c1",
                open_message_id="om_card_1",
                value={"action": "agent_cancel_action", "token": token},
                root_id="r_ops",
            )
        )
        assert "取消" in cancel_res.toast
        assert cancel_res.updated_card is not None

    asyncio.run(_run())
