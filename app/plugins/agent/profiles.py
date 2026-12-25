from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.storage import HubStorage

logger = logging.getLogger(__name__)

VALID_ENGINES = {"claude", "codex"}
VALID_AUTH_MODES = {"api_key", "oauth"}
VALID_EFFORTS = {"low", "medium", "high"}
PROFILE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,39}$")


def check_oauth_logged_in(engine: str, cli_path: Path | None) -> bool:
    """检查官方 OAuth 登录凭据是否实际存在于 cli 目录。"""
    if cli_path is None:
        return False
    eng = (engine or "").strip().lower()
    if eng == "codex":
        auth_file = cli_path / "codex_oauth" / "auth.json"
        return auth_file.is_file() and auth_file.stat().st_size > 10
    if eng == "claude":
        candidates = [
            cli_path / "claude_home" / ".claude" / ".credentials.json",
            cli_path / "claude_home" / ".claude" / "credentials.json",
        ]
        for cand in candidates:
            if cand.is_file() and cand.stat().st_size > 10:
                return True
        return False
    return False


@dataclass
class AgentProfile:
    """单个 AI 渠道配置，自动关联到对应 CLI 引擎（claude 或 codex）。"""

    name: str
    engine: str  # "claude" | "codex"
    auth_mode: str = "api_key"  # "api_key" | "oauth"
    protocol: str = ""  # "anthropic" | "openai_responses" | "oauth"
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    effort: str = "medium"
    use_proxy: bool = False
    description: str = ""
    enabled: bool = True
    last_test_ok: bool | None = None
    last_test_at: str = ""
    last_test_ms: int | None = None
    last_test_msg: str = ""

    @property
    def has_api_key(self) -> bool:
        raw = self.api_key.strip()
        return bool(raw and not raw.startswith("REPLACE_"))

    @property
    def is_ready(self) -> bool:
        if self.auth_mode == "oauth":
            return True
        return self.has_api_key

    def is_selectable_in_feishu(self, cli_path: Path | None = None) -> bool:
        """
        飞书 /ai 展示规则：
        - 必须已启用 (enabled=True)
        - api_key 模式：只要填了真实 Key 就出现
        - oauth 模式：需本机实际已登录（或曾测通）才出现
        """
        if not self.enabled:
            return False
        if self.auth_mode == "oauth":
            if self.last_test_ok is True:
                return True
            return check_oauth_logged_in(self.engine, cli_path)
        return self.has_api_key

    @property
    def test_status_badge(self) -> str:
        """测通状态徽章（供飞书 /ai 卡片展示）。"""
        if self.last_test_ok is True:
            if self.last_test_ms is not None:
                return f"✅ {self.last_test_ms}ms"
            return "✅"
        if self.last_test_ok is False:
            return "⚠️ 未通"
        return "⚠️ 待测通"

    @property
    def masked_key(self) -> str:
        raw = self.api_key.strip()
        if self.auth_mode == "oauth":
            return "官方账号登录 (OAuth)"
        if not raw or raw.startswith("REPLACE_"):
            return "未配置"
        if len(raw) <= 10:
            return "***"
        return f"{raw[:4]}...{raw[-4:]}"

    def to_public_dict(self, *, active_name: str = "", cli_path: Path | None = None) -> dict[str, Any]:
        """序列化给 Web 前端（永不回显明文 api_key）。"""
        oauth_logged_in = (
            check_oauth_logged_in(self.engine, cli_path) if self.auth_mode == "oauth" else False
        )
        return {
            "name": self.name,
            "engine": self.engine,
            "auth_mode": self.auth_mode,
            "protocol": self.protocol,
            "base_url": self.base_url,
            "masked_key": self.masked_key,
            "has_key": self.has_api_key if self.auth_mode == "api_key" else oauth_logged_in,
            "model": self.model,
            "effort": self.effort,
            "use_proxy": self.use_proxy,
            "description": self.description,
            "enabled": self.enabled,
            "is_active": self.name.lower() == active_name.lower(),
            "feishu_visible": self.is_selectable_in_feishu(cli_path),
            "last_test_ok": self.last_test_ok,
            "last_test_at": self.last_test_at,
            "last_test_ms": self.last_test_ms,
            "last_test_msg": self.last_test_msg,
            "test_badge": self.test_status_badge,
        }


