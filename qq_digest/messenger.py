"""经过校验的私聊发送出口。只允许发送给配置中的本人 QQ。"""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

from .db import Database


class AstrBotMessenger:
    def __init__(self, context: Any, db: Database, logger: Any, target_qq: str) -> None:
        self.context = context
        self.db = db
        self.logger = logger
        self.target_qq = str(target_qq or "")

    async def _send_private(
        self,
        *,
        platform_id: str,
        self_id: str,
        target_qq: str,
        text: str,
    ) -> tuple[bool, dict[str, Any] | None, str | None]:
        if not self.target_qq or str(target_qq) != self.target_qq:
            return False, None, "目标 QQ 与配置不一致"
        text = (text or "").strip()
        if not text:
            return False, None, "拒绝发送空消息"

        platform = None
        get_platform = getattr(self.context, "get_platform_inst", None)
        if callable(get_platform):
            platform = get_platform(platform_id)
        if platform is None:
            return False, None, f"平台实例不可用: {platform_id}"
        try:
            meta = platform.meta()
            platform_name = getattr(meta, "name", "")
        except Exception:
            platform_name = ""
        if platform_name != "aiocqhttp":
            return False, None, f"拒绝非 aiocqhttp 平台: {platform_name or 'unknown'}"

        get_client = getattr(platform, "get_client", None)
        client = get_client() if callable(get_client) else None
        if client is None:
            return False, None, "OneBot 客户端不可用"

        params: dict[str, Any] = {
            "user_id": int(target_qq),
            "message": [{"type": "text", "data": {"text": text}}],
        }
        if str(self_id or "").isdigit():
            params["self_id"] = int(self_id)

        try:
            result = client.call_action("send_private_msg", **params)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:
            return False, None, f"发送失败: {type(exc).__name__}: {str(exc)[:200]}"

        receipt: dict[str, Any] = {}
        if isinstance(result, dict):
            if result.get("status") == "failed":
                return False, None, f"发送失败: {str(result.get('retcode', ''))}"
            if result.get("message_id") is not None:
                receipt["message_id"] = result.get("message_id")
        return True, receipt, None

    async def send_to_bound_target(
        self,
        text: str,
    ) -> tuple[bool, dict[str, Any] | None, str | None]:
        binding = self.db.get_binding()
        if not binding:
            return False, None, "尚未绑定本人私聊会话，请先私聊机器人发送 /工作秘书 绑定"
        if str(binding.get("target_qq")) != self.target_qq:
            return False, None, "已保存的绑定目标与当前 target_qq 不一致，请重新绑定"
        return await self._send_private(
            platform_id=str(binding.get("platform_id") or ""),
            self_id=str(binding.get("self_id") or ""),
            target_qq=self.target_qq,
            text=text,
        )

    async def send_private_reply(
        self,
        *,
        platform_id: str,
        self_id: str,
        target_qq: str,
        text: str,
    ) -> tuple[bool, dict[str, Any] | None, str | None]:
        return await self._send_private(
            platform_id=str(platform_id or ""),
            self_id=str(self_id or ""),
            target_qq=str(target_qq or ""),
            text=text,
        )

    async def upload_private_file(
        self,
        *,
        platform_id: str,
        self_id: str,
        target_qq: str,
        file_path: str | Path,
        name: str,
    ) -> tuple[bool, dict[str, Any] | None, str | None]:
        """只向配置中的本人 QQ 上传本地文件；不向群发送，也不读取文件正文。"""
        if not self.target_qq or str(target_qq) != self.target_qq:
            return False, None, "目标 QQ 与配置不一致"
        path = Path(file_path)
        if not path.is_file():
            return False, None, "待发送的备份文件不存在"
        filename = str(name or path.name).strip()
        if not filename:
            return False, None, "备份文件名不能为空"

        platform = None
        get_platform = getattr(self.context, "get_platform_inst", None)
        if callable(get_platform):
            platform = get_platform(platform_id)
        if platform is None:
            return False, None, f"平台实例不可用: {platform_id}"
        try:
            platform_name = getattr(platform.meta(), "name", "")
        except Exception:
            platform_name = ""
        if platform_name != "aiocqhttp":
            return False, None, f"拒绝非 aiocqhttp 平台: {platform_name or 'unknown'}"

        get_client = getattr(platform, "get_client", None)
        client = get_client() if callable(get_client) else None
        if client is None:
            return False, None, "OneBot 客户端不可用"

        params: dict[str, Any] = {
            "user_id": int(target_qq),
            "file": str(path.resolve()),
            "name": filename,
        }
        if str(self_id or "").isdigit():
            params["self_id"] = int(self_id)
        try:
            result = client.call_action("upload_private_file", **params)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:
            return False, None, f"文件发送失败: {type(exc).__name__}: {str(exc)[:200]}"

        if isinstance(result, dict):
            if result.get("status") == "failed":
                return False, None, f"文件发送失败: {str(result.get('message') or result.get('retcode') or '')[:200]}"
            retcode = result.get("retcode")
            if retcode not in (None, 0, "0"):
                return False, None, f"文件发送失败: {str(result.get('message') or retcode)[:200]}"
            receipt = {key: value for key, value in result.items() if key in ("message_id", "retcode")}
        else:
            receipt = {}
        return True, receipt, None
