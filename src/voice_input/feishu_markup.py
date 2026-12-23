"""Convert F8's restricted Markdown into inert Feishu Docx blocks.

Only our renderer can produce tags. Neither model output nor a fetched document
can supply IDs, attributes, resource references or operation instructions here.
"""
from __future__ import annotations

import re
from xml.etree import ElementTree as ET

from . import rich_document


_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff\u202a-\u202e\u2066-\u2069]")
_LINK = re.compile(r"://|www\.|mailto:|file:|javascript:|data:\w+/|\]\s*\(", re.I)
_ALLOWED = frozenset("p h1 h2 h3 h4 h5 h6 ul ol li table thead tbody tr th td "
                     "blockquote br strong code".split())
_WRAPPER = re.compile(r"```(?:markdown|md)?[ \t]*\n(.*?)\n```", re.I | re.S)


def _paragraphs(element: ET.Element) -> list[ET.Element]:
    """Turn soft line breaks into individually addressable native paragraphs."""
    current = ET.Element("p")
    current.text = element.text
    out = [current]
    for span in element:
        if span.tag == "br":
            current = ET.Element("p")
            current.text = span.tail
            out.append(current)
        else:
            current.append(span)
    return out


def _quote(block: ET.Element) -> ET.Element:
    # The renderer wraps ONLY a note's contents in <p> and supplies an icon.
    note = block.find("p")
    if note is None:
        result = ET.Element("blockquote")
        result.extend(_paragraphs(block))
    else:
        icon = re.match(r"^(💡|📌|⚠|ℹ|🔔|✅)\ufe0f?\s*", note.text or "")
        warning = bool(icon and icon[1] == "⚠")
        if icon:
            note.text = note.text[icon.end():]
        result = ET.Element("callout", emoji="❗" if warning else "💡",
                            attrib={"background-color": "light-red" if warning else "light-yellow"})
        result.extend(_paragraphs(note))
    if not "".join(result.itertext()).strip():
        raise ValueError("引用或提示块缺少内容。")
    return result


def _blocks(text: str) -> list[ET.Element]:
    if not isinstance(text, str) or not text.strip() or _CONTROL.search(text):
        raise ValueError("生成内容为空或含有特殊控制符。")
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if wrapper := _WRAPPER.fullmatch(text):
        text = wrapper[1]
    if _LINK.search(text):
        raise ValueError("内容含链接或外部资源，未直接写入。")
    # render() escapes all incoming text and validates each table with
    # rich_document.parse_table(). Its <pre> fallback is NOT safe to auto-insert.
    fragment = rich_document.render(text).replace("<br>", "<br/>")
    try:
        tree = ET.fromstring("<root>" + fragment + "</root>")
    except ET.ParseError:
        raise ValueError("无法解析本次排版。") from None
    if not len(tree):
        raise ValueError("生成内容为空。")
    blocks = []
    for block in tree:
        for element in block.iter():
            if element.tag not in _ALLOWED:
                raise ValueError("表格不完整、单元格不安全或含不支持的代码块。")
            element.attrib.clear()
            if element.tag == "strong":
                element.tag = "b"
            elif block.tag == "ol" and element.tag == "li":
                element.set("seq", "auto")
        if block.tag == "p":
            for paragraph in _paragraphs(block):
                value = "".join(paragraph.itertext()).strip()
                if value.startswith("|") and value.endswith("|"):
                    raise ValueError("表格缺少可识别的表头分隔行。")
                blocks.append(paragraph)
        elif block.tag == "blockquote":
            blocks.append(_quote(block))
        else:
            blocks.append(block)
    return blocks


def to_xml(text: str) -> str:
    """Rootless --doc-format xml fragment for a single, scoped CLI operation."""
    return "".join(ET.tostring(b, encoding="unicode", short_empty_elements=False)
                   for b in _blocks(text))


_NEGATION = re.compile(r"不要|不用|无需|不需要|禁止|不必|别再|去掉|移除|删除|取消")
_REFERENCE = re.compile(r"参考|对照|结合|根据|基于|按照|沿用|选中|上面|刚才|已有|之前|原来的")
_PARTS = {
    "正文": re.compile(
        r"正文|(?:一段|写段|加段)(?:邀请|引言|开场|欢迎词|话|说明|文字|简介|介绍|总结|结论|分析|背景)|"
        r"(?:先|再|最后|开头|结尾|表格前|表格后)(?:再|简要|简单|用[一二三几\d]句话?|写个?)?"
        r"(?:总结|说明|介绍|简述|说清|交代|概述|解释|写目标|写背景)|"
        r"(?:写|生成|起草|^一[份篇])[^，。、]{0,16}?(?:文档|文章|报告|指南|教程)(?!里|中|内)|"
        r"(?:^|包含|包括|要有|有|、|[+＋])文字(?:$|[、+＋]|说明|介绍)|"
        r"(?:表格|表)(?:前后|上下)(?:都)?(?:加|写|有)"),
    "列表": re.compile(
        r"bullet[ -]*points?|项目符号|(?:有序|无序|编号|要点)列表|分[一二三几两\d]*点(?:列|说|写|总结|分析)|"
        r"(?:^|列出?|写|有|加上?|包含|、|[+＋])(?:[一二三四五六七八九十几两\d]+[个条]?)?(?:要点|列表|清单)", re.I),
    "表格": re.compile(
        r"表格|(?:一张|一个|对比|对照|比较|数据|安排|计划|分工|统计|排期|进度|明细|汇总|记录)表"
        r"(?![示述达现演态扬情])|\btable\b", re.I),
    "提示块": re.compile(r"call[ -]*out|(?:提示|高亮|警告|提醒)[块框]", re.I),
}


def _requested(spoken: str, pattern: re.Pattern) -> bool:
    for clause in re.split(r"[，,。；;！!？?\n]|但是|然后|再加|另外", spoken):
        # In “把表格改成一段话” the table describes the source, not the output.
        action = re.search(r"改成|换成|转成|改为|转为|转换为|整理成", clause)
        if action and not _NEGATION.search(clause[:action.start()]):
            clause = clause[action.end():]
        clause = clause.strip()
        match = pattern.search(clause)
        if match and not (_NEGATION.search(clause[:match.start()]) or _REFERENCE.search(clause[:match.start()])):
            return True
    return False


def missing_parts(spoken: str, text: str) -> tuple[str, ...]:
    """Check only requested structures. Table cells and note text aren't prose."""
    tags = {b.tag for b in _blocks(text)}
    present = {"正文": "p" in tags, "列表": bool({"ol", "ul"} & tags),
               "表格": "table" in tags, "提示块": "callout" in tags}
    return tuple(name for name, pattern in _PARTS.items()
                 if not present[name] and _requested(spoken, pattern))
