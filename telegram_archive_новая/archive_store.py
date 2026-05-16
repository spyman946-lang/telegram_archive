"""Локальное хранилище архивов чатов (SQLite + файлы медиа)."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify(title: str) -> str:
    bad = '<>:"/\\|?*\x00'
    s = "".join(c for c in (title or "chat") if c not in bad).strip()
    s = re.sub(r"\s+", "_", s)
    s = re.sub(r"[^\w.\-]+", "", s, flags=re.UNICODE)
    return (s or "chat")[:80]


@dataclass
class ArchiveInfo:
    id: int
    slug: str
    chat_id: int
    title: str
    chat_type: str
    photo_rel: str | None
    message_count: int
    updated_at: str


class ArchiveStore:
    def __init__(self, root: Path) -> None:
        self.root = root.expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "archives.db"
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA cache_size=-80000")
        self._conn.execute("PRAGMA temp_store=MEMORY")
        self._conn.execute("PRAGMA mmap_size=268435456")
        self._lock = threading.RLock()
        self._init_schema()

    def close(self) -> None:
        self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS archives (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slug TEXT NOT NULL UNIQUE,
                chat_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                chat_type TEXT NOT NULL DEFAULT 'private',
                photo_rel TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_message_id INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                archive_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                date_utc TEXT NOT NULL,
                sender_id INTEGER,
                sender_name TEXT,
                sender_username TEXT,
                text TEXT,
                is_outgoing INTEGER NOT NULL DEFAULT 0,
                reply_to_msg_id INTEGER,
                media_type TEXT,
                media_rel TEXT,
                media_mime TEXT,
                media_width INTEGER,
                media_height INTEGER,
                media_duration REAL,
                thumb_rel TEXT,
                grouped_id INTEGER,
                FOREIGN KEY (archive_id) REFERENCES archives(id) ON DELETE CASCADE,
                UNIQUE (archive_id, message_id)
            );
            CREATE INDEX IF NOT EXISTS idx_messages_archive_date
                ON messages (archive_id, date_utc);
            CREATE TABLE IF NOT EXISTS senders (
                sender_id INTEGER PRIMARY KEY,
                first_name TEXT,
                last_name TEXT,
                username TEXT,
                avatar_rel TEXT
            );
            """
        )
        self._conn.commit()

    def archive_dir(self, slug: str) -> Path:
        d = self.root / slug
        d.mkdir(parents=True, exist_ok=True)
        (d / "media").mkdir(exist_ok=True)
        (d / "avatars").mkdir(exist_ok=True)
        return d

    def list_archives(self) -> list[ArchiveInfo]:
        rows = self._conn.execute(
            """
            SELECT a.*,
                   (SELECT COUNT(*) FROM messages m WHERE m.archive_id = a.id) AS msg_count
            FROM archives a
            ORDER BY a.updated_at DESC
            """
        ).fetchall()
        out: list[ArchiveInfo] = []
        for r in rows:
            out.append(
                ArchiveInfo(
                    id=int(r["id"]),
                    slug=str(r["slug"]),
                    chat_id=int(r["chat_id"]),
                    title=str(r["title"]),
                    chat_type=str(r["chat_type"]),
                    photo_rel=r["photo_rel"],
                    message_count=int(r["msg_count"]),
                    updated_at=str(r["updated_at"]),
                )
            )
        return out

    def get_archive_by_slug(self, slug: str) -> ArchiveInfo | None:
        r = self._conn.execute(
            """
            SELECT a.*,
                   (SELECT COUNT(*) FROM messages m WHERE m.archive_id = a.id) AS msg_count
            FROM archives a WHERE a.slug = ?
            """,
            (slug,),
        ).fetchone()
        if r is None:
            return None
        return ArchiveInfo(
            id=int(r["id"]),
            slug=str(r["slug"]),
            chat_id=int(r["chat_id"]),
            title=str(r["title"]),
            chat_type=str(r["chat_type"]),
            photo_rel=r["photo_rel"],
            message_count=int(r["msg_count"]),
            updated_at=str(r["updated_at"]),
        )

    def get_archive_id(self, slug: str) -> int | None:
        r = self._conn.execute("SELECT id FROM archives WHERE slug = ?", (slug,)).fetchone()
        return int(r["id"]) if r else None

    def upsert_archive(
        self,
        *,
        slug: str,
        chat_id: int,
        title: str,
        chat_type: str,
        photo_rel: str | None = None,
    ) -> int:
        now = _utc_now_iso()
        existing = self._conn.execute(
            "SELECT id FROM archives WHERE slug = ?", (slug,)
        ).fetchone()
        if existing:
            aid = int(existing["id"])
            self._conn.execute(
                """
                UPDATE archives
                SET title = ?, chat_type = ?, photo_rel = COALESCE(?, photo_rel), updated_at = ?
                WHERE id = ?
                """,
                (title, chat_type, photo_rel, now, aid),
            )
        else:
            cur = self._conn.execute(
                """
                INSERT INTO archives (slug, chat_id, title, chat_type, photo_rel, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (slug, chat_id, title, chat_type, photo_rel, now, now),
            )
            aid = int(cur.lastrowid)
        self._conn.commit()
        return aid

    def message_exists(self, archive_id: int, message_id: int) -> bool:
        with self._lock:
            r = self._conn.execute(
                "SELECT 1 FROM messages WHERE archive_id = ? AND message_id = ? LIMIT 1",
                (archive_id, message_id),
            ).fetchone()
        return r is not None

    def load_message_ids(self, archive_id: int) -> set[int]:
        """Все id сообщений архива — для быстрой проверки без запроса на каждое."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT message_id FROM messages WHERE archive_id = ?",
                (archive_id,),
            ).fetchall()
        return {int(r[0]) for r in rows}

    def commit(self) -> None:
        with self._lock:
            self._conn.commit()

    def insert_message(
        self,
        *,
        archive_id: int,
        message_id: int,
        date_utc: str,
        sender_id: int | None,
        sender_name: str | None,
        sender_username: str | None,
        text: str | None,
        is_outgoing: bool,
        reply_to_msg_id: int | None,
        media_type: str | None,
        media_rel: str | None,
        media_mime: str | None,
        media_width: int | None,
        media_height: int | None,
        media_duration: float | None,
        thumb_rel: str | None,
        grouped_id: int | None,
        commit: bool = True,
        touch_archive: bool = True,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO messages (
                    archive_id, message_id, date_utc, sender_id, sender_name, sender_username,
                    text, is_outgoing, reply_to_msg_id, media_type, media_rel, media_mime,
                    media_width, media_height, media_duration, thumb_rel, grouped_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    archive_id,
                    message_id,
                    date_utc,
                    sender_id,
                    sender_name,
                    sender_username,
                    text,
                    1 if is_outgoing else 0,
                    reply_to_msg_id,
                    media_type,
                    media_rel,
                    media_mime,
                    media_width,
                    media_height,
                    media_duration,
                    thumb_rel,
                    grouped_id,
                ),
            )
            if touch_archive:
                self._conn.execute(
                    """
                    UPDATE archives
                    SET updated_at = ?, last_message_id = MAX(COALESCE(last_message_id, 0), ?)
                    WHERE id = ?
                    """,
                    (_utc_now_iso(), message_id, archive_id),
                )
            if commit:
                self._conn.commit()

    def touch_archive(self, archive_id: int, last_message_id: int) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE archives
                SET updated_at = ?, last_message_id = MAX(COALESCE(last_message_id, 0), ?)
                WHERE id = ?
                """,
                (_utc_now_iso(), last_message_id, archive_id),
            )

    def insert_messages_batch(self, rows: list[tuple[Any, ...]]) -> None:
        """Пакетная вставка сообщений (один commit снаружи через commit())."""
        if not rows:
            return
        with self._lock:
            self._conn.executemany(
                """
                INSERT OR IGNORE INTO messages (
                    archive_id, message_id, date_utc, sender_id, sender_name, sender_username,
                    text, is_outgoing, reply_to_msg_id, media_type, media_rel, media_mime,
                    media_width, media_height, media_duration, thumb_rel, grouped_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            archive_id = int(rows[-1][0])
            last_mid = max(int(r[1]) for r in rows)
            self._conn.execute(
                """
                UPDATE archives
                SET updated_at = ?, last_message_id = MAX(COALESCE(last_message_id, 0), ?)
                WHERE id = ?
                """,
                (_utc_now_iso(), last_mid, archive_id),
            )

    def upsert_sender(
        self,
        *,
        sender_id: int,
        first_name: str | None,
        last_name: str | None,
        username: str | None,
        avatar_rel: str | None = None,
        commit: bool = True,
    ) -> None:
        with self._lock:
            self._conn.execute(
            """
            INSERT INTO senders (sender_id, first_name, last_name, username, avatar_rel)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(sender_id) DO UPDATE SET
                first_name = excluded.first_name,
                last_name = excluded.last_name,
                username = excluded.username,
                avatar_rel = COALESCE(excluded.avatar_rel, senders.avatar_rel)
            """,
            (sender_id, first_name, last_name, username, avatar_rel),
            )
            if commit:
                self._conn.commit()

    def fetch_messages(
        self,
        archive_id: int,
        *,
        before_id: int | None = None,
        limit: int = 80,
    ) -> list[dict[str, Any]]:
        params: list[Any] = [archive_id]
        where_extra = ""
        if before_id is not None:
            where_extra = " AND message_id < ?"
            params.append(before_id)
        params.append(limit)
        rows = self._conn.execute(
            f"""
            SELECT * FROM messages
            WHERE archive_id = ?{where_extra}
            ORDER BY message_id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        items = [dict(r) for r in reversed(rows)]
        return items

    def fetch_messages_page(
        self,
        archive_id: int,
        *,
        offset: int = 0,
        limit: int = 80,
    ) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT * FROM messages
            WHERE archive_id = ?
            ORDER BY message_id ASC
            LIMIT ? OFFSET ?
            """,
            (archive_id, limit, offset),
        ).fetchall()
        return [dict(r) for r in rows]

    def count_messages(self, archive_id: int) -> int:
        r = self._conn.execute(
            "SELECT COUNT(*) AS c FROM messages WHERE archive_id = ?", (archive_id,)
        ).fetchone()
        return int(r["c"]) if r else 0

    def max_message_id(self, archive_id: int) -> int | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT MAX(message_id) AS m FROM messages WHERE archive_id = ?",
                (archive_id,),
            ).fetchone()
        if r is None or r["m"] is None:
            return None
        return int(r["m"])

    def write_meta(self, slug: str, meta: dict[str, Any]) -> None:
        path = self.archive_dir(slug) / "meta.json"
        path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
