from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from qq_digest.admin import AdminError, DigestAdmin
from qq_digest.config import load_config
from qq_digest.db import Database
from qq_digest.handler import EventHandler
from qq_digest.messenger import AstrBotMessenger
from qq_digest.originals import OriginalStore
from qq_digest.timeutil import get_zone
from qq_digest.web_api import DigestWebAPI, register_web_api
from tests.helpers import FakeContext, FakeEvent, FakeOneBotClient, FakePlatform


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


def make_config(**overrides):
    data = {
        "enabled": True,
        "monitored_groups": "123456",
        "target_qq": "10001",
        "provider_id": "deepseek/deepseek-flash",
        "timezone": "Asia/Shanghai",
        "retention_days": 30,
        "original_retention_days": 90,
    }
    data.update(overrides)
    return load_config(data)


def _ts(text: str) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=get_zone("Asia/Shanghai")).timestamp())


def _item(title: str, source_ids: list[str], kind: str = "other") -> dict:
    return {
        "kind": kind,
        "title": title,
        "summary": f"{title}摘要",
        "source_ids": source_ids,
        "start_time": "12-18 10:00",
        "end_time": "12-18 10:10",
        "location": "测试楼",
        "group": "测试群",
        "priority": 4,
        "time": "12-18 10:00",
    }


class DataManagementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.db_path = root / "qq_digest.sqlite3"
        self.original_path = root / "originals.sqlite3"
        self.db = Database(str(self.db_path))
        self.originals = OriginalStore(str(self.original_path))
        self.config = make_config()
        self.now = _ts("2026-12-20 12:00:00")
        self.admin = DigestAdmin(
            db=self.db,
            originals=self.originals,
            config=self.config,
            data_dir=root,
            now_fn=lambda: self.now,
        )

        self.d1 = self._add_digest(
            "2026-12-18 09:00:00",
            "2026-12-18 10:00:00",
            "校园消防通知",
            [_item("全体集合", ["M1"], "at_all"), _item("消防闲聊", ["M2"])],
            status="sent",
        )
        self.d2 = self._add_digest(
            "2026-12-19 09:00:00",
            "2026-12-19 10:00:00",
            "社团活动提醒",
            [_item("社团活动", ["M3"], "important")],
            status="pending",
        )
        self.d3 = self._add_digest(
            "2026-12-20 09:00:00",
            "2026-12-20 10:00:00",
            "考试安排",
            [_item("考试安排", ["M4"])],
            status="failed",
        )
        self.originals.save_documents([
            self._doc(self.d1, "M1", "全体集合原文"),
            self._doc(self.d1, "M2", "消防闲聊原文"),
            self._doc(self.d3, "M4", "考试安排原文"),
        ])

    def tearDown(self) -> None:
        self.originals.close()
        self.db.close()
        self.tmp.cleanup()

    def _add_digest(
        self,
        start: str,
        end: str,
        overview: str,
        items: list[dict],
        *,
        status: str = "pending",
    ) -> int:
        start_ts, end_ts = _ts(start), _ts(end)
        digest_id = self.db.create_pending_digest(
            window_start=start_ts,
            window_end=end_ts,
            overview=overview,
            items=items,
            rendered_text=f"{overview}正文",
            parts=[f"{overview}正文"],
            provider_id="deepseek/deepseek-flash",
            prompt_version="v2",
            source_count=len(items),
            mandatory_count=1,
            now=end_ts,
        )
        if status == "sent":
            self.db.finish_digest(digest_id, end_ts, end_ts + 60)
        elif status == "failed":
            self.db.fail_digest(digest_id, "模型失败", end_ts)
        return digest_id

    def _doc(self, digest_id: int, source_id: str, content: str) -> dict:
        return {
            "digest_id": digest_id,
            "platform_id": "p1",
            "group_id": "123456",
            "group_name": "测试群",
            "source_id": source_id,
            "source_key": f"key-{source_id}",
            "source_type": "message",
            "category": "other",
            "title": f"标题-{source_id}",
            "summary": f"摘要-{source_id}",
            "start_time": "12-18 10:00",
            "end_time": "12-18 10:10",
            "location": "测试楼",
            "event_time": _ts("2026-12-18 10:00:00"),
            "sender_id": "111",
            "sender_name": "甲",
            "content_text": content,
            "meta_json": json.dumps({"source_id": source_id}, ensure_ascii=False),
            "captured_at": self.now - 100,
            "expires_at": self.now + 86400,
        }

    async def test_overview_browse_filters_pagination_and_originals(self) -> None:
        overview = self.admin.overview()
        self.assertEqual(overview["main_schema_version"], "2")
        self.assertEqual(overview["digest_count"], 3)
        self.assertEqual(overview["digest_item_count"], 4)
        self.assertEqual(overview["original_count"], 3)
        self.assertEqual(overview["status_counts"], {"sent": 1, "pending": 1, "failed": 1})

        page1 = self.admin.list_digests(page=1, page_size=2)
        self.assertEqual(page1["total"], 3)
        self.assertEqual(page1["pages"], 2)
        self.assertEqual([item["id"] for item in page1["items"]], [self.d3, self.d2])
        self.assertEqual(page1["items"][0]["item_count"], 1)
        page2 = self.admin.list_digests(page=2, page_size=2)
        self.assertEqual([item["id"] for item in page2["items"]], [self.d1])
        self.assertEqual(page2["items"][0]["original_count"], 2)

        self.assertEqual(
            [item["id"] for item in self.admin.list_digests(status="pending")["items"]],
            [self.d2],
        )
        self.assertEqual(
            [item["id"] for item in self.admin.list_digests(keyword="消防")["items"]],
            [self.d1],
        )
        self.assertEqual(
            [item["id"] for item in self.admin.list_digests(keyword="M3")["items"]],
            [self.d2],
        )
        self.assertEqual(
            [item["id"] for item in self.admin.list_digests(keyword="消防闲聊")["items"]],
            [self.d1],
        )
        self.assertIn("消防", self.admin.get_digest(self.d1)["digest"]["rendered_text"])
        with self.assertRaises(AdminError):
            self.admin.list_digests(status="archived")

        detail = self.admin.get_digest(self.d1)
        self.assertEqual(len(detail["items"]), 2)
        self.assertTrue(detail["items"][0]["has_originals"])
        self.assertEqual(detail["items"][0]["source_ids"], ["M1"])
        self.assertTrue(detail["items"][1]["has_originals"])

        selected_first = self.admin.get_item_originals(self.d1, 1)
        self.assertFalse(selected_first["missing"])
        self.assertEqual([doc["source_id"] for doc in selected_first["originals"]], ["M1"])
        self.assertEqual(selected_first["originals"][0]["content_text"], "全体集合原文")
        selected_second = self.admin.get_item_originals(self.d1, 2)
        self.assertEqual([doc["source_id"] for doc in selected_second["originals"]], ["M2"])

        missing = self.admin.get_item_originals(self.d2, 1)
        self.assertTrue(missing["missing"])
        self.assertEqual(missing["message"], "未保存原文")
        self.assertEqual(missing["originals"], [])
        with self.assertRaises(AdminError) as ctx:
            self.admin.get_item_originals(self.d1, 99)
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_digest_and_full_export_zip_with_manifest(self) -> None:
        result = self.admin.export_archive("digests")
        with zipfile.ZipFile(io.BytesIO(result["data"])) as zf:
            self.assertEqual(set(zf.namelist()), {"manifest.json", "digests.json", "originals.json"})
            manifest = json.loads(zf.read("manifest.json"))
            self.assertEqual(manifest["format"], "astrbot_plugin_qq_digest.backup")
            self.assertEqual(manifest["scope"], "digests")
            self.assertEqual(manifest["main_schema_version"], "2")
            self.assertEqual(set(manifest["files"]), {"digests.json", "originals.json"})
            for name, entry in manifest["files"].items():
                data = zf.read(name)
                self.assertEqual(entry["size"], len(data))
                self.assertEqual(entry["sha256"], hashlib.sha256(data).hexdigest())
            digests = json.loads(zf.read("digests.json"))["digests"]
            self.assertEqual(len(digests), 3)
            self.assertEqual(len(digests[0]["items"]), 2)
            self.assertEqual(len(digests[0]["parts"]), 1)
            self.assertEqual(len(json.loads(zf.read("originals.json"))["original_docs"]), 3)
            self.assertNotIn("qq_digest.sqlite3", zf.namelist())
            self.assertNotIn("originals.sqlite3", zf.namelist())

        full = self.admin.export_archive("full")
        with zipfile.ZipFile(io.BytesIO(full["data"])) as zf:
            names = set(zf.namelist())
            self.assertEqual(names, {"manifest.json", "qq_digest.sqlite3", "originals.sqlite3"})
            self.assertFalse(any(name.endswith(("-wal", "-shm")) for name in names))
            manifest = json.loads(zf.read("manifest.json"))
            self.assertEqual(manifest["scope"], "full")
            self.assertTrue(manifest["originals_included"])
            self.assertEqual(manifest["counts"]["digests"], 3)
            for name, entry in manifest["files"].items():
                data = zf.read(name)
                self.assertEqual(entry["sha256"], hashlib.sha256(data).hexdigest())
                self.assertEqual(entry["size"], len(data))
            for name in ("qq_digest.sqlite3", "originals.sqlite3"):
                snapshot = Path(self.tmp.name) / f"restored-{name}"
                snapshot.write_bytes(zf.read(name))
                conn = sqlite3.connect(str(snapshot))
                try:
                    self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                finally:
                    conn.close()
        with self.assertRaises(AdminError):
            self.admin.export_archive("unknown")

    async def test_web_api_is_read_only_and_filters_export(self) -> None:
        fake_request = types.SimpleNamespace(query={}, path_params={})
        fake_web = types.ModuleType("astrbot.api.web")
        fake_web.request = fake_request
        fake_web.json_response = lambda data=None, status_code=200, headers=None: {
            "kind": "json", "body": data, "status_code": status_code,
        }
        fake_web.error_response = lambda message, status_code=400, **kwargs: {
            "kind": "error", "message": message, "status_code": status_code,
        }
        fake_web.stream_response = lambda content, content_type="", status_code=200, headers=None: {
            "kind": "stream", "content": b"".join(content), "content_type": content_type,
            "status_code": status_code, "headers": headers or {},
        }
        astrob = types.ModuleType("astrbot")
        astrob.__path__ = []
        api = types.ModuleType("astrbot.api")
        api.__path__ = []
        modules = {"astrbot": astrob, "astrbot.api": api, "astrbot.api.web": fake_web}
        with patch.dict(sys.modules, modules):
            handler = DigestWebAPI(self.admin, _Logger())
            response = await handler.overview()
            self.assertEqual(response["body"]["status"], "ok")
            self.assertEqual(response["body"]["data"]["digest_count"], 3)

            fake_request.query = {
                "date_from": "2026-12-19",
                "date_to": "2026-12-19",
                "status": "pending",
                "keyword": "社团",
                "page": "1",
                "page_size": "20",
            }
            response = await handler.digests()
            self.assertEqual([item["id"] for item in response["body"]["data"]["items"]], [self.d2])

            fake_request.query = {"status": "bogus"}
            response = await handler.digests()
            self.assertEqual(response["status_code"], 400)

            # AstrBot 4.26.7 把路由参数作为关键字实参传给视图函数，
            # 不依赖 request.path_params；这里按真实调用约定传递。
            response = await handler.digest_detail(digest_id=str(self.d1))
            self.assertEqual(len(response["body"]["data"]["items"]), 2)

            response = await handler.item_originals(digest_id=str(self.d1), item_index="1")
            self.assertEqual(
                [doc["source_id"] for doc in response["body"]["data"]["originals"]],
                ["M1"],
            )

            fake_request.query = {"scope": "digests"}
            response = await handler.export()
            self.assertEqual(response["content_type"], "application/zip")
            self.assertIn("attachment", response["headers"]["Content-Disposition"])
            self.assertTrue(response["content"].startswith(b"PK"))
            with zipfile.ZipFile(io.BytesIO(response["content"])) as zf:
                self.assertEqual(json.loads(zf.read("manifest.json"))["scope"], "digests")

            self.assertFalse(hasattr(handler, "import_preview"))
            self.assertFalse(hasattr(handler, "import_apply"))

        class FakeWebContext:
            def __init__(self) -> None:
                self.routes = []

            def register_web_api(self, route, handler, methods, desc):
                self.routes.append((route, handler, methods, desc))

        context = FakeWebContext()
        self.assertTrue(register_web_api(context, self.admin, _Logger()))
        self.assertEqual(len(context.routes), 5)
        for route, _handler, methods, _desc in context.routes:
            self.assertEqual(methods, ["GET"])
            self.assertNotIn("import", route.lower())
            self.assertNotIn("restore", route.lower())
            self.assertNotIn("apply", route.lower())
        self.assertEqual(
            {route.split("/page/", 1)[1] for route, *_ in context.routes},
            {
                "overview",
                "digests",
                "digests/<digest_id>",
                "digests/<digest_id>/items/<item_index>/originals",
                "export",
            },
        )


