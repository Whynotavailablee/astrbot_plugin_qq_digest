from __future__ import annotations

import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from qq_digest.db import Database
from qq_digest.normalize import (
    normalize_group_upload,
    normalize_message,
    normalize_polled_file,
)
from tests.helpers import FakeEvent


class Reply:
    def __init__(self) -> None:
        self.id = "5"
        self.sender_id = "222"
        self.sender_nickname = "回复者"
        self.message_str = "被引用的话"


def group_message_raw(**overrides):
    raw = {
        "post_type": "message",
        "message_type": "group",
        "sub_type": "normal",
        "self_id": 90000,
        "group_id": 123456,
        "message_id": 777,
        "time": 1700000000,
        "group_name": "测试群",
        "sender": {"user_id": 111, "nickname": "甲", "card": "甲卡片", "role": "member"},
        "message": [
            {"type": "text", "data": {"text": "大家好"}},
            {"type": "at", "data": {"qq": "all"}},
            {"type": "image", "data": {"file": "a.jpg", "file_size": "123", "url": "http://secret/a"}},
            {"type": "file", "data": {"file": "doc.pdf", "file_id": "f-1", "file_size": "1000", "path": "C:/secret"}},
            {"type": "reply", "data": {"id": "5"}},
        ],
    }
    raw.update(overrides)
    return raw


class NormalizeStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.db = Database(self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_normalize_group_message_metadata(self) -> None:
        event = FakeEvent(
            raw=group_message_raw(),
            group_id="123456",
            sender_id="111",
            self_id="90000",
            message_str="大家好",
            components=[Reply()],
        )
        message, uploads = normalize_message(event, now=1700000005)
        self.assertEqual(message.group_id, "123456")
        self.assertEqual(message.message_id, "777")
        self.assertTrue(message.at_all)
        self.assertTrue(message.has_file)
        self.assertEqual(message.image_count, 1)
        self.assertEqual(message.text, "大家好")
        self.assertEqual(message.group_name, "测试群")
        self.assertEqual(message.sender_id, "111")
        self.assertEqual(message.sender_card, "甲卡片")
        self.assertEqual(message.event_time, 1700000000)
        self.assertEqual(message.reply_meta["id"], "5")
        self.assertEqual(message.reply_meta["sender_id"], "222")
        raw_text = json.dumps(message.raw_json, ensure_ascii=False)
        self.assertNotIn("http://secret", raw_text)
        self.assertNotIn("C:/secret", raw_text)
        self.assertNotIn("base64", raw_text)
        self.assertEqual(len(uploads), 1)
        self.assertEqual(uploads[0].file_name, "doc.pdf")
        self.assertEqual(uploads[0].message_source_key, message.source_key)
        self.assertEqual(uploads[0].source, "message")

    def test_missing_message_id_uses_stable_hash(self) -> None:
        raw = group_message_raw(message_id=None)
        event1 = FakeEvent(raw=raw, group_id="123456", sender_id="111", message_str="大家好")
        event2 = FakeEvent(raw=raw, group_id="123456", sender_id="111", message_str="大家好")
        m1, _ = normalize_message(event1, now=100)
        m2, _ = normalize_message(event2, now=100)
        self.assertEqual(m1.source_key, m2.source_key)
        self.assertTrue(m1.message_id.startswith("hash-"))
        self.assertTrue(self.db.insert_message(m1, 100))
        self.assertFalse(self.db.insert_message(m2, 100))
        self.assertEqual(self.db.counts_since(0, 2_000_000_000, ("123456",))["messages"], 1)

    def test_normalize_group_upload(self) -> None:
        raw = {
            "post_type": "notice",
            "notice_type": "group_upload",
            "self_id": 90000,
            "group_id": 123456,
            "user_id": 111,
            "time": 1700000100,
            "file": {"id": "file-uuid", "name": "report.pdf", "size": 2048, "busid": 102},
        }
        event = FakeEvent(raw=raw, group_id="123456", message_id="random-uuid")
        upload = normalize_group_upload(event, now=1700000105)
        self.assertIsNotNone(upload)
        assert upload is not None
        self.assertEqual(upload.file_name, "report.pdf")
        self.assertEqual(upload.file_size, 2048)
        self.assertEqual(upload.file_id, "file-uuid")
        self.assertEqual(upload.uploader, "111")
        self.assertEqual(upload.upload_time, None)
        self.assertEqual(upload.source, "notice")

    def test_message_and_upload_notice_dedupe(self) -> None:
        event = FakeEvent(raw=group_message_raw(), group_id="123456", sender_id="111", message_str="大家好")
        message, uploads = normalize_message(event, now=1700000005)
        self.db.insert_message(message, 1700000005)
        for upload in uploads:
            self.db.record_file(upload, 1700000005)
        notice_raw = {
            "post_type": "notice",
            "notice_type": "group_upload",
            "self_id": 90000,
            "group_id": 123456,
            "user_id": 111,
            "time": 1700000010,
            "file": {"id": "f-1", "name": "doc.pdf", "size": 1000, "busid": 1},
        }
        notice_event = FakeEvent(raw=notice_raw, group_id="123456")
        upload = normalize_group_upload(notice_event, now=1700000015)
        assert upload is not None
        self.db.record_file(upload, 1700000015)
        row = self.db.conn.execute("SELECT COUNT(*) AS c FROM files").fetchone()
        self.assertEqual(row["c"], 1)
        file_row = self.db.conn.execute("SELECT * FROM files").fetchone()
        self.assertEqual(file_row["message_source_key"], message.source_key)

    def test_notice_snapshot_transitions(self) -> None:
        platform, group = "p", "g"
        self.db.ensure_group_state(platform, group, now=1)
        n1 = {
            "notice_id": "n1",
            "sender_id": "u1",
            "publish_time": 1000,
            "message": {"text": "公告一", "images": []},
        }
        n2 = {
            "notice_id": "n2",
            "sender_id": "u2",
            "publish_time": 2000,
            "message": {"text": "公告二", "images": []},
        }
        self.assertEqual(self.db.sync_notice_snapshot(platform, group, [n1, n2], 10), [])
        self.assertEqual(self.db.sync_notice_snapshot(platform, group, [n1, n2], 20), [])
        events = self.db.fetch_notice_events_between(0, 100, (group,))
        self.assertEqual(events, [])

        n1_changed = {
            "notice_id": "n1",
            "sender_id": "u1",
            "publish_time": 1000,
            "message": {"text": "公告一（改）", "images": []},
        }
        n3 = {
            "notice_id": "n3",
            "sender_id": "u3",
            "publish_time": 3000,
            "message": {"text": "公告三", "images": []},
        }
        new_events = self.db.sync_notice_snapshot(
            platform,
            group,
            [n1_changed, n3],
            30,
        )
        self.assertEqual(
            {event["notice_id"]: event["action"] for event in new_events},
            {"n1": "updated", "n2": "removed", "n3": "published"},
        )
        rows = {
            row["notice_id"]: row
            for row in self.db.conn.execute("SELECT * FROM notice_snapshots").fetchall()
        }
        self.assertEqual(rows["n1"]["active"], 1)
        self.assertEqual(rows["n2"]["active"], 0)
        self.assertEqual(rows["n3"]["active"], 1)
        self.assertEqual(self.db.sync_notice_snapshot(platform, group, [n1_changed, n3], 40), [])
        events = self.db.fetch_notice_events_between(0, 100, (group,))
        self.assertEqual(len(events), 3)
        self.assertTrue(all(event["event_time"] == 30 for event in events))

    def test_file_poll_baseline_and_new_event(self) -> None:
        platform, group = "p", "g"
        self.db.ensure_group_state(platform, group, now=1)
        old = normalize_polled_file(
            platform,
            group,
            "测试群",
            {
                "file_name": "old.pdf",
                "file_size": 10,
                "upload_time": 100,
                "uploader": "u1",
                "uploader_name": "甲",
                "file_id": "old-id",
            },
            event_time=1000,
        )
        self.assertEqual(self.db.sync_polled_files(platform, group, [old], 1000), 0)
        self.assertEqual(self.db.fetch_standalone_files_between(0, 2000, (group,)), [])

        new = normalize_polled_file(
            platform,
            group,
            "测试群",
            {
                "file_name": "new.pdf",
                "file_size": 20,
                "upload_time": 1500,
                "uploader": "u2",
                "uploader_name": "乙",
                "file_id": "new-id",
            },
            event_time=1500,
        )
        self.assertEqual(self.db.sync_polled_files(platform, group, [new], 1600), 1)
        self.assertEqual(self.db.sync_polled_files(platform, group, [new], 1700), 0)
        rows = self.db.fetch_standalone_files_between(0, 2000, (group,))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["file_name"], "new.pdf")

        # 轮询得到的同一个文件再次通过上传通知出现时，不应重复建行。
        notice_upload = normalize_polled_file(
            platform,
            group,
            "测试群",
            {
                "file_name": "new.pdf",
                "file_size": 20,
                "upload_time": 1500,
                "uploader": "u2",
                "uploader_name": "乙",
                "file_id": "changed-id",
            },
            event_time=1700,
        )
        notice_upload.source = "notice"
        self.db.record_file(notice_upload, 1700)
        count = self.db.conn.execute("SELECT COUNT(*) AS c FROM files").fetchone()["c"]
        self.assertEqual(count, 2)

    def test_poll_file_without_upload_time_is_not_duplicated_each_poll(self) -> None:
        platform, group = "p", "g"
        self.db.ensure_group_state(platform, group, now=1)
        upload = normalize_polled_file(
            platform,
            group,
            "测试群",
            {
                "file_name": "no-time.pdf",
                "file_size": 30,
                "uploader": "u3",
                "uploader_name": "丙",
                "file_id": "no-time-id",
            },
            event_time=1000,
        )
        self.assertEqual(self.db.sync_polled_files(platform, group, [upload], 1000), 0)
        # 后续轮询观测时间变化，但文件仍应被识别为同一逻辑文件。
        upload2 = normalize_polled_file(
            platform,
            group,
            "测试群",
            {
                "file_name": "no-time.pdf",
                "file_size": 30,
                "uploader": "u3",
                "uploader_name": "丙",
                "file_id": "no-time-id-changed",
            },
            event_time=5000,
        )
        self.db.sync_polled_files(platform, group, [upload2], 5000)
        count = self.db.conn.execute("SELECT COUNT(*) AS c FROM files").fetchone()["c"]
        self.assertEqual(count, 1)

    def test_retention_protects_unsent(self) -> None:
        raw = group_message_raw()
        message, _ = normalize_message(
            FakeEvent(raw=raw, group_id="123456", sender_id="111", message_str="大家好"),
            now=100,
        )
        for idx, ts in enumerate((100, 200, 300)):
            msg = message
            msg.source_key = f"msg:test:{idx}"
            msg.message_id = str(idx)
            msg.event_time = ts
            self.db.insert_message(msg, ts)
        digest_sent = self.db.create_pending_digest(
            window_start=0,
            window_end=100,
            overview="",
            items=[],
            rendered_text="x",
            parts=["x"],
            provider_id="p",
            prompt_version="v",
            source_count=1,
            mandatory_count=0,
            now=100,
        )
        self.db.mark_digest_sent(digest_sent, 100)
        digest_pending = self.db.create_pending_digest(
            window_start=0,
            window_end=100,
            overview="",
            items=[],
            rendered_text="y",
            parts=["y"],
            provider_id="p",
            prompt_version="v",
            source_count=1,
            mandatory_count=0,
            now=100,
        )
        deleted = self.db.cleanup(cursor=350, cutoff=250)
        self.assertEqual(deleted["messages"], 2)
        self.assertEqual(self.db.counts_since(0, 1000, ("123456",))["messages"], 1)
        self.assertEqual(self.db.count_pending_digests(), 1)
        self.assertIsNone(self.db.get_digest(digest_sent))
        self.assertIsNotNone(self.db.get_digest(digest_pending))

    def test_binding_state(self) -> None:
        self.assertIsNone(self.db.get_binding())
        self.db.set_binding("p1", "90000", "10001", "p1:FriendMessage:10001", 10)
        binding = self.db.get_binding()
        assert binding is not None
        self.assertEqual(binding["target_qq"], "10001")
        self.db.clear_binding()
        self.assertIsNone(self.db.get_binding())


if __name__ == "__main__":
    unittest.main()
