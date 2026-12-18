from __future__ import annotations

import json
import unittest

from qq_digest.digest import DigestGenerator
from qq_digest.render import render_digest, split_output_parts
from qq_digest.sources import SourceItem
from qq_digest.timeutil import get_zone
from tests.helpers import FakeLLM, SequenceLLM, echo_ids_json, ids_in


def make_source(
    source_id: str,
    *,
    source_type: str = "message",
    priority_base: int | None = None,
    mandatory: bool = False,
    event_time: int = 100,
    group_id: str = "123456",
    group_name: str = "测试群",
    text: str = "内容",
    sender: str = "甲",
    at_all: bool = False,
    file_metas: list[dict] | None = None,
    file_meta: dict | None = None,
    notice_action: str = "published",
) -> SourceItem:
    return SourceItem(
        source_id=source_id,
        source_type=source_type,
        row_id=int(source_id[1:]) if source_id[1:].isdigit() else 1,
        priority_base=priority_base,
        mandatory=mandatory,
        event_time=event_time,
        display_time=event_time,
        group_id=group_id,
        group_name=group_name,
        text=text,
        sender=sender,
        sender_id="111",
        at_all=at_all,
        image_count=0,
        file_metas=file_metas or [],
        notice_action=notice_action,
        notice_publish_time=event_time if source_type == "notice" else 0,
        file_meta=file_meta,
    )


def standard_sources() -> list[SourceItem]:
    return [
        make_source("M1", priority_base=0, mandatory=True, event_time=100, at_all=True, text="全体注意"),
        make_source("M2", priority_base=2, mandatory=True, event_time=300, file_metas=[{"file": "doc.pdf", "file_size": "1000"}], text="文件说明"),
        make_source("M3", priority_base=None, mandatory=False, event_time=150, text="普通消息一"),
        make_source("A1", source_type="notice", priority_base=1, mandatory=True, event_time=200, text="公告正文"),
        make_source("M4", priority_base=None, mandatory=False, event_time=250, text="普通消息二"),
    ]


