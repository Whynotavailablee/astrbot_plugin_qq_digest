"""SQLite 持久化层：消息、公告快照/事件、群文件、摘要与发送箱。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator

from .normalize import FileUpload, NormalizedMessage
from .timeutil import normalize_timestamp

SCHEMA_VERSION = "2"


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _limited_json(value: Any, limit: int = 50000) -> str:
    text = _json(value)
    if len(text) <= limit:
        return text
    return _json({"_truncated": True, "length": len(text)})


def _notice_images(message: Any) -> list[dict[str, Any]]:
    message = message if isinstance(message, dict) else {}
    images = message.get("images")
    if images is None:
        images = message.get("image")
    if not isinstance(images, list):
        images = []
    result: list[dict[str, Any]] = []
    for image in images:
        if isinstance(image, dict):
            result.append(
                {
                    "id": str(image.get("id", "")),
                    "width": image.get("width"),
                    "height": image.get("height"),
                },
            )
        else:
            result.append({"id": str(image)})
    return result


def _notice_hash(text: str, images: list[dict[str, Any]]) -> str:
    payload = _json({"text": text, "images": images})
    return hashlib.sha1(payload.encode("utf-8", "replace")).hexdigest()


class Database:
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
        # executescript 会隐式提交，因此不要放进 _tx()。
        if True:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform_id TEXT NOT NULL,
                    group_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    source_key TEXT NOT NULL UNIQUE,
                    self_id TEXT NOT NULL DEFAULT '',
                    group_name TEXT NOT NULL DEFAULT '',
                    sender_id TEXT NOT NULL DEFAULT '',
                    sender_nickname TEXT NOT NULL DEFAULT '',
                    sender_card TEXT NOT NULL DEFAULT '',
                    event_time INTEGER NOT NULL,
                    received_at INTEGER NOT NULL,
                    text TEXT NOT NULL DEFAULT '',
                    at_all INTEGER NOT NULL DEFAULT 0,
                    has_file INTEGER NOT NULL DEFAULT 0,
                    image_count INTEGER NOT NULL DEFAULT 0,
                    file_meta_json TEXT NOT NULL DEFAULT '[]',
                    image_meta_json TEXT NOT NULL DEFAULT '[]',
                    reply_json TEXT,
                    raw_json TEXT,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_time ON messages(event_time);
                CREATE INDEX IF NOT EXISTS idx_messages_group_time ON messages(group_id, event_time);

                CREATE TABLE IF NOT EXISTS group_state (
                    platform_id TEXT NOT NULL,
                    group_id TEXT NOT NULL,
                    group_name TEXT NOT NULL DEFAULT '',
                    self_id TEXT NOT NULL DEFAULT '',
                    notices_initialized INTEGER NOT NULL DEFAULT 0,
                    files_initialized INTEGER NOT NULL DEFAULT 0,
                    last_notice_poll_at INTEGER,
                    last_file_poll_at INTEGER,
                    last_notice_poll_error TEXT NOT NULL DEFAULT '',
                    last_file_poll_error TEXT NOT NULL DEFAULT '',
                    updated_at INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (platform_id, group_id)
                );

                CREATE TABLE IF NOT EXISTS notice_snapshots (
                    platform_id TEXT NOT NULL,
                    group_id TEXT NOT NULL,
                    notice_id TEXT NOT NULL,
                    sender_id TEXT NOT NULL DEFAULT '',
                    content_text TEXT NOT NULL DEFAULT '',
                    content_hash TEXT NOT NULL,
                    images_json TEXT NOT NULL DEFAULT '[]',
                    publish_time INTEGER NOT NULL DEFAULT 0,
                    first_seen_at INTEGER NOT NULL,
                    last_seen_at INTEGER NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (platform_id, group_id, notice_id)
                );

                CREATE TABLE IF NOT EXISTS notice_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_key TEXT NOT NULL UNIQUE,
                    platform_id TEXT NOT NULL,
                    group_id TEXT NOT NULL,
                    notice_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    event_time INTEGER NOT NULL,
                    observed_at INTEGER NOT NULL,
                    content_hash TEXT NOT NULL,
                    content_text TEXT NOT NULL DEFAULT '',
                    images_json TEXT NOT NULL DEFAULT '[]',
                    publish_time INTEGER NOT NULL DEFAULT 0,
                    sender_id TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_notice_events_time ON notice_events(event_time);
                CREATE INDEX IF NOT EXISTS idx_notice_events_group_time ON notice_events(group_id, event_time);

                CREATE TABLE IF NOT EXISTS files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform_id TEXT NOT NULL,
                    group_id TEXT NOT NULL,
                    group_name TEXT NOT NULL DEFAULT '',
                    fingerprint TEXT NOT NULL,
                    file_id TEXT NOT NULL DEFAULT '',
                    busid TEXT NOT NULL DEFAULT '',
                    file_name TEXT NOT NULL,
                    file_size INTEGER NOT NULL DEFAULT 0,
                    uploader TEXT NOT NULL DEFAULT '',
                    uploader_name TEXT NOT NULL DEFAULT '',
                    upload_time INTEGER,
                    event_time INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT '',
                    message_source_key TEXT,
                    first_seen_at INTEGER NOT NULL,
                    last_seen_at INTEGER NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    UNIQUE (platform_id, group_id, fingerprint)
                );
                CREATE INDEX IF NOT EXISTS idx_files_event_time ON files(event_time);
                CREATE INDEX IF NOT EXISTS idx_files_lookup
                    ON files(platform_id, group_id, file_name, file_size, uploader);

                CREATE TABLE IF NOT EXISTS digests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    window_start INTEGER NOT NULL,
                    window_end INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    overview TEXT NOT NULL DEFAULT '',
                    items_json TEXT NOT NULL DEFAULT '[]',
                    rendered_text TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    provider_id TEXT NOT NULL DEFAULT '',
                    prompt_version TEXT NOT NULL DEFAULT '',
                    source_count INTEGER NOT NULL DEFAULT 0,
                    mandatory_count INTEGER NOT NULL DEFAULT 0,
                    parts_count INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    sent_at INTEGER,
                    items_purged_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS digest_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    digest_id INTEGER NOT NULL,
                    item_index INTEGER NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'other',
                    priority INTEGER NOT NULL DEFAULT 4,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    source_ids_json TEXT NOT NULL DEFAULT '[]',
                    source_key TEXT NOT NULL DEFAULT '',
                    source_type TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    UNIQUE (digest_id, item_index),
                    FOREIGN KEY (digest_id) REFERENCES digests(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_digest_items_digest ON digest_items(digest_id, item_index);
                CREATE TABLE IF NOT EXISTS digest_parts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    digest_id INTEGER NOT NULL,
                    part_index INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    sent INTEGER NOT NULL DEFAULT 0,
                    sent_at INTEGER,
                    receipt_json TEXT,
                    message_id TEXT,
                    UNIQUE (digest_id, part_index),
                    FOREIGN KEY (digest_id) REFERENCES digests(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_digest_parts_digest ON digest_parts(digest_id, part_index);
                """
            )
            self._migrate_columns()
            self._migrate_legacy_digest_items()
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (SCHEMA_VERSION,),
            )
            self.conn.commit()

    def _columns(self, table: str) -> set[str]:
        return {
            str(row["name"])
            for row in self.conn.execute(f"PRAGMA table_info({table})").fetchall()
        }

    def _migrate_columns(self) -> None:
        """兼容 0.1.x 数据库：只做加列，不破坏旧数据。"""
        if "items_purged_at" not in self._columns("digests"):
            self.conn.execute("ALTER TABLE digests ADD COLUMN items_purged_at INTEGER")
        if "message_id" not in self._columns("digest_parts"):
            self.conn.execute("ALTER TABLE digest_parts ADD COLUMN message_id TEXT")

    def _migrate_legacy_digest_items(self) -> None:
        """把旧版 digests.items_json 复制到 digest_items；旧数据无原文快照。"""
        rows = self.conn.execute(
            "SELECT id, items_json, created_at FROM digests "
            "WHERE items_json IS NOT NULL AND items_json <> '' AND items_json <> '[]'",
        ).fetchall()
        for row in rows:
            existing = self.conn.execute(
                "SELECT 1 FROM digest_items WHERE digest_id = ? LIMIT 1",
                (int(row["id"]),),
            ).fetchone()
            if existing:
                continue
            try:
                items = json.loads(row["items_json"] or "[]")
            except (TypeError, ValueError):
                continue
            if not isinstance(items, list):
                continue
            for index, item in enumerate(items):
                if not isinstance(item, dict):
                    continue
                payload = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
                source_ids = item.get("source_ids") if isinstance(item.get("source_ids"), list) else []
                self.conn.execute(
                    """
                    INSERT OR IGNORE INTO digest_items(
                        digest_id, item_index, kind, priority, payload_json,
                        source_ids_json, source_key, source_type, created_at
                    ) VALUES(?, ?, ?, ?, ?, ?, '', 'legacy', ?)
                    """,
                    (
                        int(row["id"]),
                        index,
                        str(item.get("kind") or "other"),
                        int(item.get("priority") or 4),
                        payload,
                        json.dumps(source_ids, ensure_ascii=False),
                        int(row["created_at"] or 0),
                    ),
                )

    # ------------------------------------------------------------------ state
    def get_state(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_state(self, key: str, value: Any) -> None:
        with self._tx():
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    def delete_state(self, key: str) -> None:
        with self._tx():
            self.conn.execute("DELETE FROM meta WHERE key = ?", (key,))

    def get_cursor(self) -> int | None:
        raw = self.get_state("last_success_end")
        if raw is None:
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    def init_cursor(self, now: int) -> int:
        current = self.get_cursor()
        if current is not None:
            return current
        with self._tx():
            self.conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('last_success_end', ?)",
                (str(int(now)),),
            )
        return int(now)

    def set_cursor(self, ts: int) -> None:
        self.set_state("last_success_end", int(ts))

    # -------------------------------------------------------------- messages
    def insert_message(self, message: NormalizedMessage, now: int) -> bool:
        sql = """
            INSERT OR IGNORE INTO messages(
                platform_id, group_id, message_id, source_key, self_id, group_name,
                sender_id, sender_nickname, sender_card, event_time, received_at,
                text, at_all, has_file, image_count, file_meta_json, image_meta_json,
                reply_json, raw_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        params = (
            message.platform_id,
            message.group_id,
            message.message_id,
            message.source_key,
            message.self_id,
            message.group_name,
            message.sender_id,
            message.sender_nickname,
            message.sender_card,
            int(message.event_time),
            int(now),
            message.text,
            1 if message.at_all else 0,
            1 if message.has_file else 0,
            int(message.image_count),
            _json(message.file_meta),
            _json(message.image_meta),
            _json(message.reply_meta) if message.reply_meta is not None else None,
            _limited_json(message.raw_json),
            int(now),
        )
        with self._tx():
            cur = self.conn.execute(sql, params)
            inserted = cur.rowcount > 0
            if not inserted:
                self.conn.execute(
                    """
                    UPDATE messages SET
                        group_name = CASE WHEN group_name = '' THEN ? ELSE group_name END,
                        self_id = CASE WHEN self_id = '' THEN ? ELSE self_id END,
                        sender_nickname = CASE WHEN sender_nickname = '' THEN ? ELSE sender_nickname END,
                        sender_card = CASE WHEN sender_card = '' THEN ? ELSE sender_card END
                    WHERE source_key = ?
                    """,
                    (
                        message.group_name,
                        message.self_id,
                        message.sender_nickname,
                        message.sender_card,
                        message.source_key,
                    ),
                )
        return inserted

    def message_exists(self, source_key: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM messages WHERE source_key = ? LIMIT 1",
            (source_key,),
        ).fetchone()
        return row is not None

    # ---------------------------------------------------------- group state
    def ensure_group_state(
        self,
        platform_id: str,
        group_id: str,
        group_name: str = "",
        self_id: str = "",
        now: int | None = None,
    ) -> None:
        now = int(now if now is not None else time.time())
        with self._tx():
            self.conn.execute(
                """
                INSERT INTO group_state(platform_id, group_id, group_name, self_id, updated_at)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(platform_id, group_id) DO UPDATE SET
                    group_name = CASE WHEN excluded.group_name <> '' THEN excluded.group_name ELSE group_state.group_name END,
                    self_id = CASE WHEN excluded.self_id <> '' THEN excluded.self_id ELSE group_state.self_id END,
                    updated_at = excluded.updated_at
                """,
                (platform_id, str(group_id), group_name, self_id, now),
            )

    def get_group_state(self, platform_id: str, group_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM group_state WHERE platform_id = ? AND group_id = ?",
            (platform_id, str(group_id)),
        ).fetchone()
        return dict(row) if row else None

    def get_group_state_any(self, group_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM group_state WHERE group_id = ? ORDER BY updated_at DESC LIMIT 1",
            (str(group_id),),
        ).fetchone()
        return dict(row) if row else None

    def set_group_poll_result(
        self,
        platform_id: str,
        group_id: str,
        *,
        now: int,
        notice_ok: bool | None,
        file_ok: bool | None,
        notice_error: str = "",
        file_error: str = "",
    ) -> None:
        with self._tx():
            self.conn.execute(
                """
                INSERT INTO group_state(platform_id, group_id, updated_at) VALUES(?, ?, ?)
                ON CONFLICT(platform_id, group_id) DO NOTHING
                """,
                (platform_id, str(group_id), int(now)),
            )
            if notice_ok is not None:
                self.conn.execute(
                    """
                    UPDATE group_state SET last_notice_poll_at = ?,
                        last_notice_poll_error = ?, updated_at = ?
                    WHERE platform_id = ? AND group_id = ?
                    """,
                    (
                        int(now) if notice_ok else None,
                        notice_error,
                        int(now),
                        platform_id,
                        str(group_id),
                    ),
                )
            if file_ok is not None:
                self.conn.execute(
                    """
                    UPDATE group_state SET last_file_poll_at = ?,
                        last_file_poll_error = ?, updated_at = ?
                    WHERE platform_id = ? AND group_id = ?
                    """,
                    (
                        int(now) if file_ok else None,
                        file_error,
                        int(now),
                        platform_id,
                        str(group_id),
                    ),
                )

    def mark_notices_initialized(self, platform_id: str, group_id: str) -> None:
        with self._tx():
            self.conn.execute(
                "UPDATE group_state SET notices_initialized = 1 WHERE platform_id = ? AND group_id = ?",
                (platform_id, str(group_id)),
            )

    def mark_files_initialized(self, platform_id: str, group_id: str) -> None:
        with self._tx():
            self.conn.execute(
                "UPDATE group_state SET files_initialized = 1 WHERE platform_id = ? AND group_id = ?",
                (platform_id, str(group_id)),
            )

    # ------------------------------------------------------------- notices
    def sync_notice_snapshot(
        self,
        platform_id: str,
        group_id: str,
        notices: Iterable[Any],
        observed_at: int,
    ) -> list[dict[str, Any]]:
        """按快照差异生成公告事件；首次同步只建基线。返回新生成的事件。"""
        group_id = str(group_id)
        observed_at = int(observed_at)
        self.ensure_group_state(platform_id, group_id, now=observed_at)
        state = self.get_group_state(platform_id, group_id)
        initial = not bool(state and state.get("notices_initialized"))
        events: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        with self._tx():
            existing = {
                row["notice_id"]: dict(row)
                for row in self.conn.execute(
                    "SELECT * FROM notice_snapshots WHERE platform_id = ? AND group_id = ?",
                    (platform_id, group_id),
                ).fetchall()
            }

            for item in notices:
                if not isinstance(item, dict):
                    continue
                notice_id = str(item.get("notice_id") or item.get("id") or "").strip()
                if not notice_id:
                    continue
                seen_ids.add(notice_id)
                message = item.get("message") if isinstance(item.get("message"), dict) else {}
                text = str(message.get("text") or "")
                images = _notice_images(message)
                content_hash = _notice_hash(text, images)
                sender_id = str(item.get("sender_id") or "")
                publish_raw = item.get("publish_time")
                publish_time = (
                    normalize_timestamp(publish_raw, fallback=0) if publish_raw else 0
                )
                old = existing.get(notice_id)

                if old is None:
                    self.conn.execute(
                        """
                        INSERT INTO notice_snapshots(
                            platform_id, group_id, notice_id, sender_id, content_text,
                            content_hash, images_json, publish_time, first_seen_at,
                            last_seen_at, active
                        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                        """,
                        (
                            platform_id,
                            group_id,
                            notice_id,
                            sender_id,
                            text,
                            content_hash,
                            _json(images),
                            publish_time,
                            observed_at,
                            observed_at,
                        ),
                    )
                    if not initial:
                        self._insert_notice_event(
                            platform_id,
                            group_id,
                            notice_id,
                            "published",
                            observed_at,
                            content_hash,
                            text,
                            images,
                            publish_time,
                            sender_id,
                            observed_at,
                        )
                        events.append({"notice_id": notice_id, "action": "published"})
                else:
                    changed = old["content_hash"] != content_hash
                    was_active = bool(old["active"])
                    self.conn.execute(
                        """
                        UPDATE notice_snapshots SET sender_id = ?, content_text = ?,
                            content_hash = ?, images_json = ?, publish_time = ?,
                            last_seen_at = ?, active = 1
                        WHERE platform_id = ? AND group_id = ? AND notice_id = ?
                        """,
                        (
                            sender_id or old["sender_id"],
                            text,
                            content_hash,
                            _json(images),
                            publish_time or old["publish_time"],
                            observed_at,
                            platform_id,
                            group_id,
                            notice_id,
                        ),
                    )
                    if not initial:
                        if changed and was_active:
                            action = "updated"
                        elif not was_active:
                            action = "published"
                        else:
                            action = None
                        if action:
                            self._insert_notice_event(
                                platform_id,
                                group_id,
                                notice_id,
                                action,
                                observed_at,
                                content_hash,
                                text,
                                images,
                                publish_time or old["publish_time"],
                                sender_id or old["sender_id"],
                                observed_at,
                            )
                            events.append({"notice_id": notice_id, "action": action})

            for notice_id, old in existing.items():
                if notice_id in seen_ids or not old["active"]:
                    continue
                self.conn.execute(
                    """
                    UPDATE notice_snapshots SET active = 0, last_seen_at = ?
                    WHERE platform_id = ? AND group_id = ? AND notice_id = ?
                    """,
                    (observed_at, platform_id, group_id, notice_id),
                )
                if not initial:
                    self._insert_notice_event(
                        platform_id,
                        group_id,
                        notice_id,
                        "removed",
                        observed_at,
                        old["content_hash"],
                        old["content_text"] or "",
                        json.loads(old["images_json"] or "[]"),
                        int(old["publish_time"] or 0),
                        old["sender_id"] or "",
                        observed_at,
                    )
                    events.append({"notice_id": notice_id, "action": "removed"})

            if initial:
                self.conn.execute(
                    "UPDATE group_state SET notices_initialized = 1 WHERE platform_id = ? AND group_id = ?",
                    (platform_id, group_id),
                )
        return events

    def _insert_notice_event(
        self,
        platform_id: str,
        group_id: str,
        notice_id: str,
        action: str,
        event_time: int,
        content_hash: str,
        text: str,
        images: list[dict[str, Any]],
        publish_time: int,
        sender_id: str,
        observed_at: int,
    ) -> None:
        event_key = (
            f"notice:{platform_id}:{group_id}:{notice_id}:{action}:"
            f"{content_hash}:{int(observed_at)}"
        )
        self.conn.execute(
            """
            INSERT OR IGNORE INTO notice_events(
                event_key, platform_id, group_id, notice_id, action, event_time,
                observed_at, content_hash, content_text, images_json, publish_time,
                sender_id, created_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_key,
                platform_id,
                group_id,
                notice_id,
                action,
                int(event_time),
                int(observed_at),
                content_hash,
                text,
                _json(images),
                int(publish_time or 0),
                sender_id,
                int(observed_at),
            ),
        )

    # ---------------------------------------------------------------- files
    def _find_file(self, upload: FileUpload, stamp: int) -> sqlite3.Row | None:
        row = self.conn.execute(
            "SELECT * FROM files WHERE platform_id = ? AND group_id = ? AND fingerprint = ?",
            (upload.platform_id, upload.group_id, upload.fingerprint()),
        ).fetchone()
        if row is not None:
            return row
        return self.conn.execute(
            """
            SELECT * FROM files
            WHERE platform_id = ? AND group_id = ? AND active = 1
              AND file_name = ? COLLATE NOCASE AND file_size = ? AND uploader = ?
              AND ABS(
                    COALESCE(
                        upload_time,
                        CASE WHEN event_time > 0 THEN event_time ELSE first_seen_at END
                    ) - ?
                  ) <= 600
            ORDER BY id LIMIT 1
            """,
            (
                upload.platform_id,
                upload.group_id,
                upload.file_name,
                int(upload.file_size),
                upload.uploader,
                int(stamp),
            ),
        ).fetchone()

    def record_file(self, upload: FileUpload, now: int, initial: bool = False) -> int:
        """幂等记录一个群文件；容错匹配上传通知/消息段/轮询。返回逻辑文件 ID。"""
        now = int(now)
        stamp = upload.upload_time or upload.event_time or now
        with self._tx():
            existing = self._find_file(upload, stamp)
            if existing is not None:
                event_time = int(existing["event_time"] or 0)
                if (
                    event_time == 0
                    and not initial
                    and upload.source in {"message", "notice"}
                    and upload.event_time > 0
                ):
                    event_time = int(upload.event_time)
                message_source_key = existing["message_source_key"]
                if not message_source_key and upload.message_source_key:
                    message_source_key = upload.message_source_key
                self.conn.execute(
                    """
                    UPDATE files SET
                        group_name = CASE WHEN ? <> '' THEN ? ELSE group_name END,
                        file_id = CASE WHEN ? <> '' THEN ? ELSE file_id END,
                        busid = CASE WHEN ? <> '' THEN ? ELSE busid END,
                        uploader_name = CASE WHEN ? <> '' THEN ? ELSE uploader_name END,
                        upload_time = COALESCE(upload_time, ?),
                        event_time = ?,
                        message_source_key = ?,
                        last_seen_at = ?, active = 1, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        upload.group_name,
                        upload.group_name,
                        upload.file_id,
                        upload.file_id,
                        upload.busid,
                        upload.busid,
                        upload.uploader_name,
                        upload.uploader_name,
                        upload.upload_time,
                        event_time,
                        message_source_key,
                        now,
                        now,
                        existing["id"],
                    ),
                )
                return int(existing["id"])

            event_time = 0 if initial else int(upload.event_time or now)
            cur = self.conn.execute(
                """
                INSERT INTO files(
                    platform_id, group_id, group_name, fingerprint, file_id, busid,
                    file_name, file_size, uploader, uploader_name, upload_time,
                    event_time, source, message_source_key, first_seen_at,
                    last_seen_at, active, created_at, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    upload.platform_id,
                    upload.group_id,
                    upload.group_name,
                    upload.fingerprint(),
                    upload.file_id,
                    upload.busid,
                    upload.file_name,
                    int(upload.file_size),
                    upload.uploader,
                    upload.uploader_name,
                    upload.upload_time,
                    event_time,
                    upload.source,
                    upload.message_source_key,
                    now,
                    now,
                    now,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def sync_polled_files(
        self,
        platform_id: str,
        group_id: str,
        uploads: Iterable[FileUpload],
        now: int,
    ) -> int:
        """轮询结果入库；首次同步只建基线。返回本次新增为可摘要事件的文件数。"""
        now = int(now)
        self.ensure_group_state(platform_id, group_id, now=now)
        state = self.get_group_state(platform_id, group_id)
        initial = not bool(state and state.get("files_initialized"))
        new_events = 0
        with self._tx():
            for upload in uploads:
                stamp = upload.upload_time or upload.event_time or now
                existed = self._find_file(upload, stamp)
                self.record_file(upload, now, initial=initial)
                if not initial and existed is None:
                    new_events += 1
            if initial:
                self.conn.execute(
                    "UPDATE group_state SET files_initialized = 1 WHERE platform_id = ? AND group_id = ?",
                    (platform_id, str(group_id)),
                )
        return new_events

    # -------------------------------------------------------------- digests
    def create_pending_digest(
        self,
        *,
        window_start: int,
        window_end: int,
        overview: str,
        items: list[dict[str, Any]],
        rendered_text: str,
        parts: list[str],
        provider_id: str,
        prompt_version: str,
        source_count: int,
        mandatory_count: int,
        now: int,
    ) -> int:
        now = int(now)
        with self._tx():
            cur = self.conn.execute(
                """
                INSERT INTO digests(
                    window_start, window_end, status, overview, items_json,
                    rendered_text, provider_id, prompt_version, source_count,
                    mandatory_count, parts_count, created_at, updated_at
                ) VALUES(?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(window_start),
                    int(window_end),
                    overview,
                    _json(items),
                    rendered_text,
                    provider_id,
                    prompt_version,
                    int(source_count),
                    int(mandatory_count),
                    len(parts),
                    now,
                    now,
                ),
            )
            digest_id = int(cur.lastrowid)
            for index, item in enumerate(items):
                payload = _json(item)
                source_ids = item.get("source_ids") if isinstance(item, dict) else []
                if not isinstance(source_ids, list):
                    source_ids = []
                self.conn.execute(
                    """
                    INSERT INTO digest_items(
                        digest_id, item_index, kind, priority, payload_json,
                        source_ids_json, source_key, source_type, created_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        digest_id,
                        index,
                        str(item.get("kind") or "other") if isinstance(item, dict) else "other",
                        int(item.get("priority") or 4) if isinstance(item, dict) else 4,
                        payload,
                        _json(source_ids),
                        str(item.get("source_key") or "") if isinstance(item, dict) else "",
                        str(item.get("source_type") or "") if isinstance(item, dict) else "",
                        now,
                    ),
                )
            for index, part in enumerate(parts):
                self.conn.execute(
                    "INSERT INTO digest_parts(digest_id, part_index, text) VALUES(?, ?, ?)",
                    (digest_id, index, part),
                )
            return digest_id

    def get_digest_items(self, digest_id: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM digest_items WHERE digest_id = ? ORDER BY item_index",
            (int(digest_id),),
        ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            payload.setdefault("kind", row["kind"])
            payload.setdefault("priority", row["priority"])
            items.append(payload)
        if items:
            return items
        # 兼容尚未迁移或旧版构造的摘要行。
        digest = self.get_digest(digest_id)
        if not digest:
            return []
        try:
            legacy = json.loads(digest.get("items_json") or "[]")
        except (TypeError, ValueError):
            return []
        return [item for item in legacy if isinstance(item, dict)] if isinstance(legacy, list) else []

    def purge_digest_items(self, digest_id: int, now: int) -> int:
        """摘要发送完成后清除原文/条目，只保留摘要排版与正文引用信息。"""
        with self._tx():
            cur = self.conn.execute(
                "DELETE FROM digest_items WHERE digest_id = ?",
                (int(digest_id),),
            )
            self.conn.execute(
                "UPDATE digests SET items_json = '[]', items_purged_at = ?, updated_at = ? "
                "WHERE id = ?",
                (int(now), int(now), int(digest_id)),
            )
            return cur.rowcount or 0

    def set_part_message_id(self, part_id: int, message_id: str) -> None:
        with self._tx():
            self.conn.execute(
                "UPDATE digest_parts SET message_id = ? WHERE id = ?",
                (str(message_id) if message_id else None, int(part_id)),
            )

    def get_digest_ids_by_message_id(self, message_id: str) -> list[int]:
        rows = self.conn.execute(
            "SELECT DISTINCT digest_id FROM digest_parts WHERE message_id = ? ORDER BY digest_id",
            (str(message_id),),
        ).fetchall()
        return [int(row["digest_id"]) for row in rows]

    def get_pending_digest(self) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM digests WHERE status = 'pending' ORDER BY id LIMIT 1",
        ).fetchone()
        return dict(row) if row else None

    def get_digest(self, digest_id: int) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM digests WHERE id = ?",
            (int(digest_id),),
        ).fetchone()
        return dict(row) if row else None

    def get_digest_parts(self, digest_id: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM digest_parts WHERE digest_id = ? ORDER BY part_index",
            (int(digest_id),),
        ).fetchall()
        return [dict(row) for row in rows]

    def mark_part_sent(self, part_id: int, now: int, receipt: Any = None) -> None:
        with self._tx():
            self.conn.execute(
                "UPDATE digest_parts SET sent = 1, sent_at = ?, receipt_json = ? WHERE id = ?",
                (int(now), _json(receipt) if receipt is not None else None, int(part_id)),
            )

    def mark_digest_sent(self, digest_id: int, now: int) -> None:
        with self._tx():
            self.conn.execute(
                "UPDATE digests SET status = 'sent', sent_at = ?, updated_at = ?, error = '' WHERE id = ?",
                (int(now), int(now), int(digest_id)),
            )

    def finish_digest(self, digest_id: int, window_end: int, now: int) -> None:
        """在同一事务中标记摘要已发送并推进游标，避免崩溃窗口造成重复/丢失。"""
        with self._tx():
            self.conn.execute(
                "UPDATE digests SET status = 'sent', sent_at = ?, updated_at = ?, error = '' WHERE id = ?",
                (int(now), int(now), int(digest_id)),
            )
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES('last_success_end', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(int(window_end)),),
            )

    def set_digest_error(self, digest_id: int, error: str, now: int) -> None:
        with self._tx():
            self.conn.execute(
                "UPDATE digests SET error = ?, updated_at = ? WHERE id = ?",
                (str(error)[:1000], int(now), int(digest_id)),
            )

    def fail_digest(self, digest_id: int, error: str, now: int) -> None:
        """生成/写原文阶段失败，不进入发送队列，留给下一次重试。"""
        with self._tx():
            self.conn.execute(
                "UPDATE digests SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
                (str(error)[:1000], int(now), int(digest_id)),
            )

    def get_unsent_digest_ids(self) -> list[int]:
        rows = self.conn.execute(
            "SELECT id FROM digests WHERE status IN ('pending', 'failed') ORDER BY id",
        ).fetchall()
        return [int(row["id"]) for row in rows]

    def count_pending_digests(self) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM digests WHERE status = 'pending'",
        ).fetchone()
        return int(row["c"] or 0)

    def last_digest(self) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM digests ORDER BY id DESC LIMIT 1",
        ).fetchone()
        return dict(row) if row else None

    def last_sent_digest(self) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM digests WHERE status = 'sent' ORDER BY id DESC LIMIT 1",
        ).fetchone()
        return dict(row) if row else None

    # -------------------------------------------------------------- binding
    def set_binding(
        self,
        platform_id: str,
        self_id: str,
        target_qq: str,
        umo: str,
        now: int,
    ) -> None:
        self.set_state(
            "binding",
            _json(
                {
                    "platform_id": platform_id,
                    "self_id": self_id,
                    "target_qq": target_qq,
                    "umo": umo,
                    "bound_at": int(now),
                },
            ),
        )

    def get_binding(self) -> dict[str, Any] | None:
        raw = self.get_state("binding")
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        if not data.get("platform_id") or not data.get("target_qq"):
            return None
        return data

    def clear_binding(self) -> None:
        self.delete_state("binding")

    # -------------------------------------------------------------- queries
    def fetch_messages_between(
        self,
        start: int,
        end: int,
        groups: Iterable[str],
    ) -> list[dict[str, Any]]:
        group_list = [str(g) for g in groups]
        if not group_list:
            return []
        placeholders = ",".join("?" for _ in group_list)
        sql = (
            f"SELECT * FROM messages WHERE event_time > ? AND event_time <= ? "
            f"AND group_id IN ({placeholders}) ORDER BY event_time ASC, id ASC"
        )
        rows = self.conn.execute(sql, (int(start), int(end), *group_list)).fetchall()
        return [dict(row) for row in rows]

    def fetch_notice_events_between(
        self,
        start: int,
        end: int,
        groups: Iterable[str],
    ) -> list[dict[str, Any]]:
        group_list = [str(g) for g in groups]
        if not group_list:
            return []
        placeholders = ",".join("?" for _ in group_list)
        sql = (
            f"SELECT * FROM notice_events WHERE event_time > ? AND event_time <= ? "
            f"AND group_id IN ({placeholders}) ORDER BY event_time ASC, id ASC"
        )
        rows = self.conn.execute(sql, (int(start), int(end), *group_list)).fetchall()
        return [dict(row) for row in rows]

    def fetch_standalone_files_between(
        self,
        start: int,
        end: int,
        groups: Iterable[str],
    ) -> list[dict[str, Any]]:
        group_list = [str(g) for g in groups]
        if not group_list:
            return []
        placeholders = ",".join("?" for _ in group_list)
        sql = (
            f"SELECT * FROM files WHERE event_time > ? AND event_time <= ? "
            f"AND message_source_key IS NULL AND group_id IN ({placeholders}) "
            f"ORDER BY event_time ASC, id ASC"
        )
        rows = self.conn.execute(sql, (int(start), int(end), *group_list)).fetchall()
        return [dict(row) for row in rows]

    def counts_since(self, start: int, end: int, groups: Iterable[str]) -> dict[str, int]:
        group_list = [str(g) for g in groups]
        if not group_list:
            return {"messages": 0, "at_all": 0, "notices": 0, "files": 0}
        placeholders = ",".join("?" for _ in group_list)
        msg_row = self.conn.execute(
            f"SELECT COUNT(*) AS c, SUM(at_all) AS a, SUM(has_file) AS f FROM messages "
            f"WHERE event_time > ? AND event_time <= ? AND group_id IN ({placeholders})",
            (int(start), int(end), *group_list),
        ).fetchone()
        notice_row = self.conn.execute(
            f"SELECT COUNT(*) AS c FROM notice_events WHERE event_time > ? AND event_time <= ? "
            f"AND group_id IN ({placeholders})",
            (int(start), int(end), *group_list),
        ).fetchone()
        file_row = self.conn.execute(
            f"SELECT COUNT(*) AS c FROM files WHERE event_time > ? AND event_time <= ? "
            f"AND message_source_key IS NULL AND group_id IN ({placeholders})",
            (int(start), int(end), *group_list),
        ).fetchone()
        return {
            "messages": int(msg_row["c"] or 0),
            "at_all": int(msg_row["a"] or 0),
            "notices": int(notice_row["c"] or 0),
            "files": int(msg_row["f"] or 0) + int(file_row["c"] or 0),
        }

    def latest_message_time(self) -> int | None:
        row = self.conn.execute("SELECT MAX(event_time) AS m FROM messages").fetchone()
        value = row["m"] if row else None
        return int(value) if value else None

    # ------------------------------------------------------------ retention
    def cleanup(
        self,
        cursor: int,
        cutoff: int,
        digest_cutoff: int | None = None,
    ) -> dict[str, int]:
        """删除已成功摘要且超过保留期的数据；不删除尚未摘要/未发送的内容。

        digest_cutoff 默认与 cleanup cutoff 一致；调用方可传入原文保留期，
        让已发送摘要的排版/消息引用保留更久，以支持“详情”。
        """
        cursor, cutoff = int(cursor), int(cutoff)
        digest_cutoff = int(digest_cutoff if digest_cutoff is not None else cutoff)
        deleted: dict[str, int] = {}
        with self._tx():
            cur = self.conn.execute(
                "DELETE FROM messages WHERE event_time <= ? AND event_time < ?",
                (cursor, cutoff),
            )
            deleted["messages"] = cur.rowcount or 0
            cur = self.conn.execute(
                "DELETE FROM notice_events WHERE event_time <= ? AND event_time < ?",
                (cursor, cutoff),
            )
            deleted["notice_events"] = cur.rowcount or 0
            cur = self.conn.execute(
                "DELETE FROM digest_parts WHERE digest_id IN ("
                "SELECT id FROM digests WHERE status = 'sent' AND sent_at IS NOT NULL AND sent_at < ?)",
                (digest_cutoff,),
            )
            deleted["digest_parts"] = cur.rowcount or 0
            cur = self.conn.execute(
                "DELETE FROM digests WHERE status = 'sent' AND sent_at IS NOT NULL AND sent_at < ?",
                (digest_cutoff,),
            )
            deleted["digests"] = cur.rowcount or 0
        return deleted

    def count_messages_between(self, start: int, end: int, groups: Iterable[str]) -> int:
        return self.counts_since(start, end, groups)["messages"]
