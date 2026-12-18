"""业务编排：采集、轮询、定时摘要、可靠发送与状态。"""

from __future__ import annotations

import asyncio
import time
from dataclasses import asdict
from typing import Any

from .config import PluginConfig
from .db import Database
from .digest import DigestGenerator, LLMTransportError
from .normalize import normalize_group_upload, normalize_message
from .onebot import ClientNotReady
from .originals import build_original_documents
from .render import (
    render_detail,
    render_digest,
    render_original_document,
    split_output_parts,
)
from .sources import build_sources, sources_by_id
from .timeutil import (
    format_localtime,
    latest_occurrence,
    next_occurrence,
)


class QQDigestService:
    def __init__(
        self,
        *,
        context: Any,
        config: PluginConfig,
        db: Database,
        llm: Any,
        messenger: Any,
        reader: Any,
        logger: Any,
        originals: Any | None = None,
        clock: Any | None = None,
    ) -> None:
        self.context = context
        self.config = config
        self.db = db
        self.llm = llm
        self.messenger = messenger
        self.reader = reader
        self.logger = logger
        self.originals = originals
        self._clock = clock or time.time
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._worker_task: asyncio.Task | None = None
        self._poll_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._manual_requested = False
        self._not_before = 0
        self._started = False
        self.start_note = ""

    # ------------------------------------------------------------- lifecycle
    def _now(self) -> int:
        return int(self._clock())

    @property
    def running(self) -> bool:
        return bool(
            self._worker_task is not None
            and not self._worker_task.done()
            and self._poll_task is not None
            and not self._poll_task.done(),
        )

    @property
    def originals_ready(self) -> bool:
        return bool(
            self.config.originals_enabled
            and self.originals is not None
        )

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._stop.clear()
        if not self.config.collection_ready:
            reasons = "；".join(self.config.not_ready_reasons())
            self.start_note = f"未启动后台任务：{reasons}"
            self.logger.warning(self.start_note)
            return

        now = self._now()
        cursor = self.db.init_cursor(now)
        if not self.config.catch_up:
            latest = latest_occurrence(now, self.config.schedule_times, self.config.timezone)
            if latest is not None and latest > cursor:
                self._not_before = int(
                    next_occurrence(now, self.config.schedule_times, self.config.timezone) or 0,
                )
        else:
            self._not_before = 0

        self._worker_task = asyncio.create_task(self._worker_loop(), name="qq_digest_worker")
        self._poll_task = asyncio.create_task(self._poll_loop(), name="qq_digest_poller")
        self.start_note = "后台任务已启动"
        self.logger.info(
            "QQ 摘要服务已启动：群=%d，计划=%s，时区=%s",
            len(self.config.monitored_groups),
            self.config.schedule_text,
            self.config.timezone_name,
        )

    async def stop(self) -> None:
        self._started = False
        self._stop.set()
        self._wake.set()
        tasks = [task for task in (self._worker_task, self._poll_task) if task is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._worker_task = None
        self._poll_task = None
        self.logger.info("QQ 摘要服务已停止")

    # -------------------------------------------------------------- capture
    def capture_group_event(self, event: Any, now: int | None = None) -> dict[str, Any]:
        """同步记录受监控群的普通消息或群上传通知；不做网络/LLM 调用。"""
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if raw is None:
            raw = {}
        group_id = str(
            (event.get_group_id() if callable(getattr(event, "get_group_id", None)) else "")
            or (raw.get("group_id") if hasattr(raw, "get") else "")
            or "",
        )
        if not group_id:
            return {"recorded": False, "reason": "no_group_id"}
        platform_id = str(event.get_platform_id())
        self_id = str(
            (raw.get("self_id") if hasattr(raw, "get") else "")
            or (event.get_self_id() if callable(getattr(event, "get_self_id", None)) else "")
            or "",
        )
        group_name = str(
            (raw.get("group_name") if hasattr(raw, "get") else "")
            or getattr(getattr(getattr(event, "message_obj", None), "group", None), "group_name", "")
            or "",
        )
        if group_name == "N/A":
            group_name = ""
        now = int(now if now is not None else self._now())
        self.db.ensure_group_state(platform_id, group_id, group_name, self_id, now)

        post_type = str(raw.get("post_type") if hasattr(raw, "get") else "")
        if post_type == "notice":
            notice_type = str(raw.get("notice_type") if hasattr(raw, "get") else "")
            if notice_type == "group_upload":
                upload = normalize_group_upload(event, now)
                if upload is not None and upload.group_id and upload.platform_id:
                    file_id = self.db.record_file(upload, now)
                    return {"recorded": True, "kind": "file", "file_id": file_id}
                return {"recorded": False, "reason": "invalid_upload"}
            return {"recorded": False, "reason": "ignored_notice"}

        if post_type != "message":
            return {"recorded": False, "reason": "not_message"}

        message, uploads = normalize_message(event, now)
        if not message.group_id or not message.platform_id:
            return {"recorded": False, "reason": "invalid_message"}
        inserted = self.db.insert_message(message, now)
        file_ids: list[int] = []
        for upload in uploads:
            file_ids.append(self.db.record_file(upload, now))
        return {
            "recorded": True,
            "kind": "message",
            "inserted": inserted,
            "message_source_key": message.source_key,
            "file_ids": file_ids,
            "at_all": message.at_all,
            "has_file": message.has_file,
            "image_count": message.image_count,
            "reply": bool(message.reply_meta),
        }

    def learn_binding(
        self,
        *,
        platform_id: str,
        self_id: str,
        target_qq: str,
        umo: str,
        now: int | None = None,
    ) -> bool:
        if not self.config.target_qq or str(target_qq) != self.config.target_qq:
            return False
        now = int(now if now is not None else self._now())
        self.db.set_binding(str(platform_id), str(self_id), str(target_qq), str(umo), now)
        return True

    def _save_originals(
        self,
        *,
        digest_id: int,
        items: list[dict[str, Any]],
        sources: list[Any],
        now: int,
    ) -> tuple[bool, str | None]:
        if not self.config.originals_enabled:
            return True, None
        if self.originals is None:
            return False, "原文库未初始化"
        try:
            docs = build_original_documents(
                digest_id=digest_id,
                digest_items=items,
                source_map=sources_by_id(sources),
                config=self.config,
                now=now,
            )
            self.originals.save_documents(docs)
            if docs:
                self.logger.info("原文已保存：digest=%s，条目=%d", digest_id, len(docs))
            return True, None
        except Exception as exc:  # 原文库故障不能静默降级
            self.logger.exception("写入原文库失败")
            return False, f"写入原文库失败: {type(exc).__name__}"

    def _purge_items_if_no_originals(self, digest_id: int, now: int) -> None:
        keep = False
        if self.config.originals_enabled and self.originals is not None:
            try:
                keep = self.originals.count_for_digest(digest_id) > 0
            except Exception:
                keep = True
        if not keep:
            self.db.purge_digest_items(digest_id, now)

    def _resolve_digest_id(
        self,
        quoted_message_ids: list[str] | None = None,
    ) -> int | None:
        candidates: list[int] = []
        for message_id in quoted_message_ids or []:
            try:
                candidates.extend(self.db.get_digest_ids_by_message_id(str(message_id)))
            except Exception:
                continue
        if candidates:
            return max(candidates)
        last = self.db.last_sent_digest()
        return int(last["id"]) if last else None

    @staticmethod
    def _parse_item_number(item_hint: str | None) -> tuple[bool, int | None]:
        """将“详情 N”的 N 解析为摘要条目编号（从 1 开始）。"""
        if item_hint is None or not str(item_hint).strip():
            return True, None
        text = str(item_hint).strip().lstrip("#")
        if not text.isdigit():
            return False, None
        number = int(text)
        if number < 1:
            return False, None
        return True, number

    async def _send_text_chunks(
        self,
        *,
        text: str,
        platform_id: str,
        self_id: str,
        target_qq: str,
    ) -> tuple[bool, str | None]:
        parts = split_output_parts(text, self.config.max_part_chars)
        for part in parts:
            ok, _, error = await self.send_private_reply(
                platform_id=platform_id,
                self_id=self_id,
                target_qq=target_qq,
                text=part,
            )
            if not ok:
                return False, error or "私聊发送失败"
            await asyncio.sleep(0.2)
        return True, None

    async def send_detail(
        self,
        *,
        item_hint: str | None,
        quoted_message_ids: list[str] | None,
        platform_id: str,
        self_id: str,
        target_qq: str,
    ) -> tuple[bool, str | None]:
        """详情命令：发送整份摘要，或仅发送第 N 条及其关联的原文。"""
        valid, item_number = self._parse_item_number(item_hint)
        if not valid:
            return await self._send_text_chunks(
                text="详情编号必须是正整数，例如 /工作秘书 详情 1。",
                platform_id=platform_id,
                self_id=self_id,
                target_qq=target_qq,
            )
        digest_id = self._resolve_digest_id(quoted_message_ids)
        if digest_id is None:
            return await self._send_text_chunks(
                text="未找到对应摘要。请使用 /工作秘书 详情 <条目编号>，或引用摘要消息后发送“详情 <条目编号>”。",
                platform_id=platform_id,
                self_id=self_id,
                target_qq=target_qq,
            )
        digest = self.db.get_digest(digest_id)
        if digest is None:
            return False, "摘要不存在"
        items = self.db.get_digest_items(digest_id)
        if not items:
            return await self._send_text_chunks(
                text=(
                    f"【摘要详情】#{digest_id}\n"
                    "该摘要的条目已超过保留期、已清理，或未保存可查看的条目。"
                ),
                platform_id=platform_id,
                self_id=self_id,
                target_qq=target_qq,
            )
        selected_items = items
        selected_source_ids: set[str] | None = None
        if item_number is not None:
            if item_number > len(items):
                return await self._send_text_chunks(
                    text=(
                        f"【摘要详情】#{digest_id}\n"
                        f"本次摘要共 {len(items)} 条，没有第 {item_number} 条。"
                        f"请使用 /工作秘书 详情 <1-{len(items)}> 查看。"
                    ),
                    platform_id=platform_id,
                    self_id=self_id,
                    target_qq=target_qq,
                )
            selected_items = [items[item_number - 1]]
            raw_source_ids = selected_items[0].get("source_ids")
            selected_source_ids = (
                {str(value) for value in raw_source_ids if str(value)}
                if isinstance(raw_source_ids, list)
                else set()
            )
        detail_text = render_detail(
            digest_id,
            int(digest["window_start"]),
            int(digest["window_end"]),
            selected_items,
            self.config.timezone,
            total_items=len(items),
            selected_number=item_number,
        )
        ok, error = await self._send_text_chunks(
            text=detail_text,
            platform_id=platform_id,
            self_id=self_id,
            target_qq=target_qq,
        )
        if not ok:
            return False, error

        docs: list[dict[str, Any]] = []
        if self.originals_ready and self.originals is not None:
            try:
                docs = self.originals.list_for_digest(digest_id)
            except Exception as exc:
                self.logger.exception("读取原文库失败")
                await self._send_text_chunks(
                    text="详细摘要已发送，但读取原文库失败，请查看 AstrBot 日志。",
                    platform_id=platform_id,
                    self_id=self_id,
                    target_qq=target_qq,
                )
                return False, f"读取原文库失败: {type(exc).__name__}"
        if selected_source_ids is not None:
            docs = [
                doc
                for doc in docs
                if str(doc.get("source_id") or "") in selected_source_ids
            ]
        if not docs:
            await self._send_text_chunks(
                text=(
                    "该条摘要没有保存可发送的原文（可能未启用对应保存类别、原文已过期或该条为普通闲聊）。"
                    if item_number is not None
                    else "该摘要没有保存可发送的原文（可能未启用对应保存类别、原文已过期或该条为普通闲聊）。"
                ),
                platform_id=platform_id,
                self_id=self_id,
                target_qq=target_qq,
            )
            return True, None
        for doc in docs:
            text = render_original_document(doc, self.config.timezone)
            ok, error = await self._send_text_chunks(
                text=text,
                platform_id=platform_id,
                self_id=self_id,
                target_qq=target_qq,
            )
            if not ok:
                return False, error
        return True, None

    # --------------------------------------------------------------- status
    async def send_private_reply(
        self,
        *,
        platform_id: str,
        self_id: str,
        target_qq: str,
        text: str,
    ) -> tuple[bool, dict[str, Any] | None, str | None]:
        return await self.messenger.send_private_reply(
            platform_id=platform_id,
            self_id=self_id,
            target_qq=target_qq,
            text=text,
        )

    async def send_private_file(
        self,
        *,
        platform_id: str,
        self_id: str,
        target_qq: str,
        file_path: Any,
        name: str,
    ) -> tuple[bool, dict[str, Any] | None, str | None]:
        return await self.messenger.upload_private_file(
            platform_id=platform_id,
            self_id=self_id,
            target_qq=target_qq,
            file_path=file_path,
            name=name,
        )

    async def test_push(
        self,
        *,
        platform_id: str,
        self_id: str,
        target_qq: str,
        now: int | None = None,
    ) -> tuple[bool, str | None]:
        now = int(now if now is not None else self._now())
        stamp = format_localtime(now, self.config.timezone, "%Y-%m-%d %H:%M:%S")
        text = (
            "【QQ群摘要】测试推送\n"
            f"发送时间：{stamp}\n"
            "这是一条由 /工作秘书 测试推送 触发的私聊测试消息。"
        )
        ok, _, error = await self.send_private_reply(
            platform_id=platform_id,
            self_id=self_id,
            target_qq=target_qq,
            text=text,
        )
        return ok, error

    def trigger_now(self) -> tuple[bool, str]:
        if not self.config.collection_ready:
            return False, "插件未启用或配置不完整：" + "；".join(self.config.not_ready_reasons())
        if not self.running:
            return False, self.start_note or "后台任务未运行"
        self._manual_requested = True
        self.db.delete_state("retry_not_before")
        self.db.set_state("failure_count", "0")
        self._wake.set()
        return True, "已开始汇总"

    async def status_text(self) -> str:
        now = self._now()
        binding = self.db.get_binding()
        cursor = self.db.get_cursor()
        pending = self.db.count_pending_digests()
        last_digest = self.db.last_digest()
        next_plan = (
            next_occurrence(now, self.config.schedule_times, self.config.timezone)
            if self.config.schedule_times
            else None
        )
        lines = [
            "【工作秘书状态】",
            f"配置启用：{'是' if self.config.enabled else '否'}",
            f"采集就绪：{'是' if self.config.collection_ready else '否'}",
            f"后台运行：{'是' if self.running else '否'}",
            f"监控群：{len(self.config.monitored_groups)} 个",
            f"目标 QQ：{'已配置' if self.config.has_target else '未配置'}",
            f"模型提供商：{self.config.provider_id or '未配置'}",
            f"计划：{self.config.schedule_text}（{self.config.timezone_name}）",
            f"下次计划：{format_localtime(next_plan, self.config.timezone, '%Y-%m-%d %H:%M') if next_plan else '无'}",
            f"上次成功摘要游标：{format_localtime(cursor, self.config.timezone, '%Y-%m-%d %H:%M:%S') if cursor else '未初始化'}",
            f"待发送摘要：{pending} 条",
            f"数据目录：{self.config.storage_dir or '默认插件数据目录'}",
            (
                f"原文库：启用，已存 {self.originals.total_count()} 条，保留 {self.config.original_retention_days} 天"
                if self.originals_ready and self.originals is not None
                else "原文库：未启用"
            ),
        ]
        if binding:
            lines.append(
                f"私聊绑定：平台 {binding.get('platform_id')}，机器人 {binding.get('self_id') or '未知'}，"
                f"目标 QQ {binding.get('target_qq')}",
            )
        else:
            lines.append("私聊绑定：未绑定")
        if last_digest:
            status = last_digest.get("status")
            sent_at = last_digest.get("sent_at")
            lines.append(
                f"最近摘要：{status}"
                + (f"，发送于 {format_localtime(sent_at, self.config.timezone, '%Y-%m-%d %H:%M:%S')}" if sent_at else ""),
            )
            if last_digest.get("error"):
                lines.append(f"最近摘要错误：{str(last_digest['error'])[:200]}")
        last_error = self.db.get_state("last_error")
        if last_error:
            lines.append(f"最近错误：{last_error[:200]}")
        poll_error = self.db.get_state("last_poll_error")
        if poll_error:
            lines.append(f"最近轮询问题：{poll_error[:200]}")
        for warning in self.config.warnings:
            lines.append(f"配置提示：{warning}")
        if self.start_note:
            lines.append(f"启动说明：{self.start_note}")
        return "\n".join(lines)

    # ----------------------------------------------------------- digest core
    async def _service_once(self, now: int | None = None) -> None:
        now = int(now if now is not None else self._now())
        manual = self._manual_requested
        self._manual_requested = False

        if not self.config.collection_ready:
            return
        cursor = self.db.get_cursor()
        if cursor is None:
            cursor = self.db.init_cursor(now)

        async with self._lock:
            # 先续发未完成的摘要。
            pending = self.db.get_pending_digest()
            if pending is not None:
                sent = await self._send_pending(pending, now)
                if not sent:
                    return
                cursor = self.db.get_cursor() or cursor

            retry_raw = self.db.get_state("retry_not_before", "0") or "0"
            try:
                retry_not_before = int(retry_raw)
            except ValueError:
                retry_not_before = 0
            if not manual and now < retry_not_before:
                return

            due = manual
            if not due:
                latest = latest_occurrence(now, self.config.schedule_times, self.config.timezone)
                if latest is not None and latest > cursor:
                    if self.config.catch_up:
                        due = True
                    elif self._not_before and now >= self._not_before:
                        due = True
            if not due:
                return

            window_start = cursor
            window_end = now
            if window_end <= window_start:
                return

            sources = build_sources(
                self.db,
                window_start,
                window_end,
                self.config.monitored_groups,
            )
            if not sources:
                if not self.config.notify_when_empty:
                    self.db.set_cursor(window_end)
                    self.db.set_state("last_empty_success_at", now)
                    self._record_success(now)
                    self.logger.info("摘要窗口无新增消息，已按配置静默推进游标")
                    return
                stats = self._empty_stats()
                text = render_digest(
                    items=[],
                    stats=stats,
                    overview="",
                    window_start=window_start,
                    window_end=window_end,
                    tz=self.config.timezone,
                    empty=True,
                )
                parts = split_output_parts(text, self.config.max_part_chars)
                digest_id = self.db.create_pending_digest(
                    window_start=window_start,
                    window_end=window_end,
                    overview="",
                    items=[],
                    rendered_text=text,
                    parts=parts,
                    provider_id=self.config.provider_id,
                    prompt_version="empty",
                    source_count=0,
                    mandatory_count=0,
                    now=now,
                )
                pending = self.db.get_digest(digest_id)
                if pending is not None:
                    await self._send_pending(pending, now)
                return

            generator = DigestGenerator(
                llm=self.llm,
                logger=self.logger,
                tz=self.config.timezone,
                provider_id=self.config.provider_id,
                max_message_chars=self.config.max_message_chars,
                max_batch_chars=self.config.max_batch_chars,
                max_part_chars=self.config.max_part_chars,
            )
            try:
                result = await generator.generate(sources, window_start, window_end)
            except LLMTransportError as exc:
                self._record_failure(now, f"模型调用失败: {type(exc).__name__}")
                return
            except Exception as exc:
                self._record_failure(now, f"摘要生成失败: {type(exc).__name__}")
                self.logger.exception("生成摘要时出现异常")
                return

            item_dicts = [asdict(item) for item in result.items]
            digest_id = self.db.create_pending_digest(
                window_start=window_start,
                window_end=window_end,
                overview=result.overview,
                items=item_dicts,
                rendered_text=result.text,
                parts=result.parts,
                provider_id=self.config.provider_id,
                prompt_version=result.prompt_version,
                source_count=result.source_count,
                mandatory_count=result.mandatory_count,
                now=now,
            )
            saved, save_error = self._save_originals(
                digest_id=digest_id,
                items=item_dicts,
                sources=sources,
                now=now,
            )
            if not saved:
                self.db.fail_digest(digest_id, save_error or "原文库写入失败", now)
                self._record_failure(now, save_error or "原文库写入失败")
                return
            self.logger.info(
                "摘要已生成：digest=%s，来源=%d，强制项=%d，分段=%d",
                digest_id,
                result.source_count,
                result.mandatory_count,
                len(result.parts),
            )
            pending = self.db.get_digest(digest_id)
            if pending is not None:
                await self._send_pending(pending, now)

    async def _send_pending(self, pending: dict[str, Any], now: int) -> bool:
        digest_id = int(pending["id"])
        parts = self.db.get_digest_parts(digest_id)
        if not parts:
            self.db.set_digest_error(digest_id, "摘要没有任何分段，无法发送", now)
            self._record_failure(now, "摘要分段为空")
            return False
        for part in parts:
            if part.get("sent"):
                continue
            ok, receipt, error = await self.messenger.send_to_bound_target(part["text"])
            if not ok:
                message = error or "私聊发送失败"
                self.db.set_digest_error(digest_id, message, self._now())
                self._record_failure(self._now(), message)
                self.logger.warning(
                    "摘要发送失败 digest=%s part=%s: %s",
                    digest_id,
                    part.get("part_index"),
                    message,
                )
                return False
            self.db.mark_part_sent(int(part["id"]), self._now(), receipt)
            message_id = ""
            if isinstance(receipt, dict):
                message_id = str(receipt.get("message_id") or receipt.get("messageId") or "")
            elif receipt is not None:
                message_id = str(receipt)
            if message_id:
                self.db.set_part_message_id(int(part["id"]), message_id)
            await asyncio.sleep(0.3)
        finish_now = self._now()
        self.db.finish_digest(digest_id, int(pending["window_end"]), finish_now)
        self._purge_items_if_no_originals(digest_id, finish_now)
        self._record_success(finish_now)
        self.logger.info(
            "摘要已发送 digest=%s 窗口[%s,%s] 分段=%d",
            digest_id,
            pending["window_start"],
            pending["window_end"],
            len(parts),
        )
        return True

    def _empty_stats(self) -> dict[str, int]:
        return {"groups": 0, "messages": 0, "at_all": 0, "notices": 0, "files": 0}

    # ------------------------------------------------------------- retries
    def _record_failure(self, now: int, reason: str) -> None:
        try:
            count = int(self.db.get_state("failure_count", "0") or "0") + 1
        except ValueError:
            count = 1
        delay = min(3600, 60 * (2 ** (count - 1)))
        self.db.set_state("failure_count", str(count))
        self.db.set_state("retry_not_before", str(int(now) + delay))
        self.db.set_state("last_error", str(reason)[:500])
        self.logger.warning("摘要任务失败，%s 秒后重试：%s", delay, str(reason)[:200])

    def _record_success(self, now: int) -> None:
        self.db.set_state("failure_count", "0")
        self.db.set_state("retry_not_before", "0")
        self.db.set_state("last_error", "")
        self.db.set_state("last_success_at", str(int(now)))

    # --------------------------------------------------------------- loops
    async def _worker_loop(self) -> None:
        try:
            while not self._stop.is_set():
                # 在开始处理前清一次唤醒标志；处理期间到达的手动触发不会被清掉。
                self._wake.clear()
                try:
                    await self._service_once()
                    await self._cleanup_if_due()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._record_failure(self._now(), f"后台任务异常: {type(exc).__name__}")
                    self.logger.exception("后台任务异常")
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=15.0)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            return

    async def _poll_loop(self) -> None:
        try:
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=2.0)
                return
            except asyncio.TimeoutError:
                pass
            while not self._stop.is_set():
                try:
                    await self.poll_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.db.set_state("last_poll_error", f"轮询任务异常: {type(exc).__name__}")
                    self.logger.exception("轮询任务异常")
                interval = max(1, self.config.poll_interval_minutes) * 60
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=interval)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            return

    def _platform_candidates(self, group_id: str, available: list[str]) -> list[str]:
        state = self.db.get_group_state_any(group_id)
        if state and state.get("platform_id"):
            return [str(state["platform_id"])]
        binding = self.db.get_binding()
        candidates: list[str] = []
        if binding and binding.get("platform_id"):
            candidates.append(str(binding["platform_id"]))
        for platform_id in available:
            if platform_id not in candidates:
                candidates.append(platform_id)
        return candidates

    async def poll_once(self) -> None:
        if not self.config.collection_ready:
            return
        if self._stop.is_set():
            return
        now = self._now()
        available = self.reader.available_platform_ids()
        errors: list[str] = []
        for group_id in self.config.monitored_groups:
            if self._stop.is_set():
                break
            candidates = self._platform_candidates(group_id, available)
            if not candidates:
                errors.append(f"{group_id}: 无可用 aiocqhttp 平台")
                continue
            succeeded = False
            for platform_id in candidates:
                try:
                    result = await self.reader.poll_group(platform_id, group_id, now)
                except ClientNotReady as exc:
                    errors.append(f"{group_id}: {exc}")
                    continue
                except Exception as exc:
                    errors.append(f"{group_id}: {type(exc).__name__}")
                    continue
                if result.get("notice_ok") or result.get("file_ok"):
                    succeeded = True
                    if result.get("notice_error"):
                        errors.append(f"{group_id}: 公告接口失败")
                    if result.get("file_error"):
                        errors.append(f"{group_id}: 文件接口失败")
                    break
            if not succeeded:
                continue
            await asyncio.sleep(0.2)

        self.db.set_state("last_poll_cycle_at", str(now))
        self.db.set_state("last_poll_error", "; ".join(errors[:5])[:500])
        if not errors:
            self.logger.debug("轮询完成：%d 个群", len(self.config.monitored_groups))

    async def _cleanup_if_due(self) -> None:
        now = self._now()
        raw = self.db.get_state("last_cleanup_at", "0") or "0"
        try:
            last = int(raw)
        except ValueError:
            last = 0
        if last and now - last < 6 * 3600:
            return
        cursor = self.db.get_cursor()
        if cursor is None:
            return
        deleted = self._cleanup_storage(now, cursor)
        self.db.set_state("last_cleanup_at", str(now))
        if any(deleted.values()):
            self.logger.info("保留期清理完成：%s", deleted)

    def _cleanup_storage(self, now: int, cursor: int) -> dict[str, int]:
        cutoff = now - max(1, self.config.retention_days) * 86400
        digest_cutoff = (
            now - max(1, self.config.original_retention_days) * 86400
            if self.config.originals_enabled
            else cutoff
        )
        deleted = self.db.cleanup(cursor, cutoff, digest_cutoff=digest_cutoff)
        if self.originals is not None and self.config.originals_enabled:
            try:
                deleted["originals"] = self.originals.delete_expired(
                    now,
                    protected_digest_ids=self.db.get_unsent_digest_ids(),
                )
            except Exception as exc:
                self.logger.exception("清理原文库失败")
                deleted["originals_error"] = 1
                self.db.set_state("last_error", f"清理原文库失败: {type(exc).__name__}")
        return deleted

    async def cleanup_now(self) -> dict[str, int]:
        now = self._now()
        cursor = self.db.get_cursor()
        if cursor is None:
            return {}
        deleted = self._cleanup_storage(now, cursor)
        self.db.set_state("last_cleanup_at", str(now))
        return deleted
