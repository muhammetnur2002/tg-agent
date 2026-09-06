"""SQLite-хранилище: что уже видели, черновики, очередь публикации."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_LOCK = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS seen_items (
    url_hash   TEXT PRIMARY KEY,
    title_norm TEXT NOT NULL,
    title      TEXT NOT NULL,
    url        TEXT NOT NULL,
    source     TEXT NOT NULL,
    first_seen TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_seen_first ON seen_items(first_seen);

CREATE TABLE IF NOT EXISTS posts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    kind          TEXT NOT NULL,             -- news | pain | personal
    topic         TEXT,
    language      TEXT NOT NULL DEFAULT 'ru',
    text          TEXT NOT NULL,
    photo_file_id TEXT,
    photo_url     TEXT,
    source_name   TEXT,
    source_url    TEXT,
    score         INTEGER DEFAULT 0,
    status        TEXT NOT NULL,             -- pending | approved | published | rejected
    meta          TEXT,                      -- JSON: angle, pain, исходный заголовок
    created_at    TEXT NOT NULL,
    published_at  TEXT,
    mod_msg_id    INTEGER,
    mod_is_photo  INTEGER DEFAULT 0,         -- карточку модерации отправили с фото
    channel_msg_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_posts_status ON posts(status);

CREATE TABLE IF NOT EXISTS pain_usage (
    pain      TEXT PRIMARY KEY,
    topic     TEXT NOT NULL,
    last_used TEXT
);

CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


class DB:
    def __init__(self, path: Path):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with _LOCK:
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    # ---------- служебное ----------
    def close(self) -> None:
        """Windows не даёт удалить файл, пока соединение открыто — закрываем явно."""
        with _LOCK:
            try:
                self.conn.close()
            except Exception:  # noqa: BLE001
                pass

    def __enter__(self) -> "DB":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with _LOCK:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

    def _all(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with _LOCK:
            return self.conn.execute(sql, params).fetchall()

    def _one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        with _LOCK:
            return self.conn.execute(sql, params).fetchone()

    # ---------- дедупликация новостей ----------
    def is_seen(self, url_hash: str) -> bool:
        return self._one("SELECT 1 FROM seen_items WHERE url_hash = ?", (url_hash,)) is not None

    def recent_titles(self, days: int = 14, limit: int = 500) -> list[str]:
        since = (datetime.utcnow() - timedelta(days=days)).isoformat()
        rows = self._all(
            "SELECT title_norm FROM seen_items WHERE first_seen > ? "
            "ORDER BY first_seen DESC LIMIT ?",
            (since, limit),
        )
        return [r["title_norm"] for r in rows]

    def mark_seen(self, url_hash: str, title_norm: str, title: str, url: str, source: str) -> None:
        self._exec(
            "INSERT OR IGNORE INTO seen_items "
            "(url_hash, title_norm, title, url, source, first_seen) VALUES (?,?,?,?,?,?)",
            (url_hash, title_norm, title, url, source, datetime.utcnow().isoformat()),
        )

    def cleanup(self, days: int = 60) -> None:
        since = (datetime.utcnow() - timedelta(days=days)).isoformat()
        self._exec("DELETE FROM seen_items WHERE first_seen < ?", (since,))

    # ---------- посты ----------
    def add_post(
        self,
        kind: str,
        text: str,
        *,
        topic: str | None = None,
        language: str = "ru",
        photo_file_id: str | None = None,
        photo_url: str | None = None,
        source_name: str | None = None,
        source_url: str | None = None,
        score: int = 0,
        meta: dict[str, Any] | None = None,
        status: str = "pending",
    ) -> int:
        cur = self._exec(
            "INSERT INTO posts (kind, topic, language, text, photo_file_id, photo_url,"
            " source_name, source_url, score, status, meta, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                kind,
                topic,
                language,
                text,
                photo_file_id,
                photo_url,
                source_name,
                source_url,
                score,
                status,
                json.dumps(meta or {}, ensure_ascii=False),
                datetime.utcnow().isoformat(),
            ),
        )
        return int(cur.lastrowid)

    def get_post(self, post_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM posts WHERE id = ?", (post_id,))

    def update_post(self, post_id: int, **fields: Any) -> None:
        if not fields:
            return
        if "meta" in fields and isinstance(fields["meta"], dict):
            fields["meta"] = json.dumps(fields["meta"], ensure_ascii=False)
        sets = ", ".join(f"{k} = ?" for k in fields)
        self._exec(f"UPDATE posts SET {sets} WHERE id = ?", (*fields.values(), post_id))

    def next_approved(self) -> sqlite3.Row | None:
        return self._one(
            "SELECT * FROM posts WHERE status = 'approved' ORDER BY score DESC, id ASC LIMIT 1"
        )

    def count_status(self, status: str) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM posts WHERE status = ?", (status,))
        return int(row["n"]) if row else 0

    def published_today(self, tz) -> int:
        """Все отметки времени в базе — наивный UTC, приводим границу суток к нему же."""
        local_midnight = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
        start_utc = local_midnight.astimezone(timezone.utc).replace(tzinfo=None)
        row = self._one(
            "SELECT COUNT(*) AS n FROM posts WHERE status = 'published' AND published_at > ?",
            (start_utc.isoformat(),),
        )
        return int(row["n"]) if row else 0

    def recent_posts(self, limit: int = 20) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM posts WHERE status = 'published' ORDER BY published_at DESC LIMIT ?",
            (limit,),
        )

    def topic_counts(self, days: int = 7) -> dict[str, int]:
        since = (datetime.utcnow() - timedelta(days=days)).isoformat()
        rows = self._all(
            "SELECT topic, COUNT(*) AS n FROM posts "
            "WHERE status = 'published' AND published_at > ? GROUP BY topic",
            (since,),
        )
        return {r["topic"] or "-": int(r["n"]) for r in rows}

    def last_published_texts(self, limit: int = 10) -> list[str]:
        rows = self._all(
            "SELECT text FROM posts WHERE status = 'published' ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        return [r["text"] for r in rows]

    # ---------- боли ----------
    def pick_pain(self, topic: str, candidates: list[str]) -> str | None:
        """Берём боль, которую дольше всего не использовали (или ни разу)."""
        if not candidates:
            return None
        with _LOCK:
            for pain in candidates:
                self.conn.execute(
                    "INSERT OR IGNORE INTO pain_usage (pain, topic, last_used) VALUES (?,?,NULL)",
                    (pain, topic),
                )
            self.conn.commit()
        placeholders = ",".join("?" * len(candidates))
        row = self._one(
            f"SELECT pain FROM pain_usage WHERE pain IN ({placeholders}) "
            "ORDER BY (last_used IS NOT NULL), last_used ASC LIMIT 1",
            tuple(candidates),
        )
        return row["pain"] if row else None

    def mark_pain_used(self, pain: str) -> None:
        self._exec(
            "UPDATE pain_usage SET last_used = ? WHERE pain = ?",
            (datetime.utcnow().isoformat(), pain),
        )

    def add_pain(self, topic: str, pain: str) -> None:
        self._exec(
            "INSERT OR IGNORE INTO pain_usage (pain, topic, last_used) VALUES (?,?,NULL)",
            (pain, topic),
        )

    def extra_pains(self, topic: str) -> list[str]:
        rows = self._all("SELECT pain FROM pain_usage WHERE topic = ?", (topic,))
        return [r["pain"] for r in rows]

    # ---------- key-value состояние ----------
    def get_state(self, key: str, default: str = "") -> str:
        row = self._one("SELECT value FROM state WHERE key = ?", (key,))
        return row["value"] if row else default

    def set_state(self, key: str, value: str) -> None:
        self._exec(
            "INSERT INTO state (key, value) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
