from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any


class FakeEvent:
    def __init__(
        self,
        *,
        raw: dict[str, Any] | None = None,
        platform_name: str = "aiocqhttp",
        platform_id: str = "platform-1",
        private: bool = False,
        group_id: str = "",
        sender_id: str = "",
        self_id: str = "",
        message_str: str = "",
        message_id: str = "",
        components: list[Any] | None = None,
        group_name: str = "",
    ) -> None:
        self.raw = raw if raw is not None else {}
        self.platform_name = platform_name
        self.platform_id = platform_id
        self.private = private
        self.group_id = str(group_id)
        self.sender_id = str(sender_id)
        self.self_id = str(self_id)
        self.message_str = message_str
        self.components = components or []
        self.group_name = group_name
        self.stopped = False
        self.message_obj = SimpleNamespace(
            raw_message=self.raw,
            message=self.components,
            group=SimpleNamespace(group_name=group_name),
            self_id=self.self_id,
            message_id=message_id,
            timestamp=0,
        )
        self.unified_msg_origin = (
            f"{platform_id}:{'FriendMessage' if private else 'GroupMessage'}:"
            f"{self.sender_id if private else self.group_id}"
        )

    def get_platform_name(self) -> str:
        return self.platform_name

    def get_platform_id(self) -> str:
        return self.platform_id

    def is_private_chat(self) -> bool:
        return self.private

    def get_group_id(self) -> str:
        return self.group_id

    def get_sender_id(self) -> str:
        return self.sender_id

    def get_self_id(self) -> str:
        return self.self_id

    def get_message_str(self) -> str:
        return self.message_str

    def stop_event(self) -> None:
        self.stopped = True


class FakePlatformMeta:
    def __init__(self, name: str, id: str) -> None:
        self.name = name
        self.id = id


class FakePlatform:
    def __init__(self, name: str, id: str, client: Any = None) -> None:
        self._meta = FakePlatformMeta(name, id)
        self._client = client

    def meta(self) -> FakePlatformMeta:
        return self._meta

    def get_client(self) -> Any:
        return self._client


class FakePlatformManager:
    def __init__(self, platforms: list[Any] | None = None) -> None:
        self.platforms = platforms or []

    def get_insts(self) -> list[Any]:
        return list(self.platforms)


class FakeContext:
    def __init__(self, platforms: list[Any] | None = None) -> None:
        self.platforms = platforms or []
        self.platform_manager = FakePlatformManager(self.platforms)

    def get_platform_inst(self, platform_id: str) -> Any:
        for platform in self.platforms:
            if platform.meta().id == platform_id:
                return platform
        return None


class FakeOneBotClient:
    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.responses = responses or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_actions: set[str] = set()
        self.fail_send_calls: set[int] = set()
        self.send_count = 0
        self._message_id = 1000

    async def call_action(self, action: str, **params: Any) -> Any:
        self.calls.append((action, params))
        if action in self.fail_actions:
            raise RuntimeError(f"forced failure: {action}")
        if action == "send_private_msg":
            self.send_count += 1
            if self.send_count in self.fail_send_calls:
                raise RuntimeError("forced send failure")
            self._message_id += 1
            return {"message_id": self._message_id}
        response = self.responses.get(action)
        if callable(response):
            return response(params)
        return response


class RecordingMessenger:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.fail_calls: set[int] = set()
        self.success = True
        self.replies: list[dict[str, Any]] = []

    async def send_to_bound_target(self, text: str):
        self.calls.append(text)
        if len(self.calls) in self.fail_calls or not self.success:
            return False, None, "forced failure"
        return True, {"message_id": len(self.calls)}, None

    async def send_private_reply(self, *, platform_id, self_id, target_qq, text):
        self.replies.append(
            {
                "platform_id": platform_id,
                "self_id": self_id,
                "target_qq": target_qq,
                "text": text,
            },
        )
        return True, {"message_id": len(self.replies)}, None


class FakeLLM:
    def __init__(self, responder) -> None:
        self.responder = responder
        self.calls: list[dict[str, str]] = []

    async def generate(self, *, provider_id: str, prompt: str, system_prompt: str = "") -> str:
        self.calls.append(
            {"provider_id": provider_id, "prompt": prompt, "system_prompt": system_prompt},
        )
        return self.responder(prompt, system_prompt)


class SequenceLLM:
    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, str]] = []

    async def generate(self, *, provider_id: str, prompt: str, system_prompt: str = "") -> str:
        self.calls.append(
            {"provider_id": provider_id, "prompt": prompt, "system_prompt": system_prompt},
        )
        if not self.responses:
            raise AssertionError("SequenceLLM 没有更多响应")
        return self.responses.pop(0)


def ids_in(text: str) -> list[str]:
    seen: list[str] = []
    for match in re.findall(r"\[(M\d+|A\d+|F\d+)\]", text):
        if match not in seen:
            seen.append(match)
    # 最终合并/候选 JSON 中的 "source_ids":["M1","A2"] 也视为输入来源。
    for array in re.findall(r'"source_ids"\s*:\s*\[([^\]]*)\]', text):
        for match in re.findall(r'"(M\d+|A\d+|F\d+)"', array):
            if match not in seen:
                seen.append(match)
    return seen


def echo_ids_json(prompt: str, system_prompt: str, *, omit: set[str] | None = None) -> str:
    """假模型：引用提示词中出现的所有来源 ID；可指定遗漏。"""
    omit = omit or set()
    items = []
    for source_id in ids_in(prompt):
        if source_id in omit:
            continue
        items.append(
            {
                "kind": "important",
                "group": "测试群",
                "time": "01-01 00:00",
                "title": f"要点 {source_id}",
                "summary": f"来自 {source_id} 的摘要",
                "source_ids": [source_id],
                "owner": "",
                "deadline": "",
            },
        )
    if "强制保留清单" in prompt or "最终摘要" in prompt:
        return json.dumps(
            {"overview": "测试概览", "items": items},
            ensure_ascii=False,
        )
    return json.dumps({"items": items}, ensure_ascii=False)
