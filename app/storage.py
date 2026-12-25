from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class RouteBinding:
    channel: str
    chat_id: str
    root_id: str = ""
    updated_at: float = 0.0


class HubStorage:
    """线程安全的轻量 SQLite 存储（路由绑定 / 上新去重 / 卡片交互会话 / 消息去重）。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS route_bindings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    root_id TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL,
                    UNIQUE(chat_id, root_id)
                );

                CREATE TABLE IF NOT EXISTS trending_seen (
                    item_key TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    title TEXT NOT NULL,
                    first_seen_at REAL NOT NULL,
                    last_pushed_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS card_sessions (
                    token TEXT PRIMARY KEY,
                    plugin TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS seen_messages (
                    message_id TEXT PRIMARY KEY,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS agent_sessions (
                    session_key TEXT PRIMARY KEY,
                    engine TEXT NOT NULL,
                    profile TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kv_store (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL,
                    source TEXT NOT NULL,
                    actor TEXT NOT NULL DEFAULT '',
                    action TEXT NOT NULL,
                    target TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ok',
                    summary TEXT NOT NULL DEFAULT '',
                    duration_ms INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_audit_logs_created_at ON audit_logs(created_at DESC);
                """
            )

    # ---------- 消息幂等去重 ----------

    def mark_message_seen(self, message_id: str, ttl_seconds: int = 86400) -> bool:
        """首次见到返回 True，重复消息返回 False。"""
        if not message_id:
            return True
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM seen_messages WHERE created_at < ?",
                (now - ttl_seconds,),
            )
            cur = conn.execute(
                "INSERT OR IGNORE INTO seen_messages (message_id, created_at) VALUES (?, ?)",
                (message_id, now),
            )
            return cur.rowcount > 0

    # ---------- 群 / 话题路由绑定 ----------

    def bind_route(self, channel: str, chat_id: str, root_id: str = "") -> RouteBinding:
        now = time.time()
        norm_channel = channel.strip().lower()
        norm_root = (root_id or "").strip()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO route_bindings (channel, chat_id, root_id, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(chat_id, root_id)
                DO UPDATE SET channel = excluded.channel, updated_at = excluded.updated_at
                """,
                (norm_channel, chat_id.strip(), norm_root, now),
            )
        return RouteBinding(
            channel=norm_channel,
            chat_id=chat_id.strip(),
            root_id=norm_root,
            updated_at=now,
        )

    def unbind_route(self, chat_id: str, root_id: str = "") -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM route_bindings WHERE chat_id = ? AND root_id = ?",
                (chat_id.strip(), (root_id or "").strip()),
            )
            return cur.rowcount > 0

    def resolve_channel(self, chat_id: str, root_id: str = "") -> str | None:
        """优先匹配话题 root_id，再兜底匹配整群 chat_id。"""
        norm_chat = (chat_id or "").strip()
        norm_root = (root_id or "").strip()
        with self._lock, self._connect() as conn:
            if norm_root:
                row = conn.execute(
                    "SELECT channel FROM route_bindings WHERE chat_id = ? AND root_id = ?",
                    (norm_chat, norm_root),
                ).fetchone()
                if row:
                    return str(row["channel"])
            row = conn.execute(
                "SELECT channel FROM route_bindings WHERE chat_id = ? AND root_id = ''",
                (norm_chat,),
            ).fetchone()
            return str(row["channel"]) if row else None

    def get_targets_for_channel(self, channel: str) -> list[RouteBinding]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT channel, chat_id, root_id, updated_at
                FROM route_bindings
                WHERE channel = ?
                ORDER BY updated_at DESC
                """,
                (channel.strip().lower(),),
            ).fetchall()
            return [
                RouteBinding(
                    channel=str(r["channel"]),
                    chat_id=str(r["chat_id"]),
                    root_id=str(r["root_id"]),
                    updated_at=float(r["updated_at"]),
                )
                for r in rows
            ]

    def list_routes(self) -> list[RouteBinding]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT channel, chat_id, root_id, updated_at FROM route_bindings ORDER BY channel, updated_at DESC"
            ).fetchall()
            return [
                RouteBinding(
                    channel=str(r["channel"]),
                    chat_id=str(r["chat_id"]),
                    root_id=str(r["root_id"]),
                    updated_at=float(r["updated_at"]),
                )
                for r in rows
            ]

    # ---------- 影视上新去重 ----------

    def filter_unseen_trending(
        self,
        item_keys: list[str],
        dedup_days: int = 14,
        now: float | None = None,
    ) -> set[str]:
        """返回在 dedup_days 内未推送过的 item_key 集合。"""
        if not item_keys:
            return set()
        ts = now if now is not None else time.time()
        cutoff = ts - max(dedup_days, 1) * 86400
        placeholders = ",".join("?" for _ in item_keys)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT item_key FROM trending_seen WHERE item_key IN ({placeholders}) AND last_pushed_at >= ?",
                [*item_keys, cutoff],
            ).fetchall()
        seen = {str(r["item_key"]) for r in rows}
        return {k for k in item_keys if k not in seen}

    def mark_trending_pushed(
        self,
        items: list[tuple[str, str, str]],
        now: float | None = None,
    ) -> None:
        """记录已推送条目：[(item_key, category, title), ...]。"""
        if not items:
            return
        ts = now if now is not None else time.time()
        with self._lock, self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO trending_seen (item_key, category, title, first_seen_at, last_pushed_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(item_key)
                DO UPDATE SET last_pushed_at = excluded.last_pushed_at, title = excluded.title
                """,
                [(key, cat, title, ts, ts) for key, cat, title in items],
            )

    # ---------- 卡片交互短时会话（避免飞书按钮 value 超长） ----------

    def create_session(
        self,
        plugin: str,
        payload: dict[str, Any],
        ttl_seconds: int = 7200,
    ) -> str:
        token = uuid.uuid4().hex[:12]
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM card_sessions WHERE expires_at < ?", (now,))
            conn.execute(
                "INSERT INTO card_sessions (token, plugin, payload_json, expires_at) VALUES (?, ?, ?, ?)",
                (token, plugin, json.dumps(payload, ensure_ascii=False), now + ttl_seconds),
            )
        return token

    def get_session(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        now = time.time()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json, expires_at FROM card_sessions WHERE token = ?",
                (token,),
            ).fetchone()
            if not row:
                return None
            if float(row["expires_at"]) < now:
                conn.execute("DELETE FROM card_sessions WHERE token = ?", (token,))
                return None
            return json.loads(str(row["payload_json"]))

    # ---------- Agent 会话与键值持久化 ----------

    def get_agent_session(self, session_key: str) -> dict[str, str] | None:
        if not session_key:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT engine, profile, session_id FROM agent_sessions WHERE session_key = ?",
                (session_key,),
            ).fetchone()
            if not row:
                return None
            return {
                "engine": str(row["engine"]),
                "profile": str(row["profile"]),
                "session_id": str(row["session_id"]),
            }

    def save_agent_session(
        self,
        session_key: str,
        *,
        engine: str,
        profile: str,
        session_id: str,
    ) -> None:
        if not session_key or not session_id:
            return
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO agent_sessions (session_key, engine, profile, session_id, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(session_key)
                DO UPDATE SET engine = excluded.engine, profile = excluded.profile,
                              session_id = excluded.session_id, updated_at = excluded.updated_at
                """,
                (session_key, engine, profile, session_id, now),
            )

    def clear_agent_session(self, session_key: str) -> bool:
        if not session_key:
            return False
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM agent_sessions WHERE session_key = ?",
                (session_key,),
            )
            return cur.rowcount > 0

    def get_kv(self, key: str, default: str = "") -> str:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM kv_store WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_kv(self, key: str, value: str) -> None:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kv_store (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key)
                DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, now),
            )

    def get_json_kv(self, key: str, default: Any = None) -> Any:
        raw = self.get_kv(key, "")
        if not raw:
            return default
        try:
            return json.loads(raw)
        except Exception:
            return default

    def set_json_kv(self, key: str, data: Any) -> None:
        self.set_kv(key, json.dumps(data, ensure_ascii=False))

    # ---------- 运维与 AI 审计流水 ----------

    def add_audit_log(
        self,
        *,
        source: str,
        action: str,
        target: str = "",
        status: str = "ok",
        summary: str = "",
        actor: str = "",
        duration_ms: int = 0,
        max_rows: int = 500,
    ) -> int:
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO audit_logs (created_at, source, actor, action, target, status, summary, duration_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    (source or "system")[:40],
                    (actor or "")[:80],
                    (action or "")[:64],
                    (target or "")[:160],
                    (status or "ok")[:24],
                    (summary or "")[:600],
                    max(0, int(duration_ms or 0)),
                ),
            )
            row_id = int(cur.lastrowid or 0)
            conn.execute(
                """
                DELETE FROM audit_logs
                WHERE id NOT IN (
                    SELECT id FROM audit_logs ORDER BY id DESC LIMIT ?
                )
                """,
                (max(50, max_rows),),
            )
            return row_id

    def list_audit_logs(self, limit: int = 80, source: str = "") -> list[dict[str, Any]]:
        lim = max(1, min(int(limit or 80), 300))
        with self._lock, self._connect() as conn:
            if source:
                rows = conn.execute(
                    """
                    SELECT id, created_at, source, actor, action, target, status, summary, duration_ms
                    FROM audit_logs
                    WHERE source = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (source, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, created_at, source, actor, action, target, status, summary, duration_ms
                    FROM audit_logs
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "created_at": float(r["created_at"]),
                    "source": str(r["source"]),
                    "actor": str(r["actor"]),
                    "action": str(r["action"]),
                    "target": str(r["target"]),
                    "status": str(r["status"]),
                    "summary": str(r["summary"]),
                    "duration_ms": int(r["duration_ms"]),
                }
                for r in rows
            ]
