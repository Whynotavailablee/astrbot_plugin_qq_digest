from __future__ import annotations

import unittest
from datetime import datetime, time, timezone

from qq_digest.config import load_config, parse_monitored_groups
from qq_digest.timeutil import (
    get_zone,
    latest_occurrence,
    next_occurrence,
    normalize_timestamp,
    occurrences_between,
    parse_schedule_times,
)


class ConfigTimeTests(unittest.TestCase):
    def test_parse_monitored_groups_tolerates_delimiters_and_dedupes(self) -> None:
        groups = parse_monitored_groups("123456, 234567\n345678、123456；abc 99999")
        self.assertEqual(groups, ("123456", "234567", "345678", "99999"))

    def test_load_config_ready_and_warnings(self) -> None:
        cfg = load_config(
            {
                "enabled": True,
                "monitored_groups": "123456\n234567",
                "target_qq": "10001",
                "provider_id": "deepseek/deepseek-flash",
            },
        )
        self.assertTrue(cfg.collection_ready)
        self.assertEqual(cfg.monitored_groups, ("123456", "234567"))
        self.assertEqual(cfg.target_qq, "10001")
        self.assertEqual(cfg.schedule_times, (time(9, 0), time(21, 0)))
        self.assertFalse(cfg.warnings)

    def test_load_config_incomplete(self) -> None:
        cfg = load_config({"target_qq": "", "monitored_groups": "123456", "provider_id": ""})
        self.assertFalse(cfg.collection_ready)
        reasons = "；".join(cfg.not_ready_reasons())
        self.assertIn("target_qq", reasons)
        self.assertIn("provider_id", reasons)

    def test_bad_timezone_falls_back(self) -> None:
        cfg = load_config(
            {
                "target_qq": "10001",
                "monitored_groups": "123456",
                "provider_id": "p",
                "timezone": "Not/AZone",
            },
        )
        self.assertEqual(cfg.timezone_name, "Asia/Shanghai")
        self.assertTrue(any("时区" in warning for warning in cfg.warnings))

    def test_parse_schedule_times(self) -> None:
        self.assertEqual(
            parse_schedule_times("21:00、09:00\n09:00, 03:05"),
            [time(3, 5), time(9, 0), time(21, 0)],
        )
        self.assertEqual(
            parse_schedule_times("bad"),
            [time(9, 0), time(21, 0)],
        )

    def test_timestamp_units(self) -> None:
        self.assertEqual(normalize_timestamp(1700000000), 1700000000)
        self.assertEqual(normalize_timestamp(1700000000123), 1700000000)
        self.assertEqual(normalize_timestamp("1700000000123"), 1700000000)
        self.assertEqual(normalize_timestamp(None, fallback=123), 123)

    def test_schedule_cross_day_shanghai(self) -> None:
        tz = get_zone("Asia/Shanghai")
        now = int(datetime(2026, 12, 17, 22, 0, tzinfo=tz).timestamp())
        times = parse_schedule_times("09:00,21:00")
        self.assertEqual(
            latest_occurrence(now, times, tz),
            int(datetime(2026, 12, 17, 21, 0, tzinfo=tz).timestamp()),
        )
        self.assertEqual(
            next_occurrence(now, times, tz),
            int(datetime(2026, 12, 18, 9, 0, tzinfo=tz).timestamp()),
        )

    def test_dst_nonexistent_time_skipped(self) -> None:
        tz = get_zone("America/New_York")
        # 2026-03-08 02:30 在当地夏令时跳变中不存在。
        now = int(datetime(2026, 3, 8, 0, 0, tzinfo=tz).timestamp())
        times = (time(2, 30),)
        next_ts = next_occurrence(now, times, tz)
        expected = int(datetime(2026, 3, 9, 2, 30, tzinfo=tz).timestamp())
        self.assertEqual(next_ts, expected)

    def test_occurrences_between_includes_end_excludes_start(self) -> None:
        tz = timezone.utc
        start = int(datetime(2026, 1, 1, 9, 0, tzinfo=tz).timestamp())
        end = int(datetime(2026, 1, 1, 21, 0, tzinfo=tz).timestamp())
        result = occurrences_between(start, end, (time(9, 0), time(21, 0)), tz)
        self.assertEqual(result, [end])


if __name__ == "__main__":
    unittest.main()
