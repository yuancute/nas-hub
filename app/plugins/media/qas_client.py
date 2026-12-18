from __future__ import annotations

import hashlib
import logging
from typing import Any

import httpx

from app.config import Settings
from app.plugins.media.ranker import sanitize_path_name

logger = logging.getLogger(__name__)


EPISODIC_CATEGORIES = {"电视剧", "动漫", "儿童"}
BUILTIN_AUTO_PRESETS = {"$TV_AUTO", "$VARIETY_AUTO", "$MOVIE_AUTO"}


def default_preset_for_category(category: str) -> tuple[str, str, str]:
    """根据影视分类返回对应的 QAS 内置智能重命名预设 (pattern, replace, label)。"""
    clean_cat = (category or "").strip("/")
    if clean_cat in EPISODIC_CATEGORIES:
        return "$TV_AUTO", "", "剧集智能重命名 ($TV_AUTO)"
    if clean_cat == "综艺":
        return "$VARIETY_AUTO", "", "综艺智能重命名 ($VARIETY_AUTO)"
    if clean_cat == "电影":
        return "$MOVIE_AUTO", "", "电影与字幕重命名 ($MOVIE_AUTO)"
    return "$MEDIA_KEEP", "", "保留原名 ($MEDIA_KEEP)"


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
        return await self.search_pansou_direct(query, refresh=deep)

    async def search_pansou_direct(self, query: str, refresh: bool = False) -> list[dict[str, Any]]:
        """直连内网 PanSou 搜索接口，仅提取夸克链接。"""
        if not self.pansou_url:
            return []
        try:
            async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
                resp = await client.get(
                    f"{self.pansou_url}/api/search",
                    params={
                        "kw": query,
                        "cloud_types": "quark",
                        "res": "merge",
                        "refresh": "true" if refresh else "false",
                    },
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

    async def search_pansou_by_types(
        self,
        query: str,
        *,
        cloud_types: list[str] | None = None,
        refresh: bool = False,
    ) -> dict[str, list[dict[str, Any]]]:
        """直接调用 PanSou /api/search 获取指定类型（磁力 / 其他网盘）聚合结果。"""
        if not self.pansou_url:
            return {}
        params: dict[str, str] = {
            "kw": query,
            "res": "merge",
            "refresh": "true" if refresh else "false",
        }
        if cloud_types:
            params["cloud_types"] = ",".join(cloud_types)
        try:
            async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
                resp = await client.get(f"{self.pansou_url}/api/search", params=params)
                resp.raise_for_status()
                body = resp.json()
                merged = (body.get("data") or {}).get("merged_by_type") or {}
                if not isinstance(merged, dict):
                    return {}
                out: dict[str, list[dict[str, Any]]] = {}
                for ctype, items in merged.items():
                    if not isinstance(items, list):
                        continue
                    normalized: list[dict[str, Any]] = []
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        url = str(item.get("url") or "").strip()
                        if not url:
                            continue
                        pwd = str(item.get("password") or "").strip()
                        if pwd and ctype != "magnet" and "pwd=" not in url.lower():
                            sep = "&" if "?" in url else "?"
                            url = f"{url}{sep}pwd={pwd}"
                        normalized.append(
                            {
                                "title": str(item.get("note") or query).strip(),
                                "url": url,
                                "password": pwd,
                                "datetime": str(item.get("datetime") or ""),
                                "source": str(item.get("source") or "pansou"),
                                "cloud_type": str(ctype),
                            }
                        )
                    if normalized:
                        out[str(ctype)] = normalized
                return out
        except Exception as exc:
            logger.warning("PanSou 多类型搜索失败: %s", exc)
            return {}

    @staticmethod
    def build_subdir_shareurl(shareurl: str, dir_fid: str) -> str:
        """构造夸克子目录分享链接供 /get_share_detail 下钻读取真实文件列表。"""
        base = (shareurl or "").split("#", 1)[0]
        return f"{base}#/list/share/{dir_fid}-dir"

    async def get_share_detail(
        self,
        shareurl: str,
        task: dict[str, Any] | None = None,
        stoken: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"shareurl": shareurl}
        if stoken:
            payload["stoken"] = stoken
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

    async def preview_transfer_plan(
        self,
        task: dict[str, Any],
        magic_regex: dict[str, Any] | None = None,
        shareurl: str = "",
        stoken: str = "",
    ) -> dict[str, Any]:
        """调用 QAS /preview_transfer_plan 只读预演转存目录、重命名结果与跳过原因。"""
        payload: dict[str, Any] = {
            "task": task,
            "magic_regex": magic_regex or {},
            "shareurl": shareurl or str(task.get("shareurl") or ""),
        }
        if stoken:
            payload["stoken"] = stoken
        async with httpx.AsyncClient(timeout=max(self.timeout, 25.0), trust_env=False) as client:
            resp = await client.post(
                f"{self.base_url}/preview_transfer_plan",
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
        *,
        organize_seasons: bool | None = None,
        recursive_rename: bool = True,
        exclude_extras: bool = True,
    ) -> dict[str, Any]:
        """构造规范化的 QAS 追更任务对象，自动启用智能重命名、分季归档、过滤花絮与 alist_sync 本地同步。"""
        clean_cat = sanitize_path_name(category.strip("/"), fallback="电视剧")
        clean_name = sanitize_path_name(taskname, fallback="未命名影视")
        rel_path = f"/{clean_cat}/{clean_name}"

        prefix = self.settings.qas_quark_root_prefix.strip().rstrip("/")
        if prefix and not prefix.startswith("/"):
            prefix = f"/{prefix}"
        savepath = f"{prefix}{rel_path}" if prefix else rel_path

        final_pattern = pattern.strip()
        final_replace = replace
        if not final_pattern:
            final_pattern, final_replace, _ = default_preset_for_category(clean_cat)

        should_organize_seasons = (
            (clean_cat in EPISODIC_CATEGORIES)
            if organize_seasons is None
            else bool(organize_seasons)
        )

        addition: dict[str, Any] = {}
        if isinstance(default_plugins, dict):
            for k, v in default_plugins.items():
                addition[k] = dict(v) if isinstance(v, dict) else v

        alist_cfg = dict(addition.get("alist_sync") or {})
        alist_cfg["enable"] = True
        alist_cfg["save_path"] = rel_path
        alist_cfg.setdefault("verify_path", "")
        alist_cfg.setdefault("full_path_mode", False)
        addition["alist_sync"] = alist_cfg

        strm_cfg = dict(addition.get("alist_strm_gen") or {})
        strm_cfg["auto_gen"] = False
        addition["alist_strm_gen"] = strm_cfg

        return {
            "taskname": clean_name,
            "shareurl": shareurl,
            "savepath": savepath,
            "pattern": final_pattern,
            "replace": final_replace,
            "enddate": "",
            "emby_id": "",
            "ignore_extension": False,
            "organize_seasons": should_organize_seasons,
            "recursive_rename": bool(recursive_rename),
            "exclude_extras": bool(exclude_extras),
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
