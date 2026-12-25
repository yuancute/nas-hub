from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import Settings
from app.plugins.agent.profiles import AgentProfile, check_oauth_logged_in
from app.plugins.agent.runner import DualCLIRunner

logger = logging.getLogger(__name__)


@dataclass
class ProbeResult:
    ok: bool
    ms: int
    message: str
    model_returned: str = ""
    http_status: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "ms": self.ms,
            "message": self.message,
            "model_returned": self.model_returned,
            "http_status": self.http_status,
        }


def _extract_error_msg(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or err.get("type") or "").strip()
                if msg:
                    return msg[:160]
            if isinstance(err, str) and err.strip():
                return err.strip()[:160]
            msg = str(data.get("message") or data.get("detail") or "").strip()
            if msg:
                return msg[:160]
    except Exception:
        pass
    text = (resp.text or "").strip().replace("\n", " ")
    return text[:140] if text else f"HTTP {resp.status_code}"


def _build_anthropic_url(base_url: str) -> str:
    base = (base_url or "https://api.anthropic.com").strip().rstrip("/")
    if base.endswith("/messages"):
        return base
    if base.endswith("/v1"):
        return f"{base}/messages"
    return f"{base}/v1/messages"


def _build_responses_urls(base_url: str) -> list[str]:
    base = (base_url or "https://api.openai.com/v1").strip().rstrip("/")
    if base.endswith("/responses"):
        return [base]
    if base.endswith("/v1"):
        return [f"{base}/responses"]
    return [f"{base}/responses", f"{base}/v1/responses"]


async def probe_profile(
    profile: AgentProfile,
    settings: Settings,
    runner: DualCLIRunner,
    *,
    timeout: float = 20.0,
) -> ProbeResult:
    """对单个 AI 渠道发起真实最小连通性探测（严格遵循每渠道独立代理开关）。"""
    started = time.monotonic()

    def _elapsed_ms() -> int:
        return max(1, int((time.monotonic() - started) * 1000))

    # 1. 检查对应 CLI 二进制是否就绪
    binaries = runner.check_binaries()
    if not binaries.get(profile.engine):
        return ProbeResult(
            ok=False,
            ms=_elapsed_ms(),
            message=f"NAS 尚未安装 {profile.engine} CLI 二进制",
        )

    # 2. OAuth 官方账号模式
    if profile.auth_mode == "oauth":
        logged_in = check_oauth_logged_in(profile.engine, settings.cli_path)
        if not logged_in:
            hint = "codex login" if profile.engine == "codex" else "claude login"
            return ProbeResult(
                ok=False,
                ms=_elapsed_ms(),
                message=f"未检测到官方账号登录凭据，请先在 NAS 执行 {hint}",
            )
        return ProbeResult(
            ok=True,
            ms=_elapsed_ms(),
            message="已检测到本机 OAuth 登录凭据",
        )

    # 3. API Key 模式：基础参数校验
    if not profile.has_api_key:
        return ProbeResult(
            ok=False,
            ms=_elapsed_ms(),
            message="尚未填写有效的 API Key",
        )

    proxy_url = settings.agent_proxy_url.strip() if profile.use_proxy else None
    client_kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(timeout, connect=10.0),
        "trust_env": False,
        "follow_redirects": True,
    }
    if proxy_url:
        client_kwargs["proxy"] = proxy_url

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            if profile.engine == "claude" or profile.protocol == "anthropic":
                url = _build_anthropic_url(profile.base_url)
                model = profile.model or "claude-sonnet-4-6"
                headers = {
                    "x-api-key": profile.api_key,
                    "Authorization": f"Bearer {profile.api_key}",
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                }
                payload = {
                    "model": model,
                    "max_tokens": 1,
                    "messages": [{"role": "user", "content": "hi"}],
                }
                resp = await client.post(url, headers=headers, json=payload)
                ms = _elapsed_ms()
                if 200 <= resp.status_code < 300:
                    model_ret = model
                    try:
                        body = resp.json()
                        if isinstance(body, dict) and body.get("model"):
                            model_ret = str(body["model"])
                    except Exception:
                        pass
                    return ProbeResult(
                        ok=True,
                        ms=ms,
                        message=f"连通正常（{model_ret}）",
                        model_returned=model_ret,
                        http_status=resp.status_code,
                    )
                err = _extract_error_msg(resp)
                return ProbeResult(
                    ok=False,
                    ms=ms,
                    message=f"HTTP {resp.status_code}: {err}",
                    http_status=resp.status_code,
                )

            # OpenAI Responses 协议（Codex CLI）
            urls = _build_responses_urls(profile.base_url)
            model = profile.model or "gpt-5.3-codex"
            headers = {
                "Authorization": f"Bearer {profile.api_key}",
                "content-type": "application/json",
            }
            payload = {
                "model": model,
                "input": "hi",
                "max_output_tokens": 16,
            }
            last_resp: httpx.Response | None = None
            for idx, url in enumerate(urls):
                resp = await client.post(url, headers=headers, json=payload)
                last_resp = resp
                if resp.status_code == 404 and idx + 1 < len(urls):
                    continue
                ms = _elapsed_ms()
                if 200 <= resp.status_code < 300:
                    model_ret = model
                    try:
                        body = resp.json()
                        if isinstance(body, dict) and body.get("model"):
                            model_ret = str(body["model"])
                    except Exception:
                        pass
                    return ProbeResult(
                        ok=True,
                        ms=ms,
                        message=f"连通正常（{model_ret}）",
                        model_returned=model_ret,
                        http_status=resp.status_code,
                    )
                err = _extract_error_msg(resp)
                return ProbeResult(
                    ok=False,
                    ms=ms,
                    message=f"HTTP {resp.status_code}: {err}",
                    http_status=resp.status_code,
                )
            ms = _elapsed_ms()
            status = last_resp.status_code if last_resp is not None else None
            return ProbeResult(
                ok=False,
                ms=ms,
                message=f"接口返回 HTTP {status or '异常'}",
                http_status=status,
            )
    except httpx.ProxyError as exc:
        return ProbeResult(
            ok=False,
            ms=_elapsed_ms(),
            message=f"代理连接失败（Clash 7890）: {str(exc)[:100]}",
        )
    except httpx.TimeoutException:
        return ProbeResult(
            ok=False,
            ms=_elapsed_ms(),
            message=f"请求超时（>{int(timeout)}s），请检查网络或代理开关",
        )
    except httpx.HTTPError as exc:
        return ProbeResult(
            ok=False,
            ms=_elapsed_ms(),
            message=f"网络请求失败: {str(exc)[:120]}",
        )
    except Exception as exc:
        logger.exception("探测渠道 %s 异常", profile.name)
        return ProbeResult(
            ok=False,
            ms=_elapsed_ms(),
            message=f"探测异常: {str(exc)[:120]}",
        )
