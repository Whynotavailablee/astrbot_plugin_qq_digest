"""时间、时区与调度时间解析工具。"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_SCHEDULE = "09:00,21:00"
DEFAULT_TIMEZONE = "Asia/Shanghai"

# 少数常见时区的固定偏移回退，用于运行环境没有 tzdata 时的保底。
_FIXED_OFFSETS = {
    "Asia/Shanghai": 8,
    "Asia/Chongqing": 8,
    "Asia/Urumqi": 6,
    "UTC": 0,
    "Etc/UTC": 0,
}


def now_epoch() -> int:
    return int(datetime.now(timezone.utc).timestamp())


def normalize_timestamp(value: object, fallback: int | None = None) -> int:
    """把秒/毫秒/字符串时间统一成 epoch 秒整数。"""
    ts: float | None = None
    if isinstance(value, bool):
        ts = None
    elif isinstance(value, (int, float)):
        ts = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if text:
            try:
                ts = float(text)
            except ValueError:
                ts = None
    if ts is None or ts <= 0:
        if fallback is not None:
            return int(fallback)
        return now_epoch()
    # QQ/LLBot 通常会给出 13 位毫秒时间。大于 10^11 的数值按毫秒处理。
    if ts > 100_000_000_000:
        ts /= 1000.0
    elif ts > 10_000_000_000:
        ts /= 1000.0
    if ts < 0:
        ts = 0
    return int(ts)


def get_zone(name: str | None) -> tzinfo:
    """取得时区；无 tzdata 时对常见时区做固定偏移回退。"""
    zone_name = (name or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError):
        if zone_name in _FIXED_OFFSETS:
            return timezone(timedelta(hours=_FIXED_OFFSETS[zone_name]), zone_name)
        raise ValueError(f"无法识别的时区: {zone_name}") from None


def _split_tokens(text: str | None) -> list[str]:
    if not text:
        return []
    return [x for x in re.split(r"[\s,，、;；]+", str(text).strip()) if x]


def parse_schedule_times(text: str | None) -> list[time]:
    """解析 HH:MM 列表；容忍换行、逗号、中文顿号。返回去重排序后的 time。"""
    result: dict[tuple[int, int], time] = {}
    for token in _split_tokens(text):
        match = re.fullmatch(r"(\d{1,2})[:：](\d{2})", token)
        if not match:
            continue
        hour, minute = int(match.group(1)), int(match.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            result[(hour, minute)] = time(hour, minute)
    if not result:
        for token in _split_tokens(DEFAULT_SCHEDULE):
            hour, minute = (int(x) for x in token.split(":"))
            result[(hour, minute)] = time(hour, minute)
    return [result[key] for key in sorted(result)]


def format_localtime(ts: int | float, tz: tzinfo, fmt: str = "%m-%d %H:%M") -> str:
    return datetime.fromtimestamp(int(ts), tz).strftime(fmt)


def _occurrence_on(day: date, at: time, tz: tzinfo) -> int | None:
    """返回某一天某个本地时间的 epoch 秒；不存在的本地时间（夏令时跳变）返回 None。"""
    naive = datetime(day.year, day.month, day.day, at.hour, at.minute, tzinfo=None)
    candidate = naive.replace(tzinfo=tz)
    ts = int(candidate.timestamp())
    # 对不存在的夏季跳变时间，往返转换会得到另一个本地时间，此时跳过该天该时刻。
    roundtrip = datetime.fromtimestamp(ts, tz).replace(tzinfo=None)
    if roundtrip != naive:
        return None
    return ts


def local_date_of(ts: int | float, tz: tzinfo) -> date:
    return datetime.fromtimestamp(int(ts), tz).date()


def latest_occurrence(now_ts: int, times: Iterable[time], tz: tzinfo) -> int | None:
    """不晚于 now_ts 的最近一个计划时刻。"""
    now_ts = int(now_ts)
    today = local_date_of(now_ts, tz)
    found: list[int] = []
    for offset in range(0, 3):
        day = today - timedelta(days=offset)
        for at in times:
            ts = _occurrence_on(day, at, tz)
            if ts is not None and ts <= now_ts:
                found.append(ts)
    return max(found) if found else None


def next_occurrence(now_ts: int, times: Iterable[time], tz: tzinfo) -> int | None:
    """严格晚于 now_ts 的下一个计划时刻。"""
    now_ts = int(now_ts)
    today = local_date_of(now_ts, tz)
    found: list[int] = []
    for offset in range(0, 3):
        day = today + timedelta(days=offset)
        for at in times:
            ts = _occurrence_on(day, at, tz)
            if ts is not None and ts > now_ts:
                found.append(ts)
    return min(found) if found else None


def occurrences_between(
    start_ts: int,
    end_ts: int,
    times: Iterable[time],
    tz: tzinfo,
) -> list[int]:
    """(start_ts, end_ts] 之间的所有计划时刻（含边界 end）。"""
    start_ts, end_ts = int(start_ts), int(end_ts)
    if end_ts <= start_ts:
        return []
    times = list(times)
    days = 0
    d0 = local_date_of(start_ts, tz)
    d1 = local_date_of(end_ts, tz)
    result: list[int] = []
    day = d0
    while day <= d1 and days <= 3670:
        for at in times:
            ts = _occurrence_on(day, at, tz)
            if ts is not None and start_ts < ts <= end_ts:
                result.append(ts)
        day = day + timedelta(days=1)
        days += 1
    return sorted(set(result))
