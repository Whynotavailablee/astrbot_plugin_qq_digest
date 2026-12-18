"""通过 AstrBot 上下文调用已配置的模型提供商。"""

from __future__ import annotations

import asyncio
from typing import Any


class AstrBotLLMClient:
    def __init__(self, context: Any, logger: Any, timeout_seconds: float = 180.0) -> None:
        self.context = context
        self.logger = logger
        self.timeout_seconds = timeout_seconds

    async def generate(
        self,
        *,
        provider_id: str,
        prompt: str,
        system_prompt: str = "",
    ) -> str:
        if not provider_id:
            raise ValueError("未配置模型提供商")
        call = self.context.llm_generate(
            chat_provider_id=provider_id,
            prompt=prompt,
            system_prompt=system_prompt,
        )
        response = await asyncio.wait_for(call, timeout=self.timeout_seconds)
        text = getattr(response, "completion_text", None)
        if not isinstance(text, str):
            text = getattr(response, "text", None)
        if not isinstance(text, str):
            raise RuntimeError("模型未返回文本")
        return text
