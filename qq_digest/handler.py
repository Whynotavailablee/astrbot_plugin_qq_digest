"""AstrBot 事件入口的纯逻辑部分，便于用假事件做单元测试。"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from .config import PluginConfig

COMMAND_PREFIX = "/工作秘书"
COMMAND_NAME = "工作秘书"


def command_rest(text: str) -> str | None:
    """返回命令后的参数；不是工作秘书命令时返回 None。

    AstrBot 的 WakingCheckStage 会先按 wake_prefix 去掉消息开头的 ``/``
    （默认 ``wake_prefix = ["/"]``），因此插件监听器实际收到的是
    ``工作秘书 立即汇总``。这里同时接受带斜杠和不带斜杠两种形式，
    避免命令被漏判后转交给 LLM/Agent 去“回答”。
    """
    value = (text or "").strip()
    if value.startswith(("/", "／")):
        value = value[1:].lstrip()
    if not value.startswith(COMMAND_NAME):
        return None
    rest = value[len(COMMAND_NAME) :]
    if rest and not rest[0].isspace():
        return None
    return rest.strip()


def quoted_detail_rest(text: str, quoted_message_ids: list[str]) -> str | None:
    """引用摘要消息后，允许直接发送“详情”或“详情 编号”，不必再带命令前缀。"""
    if not quoted_message_ids:
        return None
    value = (text or "").strip()
    if value == "详情":
        return value
    if value.startswith("详情") and len(value) > 2 and value[2].isspace():
        return value
    return None


def quoted_message_ids(event: Any) -> list[str]:
    """提取本事件引用消息的 message_id；只读元数据，不触发下载。"""
    ids: list[str] = []
    message_obj = getattr(event, "message_obj", None)
    raw = getattr(message_obj, "raw_message", None)
    if hasattr(raw, "get"):
        raw_message = raw.get("message")
        if isinstance(raw_message, list):
            for segment in raw_message:
                if not isinstance(segment, dict) or segment.get("type") != "reply":
                    continue
                data = segment.get("data")
                if isinstance(data, dict) and data.get("id") is not None:
                    ids.append(str(data.get("id")))
    chain = getattr(message_obj, "message", None)
    if isinstance(chain, (list, tuple)):
        for component in chain:
            if type(component).__name__ != "Reply":
                continue
            value = getattr(component, "id", None)
            if value is not None:
                ids.append(str(value))
    # 去重并保留顺序
    result: list[str] = []
    for value in ids:
        if value and value not in result:
            result.append(value)
    return result


class EventHandler:
    def __init__(
        self,
        *,
        service: Any,
        config: PluginConfig,
        logger: Any,
        admin: Any = None,
    ) -> None:
        self.service = service
        self.config = config
        self.logger = logger
        self.admin = admin

    async def handle(self, event: Any) -> None:
        """处理一个 aiocqhttp 事件；不会 yield，也不会向群发送任何内容。"""
        try:
            await self._dispatch(event)
        except Exception as exc:
            # 异常也不能让 AstrBot 把错误回复发到受监控群。
            self.logger.error("处理事件异常: %s", type(exc).__name__)
            try:
                if event.is_private_chat():
                    text = str(getattr(event, "message_str", "") or "")
                    if command_rest(text) is not None:
                        event.stop_event()
                else:
                    group_id = str(event.get_group_id() or "")
                    if self.config.enabled and group_id in self.config.monitored_groups:
                        event.stop_event()
            except Exception:
                pass

    async def _dispatch(self, event: Any) -> None:
        try:
            if event.get_platform_name() != "aiocqhttp":
                return
        except Exception:
            return

        if event.is_private_chat():
            await self._handle_private(event)
            return

        group_id = str(event.get_group_id() or "")
        if not group_id:
            return
        if not self.config.enabled or group_id not in self.config.monitored_groups:
            return
        if self.config.collection_ready:
            try:
                self.service.capture_group_event(event)
            except Exception as exc:
                # 不记录聊天正文，只记录异常类型。
                self.logger.error(
                    "记录群事件失败 group=%s: %s",
                    group_id,
                    type(exc).__name__,
                )
        # 受监控群：记录完成后立即切断事件传播，绝不向群发送任何回复。
        event.stop_event()

    async def _handle_private(self, event: Any) -> None:
        target_qq = self.config.target_qq
        if not target_qq:
            return
        try:
            sender_id = str(event.get_sender_id() or "")
        except Exception:
            return
        if sender_id != target_qq:
            return

        platform_id = str(event.get_platform_id())
        self_id = str(event.get_self_id() or "")
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        self.service.learn_binding(
            platform_id=platform_id,
            self_id=self_id,
            target_qq=target_qq,
            umo=umo,
        )
        text = str(
            (event.get_message_str() if callable(getattr(event, "get_message_str", None)) else "")
            or getattr(event, "message_str", "")
            or "",
        ).strip()
        rest = command_rest(text)
        if rest is None:
            rest = quoted_detail_rest(text, quoted_message_ids(event))
        if rest is None:
            return
        await self._handle_command(
            event,
            platform_id=platform_id,
            self_id=self_id,
            target_qq=target_qq,
            rest=rest,
        )
        event.stop_event()

    async def _reply(self, *, platform_id: str, self_id: str, target_qq: str, text: str) -> bool:
        ok, _, error = await self.service.send_private_reply(
            platform_id=platform_id,
            self_id=self_id,
            target_qq=target_qq,
            text=text,
        )
        if not ok:
            self.logger.warning("私聊回复失败：%s", (error or "unknown")[:200])
        return ok

    async def _handle_command(
        self,
        event: Any,
        *,
        platform_id: str,
        self_id: str,
        target_qq: str,
        rest: str,
    ) -> None:
        if not rest:
            rest = "状态"
        command, _, argument = rest.partition(" ")
        command = command.strip()
        argument = argument.strip()
        self.logger.info("收到本人私聊命令：%s", command or "状态")

        if command == "状态":
            await self._reply(
                platform_id=platform_id,
                self_id=self_id,
                target_qq=target_qq,
                text=await self.service.status_text(),
            )
            return

        if command == "绑定":
            await self._reply(
                platform_id=platform_id,
                self_id=self_id,
                target_qq=target_qq,
                text="【工作秘书】已绑定当前私聊会话。后续摘要只会发送到这个与你的 QQ 的私聊。",
            )
            return

        if command == "立即汇总":
            ok, message = self.service.trigger_now()
            await self._reply(
                platform_id=platform_id,
                self_id=self_id,
                target_qq=target_qq,
                text=(
                    "【工作秘书】已开始汇总当前时间窗，完成后会逐条私聊发送。"
                    if ok
                    else f"【工作秘书】无法立即汇总：{message}"
                ),
            )
            return

        if command == "测试推送":
            ok, error = await self.service.test_push(
                platform_id=platform_id,
                self_id=self_id,
                target_qq=target_qq,
            )
            if not ok:
                await self._reply(
                    platform_id=platform_id,
                    self_id=self_id,
                    target_qq=target_qq,
                    text=f"【工作秘书】测试推送失败：{error or '未知错误'}",
                )
            return

        if command == "详情":
            ok, error = await self.service.send_detail(
                item_hint=argument or None,
                quoted_message_ids=quoted_message_ids(event),
                platform_id=platform_id,
                self_id=self_id,
                target_qq=target_qq,
            )
            if not ok:
                self.logger.warning("发送摘要详情失败：%s", (error or "unknown")[:200])
            return

        if command == "数据状态":
            if self.admin is None:
                text = "【数据状态】数据管理暂不可用，请查看 AstrBot 日志。"
            else:
                try:
                    text = self.admin.status_text()
                except Exception as exc:
                    self.logger.error("读取数据状态失败：%s", type(exc).__name__)
                    text = "【数据状态】读取失败，请查看 AstrBot 日志。"
            await self._reply(
                platform_id=platform_id,
                self_id=self_id,
                target_qq=target_qq,
                text=text,
            )
            return

        if command == "导出备份":
            await self._handle_export_command(
                platform_id=platform_id,
                self_id=self_id,
                target_qq=target_qq,
                argument=argument,
            )
            return

        await self._reply(
            platform_id=platform_id,
            self_id=self_id,
            target_qq=target_qq,
            text=(
                "【工作秘书】可用命令：\n"
                "/工作秘书 状态\n"
                "/工作秘书 绑定\n"
                "/工作秘书 立即汇总\n"
                "/工作秘书 测试推送\n"
                "/工作秘书 详情 <条目编号>（或引用摘要消息后发“详情 条目编号”）\n"
                "/工作秘书 数据状态\n"
                "/工作秘书 导出备份（默认摘要包）\n"
                "/工作秘书 导出备份 摘要\n"
                "/工作秘书 导出备份 全量"
            ),
        )

    async def _handle_export_command(
        self,
        *,
        platform_id: str,
        self_id: str,
        target_qq: str,
        argument: str,
    ) -> None:
        if self.admin is None:
            await self._reply(
                platform_id=platform_id,
                self_id=self_id,
                target_qq=target_qq,
                text="【工作秘书】数据管理暂不可用，请查看 AstrBot 日志。",
            )
            return
        scope_arg = (argument or "").strip().lower()
        if scope_arg in ("", "摘要"):
            scope = "digests"
        elif scope_arg == "全量":
            scope = "full"
        else:
            await self._reply(
                platform_id=platform_id,
                self_id=self_id,
                target_qq=target_qq,
                text="【工作秘书】用法：/工作秘书 导出备份 [摘要|全量]。默认导出摘要浏览备份包。",
            )
            return
        try:
            result = self.admin.export_archive(scope)
        except Exception as exc:
            self.logger.error("生成数据备份失败：%s", type(exc).__name__)
            await self._reply(
                platform_id=platform_id,
                self_id=self_id,
                target_qq=target_qq,
                text="【工作秘书】生成备份失败，请查看 AstrBot 日志。",
            )
            return

        filename = str(result["filename"])
        data = bytes(result["data"])
        with tempfile.TemporaryDirectory(prefix="qq_digest_export_") as tmp:
            path = Path(tmp) / filename
            path.write_bytes(data)
            ok, _, error = await self.service.send_private_file(
                platform_id=platform_id,
                self_id=self_id,
                target_qq=target_qq,
                file_path=path,
                name=filename,
            )
        if ok:
            size_kb = max(1, (len(data) + 1023) // 1024)
            await self._reply(
                platform_id=platform_id,
                self_id=self_id,
                target_qq=target_qq,
                text=f"【工作秘书】已通过私聊发送备份文件：{filename}（约 {size_kb} KB）。",
            )
            return
        self.logger.warning("私聊发送备份文件失败：%s", (error or "unknown")[:200])
        await self._reply(
            platform_id=platform_id,
            self_id=self_id,
            target_qq=target_qq,
            text=(
                "【工作秘书】私聊文件发送失败："
                f"{error or '平台不支持或未返回结果'}。"
                "请登录 AstrBot WebUI，在本插件的数据管理页面下载备份。"
            ),
        )
