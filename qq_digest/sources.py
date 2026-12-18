"""把数据库窗口内记录转换为带稳定来源 ID 的待摘要条目。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .db import Database


def _loads(value: Any, default: Any) -> Any:
    if value in (None, ""):
        return default
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


@dataclass
class SourceItem:
    source_id: str
    source_type: str  # message / notice / file
    row_id: int
    priority_base: int | None  # None 表示由模型区分重要/其他
    mandatory: bool
    event_time: int
    display_time: int
    group_id: str
    group_name: str
    text: str
    sender: str = ""
    sender_id: str = ""
    at_all: bool = False
    image_count: int = 0
    file_metas: list[dict[str, Any]] = field(default_factory=list)
    notice_action: str = ""
    notice_publish_time: int = 0
    file_meta: dict[str, Any] | None = None
    reply_meta: dict[str, Any] | None = None
    platform_id: str = ""

    @property
    def group_label(self) -> str:
        return self.group_name or self.group_id or "未知群"


def _group_name_for_files(db: Database, platform_id: str, group_id: str) -> str:
    state = db.get_group_state(platform_id, group_id)
    if state and state.get("group_name"):
        return str(state["group_name"])
    return ""


def build_sources(
    db: Database,
    start: int,
    end: int,
    groups: tuple[str, ...],
) -> list[SourceItem]:
    """读取 (start, end] 内的消息、公告事件、未关联群文件，并做来源级去重。"""
    items: list[SourceItem] = []

    for row in db.fetch_messages_between(start, end, groups):
        file_metas = _loads(row.get("file_meta_json"), [])
        if not isinstance(file_metas, list):
            file_metas = []
        image_metas = _loads(row.get("image_meta_json"), [])
        reply_meta = _loads(row.get("reply_json"), None)
        if not isinstance(reply_meta, dict):
            reply_meta = None
        at_all = bool(row.get("at_all"))
        has_file = bool(row.get("has_file")) or bool(file_metas)
        priority = 0 if at_all else (2 if has_file else None)
        items.append(
            SourceItem(
                source_id=f"M{row['id']}",
                source_type="message",
                row_id=int(row["id"]),
                priority_base=priority,
                mandatory=at_all or has_file,
                event_time=int(row["event_time"]),
                display_time=int(row["event_time"]),
                group_id=str(row["group_id"]),
                group_name=str(
                    row.get("group_name")
                    or _group_name_for_files(
                        db,
                        str(row.get("platform_id") or ""),
                        str(row["group_id"]),
                    )
                    or "",
                ),
                text=str(row.get("text") or ""),
                sender=str(row.get("sender_card") or row.get("sender_nickname") or row.get("sender_id") or ""),
                sender_id=str(row.get("sender_id") or ""),
                at_all=at_all,
                image_count=int(row.get("image_count") or len(image_metas)),
                file_metas=file_metas,
                reply_meta=reply_meta,
                platform_id=str(row.get("platform_id") or ""),
            ),
        )

    for row in db.fetch_notice_events_between(start, end, groups):
        action = str(row.get("action") or "published")
        publish_time = int(row.get("publish_time") or 0)
        display_time = publish_time if action == "published" and publish_time > 0 else int(row["event_time"])
        items.append(
            SourceItem(
                source_id=f"A{row['id']}",
                source_type="notice",
                row_id=int(row["id"]),
                priority_base=1,
                mandatory=True,
                event_time=int(row["event_time"]),
                display_time=display_time,
                group_id=str(row["group_id"]),
                group_name=str(
                    _group_name_for_files(
                        db,
                        str(row.get("platform_id") or ""),
                        str(row["group_id"]),
                    )
                    or "",
                ),
                text=str(row.get("content_text") or ""),
                sender=str(row.get("sender_id") or ""),
                notice_action=action,
                notice_publish_time=publish_time,
                platform_id=str(row.get("platform_id") or ""),
            ),
        )

    for row in db.fetch_standalone_files_between(start, end, groups):
        meta = {
            "file_name": str(row.get("file_name") or ""),
            "file_size": int(row.get("file_size") or 0),
            "uploader": str(row.get("uploader") or ""),
            "uploader_name": str(row.get("uploader_name") or ""),
            "file_id": str(row.get("file_id") or ""),
            "busid": str(row.get("busid") or ""),
            "upload_time": row.get("upload_time"),
            "source": str(row.get("source") or ""),
        }
        upload_time = row.get("upload_time")
        items.append(
            SourceItem(
                source_id=f"F{row['id']}",
                source_type="file",
                row_id=int(row["id"]),
                priority_base=2,
                mandatory=True,
                event_time=int(row["event_time"]),
                display_time=int(upload_time) if upload_time else int(row["event_time"]),
                group_id=str(row["group_id"]),
                group_name=str(row.get("group_name") or _group_name_for_files(
                    db,
                    str(row.get("platform_id") or ""),
                    str(row["group_id"]),
                )),
                text="",
                sender=str(row.get("uploader_name") or row.get("uploader") or ""),
                sender_id=str(row.get("uploader") or ""),
                file_meta=meta,
                platform_id=str(row.get("platform_id") or ""),
            ),
        )

    # 群名补全：公告事件和文件若没带群名，尽量从 group_state 或同窗口消息中取。
    group_names: dict[str, str] = {}
    for item in items:
        if item.group_name:
            group_names.setdefault(item.group_id, item.group_name)
    for item in items:
        if not item.group_name and item.group_id in group_names:
            item.group_name = group_names[item.group_id]

    # 1) 独立的群文件条目与同窗口带文件消息去重（同群、同名、同大小、同上传者、10 分钟内）。
    message_file_sigs: list[tuple[str, str, int, str, int]] = []
    for item in items:
        if item.source_type != "message" or not item.file_metas:
            continue
        for meta in item.file_metas:
            message_file_sigs.append(
                (
                    item.group_id,
                    str(meta.get("file") or "").strip().casefold(),
                    int(_to_int(meta.get("file_size"))),
                    item.sender_id,
                    item.event_time,
                ),
            )

    filtered: list[SourceItem] = []
    seen_files: list[tuple[str, str, int, str, int]] = []
    for item in items:
        if item.source_type == "file" and item.file_meta:
            meta = item.file_meta
            sig = (
                item.group_id,
                str(meta.get("file_name") or "").strip().casefold(),
                int(meta.get("file_size") or 0),
                str(meta.get("uploader") or ""),
                item.event_time,
            )
            if any(
                sig[0] == other[0]
                and sig[1] == other[1]
                and sig[2] == other[2]
                and (sig[3] == other[3] or not sig[3] or not other[3])
                and abs(sig[4] - other[4]) <= 600
                for other in message_file_sigs
            ):
                continue
            if any(
                sig[0] == other[0]
                and sig[1] == other[1]
                and sig[2] == other[2]
                and (sig[3] == other[3] or not sig[3] or not other[3])
                and abs(sig[4] - other[4]) <= 600
                for other in seen_files
            ):
                continue
            seen_files.append(sig)
        filtered.append(item)

    filtered.sort(key=lambda x: (x.event_time, x.source_id))
    return filtered


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def sources_by_id(sources: list[SourceItem]) -> dict[str, SourceItem]:
    return {source.source_id: source for source in sources}


def mandatory_sources(sources: list[SourceItem]) -> list[SourceItem]:
    return [source for source in sources if source.mandatory]
