"""只读数据管理：摘要浏览、条目原文查看与 ZIP 导出。

所有方法只读取已有的主库和原文库；导出仅生成 ZIP 字节，
不写入、不修改、不删除插件数据。
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import sqlite3
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

from . import __version__ as PLUGIN_VERSION
from .config import PluginConfig
from .db import SCHEMA_VERSION as MAIN_SCHEMA_VERSION
from .db import Database
from .originals import SCHEMA_VERSION as ORIGINALS_SCHEMA_VERSION
from .originals import OriginalStore
from .timeutil import format_localtime

EXPORT_FORMAT = "astrbot_plugin_qq_digest.backup"
EXPORT_FORMAT_VERSION = "1"
EXPORT_SCOPES = ("digests", "full")
ALLOWED_STATUSES = ("sent", "pending", "failed")
MAX_PAGE_SIZE = 100


class AdminError(Exception):
    """带 HTTP 状态码的管理接口错误。"""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str).encode("utf-8")


def _like_pattern(keyword: str) -> str:
    escaped = (
        keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )
    return f"%{escaped}%"


def _file_entry(data: bytes) -> dict[str, Any]:
    return {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}


def _loads_object(raw: Any) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


class DigestAdmin:
    def __init__(
        self,
        *,
        db: Database,
        originals: OriginalStore | None,
        config: PluginConfig,
        data_dir: str | Path = "",
        storage_error: str = "",
        now_fn: Any = None,
    ) -> None:
        self.db = db
        self.originals = originals
        self.config = config
        self.data_dir = str(data_dir or ("" if db.path == ":memory:" else Path(db.path).parent))
        self.storage_error = str(storage_error or "")
        self.now_fn = now_fn or time.time

    # ------------------------------------------------------------ helpers
    def _now(self) -> int:
        return int(self.now_fn())

    def _fmt(self, ts: Any, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
        try:
            value = int(ts)
        except (TypeError, ValueError):
            return ""
        if value <= 0:
            return ""
        try:
            return format_localtime(value, self.config.timezone, fmt)
        except (OverflowError, OSError, ValueError):
            return ""

    def _schema_version(self) -> str:
        value = self.db.get_state("schema_version") or MAIN_SCHEMA_VERSION
        return str(value)

    def _originals_enabled(self) -> bool:
        return self.originals is not None

    def _status_counts(self) -> dict[str, int]:
        rows = self.db.conn.execute(
            "SELECT status, COUNT(*) AS c FROM digests GROUP BY status",
        ).fetchall()
        counts = {status: 0 for status in ALLOWED_STATUSES}
        for row in rows:
            counts[str(row["status"])] = int(row["c"] or 0)
        return counts

    def _counts(self, *, full: bool) -> dict[str, int]:
        conn = self.db.conn
        counts: dict[str, int] = {}
        for table in ("digests", "digest_items", "digest_parts"):
            row = conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()
            counts[table] = int(row["c"] or 0)
        if self.originals is not None:
            counts["original_docs"] = self.originals.total_count()
        else:
            counts["original_docs"] = 0
        if full:
            for table in ("messages", "notice_events", "notice_snapshots", "files"):
                row = conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()
                counts[table] = int(row["c"] or 0)
        return counts

    def _originals_by_digest(self, digest_ids: list[int]) -> dict[int, int]:
        if not digest_ids or self.originals is None:
            return {}
        placeholders = ",".join("?" for _ in digest_ids)
        rows = self.originals.conn.execute(
            f"SELECT digest_id, COUNT(*) AS c FROM original_docs "
            f"WHERE digest_id IN ({placeholders}) GROUP BY digest_id",
            tuple(int(value) for value in digest_ids),
        ).fetchall()
        return {int(row["digest_id"]): int(row["c"] or 0) for row in rows}

    def _digest_summary(
        self,
        row: dict[str, Any],
        *,
        item_count: int,
        original_count: int,
    ) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "status": str(row.get("status") or ""),
            "overview": str(row.get("overview") or ""),
            "window_start": int(row.get("window_start") or 0),
            "window_end": int(row.get("window_end") or 0),
            "window_start_text": self._fmt(row.get("window_start"), "%Y-%m-%d %H:%M:%S"),
            "window_end_text": self._fmt(row.get("window_end"), "%Y-%m-%d %H:%M:%S"),
            "created_at": int(row.get("created_at") or 0),
            "created_at_text": self._fmt(row.get("created_at")),
            "sent_at": int(row.get("sent_at") or 0),
            "sent_at_text": self._fmt(row.get("sent_at")),
            "updated_at_text": self._fmt(row.get("updated_at")),
            "error": str(row.get("error") or ""),
            "provider_id": str(row.get("provider_id") or ""),
            "prompt_version": str(row.get("prompt_version") or ""),
            "source_count": int(row.get("source_count") or 0),
            "mandatory_count": int(row.get("mandatory_count") or 0),
            "parts_count": int(row.get("parts_count") or 0),
            "item_count": int(item_count),
            "original_count": int(original_count),
            "has_items": bool(item_count),
            "items_purged_at": int(row.get("items_purged_at") or 0),
        }

    @staticmethod
    def _parse_positive_int(raw: Any, default: int) -> int:
        try:
            value = int(str(raw).strip())
        except (TypeError, ValueError):
            return default
        return value if value > 0 else default

    @staticmethod
    def _source_ids(item: dict[str, Any]) -> list[str]:
        raw = item.get("source_ids") or []
        if not isinstance(raw, list):
            return []
        result: list[str] = []
        for value in raw:
            text = str(value or "").strip()
            if text and text not in result:
                result.append(text)
        return result

    # ------------------------------------------------------------ overview
    def overview(self) -> dict[str, Any]:
        counts = self._counts(full=False)
        return {
            "plugin_version": PLUGIN_VERSION,
            "main_schema_version": self._schema_version(),
            "originals_schema_version": ORIGINALS_SCHEMA_VERSION if self.originals is not None else "",
            "originals_enabled": self._originals_enabled(),
            "status_counts": self._status_counts(),
            "digest_count": counts["digests"],
            "digest_item_count": counts["digest_items"],
            "digest_part_count": counts["digest_parts"],
            "original_count": counts["original_docs"],
            "storage_dir": self.data_dir,
            "main_db_path": self.db.path,
            "originals_db_path": self.originals.path if self.originals is not None else "",
            "retention_days": int(self.config.retention_days),
            "original_retention_days": int(self.config.original_retention_days),
            "storage_error": self.storage_error,
            "export_scopes": [
                {"id": "digests", "label": "摘要浏览备份包"},
                {"id": "full", "label": "全量数据备份包"},
            ],
        }

    # -------------------------------------------------------------- browse
    def list_digests(
        self,
        *,
        page: Any = 1,
        page_size: Any = 20,
        date_from: str = "",
        date_to: str = "",
        status: str = "",
        keyword: str = "",
        start_ts: int | None = None,
        end_ts: int | None = None,
    ) -> dict[str, Any]:
        page_no = self._parse_positive_int(page, 1)
        size = min(MAX_PAGE_SIZE, self._parse_positive_int(page_size, 20))
        status_value = str(status or "").strip()
        if status_value == "all":
            status_value = ""
        if status_value and status_value not in ALLOWED_STATUSES:
            raise AdminError("不支持的摘要状态筛选")

        where: list[str] = []
        params: list[Any] = []
        if start_ts is not None:
            where.append("d.window_end >= ?")
            params.append(int(start_ts))
        if end_ts is not None:
            where.append("d.window_start <= ?")
            params.append(int(end_ts))
        if status_value:
            where.append("d.status = ?")
            params.append(status_value)
        keyword_value = (keyword or "").strip()
        if keyword_value:
            like = _like_pattern(keyword_value[:200])
            where.append(
                "(d.overview LIKE ? ESCAPE '\\' OR d.rendered_text LIKE ? ESCAPE '\\' "
                "OR d.items_json LIKE ? ESCAPE '\\' OR EXISTS ("
                "SELECT 1 FROM digest_items di WHERE di.digest_id = d.id AND ("
                "di.payload_json LIKE ? ESCAPE '\\' OR di.source_ids_json LIKE ? ESCAPE '\\')))"
            )
            params.extend([like, like, like, like, like])
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""

        try:
            total_row = self.db.conn.execute(
                f"SELECT COUNT(*) AS c FROM digests d{where_sql}",
                tuple(params),
            ).fetchone()
            rows = self.db.conn.execute(
                f"SELECT d.* FROM digests d{where_sql} "
                "ORDER BY d.window_end DESC, d.id DESC LIMIT ? OFFSET ?",
                (*params, size, (page_no - 1) * size),
            ).fetchall()
        except sqlite3.Error as exc:
            raise AdminError(f"读取摘要失败: {type(exc).__name__}") from exc

        total = int(total_row["c"] or 0)
        pages = max(1, math.ceil(total / size)) if total else 0
        ids = [int(row["id"]) for row in rows]
        originals_by_digest = self._originals_by_digest(ids)
        items: list[dict[str, Any]] = []
        for raw_row in rows:
            row = dict(raw_row)
            digest_id = int(row["id"])
            item_count = len(self.db.get_digest_items(digest_id))
            items.append(
                self._digest_summary(
                    row,
                    item_count=item_count,
                    original_count=originals_by_digest.get(digest_id, 0),
                ),
            )
        return {
            "items": items,
            "total": total,
            "page": page_no,
            "page_size": size,
            "pages": pages,
            "filters": {
                "date_from": date_from,
                "date_to": date_to,
                "status": status_value,
                "keyword": keyword_value,
            },
        }

    def get_digest(self, digest_id: int) -> dict[str, Any]:
        digest = self.db.get_digest(int(digest_id))
        if digest is None:
            raise AdminError("摘要不存在", 404)
        items = self.db.get_digest_items(int(digest_id))
        docs = self.originals.list_for_digest(int(digest_id)) if self.originals is not None else []
        docs_by_source: dict[str, int] = {}
        for doc in docs:
            source_id = str(doc.get("source_id") or "")
            docs_by_source[source_id] = docs_by_source.get(source_id, 0) + 1

        item_views: list[dict[str, Any]] = []
        for index, item in enumerate(items, start=1):
            source_ids = self._source_ids(item)
            original_count = sum(docs_by_source.get(source_id, 0) for source_id in source_ids)
            view = dict(item)
            view["index"] = index
            view["source_ids"] = source_ids
            view["original_count"] = original_count
            view["has_originals"] = bool(original_count)
            item_views.append(view)

        summary = self._digest_summary(
            digest,
            item_count=len(item_views),
            original_count=len(docs),
        )
        summary["rendered_text"] = str(digest.get("rendered_text") or "")
        return {
            "digest": summary,
            "items": item_views,
            "originals_total": len(docs),
            "items_note": (
                ""
                if item_views
                else "该摘要的条目未保留（已清理或生成时未保存）。"
            ),
        }

    def _doc_view(self, doc: dict[str, Any], now: int) -> dict[str, Any]:
        view = dict(doc)
        view["meta"] = _loads_object(doc.get("meta_json"))
        view["event_time_text"] = self._fmt(doc.get("event_time"))
        view["captured_at_text"] = self._fmt(doc.get("captured_at"))
        view["expires_at_text"] = self._fmt(doc.get("expires_at"))
        expires_at = int(doc.get("expires_at") or 0)
        view["expired"] = bool(expires_at and expires_at < now)
        return view

    def get_item_originals(self, digest_id: int, item_index: int) -> dict[str, Any]:
        index = int(item_index)
        if index < 1:
            raise AdminError("条目编号必须是正整数", 404)
        digest = self.db.get_digest(int(digest_id))
        if digest is None:
            raise AdminError("摘要不存在", 404)
        items = self.db.get_digest_items(int(digest_id))
        if not items or index > len(items):
            raise AdminError("摘要条目不存在（可能已超过保留期）", 404)
        item = items[index - 1]
        source_ids = self._source_ids(item)
        wanted = set(source_ids)
        docs = self.originals.list_for_digest(int(digest_id)) if self.originals is not None else []
        now = self._now()
        selected = [
            self._doc_view(doc, now)
            for doc in docs
            if str(doc.get("source_id") or "") in wanted
        ]
        return {
            "digest_id": int(digest_id),
            "item_index": index,
            "title": str(item.get("title") or ""),
            "source_ids": source_ids,
            "originals": selected,
            "missing": not selected,
            "message": "" if selected else "未保存原文",
        }

    # -------------------------------------------------------------- export
    def _manifest(
        self,
        *,
        scope: str,
        now: int,
        files: dict[str, bytes],
        counts: dict[str, int],
        originals_included: bool,
    ) -> dict[str, Any]:
        return {
            "format": EXPORT_FORMAT,
            "format_version": EXPORT_FORMAT_VERSION,
            "scope": scope,
            "exported_at": now,
            "exported_at_text": self._fmt(now),
            "plugin_version": PLUGIN_VERSION,
            "main_schema_version": self._schema_version(),
            "originals_schema_version": (
                ORIGINALS_SCHEMA_VERSION if originals_included else ""
            ),
            "originals_included": originals_included,
            "counts": counts,
            "files": {name: _file_entry(data) for name, data in files.items()},
        }

    def _digest_export_files(self) -> tuple[dict[str, bytes], dict[str, int], bool]:
        digest_rows = self.db.conn.execute(
            "SELECT * FROM digests ORDER BY id",
        ).fetchall()
        digests: list[dict[str, Any]] = []
        for raw in digest_rows:
            row = dict(raw)
            digest_id = int(row["id"])
            row["items"] = self.db.get_digest_items(digest_id)
            row["parts"] = self.db.get_digest_parts(digest_id)
            digests.append(row)

        docs = self.originals.list_all() if self.originals is not None else []
        files = {
            "digests.json": _json_bytes(
                {
                    "format_version": EXPORT_FORMAT_VERSION,
                    "generated_at": self._now(),
                    "digests": digests,
                },
            ),
            "originals.json": _json_bytes(
                {
                    "format_version": EXPORT_FORMAT_VERSION,
                    "generated_at": self._now(),
                    "original_docs": docs,
                },
            ),
        }
        counts = self._counts(full=False)
        return files, counts, self.originals is not None

    @staticmethod
    def _sqlite_snapshot(conn: sqlite3.Connection, destination: Path) -> bytes:
        target = sqlite3.connect(str(destination))
        try:
            conn.backup(target)
        finally:
            target.close()
        return destination.read_bytes()

    def _full_export_files(self) -> tuple[dict[str, bytes], dict[str, int], bool]:
        files: dict[str, bytes] = {}
        with tempfile.TemporaryDirectory(prefix="qq_digest_export_") as tmp:
            tmp_path = Path(tmp)
            files["qq_digest.sqlite3"] = self._sqlite_snapshot(
                self.db.conn,
                tmp_path / "qq_digest.sqlite3",
            )
            originals_included = self.originals is not None
            if self.originals is not None:
                files["originals.sqlite3"] = self._sqlite_snapshot(
                    self.originals.conn,
                    tmp_path / "originals.sqlite3",
                )
        return files, self._counts(full=True), originals_included

    def export_archive(self, scope: str) -> dict[str, Any]:
        scope_value = str(scope or "").strip().lower()
        if scope_value not in EXPORT_SCOPES:
            raise AdminError("导出范围只能是 digests 或 full")
        now = self._now()
        if scope_value == "digests":
            files, counts, originals_included = self._digest_export_files()
        else:
            files, counts, originals_included = self._full_export_files()
        manifest = self._manifest(
            scope=scope_value,
            now=now,
            files=files,
            counts=counts,
            originals_included=originals_included,
        )
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", _json_bytes(manifest))
            for name, data in files.items():
                archive.writestr(name, data)
        stamp = format_localtime(now, self.config.timezone, "%Y%m%d_%H%M%S")
        filename = f"qq_digest_{scope_value}_{stamp}.zip"
        return {
            "filename": filename,
            "data": buffer.getvalue(),
            "manifest": manifest,
        }

    # -------------------------------------------------------------- status
    def status_text(self) -> str:
        info = self.overview()
        counts = info["status_counts"]
        lines = [
            "【数据状态】",
            f"主库 schema：v{info['main_schema_version']}",
            (
                f"原文库 schema：v{info['originals_schema_version']}，已存 {info['original_count']} 条原文"
                if info["originals_enabled"]
                else "原文库：未启用"
            ),
            (
                f"摘要：{info['digest_count']} 条"
                f"（已发送 {counts.get('sent', 0)}，待发送 {counts.get('pending', 0)}，失败 {counts.get('failed', 0)}）"
            ),
            f"可浏览条目：{info['digest_item_count']} 条",
            f"数据目录：{info['storage_dir'] or '未设置'}",
            "导出：WebUI 插件页面；或私聊发送 /工作秘书 导出备份（默认摘要包）",
        ]
        return "\n".join(lines)
