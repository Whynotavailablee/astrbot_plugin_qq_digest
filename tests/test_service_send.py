from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timezone

from qq_digest.config import load_config
from qq_digest.db import Database
from qq_digest.messenger import AstrBotMessenger
from qq_digest.normalize import normalize_message
from qq_digest.onebot import OneBotReader
from qq_digest.service import QQDigestService
from tests.helpers import (
    FakeContext,
    FakeEvent,
    FakeLLM,
    FakeOneBotClient,
    FakePlatform,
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


class _FakeReader:
    def __init__(self) -> None:
        self.polled: list[tuple[str, str, int]] = []

    def available_platform_ids(self) -> list[str]:
        return ["p1"]

    async def poll_group(self, platform_id: str, group_id: str, now: int):
        self.polled.append((platform_id, group_id, now))
        return {
            "platform_id": platform_id,
            "group_id": group_id,
            "notice_ok": True,
            "file_ok": True,
            "new_files": 0,
            "notice_error": "",
            "file_error": "",
        }


def insert_message(db: Database, ts: int, text: str, message_id: int, group: str = "123456") -> None:
    raw = {
        "post_type": "message",
        "message_type": "group",
        "sub_type": "normal",
        "self_id": 90000,
        "group_id": int(group),
        "message_id": message_id,
        "time": ts,
        "group_name": "测试群",
        "sender": {"user_id": 111, "nickname": "甲", "card": "", "role": "member"},
        "message": [{"type": "text", "data": {"text": text}}],
    }
    event = FakeEvent(
        raw=raw,
        group_id=group,
        sender_id="111",
        self_id="90000",
        message_str=text,
        message_id=str(message_id),
    )
    message, _ = normalize_message(event, now=ts)
    db.insert_message(message, ts)


class ServiceSendTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "test.db"))
        self.noon = int(datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp())
        self.cursor = self.noon - 3600
        self.db.set_cursor(self.cursor)
        self.config = load_config(
            {
                "enabled": True,
                "monitored_groups": "123456",
                "target_qq": "10001",
                "provider_id": "deepseek/deepseek-flash",
                "schedule_times": "00:00,12:00",
                "timezone": "UTC",
                "catch_up": True,
                "max_part_chars": 1000,
                "store_original_at_all": False,
                "store_original_notice": False,
                "store_original_file": False,
                "store_original_important": False,
            },
        )
        self.db.set_binding("p1", "90000", "10001", "p1:FriendMessage:10001", self.cursor)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def make_service(self, *, llm=None, messenger=None, now=None):
        now = int(now if now is not None else self.noon + 1)
        return QQDigestService(
            context=FakeContext(),
            config=self.config,
            db=self.db,
            llm=llm or FakeLLM(lambda prompt, system: echo_ids_json(prompt, system)),
            messenger=messenger or RecordingMessenger(),
            reader=_FakeReader(),
            logger=_Logger(),
            clock=lambda: now,
        )

    async def test_pending_digest_resumes_from_first_unsent_part(self) -> None:
        digest_id = self.db.create_pending_digest(
            window_start=self.cursor,
            window_end=self.noon,
            overview="",
            items=[],
            rendered_text="p1p2p3",
            parts=["part-one", "part-two", "part-three"],
            provider_id="deepseek/deepseek-flash",
            prompt_version="v",
            source_count=1,
            mandatory_count=0,
            now=self.noon,
        )
        messenger = RecordingMessenger()
        messenger.fail_calls = {2}
        service = self.make_service(messenger=messenger)
        await service._service_once(now=self.noon)
        self.assertEqual(messenger.calls, ["part-one", "part-two"])
        parts = self.db.get_digest_parts(digest_id)
        self.assertEqual([part["sent"] for part in parts], [1, 0, 0])
        self.assertEqual(self.db.get_digest(digest_id)["status"], "pending")
        self.assertEqual(self.db.get_cursor(), self.cursor)

        # 模拟重启：新服务、新发送器，仅续发剩余段。
        messenger2 = RecordingMessenger()
        service2 = self.make_service(messenger=messenger2, now=self.noon + 1)
        await service2._service_once(now=self.noon + 1)
        self.assertEqual(messenger2.calls, ["part-two", "part-three"])
        parts = self.db.get_digest_parts(digest_id)
        self.assertEqual([part["sent"] for part in parts], [1, 1, 1])
        self.assertEqual(self.db.get_digest(digest_id)["status"], "sent")
        self.assertEqual(self.db.get_cursor(), self.noon)

    async def test_llm_failure_keeps_cursor_and_backoff_then_retries(self) -> None:
        insert_message(self.db, self.noon - 1800, "消息", 1)

        class FailingLLM:
            def __init__(self) -> None:
                self.calls = 0

            async def generate(self, **kwargs):
                self.calls += 1
                raise RuntimeError("network down")

        failing = FailingLLM()
        messenger = RecordingMessenger()
        service = self.make_service(llm=failing, messenger=messenger, now=self.noon + 1)
        await service._service_once(now=self.noon + 1)
        self.assertEqual(failing.calls, 1)
        self.assertEqual(messenger.calls, [])
        self.assertEqual(self.db.get_cursor(), self.cursor)
        self.assertIsNone(self.db.get_pending_digest())
        self.assertGreater(int(self.db.get_state("retry_not_before")), self.noon + 1)

        # 退避期内不重复调用模型。
        await service._service_once(now=self.noon + 2)
        self.assertEqual(failing.calls, 1)

        # 退避结束后成功，游标才前移。
        working = FakeLLM(lambda prompt, system: echo_ids_json(prompt, system))
        service2 = self.make_service(llm=working, messenger=messenger, now=self.noon + 120)
        await service2._service_once(now=self.noon + 120)
        self.assertEqual(len(working.calls), 1)
        self.assertEqual(len(messenger.calls), 1)
        self.assertEqual(self.db.get_cursor(), self.noon + 120)

    async def test_empty_window_notify_flag(self) -> None:
        messenger = RecordingMessenger()
        service = self.make_service(messenger=messenger, now=self.noon + 1)
        await service._service_once(now=self.noon + 1)
        self.assertEqual(len(messenger.calls), 1)
        self.assertIn("本时段无新增", messenger.calls[0])
        self.assertEqual(self.db.get_cursor(), self.noon + 1)

        # 关闭空窗口提示：静默推进游标，不发送。
        self.db.close()
        self.tmp.cleanup()
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "test2.db"))
        self.db.set_cursor(self.cursor)
        self.db.set_binding("p1", "90000", "10001", "p1:FriendMessage:10001", self.cursor)
        config = load_config(
            {
                "enabled": True,
                "monitored_groups": "123456",
                "target_qq": "10001",
                "provider_id": "deepseek/deepseek-flash",
                "schedule_times": "00:00,12:00",
                "timezone": "UTC",
                "notify_when_empty": False,
            },
        )
        self.config = config
        messenger2 = RecordingMessenger()
        service2 = self.make_service(messenger=messenger2, now=self.noon + 1)
        await service2._service_once(now=self.noon + 1)
        self.assertEqual(messenger2.calls, [])
        self.assertEqual(self.db.get_cursor(), self.noon + 1)

    async def test_no_binding_keeps_pending_and_cursor(self) -> None:
        insert_message(self.db, self.noon - 1800, "消息", 2)
        self.db.clear_binding()
        client = FakeOneBotClient()
        context = FakeContext([FakePlatform("aiocqhttp", "p1", client)])
        messenger = AstrBotMessenger(context, self.db, _Logger(), "10001")
        service = self.make_service(messenger=messenger, now=self.noon + 1)
        await service._service_once(now=self.noon + 1)
        self.assertEqual(client.send_count, 0)
        self.assertEqual(self.db.get_cursor(), self.cursor)
        self.assertEqual(self.db.count_pending_digests(), 1)

    async def test_messenger_rejects_wrong_target_platform_and_group_side(self) -> None:
        client = FakeOneBotClient()
        context = FakeContext([FakePlatform("aiocqhttp", "p1", client)])
        messenger = AstrBotMessenger(context, self.db, _Logger(), "10001")
        self.db.set_binding("p1", "90000", "10001", "p1:FriendMessage:10001", 1)
        ok, _, _ = await messenger.send_to_bound_target("hello")
        self.assertTrue(ok)
        self.assertEqual(client.calls[-1][0], "send_private_msg")
        self.assertEqual(client.calls[-1][1]["user_id"], 10001)

        self.db.set_binding("p1", "90000", "20002", "p1:FriendMessage:20002", 2)
        ok, _, error = await messenger.send_to_bound_target("hello")
        self.assertFalse(ok)
        self.assertIn("不一致", error or "")

        bad_context = FakeContext([FakePlatform("telegram", "p1", client)])
        messenger2 = AstrBotMessenger(bad_context, self.db, _Logger(), "20002")
        ok, _, error = await messenger2.send_to_bound_target("hello")
        self.assertFalse(ok)
        self.assertIn("非 aiocqhttp", error or "")

        self.db.set_binding("p1", "90000", "10001", "p1:FriendMessage:10001", 3)
        ok, _, _ = await messenger.send_private_reply(
            platform_id="p1",
            self_id="90000",
            target_qq="99999",
            text="hello",
        )
        self.assertFalse(ok)

    async def test_poll_reader_reads_notice_and_files_and_failure_preserves_notice(self) -> None:
        client = FakeOneBotClient(
            {
                "get_group_info": {"group_name": "测试群"},
                "_get_group_notice": [
                    {
                        "notice_id": "n1",
                        "sender_id": "u1",
                        "publish_time": 100,
                        "message": {"text": "公告一", "images": []},
                    },
                ],
                "get_group_root_files": {
                    "files": [
                        {
                            "file_name": "root.pdf",
                            "file_size": 10,
                            "upload_time": 1000,
                            "uploader": "u1",
                            "file_id": "root-file",
                        },
                    ],
                    "folders": [{"folder_id": "folder-1"}],
                },
                "get_group_files_by_folder": {
                    "files": [
                        {
                            "file_name": "folder.pdf",
                            "file_size": 20,
                            "upload_time": 1001,
                            "uploader": "u2",
                            "file_id": "folder-file",
                        },
                    ],
                    "folders": [],
                },
            },
        )
        context = FakeContext([FakePlatform("aiocqhttp", "p1", client)])
        reader = OneBotReader(context, self.db, _Logger())
        result = await reader.poll_group("p1", "123456", self.noon)
        self.assertTrue(result["notice_ok"])
        self.assertTrue(result["file_ok"])
        self.assertEqual(result["new_files"], 0)
        files = self.db.conn.execute("SELECT COUNT(*) AS c FROM files").fetchone()["c"]
        self.assertEqual(files, 2)
        snaps = self.db.conn.execute("SELECT COUNT(*) AS c FROM notice_snapshots").fetchone()["c"]
        self.assertEqual(snaps, 1)

        # 第二次轮询：公告接口失败，不能把公告当成删除，也不能清空快照。
        client.fail_actions.add("_get_group_notice")
        result2 = await reader.poll_group("p1", "123456", self.noon + 60)
        self.assertFalse(result2["notice_ok"])
        self.assertTrue(result2["file_ok"])
        snaps = self.db.conn.execute("SELECT COUNT(*) AS c FROM notice_snapshots").fetchone()["c"]
        self.assertEqual(snaps, 1)
        events = self.db.fetch_notice_events_between(0, self.noon + 100, ("123456",))
        self.assertEqual(events, [])
        # 文件状态未出现删除事件，已有记录仍保留。
        files = self.db.conn.execute("SELECT COUNT(*) AS c FROM files").fetchone()["c"]
        self.assertEqual(files, 2)

    async def test_trigger_now_requires_running(self) -> None:
        service = self.make_service()
        ok, message = service.trigger_now()
        self.assertFalse(ok)
        self.assertIn("后台任务未运行", message)


if __name__ == "__main__":
    unittest.main()
