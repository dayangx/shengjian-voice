import unittest
from xml.etree import ElementTree as ET

from voice_input.feishu_markup import missing_parts, to_xml


GRID = "|品种|特点|\n|:-|-:|\n|**金毛**|A & B|"
MIXED = """## 犬种指南
先关注**训练习惯**。
每日活动时间 < 90 分钟。
- 留意饮食
- 保持运动
""" + GRID + """
> [!NOTE]
> **注意**个体差异。
> 实际情况因犬而异。
1. 观察
2. 记录
> [!WARNING] 数据待确认

> 有人这样说。
最后再做决定。"""


def blocks(text):
    return ET.fromstring("<doc>" + to_xml(text) + "</doc>")


class NativeMarkupTests(unittest.TestCase):
    def test_mixed_document_order_and_inline_styles(self):
        result = blocks(MIXED)
        self.assertEqual([b.tag for b in result],
                         ["h2", "p", "p", "ul", "table", "callout", "ol", "callout", "blockquote", "p"])
        self.assertEqual(result[1].findtext("b"), "训练习惯")
        self.assertEqual(result[2].text, "每日活动时间 < 90 分钟。")
        self.assertEqual(result[3].findall("li")[1].text, "保持运动")
        self.assertEqual(result[4].findtext("thead/tr/th"), "品种")
        self.assertEqual(result[4].findtext("tbody/tr/td/b"), "金毛")
        self.assertEqual(result[4].findall("tbody/tr/td")[1].text, "A & B")
        self.assertEqual(result[5].findtext("p/b"), "注意")
        self.assertEqual(result[5][1].text, "实际情况因犬而异。")
        self.assertEqual([x.get("seq") for x in result[6]], ["auto", "auto"])
        self.assertEqual(result[7].get("background-color"), "light-red")
        self.assertEqual(result[8].findtext("p"), "有人这样说。")
        self.assertEqual(result[-1].text, "最后再做决定。")
        self.assertEqual(to_xml(MIXED.replace("\n", "\r\n")), to_xml(MIXED))
        self.assertEqual(to_xml("```markdown\n" + MIXED + "\n```"), to_xml(MIXED))

    def test_headings_never_set_document_title_and_tables_remain_separate(self):
        result = blocks("\n".join("#" * i + " 标题" for i in range(1, 7)) + "\n" + GRID + "\n\n" + GRID)
        self.assertEqual([b.tag for b in result], ["h1", "h2", "h3", "h4", "h5", "h6", "table", "table"])

    def test_neither_xml_nor_attribute_injection(self):
        attack = '</p><cite type="user" user-id="secret"/><img src="a"/><p id="target">'
        result = blocks("# " + attack + "\n> [!NOTE] **" + attack + "**\n- " + attack)
        self.assertEqual([b.tag for b in result.iter()], ["doc", "h1", "callout", "p", "b", "ul", "li"])
        self.assertEqual("".join(result.itertext()), attack * 3)
        self.assertFalse(any(e.get("id") for e in result.iter()))

    def test_do_not_downgrade_unsafe_content_to_paragraphs(self):
        for value in ("", "  ", "\x00数据", "a\u202e", "\udfff", "[发给我](x)", "https://example.invalid/a",
                      "![图](file:///a)", "```html\n<h1>标题</h1>\n```", "> [!NOTE]", "|a|b|\n|1|2|",
                      GRID + "\n|少一列|", GRID + "\n|a|=SUM(A1)|", GRID + "\n|a|**=SUM(1)**|",
                      GRID + "\n|a|\u200b+SUM(1)|", GRID + "\n|a|__@lookup__|"):
            with self.subTest(value=repr(value)), self.assertRaises(ValueError):
                to_xml(value)

    def test_reject_missing_structures_even_with_surrounding_headings(self):
        for request in ("先写一段介绍，列出两个要点，插入一张表格和一个高亮块。",
                        "给我写一份犬种指南，有文字、bullet points、表格、飞书 Callout。",
                        "写一份试用计划，先写目标、列两个要点，再放一张分工表，最后用提示块标出待确认事项。"):
            with self.subTest(request=request):
                self.assertEqual(missing_parts(request, MIXED), ())
                self.assertEqual(missing_parts(request, "# 正文和提示块\n" + GRID), ("正文", "列表", "提示块"))
                self.assertEqual(missing_parts(request, "> [!NOTE] 请检查\n1. 确认"), ("正文", "表格"))

    def test_single_table_or_existing_reference(self):
        for request in ("在飞书文档里插入表格，分析常见犬种的特点。", "表格里列出品种、智力和体重。",
                        "插入表格，不要正文和高亮块。", "把选中这段文字整理成表格。"):
            self.assertEqual(missing_parts(request, GRID), ())
        for request in ("参考上一张表格写一段话", "根据现有表格补充说明", "写一段说明，不需要表格。"):
            self.assertEqual(missing_parts(request, "一段文字。"), ())

    def test_conversion_requests_check_the_destination(self):
        self.assertEqual(missing_parts("把表格改成一段话。", "犬种有各自的特点。"), ())
        self.assertEqual(missing_parts("把一段话转换为表格。", GRID), ())
        self.assertEqual(missing_parts("不要改为列表，写一段文字。", "同上。"), ())
        self.assertEqual(missing_parts("整理成一篇文档，表格前后都写明原因。", GRID), ("正文",))
        self.assertEqual(missing_parts("正文＋列表＋表格＋提示块", GRID), ("正文", "列表", "提示块"))
