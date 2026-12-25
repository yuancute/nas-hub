from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from app.config import Settings
from app.core.feishu import FeishuGateway
from app.core.nas_tools import (
    collect_media_summary,
    delete_video_trash_item,
    fmt_size,
    lint_video_library,
    list_video_trash,
    mask_secrets,
    restore_video_trash_item,
    scan_video_du,
)
from app.core.ops_monitor import OpsMonitor
from app.plugins.agent.plugin import AgentPlugin
from app.plugins.agent.probe import probe_profile
from app.plugins.agent.profiles import PROFILE_PRESETS
from app.plugins.agent.safety import SAFE_NAME_RE
from app.storage import HubStorage
from app.web.auth import WebAuthManager

logger = logging.getLogger(__name__)

STATIC_INDEX_PATH = Path(__file__).parent / "static" / "index.html"

# NAS 快捷导航服务定义（前端自动按当前访问 host 拼接端口，局域网与 Tailscale 无缝自适应）
NAS_NAV_SERVICES: list[dict[str, Any]] = [
    {
        "id": "openlist",
        "name": "OpenList",
        "subtitle": "网盘与本地聚合",
        "desc": "夸克网盘挂载、本地影视索引与 WebDAV",
        "port": 5244,
        "path": "/",
        "container": "openlist",
        "accent": "#38bdf8",
        "group": "media",
        "group_label": "影视与下载",
    },
    {
        "id": "quark-auto-save",
        "name": "Quark Auto Save",
        "subtitle": "追更与转存引擎",
        "desc": "自动转存、正则重命名、定时同步与刷库",
        "port": 15005,
        "path": "/",
        "container": "quark-auto-save",
        "accent": "#a855f7",
        "group": "media",
        "group_label": "影视与下载",
    },
    {
        "id": "qbittorrent",
        "name": "qBittorrent",
        "subtitle": "BT / 磁力下载",
        "desc": "磁力链接与种子兜底下载队列管理",
        "port": 8085,
        "path": "/",
        "container": "qbittorrent",
        "accent": "#3b82f6",
        "group": "media",
        "group_label": "影视与下载",
    },
    {
        "id": "xunlei",
        "name": "迅雷 NAS",
        "subtitle": "会员高速加速",
        "desc": "磁力 / ed2k 会员加速通道与离线取回",
        "port": 2345,
        "path": "/",
        "container": "xunlei",
        "accent": "#0ea5e9",
        "group": "media",
        "group_label": "影视与下载",
    },
    {
        "id": "jellyfin",
        "name": "Jellyfin",
        "subtitle": "硬件解码影院",
        "desc": "Rockchip MPP 硬解播放、海报墙与多端追剧",
        "port": 38096,
        "path": "/",
        "container": "",
        "accent": "#818cf8",
        "group": "media",
        "group_label": "影视与下载",
    },
    {
        "id": "kids-workspace",
        "name": "Kids Workspace",
        "subtitle": "家庭学习空间",
        "desc": "孩子日常学习、作业与创意工具台",
        "port": 8780,
        "path": "/",
        "container": "kids-workspace",
        "accent": "#f59e0b",
        "group": "family",
        "group_label": "家庭应用",
    },
    {
        "id": "game-save-vault",
        "name": "Game Save Vault",
        "subtitle": "游戏存档保险箱",
        "desc": "多设备游戏存档自动同步与版本回溯",
        "port": 8765,
        "path": "/",
        "container": "game-save-vault",
        "accent": "#10b981",
        "group": "family",
        "group_label": "家庭应用",
    },
]

INFRA_CONTAINERS = ["nas-hub", "pansou", "clash", "tailscale", "cloudflared"]


class LoginRequest(BaseModel):
    password: str = ""


class ProfileUpsertRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=40)
    engine: str = "claude"
    auth_mode: str = "api_key"
    protocol: str = ""
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    effort: str = "medium"
    use_proxy: bool = False
    enabled: bool = True
    description: str = ""


class ToggleRequest(BaseModel):
    enabled: bool


class TrashRestoreRequest(BaseModel):
    trash_rel: str = Field(..., min_length=1, max_length=500)


class TrashDeleteRequest(BaseModel):
    trash_rel: str = ""
    empty_all: bool = False


