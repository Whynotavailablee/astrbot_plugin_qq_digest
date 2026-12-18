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


def _section_label(item: Any) -> str:
    if item.kind == "at_all":
        return "@全体成员"
    if item.kind == "notice":
        action = getattr(item, "notice_action", "") or ""
        suffix = {"published": "发布", "updated": "更新", "removed": "删除"}.get(action, "")
        return "群公告" + (f"·{suffix}" if suffix else "")
    if item.kind == "file":
        return "群文件"
    if item.priority == 3:
        return "重要"
    return "其他"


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
    header = [
        "【QQ群摘要】",
        f"时段：{format_localtime(window_start, tz)} ~ {format_localtime(window_end, tz)}",
        "概况：" + format_stats(stats),
    ]
    if empty:
        header.append("本时段没有采集到新增消息。")
        return "\n".join(header)

    if overview and overview.strip():
        header.append(overview.strip())
    lines: list[str] = list(header)

    sections = [
        ("【优先关注】", [x for x in items if x.priority <= 2]),
        ("【重要通知与待办】", [x for x in items if x.priority == 3]),
        ("【其他值得关注】", [x for x in items if x.priority >= 4]),
    ]
    for title, section_items in sections:
        if not section_items:
            continue
        lines.append("")
        lines.append(title)
        for index, item in enumerate(section_items, start=1):
            label = _section_label(item)
            lines.append(f"{index}. 【{label}】{item.group} {item.time}")
            title_text = (item.title or "").strip()
            summary_text = (item.summary or "").strip()
            if title_text:
                lines.append(f"   标题：{title_text}")
            if summary_text and summary_text != title_text:
                lines.append(f"   摘要：{summary_text}")
            extras: list[str] = []
            if getattr(item, "owner", ""):
                extras.append(f"负责人：{item.owner}")
            if getattr(item, "deadline", ""):
                extras.append(f"截止：{item.deadline}")
            if extras:
                lines.append("   " + "；".join(extras))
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
