from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import sqlite3
import tarfile
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from app.config import Settings
from app.core.feishu import FeishuGateway
from app.core.nas_tools import (
    append_note_daily,
    collect_media_summary,
    fmt_size,
    list_video_trash,
    mask_secrets,
    safe_chown_path,
    scan_video_du,
)
from app.core.models import CardActionEvent, CardActionResult
from app.storage import HubStorage

logger = logging.getLogger(__name__)

SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def is_protected_target(target: str, protected_set: set[str]) -> bool:
    low = (target or "").strip().lower()
    if not low:
        return False
    return any(p in low for p in protected_set)

OPS_CARD_ACTIONS = {"ops_restart_container", "ops_empty_trash"}

CONFIG_KV_KEY = "ops_monitor_config"
ALERT_STATE_KV_KEY = "ops_alert_state"

BACKUP_SKIP_DIRS = {
    ".git",
    ".trash",
    ".build_tmp",
    "_build_tmp",
    "node_modules",
    "__pycache__",
    ".venv",
    "cache",
    "logs",
    "log",
    "tmp",
    "cli",
    "data",
}
BACKUP_CONFIG_NAMES = {
    "docker-compose.yaml",
    "docker-compose.yml",
    "compose.yaml",
    "compose.yml",
    ".env",
    "config.yaml",
    "config.yml",
    "settings.json",
}


def _fmt_uptime(seconds: int) -> str:
    days, rem = divmod(max(0, int(seconds)), 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f"{days}天 {hours}小时"
    if hours > 0:
        return f"{hours}小时 {mins}分"
    return f"{mins}分钟"


async def _default_docker_ps() -> list[dict[str, str]]:
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            "ps",
            "-a",
            "--format",
            "{{.Names}}\t{{.State}}\t{{.Status}}\t{{.Image}}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        if proc.returncode != 0:
            return []
        rows: list[dict[str, str]] = []
        for line in stdout.decode("utf-8", errors="replace").splitlines():
            parts = line.split("\t")
            if len(parts) >= 4:
                rows.append({
                    "name": parts[0].strip(),
                    "state": parts[1].strip().lower(),
                    "status": parts[2].strip(),
                    "image": parts[3].strip(),
                })
        return rows
    except Exception as exc:
        logger.debug("采集 docker ps 失败: %s", exc)
        return []


async def _default_docker_logs(name: str, lines: int = 12) -> str:
    if not SAFE_NAME_RE.match(name):
        return ""
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            "logs",
            "--tail",
            str(lines),
            name,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=4.0)
        return mask_secrets((stdout or b"").decode("utf-8", errors="replace").strip())[-900:]
    except Exception:
        return ""


async def _default_docker_restart(name: str) -> tuple[bool, str]:
    if not SAFE_NAME_RE.match(name):
        return False, f"非法容器名：{name}"
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            "restart",
            name,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=45.0)
        out = (stdout or b"").decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            return False, out or f"exit {proc.returncode}"
        return True, out or f"已重启 {name}"
    except Exception as exc:
        return False, str(exc)


