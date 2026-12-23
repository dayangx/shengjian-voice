import re
import unittest
from unittest.mock import Mock

from voice_input import tables
from voice_input.assist import generate
from voice_input.rewrite import automatic_safe, basic_cleanup


SAMPLE = "|名称|用途|\n|:---|---:|\n|A & B|< 3 米 🏠|\n|风筝|户外|"


class TableTests(unittest.TestCase):
    def setUp(self):
        self.writer = Mock(available=True)
        self.writer._generate.return_value = SAMPLE

    def test_deliverable_takes_precedence_over_analysis_in_subject(self):
        for request in (
            "呃，我希望你给我插入一个表格，然后这个表格呢可以去分析，我想想看啊，哪些活动适合周末。",
            "插一张表，分析几种颜色。",
            "请插入一个关于出行成本的对比表。",
            "能否帮我做一个表格，比较棉和麻？",
            "用表格的形式帮我比较三种材料。",
            "请用表格的方式比较几种花。",
            "添加一个表格，给我列出有哪些选择。",
            "Insert a table comparing outdoor activities.",
        ):
            with self.subTest(request=request):
                result = generate(self.writer, request)
                self.assertEqual(result.kind, "insert")
                self.assertEqual(result.table_rows, tables.parse_table(SAMPLE))
                self.assertEqual(tables.parse_table(result.text), result.table_rows)
                self.assertTrue(self.writer._generate.call_args.kwargs["think"])

    def test_instructions_about_tables_do_not_grant_write_intent(self):
        self.writer._generate.return_value = "可在插入菜单里查找。"
        for request in ("飞书支持插入表格吗？", "插入表格的快捷键是什么？", "请问如何插入一张表？",
                        "如何让你帮我插入一个表格？", "为什么要给我插入一个表格？", "教我插入表格。",
                        "插入表格后怎么调整列宽？", "怎么在 Markdown 文档里插入表格？",
                        "只回答，不要插入表格。", "不用制作表格，只说结果。", "分析一下这个表格。"):
            with self.subTest(request=request):
                result = generate(self.writer, request)
                self.assertEqual(result.kind, "answer")
                self.assertNotIn("只输出 Markdown 表格", self.writer._generate.call_args.kwargs["system"])
                self.assertFalse(result.table_rows)
        for request in ("帮我写一份表扬信。", "不要表格，帮我写一段总结。", "帮我写一个教程，内容是如何插入表格。"):
            with self.subTest(request=request):
                result = generate(self.writer, request)
                self.assertEqual(result.kind, "insert")
                self.assertTrue(result.markdown)
                self.assertNotIn("只输出 Markdown 表格", self.writer._generate.call_args.kwargs["system"])
        self.assertFalse(generate(self.writer, "只回答。", "请插入一张表格。").table_rows)

    def test_explicit_source_and_text(self):
        md = generate(self.writer, "生成一个 Markdown 表格。")
        self.assertTrue(md.markdown)
        self.assertIn("| --- |", md.text)
        self.assertFalse(md.table_rows)
        plain = generate(self.writer, "用纯文本输出一张表格。")
        self.assertFalse(plain.markdown)
        self.assertFalse(plain.table_rows)
        self.assertIn("名称\t用途", plain.text)

    def test_bad_result_retries_only_once_and_cannot_be_pasted(self):
        self.writer._generate.side_effect = ["无法生成表格。", SAMPLE]
        self.assertTrue(generate(self.writer, "帮我插入表格。").table_rows)
        self.writer._generate.side_effect = None
        self.writer._generate.return_value = "|a|b|\n|---|---|\n|x|y|z|"
        with self.assertRaisesRegex(ValueError, "两次制表"):
            generate(self.writer, "帮我做一张表。")
        self.assertEqual(self.writer._generate.call_count, 4)

    def test_rejects_unsupported_or_unsafe_cells(self):
        for s in ("=sum(A1)", "@run", "+1+2", "-1+2", "<img src=x>", "[link](file)", "a\tb", "字"*201):
            with self.subTest(cell=s[:15]), self.assertRaises(ValueError):
                tables.parse_table(SAMPLE.replace("户外", s))
        for s in ("篇头\n"+SAMPLE, SAMPLE+"\n尾注", SAMPLE+"\n| | |", SAMPLE.replace("---:", "abc"),
                  SAMPLE+"\n|多|行|"*20, "|a|b|\n|---|---|", "|a|\n|---|\n|b|"):
            with self.assertRaises(ValueError):
                tables.parse_table(s)

    def test_cf_html_offsets_are_bytes_and_html_is_escaped(self):
        rows = tables.parse_table(SAMPLE)
        data = tables.cf_html(rows)
        start, end, first, last = map(int, re.findall(rb":(\d{10})\r\n", data))
        self.assertEqual(end, len(data))
        self.assertTrue(data[start:].startswith(b"<html>"))
        self.assertTrue(data[:first].endswith(b"<!--StartFragment-->"))
        self.assertTrue(data[last:].startswith(b"<!--EndFragment-->"))
        self.assertEqual(data[first:last].decode(), tables.html_table(rows))
        self.assertIn(b"&amp;", data)
        self.assertIn(b"&lt; 3", data)
        self.assertEqual(tables.tsv(rows), "名称\t用途\r\nA & B\t< 3 米 🏠\r\n风筝\t户外")

    def test_dictation_keeps_a_spoken_command_as_text(self):
        request = "帮我插入一张表格，分析两款产品。"
        self.assertEqual(basic_cleanup(request), request)
        phrase = "他被被被子盖住了。把把把手拧紧。"
        self.assertEqual(basic_cleanup(phrase), "他被被子盖住了。把把手拧紧。")
        passage = "今天起得早。然后呢，我去散步。然后呢，其实这很放松。然后呢，现在该回去了。然后呢？"
        result = basic_cleanup(passage)
        self.assertEqual(result, "今天起得早。我去散步。其实这很放松。现在该回去了。然后呢？")
        self.assertTrue(automatic_safe(passage, result))
