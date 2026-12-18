from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)


class LLMClient:
    """A 路线轻量可插拔 AI 薄层（OpenAI 兼容接口，不配 Key 时完全静默）。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def enabled(self) -> bool:
        return self.settings.llm_enabled

    def _build_client(self) -> httpx.AsyncClient:
        proxy = self.settings.http_proxy if (self.settings.llm_use_proxy and self.settings.http_proxy) else None
        return httpx.AsyncClient(timeout=20.0, proxy=proxy)

    async def route_media_intent(self, text: str) -> dict[str, Any] | None:
        """
        将自由自然语言轻度解析为确定的影视插件指令，避免业务强依赖 AI。
        返回格式示例：
        {"action": "search", "query": "庆余年"}
        {"action": "trending", "category": "tv"}
        {"action": "tasks"}
        {"action": "none"}
        """
        if not self.enabled or not text.strip():
            return None

        system_prompt = (
            "你是 NAS 影视助手的轻量意图路由器。只返回合法 JSON，不要输出多余文字。\n"
            "可用 action：\n"
            '- {"action":"search","query":"片名"}：用户想找、下载、转存或追更某部具体影视剧/动漫/电影\n'
            '- {"action":"trending","category":"all|tv|anime|movie|variety"}：用户想看最近有什么热门新剧/新番/新电影上新推荐\n'
            '- {"action":"tasks"}：用户想看正在追更的任务列表或进度\n'
            '- {"action":"none"}：不属于以上影视操作'
        )

        url = f"{self.settings.llm_base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.settings.llm_api_key}",
            "Content-Type": "application/json",
        }
        body = {
            "model": self.settings.llm_model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": text.strip()},
            ],
        }
        try:
            async with self._build_client() as client:
                resp = await client.post(url, headers=headers, json=body)
                resp.raise_for_status()
                data = resp.json()
                raw = data["choices"][0]["message"]["content"].strip()
                if raw.startswith("```"):
                    raw = raw.strip("`").lstrip("json").strip()
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and parsed.get("action") in {"search", "trending", "tasks", "none"}:
                    return parsed
        except Exception as exc:
            logger.warning("LLM 轻量路由失败（自动降级）: %s", exc)
        return None
