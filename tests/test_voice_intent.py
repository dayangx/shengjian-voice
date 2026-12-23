"""Synthetic F8 drafting and advice requests. No document or model service."""
import json
import unittest
from unittest.mock import Mock, patch

from voice_input import assist, document_voice as voice, feishu as fs


URL = "https://my.feishu.cn/docx/Doc0123456789abcd"
GAP = (URL, "行前准备", "预算待定")
MIXED = ("嗯，几种交通方式的比较吧，比如费用、时间，然后呢还有换乘次数。"
         "然后你写一下，就是第一次去那里的人，他建议我坐哪种车的指南吧。")


class VoiceIntentTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(fs, "_cli", side_effect=AssertionError("Unexpected CLI")))
        doc = fs.Document("Doc0123456789abcd", 1, fs.parse(
            "<title>出行</title><p>行前准备</p><p></p><p>预算待定</p>"))
        self.page = fs.Session(URL, "test-owner", doc)

    def plan(self, spoken, anchor=GAP, selected=""):
        return voice.prepare(voice.Request(URL, anchor, selected, spoken, None), self.page)

    def test_drafted_advice_is_part_of_the_requested_document(self):
        for spoken in (MIXED, "请写一份新手指南，说明你建议我先学哪些动作。",
                       "比较一下几种相机然后你写一下建议我买哪一款的指南",
                       "帮我写一下，如果我是新手的话，建议我先买什么装备的指南。",
                       "帮我起草一份选课指南，里面说清你建议我如何选课？"):
            with self.subTest(spoken=spoken):
                plan = self.plan(spoken)
                self.assertEqual((plan.mode, plan.index), ("insert", 2))
                self.assertEqual(plan.instruction, spoken)
                self.assertEqual(assist._intent(spoken, ""), plan.mode)

    def test_comparison_and_guide_can_be_written_together(self):
        writer = Mock(cloud=False)
        writer._generate.return_value = ("|方式|特点|\n|---|---|\n|地铁|站点固定|\n\n"
                                         "第一次到访且住处靠近车站时，可以优先考虑地铁。")
        plan = self.plan(MIXED)
        edit = plan.edit(plan.generate(writer))
        call = writer._generate.call_args
        self.assertEqual(json.loads(call.args[0])["口述"], MIXED)
        self.assertIn("比较", call.kwargs["system"])
        self.assertFalse(edit.replace)
        self.assertEqual([e.tag for e in fs.parse(edit.xml)], ["table", "p"])
        with self.assertRaisesRegex(fs.DocumentError, "指南正文"):
            plan.edit("|方式|特点|\n|---|---|\n|地铁|站点固定|")
        writer.available = True
        self.assertIn("核对比较数据", assist.generate(writer, MIXED).warning)

    def test_list_of_objects_and_spoken_recommendation_form_one_document(self):
        spoken = ("嗯，帮我写一个列表，就比如几种帐篷的结构、重量、搭建难度，多选一些款式。"
                  "然后呢再帮我稍微整一段，如果我第一次去露营，推荐我选哪种？")
        grid = ("|帐篷|结构|重量|搭建难度|\n|---|---|---|---|\n"
                "|自立帐|支架撑起帐体|依型号而定|可先撑起再定位|\n"
                "|金字塔帐|中柱支撑|依型号而定|需调整风绳张力|")
        body = "第一次露营可以先试自立帐，方便调整位置，搭好后也要固定。"
        writer = Mock(cloud=True)
        writer._generate.return_value = grid + "\n\n" + body
        plan = self.plan(spoken)
        self.assertEqual((plan.mode, plan.index), ("insert", 2))
        edit = plan.edit(plan.generate(writer))
        call = writer._generate.call_args
        self.assertEqual(json.loads(call.args[0])["口述"], spoken)
        for phrase in ("每行一个具体对象", "独立正文", "理由", "不编造"):
            self.assertIn(phrase, call.kwargs["system"])
        self.assertEqual([e.tag for e in fs.parse(edit.xml)], ["table", "p"])
        with self.assertRaisesRegex(fs.DocumentError, "指南正文"):
            plan.edit("# 露营选择\n\n" + grid + "\n\n## 推荐")
        # Keep explicit list requirements even when a table is present.
        for extra in ("另外列出两个要点。", "包含列表和表格。"):
            with self.subTest(extra=extra), self.assertRaisesRegex(fs.DocumentError, "列表"):
                self.plan(spoken + extra).edit(writer._generate.return_value)

    def test_advice_and_negative_requests_remain_read_only(self):
        for spoken in ("建议我新手买哪种相机？", "你建议我写一份什么样的指南？",
                       "请问这份相机列表里有体积、重量和价格，能再推荐一款适合新手的吗？",
                       "你建议我先插入一张表格还是写一段话？", "我想写一篇介绍，你建议我怎么写？",
                       "写一份报告的话，你建议我怎么排版？", "请问你写一份指南时建议我怎么选材料？",
                       "我打算先写一份指南，你建议我从哪个主题开始？",
                       "写一篇指南之前，你建议我做什么准备？", "先写一篇报告还是先整理数据，你建议我怎么做？",
                       "先别写一份指南，只回答你建议我坐什么车。",
                       "帮我写个指南，建议我怎么选，不过先不要写入。",
                       "先不要帮我写一篇指南，建议我选哪一门课？"):
            with self.subTest(spoken=spoken):
                plan = self.plan(spoken)
                self.assertEqual(plan.mode, "answer")
                self.assertIsNone(plan.edit("示例"))
                self.assertEqual(assist._intent(spoken, ""), plan.mode)
                self.assertEqual(assist._intent(spoken, "行前准备"), plan.mode)

    def test_draft_does_not_authorize_an_ambiguous_or_destructive_edit(self):
        for spoken, anchor in ((MIXED, None), (MIXED, (URL, "错误位置", "")),
                               ("删除全文，" + MIXED, GAP), ("在《别处》" + MIXED, GAP)):
            with self.subTest(spoken=spoken, anchor=anchor), self.assertRaises(fs.DocumentError):
                self.plan(spoken, anchor)
        plan = self.plan("请写一份指南，说明你建议我怎么选择，替换成这段。",
                         (URL, "", "预算待定"), "行前准备")
        self.assertEqual(plan.mode, "answer")
        self.assertEqual(self.plan("请写一份指南，说明你建议我怎么选择，精简刚才的内容。").mode, "answer")
