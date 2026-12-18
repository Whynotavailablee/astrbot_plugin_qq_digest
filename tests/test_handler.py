from __future__ import annotations

import inspect
import unittest

from qq_digest.config import load_config
from qq_digest.handler import EventHandler
from tests.helpers import FakeEvent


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


class FakeService:
    def __init__(self, *, fail_capture: bool = False) -> None:
        self.capture_calls: list[object] = []
        self.binding_calls: list[dict] = []
        self.replies: list[dict] = []
        self.test_pushes: list[dict] = []
        self.details: list[dict] = []
        self.fail_capture = fail_capture
        self.trigger_result = (True, "已开始汇总")

    def capture_group_event(self, event):
        self.capture_calls.append(event)
        if self.fail_capture:
            raise RuntimeError("boom")

    def learn_binding(self, **kwargs):
        self.binding_calls.append(kwargs)
        return True

    async def send_private_reply(self, *, platform_id, self_id, target_qq, text):
        self.replies.append(
            {
                "platform_id": platform_id,
                "self_id": self_id,
                "target_qq": target_qq,
                "text": text,
            },
        )
        return True, None, None

    async def status_text(self):
        return "状态内容"

    def trigger_now(self):
        return self.trigger_result

    async def test_push(self, **kwargs):
        self.test_pushes.append(kwargs)
        return True, None

    async def send_detail(self, **kwargs):
        self.details.append(kwargs)
        return True, None


def make_config(**overrides):
    data = {
        "enabled": True,
        "monitored_groups": "123456",
        "target_qq": "10001",
        "provider_id": "deepseek/deepseek-flash",
        "timezone": "Asia/Shanghai",
    }
    data.update(overrides)
    return load_config(data)


class HandlerTests(unittest.IsolatedAsyncioTestCase):
    def make_handler(self, service=None, **config_overrides):
        service = service or FakeService()
        return EventHandler(service=service, config=make_config(**config_overrides), logger=_Logger()), service

    async def test_monitored_group_message_is_captured_then_stopped(self) -> None:
        handler, service = self.make_handler()
        event = FakeEvent(group_id="123456", sender_id="111", message_str="hi")
        await handler.handle(event)
        self.assertEqual(len(service.capture_calls), 1)
        self.assertTrue(event.stopped)
        self.assertEqual(service.replies, [])

    async def test_non_monitored_group_is_not_touched(self) -> None:
        handler, service = self.make_handler()
        event = FakeEvent(group_id="999999", sender_id="111", message_str="hi")
        await handler.handle(event)
        self.assertEqual(service.capture_calls, [])
        self.assertFalse(event.stopped)

    async def test_disabled_plugin_does_not_capture_or_stop(self) -> None:
        handler, service = self.make_handler(enabled=False)
        event = FakeEvent(group_id="123456", sender_id="111", message_str="hi")
        await handler.handle(event)
        self.assertEqual(service.capture_calls, [])
        self.assertFalse(event.stopped)

    async def test_capture_error_still_stops_group_event(self) -> None:
        service = FakeService(fail_capture=True)
        handler, _ = self.make_handler(service=service)
        event = FakeEvent(group_id="123456", sender_id="111", message_str="hi")
        await handler.handle(event)
        self.assertTrue(event.stopped)
        self.assertEqual(service.replies, [])

    async def test_private_target_message_binds_but_does_not_stop_normal_chat(self) -> None:
        handler, service = self.make_handler()
        event = FakeEvent(
            private=True,
            sender_id="10001",
            self_id="90000",
            message_str="你好",
            platform_id="p1",
        )
        await handler.handle(event)
        self.assertEqual(len(service.binding_calls), 1)
        self.assertEqual(service.binding_calls[0]["target_qq"], "10001")
        self.assertFalse(event.stopped)
        self.assertEqual(service.replies, [])

    async def test_private_commands_only_reply_to_target(self) -> None:
        handler, service = self.make_handler()
        for command in ("状态", "绑定", "立即汇总", "测试推送"):
            event = FakeEvent(
                private=True,
                sender_id="10001",
                self_id="90000",
                message_str=f"/工作秘书 {command}",
                platform_id="p1",
            )
            await handler.handle(event)
            self.assertTrue(event.stopped, command)
        self.assertEqual(len(service.replies), 3)
        self.assertTrue(all(reply["target_qq"] == "10001" for reply in service.replies))
        self.assertEqual(len(service.test_pushes), 1)
        self.assertTrue(any("已开始汇总" in reply["text"] for reply in service.replies))

    async def test_private_commands_work_after_astrbot_strips_wake_prefix(self) -> None:
        """AstrBot 默认 wake_prefix 为 '/'，监听器收到消息时斜杠已被去掉。"""
        handler, service = self.make_handler()
        for command in ("状态", "绑定", "立即汇总", "测试推送"):
            event = FakeEvent(
                private=True,
                sender_id="10001",
                self_id="90000",
                message_str=f"工作秘书 {command}",
                platform_id="p1",
            )
            await handler.handle(event)
            self.assertTrue(event.stopped, command)
        self.assertEqual(len(service.replies), 3)
        self.assertEqual(len(service.test_pushes), 1)
        self.assertTrue(any("已开始汇总" in reply["text"] for reply in service.replies))

    async def test_detail_command_accepts_number_and_quoted_message(self) -> None:
        handler, service = self.make_handler()
        event = FakeEvent(
            private=True,
            sender_id="10001",
            self_id="90000",
            message_str="工作秘书 详情 2",
            platform_id="p1",
        )
        await handler.handle(event)
        self.assertTrue(event.stopped)
        self.assertEqual(service.details[0]["digest_id_hint"], "2")
        self.assertEqual(service.details[0]["quoted_message_ids"], [])
        self.assertEqual(service.details[0]["target_qq"], "10001")

        event2 = FakeEvent(
            private=True,
            sender_id="10001",
            self_id="90000",
            message_str="详情",
            platform_id="p1",
            raw={"message": [{"type": "reply", "data": {"id": "45678"}}]},
        )
        await handler.handle(event2)
        self.assertTrue(event2.stopped)
        self.assertIsNone(service.details[1]["digest_id_hint"])
        self.assertEqual(service.details[1]["quoted_message_ids"], ["45678"])

    async def test_private_natural_language_without_slash_is_not_hijacked(self) -> None:
        handler, service = self.make_handler()
        event = FakeEvent(
            private=True,
            sender_id="10001",
            self_id="90000",
            message_str="工作秘书是什么意思",
            platform_id="p1",
        )
        await handler.handle(event)
        self.assertFalse(event.stopped)
        self.assertEqual(service.replies, [])

    async def test_private_non_target_command_is_ignored(self) -> None:
        handler, service = self.make_handler()
        event = FakeEvent(
            private=True,
            sender_id="20002",
            self_id="90000",
            message_str="/工作秘书 状态",
            platform_id="p1",
        )
        await handler.handle(event)
        self.assertEqual(service.binding_calls, [])
        self.assertEqual(service.replies, [])
        self.assertFalse(event.stopped)

    async def test_other_platform_ignored(self) -> None:
        handler, service = self.make_handler()
        event = FakeEvent(
            platform_name="telegram",
            group_id="123456",
            sender_id="111",
            message_str="hi",
        )
        await handler.handle(event)
        self.assertEqual(service.capture_calls, [])
        self.assertFalse(event.stopped)

    async def test_handler_is_not_async_generator(self) -> None:
        self.assertFalse(inspect.isasyncgenfunction(EventHandler.handle))


if __name__ == "__main__":
    unittest.main()