class _FakeService:
    def __init__(self, *, file_ok: bool = True) -> None:
        self.binding_calls: list[dict] = []
        self.capture_calls: list[object] = []
        self.replies: list[dict] = []
        self.files: list[dict] = []
        self.file_ok = file_ok

    def learn_binding(self, **kwargs):
        self.binding_calls.append(kwargs)

    def capture_group_event(self, event):
        self.capture_calls.append(event)

    async def send_private_reply(self, *, platform_id, self_id, target_qq, text):
        self.replies.append({"target_qq": target_qq, "text": text})
        return True, None, None

    async def send_private_file(self, **kwargs):
        self.files.append(kwargs)
        if self.file_ok:
            return True, {"message_id": 1}, None
        return False, None, "upload_private_file 不被支持"


class _FakeAdmin:
    def __init__(self) -> None:
        self.scopes: list[str] = []

    def export_archive(self, scope: str):
        self.scopes.append(scope)
        filename = f"qq_digest_{scope}.zip"
        return {"filename": filename, "data": b"PK\x03\x04fake-zip"}

    def status_text(self):
        return "【数据状态】摘要 3 条"


class ExportCommandTests(unittest.IsolatedAsyncioTestCase):
    def make_handler(self, *, file_ok: bool = True, admin: object | None = "default"):
        service = _FakeService(file_ok=file_ok)
        fake_admin = _FakeAdmin() if admin == "default" else admin
        handler = EventHandler(
            service=service,
            config=make_config(),
            logger=_Logger(),
            admin=fake_admin,
        )
        return handler, service, fake_admin

    async def test_status_and_export_commands_are_private_and_targeted(self) -> None:
        handler, service, admin = self.make_handler()
        event = FakeEvent(
            private=True,
            sender_id="10001",
            self_id="99999",
            platform_id="MsgCollector",
            message_str="/工作秘书 数据状态",
        )
        await handler.handle(event)
        self.assertTrue(event.stopped)
        self.assertIn("【数据状态】", service.replies[-1]["text"])
        self.assertEqual(service.files, [])

        for command, scope in (
            ("/工作秘书 导出备份", "digests"),
            ("/工作秘书 导出备份 摘要", "digests"),
            ("/工作秘书 导出备份 全量", "full"),
            ("工作秘书 导出备份 全量", "full"),
        ):
            event = FakeEvent(
                private=True,
                sender_id="10001",
                self_id="99999",
                platform_id="MsgCollector",
                message_str=command,
            )
            await handler.handle(event)
            self.assertTrue(event.stopped)
            self.assertEqual(admin.scopes[-1], scope)
            self.assertEqual(service.files[-1]["target_qq"], "10001")
            self.assertEqual(service.files[-1]["platform_id"], "MsgCollector")
            self.assertEqual(service.files[-1]["self_id"], "99999")
            self.assertIn("已通过私聊发送备份文件", service.replies[-1]["text"])

    async def test_export_rejects_bad_scope_without_sending_file(self) -> None:
        handler, service, admin = self.make_handler()
        event = FakeEvent(private=True, sender_id="10001", message_str="/工作秘书 导出备份 群")
        await handler.handle(event)
        self.assertTrue(event.stopped)
        self.assertEqual(admin.scopes, [])
        self.assertEqual(service.files, [])
        self.assertIn("用法", service.replies[-1]["text"])

    async def test_export_failure_tells_user_to_use_webui(self) -> None:
        handler, service, admin = self.make_handler(file_ok=False)
        event = FakeEvent(private=True, sender_id="10001", message_str="/工作秘书 导出备份 全量")
        await handler.handle(event)
        self.assertTrue(event.stopped)
        self.assertEqual(admin.scopes, ["full"])
        self.assertEqual(len(service.files), 1)
        self.assertIn("私聊文件发送失败", service.replies[-1]["text"])
        self.assertIn("WebUI", service.replies[-1]["text"])

    async def test_non_target_private_and_group_never_export(self) -> None:
        handler, service, admin = self.make_handler()
        stranger = FakeEvent(
            private=True,
            sender_id="20002",
            message_str="/工作秘书 导出备份 全量",
        )
        await handler.handle(stranger)
        self.assertFalse(stranger.stopped)
        self.assertEqual(service.replies, [])
        self.assertEqual(service.files, [])

        group_event = FakeEvent(
            group_id="123456",
            sender_id="10001",
            message_str="/工作秘书 导出备份 全量",
        )
        await handler.handle(group_event)
        self.assertTrue(group_event.stopped)
        self.assertEqual(service.replies, [])
        self.assertEqual(service.files, [])
        self.assertEqual(admin.scopes, [])

    async def test_missing_admin_returns_safe_message(self) -> None:
        handler, service, _admin = self.make_handler(admin=None)
        event = FakeEvent(private=True, sender_id="10001", message_str="/工作秘书 导出备份")
        await handler.handle(event)
        self.assertTrue(event.stopped)
        self.assertTrue(service.replies)
        self.assertIn("数据管理暂不可用", service.replies[-1]["text"])
        self.assertEqual(service.files, [])


