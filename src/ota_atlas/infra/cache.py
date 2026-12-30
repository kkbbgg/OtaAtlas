"""SQLite storage: query cache, history and small key/value state."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..core.models import utcnow

_SCHEMA = """
CREATE TABLE IF NOT EXISTS query_cache (
    key TEXT PRIMARY KEY,
    adapter_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    brand TEXT,
    model TEXT,
    region TEXT,
    branch TEXT,
    version TEXT,
    summary TEXT,
    payload TEXT
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    # ------------------------------------------------------------------ cache
    def get_cache(self, key: str, *, now: datetime | None = None) -> dict[str, Any] | None:
        current = now or utcnow()
        with self._connect() as conn:
            row = conn.execute("SELECT payload, expires_at FROM query_cache WHERE key = ?", (key,)).fetchone()
        if row is None:
            return None
        expires = datetime.fromisoformat(row["expires_at"])
        if expires <= current:
            return None
        return json.loads(row["payload"])

    def set_cache(self, key: str, adapter_id: str, payload: Any, ttl_seconds: int) -> None:
        now = utcnow()
        expires = now + timedelta(seconds=max(0, ttl_seconds))
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO query_cache(key, adapter_id, payload, created_at, expires_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET adapter_id=excluded.adapter_id, payload=excluded.payload, "
                "created_at=excluded.created_at, expires_at=excluded.expires_at",
                (key, adapter_id, json.dumps(payload, ensure_ascii=False), _iso(now), _iso(expires)),
            )

    def cache_stats(self) -> dict[str, int]:
        now = _iso(utcnow())
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) AS c FROM query_cache").fetchone()["c"]
            valid = conn.execute("SELECT COUNT(*) AS c FROM query_cache WHERE expires_at > ?", (now,)).fetchone()["c"]
        return {"total": int(total), "valid": int(valid), "expired": int(total - valid)}

    def clear_cache(self) -> int:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM query_cache")
            return int(cursor.rowcount or 0)

    # ---------------------------------------------------------------- history
    def add_history(
        self,
        *,
        kind: str,
        summary: str,
        brand: str | None = None,
        model: str | None = None,
        region: str | None = None,
        branch: str | None = None,
        version: str | None = None,
        payload: Any = None,
    ) -> int:
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO history(created_at, kind, brand, model, region, branch, version, summary, payload) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    _iso(utcnow()),
                    kind,
                    brand,
                    model,
                    region,
                    branch,
                    version,
                    summary,
                    json.dumps(payload, ensure_ascii=False) if payload is not None else None,
                ),
            )
            return int(cursor.lastrowid)

    def list_history(self, limit: int = 20, kind: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT id, created_at, kind, brand, model, region, branch, version, summary FROM history"
        params: list[Any] = []
        if kind:
            query += " WHERE kind = ?"
            params.append(kind)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, limit))
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def clear_history(self) -> int:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM history")
            return int(cursor.rowcount or 0)

    def prune_history(self, retention_days: int) -> int:
        if retention_days <= 0:
            return 0
        cutoff = _iso(utcnow() - timedelta(days=retention_days))
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM history WHERE created_at < ?", (cutoff,))
            return int(cursor.rowcount or 0)

    # --------------------------------------------------------------------- kv
    def set_kv(self, key: str, value: Any) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO kv(key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, json.dumps(value, ensure_ascii=False), _iso(utcnow())),
            )

    def get_kv(self, key: str) -> Any | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else None