def infer_engine(raw_engine: str, protocol: str) -> str:
    eng = (raw_engine or "").strip().lower()
    if eng in VALID_ENGINES:
        return eng
    proto = (protocol or "").strip().lower()
    if proto in {"openai", "responses", "openai_responses", "chatgpt"}:
        return "codex"
    return "claude"


PROFILE_PRESETS: list[dict[str, Any]] = [
    {
        "id": "deepseek-flash",
        "label": "DeepSeek 官方（快/省）",
        "name": "deepseek",
        "engine": "claude",
        "protocol": "anthropic",
        "auth_mode": "api_key",
        "base_url": "https://api.deepseek.com/anthropic",
        "model": "deepseek-chat",
        "effort": "medium",
        "use_proxy": False,
        "description": "DeepSeek 官方直连（走 Claude Code）",
    },
    {
        "id": "deepseek-pro",
        "label": "DeepSeek 强推理（v4-pro）",
        "name": "deepseek-pro",
        "engine": "claude",
        "protocol": "anthropic",
        "auth_mode": "api_key",
        "base_url": "https://api.deepseek.com/anthropic",
        "model": "deepseek-v4-pro",
        "effort": "high",
        "use_proxy": False,
        "description": "DeepSeek 强推理模型（走 Claude Code）",
    },
    {
        "id": "gpt-relay",
        "label": "GPT Responses 中转站",
        "name": "gpt-relay",
        "engine": "codex",
        "protocol": "openai_responses",
        "auth_mode": "api_key",
        "base_url": "https://your-relay.example.com/v1",
        "model": "gpt-5.3-codex",
        "effort": "medium",
        "use_proxy": True,
        "description": "GPT Responses 中转站（走 Codex CLI）",
    },
    {
        "id": "claude-relay",
        "label": "Claude 中转站",
        "name": "claude-relay",
        "engine": "claude",
        "protocol": "anthropic",
        "auth_mode": "api_key",
        "base_url": "https://your-anthropic-relay.example.com",
        "model": "claude-sonnet-4-6",
        "effort": "medium",
        "use_proxy": True,
        "description": "Claude 中转站（走 Claude Code）",
    },
    {
        "id": "chatgpt-account",
        "label": "ChatGPT 官方账号 (OAuth)",
        "name": "chatgpt-account",
        "engine": "codex",
        "protocol": "oauth",
        "auth_mode": "oauth",
        "base_url": "",
        "model": "",
        "effort": "medium",
        "use_proxy": True,
        "description": "ChatGPT 官方账号直连（需在 NAS 执行 codex login）",
    },
    {
        "id": "claude-account",
        "label": "Claude 官方账号 (OAuth)",
        "name": "claude-account",
        "engine": "claude",
        "protocol": "oauth",
        "auth_mode": "oauth",
        "base_url": "",
        "model": "",
        "effort": "medium",
        "use_proxy": True,
        "description": "Claude 官方账号直连（需在 NAS 执行 claude login）",
    },
]