class PrivateFileUploadTests(unittest.IsolatedAsyncioTestCase):
    async def test_upload_private_file_uses_fixed_target_and_returns_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "backup.zip"
            path.write_bytes(b"PK\x03\x04test")
            client = FakeOneBotClient({"upload_private_file": {"status": "ok", "retcode": 0}})
            context = FakeContext([FakePlatform("aiocqhttp", "p1", client)])
            messenger = AstrBotMessenger(context, None, _Logger(), "10001")
            ok, receipt, error = await messenger.upload_private_file(
                platform_id="p1",
                self_id="99999",
                target_qq="10001",
                file_path=path,
                name="backup.zip",
            )
            self.assertTrue(ok)
            self.assertIsNone(error)
            self.assertEqual(receipt, {"retcode": 0})
            action, params = client.calls[-1]
            self.assertEqual(action, "upload_private_file")
            self.assertEqual(params["user_id"], 10001)
            self.assertEqual(params["self_id"], 99999)
            self.assertEqual(params["name"], "backup.zip")
            self.assertEqual(params["file"], str(path.resolve()))

    async def test_upload_rejects_wrong_target_platform_and_action_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "backup.zip"
            path.write_bytes(b"zip")
            client = FakeOneBotClient({"upload_private_file": {"status": "failed", "message": "no"}})
            context = FakeContext([FakePlatform("aiocqhttp", "p1", client)])
            messenger = AstrBotMessenger(context, None, _Logger(), "10001")
            ok, _, error = await messenger.upload_private_file(
                platform_id="p1", self_id="", target_qq="20002",
                file_path=path, name="backup.zip",
            )
            self.assertFalse(ok)
            self.assertIn("目标 QQ", error)
            self.assertEqual(client.calls, [])

            other = AstrBotMessenger(
                FakeContext([FakePlatform("other", "p1", client)]),
                None,
                _Logger(),
                "10001",
            )
            ok, _, error = await other.upload_private_file(
                platform_id="p1", self_id="", target_qq="10001",
                file_path=path, name="backup.zip",
            )
            self.assertFalse(ok)
            self.assertIn("非 aiocqhttp", error)

            ok, _, error = await messenger.upload_private_file(
                platform_id="p1", self_id="", target_qq="10001",
                file_path=path, name="backup.zip",
            )
            self.assertFalse(ok)
            self.assertIn("文件发送失败", error)


if __name__ == "__main__":
    unittest.main()