class DigestTests(unittest.IsolatedAsyncioTestCase):
    def make_generator(self, llm, *, max_batch=12000, max_part=1800, max_msg=2000):
        return DigestGenerator(
            llm=llm,
            logger=_Logger(),
            tz=get_zone("Asia/Shanghai"),
            provider_id="deepseek/deepseek-flash",
            max_message_chars=max_msg,
            max_batch_chars=max_batch,
            max_part_chars=max_part,
        )

    async def test_mandatory_coverage_and_program_order(self) -> None:
        sources = standard_sources()
        llm = FakeLLM(lambda prompt, system: echo_ids_json(prompt, system, omit={"M1", "A1", "M2"}))
        generator = self.make_generator(llm)
        result = await generator.generate(sources, 0, 1000)
        self.assertEqual(len(llm.calls), 1)
        self.assertEqual(llm.calls[0]["provider_id"], "deepseek/deepseek-flash")
        forced_ids = {source.source_id for source in sources if source.mandatory}
        covered = {sid for item in result.items for sid in item.source_ids}
        self.assertTrue(forced_ids <= covered)
        self.assertEqual(result.stats["at_all"], 1)
        self.assertEqual(result.stats["notices"], 1)
        self.assertEqual(result.stats["files"], 1)
        priorities = [item.priority for item in result.items]
        self.assertEqual(priorities, sorted(priorities))
        self.assertEqual(priorities[:3], [0, 1, 2])
        text = result.text
        self.assertLess(text.index("[@全体成员]"), text.index("[群公告"))
        self.assertLess(text.index("[群公告"), text.index("[群文件]"))
        self.assertIn("地点：未明确", text)
        self.assertIn("详情：/工作秘书 详情", text)

    async def test_invalid_or_missing_source_ids_are_dropped_and_fallback(self) -> None:
        sources = standard_sources()

        def responder(prompt, system):
            return json.dumps(
                {
                    "overview": "x",
                    "items": [
                        {"kind": "important", "title": "无来源", "summary": "a", "source_ids": []},
                        {"kind": "important", "title": "错来源", "summary": "b", "source_ids": ["M999"]},
                    ],
                },
                ensure_ascii=False,
            )

        generator = self.make_generator(FakeLLM(responder))
        result = await generator.generate(sources, 0, 1000)
        covered = {sid for item in result.items for sid in item.source_ids}
        self.assertEqual(covered, {source.source_id for source in sources})

    async def test_json_code_fence_is_accepted(self) -> None:
        sources = standard_sources()
        payload = {
            "overview": "围栏概览",
            "items": [
                {
                    "kind": "important",
                    "title": "要点",
                    "summary": "摘要",
                    "source_ids": [source.source_id for source in sources],
                    "owner": "",
                    "deadline": "",
                },
            ],
        }
        response = "```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"
        generator = self.make_generator(SequenceLLM([response]))
        result = await generator.generate(sources, 0, 1000)
        self.assertEqual(result.overview, "围栏概览")
        covered = {sid for item in result.items for sid in item.source_ids}
        self.assertEqual(covered, {source.source_id for source in sources})

    async def test_invalid_json_retried_once_then_deterministic_fallback(self) -> None:
        sources = standard_sources()
        llm = SequenceLLM(["不是 JSON", "仍然不是 JSON"])
        generator = self.make_generator(llm)
        result = await generator.generate(sources, 0, 1000)
        self.assertEqual(len(llm.calls), 2)
        covered = {sid for item in result.items for sid in item.source_ids}
        self.assertEqual(covered, {source.source_id for source in sources})
        self.assertIn("[@全体成员]", result.text)

    async def test_batches_cover_every_source_and_final_merge_runs(self) -> None:
        sources = []
        for index in range(1, 13):
            sources.append(
                make_source(
                    f"M{index}",
                    priority_base=0 if index == 1 else None,
                    mandatory=index == 1,
                    event_time=100 + index,
                    at_all=index == 1,
                    text=("长消息内容" * 80) + f" 编号{index}",
                ),
            )
        llm = FakeLLM(lambda prompt, system: echo_ids_json(prompt, system))
        generator = self.make_generator(llm, max_batch=2500, max_msg=300)
        result = await generator.generate(sources, 0, 2000)
        batch_prompts = [
            call["prompt"]
            for call in llm.calls
            if "强制保留清单" not in call["prompt"] and "最终摘要" not in call["prompt"]
        ]
        self.assertGreaterEqual(len(batch_prompts), 2)
        for source in sources:
            self.assertTrue(
                any(source.source_id in ids_in(prompt) for prompt in batch_prompts),
                f"{source.source_id} 没有进入任何批次",
            )
        self.assertTrue(any("强制保留清单" in call["prompt"] for call in llm.calls))
        covered = {sid for item in result.items for sid in item.source_ids}
        self.assertEqual(covered, {source.source_id for source in sources})

    async def test_output_chunking_and_empty_digest(self) -> None:
        sources = [make_source(f"M{i}", text="很长的内容" * 80, event_time=100 + i, priority_base=None) for i in range(1, 8)]
        generator = self.make_generator(
            FakeLLM(lambda prompt, system: echo_ids_json(prompt, system)),
            max_batch=20000,
            max_part=260,
        )
        result = await generator.generate(sources, 0, 2000)
        self.assertGreater(len(result.parts), 1)
        for part in result.parts:
            self.assertLessEqual(len(part), 260)
            self.assertTrue(part.strip())
        self.assertIn("【1/", result.parts[0])

        empty_llm = SequenceLLM([])
        empty = await self.make_generator(empty_llm).generate([], 0, 1000)
        self.assertEqual(empty.source_count, 0)
        self.assertEqual(len(empty_llm.calls), 0)
        self.assertIn("本时段无新增", empty.text)

    def test_split_output_parts_round_trip_tail(self) -> None:
        text = "段落一\n\n" + ("内容" * 1000) + "\n\nEND_MARK"
        parts = split_output_parts(text, 500)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(part) <= 500 for part in parts))
        self.assertTrue(parts[-1].rstrip().endswith("END_MARK"))

    def test_render_plain_text_sections(self) -> None:
        sources = standard_sources()
        text = render_digest(
            items=[],
            stats={"groups": 1, "messages": 2, "at_all": 0, "notices": 0, "files": 0},
            overview="",
            window_start=0,
            window_end=100,
            tz=get_zone("Asia/Shanghai"),
            empty=True,
        )
        self.assertIn("【QQ群摘要】", text)
        self.assertIn("时段：", text)
        self.assertIn("本时段无新增", text)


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


if __name__ == "__main__":
    unittest.main()
