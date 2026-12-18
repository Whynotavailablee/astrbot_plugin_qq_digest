"""通过 AstrBot 的 aiocqhttp 适配器执行只读 OneBot 11 查询。"""

from __future__ import annotations

import asyncio
from typing import Any

from .db import Database
from .normalize import normalize_polled_file


class ClientNotReady(RuntimeError):
    pass


class OneBotReader:
    def __init__(self, context: Any, db: Database, logger: Any) -> None:
        self.context = context
        self.db = db
        self.logger = logger

    def available_platform_ids(self) -> list[str]:
        result: list[str] = []
        manager = getattr(self.context, "platform_manager", None)
        get_insts = getattr(manager, "get_insts", None)
        if not callable(get_insts):
            return result
        for platform in get_insts() or []:
            try:
                if platform.meta().name == "aiocqhttp":
                    result.append(str(platform.meta().id))
            except Exception:
                continue
        return result

    def _platform(self, platform_id: str) -> Any:
        get_inst = getattr(self.context, "get_platform_inst", None)
        platform = get_inst(platform_id) if callable(get_inst) else None
        if platform is None:
            raise ClientNotReady(f"平台实例不可用: {platform_id}")
        try:
            name = platform.meta().name
        except Exception:
            name = ""
        if name != "aiocqhttp":
            raise ClientNotReady(f"平台不是 aiocqhttp: {platform_id}")
        return platform

    def _client(self, platform_id: str) -> Any:
        platform = self._platform(platform_id)
        get_client = getattr(platform, "get_client", None)
        client = get_client() if callable(get_client) else None
        if client is None:
            raise ClientNotReady("OneBot 客户端不可用")
        return client

    async def call(
        self,
        platform_id: str,
        self_id: str,
        action: str,
        **params: Any,
    ) -> Any:
        client = self._client(platform_id)
        if str(self_id or "").isdigit():
            params["self_id"] = int(self_id)
        result = client.call_action(action, **params)
        if hasattr(result, "__await__"):
            return await result
        return result

    def _self_id_for(self, platform_id: str, group_id: str) -> str:
        state = self.db.get_group_state(platform_id, group_id)
        if state and state.get("self_id"):
            return str(state["self_id"])
        binding = self.db.get_binding()
        if binding and str(binding.get("platform_id")) == str(platform_id):
            return str(binding.get("self_id") or "")
        return ""

    async def poll_group(self, platform_id: str, group_id: str, now: int) -> dict[str, Any]:
        group_id = str(group_id)
        self._client(platform_id)  # 先确认客户端存在，未就绪时直接抛 ClientNotReady
        state = self.db.get_group_state(platform_id, group_id) or {}
        self_id = self._self_id_for(platform_id, group_id)
        group_name = str(state.get("group_name") or "")
        self.db.ensure_group_state(platform_id, group_id, now=now)

        if not group_name:
            try:
                info = await self.call(
                    platform_id,
                    self_id,
                    "get_group_info",
                    group_id=int(group_id),
                )
                if isinstance(info, dict):
                    group_name = str(info.get("group_name") or "")
                    if group_name:
                        self.db.ensure_group_state(
                            platform_id,
                            group_id,
                            group_name=group_name,
                            self_id=self_id,
                            now=now,
                        )
            except Exception:
                # 取群名失败不阻断采集，使用群号兜底。
                pass

        notice_ok: bool | None = None
        notice_error = ""
        try:
            notices = await self.call(
                platform_id,
                self_id,
                "_get_group_notice",
                group_id=group_id,
            )
            if not isinstance(notices, list):
                raise ValueError("公告接口返回不是数组")
            self.db.sync_notice_snapshot(platform_id, group_id, notices, now)
            notice_ok = True
        except Exception as exc:
            notice_ok = False
            notice_error = f"{type(exc).__name__}: {str(exc)[:200]}"
            self.logger.warning(
                "轮询群公告失败 platform=%s group=%s: %s",
                platform_id,
                group_id,
                notice_error,
            )

        file_ok: bool | None = None
        file_error = ""
        new_files = 0
        try:
            root = await self.call(
                platform_id,
                self_id,
                "get_group_root_files",
                group_id=group_id,
            )
            if not isinstance(root, dict):
                raise ValueError("根目录文件接口返回不是对象")
            all_items: list[Any] = list(root.get("files") or [])
            queue: list[tuple[Any, int]] = [
                (folder, 1) for folder in (root.get("folders") or [])
            ]
            seen_folders: set[str] = set()
            while queue:
                folder, depth = queue.pop(0)
                if not isinstance(folder, dict):
                    continue
                folder_id = str(folder.get("folder_id") or "")
                if not folder_id or folder_id in seen_folders:
                    continue
                seen_folders.add(folder_id)
                try:
                    data = await self.call(
                        platform_id,
                        self_id,
                        "get_group_files_by_folder",
                        group_id=group_id,
                        folder_id=folder_id,
                    )
                except Exception as exc:
                    self.logger.warning(
                        "读取文件夹失败 platform=%s group=%s folder=%s: %s",
                        platform_id,
                        group_id,
                        folder_id,
                        type(exc).__name__,
                    )
                    continue
                if isinstance(data, dict):
                    all_items.extend(data.get("files") or [])
                    if depth < 2:
                        queue.extend(
                            (sub, depth + 1)
                            for sub in (data.get("folders") or [])
                            if isinstance(sub, dict)
                        )
                await asyncio.sleep(0.05)

            uploads = [
                normalize_polled_file(
                    platform_id,
                    group_id,
                    group_name,
                    item,
                    now,
                )
                for item in all_items
                if isinstance(item, dict)
            ]
            new_files = self.db.sync_polled_files(platform_id, group_id, uploads, now)
            file_ok = True
        except Exception as exc:
            file_ok = False
            file_error = f"{type(exc).__name__}: {str(exc)[:200]}"
            self.logger.warning(
                "轮询群文件失败 platform=%s group=%s: %s",
                platform_id,
                group_id,
                file_error,
            )

        self.db.set_group_poll_result(
            platform_id,
            group_id,
            now=now,
            notice_ok=notice_ok,
            file_ok=file_ok,
            notice_error=notice_error,
            file_error=file_error,
        )
        return {
            "platform_id": platform_id,
            "group_id": group_id,
            "notice_ok": bool(notice_ok),
            "file_ok": bool(file_ok),
            "new_files": new_files,
            "notice_error": notice_error,
            "file_error": file_error,
        }
