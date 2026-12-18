from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from typing import Any

import httpx

from app.config import Settings
from app.plugins.media.qb_client import QBittorrentClient
from app.plugins.media.ranker import sanitize_path_name

logger = logging.getLogger(__name__)

XUNLEI_CGI_PREFIX = "/webman/3rdparty/pan-xunlei-com/index.cgi"

XUNLEI_PHASE_MAP = {
    "PHASE_TYPE_PENDING": "⏳ 排队中",
    "PHASE_TYPE_RUNNING": "⚡ 迅雷下载中",
    "PHASE_TYPE_PAUSED": "⏸️ 已暂停",
    "PHASE_TYPE_COMPLETE": "✅ 已完成",
    "PHASE_TYPE_ERROR": "❌ 出错",
}


class XunleiClientError(RuntimeError):
    """迅雷 NAS 接口调用异常。"""


class XunleiNotLoggedInError(XunleiClientError):
    """迅雷 NAS 尚未扫码登录。"""


class XunleiClient:
    """对接 cnk3x/xunlei（群晖迅雷套件 Docker）本地 index.cgi HTTP API 的纯 Python 异步客户端。"""

    def __init__(self, settings: Settings, timeout: float = 20.0) -> None:
        self.base_url = settings.xunlei_url.rstrip("/")
        self.webui_hint = settings.xunlei_webui_hint.rstrip("/")
        self.save_root = settings.qbittorrent_save_root.rstrip("/") or "/video"
        self.timeout = timeout
        self._salt_cache: str | None = None
        self._time_delta: int | None = None
        self._static_token: str | None = None
        self._static_token_ts: float = 0.0
        self._device_id: str | None = None

    def _cgi(self, path: str) -> str:
        if not path.startswith("/"):
            path = "/" + path
        return f"{self.base_url}{XUNLEI_CGI_PREFIX}{path}"

    def _new_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=self.timeout, trust_env=False)

    async def _fetch_pan_auth(self, client: httpx.AsyncClient) -> str:
        """获取 pan-auth 鉴权令牌：兼容 3.21+ HTML 直出与 3.11~3.20 JS 盐值 MD5 算法。"""
        now_ts = time.time()
        if self._static_token and now_ts - self._static_token_ts < 540:
            return self._static_token

        if self._salt_cache is None:
            resp = await client.get(self._cgi("/"))
            resp.raise_for_status()
            html = resp.text

            m_ui = re.search(r'function\s+uiauth\([^)]*\)\s*\{\s*return\s*["\']([^"\']+)["\']\s*\}', html)
            if m_ui:
                self._static_token = m_ui.group(1)
                self._static_token_ts = now_ts
                return self._static_token

            m_js = re.search(r'src=["\'](assets/index\.[^"\']+\.js)["\']', html)
            if not m_js:
                raise XunleiClientError("未能从迅雷 WebUI 解析入口脚本，请检查容器版本或状态")
            js_resp = await client.get(self._cgi(f"/{m_js.group(1)}"))
            js_resp.raise_for_status()
            js = js_resp.text

            m_rv = re.search(
                r'function\s+\w+\(\w+\)\{return\s+\w+\+"\."\+\w+\(\w+\+([A-Za-z0-9_$()+]+)\)\}',
                js,
            )
            if not m_rv:
                raise XunleiClientError("未能从迅雷前端脚本解析 pan-auth 签名公式")
            fn_names = re.findall(r"(\w+)\(\)", m_rv.group(1))
            parts: list[str] = []
            for fn in fn_names:
                mf = re.search(rf'function\s+{re.escape(fn)}\(\)\{{return"([^"]*)"\}}', js)
                if not mf:
                    raise XunleiClientError(f"未能解析迅雷签名盐值函数: {fn}")
                parts.append(mf.group(1))
            self._salt_cache = "".join(parts)

        if self._time_delta is None:
            local_sec = int(time.time())
            try:
                now_resp = await client.get(self._cgi("/device/now"))
                now_resp.raise_for_status()
                server_sec = int((now_resp.json() or {}).get("now") or local_sec)
                self._time_delta = server_sec - local_sec
            except Exception:
                self._time_delta = 0

        ts = int(time.time()) + self._time_delta
        digest = hashlib.md5(f"{ts}{self._salt_cache}".encode("utf-8")).hexdigest()
        return f"{ts}.{digest}"

    async def _request(
        self,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        token = await self._fetch_pan_auth(client)
        merged_params = {"pan_auth": token, "device_space": ""}
        if params:
            merged_params.update(params)
        headers = {"pan-auth": token, "Device-Space": ""}
        resp = await client.request(
            method,
            self._cgi(path),
            params=merged_params,
            json=json_body,
            headers=headers,
        )
        if resp.status_code >= 400:
            raise XunleiClientError(f"迅雷接口 HTTP {resp.status_code}: {resp.text[:160]}")
        try:
            data = resp.json()
        except Exception as exc:
            raise XunleiClientError(f"迅雷接口返回非 JSON: {resp.text[:160]}") from exc
        if isinstance(data, dict) and data.get("error_description"):
            raise XunleiClientError(str(data["error_description"]))
        return data if isinstance(data, dict) else {}

    async def get_device_info(self) -> dict[str, Any]:
        """查询迅雷设备状态、登录态及 VIP 信息。"""
        async with self._new_client() as client:
            data = await self._request(client, "POST", "/device/info/watch", json_body={})
            target = str(data.get("target") or "").strip()
            if target:
                self._device_id = target
            return data

    async def health_check(self) -> bool:
        try:
            async with self._new_client() as client:
                resp = await client.get(self._cgi("/launcher/status"))
                return resp.status_code == 200
        except Exception:
            return False

    async def _require_device_id(self, client: httpx.AsyncClient) -> str:
        data = await self._request(client, "POST", "/device/info/watch", json_body={})
        user = data.get("user") or {}
        target = str(data.get("target") or "").strip()
        user_id = str(user.get("id") or "").strip()
        if not target or not user_id:
            self._device_id = None
            raise XunleiNotLoggedInError(
                f"NAS 迅雷尚未扫码登录，请先在浏览器打开 `{self.webui_hint}` 用手机迅雷扫码登录后重试"
            )
        self._device_id = target
        return target

    async def _ensure_folder_id(
        self,
        client: httpx.AsyncClient,
        space: str,
        segments: list[str],
    ) -> str:
        """在迅雷 /downloads（即 NAS /video）下逐级查找或创建 <分类>/<片名> 目录。"""
        filters = json.dumps({"kind": {"eq": "drive#folder"}}, separators=(",", ":"))
        root_resp = await self._request(
            client,
            "GET",
            "/drive/v1/files",
            params={"space": space, "limit": 200, "filters": filters, "parent_id": ""},
        )
        root_files = root_resp.get("files") or []
        if not root_files:
            raise XunleiClientError("未找到迅雷默认下载根目录，请检查容器卷挂载")

        # 优先匹配 /downloads 目录，否则取第一个根目录
        parent_id = str(root_files[0].get("id") or "")
        for f in root_files:
            fname = str(f.get("name") or "").lower()
            if "download" in fname or "video" in fname:
                parent_id = str(f.get("id") or parent_id)
                break

        for seg in segments:
            clean = sanitize_path_name(seg)
            if not clean:
                continue
            list_resp = await self._request(
                client,
                "GET",
                "/drive/v1/files",
                params={"space": space, "limit": 200, "filters": filters, "parent_id": parent_id},
            )
            found_id = ""
            for item in list_resp.get("files") or []:
                if str(item.get("name") or "") == clean:
                    found_id = str(item.get("id") or "")
                    break
            if found_id:
                parent_id = found_id
                continue
            create_resp = await self._request(
                client,
                "POST",
                "/drive/v1/files",
                json_body={
                    "parent_id": parent_id,
                    "name": clean,
                    "space": space,
                    "kind": "drive#folder",
                },
            )
            created = create_resp.get("file") or {}
            new_id = str(created.get("id") or "")
            if not new_id:
                raise XunleiClientError(f"迅雷创建目录失败: {clean}")
            parent_id = new_id
        return parent_id

    @staticmethod
    def _compute_sub_file_index(resource: dict[str, Any]) -> str:
        file_count = int(resource.get("file_count") or 1)
        if file_count <= 1:
            return "--1,"
        sub_resources = ((resource.get("dir") or {}).get("resources")) or []
        max_idx = 0
        for item in sub_resources:
            idx = item.get("file_index")
            if isinstance(idx, int) and idx > max_idx:
                max_idx = idx
        if max_idx == 0 and file_count > 1:
            max_idx = file_count - 1
        return f"0-{max_idx}"

    def build_save_path(self, category: str, title: str) -> str:
        safe_cat = sanitize_path_name(category) or "电视剧"
        safe_title = sanitize_path_name(title) or "未命名影视"
        return f"{self.save_root}/{safe_cat}/{safe_title}"

    async def add_url_task(
        self,
        url: str,
        *,
        category: str,
        title: str,
    ) -> dict[str, Any]:
        """解析磁力/电驴/直链并提交到 NAS 迅雷，落盘到 /video/<分类>/<片名>。"""
        clean_url = (url or "").strip()
        if not clean_url:
            raise XunleiClientError("下载链接为空")

        safe_cat = sanitize_path_name(category) or "电视剧"
        safe_title = sanitize_path_name(title) or "未命名影视"
        nas_save_path = self.build_save_path(safe_cat, safe_title)

        async with self._new_client() as client:
            space = await self._require_device_id(client)

            # 1. 解析资源元数据
            res_data = await self._request(
                client,
                "POST",
                "/drive/v1/resource/list",
                json_body={"urls": clean_url},
            )
            resources = ((res_data.get("list") or {}).get("resources")) or []
            if not resources:
                raise XunleiClientError("迅雷未能解析该链接的资源信息（可能为死链或无效磁力）")
            res = resources[0]
            res_name = str(res.get("name") or safe_title).strip() or safe_title
            file_size = str(res.get("file_size") or 0)
            file_count = str(res.get("file_count") or 1)
            sub_file_index = self._compute_sub_file_index(res)

            # 2. 创建或定位 /downloads/<分类>/<片名>
            parent_folder_id = await self._ensure_folder_id(client, space, [safe_cat, safe_title])

            # 3. 提交下载任务
            payload = {
                "type": "user#download-url",
                "name": res_name,
                "file_name": res_name,
                "file_size": file_size,
                "space": space,
                "params": {
                    "target": space,
                    "url": clean_url,
                    "total_file_count": file_count,
                    "sub_file_index": sub_file_index,
                    "file_id": "",
                    "parent_folder_id": parent_folder_id,
                },
            }
            created = await self._request(client, "POST", "/drive/v1/task", json_body=payload)
            task_obj = created.get("task") or created
            logger.info("已推送任务至迅雷 NAS: name=%s, path=%s", res_name, nas_save_path)
            return {
                "name": res_name,
                "save_path": nas_save_path,
                "task_id": str(task_obj.get("id") or ""),
                "file_size": int(file_size) if file_size.isdigit() else 0,
            }

    async def list_tasks(self, limit: int = 12) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """获取迅雷下载任务列表，同时返回设备登录/VIP 摘要信息。"""
        async with self._new_client() as client:
            info = await self._request(client, "POST", "/device/info/watch", json_body={})
            user = info.get("user") or {}
            vip = user.get("vip") or {}
            target = str(info.get("target") or "").strip()
            user_id = str(user.get("id") or "").strip()
            meta = {
                "logged_in": bool(target and user_id),
                "username": str(user.get("name") or ""),
                "is_vip": bool(vip.get("is_vip")),
                "vip_level": int(vip.get("level") or 0),
                "webui_hint": self.webui_hint,
            }
            if not meta["logged_in"]:
                return [], meta

            filters = json.dumps(
                {
                    "phase": {
                        "in": "PHASE_TYPE_PENDING,PHASE_TYPE_RUNNING,PHASE_TYPE_PAUSED,PHASE_TYPE_COMPLETE,PHASE_TYPE_ERROR"
                    },
                    "type": {"in": "user#download-url,user#download"},
                },
                separators=(",", ":"),
            )
            data = await self._request(
                client,
                "GET",
                "/drive/v1/tasks",
                params={"space": target, "limit": limit, "filters": filters},
            )
            tasks = data.get("tasks") or []
            results: list[dict[str, Any]] = []
            for t in tasks[:limit]:
                phase = str(t.get("phase") or "")
                progress = float(t.get("progress") or 0)
                if phase == "PHASE_TYPE_COMPLETE" and progress == 0:
                    progress = 100.0
                size_raw = t.get("file_size") or 0
                try:
                    size_bytes = int(size_raw)
                except (TypeError, ValueError):
                    size_bytes = 0
                params_obj = t.get("params") or {}
                speed_raw = params_obj.get("speed") or t.get("speed") or 0
                try:
                    speed_bytes = int(speed_raw)
                except (TypeError, ValueError):
                    speed_bytes = 0
                results.append(
                    {
                        "engine": "xunlei",
                        "id": str(t.get("id") or ""),
                        "name": str(t.get("name") or t.get("file_name") or "未命名任务"),
                        "progress_pct": round(progress, 1),
                        "state_label": XUNLEI_PHASE_MAP.get(phase, phase or "未知"),
                        "size_str": QBittorrentClient.format_bytes(size_bytes),
                        "dlspeed_str": f"{QBittorrentClient.format_bytes(speed_bytes)}/s" if speed_bytes > 0 else "",
                        "eta_str": "",
                        "save_path": str(params_obj.get("real_path") or ""),
                    }
                )
            return results, meta
