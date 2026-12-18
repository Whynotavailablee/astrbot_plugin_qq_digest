"""插件配置解析与校验。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import time, tzinfo
from pathlib import Path
from typing import Any, Mapping

from .timeutil import (
    DEFAULT_SCHEDULE,
    DEFAULT_TIMEZONE,
    get_zone,
    parse_schedule_times,
)

_GROUP_SPLIT_RE = re.compile(r"[\s,，、;；]+")
_QQ_RE = re.compile(r"^\d{5,15}$")


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "on", "是", "开", "启用"}:
            return True
        if text in {"0", "false", "no", "off", "否", "关", "禁用"}:
            return False
    return default


def _as_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, number))


def parse_monitored_groups(value: Any) -> tuple[str, ...]:
    """容忍换行/逗号/中文顿号/分号/空白，去重并保留出现顺序。"""
    if isinstance(value, (list, tuple, set)):
        raw = " ".join(str(x) for x in value)
    else:
        raw = "" if value is None else str(value)
    seen: set[str] = set()
    result: list[str] = []
    for token in _GROUP_SPLIT_RE.split(raw.strip()):
        token = token.strip()
        if not token or not token.isdigit():
            continue
        if token in seen:
            continue
        seen.add(token)
        result.append(token)
    return tuple(result)


@dataclass(frozen=True)
class PluginConfig:
    enabled: bool = True
    monitored_groups: tuple[str, ...] = ()
    target_qq: str = ""
    schedule_text: str = DEFAULT_SCHEDULE
    schedule_times: tuple[time, ...] = ()
    timezone_name: str = DEFAULT_TIMEZONE
    timezone: tzinfo = field(default_factory=lambda: get_zone(DEFAULT_TIMEZONE))
    catch_up: bool = True
    poll_interval_minutes: int = 5
    provider_id: str = ""
    max_message_chars: int = 2000
    max_batch_chars: int = 12000
    max_part_chars: int = 1800
    retention_days: int = 30
    notify_when_empty: bool = True
    storage_dir: str = ""
    store_original_at_all: bool = True
    store_original_notice: bool = True
    store_original_file: bool = True
    store_original_important: bool = True
    original_retention_days: int = 90
    storage_ready: bool = True
    warnings: tuple[str, ...] = ()

    @property
    def has_target(self) -> bool:
        return bool(_QQ_RE.fullmatch(self.target_qq or ""))

    @property
    def has_groups(self) -> bool:
        return bool(self.monitored_groups)

    @property
    def has_provider(self) -> bool:
        return bool(self.provider_id)

    @property
    def collection_ready(self) -> bool:
        """是否具备开始采集、轮询和定时摘要的全部必要条件。"""
        return (
            self.enabled
            and self.has_target
            and self.has_groups
            and self.has_provider
            and bool(self.schedule_times)
            and self.storage_ready
        )

    @property
    def management_ready(self) -> bool:
        """是否具备响应仅本人私聊命令的条件（不要求 enabled）。"""
        return self.has_target and bool(self.schedule_times)

    @property
    def originals_enabled(self) -> bool:
        return bool(
            self.store_original_at_all
            or self.store_original_notice
            or self.store_original_file
            or self.store_original_important
        )

    def not_ready_reasons(self) -> list[str]:
        reasons: list[str] = []
        if not self.enabled:
            reasons.append("插件配置 enabled=false")
        if not self.has_target:
            reasons.append("target_qq 未填写或格式不正确")
        if not self.has_groups:
            reasons.append("monitored_groups 未填写有效群号")
        if not self.has_provider:
            reasons.append("provider_id 未选择可用模型提供商")
        if not self.schedule_times:
            reasons.append("schedule_times 为空或格式不正确")
        if not self.storage_ready:
            reasons.append("存储目录不可用")
        return reasons


def load_config(source: Mapping[str, Any] | None) -> PluginConfig:
    data = source if isinstance(source, Mapping) else {}
    warnings: list[str] = []

    enabled = _as_bool(data.get("enabled", True), True)

    groups = parse_monitored_groups(data.get("monitored_groups", ""))
    raw_groups = data.get("monitored_groups", "")
    if raw_groups and isinstance(raw_groups, str):
        invalid = [
            token
            for token in _GROUP_SPLIT_RE.split(raw_groups.strip())
            if token and not token.isdigit()
        ]
        if invalid:
            warnings.append(f"ignored invalid group tokens: {', '.join(invalid[:5])}")

    target_raw = str(data.get("target_qq", "") or "").strip()
    target_qq = target_raw if _QQ_RE.fullmatch(target_raw) else ""
    if target_raw and not target_qq:
        warnings.append("target_qq 不是有效的 QQ 号码，已视为未配置")

    schedule_text = str(data.get("schedule_times", DEFAULT_SCHEDULE) or "").strip()
    schedule_times = parse_schedule_times(schedule_text)
    if not schedule_times:
        warnings.append("schedule_times 无效，已回退到默认 09:00,21:00")
        schedule_text = DEFAULT_SCHEDULE
        schedule_times = parse_schedule_times(DEFAULT_SCHEDULE)

    timezone_name = str(data.get("timezone", DEFAULT_TIMEZONE) or "").strip() or DEFAULT_TIMEZONE
    try:
        tz = get_zone(timezone_name)
    except ValueError:
        warnings.append(f"无法识别时区 {timezone_name}，已回退到 {DEFAULT_TIMEZONE}")
        timezone_name = DEFAULT_TIMEZONE
        tz = get_zone(DEFAULT_TIMEZONE)

    poll_minutes = _as_int(data.get("poll_interval_minutes", 5), 5, 1, 1440)
    max_message_chars = _as_int(data.get("max_message_chars", 2000), 2000, 100, 50000)
    max_batch_chars = _as_int(data.get("max_batch_chars", 12000), 12000, 2000, 100000)
    # 批次上限必须能容纳至少一条消息上限和提示词余量，避免配置互相打架。
    if max_batch_chars < max_message_chars + 1000:
        max_batch_chars = max_message_chars + 1000
    max_part_chars = _as_int(data.get("max_part_chars", 1800), 1800, 200, 10000)
    retention_days = _as_int(data.get("retention_days", 30), 30, 1, 3650)
    original_retention_days = _as_int(
        data.get("original_retention_days", 90), 90, 1, 3650,
    )
    storage_dir = str(data.get("storage_dir", "") or "").strip()
    if storage_dir and not Path(storage_dir).expanduser().is_absolute():
        warnings.append("storage_dir 不是绝对路径，将相对插件数据目录解析")

    return PluginConfig(
        enabled=enabled,
        monitored_groups=groups,
        target_qq=target_qq,
        schedule_text=schedule_text,
        schedule_times=tuple(schedule_times),
        timezone_name=timezone_name,
        timezone=tz,
        catch_up=_as_bool(data.get("catch_up", True), True),
        poll_interval_minutes=poll_minutes,
        provider_id=str(data.get("provider_id", "") or "").strip(),
        max_message_chars=max_message_chars,
        max_batch_chars=max_batch_chars,
        max_part_chars=max_part_chars,
        retention_days=retention_days,
        notify_when_empty=_as_bool(data.get("notify_when_empty", True), True),
        storage_dir=storage_dir,
        store_original_at_all=_as_bool(data.get("store_original_at_all", True), True),
        store_original_notice=_as_bool(data.get("store_original_notice", True), True),
        store_original_file=_as_bool(data.get("store_original_file", True), True),
        store_original_important=_as_bool(
            data.get("store_original_important", True), True,
        ),
        original_retention_days=original_retention_days,
        warnings=tuple(warnings),
    )