class OpsConfigUpdateRequest(BaseModel):
    alerts_enabled: bool | None = None
    check_interval_minutes: int | None = None
    disk_warn_percent: int | None = None
    disk_crit_percent: int | None = None
    trash_remind_days: int | None = None
    daily_brief_enabled: bool | None = None
    daily_brief_hour: int | None = None
    daily_brief_minute: int | None = None
    daily_brief_write_note: bool | None = None
    backup_enabled: bool | None = None
    backup_hour: int | None = None
    backup_minute: int | None = None
    backup_keep_days: int | None = None
    notify_chat_id: str | None = None
    notify_root_id: str | None = None


def _read_proc_cpu_times() -> tuple[int, int] | None:
    try:
        line = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0]
        parts = [int(x) for x in line.split()[1:]]
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
        total = sum(parts)
        return idle, total
    except Exception:
        return None


async def _sample_cpu_percent() -> float:
    first = _read_proc_cpu_times()
    if not first:
        return 0.0
    await asyncio.sleep(0.12)
    second = _read_proc_cpu_times()
    if not second:
        return 0.0
    d_idle = second[0] - first[0]
    d_total = second[1] - first[1]
    if d_total <= 0:
        return 0.0
    return round(max(0.0, min(100.0, (1.0 - d_idle / d_total) * 100.0)), 1)


def _collect_host_metrics(docker_root: str, video_root: str = "/video") -> dict[str, Any]:
    """读取 Linux /proc 与磁盘容量指标（纯本地文件读取，毫秒级零阻塞）。"""
    cores = os.cpu_count() or 1
    load_1, load_5, load_15 = 0.0, 0.0, 0.0
    try:
        load_1, load_5, load_15 = os.getloadavg()
    except OSError:
        pass

    uptime_seconds = 0
    try:
        uptime_seconds = int(float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0]))
    except Exception:
        pass

    mem_total = 0
    mem_avail = 0
    swap_total = 0
    swap_free = 0
    try:
        info: dict[str, int] = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if ":" in line:
                k, rest = line.split(":", 1)
                val = rest.strip().split()[0]
                if val.isdigit():
                    info[k.strip()] = int(val) * 1024
        mem_total = info.get("MemTotal", 0)
        mem_avail = info.get("MemAvailable", info.get("MemFree", 0))
        swap_total = info.get("SwapTotal", 0)
        swap_free = info.get("SwapFree", 0)
    except Exception:
        pass

    mem_used = max(0, mem_total - mem_avail)
    mem_pct = round((mem_used / mem_total) * 100.0, 1) if mem_total > 0 else 0.0
    swap_used = max(0, swap_total - swap_free)

    # 优先检测 volume1 挂载盘，不可用时回退当前目录
    disk_target = Path(docker_root)
    disk_label = "Volume 1"
    if not disk_target.exists():
        disk_target = Path("/")
        disk_label = "系统盘"
    disk_total = disk_used = disk_free = 0
    disk_pct = 0.0
    try:
        du = shutil.disk_usage(disk_target)
        disk_total, disk_used, disk_free = du.total, du.used, du.free
        disk_pct = round((disk_used / disk_total) * 100.0, 1) if disk_total > 0 else 0.0
    except OSError:
        pass

    video_disk_total = video_disk_used = video_disk_free = 0
    video_disk_pct = 0.0
    video_disk_mounted = False
    vpath = Path(video_root)
    if vpath.is_dir():
        try:
            vdu = shutil.disk_usage(vpath)
            video_disk_total, video_disk_used, video_disk_free = vdu.total, vdu.used, vdu.free
            video_disk_pct = round((vdu.used / vdu.total) * 100.0, 1) if vdu.total > 0 else 0.0
            video_disk_mounted = True
        except OSError:
            pass

    return {
        "cpu_cores": cores,
        "load_avg": [round(load_1, 2), round(load_5, 2), round(load_15, 2)],
        "uptime_seconds": uptime_seconds,
        "mem_total": mem_total,
        "mem_used": mem_used,
        "mem_available": mem_avail,
        "mem_percent": mem_pct,
        "swap_total": swap_total,
        "swap_used": swap_used,
        "disk_label": disk_label,
        "disk_total": disk_total,
        "disk_used": disk_used,
        "disk_free": disk_free,
        "disk_percent": disk_pct,
        "video_disk_mounted": video_disk_mounted,
        "video_disk_total": video_disk_total,
        "video_disk_used": video_disk_used,
        "video_disk_free": video_disk_free,
        "video_disk_percent": video_disk_pct,
    }


