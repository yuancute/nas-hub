from __future__ import annotations

import hashlib
import hmac
import time
from collections import deque

from fastapi import HTTPException, Request, Response

from app.config import Settings

SESSION_COOKIE_NAME = "nas_hub_session"


class WebAuthManager:
    """轻量 Web 控制台密码鉴权（HMAC-SHA256 签名 HttpOnly Cookie + 简易防爆破）。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._failed_attempts: dict[str, deque[float]] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.settings.web_admin_password.strip())

    def _signing_key(self) -> bytes:
        raw = f"{self.settings.web_admin_password}:nas-hub-web-session-v1".encode("utf-8")
        return hashlib.sha256(raw).digest()

    def _sign(self, payload: str) -> str:
        return hmac.new(self._signing_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()

    def issue_token(self) -> str:
        ttl_sec = max(3600, int(self.settings.web_session_ttl_hours) * 3600)
        exp = int(time.time()) + ttl_sec
        payload = f"admin:{exp}"
        sig = self._sign(payload)
        return f"{payload}.{sig}"

    def verify_token(self, token: str) -> bool:
        if not self.enabled:
            return True
        if not token or "." not in token:
            return False
        payload, sig = token.rsplit(".", 1)
        expected = self._sign(payload)
        if not hmac.compare_digest(sig, expected):
            return False
        parts = payload.split(":")
        if len(parts) != 2:
            return False
        try:
            exp = int(parts[1])
        except ValueError:
            return False
        return exp > int(time.time())

    def is_authenticated(self, request: Request) -> bool:
        if not self.enabled:
            return True
        cookie = request.cookies.get(SESSION_COOKIE_NAME, "")
        return self.verify_token(cookie)

    def check_rate_limit(self, client_key: str) -> None:
        now = time.time()
        bucket = self._failed_attempts.setdefault(client_key, deque())
        while bucket and now - bucket[0] > 60:
            bucket.popleft()
        if len(bucket) >= 10:
            raise HTTPException(status_code=429, detail="密码错误次数过多，请 1 分钟后再试")

    def verify_password(self, password: str, client_key: str) -> bool:
        if not self.enabled:
            return True
        self.check_rate_limit(client_key)
        ok = hmac.compare_digest(password or "", self.settings.web_admin_password)
        if not ok:
            self._failed_attempts.setdefault(client_key, deque()).append(time.time())
        else:
            self._failed_attempts.pop(client_key, None)
        return ok

    def set_cookie(self, response: Response) -> None:
        ttl_sec = max(3600, int(self.settings.web_session_ttl_hours) * 3600)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=self.issue_token(),
            max_age=ttl_sec,
            httponly=True,
            samesite="lax",
            path="/",
        )

    def clear_cookie(self, response: Response) -> None:
        response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")

    def require_auth(self, request: Request) -> None:
        if not self.is_authenticated(request):
            raise HTTPException(status_code=401, detail="请先登录 NAS Hub 控制台")
