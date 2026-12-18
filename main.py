"""AstrBot 插件入口：高优先级事件监听、后台任务与仅本人私聊命令。"""

from __future__ import annotations

from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools

from .qq_digest import PLUGIN_NAME
from .qq_digest.config import load_config
from .qq_digest.db import Database
from .qq_digest.handler import EventHandler
from .qq_digest.llm import AstrBotLLMClient
from .qq_digest.messenger import AstrBotMessenger
from .qq_digest.onebot import OneBotReader
from .qq_digest.service import QQDigestService

# 高于本机其他插件使用的处理器优先级，保证受监控群的事件先被本插件拦截。
EVENT_PRIORITY = 1_000_000_000


def _resolve_data_dir() -> Path:
    """优先使用 AstrBot 的插件数据目录，兼容 4.26 与 4.30 的 API 差异。"""
    try:
        return Path(StarTools.get_data_dir(PLUGIN_NAME))
    except Exception:
        pass
    candidates = []
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        candidates.append(get_astrbot_data_path)
    except Exception:
        pass
    try:
        from astrbot.api.util import get_astrbot_data_path as api_get_data_path

        candidates.append(api_get_data_path)
    except Exception:
        pass
    for getter in candidates:
        try:
            path = Path(getter()) / "plugin_data" / PLUGIN_NAME
            path.mkdir(parents=True, exist_ok=True)
            return path
        except Exception:
            continue
    # 最后保底：AstrBot 桌面版默认数据根目录。
    path = Path.home() / ".astrbot" / "data" / "plugin_data" / PLUGIN_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


class QQDigestPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.context = context
        self.config = config
        self.cfg = load_config(config)
        self.logger = logger
        self.data_dir = _resolve_data_dir()
        self.db = Database(self.data_dir / "qq_digest.sqlite3")
        self.messenger = AstrBotMessenger(
            self.context,
            self.db,
            self.logger,
            self.cfg.target_qq,
        )
        self.reader = OneBotReader(self.context, self.db, self.logger)
        self.llm = AstrBotLLMClient(self.context, self.logger)
        self.service = QQDigestService(
            context=self.context,
            config=self.cfg,
            db=self.db,
            llm=self.llm,
            messenger=self.messenger,
            reader=self.reader,
            logger=self.logger,
        )
        self.handler = EventHandler(
            service=self.service,
            config=self.cfg,
            logger=self.logger,
        )
        self._closed = False
        self.logger.info(
            "QQ 摘要插件已初始化：数据目录=%s，群=%d，目标=%s，provider=%s",
            self.data_dir,
            len(self.cfg.monitored_groups),
            "已配置" if self.cfg.has_target else "未配置",
            self.cfg.provider_id or "未配置",
        )
        for warning in self.cfg.warnings:
            self.logger.warning("QQ 摘要配置提示：%s", warning)

    async def initialize(self) -> None:
        try:
            await self.service.start()
        except Exception as exc:
            self.logger.error("QQ 摘要插件启动失败：%s", type(exc).__name__)
            self.logger.exception("QQ 摘要插件启动异常")

    async def terminate(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self.service.stop()
        except Exception as exc:
            self.logger.error("QQ 摘要插件停止异常：%s", type(exc).__name__)
        try:
            self.db.close()
        except Exception:
            pass

    @filter.event_message_type(filter.EventMessageType.ALL, priority=EVENT_PRIORITY)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP, priority=EVENT_PRIORITY)
    async def on_adapter_event(self, event: AstrMessageEvent) -> None:
        """最高优先级入口：受监控群记录后静默，本人私聊处理命令。"""
        await self.handler.handle(event)
