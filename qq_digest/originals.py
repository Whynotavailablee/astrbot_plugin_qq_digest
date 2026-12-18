"""原文库：按摘要条目类别保存可追溯的原文与元数据，独立 SQLite。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .config import PluginConfig
from .sources import SourceItem

SCHEMA_VERSION = "1"


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _enabled_category(kind: str, config: PluginConfig) -> bool:
    if kind == "at_all":
        return bool(config.store_original_at_all)
    if kind == "notice":
        return bool(config.store_original_notice)
    if kind == "file":
        return bool(config.store_original_file)
    if kind == "important":
        return bool(config.store_original_important)
    return False


def build_original_documents(
    *,
    digest_id: int,
    digest_items: list[dict[str, Any]],
    source_map: dict[str, SourceItem],
    config: PluginConfig,
    now: int,
) -> list[dict[str, Any]]:
    """根据摘要条目和来源生成待写入原文库的文档；同一条目内来源不重复。"""
    expires_at = int(now) + max(1, int(config.original_retention_days)) * 86400
    docs: list[dict[str, Any]] = []
    seen_sources: set[str] = set()
    for item in digest_items:
        kind = str(item.get("kind") or "other")
        if not _enabled_category(kind, config):
            continue
        source_ids = item.get("source_ids") or []
        if not isinstance(source_ids, list):
            continue
        for source_id in source_ids:
            sid = str(source_id)
            if sid in seen_sources:
                continue
            source = source_map.get(sid)
            if source is None:
                continue
            seen_sources.add(sid)
            if source.source_type == "message":
                meta = {
                    "at_all": bool(source.at_all),
                    "image_count": int(source.image_count),
                    "file_metas": source.file_metas,
                    "reply_meta": source.reply_meta,
                }
            elif source.source_type == "notice":
                meta = {
                    "notice_action": source.notice_action,
                    "notice_publish_time": int(source.notice_publish_time),
                }
            else:
                meta = {"file_meta": source.file_meta or {}}
            docs.append(
                {
                    "digest_id": int(digest_id),
                    "platform_id": source.platform_id,
                    "group_id": source.group_id,
                    "group_name": source.group_name,
                    "source_id": sid,
                    "source_key": f"{source.source_type}:{source.row_id}",
                    "source_type": source.source_type,
                    "category": kind,
                    "title": str(item.get("title") or ""),
                    "summary": str(item.get("summary") or ""),
                    "start_time": str(item.get("start_time") or ""),
                    "end_time": str(item.get("end_time") or ""),
                    "location": str(item.get("location") or ""),
                    "event_time": int(source.display_time or source.event_time or 0),
                    "sender_id": str(source.sender_id or ""),
                    "sender_name": str(source.sender or ""),
                    "content_text": str(source.text or ""),
                    "meta_json": _json(meta),
                    "captured_at": int(now),
                    "expires_at": expires_at,
                },
            )
    return docs


class OriginalStore:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=5000")
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            pass
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._create_schema()

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass

    @contextmanager
    def _tx(self) -> Iterator[None]:
        if self.conn.in_transaction:
            yield
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def _create_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS original_docs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                digest_id INTEGER NOT NULL,
                platform_id TEXT NOT NULL DEFAULT '',
                group_id TEXT NOT NULL DEFAULT '',
                group_name TEXT NOT NULL DEFAULT '',
                source_id TEXT NOT NULL,
                source_key TEXT NOT NULL,
                source_type TEXT NOT NULL,
                category TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL DEFAULT '',
                start_time TEXT NOT NULL DEFAULT '',
                end_time TEXT NOT NULL DEFAULT '',
                location TEXT NOT NULL DEFAULT '',
                event_time INTEGER NOT NULL DEFAULT 0,
                sender_id TEXT NOT NULL DEFAULT '',
                sender_name TEXT NOT NULL DEFAULT '',
                content_text TEXT NOT NULL DEFAULT '',
                meta_json TEXT NOT NULL DEFAULT '{}',
                captured_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                UNIQUE (digest_id, source_id)
            );
            CREATE INDEX IF NOT EXISTS idx_original_digest ON original_docs(digest_id);
            CREATE INDEX IF NOT EXISTS idx_original_expiry ON original_docs(expires_at);
            """
        )
        self.conn.commit()

    def save_documents(self, docs: list[dict[str, Any]]) -> int:
        if not docs:
            return 0
        with self._tx():
            for doc in docs:
                self.conn.execute(
                    """
                    INSERT INTO original_docs(
                        digest_id, platform_id, group_id, group_name, source_id,
                        source_key, source_type, category, title, summary,
                        start_time, end_time, location, event_time, sender_id,
                        sender_name, content_text, meta_json, captured_at, expires_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(digest_id, source_id) DO UPDATE SET
                        platform_id = excluded.platform_id,
                        group_id = excluded.group_id,
                        group_name = excluded.group_name,
                        source_key = excluded.source_key,
                        source_type = excluded.source_type,
                        category = excluded.category,
                        title = excluded.title,
                        summary = excluded.summary,
                        start_time = excluded.start_time,
                        end_time = excluded.end_time,
                        location = excluded.location,
                        event_time = excluded.event_time,
                        sender_id = excluded.sender_id,
                        sender_name = excluded.sender_name,
                        content_text = excluded.content_text,
                        meta_json = excluded.meta_json,
                        captured_at = excluded.captured_at,
                        expires_at = excluded.expires_at
                    """,
                    (
                        int(doc["digest_id"]),
                        str(doc.get("platform_id") or ""),
                        str(doc.get("group_id") or ""),
                        str(doc.get("group_name") or ""),
                        str(doc["source_id"]),
                        str(doc.get("source_key") or ""),
                        str(doc.get("source_type") or ""),
                        str(doc.get("category") or ""),
                        str(doc.get("title") or ""),
                        str(doc.get("summary") or ""),
                        str(doc.get("start_time") or ""),
                        str(doc.get("end_time") or ""),
                        str(doc.get("location") or ""),
                        int(doc.get("event_time") or 0),
                        str(doc.get("sender_id") or ""),
                        str(doc.get("sender_name") or ""),
                        str(doc.get("content_text") or ""),
                        str(doc.get("meta_json") or "{}"),
                        int(doc.get("captured_at") or 0),
                        int(doc.get("expires_at") or 0),
                    ),
                )
        return len(docs)

    def list_for_digest(self, digest_id: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM original_docs WHERE digest_id = ? ORDER BY id",
            (int(digest_id),),
        ).fetchall()
        return [dict(row) for row in rows]

    def count_for_digest(self, digest_id: int) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM original_docs WHERE digest_id = ?",
            (int(digest_id),),
        ).fetchone()
        return int(row["c"] or 0)

    def list_all(self) -> list[dict[str, Any]]:
        """按入库顺序返回全部原文记录，供只读导出使用。"""
        rows = self.conn.execute(
            "SELECT * FROM original_docs ORDER BY digest_id, id",
        ).fetchall()
        return [dict(row) for row in rows]

    def delete_expired(self, now: int, protected_digest_ids: list[int] | None = None) -> int:
        protected = [int(value) for value in (protected_digest_ids or [])]
        with self._tx():
            if protected:
                placeholders = ",".join("?" for _ in protected)
                cur = self.conn.execute(
                    f"DELETE FROM original_docs WHERE expires_at < ? "
                    f"AND digest_id NOT IN ({placeholders})",
                    (int(now), *protected),
                )
            else:
                cur = self.conn.execute(
                    "DELETE FROM original_docs WHERE expires_at < ?",
                    (int(now),),
                )
            return cur.rowcount or 0

    def total_count(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) AS c FROM original_docs").fetchone()
        return int(row["c"] or 0)