DEFAULT_TEMPLATE: dict[str, Any] = {
    "default_profile": "deepseek",
    "profiles": {
        "deepseek": {
            "engine": "claude",
            "protocol": "anthropic",
            "auth_mode": "api_key",
            "base_url": "https://api.deepseek.com/anthropic",
            "api_key": "REPLACE_WITH_DEEPSEEK_API_KEY",
            "model": "deepseek-chat",
            "effort": "medium",
            "use_proxy": False,
            "enabled": True,
            "description": "DeepSeek 官方直连（走 Claude Code）",
        },
        "gpt-relay": {
            "engine": "codex",
            "protocol": "openai_responses",
            "auth_mode": "api_key",
            "base_url": "https://your-relay.example.com/v1",
            "api_key": "REPLACE_WITH_RELAY_API_KEY",
            "model": "gpt-5.3-codex",
            "effort": "medium",
            "use_proxy": True,
            "enabled": True,
            "description": "GPT Responses 中转站（走 Codex CLI）",
        },
        "claude-relay": {
            "engine": "claude",
            "protocol": "anthropic",
            "auth_mode": "api_key",
            "base_url": "https://your-anthropic-relay.example.com",
            "api_key": "REPLACE_WITH_CLAUDE_RELAY_KEY",
            "model": "claude-sonnet-4-6",
            "effort": "medium",
            "use_proxy": True,
            "enabled": True,
            "description": "Claude 中转站（走 Claude Code）",
        },
        "chatgpt-account": {
            "engine": "codex",
            "protocol": "oauth",
            "auth_mode": "oauth",
            "model": "",
            "effort": "medium",
            "use_proxy": True,
            "enabled": False,
            "description": "ChatGPT 官方账号直连（需在 NAS 执行 codex login）",
        },
        "claude-account": {
            "engine": "claude",
            "protocol": "oauth",
            "auth_mode": "oauth",
            "model": "",
            "effort": "medium",
            "use_proxy": True,
            "enabled": False,
            "description": "Claude 官方账号直连（需在 NAS 执行 claude login）",
        },
    },
}