async def _collect_docker_ps() -> list[dict[str, str]]:
    """快速采集本机容器列表（失败自动降级为空列表，绝不阻塞页面）。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            "ps",
            "-a",
            "--format",
            "{{.Names}}\t{{.State}}\t{{.Status}}\t{{.Image}}\t{{.Ports}}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=2.5)
        if proc.returncode != 0:
            return []
        items: list[dict[str, str]] = []
        for line in stdout.decode("utf-8", errors="replace").splitlines():
            parts = line.split("\t")
            if len(parts) >= 4:
                items.append(
                    {
                        "name": parts[0].strip(),
                        "state": parts[1].strip().lower(),
                        "status": parts[2].strip(),
                        "image": parts[3].strip(),
                        "ports": parts[4].strip() if len(parts) > 4 else "",
                    }
                )
        return items
    except Exception:
        return []


async def _collect_docker_stats() -> dict[str, dict[str, str]]:
    """采集容器实时 CPU/内存占用（供容器监控页使用）。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            "stats",
            "--no-stream",
            "--format",
            "{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}\t{{.NetIO}}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=4.5)
        if proc.returncode != 0:
            return {}
        result: dict[str, dict[str, str]] = {}
        for line in stdout.decode("utf-8", errors="replace").splitlines():
            parts = line.split("\t")
            if len(parts) >= 4:
                result[parts[0].strip()] = {
                    "cpu_perc": parts[1].strip(),
                    "mem_usage": parts[2].strip(),
                    "mem_perc": parts[3].strip(),
                    "net_io": parts[4].strip() if len(parts) > 4 else "",
                }
        return result
    except Exception:
        return {}