class OpsMonitor:
    """
    NAS 主动运维巡检、每日简报与跨盘备份中心：
    - 容器异常实时告警（带一键重启飞书卡片）+ 恢复通知；
    - 磁盘水位 & /video/.trash 回收站超期提醒；
    - 每日精简简报（飞书卡片 + 可选自动写入 Obsidian 日记）；
    - 定时跨盘备份配置与笔记至 Volume 2（/backup/nas-hub）。
    """

    def __init__(
        self,
        settings: Settings,
        storage: HubStorage,
        feishu: FeishuGateway,
        *,
        media_plugin: Any = None,
        docker_ps_fn: Callable[[], Any] | None = None,
        docker_logs_fn: Callable[[str, int], Any] | None = None,
        docker_restart_fn: Callable[[str], Any] | None = None,
        on_config_updated: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.feishu = feishu
        self.media_plugin = media_plugin
        self._docker_ps = docker_ps_fn or _default_docker_ps
        self._docker_logs = docker_logs_fn or _default_docker_logs
        self._docker_restart = docker_restart_fn or _default_docker_restart
        self._on_config_updated = on_config_updated
        self._lock = asyncio.Lock()

    # ==================== 配置与推送目标 ====================

    def default_config(self) -> dict[str, Any]:
        s = self.settings
        return {
            "alerts_enabled": bool(s.ops_alerts_enabled),
            "check_interval_minutes": max(1, min(int(s.ops_check_interval_minutes), 60)),
            "disk_warn_percent": max(50, min(int(s.ops_disk_warn_percent), 98)),
            "disk_crit_percent": max(60, min(int(s.ops_disk_crit_percent), 99)),
            "trash_remind_days": max(1, min(int(s.ops_trash_remind_days), 90)),
            "daily_brief_enabled": bool(s.ops_daily_brief_enabled),
            "daily_brief_hour": max(0, min(int(s.ops_daily_brief_hour), 23)),
            "daily_brief_minute": max(0, min(int(s.ops_daily_brief_minute), 59)),
            "daily_brief_write_note": bool(s.ops_daily_brief_write_note),
            "backup_enabled": bool(s.ops_backup_enabled),
            "backup_hour": max(0, min(int(s.ops_backup_hour), 23)),
            "backup_minute": max(0, min(int(s.ops_backup_minute), 59)),
            "backup_keep_days": max(3, min(int(s.ops_backup_keep_days), 90)),
            "notify_chat_id": s.ops_notify_chat_id.strip(),
            "notify_root_id": "",
        }

    def get_config(self) -> dict[str, Any]:
        base = self.default_config()
        saved = self.storage.get_json_kv(CONFIG_KV_KEY, {})
        if isinstance(saved, dict):
            for k in base:
                if k in saved and saved[k] is not None:
                    base[k] = saved[k]
        # 边界保护
        base["check_interval_minutes"] = max(1, min(int(base["check_interval_minutes"]), 60))
        base["disk_warn_percent"] = max(50, min(int(base["disk_warn_percent"]), 98))
        base["disk_crit_percent"] = max(base["disk_warn_percent"], min(int(base["disk_crit_percent"]), 99))
        base["trash_remind_days"] = max(1, min(int(base["trash_remind_days"]), 90))
        base["daily_brief_hour"] = max(0, min(int(base["daily_brief_hour"]), 23))
        base["daily_brief_minute"] = max(0, min(int(base["daily_brief_minute"]), 59))
        base["backup_hour"] = max(0, min(int(base["backup_hour"]), 23))
        base["backup_minute"] = max(0, min(int(base["backup_minute"]), 59))
        base["backup_keep_days"] = max(3, min(int(base["backup_keep_days"]), 90))
        return base

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        cfg = self.get_config()
        for k, v in (patch or {}).items():
            if k in cfg and v is not None:
                cfg[k] = v
        self.storage.set_json_kv(CONFIG_KV_KEY, cfg)
        final = self.get_config()
        if self._on_config_updated:
            try:
                self._on_config_updated(final)
            except Exception as exc:
                logger.warning("刷新调度器任务失败: %s", exc)
        return final

    def resolve_targets(self) -> list[tuple[str, str]]:
        """解析运维推送目标：显式配置 > /bind ops > /bind agent > 已绑定群 chat_id > 默认影视群。"""
        cfg = self.get_config()
        explicit_chat = str(cfg.get("notify_chat_id") or "").strip()
        explicit_root = str(cfg.get("notify_root_id") or "").strip()
        if explicit_chat:
            return [(explicit_chat, explicit_root)]

        for ch in ("ops", "agent"):
            bindings = self.storage.get_targets_for_channel(ch)
            if bindings:
                return [(b.chat_id, b.root_id) for b in bindings]

        # 回退到已绑定的任意飞书群（不写入影视话题 root_id，直接发到主群或该群）
        media_bindings = self.storage.get_targets_for_channel("media")
        if media_bindings:
            seen: set[str] = set()
            targets: list[tuple[str, str]] = []
            for b in media_bindings:
                if b.chat_id not in seen:
                    seen.add(b.chat_id)
                    targets.append((b.chat_id, ""))
            return targets

        if self.settings.feishu_default_media_chat_id.strip():
            return [(self.settings.feishu_default_media_chat_id.strip(), "")]
        return []

    async def _send_card_to_targets(self, card: dict[str, Any]) -> int:
        targets = self.resolve_targets()
        if not targets:
            return 0
        sent = 0
        for chat_id, root_id in targets:
            msg_id = await self.feishu.send_card(chat_id=chat_id, card=card, root_id=root_id)
            if msg_id is not None or not self.feishu.is_configured:
                sent += 1
        return sent

    # ==================== 1. 容器异常巡检 + 一键重启卡片 ====================

    @staticmethod
    def _is_container_abnormal(c: dict[str, str]) -> tuple[bool, str]:
        state = str(c.get("state") or "").lower()
        status = str(c.get("status") or "")
        low_status = status.lower()
        if "unhealthy" in low_status:
            return True, "unhealthy"
        if state in {"restarting", "dead"}:
            return True, state
        if state == "exited":
            # 非 0 退出码，或核心容器意外停止均告警
            return True, "exited"
        return False, "healthy"

    def _build_container_alert_card(
        self,
        *,
        container: str,
        reason: str,
        status_text: str,
        logs_snippet: str,
        token: str,
        protected: bool,
    ) -> dict[str, Any]:
        badge = "🚨 核心网络容器异常" if protected else "⚠️ 容器运行异常告警"
        elements: list[dict[str, Any]] = [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": (
                        f"**容器**：`{container}`\n"
                        f"**异常类型**：`{reason}`\n"
                        f"**当前状态**：{status_text or '未知'}\n"
                        f"**检测时间**：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                    ),
                },
            }
        ]
        if logs_snippet:
            elements.append({
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": f"**最近日志摘录**：\n```text\n{logs_snippet[-650:]}\n```",
                },
            })
        elements.append({"tag": "hr"})
        elements.append({
            "tag": "action",
            "actions": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": f"🔄 一键重启 {container}"},
                    "type": "danger" if protected else "primary",
                    "value": {
                        "action": "ops_restart_container",
                        "token": token,
                        "container": container,
                    },
                }
            ],
        })
        elements.append({
            "tag": "note",
            "elements": [
                {
                    "tag": "plain_text",
                    "content": "nas-hub 主动巡检 · 恢复后将自动发送绿色恢复通知",
                }
            ],
        })
        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": "red" if protected or reason in {"dead", "exited"} else "orange",
                "title": {"tag": "plain_text", "content": f"{badge}：{container}"},
            },
            "elements": elements,
        }

    def _build_container_recovered_card(self, container: str, status_text: str) -> dict[str, Any]:
        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": "green",
                "title": {"tag": "plain_text", "content": f"✅ 容器已恢复正常：{container}"},
            },
            "elements": [
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": (
                            f"**容器**：`{container}`\n"
                            f"**当前状态**：{status_text or 'running'}\n"
                            f"**恢复时间**：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                        ),
                    },
                }
            ],
        }

    async def check_containers_once(self, *, force_notify: bool = False) -> dict[str, Any]:
        cfg = self.get_config()
        if not cfg["alerts_enabled"] and not force_notify:
            return {"skipped": True, "reason": "alerts_disabled"}

        containers = await self._docker_ps()
        if not containers:
            return {"checked": 0, "abnormal": [], "alerts_sent": 0, "recoveries_sent": 0}

        state_bag = self.storage.get_json_kv(ALERT_STATE_KV_KEY, {})
        if not isinstance(state_bag, dict):
            state_bag = {}
        active_alerts: dict[str, dict[str, Any]] = dict(state_bag.get("containers") or {})

        now = time.time()
        cooldown = 1800.0  # 同异常 30 分钟内不重复刷屏
        abnormal_names: list[str] = []
        alerts_sent = 0
        recoveries_sent = 0
        seen_names: set[str] = set()

        for c in containers:
            name = c["name"]
            seen_names.add(name)
            is_bad, reason = self._is_container_abnormal(c)
            if is_bad:
                abnormal_names.append(name)
                prev = active_alerts.get(name)
                should_send = (
                    force_notify
                    or prev is None
                    or prev.get("reason") != reason
                    or (now - float(prev.get("last_sent") or 0.0)) >= cooldown
                )
                if should_send:
                    logs_snip = await self._docker_logs(name, 12)
                    token = self.storage.create_session(
                        "ops",
                        {"action": "ops_restart_container", "container": name},
                        ttl_seconds=7200,
                    )
                    card = self._build_container_alert_card(
                        container=name,
                        reason=reason,
                        status_text=c.get("status", ""),
                        logs_snippet=logs_snip,
                        token=token,
                        protected=is_protected_target(name, self.settings.protected_service_set),
                    )
                    sent = await self._send_card_to_targets(card)
                    alerts_sent += sent
                    active_alerts[name] = {
                        "reason": reason,
                        "status": c.get("status", ""),
                        "last_sent": now,
                    }
                    self.storage.add_audit_log(
                        source="watchdog",
                        action="container_alert",
                        target=name,
                        status="warn",
                        summary=f"检测到异常({reason}): {c.get('status', '')}，推送 {sent} 个目标",
                    )
            else:
                if name in active_alerts:
                    active_alerts.pop(name, None)
                    card = self._build_container_recovered_card(name, c.get("status", ""))
                    sent = await self._send_card_to_targets(card)
                    recoveries_sent += sent
                    self.storage.add_audit_log(
                        source="watchdog",
                        action="container_recovered",
                        target=name,
                        status="ok",
                        summary=f"容器已恢复正常: {c.get('status', '')}",
                    )

        # 清理已删除的容器历史记录
        for stale in list(active_alerts.keys()):
            if stale not in seen_names:
                active_alerts.pop(stale, None)

        state_bag["containers"] = active_alerts
        self.storage.set_json_kv(ALERT_STATE_KV_KEY, state_bag)
        return {
            "checked": len(containers),
            "abnormal": abnormal_names,
            "alerts_sent": alerts_sent,
            "recoveries_sent": recoveries_sent,
        }

    # ==================== 2. 磁盘水位与回收站超期巡检 ====================

    async def check_storage_once(self, *, force_notify: bool = False) -> dict[str, Any]:
        cfg = self.get_config()
        if not cfg["alerts_enabled"] and not force_notify:
            return {"skipped": True, "reason": "alerts_disabled"}

        video_root = Path(self.settings.agent_video_root)
        docker_root = Path(self.settings.agent_docker_root)
        state_bag = self.storage.get_json_kv(ALERT_STATE_KV_KEY, {})
        if not isinstance(state_bag, dict):
            state_bag = {}

        now = time.time()
        last_storage_alert = float(state_bag.get("last_storage_alert") or 0.0)
        warnings: list[str] = []
        severity = "orange"

        video_pct = 0.0
        video_free_str = "-"
        if video_root.is_dir():
            du = shutil.disk_usage(video_root)
            video_pct = round((du.used / du.total) * 100.0, 1) if du.total > 0 else 0.0
            video_free_str = fmt_size(du.free)
            if video_pct >= cfg["disk_crit_percent"]:
                severity = "red"
                warnings.append(f"🚨 影视盘 Volume 2 使用率已达 **{video_pct}%**（剩余仅 {video_free_str}，超过严重阈值 {cfg['disk_crit_percent']}%）")
            elif video_pct >= cfg["disk_warn_percent"]:
                warnings.append(f"⚠️ 影视盘 Volume 2 使用率已达 **{video_pct}%**（剩余 {video_free_str}，超过告警阈值 {cfg['disk_warn_percent']}%）")

        if docker_root.is_dir():
            du1 = shutil.disk_usage(docker_root)
            v1_pct = round((du1.used / du1.total) * 100.0, 1) if du1.total > 0 else 0.0
            if v1_pct >= max(85, cfg["disk_warn_percent"]):
                warnings.append(f"⚠️ 系统数据盘 Volume 1 使用率达 **{v1_pct}%**（剩余 {fmt_size(du1.free)}）")

        trash_info = list_video_trash(video_root) if video_root.is_dir() else {"items": [], "total_bytes": 0, "total_str": "0 B", "oldest_days": 0.0}
        trash_remind = (
            trash_info["items"]
            and (trash_info["oldest_days"] >= cfg["trash_remind_days"] or trash_info["total_bytes"] >= 10 * 1024**3)
        )
        if trash_remind:
            warnings.append(
                f"🗑️ `/video/.trash` 回收站共有 **{len(trash_info['items'])} 项**（合计 **{trash_info['total_str']}**，最长已存放 **{trash_info['oldest_days']} 天**），可清空释放空间。"
            )

        if not warnings:
            return {
                "video_percent": video_pct,
                "trash_bytes": trash_info["total_bytes"],
                "warnings": [],
                "sent": 0,
            }

        # 24 小时防刷屏
        if not force_notify and (now - last_storage_alert) < 86400.0:
            return {
                "video_percent": video_pct,
                "trash_bytes": trash_info["total_bytes"],
                "warnings": warnings,
                "sent": 0,
                "suppressed": True,
            }

        top_dirs = scan_video_du(video_root, limit=6) if video_root.is_dir() else []
        top_lines = "\n".join(f"• `{d['path']}` — **{d['size_str']}**" for d in top_dirs if d["size_bytes"] > 0)

        elements: list[dict[str, Any]] = [
            {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(warnings)}}
        ]
        if top_lines:
            elements.append({
                "tag": "div",
                "text": {"tag": "lark_md", "content": f"**影视盘空间占用 Top**：\n{top_lines}"},
            })

        if trash_info["items"]:
            token = self.storage.create_session(
                "ops",
                {"action": "ops_empty_trash"},
                ttl_seconds=7200,
            )
            elements.append({"tag": "hr"})
            elements.append({
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": f"🗑️ 清空回收站（释放 {trash_info['total_str']}）"},
                        "type": "danger",
                        "value": {"action": "ops_empty_trash", "token": token},
                    }
                ],
            })

        card = {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": severity,
                "title": {"tag": "plain_text", "content": "💾 NAS 存储水位与回收站提醒"},
            },
            "elements": elements,
        }
        sent = await self._send_card_to_targets(card)
        if sent > 0:
            state_bag["last_storage_alert"] = now
            self.storage.set_json_kv(ALERT_STATE_KV_KEY, state_bag)
            self.storage.add_audit_log(
                source="watchdog",
                action="storage_alert",
                target="volume2",
                status="warn",
                summary="; ".join(w.replace("**", "") for w in warnings)[:300],
            )
        return {
            "video_percent": video_pct,
            "trash_bytes": trash_info["total_bytes"],
            "warnings": warnings,
            "sent": sent,
        }

    # ==================== 3. 每日精简简报（飞书 + 可选 Obsidian 日记） ====================

    async def run_daily_brief(self, *, manual: bool = False) -> dict[str, Any]:
        cfg = self.get_config()
        if not cfg["daily_brief_enabled"] and not manual:
            return {"skipped": True, "reason": "daily_brief_disabled"}

        containers = await self._docker_ps()
        running_cnt = sum(1 for c in containers if c.get("state") == "running")
        bad_list = [c["name"] for c in containers if self._is_container_abnormal(c)[0]]

        # 宿主机基础指标
        load_str = "-"
        try:
            l1, l5, l15 = os.getloadavg()
            load_str = f"{l1:.2f} / {l5:.2f} / {l15:.2f}"
        except OSError:
            pass

        uptime_str = "-"
        try:
            up_sec = int(float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0]))
            uptime_str = _fmt_uptime(up_sec)
        except Exception:
            pass

        mem_str = "-"
        try:
            info: dict[str, int] = {}
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if ":" in line:
                    k, rest = line.split(":", 1)
                    val = rest.strip().split()[0]
                    if val.isdigit():
                        info[k.strip()] = int(val) * 1024
            mt = info.get("MemTotal", 0)
            ma = info.get("MemAvailable", info.get("MemFree", 0))
            if mt > 0:
                mu = max(0, mt - ma)
                mem_str = f"{fmt_size(mu)} / {fmt_size(mt)} ({round(mu / mt * 100, 1)}%)"
        except Exception:
            pass

        v1_str = "-"
        docker_root = Path(self.settings.agent_docker_root)
        if docker_root.is_dir():
            du1 = shutil.disk_usage(docker_root)
            v1_str = f"{round(du1.used / du1.total * 100, 1)}%（剩 {fmt_size(du1.free)}）"

        v2_str = "-"
        video_root = Path(self.settings.agent_video_root)
        trash_str = "0 B"
        if video_root.is_dir():
            du2 = shutil.disk_usage(video_root)
            v2_str = f"{round(du2.used / du2.total * 100, 1)}%（剩 {fmt_size(du2.free)}）"
            tr = list_video_trash(video_root)
            trash_str = f"{tr['total_str']}（{len(tr['items'])} 项）" if tr["items"] else "空"

        media_lines: list[str] = []
        if self.media_plugin is not None:
            ms = await collect_media_summary(self.media_plugin)
            qas = ms.get("qas") or {}
            qb = ms.get("qb") or {}
            xl = ms.get("xunlei") or {}
            if qas.get("online"):
                media_lines.append(f"• **夸克追更**：启用 {qas.get('enabled_tasks', 0)} / {qas.get('total_tasks', 0)} 个任务")
            if qb.get("online"):
                media_lines.append(f"• **qBittorrent**：活跃 {qb.get('active_count', 0)} 个 · 速度 {qb.get('total_speed_str', '0 B/s')}")
            if xl.get("online"):
                xl_state = f"活跃 {xl.get('active_count', 0)} 个" if xl.get("logged_in") else "未登录"
                media_lines.append(f"• **迅雷 NAS**：{xl_state} · 速度 {xl.get('total_speed_str', '0 B/s')}")

        backups = self.list_backups()
        backup_str = (
            f"{backups[0]['name']}（{backups[0]['size_str']}，{backups[0]['created_str']}）"
            if backups
            else "暂无备份"
        )

        today_str = datetime.now().strftime("%Y-%m-%d")
        health_line = (
            f"⚠️ 异常容器：{', '.join(bad_list)}"
            if bad_list
            else f"✅ 全部健康（运行 {running_cnt}/{len(containers)}）"
        )

        md_lines = [
            f"**系统状态**：运行 {uptime_str} · 负载 `{load_str}` · 内存 {mem_str}",
            f"**容器巡检**：{health_line}",
            f"**磁盘容量**：V1 系统盘 {v1_str} · V2 影视盘 {v2_str}",
            f"**回收站**：`/video/.trash` {trash_str}",
            f"**最新备份**：{backup_str}",
        ]
        if media_lines:
            md_lines.append("\n**追剧与下载**：\n" + "\n".join(media_lines))

        body_md = "\n".join(md_lines)

        note_rel = ""
        if cfg.get("daily_brief_write_note") and Path(self.settings.agent_note_root).is_dir():
            try:
                res = append_note_daily(
                    Path(self.settings.agent_note_root),
                    body_md,
                    section=f"NAS 每日简报 ({datetime.now().strftime('%H:%M')})",
                    uid=self.settings.agent_file_uid,
                    gid=self.settings.agent_file_gid,
                )
                note_rel = res["rel_path"]
            except Exception as exc:
                logger.warning("每日简报写入日记失败: %s", exc)

        card = {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": "orange" if bad_list else "indigo",
                "title": {"tag": "plain_text", "content": f"☀️ Station NAS 每日简报 · {today_str}"},
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": body_md}},
                {
                    "tag": "note",
                    "elements": [
                        {
                            "tag": "plain_text",
                            "content": (
                                f"已同步归档至 Obsidian：{note_rel}"
                                if note_rel
                                else "nas-hub 每日定时简报 · 可在 Web 控制台调整推送时间"
                            ),
                        }
                    ],
                },
            ],
        }
        sent = await self._send_card_to_targets(card)
        self.storage.add_audit_log(
            source="brief",
            action="daily_brief",
            target=today_str,
            status="ok",
            summary=f"推送 {sent} 个目标" + (f"，已写入 /note/{note_rel}" if note_rel else ""),
        )
        return {
            "date": today_str,
            "sent": sent,
            "note_path": note_rel,
            "abnormal_containers": bad_list,
        }

    # ==================== 4. 跨盘定时备份（Volume 1 -> Volume 2） ====================

    def _create_backup_archive_sync(self, keep_days: int) -> dict[str, Any]:
        backup_dir = Path(self.settings.agent_backup_root)
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        archive_name = f"nas-backup-{stamp}.tar.gz"
        archive_path = backup_dir / archive_name

        docker_root = Path(self.settings.agent_docker_root)
        note_root = Path(self.settings.agent_note_root)
        included_counts = {"db": 0, "docker_configs": 0, "notes": 0}

        with tempfile.TemporaryDirectory(prefix="nas_bkp_") as tmpdir:
            tmp_path = Path(tmpdir)
            # 1. SQLite 热备
            db_src = self.settings.db_path
            if db_src.is_file():
                db_dst = tmp_path / "nas_hub.db"
                src_conn = sqlite3.connect(str(db_src), timeout=10.0)
                try:
                    dst_conn = sqlite3.connect(str(db_dst))
                    try:
                        src_conn.backup(dst_conn)
                    finally:
                        dst_conn.close()
                finally:
                    src_conn.close()
                included_counts["db"] = 1

            with tarfile.open(archive_path, "w:gz") as tf:
                if (tmp_path / "nas_hub.db").is_file():
                    tf.add(tmp_path / "nas_hub.db", arcname="nas-hub-data/nas_hub.db")
                prof_file = self.settings.agent_profiles_path
                if prof_file.is_file():
                    tf.add(prof_file, arcname="nas-hub-data/agent_profiles.json")

                # 2. Docker Compose 与关键轻量配置（跳过大目录和 >2MB 文件）
                if docker_root.is_dir():
                    base_d = docker_root.resolve()
                    for root_dir, dirs, files in os.walk(base_d, followlinks=False):
                        dirs[:] = sorted(d for d in dirs if d not in BACKUP_SKIP_DIRS and not d.startswith("."))
                        rel_dir = Path(root_dir).resolve().relative_to(base_d)
                        if len(rel_dir.parts) > 3:
                            dirs[:] = []
                            continue
                        for fname in sorted(files):
                            if fname not in BACKUP_CONFIG_NAMES and not fname.endswith((".conf", ".yaml", ".yml")):
                                continue
                            fp = Path(root_dir) / fname
                            try:
                                if fp.is_symlink() or not fp.is_file() or fp.stat().st_size > 2 * 1024 * 1024:
                                    continue
                                rel_f = fp.resolve().relative_to(base_d)
                                tf.add(fp, arcname=f"docker-configs/{rel_f}")
                                included_counts["docker_configs"] += 1
                            except OSError:
                                continue

                # 3. Obsidian 笔记库快照（跨盘保护 Volume 1 -> Volume 2）
                vault_dir = note_root / "nas-vault" if (note_root / "nas-vault").is_dir() else note_root
                if vault_dir.is_dir():
                    base_n = vault_dir.resolve()
                    total_note_bytes = 0
                    for root_dir, dirs, files in os.walk(base_n, followlinks=False):
                        dirs[:] = sorted(d for d in dirs if d not in {".trash", ".git", ".obsidian"} and not d.startswith("."))
                        for fname in sorted(files):
                            if fname.startswith("."):
                                continue
                            fp = Path(root_dir) / fname
                            try:
                                st = fp.stat()
                                if fp.is_symlink() or not fp.is_file() or st.st_size > 5 * 1024 * 1024:
                                    continue
                                if total_note_bytes + st.st_size > 50 * 1024 * 1024:
                                    continue
                                rel_n = fp.resolve().relative_to(base_n)
                                tf.add(fp, arcname=f"notes/{rel_n}")
                                total_note_bytes += st.st_size
                                included_counts["notes"] += 1
                            except OSError:
                                continue

        safe_chown_path(archive_path, backup_dir.parent, uid=self.settings.agent_file_uid, gid=self.settings.agent_file_gid)

        # 清理过期备份（至少保留最近 3 份）
        archives = sorted(backup_dir.glob("nas-backup-*.tar.gz"), key=lambda p: p.stat().st_mtime, reverse=True)
        cutoff = time.time() - max(1, keep_days) * 86400.0
        pruned = 0
        for old in archives[3:]:
            try:
                if old.stat().st_mtime < cutoff:
                    old.unlink()
                    pruned += 1
            except OSError:
                pass

        size = archive_path.stat().st_size
        return {
            "name": archive_name,
            "path": str(archive_path),
            "size_bytes": size,
            "size_str": fmt_size(size),
            "counts": included_counts,
            "pruned": pruned,
            "total_archives": len(archives) - pruned,
        }

    async def run_backup_once(self, *, manual: bool = False, notify: bool = False) -> dict[str, Any]:
        cfg = self.get_config()
        if not cfg["backup_enabled"] and not manual:
            return {"skipped": True, "reason": "backup_disabled"}

        t0 = time.monotonic()
        try:
            result = await asyncio.to_thread(self._create_backup_archive_sync, int(cfg["backup_keep_days"]))
            dur_ms = int((time.monotonic() - t0) * 1000)
            cnt = result["counts"]
            summary = (
                f"{result['name']} ({result['size_str']}) · "
                f"配置 {cnt['docker_configs']} 份 / 笔记 {cnt['notes']} 篇 / DB {cnt['db']} 份"
            )
            self.storage.add_audit_log(
                source="backup",
                action="backup_create",
                target=result["name"],
                status="ok",
                summary=summary,
                duration_ms=dur_ms,
            )
            if notify:
                card = {
                    "config": {"wide_screen_mode": True},
                    "header": {
                        "template": "green",
                        "title": {"tag": "plain_text", "content": "🛡️ NAS 跨盘备份已完成"},
                    },
                    "elements": [
                        {
                            "tag": "div",
                            "text": {
                                "tag": "lark_md",
                                "content": (
                                    f"**归档文件**：`{result['name']}`（{result['size_str']}）\n"
                                    f"**包含内容**：Docker 配置 `{cnt['docker_configs']}` 份 · Obsidian 笔记 `{cnt['notes']}` 篇 · 数据库热备 `{cnt['db']}` 份\n"
                                    f"**现存份数**：{result['total_archives']} 份（清理过期 {result['pruned']} 份）"
                                ),
                            },
                        }
                    ],
                }
                await self._send_card_to_targets(card)
            return {"success": True, **result, "duration_ms": dur_ms}
        except Exception as exc:
            dur_ms = int((time.monotonic() - t0) * 1000)
            logger.error("跨盘备份失败: %s", exc)
            self.storage.add_audit_log(
                source="backup",
                action="backup_create",
                target=self.settings.agent_backup_root,
                status="error",
                summary=str(exc)[:300],
                duration_ms=dur_ms,
            )
            fail_card = {
                "config": {"wide_screen_mode": True},
                "header": {
                    "template": "red",
                    "title": {"tag": "plain_text", "content": "❌ NAS 跨盘备份失败"},
                },
                "elements": [
                    {
                        "tag": "div",
                        "text": {"tag": "lark_md", "content": f"错误信息：`{exc}`"},
                    }
                ],
            }
            await self._send_card_to_targets(fail_card)
            return {"success": False, "error": str(exc), "duration_ms": dur_ms}

    def list_backups(self) -> list[dict[str, Any]]:
        backup_dir = Path(self.settings.agent_backup_root)
        if not backup_dir.is_dir():
            return []
        rows: list[dict[str, Any]] = []
        for fp in sorted(backup_dir.glob("nas-backup-*.tar.gz"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                st = fp.stat()
                rows.append({
                    "name": fp.name,
                    "size_bytes": st.st_size,
                    "size_str": fmt_size(st.st_size),
                    "created_at": st.st_mtime,
                    "created_str": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                })
            except OSError:
                continue
        return rows[:30]

    # ==================== 5. 巡检总入口 & 测试推送 & 卡片回调 ====================

    async def run_watchdog_tick(self, *, force_notify: bool = False) -> dict[str, Any]:
        async with self._lock:
            c_res = await self.check_containers_once(force_notify=force_notify)
            s_res = await self.check_storage_once(force_notify=force_notify)
            return {"containers": c_res, "storage": s_res}

    async def send_test_alert(self) -> dict[str, Any]:
        targets = self.resolve_targets()
        if not targets:
            return {"sent": 0, "error": "尚未找到可用飞书推送目标，请先在飞书群发 /bind ops 或在此填写 chat_id"}
        card = {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": "blue",
                "title": {"tag": "plain_text", "content": "🔔 Station NAS 主动推送链路测试成功"},
            },
            "elements": [
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": (
                            f"如果你在飞书看到了这条卡片，说明 **主动容器告警 / 磁盘水位提醒 / 每日简报 / 跨盘备份通知** 已全部连通。\n"
                            f"**触发时间**：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                        ),
                    },
                }
            ],
        }
        sent = await self._send_card_to_targets(card)
        self.storage.add_audit_log(
            source="web",
            action="ops_test_alert",
            target=targets[0][0],
            status="ok" if sent > 0 else "error",
            summary=f"发送测试告警卡片至 {sent} 个目标",
        )
        return {"sent": sent, "targets": [{"chat_id": c, "root_id": r} for c, r in targets]}

    def can_handle_card_action(self, event: CardActionEvent) -> bool:
        action = str((event.value or {}).get("action") or "")
        return action in OPS_CARD_ACTIONS

    async def handle_card_action(self, event: CardActionEvent) -> CardActionResult:
        val = event.value or {}
        action = str(val.get("action") or "")
        token = str(val.get("token") or "").strip()
        sess = self.storage.get_session(token)
        if not sess:
            return CardActionResult(toast="该告警操作按钮已过期", toast_type="warning")

        if action == "ops_restart_container":
            container = str(sess.get("container") or val.get("container") or "").strip()
            if not container or not SAFE_NAME_RE.match(container):
                return CardActionResult(toast="容器名非法", toast_type="error")
            t0 = time.monotonic()
            ok, out = await self._docker_restart(container)
            dur = int((time.monotonic() - t0) * 1000)
            self.storage.add_audit_log(
                source="feishu_card",
                actor=event.operator_open_id,
                action="ops_restart_container",
                target=container,
                status="ok" if ok else "error",
                summary=out[:300],
                duration_ms=dur,
            )
            card = {
                "config": {"wide_screen_mode": True},
                "header": {
                    "template": "green" if ok else "red",
                    "title": {"tag": "plain_text", "content": f"{'✅ 已重启容器' if ok else '❌ 重启失败'}：{container}"},
                },
                "elements": [
                    {
                        "tag": "div",
                        "text": {"tag": "lark_md", "content": f"执行结果：`{out[:400]}`"},
                    }
                ],
            }
            return CardActionResult(
                toast=f"已重启 {container}" if ok else f"重启失败：{out[:60]}",
                toast_type="success" if ok else "error",
                updated_card=card,
            )

        if action == "ops_empty_trash":
            from app.core.nas_tools import delete_video_trash_item

            ok, out = await asyncio.to_thread(
                delete_video_trash_item,
                Path(self.settings.agent_video_root),
                "",
                empty_all=True,
            )
            self.storage.add_audit_log(
                source="feishu_card",
                actor=event.operator_open_id,
                action="ops_empty_trash",
                target="/video/.trash",
                status="ok" if ok else "error",
                summary=out[:300],
            )
            card = {
                "config": {"wide_screen_mode": True},
                "header": {
                    "template": "green" if ok else "red",
                    "title": {"tag": "plain_text", "content": "🗑️ 回收站清理结果"},
                },
                "elements": [
                    {"tag": "div", "text": {"tag": "lark_md", "content": out}}
                ],
            }
            return CardActionResult(
                toast="已清空 /video/.trash" if ok else out[:60],
                toast_type="success" if ok else "error",
                updated_card=card,
            )

        return CardActionResult(toast="未知运维操作", toast_type="warning")
