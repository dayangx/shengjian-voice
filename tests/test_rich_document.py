from html import escape
from html.parser import HTMLParser
import re
import unittest

from voice_input import rich_document as doc


SAMPLE = """# 出行指南

优先考虑**少换乘**。
出发前再确认。
## 备选
- 步行
- 公交

| 方式 | 提醒 |
| :- | -: |
| **步行** | < 3 公里 |
| 公交 | A & B |

> [!NOTE]
> 注意天气。

1. 查看预报
2. 安排时间
"""


class DocumentTests(unittest.TestCase):
    def test_combines_blocks_in_order(self):
        html = doc.render(SAMPLE)
        self.assertEqual(html, doc.render(SAMPLE.replace("\n", "\r\n")))
        pos = -1
        for fragment in ("<h1>出行指南</h1>", "<p>优先考虑<strong>少换乘</strong>。<br>出发前再确认。</p>",
                         "<h2>备选</h2>", "<ul><li>步行</li><li>公交</li></ul>",
                         "<table", "<thead>", "<td><strong>步行</strong>", "&lt; 3 公里",
                         "A &amp; B", "</table>", "<blockquote>", "💡 注意天气。", "</blockquote>",
                         "<ol><li>查看预报</li><li>安排时间</li></ol>"):
            pos = html.index(fragment, pos + 1)
        self.assertNotIn("[!NOTE]", html)
        self.assertNotIn("**", html)

    def test_two_tables_notes_and_a_quotation(self):
        table = "行程 | 备注\n--- | ---\n上午 | 集合"
        text = table + "\n> 💡 带水\n> 早点出门\n> [!WARNING] 大风\n\n> 原话\n\n" + table
        html = doc.render(text)
        self.assertEqual(html.count("<table"), 2)
        self.assertEqual(html.count("<blockquote>"), 3)
        self.assertEqual(html.count("background-color"), 2)
        self.assertIn("💡 带水<br>早点出门", html)
        self.assertIn("⚠️ 大风", html)
        self.assertIn("<blockquote>原话</blockquote>", html)

    def test_inert_links_html_images_and_attributes(self):
        attack = '<img src="file:///local"><script>bad</script><!--EndFragment-->'
        source = f"# {attack}\n> **{attack}**\n- ![logo](https://example.invalid/x)\n[link](file:///x)"
        html = doc.render(source)
        parser = HTMLParser()
        tags = []
        parser.handle_starttag = lambda tag, attrs: tags.append(tag)
        parser.feed(html)
        self.assertEqual(tags, ["h1", "blockquote", "strong", "ul", "li", "p"])
        self.assertEqual(html.count(escape(attack)), 2)
        self.assertIn("![logo](https://example.invalid/x)", html)
        self.assertIn("[link](file:///x)", html)
        self.assertEqual(doc.cf_html(source).count(b"<!--EndFragment-->"), 1)

    def test_invalid_table_remains_inert_and_visible_between_paragraphs(self):
        for value in ("=1+2", "**=SUM(A1)**", "__@A__", "`+1+1`", "\u200b=1", "a|b",
                      "<img src=x>", "[link](x)", "x" * 201):
            with self.subTest(value=value[:12]):
                table = f"|项目|备注|\n|-|-|\n|目标|{value}|"
                with self.assertRaises(ValueError):
                    doc.parse_table(table)
                html = doc.render(f"头\n{table}\n尾")
                self.assertEqual(html, "<p>头</p><pre>" + escape(table) + "</pre><p>尾</p>")

    def test_no_reinterpretation_of_code_and_plain_text(self):
        code = "# 保留\n> 💡 示例\n- **粗体**\n|a|b|\n|-|-|\n|x|y|\n<iframe>"
        self.assertEqual(doc.render("```md\n" + code + "\n```"), "<pre>" + escape(code) + "</pre>")
        self.assertIn("```md\n" + escape(code), doc.render("```md\n" + code))
        self.assertEqual(doc.render("甲\n\n乙\n丙"), "<p>甲</p><p>乙<br>丙</p>")
        self.assertEqual(doc.render(""), "")
        self.assertIn('<ol start="3">', doc.render("3. 第三条"))

    def test_quoted_hint_icon_and_thresholds_are_not_duplicated_or_dropped(self):
        html = doc.render("> [!NOTE]\n> 💡 重要目标\n> 30 个名额\n\n>=20\n>10%")
        self.assertEqual(html.count("💡"), 1)
        self.assertIn("💡 重要目标<br>30 个名额", html)
        self.assertIn("&gt;=20<br>&gt;10%", html)
        self.assertIn("&gt; 10%", doc.render("留存率目标\n> 10%"))

    def test_clipboard_utf8_offsets_and_preview_parity(self):
        payload = doc.cf_html(SAMPLE)
        start, end, first, last = map(int, re.findall(rb":(\d{10})\r\n", payload))
        self.assertTrue(payload[start:].startswith(b"<html>"))
        self.assertEqual(end, len(payload))
        self.assertTrue(payload[:first].endswith(b"<!--StartFragment-->"))
        self.assertTrue(payload[last:].startswith(b"<!--EndFragment-->"))
        self.assertEqual(payload[first:last].decode(), doc.render(SAMPLE))
        self.assertNotIn(b"\x00", doc.cf_html("a\x00b"))