def register_web_routes(
    app: FastAPI,
    *,
    settings: Settings,
    storage: HubStorage,
    feishu: FeishuGateway,
    agent_plugin: AgentPlugin,
    media_plugin: Any = None,
    ops_monitor: OpsMonitor | None = None,
) -> WebAuthManager:
    auth = WebAuthManager(settings)
    app.state.web_auth = auth
    monitor = ops_monitor or OpsMonitor(
        settings=settings,
        storage=storage,
        feishu=feishu,
        media_plugin=media_plugin,
    )
    stats_cache: dict[str, Any] = {"ts": 0.0, "data": {}}
    media_cache: dict[str, Any] = {"ts": 0.0, "data": None}

    def _require_auth(request: Request) -> None:
        auth.require_auth(request)

    async def _get_cached_docker_stats(force: bool = False) -> dict[str, dict[str, str]]:
        now = time.monotonic()
        if not force and stats_cache["data"] and now - stats_cache["ts"] < 12.0:
            return stats_cache["data"]
        data = await _collect_docker_stats()
        if data:
            stats_cache["ts"] = now
            stats_cache["data"] = data
        return data

    @app.get("/", response_class=HTMLResponse)
    async def homepage() -> HTMLResponse:
        if not STATIC_INDEX_PATH.is_file():
            raise HTTPException(status_code=500, detail="Web 控制台页面文件缺失")
        return HTMLResponse(
            content=STATIC_INDEX_PATH.read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/api/web/auth/status")
    async def web_auth_status(request: Request) -> dict[str, Any]:
        return {
            "auth_required": auth.enabled,
            "authenticated": auth.is_authenticated(request),
        }

    @app.post("/api/web/auth/login")
    async def web_auth_login(
        body: LoginRequest,
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        client_ip = request.client.host if request.client else "unknown"
        if not auth.verify_password(body.password, client_ip):
            raise HTTPException(status_code=401, detail="密码不正确")
        auth.set_cookie(response)
        return {"success": True, "authenticated": True}

    @app.post("/api/web/auth/logout")
    async def web_auth_logout(response: Response) -> dict[str, Any]:
        auth.clear_cookie(response)
        return {"success": True}

    @app.get("/api/web/overview", dependencies=[Depends(_require_auth)])
    async def web_overview() -> dict[str, Any]:
        cpu_pct, container_list = await asyncio.gather(
            _sample_cpu_percent(),
            _collect_docker_ps(),
        )
        containers = {c["name"]: c for c in container_list}
        host_metrics = _collect_host_metrics(settings.agent_docker_root, settings.agent_video_root)
        host_metrics["cpu_percent"] = cpu_pct

        all_profiles = agent_plugin.profiles.list_profiles()
        visible_profiles = agent_plugin.profiles.list_feishu_profiles()
        active_prof = agent_plugin.profiles.get_active_profile()
        if active_prof and not active_prof.is_selectable_in_feishu(settings.cli_path):
            active_prof = visible_profiles[0] if visible_profiles else None
        active_name = active_prof.name if active_prof else ""

        services: list[dict[str, Any]] = []
        for svc in NAS_NAV_SERVICES:
            cname = svc["container"]
            cinfo = containers.get(cname) if cname else None
            services.append(
                {
                    **svc,
                    "state": cinfo["state"] if cinfo else ("host" if not cname else "unknown"),
                    "status_text": cinfo["status"] if cinfo else ("宿主机服务" if not cname else "未检测到"),
                }
            )

        infra: list[dict[str, Any]] = []
        for cname in INFRA_CONTAINERS:
            cinfo = containers.get(cname)
            infra.append(
                {
                    "name": cname,
                    "state": cinfo["state"] if cinfo else "unknown",
                    "status_text": cinfo["status"] if cinfo else "未检测到",
                    "protected": cname in settings.protected_service_set,
                }
            )

        routes = [
            {"channel": r.channel, "chat_id": r.chat_id, "root_id": r.root_id}
            for r in storage.list_routes()
        ]
        running_containers = sum(1 for c in container_list if c["state"] == "running")

        return {
            "success": True,
            "data": {
                "system": host_metrics,
                "containers_running": running_containers,
                "containers_total": len(container_list),
                "feishu_configured": feishu.is_configured,
                "feishu_ws_running": feishu.ws_running,
                "agent_enabled": settings.agent_enabled,
                "agent_binaries": agent_plugin.runner.check_binaries(),
                "agent_proxy_url": settings.agent_proxy_url,
                "active_profile": active_name,
                "active_profile_detail": (
                    active_prof.to_public_dict(active_name=active_name, cli_path=settings.cli_path)
                    if active_prof
                    else None
                ),
                "feishu_profiles": [
                    p.to_public_dict(active_name=active_name, cli_path=settings.cli_path)
                    for p in visible_profiles
                ],
                "total_profiles": len(all_profiles),
                "feishu_visible_profiles": len(visible_profiles),
                "tested_ok_profiles": sum(1 for p in visible_profiles if p.last_test_ok is True),
                "services": services,
                "infra": infra,
                "routes": routes,
                "docker_available": bool(container_list),
            },
        }

    @app.get("/api/web/containers", dependencies=[Depends(_require_auth)])
    async def web_containers(refresh: bool = False) -> dict[str, Any]:
        container_list, stats_map = await asyncio.gather(
            _collect_docker_ps(),
            _get_cached_docker_stats(force=refresh),
        )
        protected = settings.protected_service_set
        rows: list[dict[str, Any]] = []
        for c in container_list:
            st = stats_map.get(c["name"], {})
            rows.append(
                {
                    **c,
                    "protected": c["name"].lower() in protected,
                    "cpu_perc": st.get("cpu_perc", "-"),
                    "mem_usage": st.get("mem_usage", "-"),
                    "mem_perc": st.get("mem_perc", "-"),
                    "net_io": st.get("net_io", "-"),
                }
            )
        rows.sort(key=lambda r: (0 if r["state"] == "running" else 1, r["name"]))
        return {"success": True, "data": {"containers": rows}}

    def _serialize_profiles() -> list[dict[str, Any]]:
        active = agent_plugin.profiles.get_active_profile()
        active_name = active.name if active else ""
        return [
            p.to_public_dict(active_name=active_name, cli_path=settings.cli_path)
            for p in agent_plugin.profiles.list_profiles()
        ]

    @app.get("/api/web/profiles", dependencies=[Depends(_require_auth)])
    async def web_list_profiles() -> dict[str, Any]:
        return {
            "success": True,
            "data": {
                "profiles": _serialize_profiles(),
                "presets": PROFILE_PRESETS,
                "proxy_url": settings.agent_proxy_url,
            },
        }

    @app.post("/api/web/profiles", dependencies=[Depends(_require_auth)])
    async def web_create_or_update_profile(body: ProfileUpsertRequest) -> dict[str, Any]:
        try:
            prof = agent_plugin.profiles.upsert_profile(
                body.name,
                body.model_dump(),
                keep_existing_key_if_blank=True,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        active = agent_plugin.profiles.get_active_profile()
        return {
            "success": True,
            "data": {
                "profile": prof.to_public_dict(
                    active_name=active.name if active else "",
                    cli_path=settings.cli_path,
                ),
                "profiles": _serialize_profiles(),
            },
        }

    @app.put("/api/web/profiles/{name}", dependencies=[Depends(_require_auth)])
    async def web_update_profile(name: str, body: ProfileUpsertRequest) -> dict[str, Any]:
        payload = body.model_dump()
        payload["name"] = name
        try:
            prof = agent_plugin.profiles.upsert_profile(
                name,
                payload,
                keep_existing_key_if_blank=True,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        active = agent_plugin.profiles.get_active_profile()
        return {
            "success": True,
            "data": {
                "profile": prof.to_public_dict(
                    active_name=active.name if active else "",
                    cli_path=settings.cli_path,
                ),
                "profiles": _serialize_profiles(),
            },
        }

    @app.delete("/api/web/profiles/{name}", dependencies=[Depends(_require_auth)])
    async def web_delete_profile(name: str) -> dict[str, Any]:
        deleted = agent_plugin.profiles.delete_profile(name)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"未找到渠道 {name}")
        return {"success": True, "data": {"profiles": _serialize_profiles()}}

    @app.post("/api/web/profiles/{name}/toggle", dependencies=[Depends(_require_auth)])
    async def web_toggle_profile(name: str, body: ToggleRequest) -> dict[str, Any]:
        prof = agent_plugin.profiles.set_enabled(name, body.enabled)
        if not prof:
            raise HTTPException(status_code=404, detail=f"未找到渠道 {name}")
        return {"success": True, "data": {"profiles": _serialize_profiles()}}

    @app.post("/api/web/profiles/{name}/activate", dependencies=[Depends(_require_auth)])
    async def web_activate_profile(name: str) -> dict[str, Any]:
        prof = agent_plugin.profiles.get_profile(name)
        if not prof:
            raise HTTPException(status_code=404, detail=f"未找到渠道 {name}")
        if not prof.is_selectable_in_feishu(settings.cli_path):
            raise HTTPException(
                status_code=400,
                detail="请先启用该渠道并填写真实 API Key（或完成 OAuth 登录）后再设为当前渠道",
            )
        agent_plugin.profiles.set_active_profile(prof.name)
        return {"success": True, "data": {"active": prof.name, "profiles": _serialize_profiles()}}

    @app.post("/api/web/profiles/{name}/test", dependencies=[Depends(_require_auth)])
    async def web_test_profile(name: str) -> dict[str, Any]:
        prof = agent_plugin.profiles.get_profile(name)
        if not prof:
            raise HTTPException(status_code=404, detail=f"未找到渠道 {name}")
        result = await probe_profile(prof, settings, agent_plugin.runner)
        agent_plugin.profiles.record_test_result(
            prof.name,
            ok=result.ok,
            ms=result.ms,
            message=result.message,
        )
        return {
            "success": True,
            "data": {
                "result": result.to_dict(),
                "profiles": _serialize_profiles(),
            },
        }

    @app.post("/api/web/profiles/test-all", dependencies=[Depends(_require_auth)])
    async def web_test_all_profiles() -> dict[str, Any]:
        targets = agent_plugin.profiles.list_feishu_profiles()
        results: dict[str, Any] = {}
        for prof in targets:
            res = await probe_profile(prof, settings, agent_plugin.runner)
            agent_plugin.profiles.record_test_result(
                prof.name,
                ok=res.ok,
                ms=res.ms,
                message=res.message,
            )
            results[prof.name] = res.to_dict()
        return {
            "success": True,
            "data": {
                "results": results,
                "profiles": _serialize_profiles(),
            },
        }

    # ==================== 容器日志与重启 ====================

    @app.get("/api/web/containers/{name}/logs", dependencies=[Depends(_require_auth)])
    async def web_container_logs(name: str, lines: int = 200, q: str = "") -> dict[str, Any]:
        if not SAFE_NAME_RE.match(name):
            raise HTTPException(status_code=400, detail=f"非法容器名：{name}")
        tail = max(10, min(int(lines or 200), 600))
        try:
            proc = await asyncio.create_subprocess_exec(
                "docker",
                "logs",
                "--tail",
                str(tail),
                "--timestamps",
                name,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=6.0)
            raw = (stdout or b"").decode("utf-8", errors="replace")
            if proc.returncode != 0 and not raw.strip():
                raise HTTPException(status_code=404, detail=f"读取容器 {name} 日志失败（exit {proc.returncode}）")
            masked = mask_secrets(raw)
            kw = (q or "").strip().lower()
            if kw:
                filtered_lines = [ln for ln in masked.splitlines() if kw in ln.lower()]
                masked = "\n".join(filtered_lines)
            return {
                "success": True,
                "data": {
                    "container": name,
                    "lines": tail,
                    "query": kw,
                    "content": masked[-60000:],
                },
            }
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"获取日志异常：{exc}") from exc

    @app.post("/api/web/containers/{name}/restart", dependencies=[Depends(_require_auth)])
    async def web_container_restart(name: str) -> dict[str, Any]:
        if not SAFE_NAME_RE.match(name):
            raise HTTPException(status_code=400, detail=f"非法容器名：{name}")
        t0 = time.monotonic()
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
            ok = proc.returncode == 0
        except Exception as exc:
            ok = False
            out = str(exc)
        dur = int((time.monotonic() - t0) * 1000)
        storage.add_audit_log(
            source="web",
            action="container_restart",
            target=name,
            status="ok" if ok else "error",
            summary=out[:300] or (f"已重启 {name}" if ok else "重启失败"),
            duration_ms=dur,
        )
        if not ok:
            raise HTTPException(status_code=500, detail=f"重启容器 {name} 失败：{out[:200]}")
        return {"success": True, "data": {"container": name, "output": out, "duration_ms": dur}}

    # ==================== 影视库占用、回收站与命名体检 ====================

    @app.get("/api/web/storage/video", dependencies=[Depends(_require_auth)])
    async def web_storage_video(include_lint: bool = True) -> dict[str, Any]:
        video_root = Path(settings.agent_video_root)
        mounted = video_root.is_dir()
        disk: dict[str, Any] = {
            "mounted": mounted,
            "total": 0,
            "used": 0,
            "free": 0,
            "percent": 0.0,
            "total_str": "-",
            "used_str": "-",
            "free_str": "-",
        }
        if mounted:
            du = shutil.disk_usage(video_root)
            pct = round((du.used / du.total) * 100.0, 1) if du.total > 0 else 0.0
            disk.update({
                "total": du.total,
                "used": du.used,
                "free": du.free,
                "percent": pct,
                "total_str": fmt_size(du.total),
                "used_str": fmt_size(du.used),
                "free_str": fmt_size(du.free),
            })
        top_dirs, trash_info = await asyncio.gather(
            asyncio.to_thread(scan_video_du, video_root, 25),
            asyncio.to_thread(list_video_trash, video_root),
        )
        lint_issues = await asyncio.to_thread(lint_video_library, video_root, "", 50) if (mounted and include_lint) else []
        return {
            "success": True,
            "data": {
                "disk": disk,
                "top_dirs": top_dirs,
                "trash": trash_info,
                "lint": lint_issues,
            },
        }

    @app.post("/api/web/storage/trash/restore", dependencies=[Depends(_require_auth)])
    async def web_trash_restore(body: TrashRestoreRequest) -> dict[str, Any]:
        ok, msg = await asyncio.to_thread(
            restore_video_trash_item,
            Path(settings.agent_video_root),
            body.trash_rel,
            uid=settings.agent_file_uid,
            gid=settings.agent_file_gid,
        )
        storage.add_audit_log(
            source="web",
            action="trash_restore",
            target=body.trash_rel,
            status="ok" if ok else "error",
            summary=msg[:300],
        )
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        return {"success": True, "data": {"message": msg}}

    @app.post("/api/web/storage/trash/delete", dependencies=[Depends(_require_auth)])
    async def web_trash_delete(body: TrashDeleteRequest) -> dict[str, Any]:
        if not body.empty_all and not body.trash_rel.strip():
            raise HTTPException(status_code=400, detail="请指定要删除的回收站条目或勾选清空全部")
        ok, msg = await asyncio.to_thread(
            delete_video_trash_item,
            Path(settings.agent_video_root),
            body.trash_rel,
            empty_all=body.empty_all,
        )
        storage.add_audit_log(
            source="web",
            action="trash_empty" if body.empty_all else "trash_delete",
            target="/video/.trash" if body.empty_all else body.trash_rel,
            status="ok" if ok else "error",
            summary=msg[:300],
        )
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        return {"success": True, "data": {"message": msg}}

    # ==================== 下载器与追剧实时汇总 ====================

    async def _get_media_summary(force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not force and media_cache["data"] is not None and now - media_cache["ts"] < 10.0:
            return media_cache["data"]
        data = await collect_media_summary(media_plugin)
        media_cache["ts"] = now
        media_cache["data"] = data
        return data

    @app.get("/api/web/media/summary", dependencies=[Depends(_require_auth)])
    async def web_media_summary(refresh: bool = False) -> dict[str, Any]:
        return {"success": True, "data": await _get_media_summary(force=refresh)}

    @app.get("/api/internal/media-summary")
    async def internal_media_summary(request: Request) -> dict[str, Any]:
        host = request.client.host if request.client else ""
        if host not in {"127.0.0.1", "::1", "localhost", "testclient"}:
            raise HTTPException(status_code=403, detail="仅限容器本地回环调用")
        return {"success": True, "data": await _get_media_summary(force=True)}

    # ==================== 主动告警、日报、跨盘备份与审计流水 ====================

    @app.get("/api/web/ops/config", dependencies=[Depends(_require_auth)])
    async def web_ops_config() -> dict[str, Any]:
        routes = [
            {"channel": r.channel, "chat_id": r.chat_id, "root_id": r.root_id}
            for r in storage.list_routes()
        ]
        resolved = [{"chat_id": c, "root_id": r} for c, r in monitor.resolve_targets()]
        return {
            "success": True,
            "data": {
                "config": monitor.get_config(),
                "resolved_targets": resolved,
                "routes": routes,
                "backups": monitor.list_backups(),
                "backup_root": settings.agent_backup_root,
            },
        }

    @app.put("/api/web/ops/config", dependencies=[Depends(_require_auth)])
    async def web_ops_update_config(body: OpsConfigUpdateRequest) -> dict[str, Any]:
        patch = {k: v for k, v in body.model_dump().items() if v is not None}
        updated = monitor.update_config(patch)
        storage.add_audit_log(
            source="web",
            action="ops_config_update",
            target="ops_monitor",
            status="ok",
            summary=f"更新巡检/简报/备份配置（告警={updated['alerts_enabled']}, 简报={updated['daily_brief_enabled']}, 备份={updated['backup_enabled']}）",
        )
        return {
            "success": True,
            "data": {
                "config": updated,
                "resolved_targets": [{"chat_id": c, "root_id": r} for c, r in monitor.resolve_targets()],
            },
        }

    @app.post("/api/web/ops/check-now", dependencies=[Depends(_require_auth)])
    async def web_ops_check_now() -> dict[str, Any]:
        res = await monitor.run_watchdog_tick(force_notify=True)
        return {"success": True, "data": res}

    @app.post("/api/web/ops/brief-now", dependencies=[Depends(_require_auth)])
    async def web_ops_brief_now() -> dict[str, Any]:
        res = await monitor.run_daily_brief(manual=True)
        return {"success": True, "data": res}

    @app.post("/api/web/ops/backup-now", dependencies=[Depends(_require_auth)])
    async def web_ops_backup_now() -> dict[str, Any]:
        res = await monitor.run_backup_once(manual=True, notify=True)
        return {"success": True, "data": {**res, "backups": monitor.list_backups()}}

    @app.post("/api/web/ops/test-alert", dependencies=[Depends(_require_auth)])
    async def web_ops_test_alert() -> dict[str, Any]:
        res = await monitor.send_test_alert()
        if res.get("error"):
            raise HTTPException(status_code=400, detail=res["error"])
        return {"success": True, "data": res}

    @app.get("/api/web/audit", dependencies=[Depends(_require_auth)])
    async def web_audit_logs(limit: int = 80, source: str = "") -> dict[str, Any]:
        return {
            "success": True,
            "data": {"logs": storage.list_audit_logs(limit=limit, source=source)},
        }

    return auth
