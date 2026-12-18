"""转录生成、摘要渲染与长文本分块。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from .sources import SourceItem
from .timeutil import format_localtime


def human_size(size: int | float | None) -> str:
    try:
        value = float(size or 0)
    except (TypeError, ValueError):
        value = 0.0
    if value <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    index = 0
    while value >= 1024 and index < len(units) - 1:
        value /= 1024.0
        index += 1
    if index == 0:
        return f"{int(value)} B"
    return f"{value:.1f} {units[index]}"


def split_text_soft(text: str, limit: int) -> list[str]:
    """按字符上限切分，优先换行/段落边界，过长单行硬切。"""
    if limit < 1:
        limit = 1
    text = text or ""
    if len(text) <= limit:
        return [text] if text else []
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = window.rfind("\n\n")
        if cut < limit // 3:
            cut = window.rfind("\n")
        if cut < limit // 3:
            cut = max(window.rfind("。"), window.rfind("！"), window.rfind("？"))
        if cut < limit // 3:
            cut = limit - 1
        cut += 1
        chunk = remaining[:cut]
        if chunk:
            chunks.append(chunk)
        remaining = remaining[cut:]
    if remaining:
        chunks.append(remaining)
    return chunks


@dataclass
class TranscriptBlock:
    source_id: str
    text: str


def _message_markers(source: SourceItem) -> list[str]:
    markers: list[str] = []
    if source.at_all:
        markers.append("@全体成员")
    if source.image_count:
        markers.append(f"图片x{source.image_count}")
    for meta in source.file_metas:
        markers.append(
            f"文件:{meta.get('file') or '未命名文件'}({human_size(meta.get('file_size'))})",
        )
    return markers


def _source_header(source: SourceItem, tz: Any, continuation: str = "") -> str:
    stamp = format_localtime(source.display_time, tz)
    group = source.group_label
    if source.source_type == "message":
        header = f"[{source.source_id}] {stamp} | {group} | {source.sender or '未知发送者'}"
        markers = _message_markers(source)
        if markers:
            header += " | " + " ".join(f"[{m}]" for m in markers)
    elif source.source_type == "notice":
        action_label = {
            "published": "群公告发布",
            "updated": "群公告更新",
            "removed": "群公告删除",
        }.get(source.notice_action, "群公告")
        header = f"[{source.source_id}] {stamp} | {group} | {action_label}"
        if source.sender:
            header += f" | 发布者:{source.sender}"
        if source.notice_publish_time:
            header += f" | 发布时间:{format_localtime(source.notice_publish_time, tz)}"
    else:
        meta = source.file_meta or {}
        header = (
            f"[{source.source_id}] {stamp} | {group} | 群文件 | "
            f"{meta.get('file_name') or '未命名文件'} | "
            f"{human_size(meta.get('file_size'))} | "
            f"上传者:{meta.get('uploader_name') or meta.get('uploader') or '未知'}"
        )
    if continuation:
        header += f"（续 {continuation}）"
    return header


def format_source_blocks(
    source: SourceItem,
    tz: Any,
    max_message_chars: int,
) -> list[TranscriptBlock]:
    """把一个来源渲染成 1..N 个转录块；所有块都带同一个来源 ID。"""
    blocks: list[TranscriptBlock] = []
    if source.source_type in {"message", "notice"}:
        chunks = split_text_soft(source.text, max_message_chars) or [""]
        reply_line = ""
        if source.source_type == "message" and source.reply_meta:
            reply = source.reply_meta
            sender = reply.get("sender_nickname") or reply.get("sender_id") or ""
            quoted = str(reply.get("text") or "").strip()
            if quoted:
                reply_line = f"  回复 {sender}: {quoted[:500]}"
            else:
                reply_line = f"  回复 {sender or '未知'}"
        for index, chunk in enumerate(chunks):
            continuation = f"{index + 1}/{len(chunks)}" if len(chunks) > 1 else ""
            lines = [_source_header(source, tz, continuation)]
            if reply_line and index == 0:
                lines.append(reply_line)
            if chunk.strip():
                lines.append("  " + chunk.replace("\n", "\n  "))
            else:
                lines.append("  （无文本）")
            blocks.append(TranscriptBlock(source.source_id, "\n".join(lines)))
    else:
        blocks.append(TranscriptBlock(source.source_id, _source_header(source, tz)))
    return blocks


@dataclass
class TranscriptBatch:
    text: str
    source_ids: tuple[str, ...]


def build_transcript_batches(
    sources: Iterable[SourceItem],
    tz: Any,
    max_message_chars: int,
    max_batch_chars: int,
) -> list[TranscriptBatch]:
    blocks: list[TranscriptBlock] = []
    for source in sources:
        blocks.extend(format_source_blocks(source, tz, max_message_chars))

    batches: list[TranscriptBatch] = []
    current_text = ""
    current_ids: list[str] = []
    seen_ids: set[str] = set()

    def flush() -> None:
        nonlocal current_text, current_ids, seen_ids
        if current_text.strip():
            batches.append(
                TranscriptBatch(current_text.rstrip(), tuple(current_ids)),
            )
        current_text = ""
        current_ids = []
        seen_ids = set()

    for block in blocks:
        block_text = block.text
        # 单个块若超过批次预算，按字符硬切，但仍保留同一个来源 ID。
        pieces = split_text_soft(block_text, max(200, max_batch_chars - 1)) or [block_text]
        for piece in pieces:
            piece = piece.strip("\n")
            if not piece:
                continue
            addition = (piece if not current_text else "\n\n" + piece)
            if current_text and len(current_text) + len(addition) > max_batch_chars:
                flush()
                addition = piece
            current_text += addition
            if block.source_id not in seen_ids:
                seen_ids.add(block.source_id)
                current_ids.append(block.source_id)
    flush()
    return batches


def mandatory_summary_text(sources: Iterable[SourceItem], tz: Any) -> str:
    lines: list[str] = []
    for source in sources:
        if not source.mandatory:
            continue
        stamp = format_localtime(source.display_time, tz)
        if source.source_type == "notice":
            label = {
                "published": "群公告发布",
                "updated": "群公告更新",
                "removed": "群公告删除",
            }.get(source.notice_action, "群公告")
            content = (source.text or "").replace("\n", " ")[:120]
            lines.append(f"- [{source.source_id}] {stamp} | {source.group_label} | {label} | {content}")
        elif source.source_type == "file":
            meta = source.file_meta or {}
            lines.append(
                f"- [{source.source_id}] {stamp} | {source.group_label} | 群文件 | "
                f"{meta.get('file_name') or '未命名文件'} | {human_size(meta.get('file_size'))}",
            )
        else:
            content = (source.text or "").replace("\n", " ")[:120]
            lines.append(
                f"- [{source.source_id}] {stamp} | {source.group_label} | {source.sender or '未知发送者'} | "
                f"{content or '（无文本/附件消息）'}",
            )
    return "\n".join(lines)


def format_stats(stats: dict[str, int]) -> str:
    return (
        f"共 {stats.get('groups', 0)} 个群，采集 {stats.get('messages', 0)} 条消息；"
        f"@全体成员 {stats.get('at_all', 0)} 条，群公告 {stats.get('notices', 0)} 条，"
        f"群文件/含文件消息 {stats.get('files', 0)} 条。"
    )


def _item_value(item: Any, key: str, default: Any = "") -> Any:
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _section_label(item: Any) -> str:
    kind = _item_value(item, "kind")
    if kind == "at_all":
        return "@全体成员"
    if kind == "notice":
        return "群公告"
    if kind == "file":
        return "群文件"
    if int(_item_value(item, "priority", 4) or 4) == 3:
        return "重要"
    return "其他"


def _compact_time(item: Any) -> str:
    start = str(_item_value(item, "start_time") or _item_value(item, "time") or "").strip()
    end = str(_item_value(item, "end_time") or "").strip()
    if start and end and end != start:
        return f"{start}~{end}"
    return start or end


def render_digest(
    *,
    items: list[Any],
    stats: dict[str, int],
    overview: str,
    window_start: int,
    window_end: int,
    tz: Any,
    empty: bool,
) -> str:
    """浏览用紧凑摘要：每条只有标题、群、起止时间、地点。"""
    lines = [
        "【QQ群摘要】",
        f"时段：{format_localtime(window_start, tz)} ~ {format_localtime(window_end, tz)}",
    ]
    if empty:
        lines.append("本时段无新增。")
        return "\n".join(lines)

    for index, item in enumerate(items, start=1):
        marker = _section_label(item)
        group = str(getattr(item, "group", "") or "").strip()
        time_text = _compact_time(item)
        location = str(getattr(item, "location", "") or "").strip()
        title = str(getattr(item, "title", "") or "").strip()
        if not title:
            title = str(getattr(item, "summary", "") or "").strip()[:60]
        parts = [f"{index}. [{marker}]"]
        if group:
            parts.append(group)
        if time_text:
            parts.append(time_text)
        parts.append(f"地点：{location or '未明确'}")
        if title:
            parts.append(title)
        lines.append("｜".join(parts))

    if items:
        lines.append("详情：/工作秘书 详情 <条目编号>（引用摘要消息后可直接发“详情 <条目编号>”）。")
    return "\n".join(lines).strip()


def render_detail(
    digest_id: int,
    window_start: int,
    window_end: int,
    items: list[Any],
    tz: Any,
    *,
    total_items: int | None = None,
    selected_number: int | None = None,
) -> str:
    """详情命令第一段：详细摘要（不依赖模型）。"""
    header = f"【摘要详情】#{int(digest_id)}"
    if selected_number is not None:
        header += f" · 第 {int(selected_number)} 条"
        if total_items:
            header += f"（共 {int(total_items)} 条）"
    lines = [
        header,
        f"时段：{format_localtime(window_start, tz)} ~ {format_localtime(window_end, tz)}",
    ]
    for offset, item in enumerate(items):
        index = int(selected_number) if selected_number is not None else offset + 1
        marker = _section_label(item)
        group = str(_item_value(item, "group") or "").strip()
        time_text = _compact_time(item)
        location = str(_item_value(item, "location") or "").strip()
        title = str(_item_value(item, "title") or "").strip()
        summary = str(_item_value(item, "summary") or "").strip()
        head = [f"{index}. [{marker}]"]
        if group:
            head.append(group)
        if time_text:
            head.append(time_text)
        head.append(f"地点：{location or '未明确'}")
        lines.append("｜".join(head))
        if title:
            lines.append(f"标题：{title}")
        if summary:
            lines.append(f"摘要：{summary}")
        extras: list[str] = []
        if _item_value(item, "owner"):
            extras.append(f"负责人：{_item_value(item, 'owner')}")
        if _item_value(item, "deadline"):
            extras.append(f"截止：{_item_value(item, 'deadline')}")
        source_ids = _item_value(item, "source_ids", []) or []
        if isinstance(source_ids, list) and source_ids:
            extras.append("来源：" + ",".join(str(value) for value in source_ids))
        if extras:
            lines.append("｜".join(extras))
    return "\n".join(lines).strip()


def render_original_document(doc: dict[str, Any], tz: Any) -> str:
    """详情命令后续消息：一条来源的原文/元数据。"""
    # 延迟导入，避免 render 与 sources 的循环依赖。
    import json

    source_id = str(doc.get("source_id") or "")
    source_type = str(doc.get("source_type") or "")
    group = str(doc.get("group_name") or doc.get("group_id") or "未知群")
    stamp = format_localtime(int(doc.get("event_time") or 0), tz)
    lines = [
        f"【原文｜摘要 #{doc.get('digest_id')}｜{source_id}】",
        f"群：{group}",
        f"时间：{stamp}",
    ]
    if source_type == "message":
        lines.append(f"类型：群消息｜发送者：{doc.get('sender_name') or '未知'}")
    elif source_type == "notice":
        lines.append(f"类型：群公告｜发布者：{doc.get('sender_name') or '未知'}")
    elif source_type == "file":
        lines.append(f"类型：群文件｜上传者：{doc.get('sender_name') or '未知'}")
    else:
        lines.append("类型：" + (source_type or "未知"))

    try:
        meta = json.loads(str(doc.get("meta_json") or "{}"))
    except (TypeError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    if source_type == "notice":
        action = {"published": "发布", "updated": "更新", "removed": "删除"}.get(
            str(meta.get("notice_action") or ""),
            "变更",
        )
        lines.append(f"公告状态：{action}")
        publish_time = int(meta.get("notice_publish_time") or 0)
        if publish_time:
            lines.append(f"发布时间：{format_localtime(publish_time, tz)}")
    elif source_type == "message":
        if meta.get("at_all"):
            lines.append("标记：@全体成员")
        if int(meta.get("image_count") or 0):
            lines.append(f"图片：{int(meta.get('image_count'))} 张（仅元数据）")
        for file_meta in meta.get("file_metas") or []:
            if isinstance(file_meta, dict):
                lines.append(
                    "文件："
                    + str(file_meta.get("file") or "未命名文件")
                    + f"（{human_size(file_meta.get('file_size'))}）"
                )
        reply = meta.get("reply_meta")
        if isinstance(reply, dict):
            sender = reply.get("sender_nickname") or reply.get("sender_id") or "未知"
            quoted = str(reply.get("text") or "").strip()
            lines.append(f"回复：{sender}" + (f"：{quoted[:500]}" if quoted else ""))
    elif source_type == "file":
        file_meta = meta.get("file_meta") if isinstance(meta.get("file_meta"), dict) else {}
        lines.append(f"文件名：{file_meta.get('file_name') or '未命名文件'}")
        lines.append(f"大小：{human_size(file_meta.get('file_size'))}")
        lines.append(f"来源：{file_meta.get('source') or '未知'}")
        lines.append("说明：仅保存文件名、大小、上传者等元数据，未下载文件内容。")

    text = str(doc.get("content_text") or "")
    lines.append("")
    lines.append(text if text.strip() else "（无文本内容）")
    return "\n".join(lines).strip()


def split_output_parts(text: str, limit: int) -> list[str]:
    """把最终摘要切成可逐条私聊发送的段；优先段落/换行边界。"""
    text = (text or "").strip()
    if not text:
        return []
    limit = max(50, int(limit))
    if len(text) <= limit:
        return [text]
    reserve = 16
    chunks = split_text_soft(text, max(1, limit - reserve))
    if len(chunks) <= 1:
        # split_text_soft 理论上不会走到这里，保底硬切。
        chunks = [text[i : i + max(1, limit - reserve)] for i in range(0, len(text), max(1, limit - reserve))]
    if len(chunks) <= 1:
        return [text[:limit]]
    parts: list[str] = []
    total = len(chunks)
    for index, chunk in enumerate(chunks, start=1):
        prefix = f"【{index}/{total}】\n"
        part = prefix + chunk.strip()
        if len(part) > limit:
            part = part[:limit]
        parts.append(part)
    return parts