class ProfileStore:
    """管理 data/agent_profiles.json 并通过 SQLite 持久化当前激活渠道。"""

    KV_ACTIVE_PROFILE = "agent.active_profile"

    def __init__(
        self,
        profiles_path: Path,
        storage: HubStorage,
        *,
        default_profile_override: str = "",
        cli_path: Path | None = None,
    ) -> None:
        self.profiles_path = profiles_path
        self.storage = storage
        self.default_profile_override = default_profile_override.strip()
        self.cli_path = cli_path
        self._ensure_template()

    def _ensure_template(self) -> None:
        if self.profiles_path.exists():
            return
        try:
            self._save_raw(DEFAULT_TEMPLATE)
            logger.info("已生成默认 Agent 渠道配置模板: %s", self.profiles_path)
        except Exception as exc:
            logger.warning("写入默认 agent_profiles.json 失败: %s", exc)

    def _load_raw(self) -> dict[str, Any]:
        if not self.profiles_path.exists():
            return json.loads(json.dumps(DEFAULT_TEMPLATE))
        try:
            data = json.loads(self.profiles_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if not isinstance(data.get("profiles"), dict):
                    data["profiles"] = {}
                return data
        except Exception as exc:
            logger.error("解析 %s 失败: %s", self.profiles_path, exc)
        return json.loads(json.dumps(DEFAULT_TEMPLATE))

    def _save_raw(self, data: dict[str, Any]) -> None:
        self.profiles_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.profiles_path.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, self.profiles_path)

    def list_profiles(self) -> list[AgentProfile]:
        raw = self._load_raw()
        items = raw.get("profiles")
        if not isinstance(items, dict):
            return []
        result: list[AgentProfile] = []
        for name, cfg in items.items():
            if not isinstance(cfg, dict):
                continue
            protocol = str(cfg.get("protocol") or "").strip()
            engine = infer_engine(str(cfg.get("engine") or ""), protocol)
            auth_mode = str(cfg.get("auth_mode") or "api_key").strip().lower()
            if auth_mode not in VALID_AUTH_MODES:
                auth_mode = "api_key"
            raw_test_ok = cfg.get("last_test_ok")
            last_test_ok = raw_test_ok if isinstance(raw_test_ok, bool) else None
            raw_test_ms = cfg.get("last_test_ms")
            last_test_ms = int(raw_test_ms) if isinstance(raw_test_ms, (int, float)) else None
            result.append(
                AgentProfile(
                    name=str(name).strip(),
                    engine=engine,
                    auth_mode=auth_mode,
                    protocol=protocol or ("openai_responses" if engine == "codex" else "anthropic"),
                    base_url=str(cfg.get("base_url") or "").strip(),
                    api_key=str(cfg.get("api_key") or "").strip(),
                    model=str(cfg.get("model") or "").strip(),
                    effort=str(cfg.get("effort") or "medium").strip().lower() or "medium",
                    use_proxy=bool(cfg.get("use_proxy", False)),
                    description=str(cfg.get("description") or "").strip(),
                    enabled=bool(cfg.get("enabled", True)),
                    last_test_ok=last_test_ok,
                    last_test_at=str(cfg.get("last_test_at") or "").strip(),
                    last_test_ms=last_test_ms,
                    last_test_msg=str(cfg.get("last_test_msg") or "").strip(),
                )
            )
        return result

    def list_feishu_profiles(self) -> list[AgentProfile]:
        """仅返回飞书 /ai 可选的渠道（已启用且已填真实 Key 或已登录 OAuth）。"""
        return [p for p in self.list_profiles() if p.is_selectable_in_feishu(self.cli_path)]

    def get_profile(self, name: str) -> AgentProfile | None:
        target = (name or "").strip().lower()
        for prof in self.list_profiles():
            if prof.name.lower() == target:
                return prof
        return None

    def get_active_profile(self) -> AgentProfile | None:
        profiles = self.list_profiles()
        if not profiles:
            return None
        by_name = {p.name.lower(): p for p in profiles}
        selectable = [p for p in profiles if p.is_selectable_in_feishu(self.cli_path)]

        # 1. SQLite 中用户切换的渠道优先（若仍存在且已启用）
        saved = self.storage.get_kv(self.KV_ACTIVE_PROFILE, "").strip().lower()
        if saved and saved in by_name and by_name[saved].enabled:
            return by_name[saved]

        # 2. 环境变量覆盖
        if self.default_profile_override and self.default_profile_override.lower() in by_name:
            cand = by_name[self.default_profile_override.lower()]
            if cand.enabled:
                return cand

        # 3. 优先挑第一个飞书可选（已启用 + 有 Key）的渠道；若 default_profile 也在其中则优先
        raw_default = str(self._load_raw().get("default_profile") or "").strip().lower()
        if raw_default and raw_default in by_name:
            cand = by_name[raw_default]
            if cand.is_selectable_in_feishu(self.cli_path):
                return cand
        if selectable:
            return selectable[0]

        # 4. 兜底回退（兼容全新初始化还未填 Key 的场景）
        if raw_default and raw_default in by_name:
            return by_name[raw_default]
        return profiles[0]

    def set_active_profile(self, name: str) -> AgentProfile | None:
        prof = self.get_profile(name)
        if not prof:
            return None
        self.storage.set_kv(self.KV_ACTIVE_PROFILE, prof.name)
        return prof

    def find_profile_for_engine(self, engine: str) -> AgentProfile | None:
        eng = (engine or "").strip().lower()
        if eng not in VALID_ENGINES:
            return None
        candidates = [p for p in self.list_profiles() if p.engine == eng and p.enabled]
        if not candidates:
            return None
        for prof in candidates:
            if prof.is_selectable_in_feishu(self.cli_path):
                return prof
        return candidates[0]

    def upsert_profile(
        self,
        name: str,
        payload: dict[str, Any],
        *,
        keep_existing_key_if_blank: bool = True,
    ) -> AgentProfile:
        clean_name = (name or "").strip()
        if not PROFILE_NAME_RE.match(clean_name):
            raise ValueError("渠道名称仅支持字母、数字、点、横杠和下划线，且不超过 40 个字符")

        raw = self._load_raw()
        profiles_map: dict[str, Any] = raw.setdefault("profiles", {})
        # 大小写不敏感匹配已有 key
        existing_key = next((k for k in profiles_map if k.lower() == clean_name.lower()), None)
        old_cfg = dict(profiles_map.get(existing_key, {})) if existing_key else {}

        auth_mode = str(payload.get("auth_mode") or old_cfg.get("auth_mode") or "api_key").strip().lower()
        if auth_mode not in VALID_AUTH_MODES:
            auth_mode = "api_key"

        protocol = str(payload.get("protocol") or old_cfg.get("protocol") or "").strip()
        engine = infer_engine(str(payload.get("engine") or old_cfg.get("engine") or ""), protocol)
        if not protocol:
            protocol = "oauth" if auth_mode == "oauth" else ("openai_responses" if engine == "codex" else "anthropic")

        effort = str(payload.get("effort") or old_cfg.get("effort") or "medium").strip().lower()
        if effort not in VALID_EFFORTS:
            effort = "medium"

        new_api_key = str(payload.get("api_key") or "").strip()
        if auth_mode == "oauth":
            final_api_key = ""
        elif new_api_key:
            final_api_key = new_api_key
        elif keep_existing_key_if_blank and existing_key:
            final_api_key = str(old_cfg.get("api_key") or "").strip()
        else:
            final_api_key = ""

        base_url = str(
            payload.get("base_url") if "base_url" in payload else old_cfg.get("base_url", "")
        ).strip()
        model = str(
            payload.get("model") if "model" in payload else old_cfg.get("model", "")
        ).strip()
        use_proxy = bool(
            payload.get("use_proxy") if "use_proxy" in payload else old_cfg.get("use_proxy", False)
        )
        description = str(
            payload.get("description") if "description" in payload else old_cfg.get("description", "")
        ).strip()
        enabled = bool(
            payload.get("enabled") if "enabled" in payload else old_cfg.get("enabled", True)
        )

        # 若核心连接参数变化，清空上次测通结果提示重新测通
        conn_changed = (
            existing_key is None
            or old_cfg.get("engine") != engine
            or old_cfg.get("auth_mode") != auth_mode
            or old_cfg.get("base_url", "") != base_url
            or old_cfg.get("model", "") != model
            or bool(old_cfg.get("use_proxy", False)) != use_proxy
            or (auth_mode == "api_key" and old_cfg.get("api_key", "") != final_api_key)
        )

        entry: dict[str, Any] = {
            "engine": engine,
            "protocol": protocol,
            "auth_mode": auth_mode,
            "base_url": base_url,
            "api_key": final_api_key,
            "model": model,
            "effort": effort,
            "use_proxy": use_proxy,
            "enabled": enabled,
            "description": description,
        }
        if not conn_changed:
            for k in ("last_test_ok", "last_test_at", "last_test_ms", "last_test_msg"):
                if k in old_cfg:
                    entry[k] = old_cfg[k]

        if existing_key and existing_key != clean_name:
            profiles_map.pop(existing_key, None)
        profiles_map[clean_name] = entry
        if not raw.get("default_profile"):
            raw["default_profile"] = clean_name
        self._save_raw(raw)

        prof = self.get_profile(clean_name)
        assert prof is not None
        return prof

    def delete_profile(self, name: str) -> bool:
        target = (name or "").strip().lower()
        raw = self._load_raw()
        profiles_map: dict[str, Any] = raw.get("profiles", {})
        found = next((k for k in profiles_map if k.lower() == target), None)
        if not found:
            return False
        profiles_map.pop(found, None)
        if str(raw.get("default_profile") or "").lower() == target:
            raw["default_profile"] = next(iter(profiles_map.keys()), "")
        self._save_raw(raw)
        if self.storage.get_kv(self.KV_ACTIVE_PROFILE, "").strip().lower() == target:
            self.storage.set_kv(self.KV_ACTIVE_PROFILE, "")
        return True

    def set_enabled(self, name: str, enabled: bool) -> AgentProfile | None:
        target = (name or "").strip().lower()
        raw = self._load_raw()
        profiles_map: dict[str, Any] = raw.get("profiles", {})
        found = next((k for k in profiles_map if k.lower() == target), None)
        if not found or not isinstance(profiles_map[found], dict):
            return None
        profiles_map[found]["enabled"] = bool(enabled)
        self._save_raw(raw)
        return self.get_profile(found)

    def record_test_result(
        self,
        name: str,
        *,
        ok: bool,
        ms: int,
        message: str,
        tested_at: str = "",
    ) -> AgentProfile | None:
        target = (name or "").strip().lower()
        raw = self._load_raw()
        profiles_map: dict[str, Any] = raw.get("profiles", {})
        found = next((k for k in profiles_map if k.lower() == target), None)
        if not found or not isinstance(profiles_map[found], dict):
            return None
        ts = tested_at or datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        profiles_map[found]["last_test_ok"] = bool(ok)
        profiles_map[found]["last_test_at"] = ts
        profiles_map[found]["last_test_ms"] = max(0, int(ms))
        profiles_map[found]["last_test_msg"] = (message or "")[:200]
        self._save_raw(raw)
        return self.get_profile(found)
