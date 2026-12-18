from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timezone

from qq_digest.config import load_config
from qq_digest.db import Database
from qq_digest.digest import DigestGenerator
from qq_digest.originals import OriginalStore, build_original_documents
from qq_digest.render import render_digest, render_detail, render_original_document
from qq_digest.service import QQDigestService
from qq_digest.sources import SourceItem
from qq_digest.timeutil import get_zone
from tests.helpers import (
    FakeContext,
    FakeLLM,
    RecordingMessenger,
    echo_ids_json,
)


class _Logger:
    def debug(self, *args, **kwargs):
        pass

    def info(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass

    def exception(self, *args, **kwargs):
        pass


class _Reader:
    def available_platform_ids(self):
        return ["p1"]

    async def poll_group(self, *args, **kwargs):
        return {}


def make_source(
    source_id: str,
    *,
    source_type: str = "message",
    priority_base: int | None = None,
    mandatory: bool = False,
    event_time: int = 100,
    text: str = "内容",
    at_all: bool = False,
    file_metas: list[dict] | None = None,
    file_meta: dict | None = None,
) -> SourceItem:
    return SourceItem(
        source_id=source_id,
        source_type=source_type,
        row_id=int(source_id[1:]) if source_id[1:].isdigit() else 1,
        priority_base=priority_base,
        mandatory=mandatory,
        event_time=event_time,
        display_time=event_time,
        group_id="123456",
        group_name="测试群",
        text=text,
        sender="甲",
        sender_id="111",
        at_all=at_all,
        image_count=0,
        file_metas=file_metas or [],
        notice_action="published" if source_type == "notice" else "",
        notice_publish_time=event_time if source_type == "notice" else 0,
        file_meta=file_meta,
        platform_id="p1",
    )


def make_config(**overrides):
    data = {
        "enabled": True,
        "monitored_groups": "123456",
        "target_qq": "10001",
        "provider_id": "deepseek/deepseek-flash",
        "max_part_chars": 1800,
        "store_original_at_all": True,
        "store_original_notice": True,
        "store_original_file": True,
        "store_original_important": True,
        "original_retention_days": 90,
    }
    data.update(overrides)
    return load_config(data)


def detail_item(
    title: str,
    source_ids: list[str],
    *,
    kind: str = "at_all",
    summary: str = "",
) -> dict:
    priority = {"at_all": 0, "notice": 1, "file": 2, "important": 3, "other": 4}.get(kind, 4)
    return {
        "kind": kind,
        "title": title,
        "summary": summary,
        "source_ids": list(source_ids),
        "start_time": "12-18 10:00",
        "end_time": "12-18 10:30",
        "location": "",
        "group": "测试群",
        "priority": priority,
        "time": "01-01 08:01",
        "event_time": 100,
        "owner": "",
        "deadline": "",
    }


class OriginalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = OriginalStore(os.path.join(self.tmp.name, "originals.sqlite3"))
        self.config = make_config()
        self.now = 1_000_000

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def docs(self, digest_id: int = 1) -> list[dict]:
        sources = {
            "M1": make_source("M1", priority_base=0, mandatory=True, at_all=True, text="全体注意"),
            "M2": make_source(
                "M2",
                priority_base=2,
                mandatory=True,
                text="文件说明",
                file_metas=[{"file": "doc.pdf", "file_size": 10}],
            ),
            "A1": make_source("A1", source_type="notice", priority_base=1, mandatory=True, text="公告正文"),
            "F1": make_source(
                "F1",
                source_type="file",
                priority_base=2,
                mandatory=True,
                file_meta={"file_name": "a.zip", "file_size": 1024, "uploader_name": "甲", "source": "poll"},
            ),
            "M3": make_source("M3", text="普通闲聊"),
        }
        items = [
            {"kind": "at_all", "title": "全体", "summary": "全体摘要", "source_ids": ["M1"], "start_time": "12-18 10:00", "end_time": "12-18 10:00", "location": "一教"},
            {"kind": "file", "title": "文件", "summary": "文件摘要", "source_ids": ["M2"], "start_time": "", "end_time": "", "location": ""},
            {"kind": "notice", "title": "公告", "summary": "公告摘要", "source_ids": ["A1"]},
            {"kind": "file", "title": "群文件", "summary": "文件摘要", "source_ids": ["F1"]},
            {"kind": "other", "title": "闲聊", "summary": "闲聊摘要", "source_ids": ["M3"]},
        ]
        return build_original_documents(
            digest_id=digest_id,
            digest_items=items,
            source_map=sources,
            config=self.config,
            now=self.now,
        )

    def test_documents_follow_category_switches_and_retention(self) -> None:
        docs = self.docs()
        self.assertEqual({doc["source_id"] for doc in docs}, {"M1", "M2", "A1", "F1"})
        self.assertEqual(docs[0]["expires_at"], self.now + 90 * 86400)
        self.assertEqual(docs[0]["start_time"], "12-18 10:00")
        self.assertEqual(docs[0]["location"], "一教")

        config = make_config(store_original_at_all=False, store_original_file=False, store_original_important=False)
        only_notice = build_original_documents(
            digest_id=2,
            digest_items=[
                {"kind": "at_all", "title": "全体", "summary": "", "source_ids": ["M1"]},
                {"kind": "notice", "title": "公告", "summary": "", "source_ids": ["A1"]},
            ],
            source_map={"M1": make_source("M1", at_all=True), "A1": make_source("A1", source_type="notice")},
            config=config,
            now=self.now,
        )
        self.assertEqual([doc["source_id"] for doc in only_notice], ["A1"])

    def test_store_roundtrip_and_expiry_protection(self) -> None:
        docs = self.docs(digest_id=1)
        self.store.save_documents(docs)
        self.assertEqual(self.store.total_count(), len(docs))
        self.assertEqual(self.store.count_for_digest(1), len(docs))
        loaded = self.store.list_for_digest(1)
        self.assertTrue(loaded)
        self.assertEqual(loaded[0]["source_id"], "M1")

        expiring = self.docs(digest_id=2)
        for doc in expiring:
            doc["expires_at"] = self.now - 1
        self.store.save_documents(expiring)
        # digest 2 过期但受保护，不删；digest 1 仍保留。
        self.store.delete_expired(self.now, protected_digest_ids=[2])
        self.assertEqual(self.store.count_for_digest(2), len(expiring))
        self.assertEqual(self.store.count_for_digest(1), len(docs))
        self.store.delete_expired(self.now)
        self.assertEqual(self.store.count_for_digest(2), 0)

    def test_render_original_document_contains_source_and_metadata(self) -> None:
        doc = self.docs()[0]
        text = render_original_document(doc, get_zone("Asia/Shanghai"))
        self.assertIn("【原文｜摘要 #1｜M1】", text)
        self.assertIn("类型：群消息｜发送者：甲", text)
        self.assertIn("标记：@全体成员", text)
        self.assertIn("全体注意", text)

        notice = next(d for d in self.docs() if d["source_id"] == "A1")
        notice_text = render_original_document(notice, get_zone("Asia/Shanghai"))
        self.assertIn("公告状态：发布", notice_text)
        self.assertIn("公告正文", notice_text)


class DigestDetailTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "main.sqlite3"))
        self.store = OriginalStore(os.path.join(self.tmp.name, "originals.sqlite3"))
        self.noon = int(datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp())
        self.db.set_binding("p1", "90000", "10001", "p1:FriendMessage:10001", self.noon)
        self.config = make_config()

    def tearDown(self) -> None:
        self.db.close()
        self.store.close()
        self.tmp.cleanup()

    def create_digest(
        self,
        items: list[dict],
        *,
        sent: bool = True,
        message_id: str | None = None,
    ) -> int:
        digest_id = self.db.create_pending_digest(
            window_start=0,
            window_end=1000,
            overview="",
            items=items,
            rendered_text="摘要",
            parts=["part"],
            provider_id="deepseek/deepseek-flash",
            prompt_version="v",
            source_count=len(items),
            mandatory_count=sum(
                1 for item in items if item.get("priority") in (0, 1, 2)
            ),
            now=self.noon,
        )
        if message_id is not None:
            parts = self.db.get_digest_parts(digest_id)
            self.db.set_part_message_id(int(parts[0]["id"]), message_id)
        if sent:
            self.db.mark_digest_sent(digest_id, self.noon)
        return digest_id

    def save_originals(
        self,
        digest_id: int,
        items: list[dict],
        sources: list[SourceItem],
    ) -> None:
        docs = build_original_documents(
            digest_id=digest_id,
            digest_items=items,
            source_map={source.source_id: source for source in sources},
            config=self.config,
            now=self.noon,
        )
        self.store.save_documents(docs)

    def make_service(self, messenger: RecordingMessenger) -> QQDigestService:
        return QQDigestService(
            context=FakeContext(),
            config=self.config,
            db=self.db,
            llm=FakeLLM(lambda prompt, system: echo_ids_json(prompt, system)),
            messenger=messenger,
            reader=_Reader(),
            logger=_Logger(),
            originals=self.store,
            clock=lambda: self.noon,
        )

    async def test_detail_number_selects_single_item_and_its_originals(self) -> None:
        old_items = [detail_item("旧摘要", ["M1"], kind="at_all", summary="旧内容")]
        old_id = self.create_digest(old_items, message_id="old-message")
        self.save_originals(
            old_id,
            old_items,
            [make_source("M1", priority_base=0, mandatory=True, at_all=True, text="旧原文")],
        )

        items = [
            detail_item("重要一", ["M2"], kind="at_all", summary="第一摘要"),
            detail_item("重要二", ["M3"], kind="important", summary="第二摘要"),
        ]
        sources = [
            make_source("M2", priority_base=0, mandatory=True, at_all=True, text="第一原文"),
            make_source("M3", priority_base=3, text="第二原文"),
        ]
        new_id = self.create_digest(items, message_id="new-message")
        self.save_originals(new_id, items, sources)

        messenger = RecordingMessenger()
        ok, error = await self.make_service(messenger).send_detail(
            item_hint="2",
            quoted_message_ids=[],
            platform_id="p1",
            self_id="90000",
            target_qq="10001",
        )
        self.assertTrue(ok, error)
        self.assertEqual(len(messenger.replies), 2)
        detail = messenger.replies[0]["text"]
        self.assertTrue(detail.startswith(f"【摘要详情】#{new_id} · 第 2 条"))
        self.assertIn("共 2 条", detail)
        self.assertIn("重要二", detail)
        self.assertIn("第二摘要", detail)
        self.assertNotIn("重要一", detail)
        self.assertNotIn("旧摘要", detail)
        original = messenger.replies[1]["text"]
        self.assertIn(f"【原文｜摘要 #{new_id}｜M3】", original)
        self.assertIn("第二原文", original)
        self.assertNotIn("第一原文", original)
        self.assertNotIn("旧原文", original)

    async def test_quoted_digest_takes_priority_over_latest_and_number_is_item(self) -> None:
        old_items = [
            detail_item("旧摘要一", ["M1"], kind="at_all", summary="旧内容"),
            detail_item("旧摘要二", ["M2"], kind="important", summary="旧内容二"),
        ]
        old_sources = [
            make_source("M1", priority_base=0, mandatory=True, at_all=True, text="旧原文一"),
            make_source("M2", priority_base=3, text="旧原文二"),
        ]
        old_id = self.create_digest(old_items, message_id="old-message")
        self.save_originals(old_id, old_items, old_sources)
        items = [
            detail_item("新摘要一", ["M3"], kind="at_all", summary="新内容"),
            detail_item("新摘要二", ["M4"], kind="important", summary="新内容二"),
        ]
        sources = [
            make_source("M3", priority_base=0, mandatory=True, at_all=True, text="新原文一"),
            make_source("M4", priority_base=3, text="新原文二"),
        ]
        new_id = self.create_digest(items, message_id="new-message")
        self.save_originals(new_id, items, sources)

        messenger = RecordingMessenger()
        service = self.make_service(messenger)
        ok, error = await service.send_detail(
            item_hint="1",
            quoted_message_ids=["old-message"],
            platform_id="p1",
            self_id="90000",
            target_qq="10001",
        )
        self.assertTrue(ok, error)
        self.assertIn(f"【摘要详情】#{old_id} · 第 1 条", messenger.replies[0]["text"])
        self.assertIn("旧摘要一", messenger.replies[0]["text"])
        self.assertNotIn("新摘要一", messenger.replies[0]["text"])
        self.assertIn("旧原文一", messenger.replies[1]["text"])
        self.assertNotIn("旧原文二", messenger.replies[1]["text"])

        messenger = RecordingMessenger()
        ok, error = await self.make_service(messenger).send_detail(
            item_hint="2",
            quoted_message_ids=["new-message"],
            platform_id="p1",
            self_id="90000",
            target_qq="10001",
        )
        self.assertTrue(ok, error)
        self.assertIn(f"【摘要详情】#{new_id} · 第 2 条", messenger.replies[0]["text"])
        self.assertIn("新摘要二", messenger.replies[0]["text"])
        self.assertNotIn("新摘要一", messenger.replies[0]["text"])
        self.assertIn("新原文二", messenger.replies[1]["text"])
        self.assertNotIn("新原文一", messenger.replies[1]["text"])

    async def test_detail_number_out_of_range_or_invalid_does_not_fallback(self) -> None:
        items = [
            detail_item("条目一", ["M1"], kind="at_all", summary="内容一"),
            detail_item("条目二", ["M2"], kind="important", summary="内容二"),
        ]
        sources = [
            make_source("M1", priority_base=0, mandatory=True, at_all=True, text="原文一"),
            make_source("M2", priority_base=3, text="原文二"),
        ]
        digest_id = self.create_digest(items)
        self.save_originals(digest_id, items, sources)

        messenger = RecordingMessenger()
        ok, error = await self.make_service(messenger).send_detail(
            item_hint="3",
            quoted_message_ids=[],
            platform_id="p1",
            self_id="90000",
            target_qq="10001",
        )
        self.assertTrue(ok, error)
        self.assertEqual(len(messenger.replies), 1)
        self.assertIn(f"【摘要详情】#{digest_id}", messenger.replies[0]["text"])
        self.assertIn("共 2 条", messenger.replies[0]["text"])
        self.assertIn("没有第 3 条", messenger.replies[0]["text"])
        self.assertNotIn("【原文", "\n".join(reply["text"] for reply in messenger.replies))

        for bad in ("abc", "0", "-1", "1.5"):
            messenger = RecordingMessenger()
            ok, error = await self.make_service(messenger).send_detail(
                item_hint=bad,
                quoted_message_ids=[],
                platform_id="p1",
                self_id="90000",
                target_qq="10001",
            )
            self.assertTrue(ok, error)
            self.assertEqual(len(messenger.replies), 1)
            self.assertIn("正整数", messenger.replies[0]["text"])

    async def test_detail_without_number_returns_whole_digest(self) -> None:
        items = [
            detail_item("条目一", ["M1"], kind="at_all", summary="内容一"),
            detail_item("条目二", ["M2"], kind="important", summary="内容二"),
        ]
        sources = [
            make_source("M1", priority_base=0, mandatory=True, at_all=True, text="原文一"),
            make_source("M2", priority_base=3, text="原文二"),
        ]
        digest_id = self.create_digest(items)
        self.save_originals(digest_id, items, sources)

        messenger = RecordingMessenger()
        ok, error = await self.make_service(messenger).send_detail(
            item_hint=None,
            quoted_message_ids=[],
            platform_id="p1",
            self_id="90000",
            target_qq="10001",
        )
        self.assertTrue(ok, error)
        self.assertEqual(len(messenger.replies), 3)
        detail = messenger.replies[0]["text"]
        self.assertTrue(detail.startswith(f"【摘要详情】#{digest_id}\n"))
        self.assertNotIn("第 1 条", detail)
        self.assertIn("条目一", detail)
        self.assertIn("条目二", detail)
        self.assertIn("原文一", messenger.replies[1]["text"])
        self.assertIn("原文二", messenger.replies[2]["text"])

    async def test_detail_selected_item_without_originals_does_not_send_other_docs(self) -> None:
        items = [
            detail_item("有原文条目", ["M1"], kind="at_all", summary="内容一"),
            detail_item("无原文条目", ["M2"], kind="other", summary="内容二"),
        ]
        sources = [
            make_source("M1", priority_base=0, mandatory=True, at_all=True, text="原文一"),
            make_source("M2", text="普通聊天原文"),
        ]
        digest_id = self.create_digest(items)
        self.save_originals(digest_id, items, sources)

        messenger = RecordingMessenger()
        ok, error = await self.make_service(messenger).send_detail(
            item_hint="2",
            quoted_message_ids=[],
            platform_id="p1",
            self_id="90000",
            target_qq="10001",
        )
        self.assertTrue(ok, error)
        self.assertEqual(len(messenger.replies), 2)
        self.assertIn("无原文条目", messenger.replies[0]["text"])
        self.assertIn("该条摘要没有保存可发送的原文", messenger.replies[1]["text"])
        combined = "\n".join(reply["text"] for reply in messenger.replies)
        self.assertNotIn("【原文", combined)
        self.assertNotIn("原文一", combined)

    async def test_large_summary_uses_compact_fields_and_detail_keeps_original(self) -> None:
        sources = [
            make_source("M1", priority_base=0, mandatory=True, at_all=True, event_time=100, text="全体注意"),
            make_source("M2", priority_base=2, mandatory=True, event_time=200, file_metas=[{"file": "doc.pdf", "file_size": 10}], text="文件说明"),
            make_source("A1", source_type="notice", priority_base=1, mandatory=True, event_time=150, text="公告正文"),
            make_source("M3", event_time=250, text="普通消息"),
        ]
        payload = {
            "overview": "概览",
            "items": [
                {
                    "kind": "important",
                    "group": "测试群",
                    "title": "消防检查",
                    "start_time": "12-18 10:00",
                    "end_time": "12-18 11:00",
                    "location": "一教101",
                    "summary": "请清理杂物",
                    "source_ids": ["M1", "A1", "M2"],
                },
                {"kind": "other", "title": "闲聊", "summary": "随便聊聊", "source_ids": ["M3"]},
            ],
        }
        llm = FakeLLM(lambda prompt, system: __import__("json").dumps(payload, ensure_ascii=False))
        generator = DigestGenerator(
            llm=llm,
            logger=_Logger(),
            tz=get_zone("Asia/Shanghai"),
            provider_id="deepseek/deepseek-flash",
            max_message_chars=2000,
            max_batch_chars=12000,
            max_part_chars=1800,
        )
        result = await generator.generate(sources, 0, 1000)
        self.assertEqual(result.items[0].start_time, "12-18 10:00")
        self.assertEqual(result.items[0].end_time, "12-18 11:00")
        self.assertEqual(result.items[0].location, "一教101")
        self.assertIn("地点：一教101", result.text)
        self.assertIn("详情：/工作秘书 详情", result.text)
        self.assertNotIn("【优先关注】", result.text)

        item_dicts = [item.__dict__ for item in result.items]
        digest_id = self.db.create_pending_digest(
            window_start=0,
            window_end=1000,
            overview=result.overview,
            items=item_dicts,
            rendered_text=result.text,
            parts=result.parts,
            provider_id="deepseek/deepseek-flash",
            prompt_version=result.prompt_version,
            source_count=len(sources),
            mandatory_count=3,
            now=self.noon,
        )
        docs = build_original_documents(
            digest_id=digest_id,
            digest_items=item_dicts,
            source_map={source.source_id: source for source in sources},
            config=self.config,
            now=self.noon,
        )
        self.store.save_documents(docs)
        self.assertEqual({doc["source_id"] for doc in self.store.list_for_digest(digest_id)}, {"M1", "A1", "M2"})

        detail = render_detail(digest_id, 0, 1000, self.db.get_digest_items(digest_id), self.config.timezone)
        self.assertIn("12-18 10:00~12-18 11:00", detail)
        self.assertIn("地点：一教101", detail)
        self.assertIn("标题：消防检查", detail)

    async def test_detail_sends_detail_then_original_messages_and_uses_quoted_message(self) -> None:
        sources = [make_source("M1", priority_base=0, mandatory=True, at_all=True, text="全体注意")]
        items = [
            {
                "kind": "at_all",
                "title": "全体通知",
                "summary": "请查看",
                "source_ids": ["M1"],
                "start_time": "12-18 10:00",
                "end_time": "12-18 10:00",
                "location": "一教101",
                "group": "测试群",
                "priority": 0,
                "time": "01-01 08:01",
                "event_time": 100,
                "owner": "",
                "deadline": "",
            },
        ]
        digest_id = self.db.create_pending_digest(
            window_start=0,
            window_end=1000,
            overview="",
            items=items,
            rendered_text="摘要",
            parts=["part"],
            provider_id="deepseek/deepseek-flash",
            prompt_version="v",
            source_count=1,
            mandatory_count=1,
            now=self.noon,
        )
        docs = build_original_documents(
            digest_id=digest_id,
            digest_items=items,
            source_map={"M1": sources[0]},
            config=self.config,
            now=self.noon,
        )
        self.store.save_documents(docs)
        parts = self.db.get_digest_parts(digest_id)
        self.db.mark_part_sent(int(parts[0]["id"]), self.noon, {"message_id": 777})
        self.db.set_part_message_id(int(parts[0]["id"]), "777")

        messenger = RecordingMessenger()
        service = QQDigestService(
            context=FakeContext(),
            config=self.config,
            db=self.db,
            llm=FakeLLM(lambda prompt, system: echo_ids_json(prompt, system)),
            messenger=messenger,
            reader=_Reader(),
            logger=_Logger(),
            originals=self.store,
            clock=lambda: self.noon,
        )
        ok, error = await service.send_detail(
            item_hint=None,
            quoted_message_ids=["777"],
            platform_id="p1",
            self_id="90000",
            target_qq="10001",
        )
        self.assertTrue(ok, error)
        self.assertGreaterEqual(len(messenger.replies), 2)
        self.assertTrue(messenger.replies[0]["text"].startswith(f"【摘要详情】#{digest_id}"))
        self.assertIn("【原文", messenger.replies[-1]["text"])
        self.assertIn("全体注意", messenger.replies[-1]["text"])
        self.assertIn("全体注意", self.store.list_for_digest(digest_id)[0]["content_text"])

    async def test_detail_without_originals_is_explicit(self) -> None:
        sources = [make_source("M1", text="普通闲聊")]
        items = [
            {
                "kind": "other",
                "title": "闲聊",
                "summary": "内容",
                "source_ids": ["M1"],
                "start_time": "12-18 10:00",
                "end_time": "12-18 10:00",
                "location": "",
                "group": "测试群",
                "priority": 4,
            },
        ]
        digest_id = self.db.create_pending_digest(
            window_start=0,
            window_end=1000,
            overview="",
            items=items,
            rendered_text="摘要",
            parts=["part"],
            provider_id="deepseek/deepseek-flash",
            prompt_version="v",
            source_count=1,
            mandatory_count=0,
            now=self.noon,
        )
        self.db.mark_digest_sent(digest_id, self.noon)
        messenger = RecordingMessenger()
        service = QQDigestService(
            context=FakeContext(),
            config=self.config,
            db=self.db,
            llm=FakeLLM(lambda prompt, system: echo_ids_json(prompt, system)),
            messenger=messenger,
            reader=_Reader(),
            logger=_Logger(),
            originals=self.store,
            clock=lambda: self.noon,
        )
        ok, error = await service.send_detail(
            item_hint="1",
            quoted_message_ids=[],
            platform_id="p1",
            self_id="90000",
            target_qq="10001",
        )
        self.assertTrue(ok, error)
        self.assertTrue(any("没有保存可发送的原文" in reply["text"] for reply in messenger.replies))


if __name__ == "__main__":
    unittest.main()
