"""把 AstrBot / OneBot 事件归一化为本插件的数据结构。"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any

from .timeutil import normalize_timestamp


def _get(mapping: Any, key: str, default: Any = None) -> Any:
    if mapping is None:
        return default
    try:
        return mapping.get(key, default)
    except AttributeError:
        return default


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return []


def _safe_segment(segment: Any) -> dict[str, Any] | None:
    """只保留消息段的必要元数据；不保留图片/文件的 URL、路径或二进制。"""
    if not isinstance(segment, dict):
        return None
    seg_type = _text(segment.get("type"))
    data = segment.get("data")
    if not isinstance(data, dict):
        data = {}
    if seg_type == "text":
        return {"type": "text", "data": {"text": _text(data.get("text"))[:1000]}}
    if seg_type == "at":
        return {"type": "at", "data": {"qq": _text(data.get("qq"))}}
    if seg_type == "reply":
        return {"type": "reply", "data": {"id": _text(data.get("id"))}}
    if seg_type == "image":
        return {
            "type": "image",
            "data": {
                "file": _text(data.get("file"))[:300],
                "file_size": _text(data.get("file_size")),
                "subType": _text(data.get("subType") or data.get("sub_type")),
            },
        }
    if seg_type == "file":
        return {
            "type": "file",
            "data": {
                "file": _text(data.get("file") or data.get("file_name"))[:300],
                "file_id": _text(data.get("file_id") or data.get("id"))[:300],
                "file_size": _text(data.get("file_size")),
            },
        }
    if seg_type in {"video", "record"}:
        return {
            "type": seg_type,
            "data": {
                "file": _text(data.get("file"))[:300],
                "file_size": _text(data.get("file_size")),
            },
        }
    if seg_type == "face":
        return {"type": "face", "data": {"id": _text(data.get("id"))}}
    if seg_type == "mface":
        return {
            "type": "mface",
            "data": {
                "summary": _text(data.get("summary"))[:200],
                "emoji_id": _text(data.get("emoji_id") or data.get("emojiId"))[:200],
            },
        }
    if seg_type == "json":
        return {"type": "json", "data": {"present": True}}
    if seg_type == "forward":
        return {"type": "forward", "data": {"id": _text(data.get("id"))[:300]}}
    return {"type": seg_type, "data": {}}


def _safe_sender(sender: Any) -> dict[str, str]:
    return {
        "user_id": _text(_get(sender, "user_id")),
        "nickname": _text(_get(sender, "nickname"))[:200],
        "card": _text(_get(sender, "card"))[:200],
        "role": _text(_get(sender, "role")),
    }


def _safe_raw(raw: Any) -> dict[str, Any]:
    segments: list[dict[str, Any]] = []
    for segment in _as_list(_get(raw, "message")):
        safe = _safe_segment(segment)
        if safe:
            segments.append(safe)
    return {
        "post_type": _text(_get(raw, "post_type")),
        "message_type": _text(_get(raw, "message_type")),
        "notice_type": _text(_get(raw, "notice_type")),
        "sub_type": _text(_get(raw, "sub_type")),
        "message_id": _text(_get(raw, "message_id")),
        "group_id": _text(_get(raw, "group_id")),
        "user_id": _text(_get(raw, "user_id")),
        "self_id": _text(_get(raw, "self_id")),
        "time": _get(raw, "time"),
        "group_name": _text(_get(raw, "group_name")),
        "sender": _safe_sender(_get(raw, "sender")),
        "message": segments,
    }


def _reply_meta(raw: Any, event: Any) -> dict[str, Any] | None:
    reply_id = ""
    for segment in _as_list(_get(raw, "message")):
        if isinstance(segment, dict) and segment.get("type") == "reply":
            data = segment.get("data") or {}
            reply_id = _text(data.get("id"))
            break

    component_meta: dict[str, Any] | None = None
    for component in _as_list(getattr(getattr(event, "message_obj", None), "message", None)):
        if type(component).__name__ == "Reply":
            component_meta = {
                "id": _text(getattr(component, "id", "")) or reply_id,
                "sender_id": _text(getattr(component, "sender_id", "")),
                "sender_nickname": _text(getattr(component, "sender_nickname", ""))[:200],
                "text": _text(getattr(component, "message_str", "") or getattr(component, "text", ""))[:1000],
            }
            break

    if component_meta is None and reply_id:
        component_meta = {"id": reply_id}
    if component_meta is not None and reply_id and not component_meta.get("id"):
        component_meta["id"] = reply_id
    return component_meta


@dataclass
class FileUpload:
    platform_id: str
    group_id: str
    group_name: str
    uploader: str
    uploader_name: str
    file_name: str
    file_size: int
    file_id: str
    busid: str
    upload_time: int | None
    event_time: int
    source: str
    message_source_key: str | None = None

    def fingerprint(self) -> str:
        if self.upload_time:
            stamp = self.upload_time
        elif self.source == "poll":
            # 轮询结果没有上传时间时，不能用每次轮询都会变化的观测时间做指纹，
            # 否则同一文件会被反复当成新文件。
            stamp = 0
        else:
            stamp = self.event_time
        return file_fingerprint(
            self.platform_id,
            self.group_id,
            self.file_name,
            self.file_size,
            self.uploader,
            stamp,
        )


def file_fingerprint(
    platform_id: str,
    group_id: str,
    file_name: str,
    file_size: int,
    uploader: str,
    stamp: int,
) -> str:
    raw = f"{platform_id}|{group_id}|{file_name.strip().casefold()}|{int(file_size)}|{uploader}|{int(stamp)}"
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()


@dataclass
class NormalizedMessage:
    platform_id: str
    group_id: str
    message_id: str
    source_key: str
    self_id: str
    group_name: str
    sender_id: str
    sender_nickname: str
    sender_card: str
    event_time: int
    text: str
    at_all: bool
    has_file: bool
    image_count: int
    file_meta: list[dict[str, Any]] = field(default_factory=list)
    image_meta: list[dict[str, Any]] = field(default_factory=list)
    reply_meta: dict[str, Any] | None = None
    raw_json: dict[str, Any] = field(default_factory=dict)


def _extract_media(segments: list[Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    images: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    at_all = False
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        seg_type = segment.get("type")
        data = segment.get("data") or {}
        if not isinstance(data, dict):
            data = {}
        if seg_type == "at" and str(data.get("qq", "")) == "all":
            at_all = True
        elif seg_type == "image":
            images.append(
                {
                    "file": _text(data.get("file"))[:300],
                    "file_size": _text(data.get("file_size")),
                    "sub_type": _text(data.get("subType") or data.get("sub_type")),
                },
            )
        elif seg_type == "file":
            files.append(
                {
                    "file": _text(data.get("file") or data.get("file_name"))[:300],
                    "file_id": _text(data.get("file_id") or data.get("id"))[:300],
                    "file_size": _text(data.get("file_size")),
                },
            )
    return images, files, at_all


def normalize_message(event: Any, now: int | None = None) -> tuple[NormalizedMessage, list[FileUpload]]:
    raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
    if raw is None:
        raw = {}

    platform_id = _text(getattr(event, "get_platform_id", lambda: "")())
    group_id = _text(getattr(event, "get_group_id", lambda: "")() or _get(raw, "group_id"))
    self_id = _text(_get(raw, "self_id") or getattr(getattr(event, "message_obj", None), "self_id", ""))
    raw_sender = _get(raw, "sender") or {}
    sender_id = _text(
        _get(event, "get_sender_id", lambda: "")()
        if callable(getattr(event, "get_sender_id", None))
        else ""
    ) or _text(_get(raw_sender, "user_id") or _get(raw, "user_id"))
    sender_nickname = _text(
        _get(event, "get_sender_name", lambda: "")()
        if callable(getattr(event, "get_sender_name", None))
        else ""
    ) or _text(_get(raw_sender, "nickname"))
    sender_card = _text(_get(raw_sender, "card"))
    group_name = _text(_get(raw, "group_name"))
    if not group_name:
        group_obj = getattr(getattr(event, "message_obj", None), "group", None)
        group_name = _text(getattr(group_obj, "group_name", ""))
    if group_name in {"N/A", ""}:
        group_name = ""

    message_id = _text(_get(raw, "message_id") or getattr(getattr(event, "message_obj", None), "message_id", ""))
    event_time = normalize_timestamp(_get(raw, "time"), fallback=now or int(time.time()))
    segments = _as_list(_get(raw, "message"))
    images, files, at_all = _extract_media(segments)

    text = _text(
        getattr(event, "get_message_str", lambda: "")()
        if callable(getattr(event, "get_message_str", None))
        else getattr(event, "message_str", "")
    ).strip()

    if message_id:
        source_key = f"msg:{platform_id}:{group_id}:{message_id}"
    else:
        digest_src = json.dumps(
            [platform_id, group_id, self_id, sender_id, event_time, text, images, files, at_all],
            ensure_ascii=False,
            sort_keys=True,
        )
        stable = hashlib.sha1(digest_src.encode("utf-8", "replace")).hexdigest()[:24]
        message_id = f"hash-{stable}"
        source_key = f"msg:{platform_id}:{group_id}:h:{stable}"

    message = NormalizedMessage(
        platform_id=platform_id,
        group_id=group_id,
        message_id=message_id,
        source_key=source_key,
        self_id=self_id,
        group_name=group_name,
        sender_id=sender_id,
        sender_nickname=sender_nickname,
        sender_card=sender_card,
        event_time=event_time,
        text=text,
        at_all=at_all,
        has_file=bool(files),
        image_count=len(images),
        file_meta=files,
        image_meta=images,
        reply_meta=_reply_meta(raw, event),
        raw_json=_safe_raw(raw),
    )

    uploads: list[FileUpload] = []
    for index, file_meta in enumerate(files):
        uploads.append(
            FileUpload(
                platform_id=platform_id,
                group_id=group_id,
                group_name=group_name,
                uploader=sender_id,
                uploader_name=sender_nickname or sender_card,
                file_name=file_meta.get("file") or "未命名文件",
                file_size=_int(file_meta.get("file_size")),
                file_id=file_meta.get("file_id") or "",
                busid="",
                upload_time=None,
                event_time=event_time,
                source="message",
                message_source_key=source_key,
            ),
        )
    return message, uploads


def normalize_group_upload(event: Any, now: int | None = None) -> FileUpload | None:
    raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
    if raw is None:
        raw = {}
    if _text(_get(raw, "notice_type")) != "group_upload":
        return None
    file_obj = _get(raw, "file") or {}
    if not isinstance(file_obj, dict):
        file_obj = {}
    group_id = _text(_get(raw, "group_id") or getattr(event, "get_group_id", lambda: "")())
    group_name = _text(_get(raw, "group_name"))
    uploader = _text(_get(raw, "user_id") or _get(raw, "operator_id"))
    uploader_name = _text(_get(raw, "sender", {}).get("nickname") if isinstance(_get(raw, "sender"), dict) else "")
    platform_id = _text(getattr(event, "get_platform_id", lambda: "")())
    event_time = normalize_timestamp(_get(raw, "time"), fallback=now or int(time.time()))
    return FileUpload(
        platform_id=platform_id,
        group_id=group_id,
        group_name=group_name,
        uploader=uploader,
        uploader_name=uploader_name,
        file_name=_text(file_obj.get("name") or file_obj.get("file_name") or file_obj.get("file")) or "未命名文件",
        file_size=_int(file_obj.get("size") or file_obj.get("file_size")),
        file_id=_text(file_obj.get("id") or file_obj.get("file_id")),
        busid=_text(file_obj.get("busid") or file_obj.get("bizid")),
        upload_time=None,
        event_time=event_time,
        source="notice",
    )


def normalize_polled_file(
    platform_id: str,
    group_id: str,
    group_name: str,
    item: Any,
    event_time: int,
) -> FileUpload:
    item = item if isinstance(item, dict) else {}
    upload_time = item.get("upload_time")
    norm_upload_time = normalize_timestamp(upload_time, fallback=0) if upload_time else None
    if norm_upload_time == 0:
        norm_upload_time = None
    return FileUpload(
        platform_id=platform_id,
        group_id=group_id,
        group_name=group_name,
        uploader=_text(item.get("uploader")),
        uploader_name=_text(item.get("uploader_name")),
        file_name=_text(item.get("file_name") or item.get("name") or item.get("file")) or "未命名文件",
        file_size=_int(item.get("file_size") or item.get("size")),
        file_id=_text(item.get("file_id") or item.get("id")),
        busid=_text(item.get("busid")),
        upload_time=norm_upload_time,
        event_time=int(event_time),
        source="poll",
    )
