from __future__ import annotations

import hashlib
import logging
from typing import Any

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)


def compute_qas_token(username: str, password: str) -> str:
    """与 quark-auto-save/app/run.py 中的 get_login_token() 保持完全一致。"""
    raw = f"token{username}{password}+-*/"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[8:24]


class QASClient:
    """Quark-Auto-Save & PanSou 异步内网客户端。"""

    def __init__(self, settings: Settings, timeout: float = 20.0) -> None:
        self.settings = settings
        self.base_url = settings.qas_base_url.rstrip("/")
        self.pansou_url = settings.pansou_base_url.rstrip("/")
        self.timeout = timeout
        self._token = (
            settings.qas_api_token.strip()
            or compute_qas_token(settings.qas_username, settings.qas_password)
        )

    @property
    def token(self) -> str:
        return self._token

    def _auth_params(self, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"token": self._token}
        if extra:
            params.update(extra)
        return params

    async def get_data(self) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
            resp = await client.get(f"{self.base_url}/data", params=self._auth_params())
            resp.raise_for_status()
            body = resp.json()
            if not body.get("success"):
                raise RuntimeError(body.get("message") or "获取 Quark-Auto-Save 配置失败")
            return body.get("data") or {}

    async def search_sources(self, query: str, deep: bool = False) -> list[dict[str, Any]]:
        """优先走 QAS /task_suggestions（聚合源），失败或空结果时兜底直连 PanSou。"""
        results: list[dict[str, Any]] = []
        try:
            async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
                resp = await client.get(
                    f"{self.base_url}/task_suggestions",
                    params=self._auth_params({"q": query, "d": "1" if deep else ""}),
                )
                resp.raise_for_status()
                body = resp.json()
                data = body.get("data")
                if isinstance(data, list):
                    results = data
        except Exception as exc:
            logger.warning("QAS /task_suggestions 调用失败，准备兜底直连 PanSou: %s", exc)

        if results:
            return results
        return await self.search_pansou_direct(query)

    async def search_pansou_direct(self, query: str) -> list[dict[str, Any]]:
        """直连内网 PanSou 搜索接口，仅提取夸克链接。"""
        if not self.pansou_url:
            return []
        try:
            async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
                resp = await client.get(
                    f"{self.pansou_url}/api/search",
                    params={"kw": query, "cloud_types": "quark"},
                )
                resp.raise_for_status()
                body = resp.json()
                merged = (body.get("data") or {}).get("merged_by_type") or {}
                quark_list = merged.get("quark") or []
                normalized: list[dict[str, Any]] = []
                for item in quark_list:
                    if not isinstance(item, dict):
                        continue
                    url = str(item.get("url") or "").strip()
                    if not url:
                        continue
                    pwd = str(item.get("password") or "").strip()
                    if pwd and "pwd=" not in url.lower():
                        sep = "&" if "?" in url else "?"
                        url = f"{url}{sep}pwd={pwd}"
                    normalized.append(
                        {
                            "taskname": str(item.get("note") or query),
                            "shareurl": url,
                            "datetime": str(item.get("datetime") or ""),
                            "source": str(item.get("source") or "pansou"),
                        }
                    )
                return normalized
        except Exception as exc:
            logger.warning("直连 PanSou 搜索失败: %s", exc)
            return []

    async def get_share_detail(
        self,
        shareurl: str,
        task: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"shareurl": shareurl}
        if task is not None:
            payload["task"] = task
        async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
            resp = await client.post(
                f"{self.base_url}/get_share_detail",
                params=self._auth_params(),
                json=payload,
            )
            resp.raise_for_status()
            return resp.json()

    async def recommend_regex(
        self,
        files: list[str],
        taskname: str,
        magic_regex: dict[str, Any] | None = None,
        hint: str = "",
    ) -> dict[str, Any]:
        payload = {
            "files": files,
            "taskname": taskname,
            "magic_regex": magic_regex or {},
            "hint": hint,
        }
        async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
            resp = await client.post(
                f"{self.base_url}/regex_recommend",
                params=self._auth_params(),
                json=payload,
            )
            resp.raise_for_status()
            body = resp.json()
            return (body.get("data") or {}) if body.get("success") else {}

    def build_task_payload(
        self,
        taskname: str,
        shareurl: str,
        category: str,
        pattern: str = "",
        replace: str = "",
        default_plugins: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """构造规范化的 QAS 追更任务对象，自动开启 alist_sync 同步到本地 /video。"""
        clean_cat = category.strip("/") or "电视剧"
        clean_name = taskname.strip().replace("/", " ")
        savepath = f"/{clean_cat}/{clean_name}"

        addition: dict[str, Any] = {}
        if isinstance(default_plugins, dict):
            for k, v in default_plugins.items():
                addition[k] = dict(v) if isinstance(v, dict) else v
        alist_cfg = dict(addition.get("alist_sync") or {})
        alist_cfg["enable"] = True
        alist_cfg.setdefault("save_path", "")
        addition["alist_sync"] = alist_cfg

        return {
            "taskname": clean_name,
            "shareurl": shareurl,
            "savepath": savepath,
            "pattern": pattern,
            "replace": replace,
            "enddate": "",
            "emby_id": "",
            "ignore_extension": False,
            "runweek": [1, 2, 3, 4, 5, 6, 7],
            "addition": addition,
        }

    async def add_task(self, task: dict[str, Any]) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
            resp = await client.post(
                f"{self.base_url}/api/add_task",
                params=self._auth_params(),
                json=task,
            )
            resp.raise_for_status()
            return resp.json()

    async def update_tasklist(self, tasklist: list[dict[str, Any]]) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
            resp = await client.post(
                f"{self.base_url}/update",
                params=self._auth_params(),
                json={"tasklist": tasklist},
            )
            resp.raise_for_status()
            return resp.json()

    async def run_task_now(self, task: dict[str, Any], timeout: float = 120.0) -> list[str]:
        """触发指定任务立即执行并收集 SSE 输出行。"""
        lines: list[str] = []
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            async with client.stream(
                "POST",
                f"{self.base_url}/run_script_now",
                params=self._auth_params(),
                json={"tasklist": [task]},
            ) as resp:
                resp.raise_for_status()
                async for raw_line in resp.aiter_lines():
                    if not raw_line:
                        continue
                    text = raw_line[5:].strip() if raw_line.startswith("data:") else raw_line.strip()
                    if text == "[DONE]":
                        break
                    if text:
                        lines.append(text)
        return lines
